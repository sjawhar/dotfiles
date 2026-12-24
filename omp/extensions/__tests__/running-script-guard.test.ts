import { afterEach, describe, expect, mock, test } from "bun:test";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";

mock.module("@oh-my-pi/pi-natives", () => ({ editInspect: () => ({ paths: [] }) }));
// The bound on a wait for a /proc walk; this box's walks can take seconds under load.
process.env.OMP_RUNNING_SCRIPT_GUARD_MS = "60000";
// Loaded after the mock and the bound: the guard imports pi-natives, which `bun test` does not
// resolve outside omp, and reads the bound when it loads.
const { default: runningScriptGuard } = await import("../running-script-guard");

type Handler = (event: unknown, ctx: unknown) => unknown;

// The run pauses on a fifo after line 3; the 4,000 lines after it are well past what bash reads from
// its script at a time, so it must read the file again after any write made during the pause.
const TAIL = Array.from({ length: 4_000 }, (_, i) => `echo line-${i}`);
const ORIGINAL = ["#!/bin/bash", "echo started", 'read -r _ < "$1"', ...TAIL, "echo AFTER-ORIGINAL", ""].join("\n");
const AS_WRITTEN = ["started", ...TAIL.map(line => line.slice(5)), "AFTER-ORIGINAL", ""].join("\n");
const NEW = "#!/bin/bash\n# written while the old version ran: padding padding padding padding\necho AFTER-NEW\n";

const roots: string[] = [];
const victims: Array<{ kill(): void; exitCode: number | null }> = [];
afterEach(() => {
	// A test that failed before releasing its run leaves bash blocked on the fifo.
	for (const proc of victims.splice(0)) if (proc.exitCode === null) proc.kill();
	// rm needs only the directory writable, so a script left read-only goes too.
	for (const root of roots.splice(0)) fs.rmSync(root, { recursive: true, force: true });
});

/** A fresh directory with new.sh (NEW). */
function workdir(): string {
	const dir = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "running-script-guard-")));
	roots.push(dir);
	fs.writeFileSync(path.join(dir, "new.sh"), NEW);
	return dir;
}

/** victim.sh, run by bash until `finish` releases it. `links` gives the file a second name. */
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
	// "started" is printed after bash opened its script and before it blocks on the fifo.
	while (!out.includes("started\n")) {
		const { value, done } = await reader.read();
		if (done) throw new Error(`victim exited early: ${out}`);
		out += decoder.decode(value);
	}
	return {
		pid: proc.pid,
		script,
		/** Lets the run go on, and returns everything it printed, stderr after stdout. */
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

/** The guard on a fake `pi`. */
function guard(root: string) {
	const handlers = new Map<string, Handler>();
	const pi = { on: (event: string, h: Handler) => handlers.set(event, h), logger: { debug() {}, warn() {} } };
	runningScriptGuard(pi as never);
	const toolCall = (toolName: string, input: Record<string, unknown>, cwd = root) =>
		handlers.get("tool_call")?.({ type: "tool_call", toolName, toolCallId: "t1", input }, { cwd }) as Promise<{ block?: boolean; reason?: string } | undefined>;
	return {
		toolCall,
		/** A bash tool call as omp runs it: the guard's tool_call handler, then the command. */
		async bash(command: string, cwd = root) {
			const verdict = await toolCall("bash", { command }, cwd);
			if (verdict?.block) return { exitCode: -1, stderr: verdict.reason ?? "" };
			const done = Bun.spawnSync(["bash", "-c", `exec </dev/null\n${command}`], { cwd, timeout: 20_000 });
			return { exitCode: done.exitCode, stderr: done.stderr.toString() };
		},
	};
}

// 2026-11-01: guard passes of omp processes outside another lane's process tree took the write bits
// of the driver.sh its test harness had written in a fresh mkdtemp directory and was running
// (0644 -> 0444, the same inode); the bits outlived the run and the harness's next write failed with
// PermissionError. Measured from a third lane's scratch, 5 of 24 runs flipped and 0 of 24 on a
// never-run decoy with the same bytes beside it: the selector (any shell carrying the inherited
// OMPCODE=1), not the path, chose the file. The same day a pass put scripts/agent-session's bytes
// at shims/omp and shims/knives's at shims/gh. None of these files was written by omp.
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
