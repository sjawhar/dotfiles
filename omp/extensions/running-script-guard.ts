import type { Stats } from "node:fs";
import * as fs from "node:fs/promises";
import * as os from "node:os";
import * as path from "node:path";
import type { ExtensionAPI } from "@oh-my-pi/pi-coding-agent";
import { editInspect } from "@oh-my-pi/pi-natives";
import { type CallEvent, noProgressCap } from "./no-progress-cap";

type Ctx = { cwd: string };
export type Holder = { pid: number; fd: number; cmdline: string; dev: number; ino: number; file: string };

const SHELLS: Record<string, true> = { bash: true, sh: true, dash: true, zsh: true, ksh: true, mksh: true, ash: true, hush: true };
const MIN_SCRIPT_FD = 10;
const O_ACCMODE = 0o3;
const O_CLOEXEC = 0o2000000;
const GLOB_CHARS = /[*?[{]/;
const DEFAULT_DEADLINE_MS = 2_000;
const WALK_WALL_CAP_MS = 10_000;
const WALK_TICK_MS = 50;
const OMP_TOOL_CALL_DEADLINE_MS = 30_000;
const DEADLINE_SETTING = process.env.OMP_RUNNING_SCRIPT_GUARD_MS;
const SETTING_MS = DEADLINE_SETTING === undefined || DEADLINE_SETTING === "" ? DEFAULT_DEADLINE_MS : Number(DEADLINE_SETTING);
const SETTING_INVALID = !Number.isFinite(SETTING_MS) || SETTING_MS <= 0;
const WALK_DEADLINE_MS = SETTING_INVALID ? DEFAULT_DEADLINE_MS : SETTING_MS;

function targetsOf(toolName: string, input: Record<string, unknown>): string[] {
	if (toolName === "write") return typeof input.path === "string" ? [input.path] : [];
	if (toolName === "ast_edit") {
		const paths = input.paths;
		if (typeof paths === "string") return [paths];
		return Array.isArray(paths) ? paths.filter((p): p is string => typeof p === "string") : [];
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
	return [...found];
}

function resolveTarget(raw: string, cwd: string): string | undefined {
	const trimmed = raw.trim();
	if (trimmed === "" || /^[a-z][a-z0-9+.-]*:\/\//i.test(trimmed)) return undefined;
	const expanded = trimmed === "~" || trimmed.startsWith("~/") ? path.join(os.homedir(), trimmed.slice(1)) : trimmed;
	return path.resolve(cwd, expanded);
}

async function isShell(proc: string): Promise<boolean> {
	const name = path.basename(await fs.readlink(`${proc}/exe`));
	if (name !== "busybox") return SHELLS[name] === true;
	const argv = (await fs.readFile(`${proc}/cmdline`, "utf8")).split("\0");
	const applet = path.basename(argv[0] ?? "");
	return SHELLS[applet === "busybox" ? (argv[1] ?? "") : applet] === true;
}

export async function shellHeldFiles(onHolder?: (holder: Holder) => Promise<void>): Promise<Holder[]> {
	const uid = process.getuid?.();
	const holders: Holder[] = [];
	const pids = (await fs.readdir("/proc")).filter(name => /^\d+$/.test(name) && Number(name) !== process.pid);
	await Promise.all(
		pids.map(async pid => {
			try {
				const proc = `/proc/${pid}`;
				if ((await fs.stat(proc)).uid !== uid) return;
				if (!(await isShell(proc))) return;
				let cmdline: string | undefined;
				for (const fd of await fs.readdir(`${proc}/fd`)) {
					if (Number(fd) < MIN_SCRIPT_FD) continue;
					try {
						const flags = Number.parseInt(/^flags:\s+([0-7]+)$/m.exec(await fs.readFile(`${proc}/fdinfo/${fd}`, "utf8"))?.[1] ?? "", 8);
						if (Number.isNaN(flags) || (flags & O_ACCMODE) !== 0 || (flags & O_CLOEXEC) === 0) continue;
						const st = await fs.stat(`${proc}/fd/${fd}`);
						if (!st.isFile()) continue;
						const file = (await fs.readlink(`${proc}/fd/${fd}`)).replace(/ \(deleted\)$/, "");
						cmdline ??= (await fs.readFile(`${proc}/cmdline`, "utf8")).split("\0").filter(Boolean).join(" ");
						const holder = { pid: Number(pid), fd: Number(fd), cmdline, dev: st.dev, ino: st.ino, file };
						holders.push(holder);
						await onHolder?.(holder);
					} catch {
					}
				}
			} catch {
			}
		}),
	);
	return holders;
}

async function targetMatcher(target: string, globs: boolean): Promise<(holder: Holder) => boolean> {
	const st: Stats | undefined = await fs.stat(target).catch(() => undefined);
	if (st?.isFile()) return h => h.dev === st.dev && h.ino === st.ino;
	if (!globs) return () => false;
	if (st?.isDirectory()) {
		const dir = await fs.realpath(target);
		return h => h.file.startsWith(`${dir}/`);
	}
	if (st === undefined && GLOB_CHARS.test(target)) {
		const glob = new Bun.Glob(target);
		return h => glob.match(h.file);
	}
	return () => false;
}

function refusal(holder: Holder, toolName: string, confirmed: boolean): string {
	return [
		confirmed
			? `Running-script guard: nothing in this ${toolName} call ran. ${holder.file} is being run by pid ${holder.pid} (${holder.cmdline}).`
			: `Running-script guard: nothing in this ${toolName} call ran. It could not confirm the shell holding ${holder.file} (pid ${holder.pid}) has exited: the check saw pid ${holder.pid} (${holder.cmdline}) with the file open as its script, then ran out of time before it could look again.`,
		`${toolName} rewrites the file in place. The running shell reads its script from the file as it goes, so the new version would make it run shifted or garbled lines.`,
		`Wait for pid ${holder.pid} to finish, then send the call again; or write the new version to another name and \`mv\` it over ${path.basename(holder.file)} (a rename leaves the running copy reading the old file).`,
	].join("\n");
}

async function findHolder(targets: string[], globs: boolean, seen: { holder?: Holder }): Promise<Holder | undefined> {
	let matchers: Promise<Array<(holder: Holder) => boolean>> | undefined;
	const isTarget = async (holder: Holder) => {
		matchers ??= Promise.all(targets.map(target => targetMatcher(target, globs)));
		return (await matchers).some(match => match(holder));
	};
	const holders = await shellHeldFiles(async holder => {
		if (seen.holder === undefined && (await isTarget(holder))) seen.holder = holder;
	});
	for (const holder of holders) {
		if (!(await isTarget(holder))) continue;
		seen.holder = holder;
		const now = await fs.stat(`/proc/${holder.pid}/fd/${holder.fd}`).catch(() => undefined);
		if (now?.dev === holder.dev && now.ino === holder.ino) return holder;
		seen.holder = undefined;
	}
	return undefined;
}

function errorText(error: unknown): string {
	return error instanceof Error ? error.message : String(error);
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
	pi.on("tool_call", async (event: CallEvent, ctx: Ctx) => {
		if (event.toolName !== "edit" && event.toolName !== "write" && event.toolName !== "ast_edit") return undefined;
		const entered = performance.now();
		const allow = (skipped?: () => void) => {
			const took = performance.now() - entered;
			if (took >= OMP_TOOL_CALL_DEADLINE_MS) {
				pi.logger.warn("running-script-guard: check finished after omp's handler deadline; refused", { tool: event.toolName, tookMs: Math.round(took) });
				return refuse(event, `Running-script guard: nothing in this ${event.toolName} call ran: the check finished after omp's ${OMP_TOOL_CALL_DEADLINE_MS / 1000} s handler deadline; a late answer does not authorize a write; retry. The check took ${(took / 1000).toFixed(1)} s.`);
			}
			skipped?.();
			return undefined;
		};
		try {
			const targets = targetsOf(event.toolName, event.input)
				.map(raw => resolveTarget(raw, ctx.cwd))
				.filter((t): t is string => t !== undefined);
			if (targets.length === 0) return allow();
			const seen: { holder?: Holder } = {};
			const found = await within(findHolder(targets, event.toolName === "ast_edit", seen), WALK_DEADLINE_MS);
			if (found === "expired" && seen.holder) return refuse(event, refusal(seen.holder, event.toolName, false));
			if (found === "expired") return allow(() => pi.logger.warn("running-script-guard: check took longer than its deadline; skipped", { tool: event.toolName, deadlineMs: WALK_DEADLINE_MS }));
			if (found) return refuse(event, refusal(found, event.toolName, true));
			return allow();
		} catch (error) {
			return allow(() => pi.logger.debug("running-script-guard: check skipped", { tool: event.toolName, error: errorText(error) }));
		}
	});
}
