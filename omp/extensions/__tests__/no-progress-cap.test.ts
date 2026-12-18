import { afterEach, describe, expect, mock, test } from "bun:test";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { DEFAULT_RULES, ompModules } from "./omp-interceptor";

// The running-script guard imports pi-natives, and the experiments entry imports pi-ai and omp's
// interceptor modules; none resolves outside omp. These are the stand-ins the guard's and the
// entry's own tests use.
mock.module("@oh-my-pi/pi-natives", () => ({ editInspect: () => ({ paths: [] }) }));
mock.module("@oh-my-pi/pi-ai", () => ({ completeSimple: async () => undefined, retryTransientCompletion: (run: () => unknown) => run() }));
mock.module("@oh-my-pi/pi-coding-agent/exec/settings", () => ({ cfgBashInterceptorEnabled: { override() {} }, cfgBashInterceptorPatterns: { get: () => DEFAULT_RULES } }));
mock.module("@oh-my-pi/pi-coding-agent/tools/bash-interceptor", () => ompModules.interceptor);
mock.module("@oh-my-pi/pi-coding-agent/tools/shell-tokenize", () => ompModules.tokenize);
// The bound on a wait for a /proc walk; this box's walks can take seconds under load.
process.env.OMP_RUNNING_SCRIPT_GUARD_MS = "60000";
// Imported after the mocks and the bound, which must be in place before these modules load.
const { createRunningScriptGuard } = await import("../running-script-guard");
const { createDecisionReviewGate, LEAD_SESSION_ID, METHOD_SESSIONS } = await import("../decision-review-gate");
const { createPathGuard } = await import("../path-guard-core");
const { default: experiments } = await import("../experiments/index");
const { NO_PROGRESS_LIMIT, NO_PROGRESS_MESSAGE } = await import("../no-progress-cap");

type Handler = (event: unknown, ctx: unknown) => unknown;
type Extension = (pi: never) => void;
type Call = { toolName: string; input: Record<string, unknown> };
/** One model reply; `steer` puts a message from outside the session after its results, before the next request. */
type Reply = { text?: string; calls: Call[]; steer?: boolean };
type Message = { role: string; content: unknown; toolCallId?: string; steering?: boolean };

const cleanups: Array<() => void> = [];
afterEach(() => {
	for (const cleanup of cleanups.splice(0).reverse()) cleanup();
});

let sessions = 0;

/**
 * One omp session with `extensions` bound to it as omp binds them, each to its own `pi`, every
 * handler kept in registration order. `run` plays scripted replies through the order of omp's agent
 * loop (agent-loop.ts at the pinned release, 10ddcaea): the `context` hook before each request,
 * which ends the run when a handler aborted it; then the reply; every call's `tool_call` handlers,
 * where the first block wins and the call's result is the reason; then each call that was not
 * blocked runs and gets its `tool_result`. A reply with no call ends the run, as a final answer does.
 */
async function session(extensions: Extension[], opts: { id?: string; file?: string; cwd?: string } = {}) {
	const id = opts.id ?? `session-${++sessions}`;
	const handlers = new Map<string, Handler[]>();
	const notices: string[] = [];
	const queued: Array<{ message: { customType: string; content: string }; options: { deliverAs?: string } }> = [];
	const entries: unknown[] = [];
	let aborted = false;
	const ctx = {
		cwd: opts.cwd ?? "/work",
		agent: { kind: "main", id: "main" },
		hasUI: false,
		ui: { notify: (message: string) => void notices.push(message) },
		abort: () => {
			aborted = true;
		},
		sessionManager: {
			getSessionId: () => id,
			getSessionFile: () => opts.file ?? `/s/-work/2026-12-18T00-00-00-000Z_${id}.jsonl`,
			getEntries: () => entries,
			getBranch: () => [],
		},
	};
	for (const bind of extensions) {
		bind({
			on: (event: string, handler: Handler) => handlers.set(event, [...(handlers.get(event) ?? []), handler]),
			logger: { debug() {}, warn() {}, error() {} },
			appendEntry: (customType: string, data: unknown) => entries.push({ type: "custom", customType, data }),
			sendMessage: async (message: (typeof queued)[number]["message"], options: (typeof queued)[number]["options"]) => void queued.push({ message, options }),
			typebox: { Type: {} },
			pi: { settings: {} },
			getActiveTools: () => ["bash", "read", "grep", "glob", "edit", "write"],
		} as never);
	}
	const emit = async (event: string, payload: unknown) => {
		for (const handler of handlers.get(event) ?? []) await handler(payload, ctx);
	};
	const toolCall = async (event: unknown) => {
		for (const handler of handlers.get("tool_call") ?? []) {
			const verdict = (await handler(event, ctx)) as { block?: boolean; reason?: string } | undefined;
			if (verdict?.block) return verdict;
		}
		return undefined;
	};
	await emit("session_start", { type: "session_start" });
	let ids = 0;
	return {
		notices,
		queued,
		async run(replies: Reply[]) {
			const messages: Message[] = [{ role: "user", content: "go" }];
			const results: string[] = [];
			let requests = 0;
			for (;;) {
				await emit("context", { type: "context", messages: [...messages] });
				if (aborted) break;
				const reply = replies[requests++] ?? { text: "Done.", calls: [] };
				const calls = reply.calls.map(call => ({ ...call, toolCallId: `${id}-call-${++ids}` }));
				const content = [
					...(reply.text === undefined ? [] : [{ type: "text", text: reply.text }]),
					...calls.map(call => ({ type: "toolCall", id: call.toolCallId, name: call.toolName, arguments: call.input })),
				];
				messages.push({ role: "assistant", content });
				if (calls.length === 0) break;
				const verdicts = [];
				for (const call of calls) verdicts.push(await toolCall({ type: "tool_call", ...call }));
				for (const [index, call] of calls.entries()) {
					const verdict = verdicts[index];
					let text = `ran ${call.toolName}`;
					if (verdict?.block) text = verdict.reason ?? "";
					else await emit("tool_result", { type: "tool_result", ...call, content: [{ type: "text", text }], isError: false });
					results.push(verdict?.block ? "refused" : "ran");
					messages.push({ role: "toolResult", toolCallId: call.toolCallId, content: [{ type: "text", text }] });
				}
				if (reply.steer) messages.push({ role: "user", content: "a message from outside", steering: true });
			}
			return { requests, aborted, results };
		},
	};
}

const repeat = (n: number, reply: (place: number) => Reply): Reply[] => Array.from({ length: n }, (_, place) => reply(place));

/** A fresh directory, removed after the test. */
function scratch(): string {
	const dir = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "no-progress-cap-")));
	cleanups.push(() => fs.rmSync(dir, { recursive: true, force: true }));
	return dir;
}

/** A bash process running `victim.sh` in `dir`, held on a fifo until the test ends. */
async function runningScript(dir: string): Promise<string> {
	const script = path.join(dir, "victim.sh");
	fs.writeFileSync(script, `#!/bin/bash\necho started\nread -r _ < "$1"\necho done\n`);
	const fifo = path.join(dir, "go.fifo");
	expect(Bun.spawnSync(["mkfifo", fifo]).exitCode).toBe(0);
	const env: Record<string, string | undefined> = { ...process.env };
	// The guards of omp sessions this box started before 2026-11-01 act on shells that carry it.
	delete env.OMPCODE;
	const proc = Bun.spawn(["bash", "victim.sh", fifo], { cwd: dir, env, stdout: "pipe" });
	cleanups.push(() => proc.kill());
	const reader = proc.stdout.getReader();
	let out = "";
	while (!out.includes("started\n")) {
		const { value, done } = await reader.read();
		if (done) throw new Error(`victim exited early: ${out}`);
		out += new TextDecoder().decode(value);
	}
	return script;
}

/** The experiments entry with every gated feature off except those in `on`, its gates read at binding. */
function experimentsWith(on: Record<string, string>): Extension {
	const saved = { ...process.env };
	const off = { OMP_EXPERIMENT_SELFCOMPACT: "off", OMP_EXPERIMENT_PROACTIVE_MEMORY: "off", OMP_EXPERIMENT_SKILL_GATE: "off", OMP_EXPERIMENT_JUDGE_LOG: "off", OMP_EXPERIMENT_RULES_REFRESH: "off" };
	return pi => {
		Object.assign(process.env, off, on);
		try {
			experiments(pi);
		} finally {
			for (const name of Object.keys(process.env)) if (!(name in saved)) delete process.env[name];
			Object.assign(process.env, saved);
		}
	};
}

const PATH_GUARD = createPathGuard({ HOME: "/home/u", SCHED_ALLOW_WRITE: "/work/out" }, (_tool, input) => (typeof input.path === "string" ? [input.path] : []), "/launch");
const OUTSIDE: Call = { toolName: "write", input: { path: "/elsewhere/notes.md", content: "x" } };
const INSIDE: Call = { toolName: "write", input: { path: "/work/out/notes.md", content: "x" } };
const GH: Call = { toolName: "bash", input: { command: "gh pr create --fill" } };

type Case = { name: string; setup(): Promise<{ extensions: Extension[]; call: Call; shown: string; opts?: Parameters<typeof session>[1] }> };
const CASES: Case[] = [
	{
		name: "running-script guard",
		async setup() {
			const dir = scratch();
			const script = await runningScript(dir);
			const guard = createRunningScriptGuard({ stateDir: path.join(dir, "state"), passIntervalMs: 60_000, passWaitMs: 0 });
			return { extensions: [guard], call: { toolName: "write", input: { path: script, content: "echo new\n" } }, shown: `write \`${script}\``, opts: { cwd: dir } };
		},
	},
	{
		name: "decision-review gate",
		async setup() {
			const gate = createDecisionReviewGate({ reviewDir: path.join(scratch(), "reviews"), append: () => undefined });
			const message = "Owners write Lean in their own session from now on.";
			const call = { toolName: "write", input: { path: "xd://envoy_send", content: JSON.stringify({ session_id: METHOD_SESSIONS[0], message }) } };
			return { extensions: [gate], call, shown: "write `xd://envoy_send`", opts: { id: LEAD_SESSION_ID, file: `/s/-src-x/2026-10-21T17-57-29-198Z_${LEAD_SESSION_ID}.jsonl` } };
		},
	},
	{
		name: "path guard",
		async setup() {
			return { extensions: [PATH_GUARD], call: OUTSIDE, shown: "write `/elsewhere/notes.md`" };
		},
	},
	{
		name: "skill gate",
		async setup() {
			return { extensions: [experimentsWith({ OMP_EXPERIMENT_SKILL_GATE: "on" })], call: GH, shown: "bash `gh pr create --fill`" };
		},
	},
	{
		name: "bash gate",
		async setup() {
			return { extensions: [experimentsWith({})], call: { toolName: "bash", input: { command: "cat notes.txt" } }, shown: "bash `cat notes.txt`" };
		},
	},
];

describe("30 replies in a row whose one call an extension refuses", () => {
	test.each(CASES.map(c => [c.name, c] as const))(
		"%s: the model is asked 8 times, then the turn ends with a warning naming the extension and the call",
		async (name, c) => {
			const { extensions, call, shown, opts } = await c.setup();
			const s = await session(extensions, opts);
			const run = await s.run(repeat(30, () => ({ calls: [call] })));
			expect({ requests: run.requests, aborted: run.aborted }).toEqual({ requests: NO_PROGRESS_LIMIT, aborted: true });
			expect(run.results).toEqual(Array(NO_PROGRESS_LIMIT).fill("refused"));
			expect(s.notices).toEqual([expect.stringContaining(`the ${name} refused ${shown}, the ${NO_PROGRESS_LIMIT}th reply in a row`)]);
			expect(s.queued).toEqual([{ message: expect.objectContaining({ customType: NO_PROGRESS_MESSAGE, content: expect.stringContaining(`the ${name} refused ${shown}`) }), options: { deliverAs: "nextTurn" } }]);
		},
		120_000,
	);
});

describe("what keeps the run going", () => {
	test("a single refusal still lets the model try again: the corrected call runs", async () => {
		const s = await session([PATH_GUARD]);
		const run = await s.run([{ calls: [OUTSIDE] }, { calls: [INSIDE] }]);
		expect(run).toEqual({ requests: 3, aborted: false, results: ["refused", "ran"] });
	});

	test("7 refusals in a row change nothing: the 8th reply is asked for, and its call runs", async () => {
		const s = await session([PATH_GUARD]);
		const run = await s.run([...repeat(NO_PROGRESS_LIMIT - 1, () => ({ calls: [OUTSIDE] })), { calls: [INSIDE] }]);
		expect(run).toEqual({ requests: NO_PROGRESS_LIMIT + 1, aborted: false, results: [...Array(NO_PROGRESS_LIMIT - 1).fill("refused"), "ran"] });
		expect(s.notices).toEqual([]);
	});

	test("a tool that runs between refusals starts the count again: 30 replies, a call that runs after every 7 refused, never stop", async () => {
		const s = await session([PATH_GUARD]);
		const run = await s.run(repeat(30, place => ({ calls: [place % NO_PROGRESS_LIMIT === NO_PROGRESS_LIMIT - 1 ? INSIDE : OUTSIDE] })));
		expect({ requests: run.requests, aborted: run.aborted }).toEqual({ requests: 31, aborted: false });
	});

	test("a call that runs beside a refused one in the same reply is progress", async () => {
		const s = await session([PATH_GUARD]);
		const run = await s.run(repeat(30, () => ({ calls: [OUTSIDE, INSIDE] })));
		expect({ requests: run.requests, aborted: run.aborted }).toEqual({ requests: 31, aborted: false });
	});

	test("visible text in each reply is progress; zero-width text is not", async () => {
		const shown = await (await session([PATH_GUARD])).run(repeat(30, () => ({ text: "The write was refused; trying again.", calls: [OUTSIDE] })));
		expect({ requests: shown.requests, aborted: shown.aborted }).toEqual({ requests: 31, aborted: false });
		const hidden = await (await session([PATH_GUARD])).run(repeat(30, () => ({ text: "\u200b \n", calls: [OUTSIDE] })));
		expect({ requests: hidden.requests, aborted: hidden.aborted }).toEqual({ requests: NO_PROGRESS_LIMIT, aborted: true });
	});

	test("a message from outside after every 7 refused replies starts the count again", async () => {
		const s = await session([PATH_GUARD]);
		const run = await s.run(repeat(30, place => ({ calls: [OUTSIDE], steer: place % NO_PROGRESS_LIMIT === NO_PROGRESS_LIMIT - 2 })));
		expect({ requests: run.requests, aborted: run.aborted }).toEqual({ requests: 31, aborted: false });
	});
});

describe("one count per session", () => {
	test("refusals by different extensions in turn are one run, and the warning names the last", async () => {
		const s = await session([PATH_GUARD, experimentsWith({ OMP_EXPERIMENT_SKILL_GATE: "on" })]);
		const run = await s.run(repeat(30, place => ({ calls: [place % 2 === 0 ? OUTSIDE : GH] })));
		expect({ requests: run.requests, aborted: run.aborted }).toEqual({ requests: NO_PROGRESS_LIMIT, aborted: true });
		expect(s.notices).toEqual([expect.stringContaining("the skill gate refused bash `gh pr create --fill`")]);
	});

	test("another session's refusals do not count toward this session's", async () => {
		const first = await session([PATH_GUARD]);
		expect(await first.run(repeat(NO_PROGRESS_LIMIT - 1, () => ({ calls: [OUTSIDE] })))).toMatchObject({ requests: NO_PROGRESS_LIMIT, aborted: false });
		const second = await session([PATH_GUARD]);
		expect(await second.run([{ calls: [OUTSIDE] }, { calls: [INSIDE] }])).toEqual({ requests: 3, aborted: false, results: ["refused", "ran"] });
	});
});
