import { afterEach, beforeEach, describe, expect, mock, test } from "bun:test";
import { createHash } from "node:crypto";
import { mkdirSync, mkdtempSync, renameSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import gateFile from "../experiments/gates.json" with { type: "json" };
import { draw, ENTRY_TYPE, type ExperimentRecord, FEATURES, resolve, resolveGates, rootSessionId } from "../experiments/gates";
import { assign, type LiveRecord, liveExperiments, parseConfig } from "../experiments/live";
import { DEFAULT_RULES, ompModules } from "./omp-interceptor";

// The entry imports the memory agent's and the judge log's bindings, which import @oh-my-pi/pi-ai; that resolves only inside omp.
mock.module("@oh-my-pi/pi-ai", () => ({ completeSimple: async () => undefined, retryTransientCompletion: (run: () => unknown) => run() }));
// The bash gate's binding imports omp's interceptor modules, which resolve only inside omp: these are the same modules by path, and the rules omp would read.
mock.module("@oh-my-pi/pi-coding-agent/exec/settings", () => ({ cfgBashInterceptorEnabled: { override() {} }, cfgBashInterceptorPatterns: { get: () => DEFAULT_RULES } }));
mock.module("@oh-my-pi/pi-coding-agent/tools/bash-interceptor", () => ompModules.interceptor);
mock.module("@oh-my-pi/pi-coding-agent/tools/shell-tokenize", () => ompModules.tokenize);

const ALL_RANDOM = { selfcompact: "random", proactive_memory: "random", skill_gate: "random", judge_log: "random", rules_refresh: "random", bash_gate_leading: "random" };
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
		const on = ids.find(id => draw(id, "selfcompact")) as string;
		const off = ids.find(id => !draw(id, "selfcompact")) as string;
		const forced = (gate: string, id: string) => resolve(resolveGates({ ...ALL_RANDOM, selfcompact: gate }, {}), id).features.selfcompact;
		expect(forced("on", off)).toEqual({ gate: "on", draw: "off", on: true });
		expect(forced("off", on)).toEqual({ gate: "off", draw: "on", on: false });
		expect(forced("random", on)).toEqual({ gate: "random", draw: "on", on: true });
		expect(forced("random", off)).toEqual({ gate: "random", draw: "off", on: false });
	});
	test("OMP_EXPERIMENT_<FEATURE> overrides the file for that feature only", () => {
		const gates = resolveGates(ALL_RANDOM, { OMP_EXPERIMENT_SELFCOMPACT: "off", OMP_EXPERIMENT_SKILL_GATE: "on", OTHER: "x" });
		expect(gates).toEqual({ selfcompact: "off", proactive_memory: "random", skill_gate: "on", judge_log: "random", rules_refresh: "random", bash_gate_leading: "random" });
	});
	test.each([
		["a variable whose value is not a gate", ALL_RANDOM, { OMP_EXPERIMENT_SELFCOMPACT: "maybe" }, /OMP_EXPERIMENT_SELFCOMPACT must be on, off or random, got "maybe"/],
		["an empty variable", ALL_RANDOM, { OMP_EXPERIMENT_SKILL_GATE: "" }, /OMP_EXPERIMENT_SKILL_GATE must be on, off or random, got ""/],
		["a variable naming no feature", ALL_RANDOM, { OMP_EXPERIMENT_SELFCOMPAKT: "on" }, /OMP_EXPERIMENT_SELFCOMPAKT names no feature/],
		["a gate file naming an unknown feature", { ...ALL_RANDOM, budget: "on" }, {}, /unknown feature "budget"/],
		["a gate file missing a feature", { selfcompact: "on", proactive_memory: "on", skill_gate: "on", judge_log: "on" }, {}, /no gate for feature "rules_refresh"/],
		["a gate file giving a feature a non-gate", { ...ALL_RANDOM, proactive_memory: true }, {}, /feature "proactive_memory" the gate true/],
		["a gate file that is not an object", ["selfcompact"], {}, /must map each feature/],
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

	async function bind(env: Record<string, string>, sessionFile = ROOT_FILE, seed: Entry[] = [], sessionId = ROOT, kind: Session["kind"] = "main", agent?: string) {
		Object.assign(process.env, env);
		const { default: experiments } = await import("../experiments/index");
		const handlers = new Map<string, Handler[]>();
		let session: Session = { id: sessionId, file: sessionFile, entries: [...seed], kind, agent };
		const sent: { message: Message; deliverAs?: string }[] = [];
		const errors: string[] = [];
		const pi = {
			on: (event: string, handler: Handler) => handlers.set(event, [...(handlers.get(event) ?? []), handler]),
			appendEntry: (customType: string, data: unknown) => session.entries.push({ type: "custom", customType, data }),
			sendMessage: (message: Message, options?: { deliverAs?: string }) => { sent.push({ message, deliverAs: options?.deliverAs }); },
			exec: async () => ({ code: 1, stdout: "", stderr: "No command runs in these tests." }),
			logger: { error: (message: string) => errors.push(message), warn: () => {}, debug: () => {} },
			typebox: { Type: {} },
			pi: { settings: {} },
			getActiveTools: () => ["bash", "read", "grep", "glob", "edit", "write"],
		};
		experiments(pi as never);
		let branch: () => unknown[] = () => [];
		const ctx = {
			get agent() { return { kind: session.kind, name: session.agent ?? (session.kind === "main" ? "main" : "task") }; },
			model: { provider: "anthropic", id: "claude-opus-5-5", api: "anthropic-messages" },
			sessionManager: {
				getSessionFile: () => session.file,
				getSessionId: () => session.id,
				getSessionName: () => "Working on DEMO-1",
				getEntries: () => session.entries,
				getBranch: () => branch(),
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
			bash: (command: string) => emit("tool_call", { toolName: "bash", toolCallId: "c2", input: { command } }) as Promise<{ block?: boolean; reason?: string } | undefined>,
			setBranch: (fn: typeof branch) => (branch = fn),
		};
	}
	const allOff = { OMP_EXPERIMENT_SELFCOMPACT: "off", OMP_EXPERIMENT_PROACTIVE_MEMORY: "off", OMP_EXPERIMENT_SKILL_GATE: "off", OMP_EXPERIMENT_JUDGE_LOG: "off" };

	test("a bad variable stops the load, naming it", async () => {
		await expect(bind({ OMP_EXPERIMENT_SELFCOMPACT: "maybe" })).rejects.toThrow(/OMP_EXPERIMENT_SELFCOMPACT/);
	});
	test("session start records one entry naming every feature's gate and draw; a resume that resolves the same adds none", async () => {
		const b = await bind({ OMP_EXPERIMENT_SELFCOMPACT: "on" });
		await b.start();
		const record = resolve(resolveGates(gateFile, { OMP_EXPERIMENT_SELFCOMPACT: "on" }), ROOT);
		expect(b.records()).toEqual([record]);
		const resumed = await bind({ OMP_EXPERIMENT_SELFCOMPACT: "on" }, ROOT_FILE, b.entries);
		await resumed.start();
		expect(resumed.records()).toEqual([record]);
		const relaunched = await bind({ OMP_EXPERIMENT_SELFCOMPACT: "off" }, ROOT_FILE, b.entries);
		await relaunched.start();
		expect(relaunched.records().map(r => r.features.selfcompact.gate)).toEqual(["on", "off"]);
	});
	test("a subagent records the same draws as its root", async () => {
		const root = await bind({});
		await root.start();
		const sub = await bind({}, ROOT_FILE.replace(/\.jsonl$/, "/Worker.jsonl"));
		await sub.start();
		expect(sub.records()).toEqual(root.records());
	});
	test("a feature runs only while its gate is on", async () => {
		const off = await bind(allOff);
		await off.start();
		expect(await off.context()).toBeUndefined();
		expect(await off.gh()).toBeUndefined();
		const on = await bind({ ...allOff, OMP_EXPERIMENT_SKILL_GATE: "on" });
		await on.start();
		expect((await on.gh())?.block).toBe(true);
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
		const b = await bind({ ...allOff, OMP_EXPERIMENT_SKILL_GATE: "on", OMP_EXPERIMENT_BASH_GATE_LEADING: "on" });
		await b.start();
		b.setBranch(() => {
			throw new Error("branch unavailable");
		});
		expect(await b.gh()).toBeUndefined();
		expect(b.errors).toEqual([expect.stringContaining("skill_gate failed in tool_call")]);
		b.setBranch(() => []);
		expect(await b.gh()).toBeUndefined();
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
		const armOf = (experiment: Record<string, unknown>, rootId: string) => assign(parseConfig(JSON.stringify({ experiments: [experiment] }), new Set(["vendor"]))[0], rootId);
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
		const bindLive = (sessionId: string, options: { file?: string; kind?: Session["kind"]; agent?: string; seed?: Entry[] } = {}) => bind(
			{ ...allOff, OMP_EXPERIMENT_RULES_REFRESH: "off", OMP_EXPERIMENT_BASH_GATE_LEADING: "off", OMP_LIVE_EXPERIMENT_FILE: file },
			options.file ?? rootFile(sessionId), options.seed, sessionId, options.kind ?? "main", options.agent,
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
			const [experiment] = parseConfig(JSON.stringify({ experiments: [report({ name: "live-v1", arms: [{ name: "current", weight: 3 }, { name: "rewrite", weight: 7 }] })] }));
			const digest = createHash("sha256");
			for (let i = 1; i <= 1_000; i++) digest.update(assign(experiment, `DEMO-${i}`) === "current" ? "A" : "B", "ascii");
			expect(digest.digest("hex")).toBe("ab32d35c94e9850f0511b8e2de19e38eb0fcc7253dc19395e97610594f78ecb8");
		});

		test("an exact bucket boundary belongs to the next arm", () => {
			const three = [{ name: "a", weight: 1 }, { name: "b", weight: 2 }, { name: "c", weight: 7 }];
			const [experiment] = parseConfig(JSON.stringify({ experiments: [report({ name: "live-v1", current: "a", arms: three, passages: [{ texts: { a: "one", b: "two", c: "three" } }] })] }));
			expect(assign(experiment, "DEMO-659")).toBe("c");
		});

		test("experiments with different names split independently", () => {
			const [scope, approval] = parseConfig(JSON.stringify({ experiments: [report({ name: "e1-scope-v1" }), report({ name: "e2-approval-v1" })] }));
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

		test("the vendor-base transform loads <agent dir>/vendor-base/vendor-base.ts, applies it in its arm with the subagent flag, and finds a later install", async () => {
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
				"\treturn model?.provider === \"anthropic\" ? [`Vendor base for ${opts.subagent ? \"a subagent\" : \"a main agent\"}.`, ...blocks.slice(1)] : undefined;",
				"}",
				"export function vendorBasePayload(payload, model, opts) {",
				"\treturn { ...payload, system: `Vendor base for ${opts.subagent ? \"a subagent\" : \"a main agent\"}.` };",
				"}",
			].join("\n"));
			expect((await root.beforeAgentStart(PROMPT))?.systemPrompt).toEqual(["Vendor base for a main agent.", PROMPT[1]]);
			expect(lastRun(root)!.experiments.map(({ status, version }) => [status, version])).toEqual([["applied", "v1"], ["excluded", undefined]]);
			const worker = await bindLive(id(906), { file: childFile(vendorRoot, "Worker"), kind: "sub" });
			await worker.start();
			expect((await worker.beforeAgentStart(PROMPT))?.systemPrompt).toEqual(["Vendor base for a subagent.", PROMPT[1]]);
			expect(await worker.providerRequest({ system: "omp base" })).toEqual({ system: "Vendor base for a subagent." });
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
	});
});
