import { afterAll, afterEach, describe, expect, mock, spyOn, test } from "bun:test";
import * as fs from "node:fs";
import * as fsp from "node:fs/promises";
import * as os from "node:os";
import * as path from "node:path";
import { setImmediate as nextTurn } from "node:timers/promises";

mock.module("@oh-my-pi/pi-natives", () => ({ editInspect: () => ({ paths: [] }) }));
const { pathHooks } = await import("./omp-path-doubles");
process.env.OMP_RUNNING_SCRIPT_GUARD_MS = "60000";
const { default: runningScriptGuard } = await import("../running-script-guard");
const UNFINISHED_LOG = "running-script-guard: check could not finish before its deadline; refused";
const BAD_SETTING = "running-script-guard: OMP_RUNNING_SCRIPT_GUARD_MS is not a positive finite number of milliseconds; using the 2000 ms default";
const LATE = "the check finished after 30 s, the default of omp's tool-call handler deadline (setting extensionHandlers.toolCallTimeoutMs); a late answer does not authorize a write; retry";
const LATE_LOG = "running-script-guard: check finished after the default of omp's handler deadline; refused";
const UNCONFIRMED = "then could not finish verifying that the shell still holds it";
const unfinished = (file: string) => `The check of ${file} could not finish within its deadline`;
const runAsScript = (file: string, pid: number) => `${file} is being run as a script by pid ${pid}`;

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
type Verdict = { block?: boolean; reason?: string } | undefined;
type Victim = { pid: number; script: string; fifo: string; exited(): Promise<string>; finish(): Promise<string> };

const TAIL = Array.from({ length: 4_000 }, (_, i) => `echo line-${i}`);
const ORIGINAL = ["#!/bin/bash", "echo started", 'read -r _ < "$1"', ...TAIL, "echo AFTER-ORIGINAL", ""].join("\n");
const AS_WRITTEN = ["started", ...TAIL.map(line => line.slice(5)), "AFTER-ORIGINAL", ""].join("\n");
const NEW = "#!/bin/bash\n# written while the old version ran: padding padding padding padding\necho AFTER-NEW\n";
const SHORT = ["#!/bin/bash", "echo started", 'read -r _ < "$1"', "echo AFTER-ORIGINAL", ""].join("\n");
const SHORT_AS_WRITTEN = "started\nAFTER-ORIGINAL\n";
const ON_STDIN = ["echo started", 'read -r _ < "$GATE"', "echo AFTER-ORIGINAL", ""].join("\n");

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

async function run(dir: string, opts: { links?: boolean; short?: boolean; stdin?: boolean; launch?: (fifo: string) => string[] } = {}): Promise<Victim> {
	const script = path.join(dir, "victim.sh");
	fs.writeFileSync(script, opts.stdin ? ON_STDIN : opts.short ? SHORT : ORIGINAL);
	fs.chmodSync(script, 0o755);
	if (opts.links) fs.linkSync(script, path.join(dir, "victim.link"));
	const fifo = path.join(dir, "go.fifo");
	if (!fs.existsSync(fifo)) expect(Bun.spawnSync(["mkfifo", fifo]).exitCode).toBe(0);
	const env: Record<string, string | undefined> = { ...process.env, GATE: fifo };
	delete env.OMPCODE;
	const input = opts.stdin ? fs.openSync(script, "r") : undefined;
	const proc = Bun.spawn(opts.launch?.(fifo) ?? (opts.stdin ? ["bash"] : ["bash", "victim.sh", fifo]), { cwd: dir, env, stdin: input ?? "ignore", stdout: "pipe", stderr: "pipe" });
	if (input !== undefined) fs.closeSync(input);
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
	const handlers = new Map<string, Handler[]>();
	const logs: string[] = [];
	const warnings: string[] = [];
	const pi = {
		on: (event: string, h: Handler) => handlers.set(event, [...(handlers.get(event) ?? []), h]),
		logger: { debug: (message: string) => logs.push(message), warn: (message: string) => warnings.push(message) },
	};
	plugin(pi as never);
	const toolCall = (toolName: string, input: Record<string, unknown>, cwd = root, toolCallId = "t1") =>
		handlers.get("tool_call")?.[0]?.({ type: "tool_call", toolName, toolCallId, input }, { cwd }) as Promise<Verdict>;
	const toolResult = (toolName: string, input: Record<string, unknown>, text: string, toolCallId: string, isError = false) => {
		for (const h of handlers.get("tool_result") ?? []) h({ type: "tool_result", toolName, toolCallId, input, content: [{ type: "text", text }], isError }, { cwd: root });
	};
	return {
		logs,
		warnings,
		toolCall,
		toolResult,
		async bash(command: string, cwd = root) {
			const verdict = await toolCall("bash", { command }, cwd);
			if (verdict?.block) return { exitCode: -1, stderr: verdict.reason ?? "" };
			const done = Bun.spawnSync(["bash", "-c", `exec </dev/null\n${command}`], { cwd, timeout: 20_000 });
			return { exitCode: done.exitCode, stderr: done.stderr.toString() };
		},
	};
}

function stall(ms: number): void {
	const end = performance.now() + ms;
	while (performance.now() < end) {}
}

function startTicks(pid: number): number {
	return Number(fs.readFileSync(`/proc/${pid}/stat`, "utf8").replace(/^.*\) /s, "").split(" ")[19]);
}

function procState(pid: number): string {
	try {
		return fs.readFileSync(`/proc/${pid}/stat`, "utf8").replace(/^.*\) /s, "").split(" ")[0] ?? "";
	} catch {
		return "gone";
	}
}

function heldFd(pid: number, file: string): string | undefined {
	const { dev, ino } = fs.statSync(file);
	const fd = fs.readdirSync(`/proc/${pid}/fd`).find(fd => {
		try {
			const st = fs.statSync(`/proc/${pid}/fd/${fd}`);
			return st.dev === dev && st.ino === ino;
		} catch {
			return false;
		}
	});
	return fd === undefined ? undefined : `/proc/${pid}/fd/${fd}`;
}

function holdsInode(pid: number, file: string): boolean {
	return heldFd(pid, file) !== undefined;
}

function shellCopy(dir: string, name: string, mode = 0o755): string {
	const bin = path.join(dir, "bin");
	fs.mkdirSync(bin, { recursive: true });
	const copy = path.join(bin, name);
	fs.copyFileSync(fs.realpathSync(Bun.which("bash") ?? "/bin/bash"), copy);
	fs.chmodSync(copy, mode);
	return copy;
}

function exeOf(pid: number): string {
	try {
		return path.basename(fs.readlinkSync(`/proc/${pid}/exe`));
	} catch (error) {
		return (error as { code?: string }).code ?? "error";
	}
}

function hangProcWalk(): void {
	fsSpies.push(spyOn(fsp, "readdir").mockImplementation((() => Promise.withResolvers().promise) as never));
}

function eio(file: string): Error {
	return Object.assign(new Error(`EIO: injected i/o error, stat '${file}'`), { code: "EIO" });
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
		expect(verdict?.reason).toContain(runAsScript(victim.script, victim.pid));
		expect(verdict?.reason).toContain("write the new version to another name and `mv` it over victim.sh (a rename leaves the running copy reading the old file)");
		await g.bash("true", dir);
		const after = fs.statSync(victim.script);
		expect(after.mode & 0o7777).toBe(0o755);
		expect(after.ino).toBe(before.ino);
		expect(fs.readFileSync(victim.script, "utf8")).toBe(ORIGINAL);
		expect(await victim.finish()).toBe(AS_WRITTEN);
	}, 60_000);

	test("written through its other name is refused with both names, and the advice names the path the call asked for", async () => {
		const dir = workdir();
		const g = guard(dir, guardAtDefaultDeadline);
		const victim = await run(dir, { links: true, short: true });
		const verdict = await g.toolCall("write", { path: "victim.link", content: NEW }, dir);
		if (!verdict?.block) fs.writeFileSync(path.join(dir, "victim.link"), NEW);
		expect({ block: verdict?.block, output: await victim.finish() }).toEqual({ block: true, output: SHORT_AS_WRITTEN });
		expect(verdict?.reason).toContain(`${dir}/victim.link is another name for ${victim.script}: same device and inode.`);
		expect(verdict?.reason).toContain("`mv` it over victim.link (a rename leaves the running copy reading the old file)");
	}, 30_000);
});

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

	test("refuses at the deadline, saying the check could not finish, when the /proc walk itself hangs", async () => {
		const dir = workdir();
		const g = guard(dir, guardAtDefaultDeadline);
		const victim = await run(dir);
		hangProcWalk();
		const start = performance.now();
		const pending = g.toolCall("write", { path: "victim.sh", content: NEW }, dir);
		const armedAtEntry = armedTicks.size;
		const verdict = await pending;
		const took = performance.now() - start;
		expect({ armedAtEntry, block: verdict?.block, reason: verdict?.reason, logs: g.logs, warnings: g.warnings, armed: armedTicks.size }).toEqual({
			armedAtEntry: 1,
			block: true,
			reason: expect.stringContaining(unfinished(victim.script)),
			logs: [],
			warnings: [UNFINISHED_LOG],
			armed: 0,
		});
		expect(took).toBeGreaterThanOrEqual(2_000);
		expect(took).toBeLessThan(3_000);
		expect(await victim.finish()).toBe(AS_WRITTEN);
	}, 30_000);

	test("refuses, and clears its tick, when the /proc listing fails", async () => {
		const dir = workdir();
		const g = guard(dir, guardAtDefaultDeadline);
		fs.writeFileSync(path.join(dir, "victim.sh"), SHORT);
		fsSpies.push(spyOn(fsp, "readdir").mockRejectedValue(Object.assign(new Error("EIO: injected"), { code: "EIO" }) as never));
		const verdict = await g.toolCall("write", { path: "victim.sh", content: NEW }, dir);
		expect({ block: verdict?.block, reason: verdict?.reason, logs: g.logs, armed: armedTicks.size }).toEqual({
			block: true,
			reason: expect.stringContaining(`The check could not tell whether a shell holds ${dir}/victim.sh: the /proc listing failed (EIO: EIO: injected).`),
			logs: [],
			armed: 0,
		});
	});

	test("lets a new file through without waiting for the deadline when no shell holds anything", async () => {
		const dir = workdir();
		const g = guard(dir, guardAtDefaultDeadline);
		const start = performance.now();
		const verdict = await g.toolCall("write", { path: "brand-new.sh", content: NEW }, dir);
		expect({ block: verdict?.block, logs: g.logs, warnings: g.warnings, armed: armedTicks.size }).toEqual({ block: undefined, logs: [], warnings: [], armed: 0 });
		expect(performance.now() - start).toBeLessThan(2_000);
	}, 30_000);
});

describe("a shell running the target, when omp's event loop stalls after the walk saw it", () => {
	test.each([
		["exits during the stall: its shell is a zombie or gone, so the call goes through", true],
		["keeps running through the stall: the call is refused", false],
	])("%s", async (_name, exits) => {
		const dir = workdir();
		const g = guard(dir, guardAtDefaultDeadline);
		const victim = await run(dir, { short: true });
		const link = heldFd(victim.pid, victim.script);
		const realStat = fsp.stat;
		let state = "not reached";
		let reads = 0;
		fsSpies.push(
			spyOn(fsp, "stat").mockImplementation(((file: string) => {
				if (file === link && ++reads === 2) {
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

describe("a shell the walk saw running the target, when every later look at its descriptor", () => {
	test.each([
		["finishes: the call is refused", "finishes"],
		["is still pending at the deadline: the call is refused as unconfirmed, and the shell's script stays as it is", "pending"],
		["fails with EIO: the error does not clear the shell, and the call is refused", "fails"],
	])("%s", async (_name, later) => {
		const dir = workdir();
		const g = guard(dir, guardAtDefaultDeadline);
		const victim = await run(dir, { short: true });
		const link = heldFd(victim.pid, victim.script);
		const realStat = fsp.stat;
		let reads = 0;
		fsSpies.push(
			spyOn(fsp, "stat").mockImplementation(((file: string) => {
				if (file === link && ++reads >= 2) {
					if (later === "pending") return Promise.withResolvers().promise;
					if (later === "fails") return Promise.reject(eio(file));
				}
				return realStat(file);
			}) as never),
		);
		const verdict = await g.toolCall("write", { path: "victim.sh", content: NEW }, dir);
		const live = { state: procState(victim.pid), holds: holdsInode(victim.pid, victim.script) };
		if (!verdict?.block) fs.writeFileSync(victim.script, NEW);
		const output = await victim.finish();
		expect({ live, looked: reads >= 2, block: verdict?.block, logs: g.logs, armed: armedTicks.size, output }).toEqual({
			live: { state: "S", holds: true },
			looked: true,
			block: true,
			logs: [],
			armed: 0,
			output: SHORT_AS_WRITTEN,
		});
		if (later === "finishes") expect(verdict?.reason).toContain(runAsScript(victim.script, victim.pid));
		else expect(verdict?.reason).toContain(UNCONFIRMED);
		if (later === "fails") expect(verdict?.reason).toContain(`its second look failed (stat ${link}: EIO:`);
	}, 30_000);
});

describe("a /proc walk that hangs before it ends", () => {
	test.each([
		["before it has seen the shell holding the target: the call is refused at the deadline as unfinished", false],
		["after it has seen a live shell holding the target: the call is refused with that shell, and the shell's script stays as it is", true],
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
		if (!verdict?.block) fs.writeFileSync(victim.script, NEW);
		const output = await victim.finish();
		expect({ live, reached, block: verdict?.block, reason: verdict?.reason, logs: g.logs, warnings: g.warnings, armed: armedTicks.size, output }).toEqual({
			live: { state: "S", holds: true },
			reached: 1,
			block: true,
			reason: expect.stringContaining(afterHolder ? runAsScript(victim.script, victim.pid) : unfinished(victim.script)),
			logs: [],
			warnings: afterHolder ? [] : [UNFINISHED_LOG],
			armed: 0,
			output: SHORT_AS_WRITTEN,
		});
		if (!afterHolder) expect(verdict?.reason).toContain(`read /proc/${victim.pid}/fd had not returned`);
	}, 30_000);
});

describe("a check that cannot read every target's identity", () => {
	test.each([
		["whose stat never returns: the call is refused at the deadline as unfinished", "pending"],
		["whose stat fails with EIO: the error does not read as a missing file, and the call is refused", "fails"],
	])("refuses a write to a running script %s", async (_name, how) => {
		const dir = workdir();
		const g = guard(dir, guardAtDefaultDeadline);
		const victim = await run(dir, { short: true });
		const realStat = fsp.stat;
		let reached = 0;
		fsSpies.push(
			spyOn(fsp, "stat").mockImplementation(((file: string) => {
				if (file !== victim.script) return realStat(file);
				reached++;
				return how === "pending" ? Promise.withResolvers().promise : Promise.reject(eio(file));
			}) as never),
		);
		const verdict = await g.toolCall("write", { path: "victim.sh", content: NEW }, dir);
		const live = { state: procState(victim.pid), holds: holdsInode(victim.pid, victim.script) };
		if (!verdict?.block) fs.writeFileSync(victim.script, NEW);
		expect({ live, reached: reached >= 1, block: verdict?.block, reason: verdict?.reason, output: await victim.finish() }).toEqual({
			live: { state: "S", holds: true },
			reached: true,
			block: true,
			reason: expect.stringContaining(how === "pending" ? `${unfinished(victim.script)}: stat ${victim.script} had not returned` : `The check could not tell whether a shell holds ${victim.script}: stat ${victim.script} failed (EIO:`),
			output: SHORT_AS_WRITTEN,
		});
	}, 30_000);

	test("lets the other target's confirmed holder decide an ast_edit batch when one target's stat never returns", async () => {
		const dir = workdir();
		const g = guard(dir, guardAtDefaultDeadline);
		const victim = await run(dir, { short: true });
		const other = path.join(dir, "other.sh");
		fs.writeFileSync(other, "unrelated\n");
		const realStat = fsp.stat;
		let reached = 0;
		fsSpies.push(
			spyOn(fsp, "stat").mockImplementation(((file: string) => {
				if (file !== other) return realStat(file);
				reached++;
				return Promise.withResolvers().promise;
			}) as never),
		);
		const verdict = await g.toolCall("ast_edit", { paths: ["victim.sh", "other.sh"] }, dir);
		if (!verdict?.block) fs.writeFileSync(victim.script, NEW);
		expect({ reached, block: verdict?.block, reason: verdict?.reason, output: await victim.finish() }).toEqual({
			reached: 1,
			block: true,
			reason: expect.stringContaining(runAsScript(victim.script, victim.pid)),
			output: SHORT_AS_WRITTEN,
		});
	}, 30_000);

	test("refuses at the deadline with the confirmed holder when the holder's path read never returns", async () => {
		const dir = workdir();
		const g = guard(dir, guardAtDefaultDeadline);
		const victim = await run(dir, { short: true });
		const link = heldFd(victim.pid, victim.script);
		const realReadlink = fsp.readlink;
		let reached = 0;
		fsSpies.push(
			spyOn(fsp, "readlink").mockImplementation(((file: string) => {
				if (file !== link) return realReadlink(file);
				reached++;
				return Promise.withResolvers().promise;
			}) as never),
		);
		const verdict = await g.toolCall("write", { path: "victim.sh", content: NEW }, dir);
		if (!verdict?.block) fs.writeFileSync(victim.script, NEW);
		expect({ reached: reached >= 1, block: verdict?.block, reason: verdict?.reason, output: await victim.finish() }).toEqual({
			reached: true,
			block: true,
			reason: expect.stringContaining(`has ${victim.script} open for reading on descriptor ${link?.split("/").at(-1)}`),
			output: SHORT_AS_WRITTEN,
		});
		expect(verdict?.reason).toContain("the guard cannot tell whether the shell reads it as commands or as data: the guard's reads of the shell's command line and of that descriptor's path had not returned when the deadline passed.");
	}, 30_000);
});

describe("a read the kernel denies with EACCES", () => {
	test.each([
		["for a shell whose descriptor table the kernel has made root's (not dumpable): unknown, so the call is refused, naming the shell", "hidden"],
		["once, for a shell that can be read again at once (an exec that just finished): the guard reads it again, and the call goes through", "once"],
		["every time, for a shell whose descriptor table is still the user's: unknown, so the call is refused", "always"],
		["for a shell that is exiting, whose descriptor table the kernel has made root's and whose memory is already gone: not a holder, so the call goes through", "exiting"],
	])("%s", async (_name, how) => {
		const dir = workdir();
		const g = guard(dir, guardAtDefaultDeadline);
		fs.writeFileSync(path.join(dir, "other.sh"), "unrelated\n");
		const decoy = Bun.spawn(["bash", "-c", "sleep 30; exit 0"], { stdout: "ignore", stderr: "ignore" });
		victims.push(decoy);
		const proc = `/proc/${decoy.pid}`;
		const denied = (file: string) => Promise.reject(Object.assign(new Error(`EACCES: permission denied, '${file}'`), { code: "EACCES" }));
		const realReaddir = fsp.readdir;
		const realReadlink = fsp.readlink;
		const realStat = fsp.stat;
		const realReadFile = fsp.readFile;
		const rootTable = how === "hidden" || how === "exiting";
		let exeReads = 0;
		fsSpies.push(
			spyOn(fsp, "readdir").mockImplementation(((file: string, ...rest: unknown[]) => (file === `${proc}/fd` && how !== "once" ? denied(file) : (realReaddir as (...args: unknown[]) => Promise<unknown>)(file, ...rest))) as never),
			spyOn(fsp, "readlink").mockImplementation(((file: string) => (file === `${proc}/exe` && how === "once" && ++exeReads === 1 ? denied(file) : realReadlink(file))) as never),
			spyOn(fsp, "stat").mockImplementation((async (file: string) => {
				const st = await realStat(file);
				return file === `${proc}/fd` && rootTable ? Object.assign(Object.create(Object.getPrototypeOf(st)), st, { uid: 0 }) : st;
			}) as never),
			spyOn(fsp, "readFile").mockImplementation((async (file: string, ...rest: unknown[]) => {
				const text = await (realReadFile as (...args: unknown[]) => Promise<string>)(file, ...rest);
				if (file !== `${proc}/stat` || how !== "exiting") return text;
				const close = text.lastIndexOf(") ");
				const fields = text.slice(close + 2).split(" ");
				fields[20] = "0";
				return `${text.slice(0, close + 2)}${fields.join(" ")}`;
			}) as never),
		);
		const verdict = await g.toolCall("write", { path: "other.sh", content: NEW }, dir);
		const through = how === "once" || how === "exiting";
		expect({ block: verdict?.block, reason: verdict?.reason, retried: how === "once" ? exeReads >= 2 : true }).toEqual({
			block: through ? undefined : true,
			reason:
				through
					? undefined
					: expect.stringContaining(
							how === "hidden"
								? `The check could not tell whether a shell holds ${dir}/other.sh: read ${proc}/fd failed (EACCES: pid ${decoy.pid} (bash) is a shell of this user that is not dumpable, so the kernel hides its descriptors from the guard).`
								: `The check could not tell whether a shell holds ${dir}/other.sh: read ${proc}/fd failed (EACCES:`,
						),
			retried: true,
		});
	}, 30_000);

	test.each([
		["every time on the exe link of a process whose command line and name are not a shell's (same user, other group or more capabilities): not a holder, so the call goes through", ["sleep", "30"], ""],
		["every time on the exe link of a shell its command line names: unknown, so the call is refused", ["bash", "-c", "sleep 30; exit 0"], ""],
		["every time on the exe link of a shell started under another name (exec -a), whose kernel name is still bash: unknown, so the call is refused", ["bash", "-c", 'exec -a renamed bash -c "sleep 30; exit 0"'], "renamed"],
	])("%s", async (_name, argv, renamed) => {
		const dir = workdir();
		const g = guard(dir, guardAtDefaultDeadline);
		fs.writeFileSync(path.join(dir, "other.sh"), "unrelated\n");
		const decoy = Bun.spawn(argv, { stdout: "ignore", stderr: "ignore" });
		victims.push(decoy);
		const proc = `/proc/${decoy.pid}`;
		const until = performance.now() + 5_000;
		while (!fs.readFileSync(`${proc}/cmdline`, "utf8").startsWith(`${renamed || argv[0]}\0`) && performance.now() < until) await nextTurn();
		const shell = argv[0] === "bash";
		const denied = (file: string) => Promise.reject(Object.assign(new Error(`EACCES: permission denied, '${file}'`), { code: "EACCES" }));
		const realReaddir = fsp.readdir;
		const realReadlink = fsp.readlink;
		fsSpies.push(
			spyOn(fsp, "readdir").mockImplementation(((file: string, ...rest: unknown[]) => (file === `${proc}/fd` ? denied(file) : (realReaddir as (...args: unknown[]) => Promise<unknown>)(file, ...rest))) as never),
			spyOn(fsp, "readlink").mockImplementation(((file: string) => (file === `${proc}/exe` ? denied(file) : realReadlink(file))) as never),
		);
		const seen = { comm: fs.readFileSync(`${proc}/stat`, "utf8").replace(/^\d+ \((.*)\) .*$/s, "$1"), argv0: fs.readFileSync(`${proc}/cmdline`, "utf8").split("\0")[0] };
		const verdict = await g.toolCall("write", { path: "other.sh", content: NEW }, dir);
		expect({ seen, block: verdict?.block, reason: verdict?.reason }).toEqual({
			seen: { comm: shell ? "bash" : "sleep", argv0: renamed || argv[0] },
			block: shell ? true : undefined,
			reason: shell ? expect.stringContaining(`The check could not tell whether a shell holds ${dir}/other.sh: readlink ${proc}/exe failed (EACCES:`) : undefined,
		});
	}, 30_000);

	test("for a real process that made itself not dumpable, as ssh-agent does: the call goes through", async () => {
		const dir = workdir();
		const g = guard(dir, guardAtDefaultDeadline);
		fs.writeFileSync(path.join(dir, "other.sh"), "unrelated\n");
		const agent = Bun.spawn(["python3", "-I", "-c", "import ctypes,sys; ctypes.CDLL(None).prctl(4, 0, 0, 0, 0); print('ready', flush=True); sys.stdin.readline()"], { stdin: "pipe", stdout: "pipe", stderr: "pipe" });
		victims.push(agent);
		expect(new TextDecoder().decode((await agent.stdout.getReader().read()).value)).toBe("ready\n");
		const hidden = { ours: fs.statSync(`/proc/${agent.pid}/fd`).uid === process.getuid?.(), exe: (() => { try { return fs.readlinkSync(`/proc/${agent.pid}/exe`); } catch (error) { return (error as { code?: string }).code; } })() };
		const verdict = await g.toolCall("write", { path: "other.sh", content: NEW }, dir);
		agent.stdin.write("\n");
		await agent.stdin.end();
		expect({ hidden, block: verdict?.block, reason: verdict?.reason }).toEqual({ hidden: { ours: false, exe: "EACCES" }, block: undefined, reason: undefined });
	}, 30_000);

	test("for a real bash run from an execute-only copy, which the kernel makes not dumpable: unknown, so the call is refused, naming the shell", async () => {
		const dir = workdir();
		const g = guard(dir, guardAtDefaultDeadline);
		const copy = shellCopy(dir, "bash", 0o111);
		const victim = await run(dir, { short: true, launch: fifo => [copy, "victim.sh", fifo] });
		const hidden = { table: fs.statSync(`/proc/${victim.pid}/fd`).uid, exe: exeOf(victim.pid) };
		const verdict = await g.toolCall("write", { path: "victim.sh", content: NEW }, dir);
		if (!verdict?.block) fs.writeFileSync(victim.script, NEW);
		expect({ hidden, block: verdict?.block, reason: verdict?.reason, output: await victim.finish() }).toEqual({
			hidden: { table: 0, exe: "EACCES" },
			block: true,
			reason: expect.stringContaining(`pid ${victim.pid} (bash) is a shell of this user that is not dumpable, so the kernel hides its descriptors from the guard`),
			output: SHORT_AS_WRITTEN,
		});
	}, 30_000);
});

describe("a check that throws", () => {
	test.each([
		["inside the handler: the call is refused, naming the error, and the refusal is logged at warn", true],
		["control, the same call with no fault: the call goes through", false],
	])("%s", async (_name, fault) => {
		const dir = workdir();
		const g = guard(dir, guardAtDefaultDeadline);
		fs.writeFileSync(path.join(dir, "other.sh"), "unrelated\n");
		if (fault) tickSpies[0].mockImplementationOnce((() => {
			throw new Error("planted timer failure");
		}) as never);
		const verdict = await g.toolCall("write", { path: "other.sh", content: NEW }, dir);
		expect({ block: verdict?.block, reason: verdict?.reason, warnings: g.warnings }).toEqual(
			fault
				? {
						block: true,
						reason: "Running-script guard: nothing in this write call ran: the check failed (planted timer failure), so it could not establish that no shell is reading the file. Send the call again.",
						warnings: ["running-script-guard: check failed; refused"],
					}
				: { block: undefined, reason: undefined, warnings: [] },
		);
	}, 30_000);
});

describe("a shell that the first /proc listing cannot show", () => {
	test("starts running the target after the guard's first listing: the guard lists /proc again and refuses", async () => {
		const dir = workdir();
		const g = guard(dir);
		fs.writeFileSync(path.join(dir, "victim.sh"), SHORT);
		const realReaddir = fsp.readdir;
		let victim: Victim | undefined;
		let listings = 0;
		let unlisted = false;
		fsSpies.push(
			spyOn(fsp, "readdir").mockImplementation((async (file: string, ...rest: unknown[]) => {
				const names = await (realReaddir as (...args: unknown[]) => Promise<string[]>)(file, ...rest);
				if (file === "/proc" && ++listings === 1) {
					victim = await run(dir, { short: true });
					unlisted = !names.includes(String(victim.pid));
				}
				return names;
			}) as never),
		);
		const verdict = await g.toolCall("write", { path: "victim.sh", content: NEW }, dir);
		if (!victim) throw new Error("the guard never listed /proc");
		const live = { state: procState(victim.pid), holds: holdsInode(victim.pid, victim.script) };
		if (!verdict?.block) fs.writeFileSync(victim.script, NEW);
		expect({ unlisted, relisted: listings >= 2, live, block: verdict?.block, reason: verdict?.reason, output: await victim.finish() }).toEqual({
			unlisted: true,
			relisted: true,
			live: { state: "S", holds: true },
			block: true,
			reason: expect.stringContaining(runAsScript(victim.script, victim.pid)),
			output: SHORT_AS_WRITTEN,
		});
	}, 30_000);

	test("reads the target on descriptor 0 (bash < script): refused as reading its commands on standard input", async () => {
		const dir = workdir();
		const g = guard(dir, guardAtDefaultDeadline);
		const victim = await run(dir, { stdin: true });
		const fd = heldFd(victim.pid, victim.script);
		const verdict = await g.toolCall("write", { path: "victim.sh", content: NEW }, dir);
		if (!verdict?.block) fs.writeFileSync(victim.script, NEW);
		expect({ fd, block: verdict?.block, reason: verdict?.reason, output: await victim.finish() }).toEqual({
			fd: `/proc/${victim.pid}/fd/0`,
			block: true,
			reason: expect.stringContaining(`pid ${victim.pid} (bash) is reading ${victim.script} as its commands on standard input (descriptor 0).`),
			output: SHORT_AS_WRITTEN,
		});
	}, 30_000);
});

describe("another name of a running script", () => {
	test("through a symlink retargeted at the script after the guard's first stat: refused", async () => {
		const dir = workdir();
		const g = guard(dir, guardAtDefaultDeadline);
		const victim = await run(dir, { short: true });
		fs.writeFileSync(path.join(dir, "other.sh"), "unrelated\n");
		const link = path.join(dir, "link.sh");
		fs.symlinkSync("other.sh", link);
		const realStat = fsp.stat;
		let stats = 0;
		fsSpies.push(
			spyOn(fsp, "stat").mockImplementation((async (file: string) => {
				const st = await realStat(file);
				if (file === link && ++stats === 1) {
					fs.unlinkSync(link);
					fs.symlinkSync("victim.sh", link);
				}
				return st;
			}) as never),
		);
		const verdict = await g.toolCall("write", { path: "link.sh", content: NEW }, dir);
		if (!verdict?.block) fs.writeFileSync(link, NEW);
		expect({ stats, block: verdict?.block, reason: verdict?.reason, output: await victim.finish() }).toEqual({
			stats: expect.any(Number),
			block: true,
			reason: expect.stringContaining(`${link} is another name for ${victim.script}`),
			output: SHORT_AS_WRITTEN,
		});
		expect(stats).toBeGreaterThanOrEqual(2);
	}, 30_000);

	test.each([
		["its literal path", "aliases/same.sh"],
		["the directory holding it", "aliases"],
		["a glob selecting it", "aliases/*.sh"],
	])("as a hard link reached by an ast_edit of %s: refused", async (_name, scope) => {
		const dir = workdir();
		const g = guard(dir, guardAtDefaultDeadline);
		const victim = await run(dir, { short: true });
		fs.mkdirSync(path.join(dir, "aliases"));
		fs.writeFileSync(path.join(dir, "aliases", "unrelated.sh"), "unrelated\n");
		fs.linkSync(victim.script, path.join(dir, "aliases", "same.sh"));
		const verdict = await g.toolCall("ast_edit", { paths: [scope] }, dir);
		if (!verdict?.block) fs.writeFileSync(path.join(dir, "aliases", "same.sh"), NEW);
		expect({ block: verdict?.block, reason: verdict?.reason, output: await victim.finish() }).toEqual({
			block: true,
			reason: expect.stringContaining(`pid ${victim.pid} (bash victim.sh`),
			output: SHORT_AS_WRITTEN,
		});
		const via = path.join(dir, "aliases", "same.sh");
		const includes = scope === "aliases/same.sh" ? "" : ` ${path.resolve(dir, scope)} includes ${via}.`;
		expect(verdict?.reason).toContain(`${via} is being run as a script by pid ${victim.pid} (bash victim.sh`);
		expect(verdict?.reason).toContain(`${via} is another name for ${victim.script}: same device and inode.${includes}\n`);
		expect(verdict?.reason).toContain("`mv` it over same.sh (a rename leaves the running copy reading the old file)");
	}, 30_000);

	test("reached through an ast_edit of the directory that holds the script itself: refused, naming the script", async () => {
		const dir = workdir();
		const g = guard(dir, guardAtDefaultDeadline);
		const victim = await run(dir, { short: true });
		const verdict = await g.toolCall("ast_edit", { paths: ["."] }, dir);
		if (!verdict?.block) fs.writeFileSync(victim.script, NEW);
		expect({ block: verdict?.block, output: await victim.finish() }).toEqual({ block: true, output: SHORT_AS_WRITTEN });
		expect(verdict?.reason).toContain(`${victim.script} is being run as a script by pid ${victim.pid} (bash victim.sh`);
		expect(verdict?.reason).toContain(`and it holds that file open on descriptor 255. ${dir} includes ${victim.script}.\n`);
		expect(verdict?.reason).not.toContain("same device and inode");
		expect(verdict?.reason).toContain("`mv` it over victim.sh (a rename leaves the running copy reading the old file)");
	}, 30_000);
});

describe("the refusal names only what the check saw", () => {
	test("a shell holding an unrelated data file on a saved descriptor is not called a running script", async () => {
		const dir = workdir();
		const g = guard(dir, guardAtDefaultDeadline);
		const data = path.join(dir, "data.txt");
		fs.writeFileSync(data, "PLAIN_DATA\n");
		const shell = Bun.spawn(["bash", "-c", 'exec 3<&0; exec <"$1"; echo started; read -r _ <&3; echo finished', "probe", data], { stdin: "pipe", stdout: "pipe", stderr: "pipe" });
		victims.push(shell);
		const reader = shell.stdout.getReader();
		expect(new TextDecoder().decode((await reader.read()).value)).toBe("started\n");
		let saved: string | undefined;
		const until = performance.now() + 5_000;
		while (saved === undefined && performance.now() < until) {
			const fd = heldFd(shell.pid, data);
			saved = fd !== undefined && Number(fd.split("/").at(-1)) >= 10 ? fd : undefined;
			if (saved === undefined) await nextTurn();
		}
		const verdict = await g.toolCall("write", { path: "data.txt", content: "NEW\n" }, dir);
		shell.stdin.write("go\n");
		await shell.stdin.end();
		let rest = "";
		for (let next = await reader.read(); !next.done; next = await reader.read()) rest += new TextDecoder().decode(next.value);
		expect({ saved: saved?.replace(/\d+$/, "N"), block: verdict?.block, rest }).toEqual({ saved: `/proc/${shell.pid}/fd/N`, block: true, rest: "finished\n" });
		expect(verdict?.reason).toContain(`has ${data} open for reading on descriptor ${saved?.split("/").at(-1)}; the guard cannot tell whether the shell reads it as commands or as data.`);
		expect(verdict?.reason).not.toContain("being run");
		expect(verdict?.reason).not.toContain("running script");
	}, 30_000);

	test("a pid whose process exited and whose number now names another process with the same file open is not the shell the walk saw", async () => {
		const dir = workdir();
		const g = guard(dir, guardAtDefaultDeadline);
		const victim = await run(dir, { short: true });
		await Bun.sleep(30);
		const other = Bun.spawn(["python3", "-I", "-c", "import os,sys; os.dup2(os.open(sys.argv[1], os.O_RDONLY), 255); print('ready', flush=True); sys.stdin.readline()", victim.script], { stdin: "pipe", stdout: "pipe", stderr: "pipe" });
		victims.push(other);
		const otherOut = other.stdout.getReader();
		expect(new TextDecoder().decode((await otherOut.read()).value)).toBe("ready\n");
		expect({ standInStartsLater: startTicks(other.pid) > startTicks(victim.pid) }).toEqual({ standInStartsLater: true });
		const link = heldFd(victim.pid, victim.script);
		const realStat = fsp.stat;
		const realReadFile = fsp.readFile;
		const realReadlink = fsp.readlink;
		const realReaddir = fsp.readdir;
		let reads = 0;
		let output = "";
		const reused = (file: string) => (reads >= 2 && (file === `/proc/${victim.pid}` || file.startsWith(`/proc/${victim.pid}/`)) ? `/proc/${other.pid}${file.slice(`/proc/${victim.pid}`.length)}` : file);
		fsSpies.push(
			spyOn(fsp, "stat").mockImplementation((async (file: string) => {
				if (file === link && ++reads === 2) {
					output = await victim.finish();
					return realStat(`/proc/${other.pid}/fd/255`);
				}
				return realStat(reused(file));
			}) as never),
			spyOn(fsp, "readFile").mockImplementation(((file: string, ...rest: unknown[]) => (realReadFile as (...args: unknown[]) => Promise<unknown>)(reused(file), ...rest)) as never),
			spyOn(fsp, "readlink").mockImplementation(((file: string) => realReadlink(reused(file))) as never),
			spyOn(fsp, "readdir").mockImplementation(((file: string) => realReaddir(reused(file))) as never),
		);
		const verdict = await g.toolCall("write", { path: "victim.sh", content: NEW }, dir);
		other.stdin.write("\n");
		await other.stdin.end();
		expect({ reused: reads >= 2, block: verdict?.block, reason: verdict?.reason, output }).toEqual({ reused: true, block: undefined, reason: undefined, output: SHORT_AS_WRITTEN });
	}, 30_000);

	test("a new process under the exited shell's pid that has the shell's start tick, as two processes can in a private pid namespace: the guard cannot tell them apart, so it refuses", async () => {
		const dir = workdir();
		const g = guard(dir);
		const victim = await run(dir, { short: true });
		const tick = String(startTicks(victim.pid));
		const other = Bun.spawn(["python3", "-I", "-c", "import os,sys; os.dup2(os.open(sys.argv[1], os.O_RDONLY), 255); print('ready', flush=True); sys.stdin.readline()", victim.script], { stdin: "pipe", stdout: "pipe", stderr: "pipe" });
		victims.push(other);
		expect(new TextDecoder().decode((await other.stdout.getReader().read()).value)).toBe("ready\n");
		const link = heldFd(victim.pid, victim.script);
		const realStat = fsp.stat;
		const realReadFile = fsp.readFile;
		const realReadlink = fsp.readlink;
		const realReaddir = fsp.readdir;
		let reads = 0;
		let output = "";
		const reused = (file: string) => (reads >= 2 && (file === `/proc/${victim.pid}` || file.startsWith(`/proc/${victim.pid}/`)) ? `/proc/${other.pid}${file.slice(`/proc/${victim.pid}`.length)}` : file);
		const sameTick = (text: string) => {
			const close = text.lastIndexOf(") ");
			const fields = text.slice(close + 2).split(" ");
			fields[19] = tick;
			return `${text.slice(0, close + 2)}${fields.join(" ")}`;
		};
		fsSpies.push(
			spyOn(fsp, "stat").mockImplementation((async (file: string) => {
				if (file === link && ++reads === 2) {
					output = await victim.finish();
					return realStat(`/proc/${other.pid}/fd/255`);
				}
				return realStat(reused(file));
			}) as never),
			spyOn(fsp, "readFile").mockImplementation((async (file: string, ...rest: unknown[]) => {
				const text = await (realReadFile as (...args: unknown[]) => Promise<string>)(reused(file), ...rest);
				return reused(file) === `/proc/${other.pid}/stat` ? sameTick(text) : text;
			}) as never),
			spyOn(fsp, "readlink").mockImplementation(((file: string) => realReadlink(reused(file))) as never),
			spyOn(fsp, "readdir").mockImplementation(((file: string) => realReaddir(reused(file))) as never),
		);
		const verdict = await g.toolCall("write", { path: "victim.sh", content: NEW }, dir);
		other.stdin.write("\n");
		await other.stdin.end();
		expect({ reused: reads >= 2, block: verdict?.block, output }).toEqual({ reused: true, block: true, output: SHORT_AS_WRITTEN });
		expect(verdict?.reason).toContain(`pid ${victim.pid} (python3 -I -c`);
	}, 30_000);
});

describe("a pid that names a new process in the middle of one /proc scan", () => {
	test("after the scan read the shell's start time and while it reads the shell's exe link: the new process is not the shell the scan began with", async () => {
		const dir = workdir();
		const g = guard(dir, guardAtDefaultDeadline);
		const victim = await run(dir, { short: true });
		await Bun.sleep(30);
		const other = Bun.spawn(["python3", "-I", "-c", "import os,sys; os.dup2(os.open(sys.argv[1], os.O_RDONLY), 255); print('ready', flush=True); sys.stdin.readline()", victim.script], { stdin: "pipe", stdout: "pipe", stderr: "pipe" });
		victims.push(other);
		expect(new TextDecoder().decode((await other.stdout.getReader().read()).value)).toBe("ready\n");
		expect({ standInStartsLater: startTicks(other.pid) > startTicks(victim.pid) }).toEqual({ standInStartsLater: true });
		const realStat = fsp.stat;
		const realReadFile = fsp.readFile;
		const realReadlink = fsp.readlink;
		const realReaddir = fsp.readdir;
		const base = `/proc/${victim.pid}`;
		let switched = false;
		let output = "";
		const reused = (file: string) => (switched && (file === base || file.startsWith(`${base}/`)) ? `/proc/${other.pid}${file.slice(base.length)}` : file);
		fsSpies.push(
			spyOn(fsp, "readlink").mockImplementation((async (file: string) => {
				if (file !== `${base}/exe` || switched) return realReadlink(reused(file));
				const exe = await realReadlink(file);
				switched = true;
				output = await victim.finish();
				return exe;
			}) as never),
			spyOn(fsp, "stat").mockImplementation(((file: string) => realStat(reused(file))) as never),
			spyOn(fsp, "readFile").mockImplementation(((file: string, ...rest: unknown[]) => (realReadFile as (...args: unknown[]) => Promise<unknown>)(reused(file), ...rest)) as never),
			spyOn(fsp, "readdir").mockImplementation(((file: string, ...rest: unknown[]) => (realReaddir as (...args: unknown[]) => Promise<unknown>)(reused(file), ...rest)) as never),
		);
		const verdict = await g.toolCall("write", { path: "victim.sh", content: NEW }, dir);
		other.stdin.write("\n");
		await other.stdin.end();
		expect({ switched, block: verdict?.block, reason: verdict?.reason, output }).toEqual({ switched: true, block: undefined, reason: undefined, output: SHORT_AS_WRITTEN });
	}, 30_000);

	test("in a later pass, after that scan read the shell's start time: the new process's descriptors are not a second sighting of the shell", async () => {
		const dir = workdir();
		const g = guard(dir, guardAtDefaultDeadline);
		const victim = await run(dir, { short: true });
		await Bun.sleep(30);
		const other = Bun.spawn(["python3", "-I", "-c", "import os,sys; os.dup2(os.open(sys.argv[1], os.O_RDONLY), 255); print('ready', flush=True); sys.stdin.readline()", victim.script], { stdin: "pipe", stdout: "pipe", stderr: "pipe" });
		victims.push(other);
		expect(new TextDecoder().decode((await other.stdout.getReader().read()).value)).toBe("ready\n");
		expect({ standInStartsLater: startTicks(other.pid) > startTicks(victim.pid) }).toEqual({ standInStartsLater: true });
		const link = heldFd(victim.pid, victim.script);
		const realStat = fsp.stat;
		const realReadFile = fsp.readFile;
		const realReadlink = fsp.readlink;
		const realReaddir = fsp.readdir;
		const base = `/proc/${victim.pid}`;
		const gate = Promise.withResolvers<void>();
		let switched = false;
		let exeReads = 0;
		let linkStats = 0;
		let output = "";
		const reused = (file: string) => (switched && (file === base || file.startsWith(`${base}/`)) ? `/proc/${other.pid}${file.slice(base.length)}` : file);
		fsSpies.push(
			spyOn(fsp, "readlink").mockImplementation((async (file: string) => {
				if (file === `${base}/exe` && !switched && ++exeReads === 2) {
					const exe = await realReadlink(file);
					switched = true;
					output = await victim.finish();
					gate.resolve();
					return exe;
				}
				if (file === link && !switched) await gate.promise;
				return realReadlink(reused(file));
			}) as never),
			spyOn(fsp, "stat").mockImplementation((async (file: string) => {
				if (file === link && !switched && ++linkStats > 1) await gate.promise;
				return realStat(reused(file));
			}) as never),
			spyOn(fsp, "readFile").mockImplementation(((file: string, ...rest: unknown[]) => (realReadFile as (...args: unknown[]) => Promise<unknown>)(reused(file), ...rest)) as never),
			spyOn(fsp, "readdir").mockImplementation(((file: string, ...rest: unknown[]) => (realReaddir as (...args: unknown[]) => Promise<unknown>)(reused(file), ...rest)) as never),
		);
		const verdict = await g.toolCall("write", { path: "victim.sh", content: NEW }, dir);
		other.stdin.write("\n");
		await other.stdin.end();
		expect({ switched, exeReads, block: verdict?.block, reason: verdict?.reason, output }).toEqual({ switched: true, exeReads: 2, block: undefined, reason: undefined, output: SHORT_AS_WRITTEN });
	}, 30_000);
});

describe("an ast_edit preview that omp applies later through write xd://resolve", () => {
	test.each([
		["when no shell runs the file at the apply: the apply goes through", false, "xd://resolve"],
		["when a shell started running the file after the preview: the apply is refused", true, "xd://resolve"],
		["when a shell started running the file after the preview, and the apply names xd://resolve inside a hashline header: the apply is refused", true, "[xd://resolve#ABCD]"],
	])("%s", async (_name, running, device) => {
		const dir = workdir();
		const g = guard(dir, guardAtDefaultDeadline);
		const script = path.join(dir, "victim.sh");
		fs.writeFileSync(script, SHORT);
		const ast = { paths: ["victim.sh"], ops: [{ pat: "echo AFTER-ORIGINAL", out: "echo AFTER-NEW" }] };
		const preview = await g.toolCall("ast_edit", ast, dir, "preview");
		g.toolResult("ast_edit", ast, "Staged as a proposal — files NOT modified yet. To apply: write a one-sentence reason to xd://resolve.", "preview");
		const victim = running ? await run(dir, { short: true }) : undefined;
		const apply = await g.toolCall("write", { path: device, content: "apply the rename" }, dir, "apply");
		if (victim && !apply?.block) fs.writeFileSync(script, NEW);
		const output = victim ? await victim.finish() : SHORT_AS_WRITTEN;
		expect({ preview: preview?.block, block: apply?.block, output }).toEqual({ preview: undefined, block: running ? true : undefined, output: SHORT_AS_WRITTEN });
		if (victim) expect(apply?.reason).toContain(`Running-script guard: nothing in this write call (it applies the staged ast_edit preview) ran.\n${runAsScript(script, victim.pid)}`);
	}, 30_000);
});

describe("the OMP_RUNNING_SCRIPT_GUARD_MS setting", () => {
	test("at 8 s refuses a hung walk as unfinished within the 10 s cap and one stall, before omp's 30 s handler timeout, while omp's event loop keeps stalling", async () => {
		const dir = workdir();
		const g = guard(dir, await guardWithSetting("8000"));
		fs.writeFileSync(path.join(dir, "victim.sh"), SHORT);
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
		expect({ block: verdict?.block, logs: g.logs, warnings: g.warnings, armed: armedTicks.size }).toEqual({ block: true, logs: [], warnings: [UNFINISHED_LOG], armed: 0 });
	}, 60_000);

	test.each(["NaN", "-1", "0", "Infinity"])("of %s is rejected with one warning, and a hung walk is refused at the 2 s default", async setting => {
		const dir = workdir();
		const g = guard(dir, await guardWithSetting(setting));
		fs.writeFileSync(path.join(dir, "victim.sh"), SHORT);
		hangProcWalk();
		const start = performance.now();
		const verdict = await g.toolCall("write", { path: "victim.sh", content: NEW }, dir);
		const took = performance.now() - start;
		expect({ block: verdict?.block, logs: g.logs, warnings: g.warnings, armed: armedTicks.size }).toEqual({ block: true, logs: [], warnings: [BAD_SETTING, UNFINISHED_LOG], armed: 0 });
		expect(took).toBeGreaterThanOrEqual(2_000);
		expect(took).toBeLessThan(3_000);
	}, 30_000);
});

describe("omp's 30 s tool-call handler deadline", () => {
	test.each([
		["does not stall: the hung walk is refused as unfinished at the 8 s deadline", 0],
		["stalls 24.7 s from 6.5 s after the call, so the check ends past 30 s: still refused, never let through", 24_700],
	])("with the 8 s setting and a hung walk, when omp's event loop %s", async (_name, stallMs) => {
		const dir = workdir();
		const g = guard(dir, await guardWithSetting("8000"));
		fs.writeFileSync(path.join(dir, "victim.sh"), SHORT);
		hangProcWalk();
		const start = performance.now();
		const pending = g.toolCall("write", { path: "victim.sh", content: NEW }, dir);
		if (stallMs > 0) {
			await Bun.sleep(6_500);
			stall(stallMs);
		}
		const verdict = await pending;
		const took = performance.now() - start;
		expect({ block: verdict?.block, reason: verdict?.reason, logs: g.logs, warnings: g.warnings, armed: armedTicks.size }).toEqual({
			block: true,
			reason: expect.stringContaining(unfinished(`${dir}/victim.sh`)),
			logs: [],
			warnings: [UNFINISHED_LOG],
			armed: 0,
		});
		expect(took).toBeGreaterThanOrEqual(stallMs > 0 ? 30_000 : 8_000);
		expect(took).toBeLessThan(stallMs > 0 ? 33_000 : 10_500);
	}, 60_000);

	test.each([
		["does not stall: the finished check lets the new file through", 0],
		["stalls 30.5 s just before the check's last /proc listing returns: the late answer is refused", 30_500],
	])("when omp's event loop %s", async (_name, stallMs) => {
		const dir = workdir();
		const g = guard(dir, guardAtDefaultDeadline);
		const realReaddir = fsp.readdir;
		let listings = 0;
		let previous: string[] = [];
		fsSpies.push(
			spyOn(fsp, "readdir").mockImplementation((async (file: string, ...rest: unknown[]) => {
				if (file !== "/proc" || ++listings < 3 || stallMs === 0) {
					const names = await (realReaddir as (...args: unknown[]) => Promise<string[]>)(file, ...rest);
					if (file === "/proc") previous = names;
					return names;
				}
				stall(stallMs);
				return previous;
			}) as never),
		);
		const start = performance.now();
		const verdict = await g.toolCall("write", { path: "brand-new.sh", content: NEW }, dir);
		const took = performance.now() - start;
		expect({ listings, block: verdict?.block, reason: verdict?.reason, logs: g.logs, warnings: g.warnings, armed: armedTicks.size }).toEqual(
			stallMs > 0
				? { listings: 3, block: true, reason: expect.stringContaining(LATE), logs: [], warnings: [LATE_LOG], armed: 0 }
				: { listings: 3, block: undefined, reason: undefined, logs: [], warnings: [], armed: 0 },
		);
		expect(took).toBeLessThan(stallMs > 0 ? 33_000 : 3_000);
		if (stallMs > 0) expect(took).toBeGreaterThanOrEqual(30_000);
	}, 60_000);
});

describe("a write call whose path omp's write tool rewrites before it resolves it", () => {
	test.each([
		["a hashline header, [path#TAG]", "[victim.sh#ABCD]"],
		["two hashline headers, [[path#TAG]#TAG], which omp's write tool unwraps twice", "[[victim.sh#ABCD]#1234]"],
		["a leading @ before an absolute path", "@ABS"],
		["a stray leading colon before a relative path", ":./victim.sh"],
		["control, its plain path", "victim.sh"],
	])("naming the running script through %s: refused", async (_name, form) => {
		const dir = workdir();
		const g = guard(dir, guardAtDefaultDeadline);
		const victim = await run(dir, { short: true });
		const verdict = await g.toolCall("write", { path: form.replace("ABS", victim.script), content: NEW }, dir);
		if (!verdict?.block) fs.writeFileSync(victim.script, NEW);
		expect({ block: verdict?.block, reason: verdict?.reason, output: await victim.finish() }).toEqual({
			block: true,
			reason: expect.stringContaining(runAsScript(victim.script, victim.pid)),
			output: SHORT_AS_WRITTEN,
		});
	}, 30_000);

	test("naming, through three hashline headers that omp's write tool unwraps only twice, a running script whose file name is itself a header: refused", async () => {
		const dir = workdir();
		const g = guard(dir, guardAtDefaultDeadline);
		const literal = path.join(dir, "[victim.sh#ABCD]");
		fs.writeFileSync(literal, SHORT);
		const victim = await run(dir, { short: true, launch: fifo => ["bash", literal, fifo] });
		const verdict = await g.toolCall("write", { path: "[[[victim.sh#ABCD]#1234]#5678]", content: NEW }, dir);
		if (!verdict?.block) fs.writeFileSync(literal, NEW);
		expect({ block: verdict?.block, reason: verdict?.reason, output: await victim.finish() }).toEqual({
			block: true,
			reason: expect.stringContaining(runAsScript(literal, victim.pid)),
			output: SHORT_AS_WRITTEN,
		});
	}, 30_000);

	test.each([
		["names the running script beside another file, separated by a comma: refused", true],
		["control, names only the other file: the call goes through", false],
	])("an ast_edit paths entry that %s", async (_name, both) => {
		const dir = workdir();
		const g = guard(dir, guardAtDefaultDeadline);
		const victim = await run(dir, { short: true });
		fs.writeFileSync(path.join(dir, "other.sh"), "unrelated\n");
		const verdict = await g.toolCall("ast_edit", { paths: [both ? "other.sh,victim.sh" : "other.sh"] }, dir);
		if (!verdict?.block && both) fs.writeFileSync(victim.script, NEW);
		expect({ block: verdict?.block, output: await victim.finish() }).toEqual({ block: both ? true : undefined, output: SHORT_AS_WRITTEN });
	}, 30_000);
});

describe("a shell that the first two /proc listings showed before it opened the target", () => {
	test.each([
		["opens the target as its script just before the third listing: refused", 3],
		["control, opens it just before the second listing: refused", 2],
	])("%s", async (_name, release) => {
		const dir = workdir();
		const g = guard(dir);
		const script = path.join(dir, "victim.sh");
		fs.writeFileSync(script, SHORT);
		const hold = path.join(dir, "hold.fifo");
		const gate = path.join(dir, "go.fifo");
		for (const fifo of [hold, gate]) expect(Bun.spawnSync(["mkfifo", fifo]).exitCode).toBe(0);
		const shell = Bun.spawn(["bash", "-c", 'read -r _ < "$1"; exec bash victim.sh "$2"', "late", hold, gate], { cwd: dir, stdout: "pipe", stderr: "pipe" });
		victims.push(shell);
		const until = performance.now() + 5_000;
		while (procState(shell.pid) !== "S" && performance.now() < until) await nextTurn();
		const reader = shell.stdout.getReader();
		const decoder = new TextDecoder();
		let out = "";
		const realReaddir = fsp.readdir;
		let listings = 0;
		let opened = false;
		let released = false;
		fsSpies.push(
			spyOn(fsp, "readdir").mockImplementation((async (file: string, ...rest: unknown[]) => {
				if (file === "/proc" && ++listings === release) {
					released = true;
					fs.writeFileSync(hold, "go\n");
					while (!out.includes("started\n")) out += decoder.decode((await reader.read()).value);
					opened = holdsInode(shell.pid, script);
				}
				return (realReaddir as (...args: unknown[]) => Promise<unknown>)(file, ...rest);
			}) as never),
		);
		const verdict = await g.toolCall("write", { path: "victim.sh", content: NEW }, dir);
		if (!verdict?.block) fs.writeFileSync(script, NEW);
		if (!released) fs.writeFileSync(hold, "go\n");
		const until2 = performance.now() + 5_000;
		for (;;) {
			try {
				const fd = fs.openSync(gate, fs.constants.O_WRONLY | fs.constants.O_NONBLOCK);
				fs.writeSync(fd, "go\n");
				fs.closeSync(fd);
				break;
			} catch {
				if (shell.exitCode !== null || performance.now() > until2) break;
				await Bun.sleep(10);
			}
		}
		for (;;) {
			const { value, done } = await reader.read();
			if (done) break;
			out += decoder.decode(value);
		}
		expect({ reached: listings >= release, opened, block: verdict?.block, reason: verdict?.reason, output: out }).toEqual({
			reached: true,
			opened: true,
			block: true,
			reason: expect.stringContaining(runAsScript(script, shell.pid)),
			output: SHORT_AS_WRITTEN,
		});
	}, 30_000);
});

describe("a readable shell binary under another file name", () => {
	test.each([
		["a copy of bash named shell-copy, started with argv[0] bash: refused", "shell-copy", "bash"],
		["a copy of bash named ksh93, the name of Debian's ksh binary: refused", "ksh93", ""],
		["control, bash itself: refused", "", ""],
	])("%s", async (_name, name, argv0) => {
		const dir = workdir();
		const g = guard(dir, guardAtDefaultDeadline);
		const copy = name ? shellCopy(dir, name) : "";
		const launch = (fifo: string) => (!name ? ["bash", "victim.sh", fifo] : argv0 ? ["bash", "-c", 'exec -a "$0" "$1" victim.sh "$2"', argv0, copy, fifo] : [copy, "victim.sh", fifo]);
		const victim = await run(dir, { short: true, launch });
		const seen = { exe: exeOf(victim.pid), argv0: path.basename(fs.readFileSync(`/proc/${victim.pid}/cmdline`, "utf8").split("\0")[0] ?? "") };
		const verdict = await g.toolCall("write", { path: "victim.sh", content: NEW }, dir);
		if (!verdict?.block) fs.writeFileSync(victim.script, NEW);
		expect({ seen, block: verdict?.block, reason: verdict?.reason, output: await victim.finish() }).toEqual({
			seen: { exe: name || "bash", argv0: argv0 || name || "bash" },
			block: true,
			reason: expect.stringContaining(runAsScript(victim.script, victim.pid)),
			output: SHORT_AS_WRITTEN,
		});
	}, 30_000);
});

describe("a shell holding the target on a descriptor that cannot read it", () => {
	test.each([
		["an O_PATH descriptor: not a holder, so the call goes through", "O_PATH"],
		["control, the same descriptor opened for reading: refused", "O_RDONLY"],
	])("%s", async (_name, mode) => {
		const dir = workdir();
		const g = guard(dir, guardAtDefaultDeadline);
		const data = path.join(dir, "data.sh");
		fs.writeFileSync(data, "unrelated\n");
		const gate = path.join(dir, "go.fifo");
		expect(Bun.spawnSync(["mkfifo", gate]).exitCode).toBe(0);
		const shell = Bun.spawn(["python3", "-I", "-c", `import os,sys; os.dup2(os.open(sys.argv[1], os.${mode}), 79); os.execvp("bash", ["bash", "-c", 'echo started; read -r _ < "$1"; exit 0', "probe", sys.argv[2]])`, data, gate], { stdout: "pipe", stderr: "pipe" });
		victims.push(shell);
		expect(new TextDecoder().decode((await shell.stdout.getReader().read()).value)).toBe("started\n");
		const flags = Number.parseInt(/^flags:\s+([0-7]+)$/m.exec(fs.readFileSync(`/proc/${shell.pid}/fdinfo/79`, "utf8"))?.[1] ?? "", 8);
		const verdict = await g.toolCall("write", { path: "data.sh", content: NEW }, dir);
		fs.writeFileSync(gate, "go\n");
		await shell.exited;
		expect({ pathOnly: (flags & 0o10000000) !== 0, block: verdict?.block }).toEqual({ pathOnly: mode === "O_PATH", block: mode === "O_PATH" ? undefined : true });
		if (mode !== "O_PATH") expect(verdict?.reason).toContain(`pid ${shell.pid} (bash -c`);
	}, 30_000);
});

describe("a shell whose descriptor on the target moves while the scan reads it, as bash moves its script from descriptor 3 to 255", () => {
	test.each([
		["the scan lists descriptor 3 and then finds it gone: the guard scans the shell again and refuses", "scan"],
		["the scan reads descriptor 3 and the second look finds it gone: the guard scans the shell again and refuses", "look"],
		["control, the scan sees descriptor 255: refused", "none"],
	])("%s", async (_name, move) => {
		const dir = workdir();
		const g = guard(dir, guardAtDefaultDeadline);
		const victim = await run(dir, { short: true });
		const base = `/proc/${victim.pid}`;
		const before = { held: heldFd(victim.pid, victim.script), fd3: fs.existsSync(`${base}/fd/3`) };
		const realReaddir = fsp.readdir;
		const realStat = fsp.stat;
		const realReadFile = fsp.readFile;
		let listings = 0;
		let fdListings = 0;
		let fd3Stats = 0;
		let fd3Infos = 0;
		fsSpies.push(
			spyOn(fsp, "readdir").mockImplementation((async (file: string, ...rest: unknown[]) => {
				const names = await (realReaddir as (...args: unknown[]) => Promise<string[]>)(file, ...rest);
				if (file === "/proc" && ++listings < 3) return names.filter(name => name !== String(victim.pid));
				if (file === `${base}/fd` && move !== "none" && ++fdListings === 1) return names.map(name => (name === "255" ? "3" : name));
				return names;
			}) as never),
			spyOn(fsp, "stat").mockImplementation(((file: string) => (move === "look" && file === `${base}/fd/3` && ++fd3Stats === 1 ? realStat(`${base}/fd/255`) : realStat(file))) as never),
			spyOn(fsp, "readFile").mockImplementation(((file: string, ...rest: unknown[]) =>
				(realReadFile as (...args: unknown[]) => Promise<unknown>)(move === "look" && file === `${base}/fdinfo/3` && ++fd3Infos === 1 ? `${base}/fdinfo/255` : file, ...rest)) as never),
		);
		const verdict = await g.toolCall("write", { path: "victim.sh", content: NEW }, dir);
		if (!verdict?.block) fs.writeFileSync(victim.script, NEW);
		expect({ before, listings, block: verdict?.block, reason: verdict?.reason, output: await victim.finish() }).toEqual({
			before: { held: `${base}/fd/255`, fd3: false },
			listings: 3,
			block: true,
			reason: expect.stringContaining(`${runAsScript(victim.script, victim.pid)} (bash victim.sh ${victim.fifo}): its command line names ${victim.script} and it holds that file open on descriptor 255.`),
			output: SHORT_AS_WRITTEN,
		});
		expect(fdListings).toBe(move === "none" ? 0 : 2);
	}, 30_000);
});

describe("an ast_edit call whose path entries omp has not finished expanding", () => {
	test.each([
		["by the deadline, as when a lookup of an entry hangs: refused at the deadline, saying the guard could not work out which files the call writes", true],
		["control, expanded at once: the call goes through", false],
	])("%s", async (_name, hang) => {
		const dir = workdir();
		const g = guard(dir, guardAtDefaultDeadline);
		fs.writeFileSync(path.join(dir, "other.sh"), "unrelated\n");
		const hold = Promise.withResolvers<void>();
		if (hang) pathHooks.expansion = hold.promise;
		try {
			const verdict = await Promise.race([g.toolCall("ast_edit", { paths: ["other.sh"] }, dir), Bun.sleep(8_000).then(() => "hung" as const)]);
			expect(verdict === "hung" ? verdict : { block: verdict?.block, reason: verdict?.reason }).toEqual({
				block: hang ? true : undefined,
				reason: hang ? expect.stringContaining("the guard could not work out which files the call writes within its deadline") : undefined,
			});
			expect(g.warnings).toEqual(hang ? [UNFINISHED_LOG] : []);
		} finally {
			pathHooks.expansion = undefined;
			hold.resolve();
		}
	}, 30_000);
});
