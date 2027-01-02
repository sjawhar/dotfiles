#!/usr/bin/env bun
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";

const box = process.env.AGENTBOX_BOX ?? "unknown-box";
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
	const bin = `${dotfiles}/omp/plugins/node_modules/@sjawhar/pi-dispatch/bin`;
	const path = env.PATH ?? "";
	if (fs.existsSync(`${bin}/dispatch`) && !path.split(":").includes(bin)) out.PATH = path ? `${bin}:${path}` : bin;
	return out;
}

const stderrPath = logPath.replace(/\.log$/, "") + ".stderr.log";
const STDERR_CAP_BYTES = 1 << 20;
let stderrWritten = 0;

function appendStderr(chunk: Uint8Array): void {
	try {
		fs.mkdirSync(path.dirname(stderrPath), { recursive: true });
		if (stderrWritten + chunk.byteLength > STDERR_CAP_BYTES) {
			fs.writeFileSync(stderrPath, `--- restarted at ${new Date().toISOString()}, cap ${STDERR_CAP_BYTES} bytes ---\n`);
			stderrWritten = 0;
		}
		fs.appendFileSync(stderrPath, chunk);
		stderrWritten += chunk.byteLength;
	} catch {
	}
}

type OmpProcess = Bun.Subprocess<"inherit", "inherit", "pipe">;

function ompEnv(argv: string[]): Record<string, string | undefined> {
	return { ...process.env, ...dispatchEnv(argv, process.env), AGENTBOX_RUNNER_PID: String(process.pid) };
}

function spawnOmp(argv: string[]): OmpProcess {
	const child = Bun.spawn(argv, {
		stdio: ["inherit", "inherit", "pipe"],
		env: ompEnv(argv),
	});
	(async () => {
		try {
			for await (const chunk of child.stderr as ReadableStream<Uint8Array>) {
				process.stderr.write(chunk);
				appendStderr(chunk);
			}
		} catch {
		}
	})();
	return child;
}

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

export const OOM_BIAS_ADJ = 500;
const OOM_BIAS_INTERVAL_MS = 10_000;

export function childPids(pid: number, procRoot = "/proc"): number[] {
	const kids: number[] = [];
	let tids: string[];
	try {
		tids = fs.readdirSync(`${procRoot}/${pid}/task`);
	} catch {
		return kids;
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
		return undefined;
	}
}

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

	let child: OmpProcess | undefined;
	let startedAt = Date.now();
	let relaunch: { argv: string[]; sid: string } | undefined;
	let markedSid: string | undefined;
	let checking = false;
	let restarting = false;
	let shuttingDown = false;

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
			if (markedSid) clearRestarting(markedSid);
		});
	}
	process.on("SIGINT", () => {
		shuttingDown = true;
		note("SIGINT received: no relaunch will follow");
		relaunch = undefined;
	});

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
