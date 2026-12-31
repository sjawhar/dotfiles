import * as fs from "node:fs/promises";
import * as path from "node:path";
import type { ExtensionAPI } from "@oh-my-pi/pi-coding-agent";
import { editInspect } from "@oh-my-pi/pi-natives";
import { type CallEvent, noProgressCap } from "./no-progress-cap";

type Ctx = { cwd: string };
type Ident = { dev: number; ino: number };
type Failure = { what: string; code: string; message: string };
type Attempt<T> = { ok: true; value: T } | ({ ok: false } & Failure);
type ProcState = { zombie: boolean; start: string; comm: string; mapped: boolean };
type Found = { fd: number; dev: number; ino: number; nlink: number };
type Outcome = "complete" | "early" | "expired";
type Target = {
	path: string;
	reads: number;
	ids: Ident[];
	dirs: string[];
	glob?: { pattern: InstanceType<typeof Bun.Glob>; base: string; rest: string };
	failure?: Failure;
	links: Map<string, Map<string, string> | Failure>;
	searching: Set<string>;
};
export type Hold = {
	key: string;
	pid: number;
	start: string;
	fd: number;
	dev: number;
	ino: number;
	nlink: number;
	passes: Set<number>;
	looking?: boolean;
	look?: "same" | "gone" | Failure;
	describing?: boolean;
	detailed?: boolean;
	file?: string | Failure;
	argv?: string[];
};
type Verdict =
	| { kind: "held" | "unconfirmed"; target: Target; hold: Hold; via: string }
	| { kind: "unknown"; target: Target; failure: Failure }
	| { kind: "unfinished"; target: Target; pending: string[] };
type Match = { via: string } | "no" | "pending" | Failure;
type HostPaths = {
	unwrap: (raw: string) => string;
	router: { normalize(input: string): string; canHandle(input: string): boolean; peelWriteSelector(input: string, tool: string): string };
	recoverConflict: (raw: string) => { path: string };
	resolveToCwd: (raw: string, cwd: string) => string;
	expandEntries: (entries: readonly string[], cwd: string) => Promise<string[]>;
};

const SHELLS: Record<string, true> = {
	bash: true,
	rbash: true,
	"bash-static": true,
	sh: true,
	dash: true,
	zsh: true,
	rzsh: true,
	zsh5: true,
	"zsh-static": true,
	"zsh5-static": true,
	ksh: true,
	ksh93: true,
	rksh93: true,
	mksh: true,
	rmksh: true,
	"mksh-static": true,
	lksh: true,
	rlksh: true,
	ash: true,
	hush: true,
	yash: true,
	posh: true,
};
const O_ACCMODE = 0o3;
const O_WRONLY = 0o1;
const O_PATH = 0o10000000;
const GONE: Record<string, true> = { ENOENT: true, ESRCH: true };
const ABSENT: Record<string, true> = { ENOENT: true, ENOTDIR: true };
const GLOB_CHARS = /[*?[{]/;
const EXTERNAL_URL = /^(?:https?|ftp|ws|wss):\/\//i;
const RESOLVE_DEVICE = /^xd:\/\/resolve\/?$/i;
const RESOLUTION_DEVICE = /^xd:\/\/(resolve|reject)\/?$/i;
const STAGED_NOTICE = "Staged as a proposal";
const MAX_PREVIEWS = 256;
const PASSES = 3;
const DEFAULT_DEADLINE_MS = 2_000;
const WALK_WALL_CAP_MS = 10_000;
const WALK_TICK_MS = 50;
const OMP_TOOL_CALL_DEADLINE_MS = 30_000;
const DEADLINE_SETTING = process.env.OMP_RUNNING_SCRIPT_GUARD_MS;
const SETTING_MS = DEADLINE_SETTING === undefined || DEADLINE_SETTING === "" ? DEFAULT_DEADLINE_MS : Number(DEADLINE_SETTING);
const SETTING_INVALID = !Number.isFinite(SETTING_MS) || SETTING_MS <= 0;
const WALK_DEADLINE_MS = SETTING_INVALID ? DEFAULT_DEADLINE_MS : SETTING_MS;

let hostPaths: Promise<HostPaths> | undefined;

function loadHostPaths(): Promise<HostPaths> {
	hostPaths ??= Promise.all([
		import("@oh-my-pi/pi-coding-agent/tools/hashline-header-path"),
		import("@oh-my-pi/pi-coding-agent/internal-urls/router"),
		import("@oh-my-pi/pi-coding-agent/tools/conflict-detect"),
		import("@oh-my-pi/pi-coding-agent/tools/path-utils"),
	]).then(([header, router, conflict, paths]) => ({
		unwrap: header.unwrapHashlineHeaderPath,
		router: router.InternalUrlRouter.instance(),
		recoverConflict: conflict.recoverConflictUriPrefix,
		resolveToCwd: paths.resolveToCwd,
		expandEntries: paths.expandDelimitedPathEntries,
	}));
	return hostPaths;
}

function writeTarget(host: HostPaths, input: Record<string, unknown>): string | undefined {
	return typeof input.path === "string" ? host.recoverConflict(host.router.peelWriteSelector(host.unwrap(input.path), "write")).path : undefined;
}

function headerForms(host: HostPaths, target: string): string[] {
	const forms = [target];
	for (let next = host.unwrap(target); next !== forms[forms.length - 1]; next = host.unwrap(next)) forms.push(next);
	return forms;
}

function onDisk(host: HostPaths, raw: string, cwd: string): string[] {
	return host.router.canHandle(host.router.normalize(raw)) ? [] : [host.resolveToCwd(raw, cwd)];
}

async function targetsOf(host: HostPaths, toolName: string, input: Record<string, unknown>, cwd: string): Promise<string[]> {
	if (toolName === "write") {
		const target = writeTarget(host, input);
		return target === undefined ? [] : headerForms(host, target).flatMap(form => onDisk(host, form, cwd));
	}
	if (toolName === "ast_edit") {
		const paths = typeof input.paths === "string" ? [input.paths] : Array.isArray(input.paths) ? input.paths.filter((p): p is string => typeof p === "string") : [];
		return (await host.expandEntries(paths, cwd)).flatMap(p => (EXTERNAL_URL.test(p) ? [] : onDisk(host, p, cwd)));
	}
	if (toolName !== "edit") return [];
	const modes = typeof input.input === "string" ? ["hashline", "apply_patch", "sloppy"] : Array.isArray(input.edits) ? ["patch"] : ["replace"];
	const found = new Set<string>();
	for (const mode of modes) {
		try {
			for (const p of editInspect(mode, JSON.stringify(input)).paths) found.add(p);
		} catch {
		}
	}
	return [...found].flatMap(p => onDisk(host, host.unwrap(p), cwd));
}

function failureOf(what: string, error: unknown): Failure {
	const code = typeof error === "object" && error !== null && "code" in error && typeof error.code === "string" ? error.code : "ERROR";
	return { what, code, message: error instanceof Error ? error.message : String(error) };
}

function globScope(pattern: string): { base: string; rest: string } {
	const parts = pattern.split("/");
	const at = parts.findIndex(part => GLOB_CHARS.test(part));
	return { base: parts.slice(0, at).join("/") || "/", rest: parts.slice(at).join("/") };
}

function shellNamed(argv: string[]): boolean {
	const applet = path.basename(argv[0] ?? "").replace(/^-/, "");
	return SHELLS[applet === "busybox" ? (argv[1] ?? "") : applet] === true;
}

function scriptArgument(argv: string[]): { script?: string; commands: "stdin" | "string" | "file" } {
	let i = path.basename(argv[0] ?? "") === "busybox" ? 2 : 1;
	let commands: "stdin" | "string" | "file" = "file";
	for (; i < argv.length; i++) {
		const arg = argv[i];
		if (arg === "--" || arg === "-") {
			i++;
			break;
		}
		if (arg.startsWith("--")) {
			if (arg === "--rcfile" || arg === "--init-file") i++;
			continue;
		}
		if (!/^[-+]./.test(arg)) break;
		if (arg[0] === "-" && arg.includes("c")) commands = "string";
		else if (arg[0] === "-" && arg.includes("s") && commands === "file") commands = "stdin";
		if (/[oO]/.test(arg.slice(1))) i++;
	}
	if (commands !== "file") return { commands };
	return argv[i] === undefined ? { commands: "stdin" } : { script: argv[i], commands };
}

function role(hold: Hold): "script" | "stdin" | "open" {
	if (hold.argv === undefined) return "open";
	const { script, commands } = scriptArgument(hold.argv);
	const file = typeof hold.file === "string" ? hold.file : undefined;
	if (script !== undefined && file !== undefined) {
		const relative = script.replace(/^(\.\/)+/, "");
		if (file === script || (!path.isAbsolute(script) && file.endsWith(`/${relative}`))) return "script";
	}
	return hold.fd === 0 && commands === "stdin" ? "stdin" : "open";
}

function who(hold: Hold): string {
	return hold.argv && hold.argv.length > 0 ? `pid ${hold.pid} (${hold.argv.join(" ")})` : `pid ${hold.pid}`;
}

function reached(match: Match): match is { via: string } {
	return typeof match === "object" && "via" in match;
}

function describeVerdict(verdict: Verdict): string {
	const req = verdict.target.path;
	if (verdict.kind === "unknown") return `The check could not tell whether a shell holds ${req}: ${verdict.failure.what} failed (${verdict.failure.code}: ${verdict.failure.message}).`;
	if (verdict.kind === "unfinished") return `The check of ${req} could not finish within its deadline: ${verdict.pending.length > 0 ? verdict.pending.join(", ") : "its last step"} had not returned.`;
	const { hold, via } = verdict;
	const file = typeof hold.file === "string" ? hold.file : undefined;
	const alias = file !== undefined && file !== via ? ` ${via} is another name for ${file}: same device and inode.` : "";
	const scope = via !== req ? ` ${req} includes ${via}.` : "";
	if (verdict.kind === "unconfirmed") {
		const why = typeof hold.look === "object" ? `its second look failed (${hold.look.what}: ${hold.look.code}: ${hold.look.message})` : "its second look had not returned when the deadline passed";
		return `The check saw ${who(hold)} holding ${via} open for reading on descriptor ${hold.fd}, then could not finish verifying that the shell still holds it: ${why}.${alias}${scope}`;
	}
	const kind = role(hold);
	if (kind === "script") return `${via} is being run as a script by ${who(hold)}: its command line names ${file} and it holds that file open on descriptor ${hold.fd}.${alias}${scope}`;
	if (kind === "stdin") return `${who(hold)} is reading ${via} as its commands on standard input (descriptor 0).${alias}${scope}`;
	const unread = !hold.detailed
		? ": the guard's reads of the shell's command line and of that descriptor's path had not returned when the deadline passed"
		: typeof hold.file === "object"
			? `: reading that descriptor's path failed (${hold.file.code}: ${hold.file.message})`
			: hold.argv === undefined
				? ": reading the shell's command line failed"
				: "";
	return `${who(hold)} has ${via} open for reading on descriptor ${hold.fd}; the guard cannot tell whether the shell reads it as commands or as data${unread}.${alias}${scope}`;
}

function refusal(verdicts: Verdict[], call: string): string {
	const order = { held: 0, unconfirmed: 1, unknown: 2, unfinished: 3 };
	const sorted = [...verdicts].sort((a, b) => order[a.kind] - order[b.kind]);
	const first = sorted[0];
	const held = sorted.find((v): v is Extract<Verdict, { hold: Hold }> => v.kind === "held" || v.kind === "unconfirmed");
	const name = first.target.dirs.length > 0 || first.target.glob ? "the original" : path.basename(first.target.path);
	const lines = [`Running-script guard: nothing in this ${call} ran.`, ...sorted.map(describeVerdict)];
	if (held) {
		lines.push(
			"The call rewrites the file in place. A shell reads its script from the file as it runs, so the rewrite makes it run new, shifted or garbled lines from wherever it has got to; a shell reading the file as data reads the new bytes instead.",
			`Wait for pid ${held.hold.pid} to finish, then send the call again; or write the new version to another name and \`mv\` it over ${path.basename(held.via)} (a rename leaves the running copy reading the old file).`,
		);
	} else {
		lines.push(`Nothing was written because the guard could not establish that no shell is reading the file. Send the call again; if this repeats, write the new version to another name and \`mv\` it over ${name}: a rename is safe whether or not a shell is reading the file.`);
	}
	return lines.join("\n");
}

class Check {
	readonly targets: Target[];
	readonly holds = new Map<string, Hold>();
	readonly failures: Failure[] = [];
	readonly pending = new Map<number, string>();
	readonly background = new Set<Promise<void>>();
	readonly passes = new Set<number>();
	readonly early = Promise.withResolvers<"early">();
	readonly uid = process.getuid?.();
	stopped = false;
	#seq = 0;

	constructor(
		paths: string[],
		readonly scopes: boolean,
	) {
		this.targets = paths.map(p => ({ path: p, reads: 0, ids: [], dirs: [], links: new Map(), searching: new Set() }));
	}

	async answer(): Promise<"complete" | "early"> {
		return Promise.race([this.run().then(() => "complete" as const), this.early.promise]);
	}

	async run(): Promise<void> {
		await Promise.all([this.pass(1), this.readTargets()]);
		await this.readTargets();
		await this.pass(2);
		await this.readTargets();
		await this.pass(PASSES);
		while (this.background.size > 0) await Promise.all(this.background);
	}

	async attempt<T>(what: string, work: () => Promise<T>): Promise<Attempt<T>> {
		if (this.stopped) return { ok: false, what, code: "ECANCELED", message: "the guard had already answered" };
		const id = this.#seq++;
		this.pending.set(id, what);
		try {
			return { ok: true, value: await work() };
		} catch (error) {
			return { ok: false, ...failureOf(what, error) };
		} finally {
			this.pending.delete(id);
		}
	}

	spawn(work: Promise<void>): void {
		const task = work.finally(() => this.background.delete(task));
		this.background.add(task);
	}

	async readTargets(): Promise<void> {
		await Promise.all(this.targets.map(target => this.readTarget(target)));
	}

	async readTarget(target: Target): Promise<void> {
		const st = await this.attempt(`stat ${target.path}`, () => fs.stat(target.path));
		if (!st.ok) {
			if (!ABSENT[st.code]) target.failure ??= st;
			else if (this.scopes && GLOB_CHARS.test(target.path) && !target.glob) target.glob = { pattern: new Bun.Glob(target.path), ...globScope(target.path) };
		} else if (st.value.isFile()) {
			if (!target.ids.some(id => id.dev === st.value.dev && id.ino === st.value.ino)) target.ids.push({ dev: st.value.dev, ino: st.value.ino });
		} else if (st.value.isDirectory() && this.scopes) {
			const real = await this.attempt(`realpath ${target.path}`, () => fs.realpath(target.path));
			if (!real.ok) target.failure ??= real;
			else if (!target.dirs.includes(real.value)) target.dirs.push(real.value);
		}
		target.reads++;
		this.reconsider();
	}

	async procState(pid: number): Promise<Attempt<ProcState>> {
		const stat = await this.attempt(`read /proc/${pid}/stat`, () => fs.readFile(`/proc/${pid}/stat`, "utf8"));
		if (!stat.ok) return stat;
		const close = stat.value.lastIndexOf(")");
		const fields = stat.value.slice(close + 2).split(" ");
		return { ok: true, value: { zombie: fields[0] === "Z" || fields[0] === "X", start: fields[19] ?? "", comm: stat.value.slice(stat.value.indexOf("(") + 1, close), mapped: (fields[20] ?? "0") !== "0" } };
	}

	async pass(n: number): Promise<void> {
		const listing = await this.attempt("the /proc listing", () => fs.readdir("/proc"));
		if (!listing.ok) {
			this.failures.push(listing);
			this.passes.add(n);
			return;
		}
		const pids = listing.value.filter(name => /^\d+$/.test(name) && Number(name) !== process.pid);
		await Promise.all(pids.map(pid => this.scan(Number(pid), n)));
		this.passes.add(n);
	}

	async explain(pid: number, start: string | undefined, failure: Failure): Promise<"gone" | "again" | Failure> {
		if (GONE[failure.code]) return "gone";
		const now = await this.procState(pid);
		if (!now.ok) return GONE[now.code] ? "gone" : now;
		if (now.value.zombie || (start !== undefined && now.value.start !== start)) return "gone";
		const owner = await this.attempt(`stat /proc/${pid}`, () => fs.stat(`/proc/${pid}`));
		if (owner.ok && owner.value.uid !== this.uid) return "gone";
		const table = await this.attempt(`stat /proc/${pid}/fd`, () => fs.stat(`/proc/${pid}/fd`));
		if (table.ok && table.value.uid !== this.uid) {
			const later = await this.procState(pid);
			if (!later.ok) return GONE[later.code] ? "gone" : later;
			if (later.value.zombie || !later.value.mapped || later.value.start !== now.value.start) return "gone";
			const cmdline = await this.attempt(`read /proc/${pid}/cmdline`, () => fs.readFile(`/proc/${pid}/cmdline`, "utf8"));
			if (SHELLS[now.value.comm] !== true && !(cmdline.ok && shellNamed(cmdline.value.split("\0")))) return "gone";
			return { what: `read /proc/${pid}/fd`, code: "EACCES", message: `pid ${pid} (${now.value.comm}) is a shell of this user that is not dumpable, so the kernel hides its descriptors from the guard` };
		}
		const exe = await this.attempt(`readlink /proc/${pid}/exe`, () => fs.readlink(`/proc/${pid}/exe`));
		if (!exe.ok && GONE[exe.code]) return "gone";
		return exe.ok && failure.code === "EACCES" ? "again" : failure;
	}

	async isShell(pid: number, comm: string): Promise<boolean | Failure> {
		const exe = await this.attempt(`readlink /proc/${pid}/exe`, () => fs.readlink(`/proc/${pid}/exe`));
		if (!exe.ok && exe.code !== "EACCES") return exe;
		if (exe.ok && SHELLS[path.basename(exe.value.replace(/ \(deleted\)$/, ""))] === true) return true;
		if (SHELLS[comm] !== true) {
			const cmdline = await this.attempt(`read /proc/${pid}/cmdline`, () => fs.readFile(`/proc/${pid}/cmdline`, "utf8"));
			if (!cmdline.ok) return exe.ok ? cmdline : exe;
			if (!shellNamed(cmdline.value.split("\0"))) return false;
		}
		return exe.ok ? true : exe;
	}

	async scan(pid: number, pass: number, tries = 0): Promise<void> {
		const proc = `/proc/${pid}`;
		const owner = await this.attempt(`stat ${proc}`, () => fs.stat(proc));
		if (!owner.ok) {
			if (!GONE[owner.code]) this.failures.push(owner);
			return;
		}
		if (owner.value.uid !== this.uid) return;
		let start: string | undefined;
		let moved = false;
		const found: Found[] = [];
		const outcome = await (async (): Promise<"held" | "none" | "reused" | Failure> => {
			const state = await this.procState(pid);
			if (!state.ok) return state;
			if (state.value.zombie) return "none";
			start = state.value.start;
			const shell = await this.isShell(pid, state.value.comm);
			if (shell !== true) return shell === false ? "none" : shell;
			const fds = await this.attempt(`read ${proc}/fd`, () => fs.readdir(`${proc}/fd`));
			if (!fds.ok) return fds;
			const misses = await Promise.all(fds.value.map(fd => this.scanFd(pid, Number(fd), found)));
			const miss = misses.find((m): m is Failure => typeof m === "object");
			if (miss !== undefined) return miss;
			moved = misses.includes("moved");
			if (found.length === 0 && !moved) return "none";
			const after = await this.procState(pid);
			if (!after.ok) return after;
			if (after.value.zombie) return "none";
			return after.value.start === start ? "held" : "reused";
		})();
		if (outcome === "none") return;
		if (outcome === "held") {
			for (const item of found) this.record(pid, start as string, item, pass);
			if (moved && tries < 2) return this.scan(pid, pass, tries + 1);
			return;
		}
		if (outcome === "reused") {
			if (tries < 2) return this.scan(pid, pass, tries + 1);
			this.failures.push({ what: `the scan of ${proc}`, code: "ESTALE", message: "the pid named a different process at the end of each scan" });
			return;
		}
		const why = await this.explain(pid, start, outcome);
		if (why === "again" && tries < 2) return this.scan(pid, pass, tries + 1);
		if (why !== "gone") this.failures.push(why === "again" ? outcome : why);
	}

	record(pid: number, start: string, item: Found, pass: number): void {
		const key = `${pid}:${start}:${item.fd}:${item.dev}:${item.ino}`;
		let hold = this.holds.get(key);
		if (!hold) {
			hold = { key, pid, start, ...item, passes: new Set() };
			this.holds.set(key, hold);
			if (this.scopes) this.describe(hold);
		}
		hold.passes.add(pass);
		this.consider(hold);
	}

	async scanFd(pid: number, fd: number, found: Found[]): Promise<Failure | "moved" | undefined> {
		const link = `/proc/${pid}/fd/${fd}`;
		const st = await this.attempt(`stat ${link}`, () => fs.stat(link));
		if (!st.ok) return GONE[st.code] ? "moved" : st;
		if (!st.value.isFile()) return undefined;
		const info = await this.attempt(`read /proc/${pid}/fdinfo/${fd}`, () => fs.readFile(`/proc/${pid}/fdinfo/${fd}`, "utf8"));
		if (!info.ok) return GONE[info.code] ? "moved" : info;
		const flags = Number.parseInt(/^flags:\s+([0-7]+)$/m.exec(info.value)?.[1] ?? "", 8);
		if (Number.isNaN(flags)) return { what: `read /proc/${pid}/fdinfo/${fd}`, code: "EBADMSG", message: "no flags line" };
		if ((flags & O_PATH) !== 0 || (flags & O_ACCMODE) === O_WRONLY) return undefined;
		found.push({ fd, dev: st.value.dev, ino: st.value.ino, nlink: st.value.nlink });
		return undefined;
	}

	scopesOf(target: Target): string[] {
		return target.glob ? [...target.dirs, target.glob.base] : target.dirs;
	}

	matches(target: Target, hold: Hold): Match {
		if (target.ids.some(id => id.dev === hold.dev && id.ino === hold.ino)) return { via: target.path };
		if (!this.scopes || this.scopesOf(target).length === 0) return "no";
		const file = hold.file;
		if (typeof file === "object") return file;
		if (file === undefined) return "pending";
		if (file === "") return "no";
		if (target.dirs.some(dir => file.startsWith(`${dir}/`)) || target.glob?.pattern.match(file)) return { via: file };
		if (hold.nlink < 2) return "no";
		let result: "no" | "pending" | Failure = "no";
		for (const scope of this.scopesOf(target)) {
			const links = target.links.get(scope);
			if (links instanceof Map) {
				const via = links.get(`${hold.dev}:${hold.ino}`);
				if (via !== undefined) return { via };
			} else if (links) result = links;
			else if (result === "no") result = "pending";
		}
		return result;
	}

	reconsider(): void {
		for (const hold of this.holds.values()) this.consider(hold);
	}

	consider(hold: Hold): void {
		for (const target of this.targets) {
			const match = this.matches(target, hold);
			if (reached(match)) {
				if (!hold.looking) this.look(hold);
				if (!hold.describing) this.describe(hold);
			} else if (match === "pending" && typeof hold.file === "string") {
				for (const scope of this.scopesOf(target)) if (!target.searching.has(scope)) this.search(target, scope);
			}
		}
		if (this.verdicts("early").length > 0) this.early.resolve("early");
	}

	look(hold: Hold): void {
		hold.looking = true;
		this.spawn(
			(async () => {
				const link = `/proc/${hold.pid}/fd/${hold.fd}`;
				let st = await this.attempt(`stat ${link}`, () => fs.stat(link));
				if (!st.ok && GONE[st.code]) {
					const now = await this.procState(hold.pid);
					if (now.ok && !now.value.zombie && now.value.start === hold.start) this.spawn(this.scan(hold.pid, 0));
				}
				for (let tries = 0; !st.ok && tries < 2 && (await this.explain(hold.pid, hold.start, st)) === "again"; tries++) st = await this.attempt(`stat ${link}`, () => fs.stat(link));
				if (!st.ok) {
					const why = await this.explain(hold.pid, hold.start, st);
					hold.look = why === "again" ? st : why;
				} else {
					const now = await this.procState(hold.pid);
					if (!now.ok) hold.look = GONE[now.code] ? "gone" : now;
					else if (now.value.zombie || now.value.start !== hold.start) hold.look = "gone";
					else hold.look = st.value.dev === hold.dev && st.value.ino === hold.ino ? "same" : "gone";
				}
				this.consider(hold);
			})(),
		);
	}

	describe(hold: Hold): void {
		hold.describing = true;
		this.spawn(
			(async () => {
				const link = `/proc/${hold.pid}/fd/${hold.fd}`;
				const [first, cmdline] = await Promise.all([
					this.attempt(`readlink ${link}`, () => fs.readlink(link)),
					this.attempt(`read /proc/${hold.pid}/cmdline`, () => fs.readFile(`/proc/${hold.pid}/cmdline`, "utf8")),
				]);
				let file = first;
				for (let tries = 0; !file.ok && tries < 2 && (await this.explain(hold.pid, hold.start, file)) === "again"; tries++) file = await this.attempt(`readlink ${link}`, () => fs.readlink(link));
				const now = await this.procState(hold.pid);
				if (!now.ok) hold.file = GONE[now.code] ? "" : now;
				else if (now.value.zombie || now.value.start !== hold.start) hold.file = "";
				else {
					const why = file.ok ? undefined : await this.explain(hold.pid, hold.start, file);
					hold.file = file.ok ? file.value.replace(/ \(deleted\)$/, "") : why === "gone" ? "" : file;
					if (cmdline.ok) hold.argv = cmdline.value.split("\0").filter(Boolean);
				}
				hold.detailed = true;
				this.consider(hold);
			})(),
		);
	}

	search(target: Target, scope: string): void {
		target.searching.add(scope);
		const what = `the search of ${scope === target.glob?.base ? target.path : scope} for other names of a held file`;
		this.spawn(
			(async () => {
				const glob = scope === target.glob?.base ? target.glob : undefined;
				const files = await this.attempt(what, async () =>
					glob
						? Array.fromAsync(new Bun.Glob(glob.rest).scan({ cwd: glob.base, absolute: true, onlyFiles: true, followSymlinks: false, dot: true }))
						: (await fs.readdir(scope, { recursive: true })).map(rel => path.join(scope, String(rel))),
				);
				if (!files.ok) {
					target.links.set(scope, files);
				} else {
					const found = new Map<string, string>();
					const misses: Failure[] = [];
					await Promise.all(
						files.value.map(async file => {
							const st = await this.attempt(`lstat ${file}`, () => fs.lstat(file));
							if (!st.ok) {
								if (!GONE[st.code]) misses.push(st);
							} else if (st.value.isFile() && st.value.nlink > 1) {
								const key = `${st.value.dev}:${st.value.ino}`;
								const known = found.get(key);
								if (known === undefined || file < known) found.set(key, file);
							}
						}),
					);
					target.links.set(scope, misses[0] ?? found);
				}
				this.reconsider();
			})(),
		);
	}

	confirmed(hold: Hold): boolean {
		return hold.passes.size >= 2 || hold.look === "same";
	}

	pendingFor(target: Target): string[] {
		const all = [...new Set(this.pending.values())];
		const own = all.filter(what => what.includes(target.path));
		return (own.length > 0 ? own : all).slice(0, 3);
	}

	verdict(target: Target, outcome: Outcome): Verdict | undefined {
		let seen: { hold: Hold; via: string } | undefined;
		let open: "pending" | Failure | undefined;
		for (const hold of this.holds.values()) {
			const match = this.matches(target, hold);
			if (reached(match)) {
				if (this.confirmed(hold) && (hold.detailed || outcome !== "early")) return { kind: "held", target, hold, via: match.via };
				if (hold.look !== "gone") seen ??= { hold, via: match.via };
			} else if (match !== "no") open = typeof match === "object" ? match : (open ?? match);
		}
		if (outcome === "early") return undefined;
		if (seen) return { kind: "unconfirmed", target, ...seen };
		if (target.failure) return { kind: "unknown", target, failure: target.failure };
		const needsScan = target.ids.length > 0 || this.scopesOf(target).length > 0;
		const scanned = this.passes.size === PASSES && this.background.size === 0;
		if (target.reads < PASSES || (needsScan && !scanned)) return { kind: "unfinished", target, pending: this.pendingFor(target) };
		if (!needsScan) return undefined;
		if (this.failures.length > 0) return { kind: "unknown", target, failure: this.failures[0] };
		if (typeof open === "object") return { kind: "unknown", target, failure: open };
		if (open === "pending") return { kind: "unfinished", target, pending: this.pendingFor(target) };
		return undefined;
	}

	verdicts(outcome: Outcome): Verdict[] {
		return this.targets.map(target => this.verdict(target, outcome)).filter((v): v is Verdict => v !== undefined);
	}
}

async function within<T>(work: Promise<T>, ms: number): Promise<T | "expired"> {
	const { promise: expired, resolve: expire } = Promise.withResolvers<"expired">();
	const start = performance.now();
	let last = start;
	let runnable = 0;
	const tick = setInterval(() => {
		const now = performance.now();
		runnable += Math.min(now - last, 2 * WALK_TICK_MS);
		last = now;
		if (runnable >= ms || now - start >= WALK_WALL_CAP_MS) expire("expired");
	}, WALK_TICK_MS);
	try {
		return await Promise.race([work, expired]);
	} finally {
		clearInterval(tick);
	}
}

export default function runningScriptGuard(pi: ExtensionAPI): void {
	if (SETTING_INVALID) pi.logger.warn(`running-script-guard: OMP_RUNNING_SCRIPT_GUARD_MS is not a positive finite number of milliseconds; using the ${DEFAULT_DEADLINE_MS} ms default`, { setting: DEADLINE_SETTING });
	const refuse = noProgressCap(pi, "running-script guard");
	const previews = new Map<string, string[]>();
	const resolutions = new Map<string, true>();
	const staged: string[][] = [];
	const remember = <T>(map: Map<string, T>, id: string, value: T) => {
		map.set(id, value);
		while (map.size > MAX_PREVIEWS) map.delete(map.keys().next().value as string);
	};
	pi.on("tool_result", (event: { toolName: string; toolCallId: string; input: Record<string, unknown>; content?: Array<{ type: string; text?: string }>; isError?: boolean }) => {
		const text = event.content?.find(block => block.type === "text")?.text ?? "";
		if (event.toolName === "ast_edit") {
			const targets = previews.get(event.toolCallId);
			previews.delete(event.toolCallId);
			if (targets && !event.isError && text.startsWith(STAGED_NOTICE)) staged.push(targets);
		} else if (event.toolName === "write" && resolutions.delete(event.toolCallId)) {
			if (text.startsWith("No pending action") || text.startsWith("Nothing to reject")) staged.length = 0;
			else if (!event.isError) staged.pop();
		}
		return undefined;
	});
	pi.on("tool_call", async (event: CallEvent, ctx: Ctx) => {
		if (event.toolName !== "edit" && event.toolName !== "write" && event.toolName !== "ast_edit") return undefined;
		const entered = performance.now();
		let call = `${event.toolName} call`;
		const allow = () => {
			const took = performance.now() - entered;
			if (took < OMP_TOOL_CALL_DEADLINE_MS) return undefined;
			pi.logger.warn("running-script-guard: check finished after the default of omp's handler deadline; refused", { tool: event.toolName, tookMs: Math.round(took) });
			return refuse(event, `Running-script guard: nothing in this ${call} ran: the check finished after ${OMP_TOOL_CALL_DEADLINE_MS / 1000} s, the default of omp's tool-call handler deadline (setting extensionHandlers.toolCallTimeoutMs); a late answer does not authorize a write; retry. The check took ${(took / 1000).toFixed(1)} s.`);
		};
		try {
			const made: { check?: Check } = {};
			const outcome = await within(
				(async (): Promise<"complete" | "early"> => {
					const host = await loadHostPaths();
					const device = event.toolName === "write" ? writeTarget(host, event.input) : undefined;
					const resolving = device !== undefined && RESOLVE_DEVICE.test(device);
					if (device !== undefined && RESOLUTION_DEVICE.test(device)) remember(resolutions, event.toolCallId, true);
					if (resolving) call = "write call (it applies the staged ast_edit preview)";
					const targets = [...new Set(resolving ? staged.flat() : await targetsOf(host, event.toolName, event.input, ctx.cwd))];
					if (targets.length === 0) return "complete";
					made.check = new Check(targets, resolving || event.toolName === "ast_edit");
					return made.check.answer();
				})(),
				WALK_DEADLINE_MS,
			);
			const check = made.check;
			if (check === undefined) {
				if (outcome !== "expired") return allow();
				pi.logger.warn("running-script-guard: check could not finish before its deadline; refused", { tool: event.toolName, deadlineMs: WALK_DEADLINE_MS });
				return refuse(event, `Running-script guard: nothing in this ${call} ran: the guard could not work out which files the call writes within its deadline, so it could not establish that no shell is reading them. Send the call again.`);
			}
			const verdicts = check.verdicts(outcome);
			check.stopped = true;
			if (verdicts.length > 0 && outcome === "expired") pi.logger.warn("running-script-guard: check could not finish before its deadline; refused", { tool: event.toolName, deadlineMs: WALK_DEADLINE_MS });
			if (verdicts.length > 0) return refuse(event, refusal(verdicts, call));
			const verdict = allow();
			if (verdict === undefined && event.toolName === "ast_edit") remember(previews, event.toolCallId, check.targets.map(target => target.path));
			return verdict;
		} catch (error) {
			pi.logger.warn("running-script-guard: check failed; refused", { tool: event.toolName, error: failureOf("the check", error).message });
			return refuse(event, `Running-script guard: nothing in this ${call} ran: the check failed (${failureOf("the check", error).message}), so it could not establish that no shell is reading the file. Send the call again.`);
		}
	});
}
