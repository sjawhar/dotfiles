import { afterAll, afterEach, describe, expect, mock, spyOn, test } from "bun:test";
import * as fs from "node:fs";
import * as fsp from "node:fs/promises";
import * as os from "node:os";
import * as path from "node:path";
import { setImmediate as nextTurn } from "node:timers/promises";

mock.module("@oh-my-pi/pi-natives", () => ({ editInspect: () => ({ paths: [] }) }));
process.env.OMP_RUNNING_SCRIPT_GUARD_MS = "60000";
const { default: runningScriptGuard } = await import("../running-script-guard");
const SKIPPED = "running-script-guard: check took longer than its deadline; skipped";
const BAD_SETTING = "running-script-guard: OMP_RUNNING_SCRIPT_GUARD_MS is not a positive finite number of milliseconds; using the 2000 ms default";
const LATE = "the check finished after omp's 30 s handler deadline; a late answer does not authorize a write; retry";
const LATE_LOG = "running-script-guard: check finished after omp's handler deadline; refused";
const unconfirmed = (file: string, pid: number) => `could not confirm the shell holding ${file} (pid ${pid}) has exited`;

async function guardWithSetting(setting: string | undefined): Promise<typeof runningScriptGuard> {
	if (setting === undefined) delete process.env.OMP_RUNNING_SCRIPT_GUARD_MS;
	else process.env.OMP_RUNNING_SCRIPT_GUARD_MS = setting;
	const { default: plugin } = await import(`../running-script-guard?setting=${encodeURIComponent(setting ?? "unset")}`);
	process.env.OMP_RUNNING_SCRIPT_GUARD_MS = "60000";
	return plugin;
}
const guardAtDefaultDeadline = await guardWithSetting(undefined);

const realSetInterval = globalThis.setInterval;
const realClearInterval = globalThis.clearInterval;
const armedTicks = new Set<unknown>();
const tickSpies = [
	spyOn(globalThis, "setInterval").mockImplementation(((...args: Parameters<typeof setInterval>) => {
		const tick = realSetInterval(...args);
		armedTicks.add(tick);
		return tick;
	}) as never),
	spyOn(globalThis, "clearInterval").mockImplementation(((tick: Parameters<typeof clearInterval>[0]) => {
		armedTicks.delete(tick);
		realClearInterval(tick);
	}) as never),
];
afterAll(() => {
	for (const spy of tickSpies) spy.mockRestore();
});

type Handler = (event: unknown, ctx: unknown) => unknown;

const TAIL = Array.from({ length: 4_000 }, (_, i) => `echo line-${i}`);
const ORIGINAL = ["#!/bin/bash", "echo started", 'read -r _ < "$1"', ...TAIL, "echo AFTER-ORIGINAL", ""].join("\n");
const AS_WRITTEN = ["started", ...TAIL.map(line => line.slice(5)), "AFTER-ORIGINAL", ""].join("\n");
const NEW = "#!/bin/bash\n# written while the old version ran: padding padding padding padding\necho AFTER-NEW\n";
const SHORT = ["#!/bin/bash", "echo started", 'read -r _ < "$1"', "echo AFTER-ORIGINAL", ""].join("\n");
const SHORT_AS_WRITTEN = "started\nAFTER-ORIGINAL\n";

const roots: string[] = [];
const victims: Array<{ kill(): void; exitCode: number | null }> = [];
const fsSpies: Array<{ mockRestore(): void }> = [];
afterEach(() => {
	for (const spy of fsSpies.splice(0)) spy.mockRestore();
	for (const proc of victims.splice(0)) if (proc.exitCode === null) proc.kill();
	for (const root of roots.splice(0)) fs.rmSync(root, { recursive: true, force: true });
});

function workdir(): string {
	const dir = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "running-script-guard-")));
	roots.push(dir);
	fs.writeFileSync(path.join(dir, "new.sh"), NEW);
	return dir;
}

async function run(dir: string, opts: { links?: boolean; short?: boolean } = {}) {
	const script = path.join(dir, "victim.sh");
	fs.writeFileSync(script, opts.short ? SHORT : ORIGINAL);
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
	const exited = async (): Promise<string> => {
		for (;;) {
			const { value, done } = await reader.read();
			if (done) break;
			out += decoder.decode(value);
		}
		const err = await new Response(proc.stderr).text();
		await proc.exited;
		return out + err;
	};
	return {
		pid: proc.pid,
		script,
		fifo,
		exited,
		async finish(): Promise<string> {
			fs.writeFileSync(fifo, "go\n");
			return exited();
		},
	};
}

function guard(root: string, plugin = runningScriptGuard) {
	const handlers = new Map<string, Handler>();
	const logs: string[] = [];
	const warnings: string[] = [];
	const pi = {
		on: (event: string, h: Handler) => handlers.set(event, h),
		logger: { debug: (message: string) => logs.push(message), warn: (message: string) => warnings.push(message) },
	};
	plugin(pi as never);
	const toolCall = (toolName: string, input: Record<string, unknown>, cwd = root) =>
		handlers.get("tool_call")?.({ type: "tool_call", toolName, toolCallId: "t1", input }, { cwd }) as Promise<{ block?: boolean; reason?: string } | undefined>;
	return {
		logs,
		warnings,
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

function procState(pid: number): string {
	try {
		return fs.readFileSync(`/proc/${pid}/stat`, "utf8").replace(/^.*\) /s, "").split(" ")[0] ?? "";
	} catch {
		return "gone";
	}
}

function hangProcWalk(): void {
	fsSpies.push(spyOn(fsp, "readdir").mockImplementation((() => Promise.withResolvers().promise) as never));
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
		expect({ block: verdict?.block, logs: g.logs, warnings: g.warnings, armed: armedTicks.size }).toEqual({ block: true, logs: [], warnings: [], armed: 0 });
		expect(verdict?.reason).toContain(`pid ${victim.pid}`);
		expect(await victim.finish()).toBe(AS_WRITTEN);
	}, 30_000);

	test("lets the call through at the deadline when the /proc walk itself hangs", async () => {
		const dir = workdir();
		const g = guard(dir, guardAtDefaultDeadline);
		const victim = await run(dir);
		hangProcWalk();
		const start = performance.now();
		const pending = g.toolCall("write", { path: "victim.sh", content: NEW }, dir);
		expect(armedTicks.size).toBe(1);
		const verdict = await pending;
		const took = performance.now() - start;
		expect({ block: verdict?.block, logs: g.logs, warnings: g.warnings, armed: armedTicks.size }).toEqual({ block: undefined, logs: [], warnings: [SKIPPED], armed: 0 });
		expect(took).toBeGreaterThanOrEqual(2_000);
		expect(took).toBeLessThan(3_000);
		expect(await victim.finish()).toBe(AS_WRITTEN);
	}, 30_000);

	test("lets the call through, and clears its tick, when the /proc walk fails", async () => {
		const dir = workdir();
		const g = guard(dir, guardAtDefaultDeadline);
		fsSpies.push(spyOn(fsp, "readdir").mockRejectedValue(new Error("EIO: injected") as never));
		const verdict = await g.toolCall("write", { path: "victim.sh", content: NEW }, dir);
		expect({ block: verdict?.block, logs: g.logs, armed: armedTicks.size }).toEqual({ block: undefined, logs: ["running-script-guard: check skipped"], armed: 0 });
	});
});

describe("a shell running the target, when omp's event loop stalls after the walk saw it", () => {
	test.each([
		["exits during the stall: its shell is a zombie or gone, so the call goes through", true],
		["keeps running through the stall: the call is refused", false],
	])("%s", async (_name, exits) => {
		const dir = workdir();
		const g = guard(dir, guardAtDefaultDeadline);
		const victim = await run(dir, { short: true });
		const realStat = fsp.stat;
		let state = "not reached";
		fsSpies.push(
			spyOn(fsp, "stat").mockImplementation(((file: string) => {
				if (file === victim.script) {
					if (exits) fs.writeFileSync(victim.fifo, "go\n");
					stall(3_500);
					state = procState(victim.pid);
				}
				return realStat(file);
			}) as never),
		);
		const verdict = await g.toolCall("write", { path: "victim.sh", content: NEW }, dir);
		expect({ state, block: verdict?.block, logs: g.logs, warnings: g.warnings, armed: armedTicks.size }).toEqual({
			state: exits ? expect.stringMatching(/^(Z|gone)$/) : "S",
			block: exits ? undefined : true,
			logs: [],
			warnings: [],
			armed: 0,
		});
		expect(await (exits ? victim.exited() : victim.finish())).toBe(SHORT_AS_WRITTEN);
	}, 30_000);
});

function holdsInode(pid: number, file: string): boolean {
	const { dev, ino } = fs.statSync(file);
	return fs.readdirSync(`/proc/${pid}/fd`).some(fd => {
		try {
			const st = fs.statSync(`/proc/${pid}/fd/${fd}`);
			return st.dev === dev && st.ino === ino;
		} catch {
			return false;
		}
	});
}

describe("a shell the walk saw running the target, when the guard looks at its descriptor a second time", () => {
	test.each([
		["and the second look finishes: the call is refused", false],
		["and the second look is still pending at the deadline: the call is refused as unconfirmed, and the shell's script stays as it is", true],
	])("%s", async (_name, delayed) => {
		const dir = workdir();
		const g = guard(dir, guardAtDefaultDeadline);
		const victim = await run(dir, { short: true });
		const realStat = fsp.stat;
		const reads = new Map<string, number>();
		fsSpies.push(
			spyOn(fsp, "stat").mockImplementation(((file: string) => {
				if (typeof file === "string" && file.startsWith(`/proc/${victim.pid}/fd/`)) {
					const n = (reads.get(file) ?? 0) + 1;
					reads.set(file, n);
					if (delayed && n === 2) return Promise.withResolvers().promise;
				}
				return realStat(file);
			}) as never),
		);
		const verdict = await g.toolCall("write", { path: "victim.sh", content: NEW }, dir);
		const live = { state: procState(victim.pid), holds: holdsInode(victim.pid, victim.script) };
		if (!verdict?.block) fs.writeFileSync(victim.script, NEW);
		const output = await victim.finish();
		expect({ live, rechecked: [...reads.values()].filter(n => n === 2).length, block: verdict?.block, reason: verdict?.reason, logs: g.logs, warnings: g.warnings, armed: armedTicks.size, output }).toEqual({
			live: { state: "S", holds: true },
			rechecked: 1,
			block: true,
			reason: expect.stringContaining(delayed ? unconfirmed(victim.script, victim.pid) : `${victim.script} is being run by pid ${victim.pid}`),
			logs: [],
			warnings: [],
			armed: 0,
			output: SHORT_AS_WRITTEN,
		});
	}, 30_000);
});

describe("a /proc walk that hangs before it ends", () => {
	test.each([
		["before it has seen the shell holding the target: the call goes through at the deadline, as on main", false],
		["after it has seen a live shell holding the target: the call is refused as unconfirmed, and the shell's script stays as it is", true],
	])("%s", async (_name, afterHolder) => {
		const dir = workdir();
		const g = guard(dir, guardAtDefaultDeadline);
		const victim = await run(dir, { short: true });
		const decoy = Bun.spawn(["bash", "-c", "sleep 30; exit 0"], { stdout: "ignore", stderr: "ignore" });
		victims.push(decoy);
		const hung = `/proc/${afterHolder ? decoy.pid : victim.pid}/fd`;
		const realReaddir = fsp.readdir;
		let reached = 0;
		fsSpies.push(
			spyOn(fsp, "readdir").mockImplementation(((file: string) => {
				if (file !== hung) return realReaddir(file);
				reached++;
				return Promise.withResolvers().promise;
			}) as never),
		);
		const verdict = await g.toolCall("write", { path: "victim.sh", content: NEW }, dir);
		const live = { state: procState(victim.pid), holds: holdsInode(victim.pid, victim.script) };
		if (afterHolder && !verdict?.block) fs.writeFileSync(victim.script, NEW);
		const output = await victim.finish();
		expect({ live, reached, block: verdict?.block, reason: verdict?.reason, logs: g.logs, warnings: g.warnings, armed: armedTicks.size, output }).toEqual({
			live: { state: "S", holds: true },
			reached: 1,
			block: afterHolder ? true : undefined,
			reason: afterHolder ? expect.stringContaining(unconfirmed(victim.script, victim.pid)) : undefined,
			logs: [],
			warnings: afterHolder ? [] : [SKIPPED],
			armed: 0,
			output: SHORT_AS_WRITTEN,
		});
	}, 30_000);
});

describe("the OMP_RUNNING_SCRIPT_GUARD_MS setting", () => {
	test("at 8 s still lets a hung walk through within the 10 s cap and one stall, before omp's 30 s handler timeout, while omp's event loop keeps stalling", async () => {
		const dir = workdir();
		const g = guard(dir, await guardWithSetting("8000"));
		hangProcWalk();
		const start = performance.now();
		let took: number | undefined;
		const pending = g.toolCall("write", { path: "victim.sh", content: NEW }, dir).finally(() => {
			took = performance.now() - start;
		});
		while (took === undefined && performance.now() - start < 30_000) {
			stall(1_000);
			await nextTurn();
		}
		expect(took ?? Number.POSITIVE_INFINITY).toBeLessThan(10_000 + 1_000 + 500);
		const verdict = await pending;
		expect({ block: verdict?.block, logs: g.logs, warnings: g.warnings, armed: armedTicks.size }).toEqual({ block: undefined, logs: [], warnings: [SKIPPED], armed: 0 });
	}, 60_000);

	test.each(["NaN", "-1", "0", "Infinity"])("of %s is rejected with one warning, and a hung walk goes through at the 2 s default", async setting => {
		const dir = workdir();
		const g = guard(dir, await guardWithSetting(setting));
		hangProcWalk();
		const start = performance.now();
		const verdict = await g.toolCall("write", { path: "victim.sh", content: NEW }, dir);
		const took = performance.now() - start;
		expect({ block: verdict?.block, logs: g.logs, warnings: g.warnings, armed: armedTicks.size }).toEqual({ block: undefined, logs: [], warnings: [BAD_SETTING, SKIPPED], armed: 0 });
		expect(took).toBeGreaterThanOrEqual(2_000);
		expect(took).toBeLessThan(3_000);
	}, 30_000);
});

describe("omp's 30 s tool-call handler deadline", () => {
	test.each([
		["does not stall: the hung walk goes through at the 8 s deadline", 0],
		["stalls 24.7 s from 6.5 s after the call, so the check ends past 30 s: the late answer is refused", 24_700],
	])("with the 8 s setting and a hung walk, when omp's event loop %s", async (_name, stallMs) => {
		const dir = workdir();
		const g = guard(dir, await guardWithSetting("8000"));
		hangProcWalk();
		const start = performance.now();
		const pending = g.toolCall("write", { path: "victim.sh", content: NEW }, dir);
		if (stallMs > 0) {
			await Bun.sleep(6_500);
			stall(stallMs);
		}
		const verdict = await pending;
		const took = performance.now() - start;
		expect({ block: verdict?.block, reason: verdict?.reason, logs: g.logs, warnings: g.warnings, armed: armedTicks.size }).toEqual(
			stallMs > 0
				? { block: true, reason: expect.stringContaining(LATE), logs: [], warnings: [LATE_LOG], armed: 0 }
				: { block: undefined, reason: undefined, logs: [], warnings: [SKIPPED], armed: 0 },
		);
		expect(took).toBeGreaterThanOrEqual(stallMs > 0 ? 30_000 : 8_000);
		expect(took).toBeLessThan(stallMs > 0 ? 33_000 : 10_500);
	}, 60_000);
});
