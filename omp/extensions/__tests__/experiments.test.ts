import { afterEach, beforeEach, describe, expect, mock, setSystemTime, test } from "bun:test";
import { createHash } from "node:crypto";
import { mkdirSync, mkdtempSync, renameSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import gateFile from "../experiments/gates.json" with { type: "json" };
import { draw, ENTRY_TYPE, type ExperimentRecord, FEATURES, resolve, resolveGates, rootSessionId } from "../experiments/gates";
import { assign, type LiveRecord, liveExperiments, parseConfig } from "../experiments/live";
import { DEFAULT_RULES, ompModules } from "./omp-interceptor";
import { cuts, resumed } from "./resumed-session";

// The entry imports the judge log's binding, which imports @oh-my-pi/pi-ai; that resolves only inside omp.
mock.module("@oh-my-pi/pi-ai", () => ({ completeSimple: async () => undefined, retryTransientCompletion: (run: () => unknown) => run() }));
// The bash gate's binding imports omp's interceptor modules, which resolve only inside omp: these are the same modules by path, and the rules omp would read.
mock.module("@oh-my-pi/pi-coding-agent/exec/settings", () => ({ cfgBashInterceptorEnabled: { override() {} }, cfgBashInterceptorPatterns: { get: () => DEFAULT_RULES } }));
mock.module("@oh-my-pi/pi-coding-agent/tools/settings", () => ({ cfgLaunchPersist: undefined }));
mock.module("@oh-my-pi/pi-coding-agent/tools/bash-interceptor", () => ompModules.interceptor);
mock.module("@oh-my-pi/pi-coding-agent/tools/shell-tokenize", () => ompModules.tokenize);

const ALL_RANDOM = { judge_log: "random", bash_gate_leading: "random" };
const ids = Array.from({ length: 400 }, (_, i) => `01a0f000-0000-7000-8000-${String(i).padStart(12, "0")}`);
const ROOT = "01a0f8aa-2f87-720f-8260-1d84b54c192b";
const ROOT_FILE = `/home/u/.omp/agent/sessions/-tmp-x/2026-10-01T18-11-37-991Z_${ROOT}.jsonl`;

describe("the draw", () => {
	test("is stable for a root session: the same id draws the same features every time", () => {
		for (const feature of FEATURES) expect(draw(ROOT, feature)).toBe(draw(ROOT, feature));
		expect(resolve(resolveGates(ALL_RANDOM, {}), ROOT)).toEqual(resolve(resolveGates(ALL_RANDOM, {}), ROOT));
	});
	test("is drawn independently per feature: each is on in about half the sessions, and every combination occurs", () => {
		for (const feature of FEATURES) {
			const on = ids.filter(id => draw(id, feature)).length;
			expect(on).toBeGreaterThan(150);
			expect(on).toBeLessThan(250);
		}
		for (const a of FEATURES) for (const b of FEATURES) if (a < b) expect(ids.filter(id => draw(id, a) !== draw(id, b)).length).toBeGreaterThan(150);
		// 2 ** FEATURES.length combinations need more ids than the bounds above: 400 draws leave many of them unseen.
		const many = Array.from({ length: 2_000 }, (_, i) => `01a0f000-0000-7000-8000-${String(i).padStart(12, "0")}`);
		const combinations = new Set(many.map(id => FEATURES.map(f => (draw(id, f) ? 1 : 0)).join("")));
		expect(combinations.size).toBe(2 ** FEATURES.length);
	});
	test("a subagent draws from its root: the root id is the first Z_<uuid> in the session file's path", () => {
		const root = ROOT_FILE.replace(/\.jsonl$/, "");
		expect(rootSessionId(ROOT_FILE, ROOT)).toBe(ROOT);
		expect(rootSessionId(`${root}/Worker.jsonl`, "01a0f8ab-0000-7000-8000-000000000001")).toBe(ROOT);
		expect(rootSessionId(`${root}/Worker/Reviewer.jsonl`, "01a0f8ab-0000-7000-8000-000000000002")).toBe(ROOT);
	});
	test("a session with no file draws from its own id", () => {
		expect(rootSessionId(undefined, ROOT)).toBe(ROOT);
		expect(rootSessionId("/tmp/no-id-here.jsonl", ROOT)).toBe(ROOT);
	});
});

describe("resolveGates", () => {
	test("on and off force a feature whatever the draw; random takes the draw", () => {
		const on = ids.find(id => draw(id, "judge_log")) as string;
		const off = ids.find(id => !draw(id, "judge_log")) as string;
		const forced = (gate: string, id: string) => resolve(resolveGates({ ...ALL_RANDOM, judge_log: gate }, {}), id).features.judge_log;
		expect(forced("on", off)).toEqual({ gate: "on", draw: "off", on: true });
		expect(forced("off", on)).toEqual({ gate: "off", draw: "on", on: false });
		expect(forced("random", on)).toEqual({ gate: "random", draw: "on", on: true });
		expect(forced("random", off)).toEqual({ gate: "random", draw: "off", on: false });
	});
	test("OMP_EXPERIMENT_<FEATURE> overrides the file for that feature only", () => {
		const gates = resolveGates(ALL_RANDOM, { OMP_EXPERIMENT_JUDGE_LOG: "off", OTHER: "x" });
		expect(gates).toEqual({ judge_log: "off", bash_gate_leading: "random" });
	});
	test.each([
		["a variable whose value is not a gate", ALL_RANDOM, { OMP_EXPERIMENT_JUDGE_LOG: "maybe" }, /OMP_EXPERIMENT_JUDGE_LOG must be on, off or random, got "maybe"/],
		["an empty variable", ALL_RANDOM, { OMP_EXPERIMENT_BASH_GATE_LEADING: "" }, /OMP_EXPERIMENT_BASH_GATE_LEADING must be on, off or random, got ""/],
		["a variable naming no feature", ALL_RANDOM, { OMP_EXPERIMENT_SELFCOMPACT: "on" }, /OMP_EXPERIMENT_SELFCOMPACT names no feature/],
		["a gate file naming an unknown feature", { ...ALL_RANDOM, budget: "on" }, {}, /unknown feature "budget"/],
		["a gate file missing a feature", { judge_log: "on" }, {}, /no gate for feature "bash_gate_leading"/],
		["a gate file giving a feature a non-gate", { ...ALL_RANDOM, judge_log: true }, {}, /feature "judge_log" the gate true/],
		["a gate file that is not an object", ["judge_log"], {}, /must map each feature/],
	] as const)("refuses %s, naming it", (_label, file, env, message) => {
		expect(() => resolveGates(file, env as Record<string, string>)).toThrow(message);
	});
});

describe("the extension", () => {
	type Handler = (event: unknown, ctx: unknown) => unknown;
	type Entry = { type: string; customType?: string; data?: unknown };
	type Session = { id: string; file: string; entries: Entry[]; kind: "main" | "sub"; agent?: string };
	type Message = { customType: string; content: string; display?: boolean };
	type PromptResult = { systemPrompt?: string[]; replaceSystemPromptPrefix?: boolean; message?: Message };
	type ContextMessage = { role: string; content: string };
	const LIVE_ENV = ["OMP_LIVE_EXPERIMENT_FILE", "PI_CODING_AGENT_DIR"];
	const BASE_PROMPT = "Keep the base instructions.";
	const startsAt = "2026-10-01T00:00:00Z";
	const saved = { ...process.env };
	const clearExperimentEnv = () => {
		for (const name of Object.keys(process.env)) if (name.startsWith("OMP_EXPERIMENT_") || LIVE_ENV.includes(name)) delete process.env[name];
	};
	beforeEach(clearExperimentEnv);
	afterEach(() => {
		clearExperimentEnv();
		Object.assign(process.env, saved);
	});

	/** `resume`: the session is opened from a compaction's record at that cut (resumed-session.ts), not loaded whole. */
	async function bind(env: Record<string, string>, sessionFile = ROOT_FILE, seed: Entry[] = [], sessionId = ROOT, kind: Session["kind"] = "main", agent?: string, resume?: { cut: number; fenceReads?: boolean }, extra: Record<string, unknown> = {}) {
		Object.assign(process.env, env);
		const { default: experiments } = await import("../experiments/index");
		const handlers = new Map<string, Handler[]>();
		let session: Session = { id: sessionId, file: sessionFile, entries: [...seed], kind, agent };
		const sent: { message: Message; deliverAs?: string }[] = [];
		const errors: string[] = [];
		const warnings: string[] = [];
		const pi = {
			on: (event: string, handler: Handler) => handlers.set(event, [...(handlers.get(event) ?? []), handler]),
			appendEntry: (customType: string, data: unknown) => session.entries.push({ type: "custom", customType, data }),
			sendMessage: (message: Message, options?: { deliverAs?: string }) => { sent.push({ message, deliverAs: options?.deliverAs }); },
			exec: async () => ({ code: 1, stdout: "", stderr: "No command runs in these tests." }),
			logger: { error: (message: string) => errors.push(message), warn: (message: string) => warnings.push(message), debug: () => {} },
			typebox: { Type: {} },
			pi: { settings: {} },
			getActiveTools: () => ["bash", "read", "grep", "glob", "edit", "write"],
			...extra,
		};
		experiments(pi as never);
		let branch: () => unknown[] = () => [];
		const opened = resume && resumed(() => session.entries, resume.cut, resume);
		const ctx = {
			get agent() { return { kind: session.kind, name: session.agent ?? (session.kind === "main" ? "main" : "task") }; },
			model: { provider: "anthropic", id: "claude-opus-5-5", api: "anthropic-messages" },
			sessionManager: {
				getSessionFile: () => session.file,
				getSessionId: () => session.id,
				getSessionName: () => "Working on DEMO-1",
				getEntries: () => session.entries,
				getBranch: () => branch(),
				...opened?.manager,
			},
		};
		const emit = async (event: string, payload: unknown) => {
			let out: unknown;
			for (const handler of handlers.get(event) ?? []) out = (await handler(payload, ctx)) ?? out;
			return out;
		};
		return {
			get entries() { return session.entries; },
			errors,
			warnings,
			records: () => session.entries.filter(e => e.customType === ENTRY_TYPE).map(e => e.data as ExperimentRecord),
			sent,
			start: () => emit("session_start", { type: "session_start" }),
			switchTo: (next: Session) => {
				const previousSessionFile = session.file;
				session = next;
				return emit("session_switch", { type: "session_switch", reason: "resume", previousSessionFile });
			},
			beforeAgentStart: (systemPrompt = [BASE_PROMPT], reason = "prompt") => emit("before_agent_start", {
				type: "before_agent_start", reason, prompt: "Continue work.", systemPrompt,
			}) as Promise<PromptResult | undefined>,
			providerRequest: (payload: unknown) => emit("before_provider_request", { type: "before_provider_request", payload }),
			context: () => emit("context", { type: "context", messages: [{ role: "user", content: "hi", timestamp: 1 }] }),
			gh: () => emit("tool_call", { toolName: "bash", toolCallId: "c1", input: { command: "gh pr create --fill" } }) as Promise<{ block?: boolean } | undefined>,
			task: (args: unknown) => emit("tool_execution_start", { toolName: "task", toolCallId: "t1", args }),
			bash: (command: string) => emit("tool_call", { toolName: "bash", toolCallId: "c2", input: { command } }) as Promise<{ block?: boolean; reason?: string } | undefined>,
			setBranch: (fn: typeof branch) => (branch = fn),
			/** The reasons a resumed session loaded its older entries for. */
			loads: () => opened?.loads ?? [],
		};
	}
	test("a bad variable stops the load, naming it", async () => {
		await expect(bind({ OMP_EXPERIMENT_JUDGE_LOG: "maybe" })).rejects.toThrow(/OMP_EXPERIMENT_JUDGE_LOG/);
	});
	test("session start records one entry naming every feature's gate and draw; a resume that resolves the same adds none", async () => {
		const b = await bind({ OMP_EXPERIMENT_JUDGE_LOG: "on" });
		await b.start();
		const record = resolve(resolveGates(gateFile, { OMP_EXPERIMENT_JUDGE_LOG: "on" }), ROOT);
		expect(b.records()).toEqual([record]);
		const resumed = await bind({ OMP_EXPERIMENT_JUDGE_LOG: "on" }, ROOT_FILE, b.entries);
		await resumed.start();
		expect(resumed.records()).toEqual([record]);
		const relaunched = await bind({ OMP_EXPERIMENT_JUDGE_LOG: "off" }, ROOT_FILE, b.entries);
		await relaunched.start();
		expect(relaunched.records().map(r => r.features.judge_log.gate)).toEqual(["on", "off"]);
	});
	test("a session resumed from a compaction's record at any cut appends what a fully loaded one does, reading no older entry", async () => {
		const first = await bind({ OMP_EXPERIMENT_JUDGE_LOG: "on" });
		await first.start();
		// Another writer's entry of the same kind (pi-legion's trial) and some of the session's own turns.
		const history: Entry[] = [{ type: "message" }, ...first.entries, { type: "message" }, { type: "custom", customType: "other", data: {} }];
		const legion: Entry = { type: "custom", customType: ENTRY_TYPE, data: { v: 1, rootSessionId: ROOT, trial: "legion" } };
		for (const seed of [history, [...history, legion]]) {
			for (const env of [{ OMP_EXPERIMENT_JUDGE_LOG: "on" }, { OMP_EXPERIMENT_JUDGE_LOG: "off" }]) {
				const full = await bind(env, ROOT_FILE, seed);
				await full.start();
				for (const cut of cuts(seed.length)) {
					const opened = await bind(env, ROOT_FILE, seed, ROOT, "main", undefined, { cut });
					await opened.start();
					expect({ cut, entries: opened.entries }).toEqual({ cut, entries: full.entries });
					expect(opened.loads()).toEqual([]);
				}
			}
		}
	});
	test("a record omp cannot read loads the older entries once, and the start appends what a fully loaded one does", async () => {
		const first = await bind({ OMP_EXPERIMENT_JUDGE_LOG: "on" });
		await first.start();
		const opened = await bind({ OMP_EXPERIMENT_JUDGE_LOG: "on" }, ROOT_FILE, first.entries, ROOT, "main", undefined, { cut: 0, fenceReads: true });
		await opened.start();
		await opened.start();
		expect(opened.records()).toEqual(first.records());
		expect(opened.loads()).toEqual(["experiments: the latest gates the session recorded"]);
	});
	test("it registers its journal and keeps the newest entry, and the newest of each live layer, in a record", async () => {
		const reducers: string[] = [];
		const rules: Array<[string, { rule: string; key: (entry: unknown) => string[] }]> = [];
		await bind({}, ROOT_FILE, [], ROOT, "main", undefined, undefined, {
			registerSessionReducer: (reducer: { id: string }) => reducers.push(reducer.id),
			registerCarryRule: (name: string, rule: { rule: string; key: (entry: unknown) => string[] }) => rules.push([name, rule]),
		});
		expect(reducers).toEqual(["experiments.journal"]);
		expect(rules.map(([name, { rule }]) => [name, rule])).toEqual([[ENTRY_TYPE, "newest"]]);
		const [[, { key }]] = rules;
		expect(key({ data: resolve(resolveGates(gateFile, {}), ROOT) })).toEqual(["gates"]);
		expect(key({ data: { live: { layer: "run" } } })).toEqual(["gates", "live:run"]);
		expect(key({ data: { live: { layer: "request" } } })).toEqual(["gates", "live:request"]);
		expect(key({ data: null })).toEqual(["gates"]);
	});
	test("a subagent records the same draws as its root", async () => {
		const root = await bind({});
		await root.start();
		const sub = await bind({}, ROOT_FILE.replace(/\.jsonl$/, "/Worker.jsonl"));
		await sub.start();
		expect(sub.records()).toEqual(root.records());
	});
	// These sessions resolve no @judgeLog role, so a judge_log run ends in its one warning, which its
	// rejected rating reaches before the start event's emit returns.
	test("a feature runs only while its gate is on", async () => {
		const off = await bind({ OMP_EXPERIMENT_JUDGE_LOG: "off" });
		await off.start();
		await off.task({ task: "x" });
		expect(off.warnings).toEqual([]);
		const on = await bind({ OMP_EXPERIMENT_JUDGE_LOG: "on" });
		await on.start();
		await on.task({ task: "x" });
		expect(on.warnings).toEqual([expect.stringContaining("judge_log: no rating")]);
	});
	test("the bash gate runs in both arms: on lets a later read step through, off blocks it as omp does", async () => {
		const on = await bind({ OMP_EXPERIMENT_BASH_GATE_LEADING: "on" });
		await on.start();
		expect(await on.bash("ls d && cat f")).toBeUndefined();
		expect((await on.bash("cat f"))?.block).toBe(true);
		const off = await bind({ OMP_EXPERIMENT_BASH_GATE_LEADING: "off" });
		await off.start();
		expect((await off.bash("ls d && cat f"))?.reason).toContain("`cat f`");
		expect(await off.bash("ps | grep x")).toBeUndefined();
	});
	test("a feature whose handler throws is logged and stays off for the session; the others keep running", async () => {
		const b = await bind({ OMP_EXPERIMENT_JUDGE_LOG: "on", OMP_EXPERIMENT_BASH_GATE_LEADING: "on" });
		await b.start();
		await b.task({ tasks: [null] });
		expect(b.errors).toEqual([expect.stringContaining("judge_log failed in tool_execution_start")]);
		await b.task({ task: "x" });
		expect(b.warnings).toEqual([]);
		expect((await b.bash("cat f"))?.block).toBe(true);
	});

	describe("live experiments", () => {
		const RULE = {
			current: "- Report what changed, the evidence, and what I must do.",
			rewrite: "- Say whether you met my goal. Write for a reader who did not see the work.",
		};
		const PROMPT = [BASE_PROMPT, `# Working for Sami\n${RULE.current}\n- Keep the other rules.`];
		const REWRITTEN = [BASE_PROMPT, `# Working for Sami\n${RULE.rewrite}\n- Keep the other rules.`];
		const arms = [{ name: "current", weight: 1 }, { name: "rewrite", weight: 1 }];
		const report = (over: Record<string, unknown> = {}) => ({ name: "e3-report-v1", startsAt, current: "current", arms, passages: [{ texts: RULE }], ...over });
		const id = (i: number) => `01a0f000-0000-7000-8000-${String(i).padStart(12, "0")}`;
		const rootFile = (rootId: string) => ROOT_FILE.replace(ROOT, rootId);
		const childFile = (rootId: string, name: string) => rootFile(rootId).replace(/\.jsonl$/, `/${name}.jsonl`);
		const sha = (blocks: string[]) => createHash("sha256").update(JSON.stringify(blocks)).digest("hex");
		const armOf = (experiment: Record<string, unknown>, rootId: string) => assign(parseConfig(JSON.stringify({ experiments: [experiment] }), new Set(["vendor", "vendor-base"])).experiments[0], rootId);
		function rootIn(experiment: Record<string, unknown>, arm: string, from = 1): string {
			for (let i = from; i < from + 200; i++) if (armOf(experiment, id(i)) === arm) return id(i);
			throw new Error(`no root in ${arm} among 200 ids`);
		}
		const anthropic = (system: string[], user = "Continue.") => ({ model: "claude-opus-5-5", system: system.map(text => ({ type: "text", text })), messages: [{ role: "user", content: user }] });
		type AnthropicPayload = ReturnType<typeof anthropic>;
		let directory: string;
		let file: string;
		beforeEach(() => {
			directory = mkdtempSync(join(tmpdir(), "live-experiment-"));
			file = join(directory, "live-experiment.json");
		});
		afterEach(() => rmSync(directory, { recursive: true, force: true }));
		// Written to a new file and renamed over the old, as an editor's save is, so each write is seen.
		const declare = (...experiments: unknown[]) => {
			writeFileSync(`${file}.next`, JSON.stringify({ experiments }));
			renameSync(`${file}.next`, file);
		};
		const bindLive = (sessionId: string, options: { file?: string; kind?: Session["kind"]; agent?: string; seed?: Entry[]; resume?: { cut: number } } = {}) => bind(
			{ OMP_EXPERIMENT_JUDGE_LOG: "off", OMP_EXPERIMENT_BASH_GATE_LEADING: "off", OMP_LIVE_EXPERIMENT_FILE: file },
			options.file ?? rootFile(sessionId), options.seed, sessionId, options.kind ?? "main", options.agent, options.resume,
		);
		const liveRecords = (binding: { entries: readonly Entry[] }, layer: LiveRecord["layer"]) => binding.entries.flatMap(entry => {
			const live = entry.customType === ENTRY_TYPE ? (entry.data as { live?: LiveRecord } | undefined)?.live : undefined;
			return live?.layer === layer ? [live] : [];
		});
		const lastRun = (binding: { entries: readonly Entry[] }) => liveRecords(binding, "run").at(-1);

		function assertAssignment(groups: readonly (readonly string[])[]) {
			expect(groups).toHaveLength(50);
			const counts: Record<string, number> = { current: 0, rewrite: 0 };
			for (const [i, group] of groups.entries()) {
				if (new Set(group).size !== 1) throw new Error(`tree ${i + 1}: root and subagents got different arms`);
				counts[group[0]]++;
			}
			for (const arm of ["current", "rewrite"]) if (counts[arm] < 15 || counts[arm] > 35) throw new Error(`${arm}: ${counts[arm]} trees, expected 15 to 35`);
		}

		test("with no file the prompt, the request and the journal are omp's own", async () => {
			const root = await bindLive(id(1));
			await root.start();
			expect(await root.beforeAgentStart(PROMPT)).toBeUndefined();
			expect(await root.providerRequest(anthropic(PROMPT))).toBeUndefined();
			expect(liveRecords(root, "run")).toEqual([]);
		});

		test("negative control: hashing each session's own id splits a root from its subagents", () => {
			const groups = Array.from({ length: 50 }, (_, i) => [id(3 * i + 3), id(3 * i + 4), id(3 * i + 5)].map(session => armOf(report(), session)));
			expect(() => assertAssignment(groups)).toThrow(/root and subagents got different arms/);
		});

		test("negative control: one arm for every tree fails the 15–35 count", () => {
			expect(() => assertAssignment(Array.from({ length: 50 }, () => ["current", "current", "current"]))).toThrow("current: 50 trees, expected 15 to 35");
		});

		test("50 root trees: a root and two subagents get the root's arm on a first and a later run; a control run is omp's own prompt", async () => {
			declare(report());
			const groups: string[][] = [];
			const roots: string[] = [];
			for (let i = 0; i < 50; i++) {
				const rootId = id(3 * i + 3);
				roots.push(rootId);
				const sessions = [
					await bindLive(rootId),
					await bindLive(id(3 * i + 4), { file: childFile(rootId, "First"), kind: "sub" }),
					await bindLive(id(3 * i + 5), { file: childFile(rootId, "First/Second"), kind: "sub" }),
				];
				const group: string[] = [];
				for (const session of sessions) {
					await session.start();
					for (let run = 0; run < 2; run++) {
						const result = await session.beforeAgentStart(PROMPT);
						const [exposure] = lastRun(session)!.experiments;
						if (exposure.arm === "current") {
							expect(result).toBeUndefined();
							expect(exposure.status).toBe("control");
							expect(lastRun(session)!.promptSha256).toBe(sha(PROMPT));
						} else {
							expect(result).toEqual({ systemPrompt: REWRITTEN, replaceSystemPromptPrefix: true });
							expect(exposure.status).toBe("applied");
							expect(lastRun(session)!.promptSha256).toBe(sha(REWRITTEN));
						}
						if (run === 1) group.push(exposure.arm!);
					}
					// The later run matched the first, so it added no record.
					expect(liveRecords(session, "run")).toHaveLength(1);
				}
				groups.push(group);
			}
			assertAssignment(groups);
			expect(groups.map(([root]) => root)).toEqual(roots.map(rootId => armOf(report(), rootId)));
		});

		test("GrowthBook v2 weighted bucketing matches Legion's ordered 1,000-key fixture", () => {
			const [experiment] = parseConfig(JSON.stringify({ experiments: [report({ name: "live-v1", arms: [{ name: "current", weight: 3 }, { name: "rewrite", weight: 7 }] })] })).experiments;
			const digest = createHash("sha256");
			for (let i = 1; i <= 1_000; i++) digest.update(assign(experiment, `DEMO-${i}`) === "current" ? "A" : "B", "ascii");
			expect(digest.digest("hex")).toBe("ab32d35c94e9850f0511b8e2de19e38eb0fcc7253dc19395e97610594f78ecb8");
		});

		test("an exact bucket boundary belongs to the next arm", () => {
			const three = [{ name: "a", weight: 1 }, { name: "b", weight: 2 }, { name: "c", weight: 7 }];
			const [experiment] = parseConfig(JSON.stringify({ experiments: [report({ name: "live-v1", current: "a", arms: three, passages: [{ texts: { a: "one", b: "two", c: "three" } }] })] })).experiments;
			expect(assign(experiment, "DEMO-659")).toBe("c");
		});

		test("experiments with different names split independently", () => {
			const [scope, approval] = parseConfig(JSON.stringify({ experiments: [report({ name: "e1-scope-v1" }), report({ name: "e2-approval-v1" })] })).experiments;
			const cells = new Map<string, number>();
			for (let i = 0; i < 400; i++) {
				const cell = `${assign(scope, id(i))}/${assign(approval, id(i))}`;
				cells.set(cell, (cells.get(cell) ?? 0) + 1);
			}
			expect(cells.size).toBe(4);
			for (const count of cells.values()) {
				expect(count).toBeGreaterThan(70);
				expect(count).toBeLessThan(130);
			}
		});

		test("a passage must occur exactly once: twice is a delivery failure that changes nothing, absent does not apply", async () => {
			declare(report());
			const root = await bindLive(rootIn(report(), "rewrite"));
			await root.start();
			expect(await root.beforeAgentStart([...PROMPT, RULE.current])).toBeUndefined();
			expect(lastRun(root)!.experiments[0]).toMatchObject({ arm: "rewrite", status: "failed" });
			expect(await root.beforeAgentStart([BASE_PROMPT])).toBeUndefined();
			expect(lastRun(root)!.experiments[0]).toMatchObject({ arm: "rewrite", status: "not_applicable" });
		});

		test("agents limits a change to those agent definitions, where a missing passage is a failure", async () => {
			const COMMIT = {
				current: "Use the version control the repository's own `AGENTS.md` names. Commit only if the task asks for it.",
				rewrite: "Use the version control the repository's own `AGENTS.md` names. Keep read-only tasks read-only.",
			};
			const commit = report({ name: "e4a-commit-v1", agents: ["deep", "sol"], passages: [{ texts: COMMIT }] });
			declare(commit);
			const rootId = rootIn(commit, "rewrite");
			const prompt = [BASE_PROMPT, `# Role\n${COMMIT.current}`];
			const deep = await bindLive(id(901), { file: childFile(rootId, "Deep"), kind: "sub", agent: "deep" });
			await deep.start();
			expect((await deep.beforeAgentStart(prompt))?.systemPrompt).toEqual([BASE_PROMPT, `# Role\n${COMMIT.rewrite}`]);
			const reviewer = await bindLive(id(902), { file: childFile(rootId, "Reviewer"), kind: "sub", agent: "code-reviewer" });
			await reviewer.start();
			expect(await reviewer.beforeAgentStart(prompt)).toBeUndefined();
			expect(lastRun(reviewer)!.experiments[0]).toMatchObject({ arm: "rewrite", status: "not_applicable" });
			expect(await deep.beforeAgentStart([BASE_PROMPT])).toBeUndefined();
			expect(lastRun(deep)!.experiments[0]).toMatchObject({ arm: "rewrite", status: "failed" });
		});

		test("a pair of passages changes together or not at all, in either arm", async () => {
			const HANDOFF = {
				current: "Main agent verifies once after all subagents land.\n- NEVER verify your changes unless your assignment explicitly instructs it.\n- Changes complete → yield; name the checks main agent should run.",
				rewrite: "- Run the checks your assignment or role gives you.\n- In your handoff, report the results and name the checks left to the main agent.",
			};
			const DUPLICATE = { current: "\n- Changes complete → yield; verification is main agent's job.", rewrite: "" };
			const checks = report({ name: "e4b-checks-v1", passages: [{ texts: HANDOFF }, { texts: DUPLICATE }] });
			declare(checks);
			const prompt = [`# Hand-off\n${HANDOFF.current}`, `<critical>\n- Keep going.${DUPLICATE.current}\n</critical>`];
			const applied = [`# Hand-off\n${HANDOFF.rewrite}`, "<critical>\n- Keep going.\n</critical>"];
			const rewriteRoot = rootIn(checks, "rewrite");
			const worker = await bindLive(id(903), { file: childFile(rewriteRoot, "Worker"), kind: "sub" });
			await worker.start();
			expect((await worker.beforeAgentStart(prompt))?.systemPrompt).toEqual(applied);
			// The request already carries the pair's new text, the deletion included: nothing to correct.
			expect(await worker.providerRequest(anthropic(applied))).toBeUndefined();
			expect(await worker.beforeAgentStart([prompt[0], "<critical>\n- Keep going.\n</critical>"])).toBeUndefined();
			expect(lastRun(worker)!.experiments[0]).toMatchObject({ arm: "rewrite", status: "failed" });
			expect(await worker.providerRequest(anthropic([prompt[0], "<critical>\n- Keep going.\n</critical>"]))).toBeUndefined();

			const controlWorker = await bindLive(id(904), { file: childFile(rootIn(checks, "current"), "Worker"), kind: "sub" });
			await controlWorker.start();
			expect(await controlWorker.beforeAgentStart(prompt)).toBeUndefined();
			expect(lastRun(controlWorker)!.experiments[0]).toMatchObject({ arm: "current", status: "control" });
			expect(await controlWorker.beforeAgentStart([prompt[0]])).toBeUndefined();
			expect(lastRun(controlWorker)!.experiments[0]).toMatchObject({ arm: "current", status: "failed" });

			const main = await bindLive(rewriteRoot);
			await main.start();
			expect(await main.beforeAgentStart(PROMPT)).toBeUndefined();
			expect(lastRun(main)!.experiments[0]).toMatchObject({ arm: "rewrite", status: "not_applicable" });
		});

		test("when nests an experiment in one arm of an earlier one; while that one is not active every tree counts as current", async () => {
			const VENDOR = { current: BASE_PROMPT, rewrite: "Vendor base instructions." };
			const base = report({ name: "base-v1", passages: [{ texts: VENDOR }] });
			const nested = report({ name: "e4b-checks-v1", when: { experiment: "base-v1", arm: "current" } });
			declare(base, nested);
			const find = (baseArm: string) => {
				// The arm depends only on the name and the id, so the nested experiment is hashed on its own.
				for (let i = 1; i < 400; i++) if (armOf(base, id(i)) === baseArm && armOf({ ...nested, when: undefined }, id(i)) === "rewrite") return id(i);
				throw new Error("no root found");
			};
			const vendorTree = await bindLive(find("rewrite"));
			await vendorTree.start();
			expect((await vendorTree.beforeAgentStart(PROMPT))?.systemPrompt).toEqual([VENDOR.rewrite, PROMPT[1]]);
			expect(lastRun(vendorTree)!.experiments).toEqual([
				{ experiment: "base-v1", arm: "rewrite", status: "applied" },
				{ experiment: "e4b-checks-v1", arm: "rewrite", status: "excluded", detail: "base-v1 arm rewrite" },
			]);
			const currentTree = await bindLive(find("current"));
			await currentTree.start();
			expect((await currentTree.beforeAgentStart(PROMPT))?.systemPrompt).toEqual(REWRITTEN);

			declare(report({ name: "base-v1", endsAt: "2026-10-02T00:00:00Z", passages: [{ texts: VENDOR }] }), nested);
			expect((await vendorTree.beforeAgentStart(PROMPT))?.systemPrompt).toEqual(REWRITTEN);
			expect(lastRun(vendorTree)!.experiments.map(exposure => exposure.status)).toEqual(["inactive", "applied"]);
		});

		test("an experiment acts only in its window; a request that carries the wrong arm's text is corrected in its system field only, and an earlier endsAt puts today's text back", async () => {
			declare(report({ startsAt: "2099-01-01T00:00:00Z" }));
			const root = await bindLive(rootIn(report(), "rewrite"));
			await root.start();
			expect(await root.beforeAgentStart(PROMPT)).toBeUndefined();
			expect(lastRun(root)!.experiments).toEqual([{ experiment: "e3-report-v1", arm: null, status: "inactive" }]);

			declare(report());
			expect((await root.beforeAgentStart(PROMPT))?.systemPrompt).toEqual(REWRITTEN);
			// A turn omp starts without a preparation, after a prompt rebuild, carries today's text.
			const woken = await root.providerRequest(anthropic(PROMPT, RULE.current)) as AnthropicPayload;
			expect(woken.system.map(block => block.text)).toEqual(REWRITTEN);
			expect(woken.messages[0].content).toBe(RULE.current);
			expect(liveRecords(root, "request")).toEqual([expect.objectContaining({ experiments: [{ experiment: "e3-report-v1", arm: "rewrite", status: "applied" }] })]);
			expect(await root.providerRequest(anthropic(REWRITTEN))).toBeUndefined();

			declare(report({ endsAt: "2026-10-02T00:00:00Z" }));
			const stopped = await root.providerRequest(anthropic(REWRITTEN)) as AnthropicPayload;
			expect(stopped.system.map(block => block.text)).toEqual(PROMPT);
			expect(await root.beforeAgentStart(PROMPT)).toBeUndefined();
			expect(lastRun(root)!.experiments).toEqual([{ experiment: "e3-report-v1", arm: null, status: "inactive" }]);
		});

		test("the request check reads instructions and system or developer input, never other messages, and leaves a control tree's request alone", async () => {
			declare(report());
			const root = await bindLive(rootIn(report(), "rewrite"));
			await root.start();
			const user = { role: "user", content: [{ type: "input_text", text: RULE.current }] };
			const instructions = await root.providerRequest({ model: "gpt", instructions: PROMPT.join("\n\n"), input: [user] }) as { instructions: string; input: unknown[] };
			expect(instructions.instructions).toBe(REWRITTEN.join("\n\n"));
			expect(instructions.input).toEqual([user]);
			const developer = await root.providerRequest({ model: "gpt", input: [{ role: "developer", content: PROMPT.join("\n\n") }, user] }) as { input: unknown[] };
			expect(developer.input).toEqual([{ role: "developer", content: REWRITTEN.join("\n\n") }, user]);

			const control = await bindLive(rootIn(report(), "current"));
			await control.start();
			expect(await control.providerRequest(anthropic(PROMPT, RULE.rewrite))).toBeUndefined();
			expect(liveRecords(control, "request")).toEqual([]);
		});

		test("a resumed root keeps its arm and adds no record while nothing changed", async () => {
			declare(report());
			const rootId = rootIn(report(), "rewrite");
			const root = await bindLive(rootId);
			await root.start();
			await root.beforeAgentStart(PROMPT);
			const resumed = await bindLive(rootId, { seed: root.entries });
			await resumed.start();
			expect((await resumed.beforeAgentStart(PROMPT))?.systemPrompt).toEqual(REWRITTEN);
			expect(liveRecords(resumed, "run")).toHaveLength(1);
		});

		test("a subagent whose file names no root is excluded; a root with no file uses its own id", async () => {
			declare(report());
			const orphan = await bindLive(id(905), { file: "/tmp/no-root-here.jsonl", kind: "sub" });
			await orphan.start();
			expect(await orphan.beforeAgentStart(PROMPT)).toBeUndefined();
			expect(lastRun(orphan)!.experiments[0]).toMatchObject({ arm: null, status: "excluded" });
			const unsaved = await bindLive(rootIn(report(), "rewrite"), { file: "" });
			await unsaved.start();
			expect((await unsaved.beforeAgentStart(PROMPT))?.systemPrompt).toEqual(REWRITTEN);
		});

		test("a file that does not parse or validate changes no prompt and records why", async () => {
			writeFileSync(file, "{not json");
			const root = await bindLive(rootIn(report(), "rewrite"));
			await root.start();
			expect(await root.beforeAgentStart(PROMPT)).toBeUndefined();
			expect(lastRun(root)).toMatchObject({ configError: expect.stringContaining("not JSON"), experiments: [] });
			expect(await root.providerRequest(anthropic(PROMPT))).toBeUndefined();
		});

		test.each([
			["one arm", [report({ arms: [{ name: "current", weight: 1 }] })], /at least two arms/],
			["weights beyond the safe integer range", [report({ arms: arms.map(arm => ({ ...arm, weight: 2 ** 52 })) })], /weights must total at most/],
			["a name used twice", [report(), report()], /used twice/],
			["current naming no arm", [report({ current: "today" })], /current must name/],
			["a passage without an arm's text", [report({ passages: [{ texts: { current: RULE.current } }] })], /no text for arm rewrite/],
			["an empty current text", [report({ passages: [{ texts: { current: "", rewrite: "x" } }] })], /must not be empty/],
			["a text inside another", [report({ passages: [{ texts: { current: "Keep notes.", rewrite: "Keep notes. Use a list." } }] })], /contains another/],
			["when naming a later experiment", [report({ when: { experiment: "base-v1", arm: "current" } }), report({ name: "base-v1" })], /declared before it/],
			["both passages and transform", [report({ transform: "vendor" })], /exactly one of passages and transform/],
			["an unregistered transform", [{ ...report(), passages: undefined, transform: "vendor" }], /transform must be one of/],
			["endsAt at startsAt", [report({ endsAt: startsAt })], /endsAt must be after startsAt/],
			["a time with fractions", [report({ startsAt: "2026-10-01T00:00:00.000Z" })], /whole seconds/],
		] as const)("refuses a file with %s, naming the fault", (_label, experiments, message) => {
			expect(() => parseConfig(JSON.stringify({ experiments }))).toThrow(message);
		});

		test("a named transform, sync or async, acts in its arm, and every arm records whether it applies", async () => {
			const transforms = {
				vendor: {
					blocks: async (blocks: string[], model?: { provider: string }) => (model?.provider === "anthropic" ? ["Vendor base instructions.", ...blocks.slice(1)] : undefined),
					payload: (payload: unknown) => ({ ...(payload as object), system: "Vendor base instructions." }),
				},
				broken: { blocks: () => { throw new Error("no section markers"); } },
			};
			const live = liveExperiments(file, transforms);
			const base = { name: "base-v1", startsAt, current: "current", arms, transform: "vendor" };
			declare(base, { ...base, name: "base-broken", transform: "broken" });
			const run = (rootId: string, provider = "anthropic") => ({ rootId, agent: "main", subagent: false, model: { provider, id: "m" }, now: Date.now() });
			const vendorRoot = rootIn(base, "rewrite");
			const prepared = await live.prepare(PROMPT, run(vendorRoot));
			expect(prepared.blocks).toEqual(["Vendor base instructions.", PROMPT[1]]);
			expect(prepared.record.experiments[0]).toEqual({ experiment: "base-v1", arm: "rewrite", status: "applied" });
			expect(prepared.record.experiments[1]).toMatchObject({ experiment: "base-broken", status: "failed", detail: expect.stringContaining("no section markers") });
			expect((await live.prepare(PROMPT, run(vendorRoot, "google"))).record.experiments[0]).toMatchObject({ status: "not_applicable" });
			expect((await live.request({ system: "omp base" }, run(vendorRoot))).payload).toEqual({ system: "Vendor base instructions." });

			const controlRoot = rootIn(base, "current");
			const control = await live.prepare(PROMPT, run(controlRoot));
			expect(control.blocks).toBeUndefined();
			expect(control.record.experiments[0]).toEqual({ experiment: "base-v1", arm: "current", status: "control" });
			expect(await live.request({ system: "omp base" }, run(controlRoot))).toEqual({});
		});

		test("the vendor-base transform loads <agent dir>/vendor-base/vendor-base.ts, applies it in its arm with the subagent flag and the session's active tools, and finds a later install", async () => {
			// Outside omp the agent directory comes from PI_CODING_AGENT_DIR (omp-interceptor stubs @oh-my-pi/pi-utils without getAgentDir).
			const agentDir = join(directory, "agent");
			process.env.PI_CODING_AGENT_DIR = agentDir;
			const base = { name: "base-v1", startsAt, current: "current", arms, transform: "vendor-base" };
			const nested = report({ name: "e4b-checks-v1", when: { experiment: "base-v1", arm: "current" } });
			declare(base, nested);
			const vendorRoot = rootIn({ ...base, transform: "vendor" }, "rewrite");
			const root = await bindLive(vendorRoot);
			await root.start();
			expect(await root.beforeAgentStart(PROMPT)).toBeUndefined();
			expect(lastRun(root)!.experiments[0]).toMatchObject({ experiment: "base-v1", arm: "rewrite", status: "not_applicable" });

			mkdirSync(join(agentDir, "vendor-base"), { recursive: true });
			writeFileSync(join(agentDir, "vendor-base", "vendor-base.ts"), [
				"export function vendorBase(blocks, model, opts) {",
				"\treturn model?.provider === \"anthropic\" ? [`Vendor base for ${opts.subagent ? \"a subagent\" : \"a main agent\"} with ${opts.tools}.`, ...blocks.slice(1)] : undefined;",
				"}",
				"export function vendorBasePayload(payload, model, opts) {",
				"\treturn { ...payload, system: `Vendor base for ${opts.subagent ? \"a subagent\" : \"a main agent\"} with ${opts.tools}.` };",
				"}",
			].join("\n"));
			const tools = "bash,read,grep,glob,edit,write";
			expect((await root.beforeAgentStart(PROMPT))?.systemPrompt).toEqual([`Vendor base for a main agent with ${tools}.`, PROMPT[1]]);
			expect(lastRun(root)!.experiments.map(({ status, version }) => [status, version])).toEqual([["applied", "v1"], ["excluded", undefined]]);
			const worker = await bindLive(id(906), { file: childFile(vendorRoot, "Worker"), kind: "sub" });
			await worker.start();
			expect((await worker.beforeAgentStart(PROMPT))?.systemPrompt).toEqual([`Vendor base for a subagent with ${tools}.`, PROMPT[1]]);
			expect(await worker.providerRequest({ system: "omp base" })).toEqual({ system: `Vendor base for a subagent with ${tools}.` });
			expect(liveRecords(worker, "request").at(-1)!.experiments).toEqual([{ experiment: "base-v1", arm: "rewrite", status: "applied", version: "v1" }]);

			// A new install, written to a new file renamed over the old, reaches the running session at its next run.
			const next = join(agentDir, "vendor-base", "vendor-base.ts.next");
			writeFileSync(next, [
				"export const VERSION = \"v2-test\";",
				"export function vendorBase(blocks) { return [\"Vendor base, second version.\", ...blocks.slice(1)]; }",
				"export function vendorBasePayload(payload) { return { ...payload, system: \"Vendor base, second version.\" }; }",
			].join("\n"));
			renameSync(next, join(agentDir, "vendor-base", "vendor-base.ts"));
			expect((await root.beforeAgentStart(PROMPT))?.systemPrompt).toEqual(["Vendor base, second version.", PROMPT[1]]);
			expect(lastRun(root)!.experiments[0]).toEqual({ experiment: "base-v1", arm: "rewrite", status: "applied", version: "v2-test" });

			const control = await bindLive(rootIn({ ...base, transform: "vendor" }, "current"));
			await control.start();
			expect(await control.beforeAgentStart([BASE_PROMPT])).toBeUndefined();
			expect(lastRun(control)!.experiments[0]).toEqual({ experiment: "base-v1", arm: "current", status: "control", version: "v2-test" });
			expect(await control.providerRequest({ system: "omp base" })).toBeUndefined();
		});

		test("the vendor-base transform says once that omp's base prompt was not found, for a model the module has a text for", async () => {
			const agentDir = join(directory, "agent");
			process.env.PI_CODING_AGENT_DIR = agentDir;
			mkdirSync(join(agentDir, "vendor-base"), { recursive: true });
			const module = (known: string) => writeFileSync(join(agentDir, "vendor-base", "vendor-base.ts"), [
				"export function vendorBase() { return undefined; }",
				"export function vendorBasePayload() { return undefined; }",
				`export function resolveVariant(model) { return model?.provider === "${known}" ? {} : undefined; }`,
			].join("\n"));
			const base = { name: "base-v1", startsAt, current: "current", arms, transform: "vendor-base" };
			declare(base);
			module("another provider");
			const root = await bindLive(rootIn({ ...base, transform: "vendor" }, "rewrite"));
			await root.start();
			await root.beforeAgentStart(PROMPT);
			expect(root.warnings).toEqual([]);
			module("anthropic");
			await root.beforeAgentStart(PROMPT);
			await root.beforeAgentStart(PROMPT);
			expect(root.warnings).toEqual(["vendor base: omp's base prompt was not found, so the model gets omp's own prompt"]);
		});

		describe("the default transform", () => {
			// Each run-layer call marks block 0 again, so a second application shows; the request change,
			// like vendorBasePayload, leaves a request that already carries the vendor text alone.
			const VENDOR_BASE = [
				"export const VERSION = \"v2-test\";",
				"export function vendorBase(blocks) { return [\"[vendor] \" + blocks[0], ...blocks.slice(1)]; }",
				"export function vendorBasePayload(payload) { return payload.system.startsWith(\"[vendor] \") ? undefined : { ...payload, system: \"[vendor] \" + payload.system }; }",
			].join("\n");
			const VENDOR_PROMPT = [`[vendor] ${BASE_PROMPT}`, PROMPT[1]];
			const APPLIED = { experiment: "default", arm: null, status: "applied", version: "v2-test" };
			const holdbackArms = [{ name: "vendor", weight: 90 }, { name: "current", weight: 10 }];
			const holdback = { name: "base-default-v1", startsAt, current: "current", arms: holdbackArms, transform: "vendor-base" };
			const declareWithDefault = (...experiments: unknown[]) => {
				writeFileSync(`${file}.next`, JSON.stringify({ experiments, default: { transform: "vendor-base" } }));
				renameSync(`${file}.next`, file);
			};
			beforeEach(() => {
				process.env.PI_CODING_AGENT_DIR = join(directory, "agent");
				mkdirSync(join(directory, "agent", "vendor-base"), { recursive: true });
				writeFileSync(join(directory, "agent", "vendor-base", "vendor-base.ts"), VENDOR_BASE);
			});

			test("a tree outside every experiment gets the default in its runs and its requests, recorded as experiment default", async () => {
				declareWithDefault();
				const rootId = id(7);
				const root = await bindLive(rootId);
				await root.start();
				expect((await root.beforeAgentStart(PROMPT))?.systemPrompt).toEqual(VENDOR_PROMPT);
				expect(lastRun(root)!.experiments).toEqual([APPLIED]);
				expect(lastRun(root)!.promptSha256).toBe(sha(VENDOR_PROMPT));
				const worker = await bindLive(id(907), { file: childFile(rootId, "Worker"), kind: "sub" });
				await worker.start();
				expect((await worker.beforeAgentStart(PROMPT))?.systemPrompt).toEqual(VENDOR_PROMPT);
				// A turn omp starts without a preparation carries omp's text; the request gets the vendor text.
				expect(await root.providerRequest({ system: "omp base" })).toEqual({ system: "[vendor] omp base" });
				expect(liveRecords(root, "request")).toEqual([expect.objectContaining({ experiments: [APPLIED] })]);
				expect(await root.providerRequest({ system: "[vendor] omp base" })).toBeUndefined();
			});

			test("a root resumed from a compaction's record at any cut keeps its arm and records what a fully loaded one does, reading no older entry", async () => {
				declareWithDefault(report());
				const rootId = rootIn(report(), "rewrite");
				const root = await bindLive(rootId);
				await root.start();
				await root.beforeAgentStart(PROMPT);
				await root.providerRequest({ system: "omp base" });
				expect(liveRecords(root, "run")).toHaveLength(1);
				expect(liveRecords(root, "request")).toHaveLength(1);
				const seed = [...root.entries, { type: "message" }];
				// The same session's next turns, fully loaded, and then the same turns after a later declaration.
				const turns = async (binding: Awaited<ReturnType<typeof bindLive>>) => [
					await binding.start(),
					await binding.beforeAgentStart(PROMPT),
					await binding.providerRequest({ system: "omp base" }),
					await binding.beforeAgentStart([BASE_PROMPT]),
				];
				const full = await bindLive(rootId, { seed });
				const answers = await turns(full);
				expect(answers[1]?.systemPrompt).toEqual([`[vendor] ${BASE_PROMPT}`, REWRITTEN[1]]);
				for (const cut of cuts(seed.length)) {
					const opened = await bindLive(rootId, { seed, resume: { cut } });
					expect({ cut, answers: await turns(opened) }).toEqual({ cut, answers });
					expect({ cut, entries: opened.entries }).toEqual({ cut, entries: full.entries });
					expect(opened.loads()).toEqual([]);
				}
			});

			test("the default acts after the experiments, on the text the rule edits left", async () => {
				declareWithDefault(report());
				const root = await bindLive(rootIn(report(), "rewrite"));
				await root.start();
				expect((await root.beforeAgentStart(PROMPT))?.systemPrompt).toEqual([`[vendor] ${BASE_PROMPT}`, REWRITTEN[1]]);
				expect(lastRun(root)!.experiments).toEqual([{ experiment: "e3-report-v1", arm: "rewrite", status: "applied" }, APPLIED]);
			});

			test("in the holdback the current arm keeps omp's prompt and the vendor arm gets the vendor text once; a tree it cannot assign gets the default", async () => {
				declareWithDefault(holdback, report());
				const controlRoot = rootIn(holdback, "current");
				for (const control of [await bindLive(controlRoot), await bindLive(id(908), { file: childFile(controlRoot, "Worker"), kind: "sub" })]) {
					await control.start();
					expect(await control.beforeAgentStart([BASE_PROMPT])).toBeUndefined();
					expect(lastRun(control)!.experiments).toEqual([
						{ experiment: "base-default-v1", arm: "current", status: "control", version: "v2-test" },
						expect.objectContaining({ experiment: "e3-report-v1", status: "not_applicable" }),
					]);
					expect(await control.providerRequest({ system: "omp base" })).toBeUndefined();
				}

				const vendor = await bindLive(rootIn(holdback, "vendor"));
				await vendor.start();
				expect((await vendor.beforeAgentStart([BASE_PROMPT]))?.systemPrompt).toEqual([`[vendor] ${BASE_PROMPT}`]);
				expect(lastRun(vendor)!.experiments.map(exposure => exposure.experiment)).toEqual(["base-default-v1", "e3-report-v1"]);
				expect(await vendor.providerRequest({ system: "omp base" })).toEqual({ system: "[vendor] omp base" });
				expect(liveRecords(vendor, "request").at(-1)!.experiments).toEqual([{ experiment: "base-default-v1", arm: "vendor", status: "applied", version: "v2-test" }]);

				const orphan = await bindLive(id(909), { file: "/tmp/no-root-here.jsonl", kind: "sub" });
				await orphan.start();
				expect((await orphan.beforeAgentStart([BASE_PROMPT]))?.systemPrompt).toEqual([`[vendor] ${BASE_PROMPT}`]);
				expect(lastRun(orphan)!.experiments.at(-1)).toEqual(APPLIED);
			});

			test("when the holdback ends at 2027-01-07T16:00:00Z, its current arm gets the default too", async () => {
				const production = { ...holdback, startsAt: "2026-12-24T16:00:00Z", endsAt: "2027-01-07T16:00:00Z" };
				declareWithDefault(production);
				const root = await bindLive(rootIn(production, "current"));
				await root.start();
				try {
					setSystemTime(new Date("2027-01-07T15:59:59Z"));
					expect(await root.beforeAgentStart([BASE_PROMPT])).toBeUndefined();
					expect(lastRun(root)!.experiments).toEqual([{ experiment: "base-default-v1", arm: "current", status: "control", version: "v2-test" }]);
					for (const at of ["2027-01-07T16:00:00Z", "2027-02-01T00:00:00Z"]) {
						setSystemTime(new Date(at));
						expect((await root.beforeAgentStart([BASE_PROMPT]))?.systemPrompt).toEqual([`[vendor] ${BASE_PROMPT}`]);
						expect(lastRun(root)!.experiments).toEqual([{ experiment: "base-default-v1", arm: null, status: "inactive" }, APPLIED]);
						expect(await root.providerRequest({ system: "omp base" })).toEqual({ system: "[vendor] omp base" });
					}
				} finally {
					setSystemTime();
				}
			});

			test("a default that fails or does not apply keeps the experiments' prompt and records why", async () => {
				declareWithDefault(report());
				const next = join(directory, "agent", "vendor-base", "vendor-base.ts.next");
				writeFileSync(next, [
					"export function vendorBase(blocks, model) { if (model?.provider === \"anthropic\") throw new Error(\"no section markers\"); }",
					"export function vendorBasePayload() { throw new Error(\"no section markers\"); }",
				].join("\n"));
				renameSync(next, join(directory, "agent", "vendor-base", "vendor-base.ts"));
				const root = await bindLive(rootIn(report(), "rewrite"));
				await root.start();
				expect((await root.beforeAgentStart(PROMPT))?.systemPrompt).toEqual(REWRITTEN);
				expect(lastRun(root)!.experiments.at(-1)).toMatchObject({ experiment: "default", arm: null, status: "failed", detail: expect.stringContaining("no section markers") });
				expect(await root.providerRequest({ system: "omp base" })).toBeUndefined();

				const live = liveExperiments(file, { "vendor-base": { blocks: () => undefined } });
				const prepared = await live.prepare(PROMPT, { rootId: id(10), agent: "main", subagent: false, model: { provider: "anthropic", id: "claude-haiku" }, now: Date.now() });
				expect(prepared.record.experiments.at(-1)).toEqual({ experiment: "default", arm: null, status: "not_applicable", detail: "the transform does not apply" });
			});

			test("refuses a default that is not an object naming a registered transform, and an experiment named default", () => {
				const names = new Set(["vendor-base"]);
				expect(parseConfig(JSON.stringify({ experiments: [], default: { transform: "vendor-base" } }), names).default).toEqual({ transform: "vendor-base" });
				expect(() => parseConfig(JSON.stringify({ experiments: [], default: { transform: "vendor" } }), names)).toThrow(/default: transform must be one of: vendor-base/);
				expect(() => parseConfig(JSON.stringify({ experiments: [], default: "vendor-base" }), names)).toThrow(/default must be an object/);
				expect(() => parseConfig(JSON.stringify({ experiments: [report({ name: "default" })] }))).toThrow(/kept for the default's record/);
			});
		});
	});
});
