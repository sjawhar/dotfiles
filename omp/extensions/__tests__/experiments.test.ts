import { afterEach, beforeEach, describe, expect, mock, test } from "bun:test";
import { createHash } from "node:crypto";
import { appendFileSync, mkdirSync, mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import gateFile from "../experiments/gates.json" with { type: "json" };
import { draw, ENTRY_TYPE, type ExperimentRecord, FEATURES, resolve, resolveGates, rootSessionId } from "../experiments/gates";
import { configureLiveExperiment, type LiveRequestIntent } from "../experiments/live";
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
	type Session = { id: string; file: string; entries: Entry[]; kind: "main" | "sub" };
	type Message = { customType: string; content: string; display?: boolean };
	type PromptResult = { systemPrompt?: string[]; message?: Message };
	type ContextMessage = { role: string; content: string };
	const LIVE_ENV = ["OMP_LIVE_EXPERIMENT", "DISPATCH_STATE_DIR", "DISPATCH_SESSION_ID", "XDG_STATE_HOME", "LEGION_ISSUE"];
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

	async function bind(env: Record<string, string>, sessionFile = ROOT_FILE, seed: Entry[] = [], sessionId = ROOT, kind: Session["kind"] = "main", holders = new Map<string, string | null>(), createdAtByIssue = new Map<string, string>()) {
		Object.assign(process.env, env);
		const { default: experiments } = await import("../experiments/index");
		const handlers = new Map<string, Handler[]>();
		let session: Session = { id: sessionId, file: sessionFile, entries: [...seed], kind };
		const sent: { message: Message; deliverAs?: string }[] = [];
		const errors: string[] = [];
		const issueReads: string[] = [];
		const pi = {
			on: (event: string, handler: Handler) => handlers.set(event, [...(handlers.get(event) ?? []), handler]),
			appendEntry: (customType: string, data: unknown) => session.entries.push({ type: "custom", customType, data }),
			sendMessage: (message: Message, options?: { deliverAs?: string }) => { sent.push({ message, deliverAs: options?.deliverAs }); },
			exec: async (command: string, args: string[]) => {
				expect(command).toBe("dispatch");
				expect(args.slice(0, 2)).toEqual(["api", "--path"]);
				const issue = /^\/api\/v1\/issues\/([A-Z0-9-]+)\?exclude=artifacts$/.exec(args[2])?.[1];
				if (issue) issueReads.push(issue);
				if (!issue || !holders.has(issue)) return { code: 1, stdout: "", stderr: "No fixture for that issue." };
				const holder = holders.get(issue);
				const created_at = createdAtByIssue.get(issue) ?? startsAt;
				return { code: 0, stdout: JSON.stringify({ key: issue, created_at, claim: holder === null ? null : { actor: { kind: "session", id: holder } } }), stderr: "" };
			},
			logger: { error: (message: string) => errors.push(message), warn: () => {}, debug: () => {} },
			typebox: { Type: {} },
			pi: { settings: {} },
			getActiveTools: () => ["bash", "read", "grep", "glob", "edit", "write"],
		};
		experiments(pi as never);
		let branch: () => unknown[] = () => [];
		const ctx = {
			get agent() { return { kind: session.kind }; },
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
			issueReads,
			records: () => session.entries.filter(e => e.customType === ENTRY_TYPE).map(e => e.data as ExperimentRecord),
			sent,
			start: () => emit("session_start", { type: "session_start" }),
			switchTo: (next: Session) => {
				const previousSessionFile = session.file;
				session = next;
				return emit("session_switch", { type: "session_switch", reason: "resume", previousSessionFile });
			},
			beforeAgentStart: (systemPrompt = [BASE_PROMPT]) => emit("before_agent_start", {
				type: "before_agent_start", reason: "prompt", prompt: "Continue work.", systemPrompt,
			}) as Promise<PromptResult | undefined>,
			toolResult: (command = "./start-work") => emit("tool_result", {
				type: "tool_result", toolName: "bash", toolCallId: "start-work",
				input: { command }, content: [{ type: "text", text: "Work started." }],
				details: {}, isError: false,
			}),
			nextContext: (stale?: Message) => emit("context", {
				type: "context", messages: [
					{ role: "user", content: "Continue work.", timestamp: 1 },
					...(stale ? [{ ...stale, role: "custom", timestamp: 2 }] : []),
				],
			}) as Promise<{ messages?: ContextMessage[] } | undefined>,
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

	describe("live Dispatch experiment", () => {
		const claimMarker = "Live instruction trial claim is active.";
		const experiment = "live-v1";
		const armText = { current: "[Live test] Use the written checklist.", rewrite: "[Live test] Report the next decision first." };
		type Arm = keyof typeof armText;
		type SessionArms = [Arm, Arm, Arm];
		type PromptBinding = {
			entries: readonly Entry[];
			beforeAgentStart(systemPrompt?: string[]): Promise<PromptResult | undefined>;
			nextContext(stale?: Message): Promise<{ messages?: ContextMessage[] } | undefined>;
			providerRequest(payload: unknown): Promise<unknown>;
		};
		const arms = ["current", "rewrite"] as const;
		const holdback = "live-holdback";
		const holdbackStartsAt = "2026-10-08T00:00:00Z";
		const holdbackEndsAt = "2026-10-15T00:00:00Z";
		const primaryPhase = {
			name: experiment, current: "current", startsAt, endsAt: holdbackStartsAt,
			arms: arms.map(name => ({ name, weight: 1, text: armText[name] })),
		};
		const holdbackPhase = {
			name: holdback, current: "rewrite", startsAt: holdbackStartsAt, endsAt: holdbackEndsAt,
			arms: [...arms].reverse().map(name => ({ name, weight: 1, text: armText[name] })),
		};
		const expectedOrder = "BABBAABBBAABBABBBBBBBABBBAAAABABBBAABBBAABBAABBBBA";
		const expectedArms = Array.from(expectedOrder, letter => letter === "A" ? "current" as const : "rewrite" as const);
		const assignmentCases = Array.from({ length: 50 }, (_, i) => `DEMO-${i + 1}`);
		const rewriteIssue = "DEMO-1";
		const currentIssue = "DEMO-2";
		const id = (i: number) => `01a0f000-0000-7000-8000-${String(i).padStart(12, "0")}`;
		const rootFile = (id: string) => ROOT_FILE.replace(ROOT, id);
		let directory: string;
		let dispatchState: string;
		const holders = new Map<string, string | null>();

		beforeEach(() => {
			holders.clear();
			directory = mkdtempSync(join(tmpdir(), "live-experiment-"));
			dispatchState = join(directory, "dispatch-state");
		});
		afterEach(() => rmSync(directory, { recursive: true, force: true }));

		function appendOutcome(sessionId: string, outcome: { tool: string; details?: unknown; error?: string }) {
			const path = join(dispatchState, "sessions", sessionId);
			mkdirSync(path, { recursive: true, mode: 0o700 });
			appendFileSync(join(path, "results.jsonl"), `${JSON.stringify({ at: new Date().toISOString(), ...outcome })}\n`, { mode: 0o600 });
		}

		// The ledger is written from the server's confirmation, not the shell input.
		function appendClaim(sessionId: string, issue: string, holder: string | null = sessionId) {
			holders.set(issue, holder);
			appendOutcome(sessionId, {
				tool: "dispatch_claim",
				details: {
					issue, status: "in_progress",
					claim: holder === null ? null : { actor: { kind: "session", id: holder }, at: new Date().toISOString() },
				},
			});
		}

		async function bindLive(sessionId: string, options: {
			file?: string;
			kind?: Session["kind"];
			seed?: Entry[];
			weights?: [number, number];
			defaultState?: boolean;
			dispatchId?: string;
			createdAtByIssue?: Map<string, string>;
			setting?: string;
			stateDir?: string;
		} = {}) {
			const { file = rootFile(sessionId), kind = "main", seed, weights = [1, 1] } = options;
			return bind({
				...allOff,
				OMP_EXPERIMENT_RULES_REFRESH: "off",
				OMP_EXPERIMENT_BASH_GATE_LEADING: "off",
				OMP_LIVE_EXPERIMENT: options.setting ?? JSON.stringify({
					name: experiment,
					current: "current",
					startsAt,
					arms: arms.map((name, i) => ({ name, weight: weights[i], text: armText[name] })),
				}),
				...(options.defaultState ? { XDG_STATE_HOME: directory } : { DISPATCH_STATE_DIR: options.stateDir ?? dispatchState }),
				DISPATCH_SESSION_ID: options.dispatchId ?? sessionId,
			}, file, seed, sessionId, kind, holders, options.createdAtByIssue);
		}

		function liveExposures(binding: { entries: readonly Entry[] }) {
			return binding.entries.flatMap(entry => {
				if (entry.type !== "custom" || entry.customType !== "experiments") return [];
				const live = (entry.data as { live?: LiveRequestIntent } | undefined)?.live;
				return live === undefined ? [] : [live];
			});
		}

		function expectExposure(binding: { entries: readonly Entry[] }, issueKey: string | null, arm: Arm, expectedExperiment = experiment, intendedArm = arm) {
			expect(liveExposures(binding).at(-1)).toMatchObject({
				experiment: expectedExperiment, issueKey, arm, intendedArm, intendedText: armText[intendedArm], surface: "system_prompt",
			});
		}

		async function observePrompt(binding: PromptBinding, issueKey: string | null, expectedExperiment = experiment): Promise<Arm> {
			const result = await binding.beforeAgentStart();
			const contextual = await binding.nextContext(result?.message);
			const payload = { system: result?.systemPrompt ?? [BASE_PROMPT], messages: contextual?.messages ?? [] };
			expect(payload.system).toContain(BASE_PROMPT);
			expect(payload.system.filter(block => block === claimMarker)).toHaveLength(issueKey === null ? 0 : 1);
			expect(payload.messages.some(message => message.role === "developer")).toBe(false);
			const text = JSON.stringify(payload);
			await binding.providerRequest(payload);
			expect(text).toContain(BASE_PROMPT);
			const shown = arms.filter(arm => text.includes(armText[arm]));
			if (shown.length !== 1) throw new Error(`${issueKey ?? "No issue"}: expected exactly one arm's instruction text in the provider input, got ${JSON.stringify(shown)}`);
			const [arm] = shown;
			expectExposure(binding, issueKey, arm, expectedExperiment);
			return arm;
		}

		function assertAssignment(groups: readonly SessionArms[]) {
			expect(groups).toHaveLength(50);
			const counts = { current: 0, rewrite: 0 };
			for (const [i, [root, first, second]] of groups.entries()) {
				if (root !== first || root !== second) throw new Error(`${assignmentCases[i]}: root and children got different arms`);
				counts[root]++;
			}
			for (const arm of arms) {
				if (counts[arm] < 15 || counts[arm] > 35) throw new Error(`${arm}: ${counts[arm]} issues, expected 15 to 35`);
			}
		}

		test("negative control: session hashing splits a root from its child", () => {
			const groups = expectedArms.map((arm): SessionArms => [arm, arm, arm]);
			// Hashing session UUIDs ending in 003, 004, and 005 gives buckets 6703, 7064, and 2990.
			groups[0] = ["rewrite", "rewrite", "current"];
			expect(() => assertAssignment(groups)).toThrow("DEMO-1: root and children got different arms");
		});

		test("negative control: assigning all issues to one arm fails the 15–35 count", () => {
			const groups = assignmentCases.map((): SessionArms => ["current", "current", "current"]);
			expect(() => assertAssignment(groups)).toThrow("current: 50 issues, expected 15 to 35");
		});

		test("50 issue families get one issue-key arm and its text in all 150 real hooks", async () => {
			const groups: SessionArms[] = [];
			for (const [i, issueKey] of assignmentCases.entries()) {
				const rootNumber = 3 * (i + 1);
				const rootId = id(rootNumber);
				const childDirectory = rootFile(rootId).replace(/\.jsonl$/, "");
				appendClaim(rootId, issueKey);
				const root = await bindLive(rootId);
				const first = await bindLive(id(rootNumber + 1), { file: `${childDirectory}/First.jsonl`, kind: "sub" });
				const second = await bindLive(id(rootNumber + 2), { file: `${childDirectory}/Second.jsonl`, kind: "sub" });
				const observe = async (binding: PromptBinding & { start(): Promise<unknown> }) => {
					await binding.start();
					return observePrompt(binding, issueKey);
				};
				groups.push([await observe(root), await observe(first), await observe(second)]);
			}
			assertAssignment(groups);
			expect(groups.map(([root]) => root)).toEqual(expectedArms);
		});

		test("GrowthBook v2 weighted assignments match Legion's ordered 1,000-issue fixture", async () => {
			const digest = createHash("sha256");
			for (let i = 1; i <= 1_000; i++) {
				const issueKey = `DEMO-${i}`;
				const rootId = id(i);
				appendClaim(rootId, issueKey);
				const root = await bindLive(rootId, { weights: [3, 7] });
				await root.start();
				digest.update((await observePrompt(root, issueKey)) === "current" ? "A" : "B", "ascii");
			}
			expect(digest.digest("hex")).toBe("ab32d35c94e9850f0511b8e2de19e38eb0fcc7253dc19395e97610594f78ecb8");
		}, 30_000);

		test("exact bucket boundaries belong to the next arm", async () => {
			const rootId = id(1);
			appendClaim(rootId, "DEMO-659");
			process.env.DISPATCH_STATE_DIR = dispatchState;
			const draw = configureLiveExperiment(JSON.stringify({
				name: experiment,
				current: "a",
				startsAt,
				arms: [{name:"a", weight:1, text:"one"}, {name:"b", weight:2, text:"two"}, {name:"c", weight:7, text:"three"}],
			}), () => {}, async () => ({ holder: rootId, createdAt: Date.parse(startsAt) }));
			expect(await draw?.resolve(rootId)).toMatchObject({ issueKey: "DEMO-659", arm: "c", text: "three" });
		});

		test("weights outside the shared JavaScript integer range are refused", () => {
			expect(() => configureLiveExperiment(JSON.stringify({
				name: experiment,
				current: "current",
				startsAt,
				arms: arms.map(name => ({ name, weight: 2 ** 52, text: armText[name] })),
			}), () => {}, async () => undefined)).toThrow(/weights totaling at most/);
		});

		test.each([
			["pre-activation issue", "DEMO-1", "2026-09-30T23:59:59.999999Z", experiment, null, "current"],
			["primary current at activation", "DEMO-2", startsAt, experiment, "DEMO-2", "current"],
			["primary rewrite just before holdback", "DEMO-1", "2026-10-07T23:59:59.999999Z", experiment, "DEMO-1", "rewrite"],
			["holdback at the primary cutoff", "DEMO-1", holdbackStartsAt, holdback, "DEMO-1", "current"],
			["holdback rewrite before its end", "DEMO-4", "2026-10-14T23:59:59.999999Z", holdback, "DEMO-4", "rewrite"],
			["shipped rewrite at the holdback cutoff", "DEMO-1", holdbackEndsAt, holdback, null, "rewrite"],
			["shipped rewrite after the holdback", "DEMO-1", "2026-10-15T00:00:01Z", holdback, null, "rewrite"],
		] as const)("%s receives only the text of its creation-time phase", async (_label, issue, createdAt, name, enrolled, arm) => {
			const rootId = id(1);
			appendClaim(rootId, issue);
			const root = await bindLive(rootId, {
				setting: JSON.stringify([primaryPhase, holdbackPhase]),
				createdAtByIssue: new Map([[issue, createdAt]]),
			});
			await root.start();
			expect(await observePrompt(root, enrolled, name)).toBe(arm);
			expect(root.issueReads).toEqual([issue, issue]);
		});

		test("an issue in a gap receives the last started phase's baseline without enrolling", async () => {
			const rootId = id(1);
			appendClaim(rootId, rewriteIssue);
			const root = await bindLive(rootId, {
				setting: JSON.stringify([primaryPhase, { ...holdbackPhase, startsAt: "2026-10-09T00:00:00Z" }]),
				createdAtByIssue: new Map([[rewriteIssue, holdbackStartsAt], [currentIssue, holdbackEndsAt]]),
			});
			await root.start();
			expect(await observePrompt(root, null)).toBe("current");
			appendClaim(rootId, rewriteIssue, null);
			appendClaim(rootId, currentIssue);
			expect(await observePrompt(root, null, holdback)).toBe("rewrite");
		});

		test("a resumed root recovers its candidate from the journal under a new declaration", async () => {
			const rootId = id(1);
			appendClaim(rootId, rewriteIssue);
			const createdAtByIssue = new Map([[rewriteIssue, holdbackStartsAt]]);
			const original = await bindLive(rootId, { createdAtByIssue });
			await original.start();
			expect(await observePrompt(original, rewriteIssue)).toBe("rewrite");
			const { v, rootSessionId, features } = original.records().at(-1)!;

			const resumed = await bindLive(rootId, {
				setting: JSON.stringify([primaryPhase, holdbackPhase]),
				createdAtByIssue,
				seed: [...original.entries, { type: "custom", customType: ENTRY_TYPE, data: { v, rootSessionId, features } }],
				stateDir: join(directory, "empty-dispatch-state"),
			});
			await resumed.start();
			expect(await observePrompt(resumed, rewriteIssue, holdback)).toBe("current");
			expect(resumed.issueReads).toEqual([rewriteIssue, rewriteIssue]);
		});

		test.each([
			["empty list", [], /requires at least one phase/],
			["end at start", { ...primaryPhase, endsAt: startsAt }, /endsAt must be after startsAt/],
			["end before start", { ...primaryPhase, endsAt: "2026-09-30T23:59:59Z" }, /endsAt must be after startsAt/],
			["end with fractions", { ...primaryPhase, endsAt: "2026-10-08T00:00:00.000Z" }, /endsAt.*whole seconds/],
			["end with an offset", { ...primaryPhase, endsAt: "2026-10-08T00:00:00+00:00" }, /endsAt.*whole seconds/],
			["null end", { ...primaryPhase, endsAt: null }, /endsAt.*whole seconds/],
			["overlap", [primaryPhase, { ...holdbackPhase, startsAt: "2026-10-07T00:00:00Z" }], /chronological.*overlap/],
			["reversed phases", [holdbackPhase, primaryPhase], /chronological.*overlap/],
			["open-ended first phase", [{ ...primaryPhase, endsAt: undefined }, holdbackPhase], /chronological.*overlap/],
		] as const)("refuses invalid phase dates: %s", (_label, config, error) => {
			expect(() => configureLiveExperiment(JSON.stringify(config), () => {}, async () => undefined)).toThrow(error);
		});

		const unconfirmed: readonly [string, ((rootId: string) => void) | null][] = [
			["no ledger", null],
			["a refused claim", rootId => appendOutcome(rootId, { tool: "dispatch_claim", error: "ISSUE_CLAIMED" })],
			["a write with no confirmed holder", rootId => appendOutcome(rootId, { tool: "dispatch_claim", details: { landed_without_answer: "DISPATCH_ANSWER_LOST" } })],
			["a claim addressed to another session", rootId => appendClaim(rootId, rewriteIssue, id(2))],
			["a title instead of an issue key", rootId => appendClaim(rootId, "Working on DEMO-1")],
		];
		test.each(unconfirmed)("issue hints cannot enroll a session: %s", async (_label, plant) => {
			const rootId = id(1);
			plant?.(rootId);
			process.env.LEGION_ISSUE = rewriteIssue;
			const root = await bindLive(rootId);
			await root.start();
			await root.toolResult("dispatch claim --issue DEMO-1");
			expect(await observePrompt(root, null)).toBe("current");
			expect(liveExposures(root)).not.toContainEqual(expect.objectContaining({ issueKey: expect.any(String) }));
			expect(root.sent.map(({ message }) => message.content).join("\n")).not.toContain(armText.rewrite);
		});

		test("same-run claim and release expose stale system text until a new run corrects it", async () => {
			const rootId = id(1);
			const root = await bindLive(rootId);
			await root.start();
			const deliver = async (system: string[] | undefined) => {
				await root.nextContext();
				await root.providerRequest({ system });
			};
			const first = await root.beforeAgentStart();
			expect(liveExposures(root)).toEqual([]);
			await deliver(first?.systemPrompt);
			expectExposure(root, null, "current");

			appendClaim(rootId, rewriteIssue);
			await deliver(first?.systemPrompt);
			expectExposure(root, rewriteIssue, "rewrite", experiment, "current");
			const opened = liveExposures(root).at(-1)?.stale;
			expect(opened).toEqual({ startedAt: expect.any(String), endedAt: null, requests: 1 });
			await deliver(first?.systemPrompt);
			expect(liveExposures(root).at(-1)?.stale).toEqual({ startedAt: opened?.startedAt, endedAt: null, requests: 2 });

			const rewrite = await root.beforeAgentStart();
			expect(rewrite?.systemPrompt).toEqual([BASE_PROMPT, armText.rewrite, claimMarker]);
			await deliver(rewrite?.systemPrompt);
			expectExposure(root, rewriteIssue, "rewrite");
			expect(liveExposures(root).at(-1)?.stale).toEqual({ startedAt: opened?.startedAt, endedAt: expect.any(String), requests: 2 });

			appendClaim(rootId, rewriteIssue, null);
			await deliver(rewrite?.systemPrompt);
			expectExposure(root, null, "current", experiment, "rewrite");
			expect(liveExposures(root).at(-1)?.stale).toEqual({ startedAt: expect.any(String), endedAt: null, requests: 1 });
			const released = await root.beforeAgentStart();
			expect(released?.systemPrompt).toEqual([BASE_PROMPT, armText.current]);
			await deliver(released?.systemPrompt);
			expectExposure(root, null, "current");
		});

		test("a late control claim changes the next prepared system prompt and release removes the marker", async () => {
			const rootId = id(1);
			const root = await bindLive(rootId);
			await root.start();
			const base = [`${BASE_PROMPT}\n\n${armText.current}`];
			const initial = await root.beforeAgentStart(base);
			expect(initial?.systemPrompt).toEqual(base);
			await root.nextContext();
			await root.providerRequest({ instructions: base[0] });
			expectExposure(root, null, "current");

			appendClaim(rootId, currentIssue);
			await root.nextContext();
			await root.providerRequest({ instructions: base[0] });
			expect(liveExposures(root).at(-1)).toMatchObject({
				issueKey: currentIssue, arm: "current", intendedText: armText.current, intendedClaimActive: false,
				stale: { endedAt: null, requests: 1 },
			});
			const enrolled = await root.beforeAgentStart(base);
			expect(enrolled?.systemPrompt).toEqual([...base, claimMarker]);
			await root.nextContext();
			await root.providerRequest({ instructions: enrolled!.systemPrompt!.join("\n\n") });
			expect(liveExposures(root).at(-1)).toMatchObject({
				issueKey: currentIssue, arm: "current", intendedText: armText.current, intendedClaimActive: true,
				stale: { endedAt: expect.any(String), requests: 1 },
			});

			appendClaim(rootId, currentIssue, null);
			const released = await root.beforeAgentStart(enrolled?.systemPrompt);
			expect(released?.systemPrompt).toEqual(base);
			await root.nextContext();
			await root.providerRequest({ instructions: released!.systemPrompt!.join("\n\n") });
			expect(liveExposures(root).at(-1)).toMatchObject({
				issueKey: null, arm: "current", intendedText: armText.current, intendedClaimActive: false,
			});
		});

		test("arm text in a request cannot create an intention without an agent-start preparation", async () => {
			const rootId = id(1);
			appendClaim(rootId, rewriteIssue);
			const root = await bindLive(rootId);
			await root.start();
			await root.nextContext();
			await root.providerRequest({ instructions: armText.rewrite });
			expect(liveExposures(root)).toEqual([]);
		});

		test("request journal records intended system text independently of the wire payload", async () => {
			const rootId = id(1);
			appendClaim(rootId, rewriteIssue);
			const root = await bindLive(rootId);
			await root.start();
			expect((await root.beforeAgentStart())?.systemPrompt).toEqual([BASE_PROMPT, armText.rewrite, claimMarker]);
			await root.nextContext();
			expect(liveExposures(root)).toEqual([]);
			await root.providerRequest({ previous_response_id: "resp_old", input: [{ role: "user", content: "Continue." }] });
			expect(liveExposures(root)).toEqual([{
				experiment, issueKey: rewriteIssue, arm: "rewrite", surface: "system_prompt",
				intendedArm: "rewrite", intendedText: armText.rewrite, intendedClaimActive: true,
			}]);
		});

		test("replacing the baseline keeps its position and surrounding bytes, even with overlapping arm text", async () => {
			const rootId = id(1);
			appendClaim(rootId, rewriteIssue);
			const root = await bindLive(rootId, { setting: JSON.stringify({
				...primaryPhase, arms: [{ name: "current", weight: 1, text: "Keep notes." }, { name: "rewrite", weight: 1, text: "Keep notes. Use a checklist." }],
			}) });
			await root.start();
			const prompt = ["Before\nKeep notes.\nAfter", "Unrelated block", "Keep notes."];
			const prepared = await root.beforeAgentStart(prompt);
			expect(prepared?.systemPrompt).toEqual(["Before\nKeep notes. Use a checklist.\nAfter", "Unrelated block", claimMarker]);
			expect(prompt).toEqual(["Before\nKeep notes.\nAfter", "Unrelated block", "Keep notes."]);
		});

		test("an empty assigned passage removes baseline text instead of adding a message", async () => {
			const rootId = id(1);
			appendClaim(rootId, rewriteIssue);
			const root = await bindLive(rootId, { setting: JSON.stringify({
				...primaryPhase, arms: [{ name: "current", weight: 1, text: armText.current }, { name: "rewrite", weight: 1, text: "" }],
			}) });
			await root.start();
			const prepared = await root.beforeAgentStart([BASE_PROMPT, armText.current]);
			expect(prepared?.systemPrompt).toEqual([BASE_PROMPT, claimMarker]);
			expect(await root.nextContext()).toBeUndefined();
			await root.providerRequest({ system: prepared?.systemPrompt });
			expect(liveExposures(root).at(-1)).toMatchObject({ arm: "rewrite", intendedArm: "rewrite", intendedText: "", intendedClaimActive: true, surface: "system_prompt" });
		});

		test("without a live declaration the system prompt and exposure journal are unchanged", async () => {
			const root = await bind(allOff);
			await root.start();
			expect(await root.beforeAgentStart([BASE_PROMPT, armText.current])).toBeUndefined();
			expect(await root.nextContext()).toBeUndefined();
			await root.providerRequest({ system: [BASE_PROMPT, armText.current] });
			expect(liveExposures(root)).toEqual([]);
		});

		test("a child uses its root's claim even when its own session has a different one", async () => {
			const rootId = id(1);
			const childId = id(2);
			appendClaim(rootId, rewriteIssue);
			appendClaim(childId, currentIssue);
			const child = await bindLive(childId, { file: rootFile(rootId).replace(/\.jsonl$/, "/Worker.jsonl"), kind: "sub" });
			await child.start();
			expect(await observePrompt(child, rewriteIssue)).toBe("rewrite");
		});

		test("a resumed root reads its own persisted claim at Dispatch's default state path", async () => {
			dispatchState = join(directory, "dispatch");
			const rootId = id(1);
			appendClaim(rootId, rewriteIssue);
			const root = await bindLive(rootId, { defaultState: true });
			await root.start();
			expect(await observePrompt(root, rewriteIssue)).toBe("rewrite");
			const resumed = await bindLive(rootId, { defaultState: true, seed: root.entries, dispatchId: id(2) });
			await resumed.start();
			expect(await observePrompt(resumed, rewriteIssue)).toBe("rewrite");
		});

		test("switching sessions reads the new root's claim, and releasing it restores unenrolled current text", async () => {
			const firstId = id(1);
			const secondId = id(2);
			appendClaim(firstId, rewriteIssue);
			appendClaim(secondId, currentIssue);
			const root = await bindLive(firstId);
			await root.start();
			expect(await observePrompt(root, rewriteIssue)).toBe("rewrite");
			await root.switchTo({ id: secondId, file: rootFile(secondId), entries: [], kind: "main" });
			expect(await observePrompt(root, currentIssue)).toBe("current");
			appendClaim(secondId, currentIssue, null);
			expect(await observePrompt(root, null)).toBe("current");
		});

		test("a takeover recorded only in Dispatch changes the next prompt", async () => {
			const rootId = id(1);
			appendClaim(rootId, rewriteIssue);
			const root = await bindLive(rootId);
			await root.start();
			expect(await observePrompt(root, rewriteIssue)).toBe("rewrite");
			holders.set(rewriteIssue, id(2));
			expect(await observePrompt(root, null)).toBe("current");
		});

		test("a rewrite-bucket issue created before activation stays on current text", async () => {
			const rootId = id(1);
			appendClaim(rootId, rewriteIssue);
			const root = await bindLive(rootId, { createdAtByIssue: new Map([[rewriteIssue, "2026-09-30T23:59:59.999999Z"]]) });
			await root.start();
			expect(await observePrompt(root, null)).toBe("current");
		});

		test("two held claims are ambiguous; releasing the latest leaves the earlier claim held", async () => {
			const rootId = id(1);
			appendClaim(rootId, rewriteIssue);
			appendClaim(rootId, currentIssue);
			const root = await bindLive(rootId);
			await root.start();
			expect(await observePrompt(root, null)).toBe("current");
			appendClaim(rootId, currentIssue, null);
			expect(await observePrompt(root, rewriteIssue)).toBe("rewrite");
			appendClaim(rootId, rewriteIssue, null);
			expect(await observePrompt(root, null)).toBe("current");
		});
	});
});
