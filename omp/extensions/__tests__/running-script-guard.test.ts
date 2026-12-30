import { afterEach, describe, expect, mock, spyOn, test } from "bun:test";
import * as fs from "node:fs";
import * as fsp from "node:fs/promises";
import * as os from "node:os";
import * as path from "node:path";
import { setImmediate as nextTurn } from "node:timers/promises";

mock.module("@oh-my-pi/pi-natives", () => ({ editInspect: () => ({ paths: [] }) }));
process.env.OMP_RUNNING_SCRIPT_GUARD_MS = "60000";
const { default: runningScriptGuard } = await import("../running-script-guard");
delete process.env.OMP_RUNNING_SCRIPT_GUARD_MS;
const { default: guardAtDefaultDeadline } = await import("../running-script-guard?default-deadline");
process.env.OMP_RUNNING_SCRIPT_GUARD_MS = "500";
const { default: guardAtHalfSecond } = await import("../running-script-guard?half-second");
process.env.OMP_RUNNING_SCRIPT_GUARD_MS = "60000";
const SKIPPED = "running-script-guard: check took longer than its deadline; skipped";

type Handler = (event: unknown, ctx: unknown) => unknown;

const TAIL = Array.from({ length: 4_000 }, (_, i) => `echo line-${i}`);
const ORIGINAL = ["#!/bin/bash", "echo started", 'read -r _ < "$1"', ...TAIL, "echo AFTER-ORIGINAL", ""].join("\n");
const AS_WRITTEN = ["started", ...TAIL.map(line => line.slice(5)), "AFTER-ORIGINAL", ""].join("\n");
const NEW = "#!/bin/bash\n# written while the old version ran: padding padding padding padding\necho AFTER-NEW\n";

const roots: string[] = [];
const victims: Array<{ kill(): void; exitCode: number | null }> = [];
afterEach(() => {
	for (const proc of victims.splice(0)) if (proc.exitCode === null) proc.kill();
	for (const root of roots.splice(0)) fs.rmSync(root, { recursive: true, force: true });
});

function workdir(): string {
	const dir = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "running-script-guard-")));
	roots.push(dir);
	fs.writeFileSync(path.join(dir, "new.sh"), NEW);
	return dir;
}

async function run(dir: string, opts: { links?: boolean } = {}) {
	const script = path.join(dir, "victim.sh");
	fs.writeFileSync(script, ORIGINAL);
	fs.chmodSync(script, 0o755);
	if (opts.links) fs.linkSync(script, path.join(dir, "victim.link"));
	const fifo = path.join(dir, "go.fifo");
	expect(Bun.spawnSync(["mkfifo", fifo]).exitCode).toBe(0);
	const env: Record<string, string | undefined> = { ...process.env };
	delete env.OMPCODE;
	const proc = Bun.spawn(["bash", "victim.sh", fifo], { cwd: dir, env, stdout: "pipe", stderr: "pipe" });
	victims.push(proc);
	const reader = proc.stdout.getReader();
	const decoder = new TextDecoder();
	let out = "";
	while (!out.includes("started\n")) {
		const { value, done } = await reader.read();
		if (done) throw new Error(`victim exited early: ${out}`);
		out += decoder.decode(value);
	}
	return {
		pid: proc.pid,
		script,
		async finish(): Promise<string> {
			fs.writeFileSync(fifo, "go\n");
			for (;;) {
				const { value, done } = await reader.read();
				if (done) break;
				out += decoder.decode(value);
			}
			const err = await new Response(proc.stderr).text();
			await proc.exited;
			return out + err;
		},
	};
}

function guard(root: string, plugin = runningScriptGuard) {
	const handlers = new Map<string, Handler>();
	const logs: string[] = [];
	const pi = { on: (event: string, h: Handler) => handlers.set(event, h), logger: { debug: (message: string) => logs.push(message), warn() {} } };
	plugin(pi as never);
	const toolCall = (toolName: string, input: Record<string, unknown>, cwd = root) =>
		handlers.get("tool_call")?.({ type: "tool_call", toolName, toolCallId: "t1", input }, { cwd }) as Promise<{ block?: boolean; reason?: string } | undefined>;
	return {
		logs,
		toolCall,
		async bash(command: string, cwd = root) {
			const verdict = await toolCall("bash", { command }, cwd);
			if (verdict?.block) return { exitCode: -1, stderr: verdict.reason ?? "" };
			const done = Bun.spawnSync(["bash", "-c", `exec </dev/null\n${command}`], { cwd, timeout: 20_000 });
			return { exitCode: done.exitCode, stderr: done.stderr.toString() };
		},
	};
}

describe("a script another session's shell is running", () => {
	test.each([
		["the only name of its file", false],
		["one of two names of its file", true],
	])("is refused to omp's file tools, and its mode, file and bytes stay as they are, when the path is %s", async (_name, links) => {
		const dir = workdir();
		const g = guard(dir);
		const victim = await run(dir, { links });
		const before = fs.statSync(victim.script);
		const verdict = await g.toolCall("write", { path: "victim.sh", content: NEW }, dir);
		expect(verdict?.block).toBe(true);
		expect(verdict?.reason).toContain(`pid ${victim.pid}`);
		expect(verdict?.reason).toContain("write the new version to another name and `mv` it over victim.sh (a rename leaves the running copy reading the old file)");
		await g.bash("true", dir);
		const after = fs.statSync(victim.script);
		expect(after.mode & 0o7777).toBe(0o755);
		expect(after.ino).toBe(before.ino);
		expect(fs.readFileSync(victim.script, "utf8")).toBe(ORIGINAL);
		expect(await victim.finish()).toBe(AS_WRITTEN);
	}, 60_000);
});

function stall(ms: number): void {
	const end = performance.now() + ms;
	while (performance.now() < end) {}
}

function hangProcWalk() {
	return spyOn(fsp, "readdir").mockImplementation((() => Promise.withResolvers().promise) as never);
}

describe("the running-script guard's 2 s deadline", () => {
	test.each([
		["does not stall", 0],
		["stalls for 3.5 s, past the deadline,", 3_500],
	])("holds a refusal when omp's event loop %s while the check runs", async (_name, stallMs) => {
		const dir = workdir();
		const g = guard(dir, guardAtDefaultDeadline);
		const victim = await run(dir);
		const pending = g.toolCall("write", { path: "victim.sh", content: NEW }, dir);
		stall(stallMs);
		const verdict = await pending;
		expect({ block: verdict?.block, logs: g.logs }).toEqual({ block: true, logs: [] });
		expect(verdict?.reason).toContain(`pid ${victim.pid}`);
		expect(await victim.finish()).toBe(AS_WRITTEN);
	}, 30_000);

	test("lets the call through at the deadline when the /proc walk itself hangs", async () => {
		const dir = workdir();
		const g = guard(dir, guardAtDefaultDeadline);
		const victim = await run(dir);
		const hang = hangProcWalk();
		try {
			const start = performance.now();
			const verdict = await g.toolCall("write", { path: "victim.sh", content: NEW }, dir);
			const took = performance.now() - start;
			expect(verdict).toBeUndefined();
			expect(g.logs).toEqual([SKIPPED]);
			expect(took).toBeGreaterThanOrEqual(2_000);
			expect(took).toBeLessThan(3_000);
		} finally {
			hang.mockRestore();
		}
		expect(await victim.finish()).toBe(AS_WRITTEN);
	}, 30_000);
});

describe("a guard whose deadline is 0.5 s", () => {
	test("lets a hung walk through within five deadlines and one stall while omp's event loop keeps stalling", async () => {
		const dir = workdir();
		const g = guard(dir, guardAtHalfSecond);
		const hang = hangProcWalk();
		try {
			const start = performance.now();
			let took: number | undefined;
			const pending = g.toolCall("write", { path: "victim.sh", content: NEW }, dir).finally(() => {
				took = performance.now() - start;
			});
			while (took === undefined) {
				stall(1_000);
				await nextTurn();
			}
			expect(await pending).toBeUndefined();
			expect(g.logs).toEqual([SKIPPED]);
			expect(took).toBeLessThan(5 * 500 + 1_000);
		} finally {
			hang.mockRestore();
		}
	}, 30_000);
});
