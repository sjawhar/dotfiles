#!/usr/bin/env bun
// agentbox-run: the main process of an agent box running omp. omp is its
// child; the box lives as long as this process does.
//
// BEFORE YOU CHANGE ANYTHING HERE: a running box has the version of this file that existed
// when the box STARTED. This process is spawned once, at box creation, and nothing re-reads
// the file afterwards — not `dotfiles-follow`, not a restart in place, which re-execs omp and
// not the runner. So a fix here reaches a box only when that box is next created, and the
// boxes that most need a fix are the oldest ones, which are the last to get it.
// Measured 2026-11-08T03:22Z: `sessionIdFromArgv` (ecb30924; removed since by INFRA-1720, which
// restarts only from omp's own report) landed at 2026-11-07T00:43:39Z,
// and 48 of the 66 live boxes had started before it, the oldest on 11-05. One of them, the
// librarian lane's, was launched with `--resume <id>` and still answered "this box has no
// session yet" to a restart in-box at 02:46Z and a forced one at 03:13:33Z, because the code
// that reads that flag did not exist in its runner. Nothing on the host can fix such a box;
// only a new one can. Say so in what you write, and prefer a change that degrades safely in
// an old runner over one that needs the new code to be correct.
//
//   bun agentbox-run.ts omp [omp args…]
//
// Normally omp's exit is the box's exit (same code), and the launcher's
// close_box runs. SIGUSR1 asks for a restart instead: the session is the one
// the box's omp last reported in the session file (below); its transcript is
// checked in the box's store, scripts/agent-session (which the relaunch runs
// through) is asked whether it would start it (launcherRefusal), and only then is omp hung up (its
// ordinary graceful teardown: draft saved, session_shutdown handlers run), and
// a fresh `omp --resume <that session's file>` is spawned through the shim on
// PATH - so the new process picks up the current mise pin, plugin tree and
// config while the container, its workspace and /tmp stay. The relaunch carries
// no message: omp records a positional as a user message, so the `.` this used
// to send counted as text the person typed in the transcript store. Without one
// the agent would sit idle at the prompt, so the runner starts `agentbox move
// --wake`, which sends one Envoy notice (a custom message) once the new process
// has registered. The restart request is consumed
// before the relaunch: a replacement that dies on startup ends the box
// rather than looping. SIGHUP/SIGTERM (pane kill, docker stop) and SIGINT
// mean "go away" as before - forwarded, never followed by a relaunch.
//
// The runner and the box's omp talk through three files in the box's runtime
// directory, $XDG_RUNTIME_DIR, which the host sees at $RUN_BASE/<box>/run-user/
// (dispatch://INFRA-1720):
//   agentbox-session  written by omp (omp/extensions/session-env.ts): version=1,
//                     its pid, the id of the session it runs and that session's
//                     file. The only source of the session a restart resumes.
//   agentbox-runner   written by this runner at start: version=1 and its pid. A
//                     runner from before INFRA-1720 writes none, which is how the
//                     host tells a box that answers in the next file.
//   agentbox-restart  one line per restart request, appended in the signal handler
//                     before omp is signalled: `<UTC time> started|refused|busy <text>
//                     [request <id>]`. A caller leaves an empty file named by a fresh
//                     id in agentbox-restart.d before it signals, and reads only the
//                     line under its own id; every request waiting gets one.
//
// omp's own /restart cannot do this: it re-execs process.execPath, the
// versioned mise install path, so it never sees a new pin.
//
// The agent triggers it from its bash tool once its work is at a safe point
// (`agentbox restart <box>` on the host tells it so over Envoy) by running
// `agentbox restart`, which sends SIGUSR1 to $AGENTBOX_RUNNER_PID - exported
// to omp and so to its tools. (omp's builtin kill refuses the shell's
// ancestors, so a bare `kill -USR1` from the bash tool is rejected.)
//
// Every restart request, omp exit and relaunch is appended to
// ~/.cache/omp/agentbox/<box>.log (a mounted path, so it outlives the box).
// While omp runs it owns the pane, where a stray line would sit on its screen,
// so only the box's last line also goes to stderr; a box that ended is
// otherwise silent.
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";

const box = process.env.AGENTBOX_BOX ?? "unknown-box";
// The machine a move's marker names as `from=`: the host's name, which a box has as AGENTBOX_HOST.
const machine = process.env.AGENTBOX_HOST || os.hostname().split(".")[0];
const logPath = `${process.env.HOME}/.cache/omp/agentbox/${box}.log`;
const runtimeDir = process.env.XDG_RUNTIME_DIR || `/run/user/${process.getuid?.()}`;
const sessionReportPath = `${runtimeDir}/agentbox-session`;
const versionPath = `${runtimeDir}/agentbox-runner`;
const answerPath = `${runtimeDir}/agentbox-restart`;
const requestDir = `${runtimeDir}/agentbox-restart.d`;

function note(message: string, toStderr = false): void {
	const line = `agentbox-run ${new Date().toISOString()} ${box}: ${message}\n`;
	if (toStderr) process.stderr.write(line);
	try {
		fs.mkdirSync(path.dirname(logPath), { recursive: true });
		fs.appendFileSync(logPath, line);
	} catch (error) {
		process.stderr.write(`agentbox-run: cannot append to ${logPath}: ${error}\n`);
	}
}

// A relaunch in flight, so nothing outside this box restarts the session while its omp is down.
// `agentbox restart` hangs omp up and spawns a fresh one in the same container; for those seconds
// the session holds no transcript open, runs no process and registers nowhere, which is exactly
// what an off-box watcher reads as "dead". At 10:10Z on 2026-11-05 devbox-offbox-watch read that
// and asked the host to restart a session being restarted in place; only `agentbox new`'s own
// duplicate guard stopped there being two of it (dispatch://INFRA-993). The marker is written
// before the hang-up and removed once the new omp has registered on Envoy -- the wake notice
// already waits for that -- and `devbox-offbox-act live` prints it as a `restarting` reading.
// The directory is the log's, a mounted path, so the host can read what a box wrote.
const restartMarkerPath = (sid: string): string =>
	`${path.dirname(logPath)}/restarting-${sid}`;

function markRestarting(sid: string): void {
	try {
		fs.mkdirSync(path.dirname(logPath), { recursive: true });
		fs.writeFileSync(
			restartMarkerPath(sid),
			`session=${sid}\nbox=${box}\nmachine=${machine}\nat=${Math.floor(Date.now() / 1000)}\nrunner=${process.pid}\n`,
		);
	} catch (error) {
		// A marker that cannot be written must not stop a restart the agent asked for: the watcher
		// still has `agentbox new`'s duplicate guard behind it. Say so in the log and go on.
		note(`could not write the relaunch marker for ${sid}: ${error}`);
	}
}

function clearRestarting(sid: string): void {
	try {
		fs.rmSync(restartMarkerPath(sid), { force: true });
	} catch (error) {
		note(`could not remove the relaunch marker for ${sid}: ${error}`);
	}
}

// Relaunch argument filtering mirrors `flagConsumesValue` and
// `restartArgv` in omp v18.4.9-sami.20261001-204440,
// packages/coding-agent/src/cli/flag-tables.ts. It needs the full arity
// classification, not only session-source flags, so configuration values
// cannot be mistaken for positional prompts.
const STRING_VALUE_FLAGS: Record<string, true> = {
	"--cwd": true,
	"--config": true,
	"--add-dir": true,
	"--mode": true,
	"--fork": true,
	"--provider": true,
	"--model": true,
	"--smol": true,
	"--slow": true,
	"--plan": true,
	"--prewalk-into": true,
	"--plan-yolo-into": true,
	"--max-time": true,
	"--service-tier": true,
	"--reduce-motion": true,
	"--api-key": true,
	"--system-prompt": true,
	"--system-prompt-template": true,
	"--append-system-prompt": true,
	"--provider-session-id": true,
	"--prompt-cache-key": true,
	"--session-dir": true,
	"--models": true,
	"--tools": true,
	"--thinking": true,
	"--export": true,
	"--hook": true,
	"--extension": true,
	"-e": true,
	"--trusted-extension": true,
	"--plugin-dir": true,
	"--skills": true,
	"--approval-mode": true,
};
const OPTIONAL_VALUE_FLAGS: Record<string, true> = { "--resume": true, "-r": true, "--session": true };
const EXTENSION_SHADOWABLE_STRING_FLAGS: Record<string, true> = { "--plan": true };
const VALUELESS_FLAGS: Record<string, true> = {
	"--help": true,
	"--version": true,
	"--allow-home": true,
	"--continue": true,
	"--from-claude": true,
	"--from-codex": true,
	"--no-session": true,
	"--no-tools": true,
	"--no-lsp": true,
	"--no-pty": true,
	"--hide-thinking": true,
	"--advisor": true,
	"--external-thinking": true,
	"--prewalk": true,
	"--no-prewalk": true,
	"--plan-yolo": true,
	"--print": true,
	"--print-thoughts": true,
	"--no-extensions": true,
	"--no-skills": true,
	"--no-rules": true,
	"--no-title": true,
	"--no-ui": true,
	"--auto-approve": true,
	"--yolo": true,
};
const SESSION_SOURCE_FLAGS: Record<string, true> = {
	"--resume": true,
	"-r": true,
	"--session": true,
	"--restore": true,
	"--continue": true,
	"-c": true,
	"--fork": true,
	"--from-claude": true,
	"--from-codex": true,
	// omp refuses `--session-id` beside `--resume` ("--session-id selects the session itself"), and a
	// relaunch always ends with `--resume <file>`, so a box launched with an id could not restart.
	"--session-id": true,
};

function flagConsumesValue(flag: string, next: string | undefined): boolean {
	if (flag.startsWith("--") && flag.includes("=")) return false;
	if (next === undefined) return false;
	if (STRING_VALUE_FLAGS[flag]) return true;
	const valueLike = !next.startsWith("-");
	if (EXTENSION_SHADOWABLE_STRING_FLAGS[flag]) return valueLike;
	if (OPTIONAL_VALUE_FLAGS[flag]) return valueLike && next.length > 0;
	return (
		flag.startsWith("--") &&
		!flag.includes("=") &&
		!STRING_VALUE_FLAGS[flag] &&
		!OPTIONAL_VALUE_FLAGS[flag] &&
		!VALUELESS_FLAGS[flag] &&
		valueLike
	);
}

// The launch flags, without any session source or prompt, then `--resume <session>`: a restart
// passes the session's file, which names it in either session store.
export function relaunchArgv(argv: string[], session: string): string[] {
	const kept: string[] = [];
	for (let i = 0; i < argv.length; i++) {
		const arg = argv[i];
		if (i === 0) {
			kept.push(arg);
			continue;
		}
		if (arg === "--") break;
		if (!arg.startsWith("-")) continue;
		const consumesNext = flagConsumesValue(arg, argv[i + 1]);
		const flag = arg.startsWith("--") ? arg.split("=", 1)[0] : arg;
		if (SESSION_SOURCE_FLAGS[flag]) {
			if (consumesNext) i++;
			continue;
		}
		kept.push(arg);
		if (consumesNext) kept.push(argv[++i]);
	}
	return [...kept, "--resume", session];
}

const RESTART_WAKE_NOTICE =
	"agentbox: the restart is done: this session was resumed in the same box on the host's current omp. Go on with the work you were doing before the restart. (An automated notice from agentbox, not a person.)";

// Wake the resumed session over Envoy (scripts/agentbox move_wake), appending to this box's log,
// and remove the relaunch marker once that session has registered -- which is what the waker
// waits for. A wake that never comes (a resume that does not register) leaves the marker to
// expire on the reader's side, which devbox-offbox-watch does after 180 s; a waker that stops on
// a credential refused again and again removes it when it stops.
function wakeOverEnvoy(sid: string): void {
	try {
		Bun.spawn(["sh", "-c", 'agentbox move --wake "$1" "$2" >>"$3" 2>&1; rm -f "$4"', "sh", sid, RESTART_WAKE_NOTICE, logPath, restartMarkerPath(sid)], {
			stdio: ["ignore", "ignore", "ignore"],
		}).unref();
	} catch (error) {
		note(`could not start the Envoy waker for ${sid}: ${error}`);
		clearRestarting(sid);
	}
}

// A session `agentbox move --to <machine>` moved off this machine runs there now, and one
// session id must never run on two machines at once (dispatch://INFRA-993). The move leaves a
// marker, `agentbox-moved`, in the session's own directory (the transcript path without
// `.jsonl`) and the same file as ~/.omp/agentbox-moved/<session id>; scripts/agent-session
// refuses the same launches on the host, by the same rules. The marker counts only on the
// machine it names as `from=` (AGENTBOX_HOST in a box, which has a hostname of its own).
// Returns the refusal, or undefined when the launch may go ahead.
export function movedRefusal(argv: string[], home: string, machine: string): string | undefined {
	let target: string | undefined;
	let continueTarget: string | undefined;
	for (let i = 1; i < argv.length; i++) {
		const arg = argv[i];
		if (arg === "--") break;
		if (/^(--resume|-r|--session|--restore|--session-id)$/.test(arg) && i + 1 < argv.length) target = argv[i + 1];
		else if (/^(--resume|--session|--restore|--session-id)=/.test(arg)) target = arg.slice(arg.indexOf("=") + 1);
		else if (!continueTarget && (arg === "--continue" || arg === "-c")) {
			const next = argv[i + 1]?.toLowerCase();
			if (next && SESSION_UUID.test(next)) continueTarget = next;
		}
	}
	target ||= continueTarget;
	if (!target) return undefined;
	const index = `${home}/.omp/agentbox-moved`;
	const markers: string[] = [];
	if (target.endsWith(".jsonl")) {
		markers.push(`${target.slice(0, -".jsonl".length)}/agentbox-moved`);
		const m = /_([0-9a-f-]{36})\.jsonl$/.exec(target);
		if (m) markers.push(`${index}/${m[1]}`);
	} else if (/^[0-9a-f-]+$/.test(target)) {
		try {
			for (const name of fs.readdirSync(index)) if (name.startsWith(target)) markers.push(`${index}/${name}`);
		} catch {}
	}
	for (const marker of markers) {
		let text: string;
		try {
			text = fs.readFileSync(marker, "utf8");
		} catch {
			continue;
		}
		const field = (k: string) => new RegExp(`^${k}=(.*)$`, "m").exec(text)?.[1] ?? "";
		if (field("from") !== machine) continue;
		return `this session moved to ${field("to")} at ${field("time")} (marker ${marker}); it runs there now, and one session must not run on two machines. Resume it on ${field("to")}.`;
	}
	return undefined;
}

// The session a restart resumes is the one the box's omp reported in agentbox-session
// (omp/extensions/session-env.ts) and nothing else (dispatch://INFRA-1720). The runner used to
// guess: the transcript omp held open, else the newest one in a directory named after the box,
// else its own `--resume` flag. Each guess was wrong for some session -- one idle after a resume
// holds no writer, one working in a shared tree names its directory after that tree, one that
// forked or switched since its launch makes the flag stale -- and a wrong guess resumed the wrong session.
// A report written by an earlier omp (pid not the running one's) is refused like a missing one.
// Check the reported path in the store this box uses before hanging up omp.
const SESSION_UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
const NOT_REPORTED = "the session did not report its id";

async function reportedSession(ompPid: number): Promise<{ sid: string; file: string } | { refusal: string }> {
	let text: string;
	try {
		if (!fs.statSync(sessionReportPath).isFile()) return { refusal: `${NOT_REPORTED}: ${sessionReportPath} holds no report` };
		text = fs.readFileSync(sessionReportPath, "utf8");
	} catch {
		return { refusal: `${NOT_REPORTED}: there is no ${sessionReportPath}` };
	}
	const m = /^version=1\npid=(\d+)\nsession=([^\n]*)\nfile=([^\n]*)\n$/.exec(text);
	if (!m || !SESSION_UUID.test(m[2]) || !path.isAbsolute(m[3])) {
		return { refusal: `${NOT_REPORTED}: ${sessionReportPath} is not a version=1 report of a session id and an absolute file` };
	}
	if (Number(m[1]) !== ompPid) {
		return { refusal: `${NOT_REPORTED}: ${sessionReportPath} was written by omp pid ${m[1]}, not by the omp running now (pid ${ompPid})` };
	}
	if (process.env.OMP_SESSION_STORAGE === "sql") {
		try {
			const probe = Bun.spawn(
				["/usr/bin/python3", path.join(import.meta.dir, "omp-session-adopt.py"), "stored", "--", m[3]],
				{ stdin: "ignore", stdout: "ignore", stderr: "pipe" },
			);
			const [status, error] = await Promise.all([probe.exited, new Response(probe.stderr).text()]);
			if (status === 0) return { sid: m[2], file: m[3] };
			const why = error.trim();
			return { refusal: `session ${m[2]}: no readable row in omp_sessions for ${m[3]}${why ? ` (${why})` : ""}` };
		} catch (error) {
			return { refusal: `session ${m[2]}: could not check ${m[3]} in omp_sessions (${error})` };
		}
	}
	let isFile = false;
	try {
		isFile = fs.statSync(m[3]).isFile();
	} catch {}
	if (!isFile) return { refusal: `session ${m[2]}: its file ${m[3]} is not a regular file, so there is nothing to resume` };
	return { sid: m[2], file: m[3] };
}

type ExecRecovery = { session: string; file: string };

function consumeExecRecovery(): ExecRecovery | undefined {
	const filename = path.join(runtimeDir, "agentbox-exec-recovery");
	let fd: number;
	try {
		fd = fs.openSync(filename, fs.constants.O_RDONLY | fs.constants.O_NOFOLLOW | fs.constants.O_NONBLOCK);
	} catch (error) {
		if ((error as NodeJS.ErrnoException).code === "ENOENT") return undefined;
		throw error;
	}
	try {
		const stat = fs.fstatSync(fd);
		if (!stat.isFile() || stat.size > 8192) throw new Error("invalid recovery record size or type");
		const record = JSON.parse(fs.readFileSync(fd, "utf8"));
		const storage = process.env.OMP_SESSION_STORAGE === "sql" ? "sql" : "file";
		if (record?.version !== 1 || record.storage !== storage || typeof record.session !== "string" ||
			!SESSION_UUID.test(record.session) || typeof record.file !== "string" || !path.isAbsolute(record.file) ||
			!record.file.endsWith(`_${record.session}.jsonl`) || /[\0\n\r]/.test(record.file)) {
			throw new Error("invalid recovery session, transcript path or storage");
		}
		if (storage === "file" && !fs.statSync(record.file).isFile()) {
			throw new Error("the recovery transcript is not a regular file");
		}
		fs.unlinkSync(filename);
		return { session: record.session, file: record.file };
	} finally {
		fs.closeSync(fd);
	}
}

// One line per restart request, for `agentbox restart` on the host or in the box to read back.
// Appended in the signal handler, before omp is signalled, so the line is there by the time
// anything can see the restart happen. A request a caller left in requestDir (below) is answered
// under its id, ` [request <id>]` at the end of the line, and its file removed: that id, not the
// line's place in the file, is how a caller finds its own answer.
function answer(word: "started" | "refused" | "busy", text: string, request?: string): void {
	const tag = request ? ` [request ${request}]` : "";
	note(`restart request: ${word}: ${text}${tag}`);
	try {
		fs.appendFileSync(answerPath, `${new Date().toISOString()} ${word} ${text.replace(/\n/g, " ")}${tag}\n`);
	} catch (error) {
		note(`could not append to ${answerPath}: ${error}`);
	}
	if (!request) return;
	answeredRequests.add(request);
	try {
		fs.unlinkSync(`${requestDir}/${request}`);
	} catch {}
}

// The restart requests waiting for an answer, oldest first. `agentbox restart` writes an empty file
// named by a fresh id into requestDir, then signals; a signal carries no sender, and two sent
// together can arrive as one, so on 2026-11-16 two callers could both read the first one's
// `started` from its place in the file. Each is answered under its own id instead. A request older
// than STALE_REQUEST_MS is one whose caller is gone (it waits 15 s, and withdraws its request when
// it gives up, unless it was killed): it is deleted unanswered, so it never takes a live caller's turn.
const answeredRequests = new Set<string>();
export const STALE_REQUEST_MS = 60_000;
export function pendingRequests(dir: string, answered: Set<string> = new Set(), now = Date.now()): string[] {
	let names: string[] = [];
	try {
		names = fs.readdirSync(dir);
	} catch {
		return [];
	}
	return names
		.filter((name) => {
			if (!/^[A-Za-z0-9._-]{1,80}$/.test(name) || answered.has(name)) return false;
			try {
				if (now - fs.statSync(`${dir}/${name}`).mtimeMs <= STALE_REQUEST_MS) return true;
				fs.unlinkSync(`${dir}/${name}`);
			} catch {}
			return false;
		})
		.sort();
}

// The Dispatch and Envoy environment of a host session, for the omp of a box: the pi-envoy
// extension sets it in the omp it loads in, but a box's tool shells on sami-devbox had none of it
// (BET-561 session 01a19e2e exported it by hand, 2026-11-03), so `dispatch` was not on PATH and
// uploads failed. Each value already set wins: DISPATCH_HOST (omp), ENVOY_CONFIG_FILE (the
// session's envoy.json, when it exists), DISPATCH_SESSION_ID (the id the launch resumes, from
// its transcript path or a bare id), and the plugin's bin directory first on PATH.
export function dispatchEnv(argv: string[], env: Record<string, string | undefined>): Record<string, string> {
	const out: Record<string, string> = {};
	const home = env.HOME ?? "";
	const dotfiles = env.DOTFILES_DIR || `${home}/.dotfiles`;
	if (!env.DISPATCH_HOST) out.DISPATCH_HOST = "omp";
	if (!env.ENVOY_CONFIG_FILE) {
		const file = `${env.XDG_CONFIG_HOME || `${home}/.config`}/legion/envoy.json`;
		if (fs.existsSync(file)) out.ENVOY_CONFIG_FILE = file;
	}
	if (!env.DISPATCH_SESSION_ID) {
		let continueTarget: string | undefined;
		for (let i = 1; i < argv.length; i++) {
			const arg = argv[i];
			if (arg === "--") break;
			let value: string | undefined;
			if (/^(--resume|-r|--session|--restore|--session-id)$/.test(arg) && i + 1 < argv.length) value = argv[i + 1];
			else if (/^(--resume|--session|--restore|--session-id)=/.test(arg)) value = arg.slice(arg.indexOf("=") + 1);
			else if (!continueTarget && (arg === "--continue" || arg === "-c")) {
				const next = argv[i + 1]?.toLowerCase();
				if (next && SESSION_UUID.test(next)) continueTarget = next;
			}
			if (value === undefined) continue;
			const id = /_([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.jsonl$/.exec(value)?.[1] ??
				/^([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$/.exec(value)?.[1];
			if (id) out.DISPATCH_SESSION_ID = id;
		}
		if (!out.DISPATCH_SESSION_ID && continueTarget) out.DISPATCH_SESSION_ID = continueTarget;
	}
	const bin = `${dotfiles}/omp/plugins/node_modules/@sjawhar/pi-envoy/bin`;
	const path = env.PATH ?? "";
	if (fs.existsSync(`${bin}/dispatch`) && !path.split(":").includes(bin)) out.PATH = path ? `${bin}:${path}` : bin;
	return out;
}

// omp's stderr goes to the pane AND to a file. Bun writes its panic and its bun.report URL
// there and nowhere else: the box runs with `--log-driver none`, so docker keeps nothing, and
// the pane is replaced by the next restart. Three aborts on 2026-11-07 left no reason at all.
// stdout is deliberately left inherited -- it is a full-screen TUI, and teeing it would bury
// the one useful line under megabytes of redraw.
const stderrPath = logPath.replace(/\.log$/, "") + ".stderr.log";
const STDERR_CAP_BYTES = 1 << 20;
let stderrWritten = 0;

function appendStderr(chunk: Uint8Array): void {
	try {
		fs.mkdirSync(path.dirname(stderrPath), { recursive: true });
		if (stderrWritten + chunk.byteLength > STDERR_CAP_BYTES) {
			// The end of a crash is the part worth keeping, so start again rather than stop.
			fs.writeFileSync(stderrPath, `--- restarted at ${new Date().toISOString()}, cap ${STDERR_CAP_BYTES} bytes ---\n`);
			stderrWritten = 0;
		}
		fs.appendFileSync(stderrPath, chunk);
		stderrWritten += chunk.byteLength;
	} catch {
		// A stderr capture must never be able to stop a box from running.
	}
}

/** The omp the runner runs: its stdin and stdout are the pane's, its stderr a pipe it tees. */
type OmpProcess = Bun.Subprocess<"inherit", "inherit", "pipe">;

// The environment of the omp the runner starts, and of the launcher check before a restart.
function ompEnv(argv: string[]): Record<string, string | undefined> {
	return { ...process.env, ...dispatchEnv(argv, process.env), AGENTBOX_RUNNER_PID: String(process.pid) };
}

function spawnOmp(argv: string[]): OmpProcess {
	const child = Bun.spawn(argv, {
		stdio: ["inherit", "inherit", "pipe"],
		env: ompEnv(argv),
	});
	// Straight through to the pane as before, and into the file on the way.
	(async () => {
		try {
			for await (const chunk of child.stderr as ReadableStream<Uint8Array>) {
				process.stderr.write(chunk);
				appendStderr(chunk);
			}
		} catch {
			// The pipe closing with the child is normal.
		}
	})();
	return child;
}

// `omp` on PATH is shims/omp, which execs scripts/agent-session: the launcher decides the session's
// store and checks the session, and refuses a launch it cannot make. It decides at the relaunch,
// after the hang-up, where a refusal ends the box: on 2026-12-22 and 2026-12-24 it refused four
// relaunches the runner's own check had passed ("omp-session-dsn: agentbox-… has no SQL route"),
// and each box ended with its session. So before a restart the runner asks the launcher in its
// prepare-only mode (AGENT_SESSION_PREPARE_ONLY, as the host asks it before `agentbox new`), which
// runs those decisions and starts nothing, as a child of this runner with the relaunch's argv and
// environment, as the relaunch will be. Returns the refusal, or undefined when the launcher would
// start the relaunch.
const LAUNCHER_CHECK_MS = 120_000;
async function launcherRefusal(argv: string[]): Promise<string | undefined> {
	try {
		const check = Bun.spawn([path.join(import.meta.dir, "agent-session"), ...argv], {
			env: { ...ompEnv(argv), AGENT_SESSION_PREPARE_ONLY: "1" },
			stdin: "ignore",
			stdout: "ignore",
			stderr: "pipe",
			timeout: LAUNCHER_CHECK_MS,
		});
		const [status, error] = await Promise.all([check.exited, new Response(check.stderr).text()]);
		if (status === 0) return undefined;
		const why = error.trim() || (check.signalCode ? `no answer within ${LAUNCHER_CHECK_MS / 1000} s` : "no reason given");
		return `the launcher (scripts/agent-session) would refuse the relaunch (exit ${status ?? check.signalCode}): ${why}`;
	} catch (error) {
		return `could not ask the launcher (scripts/agent-session) about the relaunch (${error})`;
	}
}

// OOM bias inside the box (dispatch://INFRA-702). At the box's memory limit the kernel kills
// the box process with the largest badness: its RSS plus oom_score_adj × limit / 1000. With
// every adj at 0 that is often omp, and the session dies with its subagents. The runner
// raises the other processes from inside the box: every
// child of the runner but omp (dockerd, the relays) and every child of omp is raised, with the
// descendants it already has, and anything forked later inherits +500 from its parent. At +500
// under a 24 GiB limit each raised process scores 12 GiB more, so among them the largest still
// goes first, and omp outlives any of them. The runner and omp stay at 0: either one dying ends
// the box. Raising an adj of one's own process needs no privilege; nothing is ever lowered.
export const OOM_BIAS_ADJ = 500;
const OOM_BIAS_INTERVAL_MS = 10_000;

export function childPids(pid: number, procRoot = "/proc"): number[] {
	const kids: number[] = [];
	let tids: string[];
	try {
		tids = fs.readdirSync(`${procRoot}/${pid}/task`);
	} catch {
		return kids; // gone
	}
	for (const tid of tids) {
		try {
			for (const word of fs.readFileSync(`${procRoot}/${pid}/task/${tid}/children`, "utf8").split(" ")) {
				const kid = Number(word);
				if (kid > 0) kids.push(kid);
			}
		} catch {}
	}
	return kids;
}

function readAdj(pid: number, procRoot: string): number | undefined {
	try {
		return Number(fs.readFileSync(`${procRoot}/${pid}/oom_score_adj`, "utf8").trim());
	} catch {
		return undefined; // gone
	}
}

// Raise `top` and every descendant it has now to `adj`; returns how many were raised.
function raiseTree(top: number, adj: number, procRoot: string): number {
	let raised = 0;
	const seen = new Set<number>();
	const stack = [top];
	while (stack.length > 0) {
		const pid = stack.pop() as number;
		if (seen.has(pid)) continue;
		seen.add(pid);
		const current = readAdj(pid, procRoot);
		if (current === undefined) continue;
		if (current < adj) {
			try {
				fs.writeFileSync(`${procRoot}/${pid}/oom_score_adj`, String(adj));
				raised++;
			} catch {}
		}
		stack.push(...childPids(pid, procRoot));
	}
	return raised;
}

// One pass. A direct child already at `adj` was raised before it forked, so its descendants
// inherited `adj` and are not walked again.
export function oomBiasPass(runnerPid: number, ompPid: number, adj = OOM_BIAS_ADJ, procRoot = "/proc"): number {
	const tops = [...childPids(runnerPid, procRoot).filter((pid) => pid !== ompPid), ...childPids(ompPid, procRoot)];
	let raised = 0;
	for (const pid of tops) {
		const current = readAdj(pid, procRoot);
		if (current !== undefined && current < adj) raised += raiseTree(pid, adj, procRoot);
	}
	return raised;
}

if (import.meta.main) {
	let launchArgv = process.argv.slice(2);
	if (launchArgv[0] !== "omp") {
		process.stderr.write("agentbox-run: usage: agentbox-run.ts omp [args…]\n");
		process.exit(2);
	}
	let recovery: ExecRecovery | undefined;
	try {
		recovery = consumeExecRecovery();
		if (recovery) launchArgv = relaunchArgv(launchArgv, recovery.file);
		// The previous container can have assigned the same namespace PID to its omp.
		if (recovery) fs.rmSync(sessionReportPath, { force: true });
	} catch (error) {
		note(`could not resume after restoring Docker exec: ${error}`, true);
		process.exit(3);
	}
	const home = process.env.HOME ?? "";
	const refusedAtStart = movedRefusal(launchArgv, home, machine);
	if (refusedAtStart) {
		note(`refused: ${refusedAtStart}`, true);
		process.exit(3);
	}

	// The signal handlers come first, before the version file and before omp: the host signals a
	// box once `agentbox-runner` names its runner, and a SIGUSR1 that came before its handler was
	// in place took the signal's default action, which ended the runner and the box with it (seen
	// under load on sami-devbox, 2026-11-16, as a request that never got its answer).
	let child: OmpProcess | undefined;
	let startedAt = Date.now();
	let relaunch: { argv: string[]; sid: string } | undefined;
	// The session a relaunch marker was written for, so the box's own shutdown can remove it.
	let markedSid: string | undefined;
	let checking = false;
	let restarting = false;
	let shuttingDown = false;

	// Reserve the waiting requests before the store check yields, so each gets only one answer.
	process.on("SIGUSR1", async () => {
		const pending = pendingRequests(requestDir, answeredRequests);
		for (const id of pending) answeredRequests.add(id);
		const [request, ...others] = pending;
		const reply = (word: "started" | "refused" | "busy", text: string): void => {
			answer(word, text, request);
			for (const other of others) {
				if (word === "started") answer("busy", "another restart request came first; this one is ignored", other);
				else answer(word, text, other);
			}
		};
		if (shuttingDown) return reply("refused", "the box is shutting down");
		if (restarting || checking) return reply("busy", "a restart is already in progress; this signal is ignored");
		if (!child) return reply("refused", "omp has not started yet; omp left as it is");
		const running = child;
		checking = true;
		const session = await reportedSession(running.pid);
		checking = false;
		if (shuttingDown || child !== running) return reply("refused", "omp ended during the restart check");
		if ("refusal" in session) return reply("refused", `${session.refusal}; omp left running`);
		const argv = relaunchArgv(launchArgv, session.file);
		const moved = movedRefusal(argv, home, machine);
		if (moved) return reply("refused", moved);
		checking = true;
		const launcher = await launcherRefusal(argv);
		checking = false;
		if (shuttingDown || child !== running) return reply("refused", "omp ended during the restart check");
		if (launcher) return reply("refused", `${launcher}; omp left running`);
		restarting = true;
		relaunch = { argv, sid: session.sid };
		// Before the hang-up, never after it: the gap this marker covers starts here.
		markedSid = session.sid;
		markRestarting(session.sid);
		reply("started", `session ${session.sid}: hanging up omp (pid ${running.pid}) to resume ${session.file}`);
		running.kill("SIGHUP");
	});
	for (const sig of ["SIGHUP", "SIGTERM"] as const) {
		process.on(sig, () => {
			shuttingDown = true;
			note(`${sig} received: shutting omp down, no relaunch`);
			relaunch = undefined;
			child?.kill(sig);
			// The box is going away, so no relaunch follows and a marker from a relaunch that
			// was already in flight must not outlive it.
			if (markedSid) clearRestarting(markedSid);
		});
	}
	// Ctrl-C reaches omp itself (same foreground process group); only make sure
	// no relaunch follows.
	process.on("SIGINT", () => {
		shuttingDown = true;
		note("SIGINT received: no relaunch will follow");
		relaunch = undefined;
	});

	// Written whole before omp starts, so the host never reads half of it.
	try {
		fs.writeFileSync(`${versionPath}.${process.pid}.tmp`, `version=1\npid=${process.pid}\n`);
		fs.renameSync(`${versionPath}.${process.pid}.tmp`, versionPath);
	} catch (error) {
		note(`could not write ${versionPath}: ${error}`);
	}
	let running = spawnOmp(launchArgv);
	child = running;
	startedAt = Date.now();
	note(`omp started (pid ${running.pid}): ${launchArgv.join(" ")}`);
	if (recovery) wakeOverEnvoy(recovery.session);
	const oomBias = setInterval(() => {
		try {
			oomBiasPass(process.pid, running.pid);
		} catch (error) {
			note(`oom bias pass failed: ${error}`);
		}
	}, OOM_BIAS_INTERVAL_MS);
	oomBias.unref();

	for (;;) {
		const code = await running.exited;
		const ran = `after ${Math.round((Date.now() - startedAt) / 1000)}s (exit code ${code ?? "none"}, signal ${running.signalCode ?? "none"})`;
		if (shuttingDown || relaunch === undefined) {
			note(`omp (pid ${running.pid}) exited ${ran}; the box ends`, true);
			process.exit(code ?? 1);
		}
		const next = relaunch;
		relaunch = undefined;
		restarting = false;
		running = spawnOmp(next.argv);
		child = running;
		startedAt = Date.now();
		note(`omp exited ${ran} for the restart; relaunched (pid ${running.pid}): ${next.argv.join(" ")}`);
		wakeOverEnvoy(next.sid);
	}
}
