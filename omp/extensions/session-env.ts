import { execFile, execFileSync } from "node:child_process";
import { existsSync, realpathSync, renameSync, statSync, writeFileSync } from "node:fs";
import { mkdir, rename, writeFile } from "node:fs/promises";
import { homedir } from "node:os";
import path from "node:path";
import { promisify } from "node:util";
import type { ExtensionAPI } from "@oh-my-pi/pi-coding-agent";

const UUID = "[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}";
export const TOP_LEVEL_TRANSCRIPT = new RegExp(`^\\d{4}-\\d{2}-\\d{2}T[\\d-]+Z_(${UUID})\\.jsonl$`);
const SESSION_DIRECTORY = new RegExp(`^\\d{4}-\\d{2}-\\d{2}T[\\d-]+Z_(${UUID})$`);

export function attributedSessionId(file: string): string | undefined {
	const own = TOP_LEVEL_TRANSCRIPT.exec(path.basename(file))?.[1];
	if (own) return own;
	for (let dir = path.dirname(file); dir !== path.dirname(dir); dir = path.dirname(dir)) {
		const id = SESSION_DIRECTORY.exec(path.basename(dir))?.[1];
		if (id) return isRegularFile(`${dir}.jsonl`) ? id : undefined;
	}
	return undefined;
}

function isRegularFile(file: string): boolean {
	try {
		return statSync(file).isFile();
	} catch {
		return false;
	}
}

const ATTRIBUTION_OVERLAY = /^omp-attribution-.*\.toml$/;
const OVERLAY_DIR = path.join(homedir(), ".cache", "omp", "jj");
const JJ_CONFIG_PATH_TIMEOUT_MS = 10_000;
const AGENT_SECRETS_TIMEOUT_MS = 10_000;
const execFileAsync = promisify(execFile);
const askedHelper = new Set<string>();
// The name this process signs as at the helper: its own, which a register took, or, in an omp inside another
// session's tree, that session's.
let helperName: Promise<{ name: string; own: boolean } | undefined> = Promise.resolve(undefined);

function isSocket(file: string): boolean {
	try {
		return statSync(file).isSocket();
	} catch {
		return false;
	}
}

// The broker refuses a session name that holds a '.', so the suffix has none.
export function helperSessionName(id: string, env: NodeJS.ProcessEnv = process.env): string {
	return env.DOTFILES_AGENT_SECRETS_POD_DIR ? `${id}-helper` : id;
}

const CHILD_REFUSAL = /this process is in session (\S+), which cannot become session /;

function helperSocket(): string {
	return (
		process.env.AGENT_SECRETS_HELPER_SOCK ||
		path.join(process.env.XDG_RUNTIME_DIR || `/run/user/${process.getuid?.() ?? 0}`, "agent-secrets", "helper.sock")
	);
}

function failureText(error: unknown): string {
	const stderr = error && typeof error === "object" && "stderr" in error && typeof error.stderr === "string" ? error.stderr.trim() : "";
	return stderr || String(error);
}

function nameSessionToHelper(id: string, report: (message: string) => void): void {
	if (process.env.AGENTBOX_BOX || askedHelper.has(id)) return;
	const sock = helperSocket();
	if (!isSocket(sock)) return;
	askedHelper.add(id);
	const env = { ...process.env, AGENT_SECRETS_HELPER_SOCK: sock };
	const name = helperSessionName(id);
	helperName = helperName.then(async named => {
		if (named) return named;
		try {
			await execFileAsync("agent-secrets", ["register", "--session-id", name], { env, timeout: AGENT_SECRETS_TIMEOUT_MS, killSignal: "SIGKILL" });
			return { name, own: true };
		} catch (error) {
			const why = failureText(error);
			const inside = CHILD_REFUSAL.exec(why);
			if (inside) {
				report(`session-env: this omp runs inside the process tree of session ${inside[1]}, so its agent-secrets calls sign as that session; it takes no broker identity of its own`);
				return { name: inside[1], own: false };
			}
			report(
				`session-env: agent-secrets register --session-id ${name} failed, so this session may have no broker identity, and a helper restart ends any it has. Run that command again from this session's shell with --wait 10; if the helper refuses it again (it refuses a call with no omp above it), quit and run ~/.dotfiles/shims/omp --resume ${id}, which registers the session as it starts. Reason: ${why.split("\n").at(-1)}`,
			);
			return undefined;
		}
	});
}

// This checkout: its agent-secrets/broker-url.sh finds the broker as the MCP launchers do.
const DOTFILES = path.join(path.dirname(realpathSync(import.meta.path)), "..", "..");

// What a switch may spend on broker calls, inside omp's 30 s limit for a session event handler.
const SWITCH_BUDGET_MS = 25_000;

function agentSecrets(args: string[], session: string | undefined, deadline: number): Promise<{ stdout: string }> {
	const remaining = deadline - Date.now();
	if (remaining <= 0) return Promise.reject(new Error("the switch ran out of time for the broker"));
	const sock = helperSocket();
	const env = { DOTFILES_DIR: DOTFILES, ...process.env, ...(session ? { OMP_SESSION_ID: session } : {}), ...(isSocket(sock) ? { AGENT_SECRETS_HELPER_SOCK: sock } : {}) };
	const script = '. "$0" && exec agent-secrets "$@"';
	const options = { env, timeout: Math.min(AGENT_SECRETS_TIMEOUT_MS, remaining), killSignal: "SIGKILL" as const };
	return execFileAsync("sh", ["-c", script, path.join(DOTFILES, "agent-secrets", "broker-url.sh"), ...args], options);
}

type BrokerItem = { grant_id?: string; request_id?: string; session_id?: string | null };
type Notice = { message: string; type: "info" | "warning" };

// Ends the grants and cancels the pending requests of session `left` at a switch, so the next session asks for its
// own keys. The broker names an item by its session
// (`attributed`), or under a helper by the name this process registered (`held`); an omp inside another session's
// tree ends nothing. Each revoke or cancel is sent as the session the item names, the only one the broker obeys.
async function endGrants(left: string, attributed: string | undefined, held: typeof helperName, deadline: number): Promise<Notice[]> {
	const yourShell = "from your own shell, run `agent-secrets grant list` and end each grant with `agent-secrets grant revoke <grant_id>`";
	const failed = (what: string, error: unknown): Notice => ({ message: `session-env: could not ${what} of session ${left} (${failureText(error).split("\n").at(-1)}); ${yourShell}`, type: "warning" });
	const named = await held;
	if (named?.own === false) return [];
	let source: string;
	try {
		source = (await agentSecrets(["identity", "--source"], attributed, deadline)).stdout;
	} catch (error) {
		return failureText(error).includes("no broker identity") ? [] : [failed("tell which broker identity holds the grants", error)];
	}
	const owner = source.startsWith("helper:") ? named?.name : attributed;
	if (!owner) return [];
	let self: { grants?: BrokerItem[] | null; pending_requests?: BrokerItem[] | null };
	try {
		self = JSON.parse((await agentSecrets(["self", "--json"], undefined, deadline)).stdout);
	} catch (error) {
		return [failed("list the broker grants", error)];
	}
	const notices: Notice[] = [];
	let ended = 0;
	let cancelled = 0;
	const grants = (self.grants ?? []).filter(item => item.session_id === owner).map(item => ({ verb: "revoke", id: String(item.grant_id) }));
	const requests = (self.pending_requests ?? []).filter(item => item.session_id === owner).map(item => ({ verb: "cancel", id: String(item.request_id) }));
	const items = [...grants, ...requests];
	// Four at a time, as many as the listing holds.
	const worker = async () => {
		for (let item = items.shift(); item; item = items.shift()) {
			const { verb, id } = item;
			try {
				await agentSecrets([verb, id], owner, deadline);
				if (verb === "revoke") ended++;
				else cancelled++;
			} catch (error) {
				// The broker cancels only a pending request: one approved since the listing is a grant now.
				const status = verb === "cancel" ? await agentSecrets(["status", id, "--json"], owner, deadline).then(({ stdout }) => JSON.parse(stdout) as { grant_id?: string } | null).catch(() => undefined) : undefined;
				if (status?.grant_id && (await agentSecrets(["revoke", status.grant_id], owner, deadline).then(() => true, () => false))) ended++;
				else notices.push(failed(verb === "revoke" ? `end grant ${id}` : `cancel pending request ${id}`, error));
			}
		}
	};
	await Promise.all([worker(), worker(), worker(), worker()]);
	if (ended > 0 || cancelled > 0) {
		notices.unshift({ message: `session-env: ended ${ended} broker grant(s) and cancelled ${cancelled} pending request(s) of session ${left}`, type: "info" });
	}
	return notices;
}

function withoutOverlays(chain: string): string {
	return chain
		.split(":")
		.filter((entry) => entry && !ATTRIBUTION_OVERLAY.test(path.basename(entry)))
		.join(":");
}

const SCRIPTS = path.join(DOTFILES, "scripts");
const GH_AGENT_CONFIG = path.join(SCRIPTS, "gh-agent-config");
const ON_GOOGLE_VM = path.join(SCRIPTS, "on-google-vm");

// Where scripts/gh-agent-config refuses the agent gh config directory (the person's, or one whose hosts.yml is a
// directory or the person's file), a gh run past shims/gh read GH_CONFIG_DIR unset, or the person's, and with it the
// person's login. /dev/null is no directory: gh reads no config, login or keyring there, and stops.
export const NO_GH_CONFIG = "/dev/null";

function sameDirectory(a: string, b: string): boolean {
	try {
		const [x, y] = [statSync(a), statSync(b)];
		return x.dev === y.dev && x.ino === y.ino;
	} catch {
		return false;
	}
}

export function agentGhConfigDir(env: NodeJS.ProcessEnv = process.env, script = GH_AGENT_CONFIG): string {
	const userDir = path.join(env.XDG_CONFIG_HOME || path.join(env.HOME || homedir(), ".config"), "gh");
	const current = env.GH_CONFIG_DIR;
	// A GH_CONFIG_DIR other than the person's gh config directory is a launcher's choice for the agent, and stays. gh
	// reads it cleaned as text, as path.resolve does, and a link leads to the same directory: each such spelling of the
	// person's directory is the person's.
	const given = current ? path.resolve(current) : undefined;
	const persons =
		given === undefined ||
		given === path.resolve(userDir) ||
		sameDirectory(given, path.resolve(userDir)) ||
		sameDirectory(given, userDir);
	if (current && !persons) return current;
	try {
		// The script prints the directory and a newline. Only that newline goes: trim() had a link to "gh " (a name
		// that ends in a space) give the person's gh.
		const printed = execFileSync(script, { env, encoding: "utf8", timeout: 10_000 });
		if (printed.length > 1 && printed.endsWith("\n")) return printed.slice(0, -1);
	} catch {}
	return NO_GH_CONFIG;
}

export function agentGoogleCredentials(env: NodeJS.ProcessEnv = process.env, onGoogleVm = ON_GOOGLE_VM): string | undefined {
	const gcloudDir = env.CLOUDSDK_CONFIG || path.join(env.HOME || homedir(), ".config", "gcloud");
	const current = env.GOOGLE_APPLICATION_CREDENTIALS;
	const wellKnown = path.join(gcloudDir, "application_default_credentials.json");
	if (current && path.resolve(current) !== path.resolve(wellKnown)) return current;
	const box = path.join(gcloudDir, "box_credential_config.json");
	if (!existsSync(box)) return current;
	try {
		execFileSync(onGoogleVm, { env, stdio: "ignore", timeout: 10_000 });
		return current;
	} catch {
		return box;
	}
}

const inheritedJjConfig = process.env.JJ_CONFIG ? withoutOverlays(process.env.JJ_CONFIG) : "";
let basePromise: Promise<string> | undefined;

export async function userConfigChain(
	timeoutMs = JJ_CONFIG_PATH_TIMEOUT_MS,
	env: NodeJS.ProcessEnv = process.env,
): Promise<string | undefined> {
	try {
		const { stdout } = await promisify(execFile)("jj", ["config", "path", "--user"], {
			env,
			timeout: timeoutMs,
			killSignal: "SIGKILL",
		});
		const paths = stdout.split("\n").filter(Boolean);
		return paths.length > 0 ? paths.join(":") : undefined;
	} catch {
		return undefined;
	}
}

function defaultUserConfigChain(env: NodeJS.ProcessEnv = process.env): string {
	const home = env.HOME || homedir();
	return [path.join(home, ".jjconfig.toml"), path.join(env.XDG_CONFIG_HOME || path.join(home, ".config"), "jj", "config.toml")].join(":");
}

export function sharedConfigLast(chain: string, env: NodeJS.ProcessEnv = process.env): string {
	const shared = path.join(env.HOME || homedir(), ".jjconfig.toml");
	const entries = chain.split(":");
	return entries.includes(shared) ? [...entries.filter((entry) => entry !== shared), shared].join(":") : chain;
}

/** CHAIN, then the private overlay's jj/config.toml (the work identity's scope), as .bashrc and
 * scripts/agentbox end JJ_CONFIG. The overlay is ${DOTFILES_DIR:-$HOME/.dotfiles}/.secrets/dotfiles, the
 * place scripts/overlay-env.sh's dotfiles_overlay_file reads. Without the file, `lacking` is the one line
 * that says so, in dotfiles_overlay_missing's words. */
export function withOverlayJjConfig(chain: string, env: NodeJS.ProcessEnv = process.env): { chain: string; lacking?: string } {
	const secrets = path.join(env.DOTFILES_DIR || path.join(env.HOME || homedir(), ".dotfiles"), ".secrets");
	const file = path.join(secrets, "dotfiles", "jj", "config.toml");
	if (isRegularFile(file)) return { chain: chain.split(":").includes(file) ? chain : `${chain}:${file}` };
	return {
		chain,
		lacking: `session-env: jj's config for the work identity (jj/config.toml) comes from the private overlay at ${path.join(secrets, "dotfiles")}, which this machine lacks or holds an old copy of: clone the overlay repository to ${secrets}, or update it with \`git -C ${secrets} pull --ff-only\`.`,
	};
}

let jjOverlayLacking: string | undefined;

function jjConfigBase(): Promise<string> {
	const { JJ_CONFIG: _ignored, ...env } = process.env;
	basePromise ??= inheritedJjConfig
		? Promise.resolve(inheritedJjConfig)
		: userConfigChain(JJ_CONFIG_PATH_TIMEOUT_MS, env).then((chain) => {
				const user = sharedConfigLast((chain && withoutOverlays(chain)) || defaultUserConfigChain(env), env);
				const { chain: base, lacking } = withOverlayJjConfig(user, env);
				jjOverlayLacking = lacking;
				return base;
			});
	return basePromise;
}

async function dropOverlays(): Promise<void> {
	process.env.JJ_CONFIG = (process.env.JJ_CONFIG ? withoutOverlays(process.env.JJ_CONFIG) : "") || (await jjConfigBase());
}

/** Say, once a process, that the jj chain this extension built lacks the overlay's jj config. */
function sayJjOverlayLacking(ctx: SessionContext): void {
	const line = jjOverlayLacking;
	jjOverlayLacking = undefined;
	if (!line) return;
	if (ctx.hasUI && ctx.ui) ctx.ui.notify(line, "warning");
	else process.stderr.write(`${line}\n`);
}

const IN_BOX = !!process.env.AGENTBOX_RUNNER_PID && process.env.AGENTBOX_RUNNER_PID === String(process.ppid);
const BOX_SESSION_FILE = path.join(process.env.XDG_RUNTIME_DIR || `/run/user/${process.getuid?.()}`, "agentbox-session");
const BOX_SESSION_INTERVAL_MS = Number(process.env.OMP_AGENTBOX_SESSION_MS) > 0 ? Number(process.env.OMP_AGENTBOX_SESSION_MS) : 10_000;

type SessionSource = {
	getSessionId?: () => string | undefined;
	getSessionFile?: () => string | undefined;
	ensureOnDisk?: () => Promise<void>;
};
type SessionContext = {
	agent?: { kind: "main" | "sub" };
	hasUI?: boolean;
	ui?: { notify: (message: string, type?: "info" | "warning" | "error") => void };
	sessionManager?: SessionSource;
};
let boxSession: SessionSource | undefined;
let boxReported: { id: string; file: string } | undefined;
let boxTimerStarted = false;

async function reportBoxSession(session: SessionSource, always: boolean): Promise<void> {
	try {
		const id = session.getSessionId?.();
		const file = session.getSessionFile?.();
		if (!id || !file) return;
		if (!always && id === boxReported?.id && file === boxReported.file) return;
		await session.ensureOnDisk?.();
		const nowId = session.getSessionId?.();
		const nowFile = session.getSessionFile?.();
		if (!nowId || !nowFile || nowFile.includes("\n")) return;
		const tmp = `${BOX_SESSION_FILE}.${process.pid}.tmp`;
		writeFileSync(tmp, `version=1\npid=${process.pid}\nsession=${nowId}\nfile=${nowFile}\n`);
		renameSync(tmp, BOX_SESSION_FILE);
		boxReported = { id: nowId, file: nowFile };
	} catch {
	}
}

async function reportBox(ctx: SessionContext, always: boolean): Promise<void> {
	if (!IN_BOX || ctx.agent?.kind === "sub" || !ctx.sessionManager) return;
	boxSession = ctx.sessionManager;
	await reportBoxSession(ctx.sessionManager, always);
}

export default function (pi: ExtensionAPI) {
	const ghConfigDir = agentGhConfigDir();
	if (ghConfigDir) process.env.GH_CONFIG_DIR = ghConfigDir;
	const googleCredentials = agentGoogleCredentials();
	if (googleCredentials) process.env.GOOGLE_APPLICATION_CREDENTIALS = googleCredentials;
	const set = async (_event: unknown, ctx: SessionContext) => {
		if (ctx.agent?.kind === "sub") return;
		const report = (message: string) => {
			if (ctx.hasUI && ctx.ui) ctx.ui.notify(message, "warning");
			else process.stderr.write(`${message}\n`);
		};
		const file = ctx.sessionManager?.getSessionFile?.();
		const id = file ? attributedSessionId(file) : undefined;
		if (!id) {
			if (!file && process.env.OMP_SESSION_ID) return;
			process.env.OMP_SESSION_ID = "";
			process.env.PI_COMMIT_TRAILERS = "";
			await dropOverlays();
			sayJjOverlayLacking(ctx);
			// Commits stay unattributed, but a helper signs this session's grants by its own id, so a switch can end them.
			const own = file && ctx.sessionManager?.getSessionId?.();
			if (own) nameSessionToHelper(own, report);
			const warning = file
				? `session-env: this session is NOT attributed. Its transcript ${file} belongs to no omp session found on disk: its file name is not <timestamp>Z_<uuid>.jsonl, and the nearest <timestamp>Z_<uuid> directory above it, if there is one, has no <timestamp>Z_<uuid>.jsonl transcript beside it. It runs with an empty OMP_SESSION_ID, and every commit it makes gets no Omp-Session trailer. Add "Omp-Session: <id>" by hand to each commit, with the id of the session this work belongs to.`
				: "session-env: this session is NOT attributed. It has no transcript and inherited no OMP_SESSION_ID, so every commit it makes gets no Omp-Session trailer. Add \"Omp-Session: <id>\" to each commit by hand.";
			if (ctx.hasUI && ctx.ui) ctx.ui.notify(warning, "error");
			else process.stderr.write(`${warning}\n`);
			return;
		}
		process.env.OMP_SESSION_ID = id;
		process.env.PI_COMMIT_TRAILERS = `Omp-Session: ${id}`;
		if (file && TOP_LEVEL_TRANSCRIPT.test(path.basename(file))) nameSessionToHelper(id, report);
		const base = await jjConfigBase();
		sayJjOverlayLacking(ctx);
		const overlay = path.join(OVERLAY_DIR, `omp-attribution-${id}.toml`);
		if (process.env.JJ_CONFIG?.split(":").includes(overlay)) return;
		try {
			await mkdir(OVERLAY_DIR, { recursive: true });
			const tmp = `${overlay}.${process.pid}.tmp`;
			await writeFile(
				tmp,
				`[templates]\ncommit_trailers = '"Omp-Session: ${id}"'\n\n[revset-aliases]\n"immutable_heads()" = 'builtin_immutable_heads() | (ancestors(visible_heads(), 4) ~ ::builtin_immutable_heads() ~ description(glob:"*Omp-Session: ${id}*") ~ empty() ~ present(@) ~ (description(exact:"") ~ working_copies()))'\n`,
			);
			await rename(tmp, overlay);
			process.env.JJ_CONFIG = `${base}:${overlay}`;
		} catch {
			process.env.JJ_CONFIG = base;
		}
	};
	let current: string | undefined;
	const onSession = async (event: unknown, ctx: SessionContext) => {
		await reportBox(ctx, true);
		await set(event, ctx);
		current = ctx.sessionManager?.getSessionId?.();
	};
	const onSwitch = async (event: unknown, ctx: SessionContext) => {
		if (ctx.agent?.kind === "sub") return onSession(event, ctx);
		const [leftId, left, held] = [current, process.env.OMP_SESSION_ID, helperName];
		const deadline = Date.now() + SWITCH_BUDGET_MS;
		const cleaned = Promise.withResolvers<void>();
		// A first helper registration waits until the left session's cleanup, which must sign as that session did.
		helperName = held.then(named => cleaned.promise.then(() => named));
		try {
			await onSession(event, ctx);
			if (!leftId || current === leftId) return;
			for (const { message, type } of await endGrants(left || leftId, left || undefined, held, deadline)) {
				if (ctx.hasUI && ctx.ui) ctx.ui.notify(message, type);
				else process.stderr.write(`${message}\n`);
			}
		} finally {
			cleaned.resolve();
		}
	};
	pi.on("session_start", onSession);
	pi.on("session_switch", onSwitch);
	pi.on("session_branch", onSwitch);
	if (IN_BOX) {
		pi.on("turn_end", (_event: unknown, ctx: SessionContext) => reportBox(ctx, false));
		pi.on("tool_call", (_event: unknown, ctx: SessionContext) => reportBox(ctx, false));
		if (!boxTimerStarted) {
			boxTimerStarted = true;
			setInterval(() => {
				if (boxSession) void reportBoxSession(boxSession, false);
			}, BOX_SESSION_INTERVAL_MS).unref();
		}
	}
}
