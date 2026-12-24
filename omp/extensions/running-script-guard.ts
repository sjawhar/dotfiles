// Keep omp's own file tools from rewriting a script under the shell that is running it.
//
// This guard changes no file it finds a shell running, because it cannot tell which of them are
// ours. omp sets OMPCODE=1 for every process it starts, and every descendant inherits it: a test
// harness, the pytest under it, and the `bash driver.sh` that pytest starts all carry it. So "a
// script an agent's shell is running" and "a script that is ours to change" are different sets, and
// nothing in /proc separates them. On 2026-11-01 the guard acted on the first set and changed
// files of other programs (below).
//
// bash (and dash, busybox sh, zsh, ksh) does not load a script into memory: it keeps the file open
// and reads it by byte offset, re-reading after each command. Rewritten in place, on the same inode,
// the running copy resumes at the old offset in the new bytes and runs half-lines or different
// commands. Long jobs were lost this way on 2026-10-24 and 2026-10-25 (dispatch://INFRA-435), and on
// 2026-10-30 a `python3 - <<EOF ... open(p,'w')` in a bash call broke another session's test job
// (dispatch://INFRA-901). A rename does not do this: the running shell keeps reading the old inode.
//
// A running script is one a shell process of the current user holds open on a read-only,
// close-on-exec fd of 10 or above: bash holds its script on fd 255, dash and busybox sh on fd 10, all
// O_RDONLY|O_CLOEXEC. fd 10 and above alone is not enough: bash's named fds (`exec {lk}>lock`) live
// there too, and a user's `exec 10<notes.txt` is read-only but not close-on-exec; neither counts. One
// false positive is left: a shell that redirects an fd already open on a read-only file (stdin
// `< data.txt`, then `{ …; } < other`) saves the original on fd 10 with the same flags, so data.txt
// counts while that redirect lasts. bash's `source` reads its file whole and keeps nothing open;
// dash's and busybox's `.` keep the file on fd 10 like a script. A `tail -f`, an editor or a Python
// process holding a file is not a shell. The /proc walk reads a process's `exe` link first and its
// cmdline (and environ) only when that names a shell, since those reads take the target's mmap lock.
//
// One protection, Linux-only (no /proc, no protection): refusal. An `edit`, `write` or `ast_edit`
// call whose target a shell is running, by inode, is refused with the file, the pid, its command
// line and what to do instead. Edit targets come from omp's own parser (`editInspect` in
// pi-natives), so every edit mode's headers count; ast_edit's `paths` may name a directory or a
// glob, and a running script under it counts. A refusal counts toward the no-progress cap
// (no-progress-cap.ts), which ends the turn after 8 refused replies in a row. The check fails open
// (the call runs, one debug line goes to omp's log) on any exception and when it takes longer than
// WALK_DEADLINE_MS (2 s; OMP_RUNNING_SCRIPT_GUARD_MS overrides it): omp refuses a call whose
// tool_call handler outlives `extensionHandlers.toolCallTimeoutMs`, and a /proc read can hang.
//
// The guard no longer protects the running copy itself. From 2026-10-31 to 2026-11-01 it did, against
// writers it cannot see (a bash or eval call), first by taking the script's write bits (005cb5b),
// then by renaming a copy over its path (ac7706c), choosing the scripts by walking /proc for every
// shell of this user whose environment carries OMPCODE=1. Passes were shared by every omp process of
// the user, so the process that acted was usually in no relation to the script. On 2026-11-01:
//   - another lane's test harness wrote driver.sh in a fresh mkdtemp directory and ran it; passes of
//     omp processes outside its process tree took its write bits (0644 -> 0444, the same inode), the
//     bits outlived the run, and the harness's next write of the path failed with PermissionError.
//     Measured from a third lane's scratch: 5 of 24 runs flipped, and 0 of 24 on a never-run decoy
//     with the same bytes beside it, so the selector, not the path, chose the file. A protection the
//     file carries outlives the run: a give-back driven by the shell's own exit through a pidfd still
//     left 32 of 50 rewrites refused, measured the same day.
//   - a pass put scripts/agent-session's bytes, mode and mtime at shims/omp, and every omp launch on
//     the box failed for ten minutes; later, shims/knives's bytes at shims/gh. Each shim ends with an
//     exec of the other script: the pass found bash holding one on fd 255, the shell exec'd, and the
//     copy read fd 255 after it. Taking the bits through the moved fd hit the other file, which no
//     record named. The copy also races any writer of the same file: an in-place writer that opened
//     the path before the rename writes into the running copy, and its new version is lost.
// What a shell runs is its owner's to protect; the refusal covers omp's own file tools.
//
// From 2026-11-01 to 2026-12-24 every pass also gave back the write bits those older guards took,
// with a keeper and a restore script beside it. No omp process started before 2026-11-02 still
// runs, so that one-time give-back is gone.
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
const WALK_DEADLINE_MS = Number(process.env.OMP_RUNNING_SCRIPT_GUARD_MS) > 0 ? Number(process.env.OMP_RUNNING_SCRIPT_GUARD_MS) : 2_000;

/** Raw target strings a call names, by tool. */
function targetsOf(toolName: string, input: Record<string, unknown>): string[] {
	if (toolName === "write") return typeof input.path === "string" ? [input.path] : [];
	if (toolName === "ast_edit") {
		const paths = input.paths;
		if (typeof paths === "string") return [paths];
		return Array.isArray(paths) ? paths.filter((p): p is string => typeof p === "string") : [];
	}
	if (toolName !== "edit") return [];
	// The tool_call event does not say which edit mode is active; the input's shape does, except
	// that three modes share `{ input: string }`, so those are inspected under each of them.
	const modes = typeof input.input === "string" ? ["hashline", "apply_patch", "sloppy"] : Array.isArray(input.edits) ? ["patch"] : ["replace"];
	const found = new Set<string>();
	for (const mode of modes) {
		try {
			for (const p of editInspect(mode, JSON.stringify(input)).paths) found.add(p);
		} catch {
			// This mode's grammar does not fit the payload.
		}
	}
	return [...found];
}

function resolveTarget(raw: string, cwd: string): string | undefined {
	const trimmed = raw.trim();
	if (trimmed === "" || /^[a-z][a-z0-9+.-]*:\/\//i.test(trimmed)) return undefined; // internal URLs
	const expanded = trimmed === "~" || trimmed.startsWith("~/") ? path.join(os.homedir(), trimmed.slice(1)) : trimmed;
	return path.resolve(cwd, expanded);
}

/** Whether a process is a shell, from its exe; busybox only when cmdline names a shell applet. */
async function isShell(proc: string): Promise<boolean> {
	const name = path.basename(await fs.readlink(`${proc}/exe`));
	if (name !== "busybox") return SHELLS[name] === true;
	const argv = (await fs.readFile(`${proc}/cmdline`, "utf8")).split("\0");
	const applet = path.basename(argv[0] ?? "");
	return SHELLS[applet === "busybox" ? (argv[1] ?? "") : applet] === true;
}

/** Every file the current user's shells (other than this process) hold open as a running script. */
export async function shellHeldFiles(): Promise<Holder[]> {
	const uid = process.getuid?.();
	const holders: Holder[] = [];
	const pids = (await fs.readdir("/proc")).filter(name => /^\d+$/.test(name) && Number(name) !== process.pid);
	await Promise.all(
		pids.map(async pid => {
			try {
				const proc = `/proc/${pid}`;
				if ((await fs.stat(proc)).uid !== uid) return;
				// The exe link first: a cmdline read takes the process's mmap lock and can hang.
				if (!(await isShell(proc))) return;
				let cmdline: string | undefined;
				for (const fd of await fs.readdir(`${proc}/fd`)) {
					if (Number(fd) < MIN_SCRIPT_FD) continue;
					try {
						// A script fd is read-only and close-on-exec; a `{lk}>lock`, a saved stdout or a
						// user's `exec 10<file` is not.
						const flags = Number.parseInt(/^flags:\s+([0-7]+)$/m.exec(await fs.readFile(`${proc}/fdinfo/${fd}`, "utf8"))?.[1] ?? "", 8);
						if (Number.isNaN(flags) || (flags & O_ACCMODE) !== 0 || (flags & O_CLOEXEC) === 0) continue;
						const st = await fs.stat(`${proc}/fd/${fd}`);
						if (!st.isFile()) continue;
						const file = (await fs.readlink(`${proc}/fd/${fd}`)).replace(/ \(deleted\)$/, "");
						cmdline ??= (await fs.readFile(`${proc}/cmdline`, "utf8")).split("\0").filter(Boolean).join(" ");
						holders.push({ pid: Number(pid), fd: Number(fd), cmdline, dev: st.dev, ino: st.ino, file });
					} catch {
						// The fd closed while we looked.
					}
				}
			} catch {
				// The process exited, or is not ours to read.
			}
		}),
	);
	return holders;
}

/** The holder whose file this target would rewrite, if any. */
async function matchTarget(target: string, holders: Holder[], globs: boolean): Promise<Holder | undefined> {
	// A target that does not exist is a new file, or (for ast_edit) a glob.
	const st: Stats | undefined = await fs.stat(target).catch(() => undefined);
	if (st?.isFile()) return holders.find(h => h.dev === st.dev && h.ino === st.ino);
	if (!globs) return undefined;
	if (st?.isDirectory()) {
		const dir = await fs.realpath(target);
		return holders.find(h => h.file.startsWith(`${dir}/`));
	}
	if (st === undefined && GLOB_CHARS.test(target)) {
		const glob = new Bun.Glob(target);
		return holders.find(h => glob.match(h.file));
	}
	return undefined;
}

function refusal(holder: Holder, toolName: string): string {
	return [
		`Running-script guard: nothing in this ${toolName} call ran. ${holder.file} is being run by pid ${holder.pid} (${holder.cmdline}).`,
		`${toolName} rewrites the file in place. The running shell reads its script from the file as it goes, so the new version would make it run shifted or garbled lines.`,
		`Wait for pid ${holder.pid} to finish, then send the call again; or write the new version to another name and \`mv\` it over ${path.basename(holder.file)} (a rename leaves the running copy reading the old file).`,
	].join("\n");
}

/** The running shell whose script one of these targets is, if any. */
async function findHolder(targets: string[], globs: boolean): Promise<Holder | undefined> {
	const holders = await shellHeldFiles();
	if (holders.length === 0) return undefined;
	for (const target of targets) {
		const holder = await matchTarget(target, holders, globs);
		if (holder) return holder;
	}
	return undefined;
}

function errorText(error: unknown): string {
	return error instanceof Error ? error.message : String(error);
}

/** `work`'s result, or "expired" if `ms` pass first (`work` goes on); the timer is cleared either way. */
async function within<T>(work: Promise<T>, ms: number): Promise<T | "expired"> {
	const { promise: expired, resolve: expire } = Promise.withResolvers<"expired">();
	const timer = setTimeout(() => expire("expired"), ms);
	try {
		return await Promise.race([work, expired]);
	} finally {
		clearTimeout(timer);
	}
}

export default function runningScriptGuard(pi: ExtensionAPI): void {
	const refuse = noProgressCap(pi, "running-script guard");
	pi.on("tool_call", async (event: CallEvent, ctx: Ctx) => {
		if (event.toolName !== "edit" && event.toolName !== "write" && event.toolName !== "ast_edit") return undefined;
		try {
			const targets = targetsOf(event.toolName, event.input)
				.map(raw => resolveTarget(raw, ctx.cwd))
				.filter((t): t is string => t !== undefined);
			if (targets.length === 0) return undefined;
			// omp refuses the call if this handler outlives its deadline, and a /proc read can hang:
			// past WALK_DEADLINE_MS the check is abandoned and the call runs.
			const found = await within(findHolder(targets, event.toolName === "ast_edit"), WALK_DEADLINE_MS);
			if (found === "expired") {
				pi.logger.debug("running-script-guard: check took longer than its deadline; skipped", { tool: event.toolName, deadlineMs: WALK_DEADLINE_MS });
				return undefined;
			}
			if (found) return refuse(event, refusal(found, event.toolName));
		} catch (error) {
			pi.logger.debug("running-script-guard: check skipped", { tool: event.toolName, error: errorText(error) });
		}
		return undefined;
	});
}
