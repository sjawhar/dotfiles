// Export the OMP session identity into the process environment so child
// processes (bash tool, PTY, and the Python eval kernel, which drops other
// variables unless omp/config.yml's eval.envPassthrough names them) inherit it:
//
//   OMP_SESSION_ID — the resumable session id (`omp --resume <id>`), derived
//     from the session transcript filename, which is what resume matching
//     scans. Keys per-session state for tools that track what a session saw,
//     and `shims/git` adds it to every commit a `git commit`, `merge`, `pull`,
//     `cherry-pick` or `revert` makes, as the `Omp-Session` trailer.
//   PI_COMMIT_TRAILERS — the same trailer, for the commits omp writes itself
//     through its own git library (autoresearch, `omp commit`, isolated task
//     merges, the git TUI). Those never run `git`, so no shim reaches them;
//     omp appends these trailers at every such call site (sjawhar/oh-my-pi
//     feat/native-commit-session-trailer). An older build ignores the variable.
//   JJ_CONFIG — user config chain plus a generated per-session overlay that
//     (1) sets `templates.commit_trailers`, so every jj commit made from an
//     agent session automatically carries an `Omp-Session: <id>` trailer —
//     attribution rides the commit itself: any checkout can map a commit back
//     to the session that made it, with zero agent compliance required; and
//     (2) redefines `immutable_heads()` so every OTHER session's non-empty
//     unpushed commit is immutable to this session (AGENTC-318, approved by
//     Sami 2026-09-18): `abandon`/`rebase`/`squash` on another lane's commits
//     fails without `--ignore-immutable`, the same guard that protects main.
//     In a checkout that sets `git config omp.sessionTrailer false` shims/jj
//     drops both for its call (scripts/omp-session-trailer, shims/jj):
//     no trailer there, and so no guard, which tells a session's own commits
//     by that trailer.
//     The revset guards the frontier — `ancestors(visible_heads(), 4)` minus
//     everything already behind `builtin_immutable_heads()` (trunk, tags,
//     untracked remote bookmarks: immutable either way, so dropping them
//     leaves `::immutable_heads()` unchanged and spares `empty()`, the
//     costly filter, from testing them), empty commits, this session's own trailer, and
//     `present(@)` — and ancestry closure (`::immutable_heads()`) protects
//     all deeper history for free. Empty commits stay exempt so ended
//     sessions' working-copy leftovers (the bulk of store clutter) remain
//     abandonable by anyone. `present(@)` exempts the CALLER's current
//     working-copy commit: the trailer only lands at describe time, so an
//     edited-but-undescribed `@` carries no trailer yet and would otherwise
//     be immutable to its own session (hit live 2026-09-18 14:1xZ) — `@`
//     resolves per invocation, so each session exempts only its own working
//     copy while other workspaces' `@`s stay guarded. Undescribed commits
//     that are NOBODY's working copy (`description(exact:"") ~
//     working_copies()`) are also exempt: they are stray snapshots — a
//     session that `jj new`s away from an edited-but-undescribed `@` orphans
//     one — and guarding them would make clutter permanently uncleanable
//     (second live edge, 2026-09-18 14:16Z); live undescribed `@`s of other
//     sessions remain guarded through the `working_copies()` carve-out.
//     A human shell without this overlay keeps stock jj behaviour.
//     Depth 4 measured on the ~67k-commit agent-c store: ~1s per evaluation
//     (depth 10 crosses octopus merges and explodes to 40k commits / 26s),
//     zero foreign non-empty commits escape the closure.
//
//   GH_CONFIG_DIR — the gh config directory scripts/gh-agent-config makes,
//     whose placeholder login stands where the user's own would be, so a gh
//     that runs past shims/gh (an eval kernel whose PATH finds mise's gh first,
//     a call by absolute path) finds no token of the user's, in hosts.yml or in
//     the keyring, and GitHub answers 401. Set once when the extension loads,
//     before any child process starts, for every omp however it was launched
//     (scripts/agent-session sets it too). A directory a launcher chose is
//     kept, unless it is the user's own default directory. 2026-11-02T00:07Z: a
//     Python eval cell's `gh pr review --approve` ran mise's gh on the user's
//     login and approved theorem-labs/agent-infra#1178 as him.
//
//   GOOGLE_APPLICATION_CREDENTIALS — the machine's own Google identity: the
//     keyless external_account configuration installers/gcloud-box.sh writes
//     to box_credential_config.json in gcloud's config dir, where that file
//     exists. Client libraries, Pulumi and omp's own google-vertex reader take
//     it before the well-known application_default_credentials.json, which
//     holds whoever last ran an ADC login: on sami-rocqperf the user's own login
//     since 2026-11-01T02:53Z, so an agent's library call ran as him. Set once at
//     load, like GH_CONFIG_DIR (scripts/agent-session sets it too). A file a
//     launcher chose is kept, unless it is that well-known file. A Google VM
//     (scripts/on-google-vm, asked only when the file exists) gets none: its
//     ADC is the metadata server, and a box_credential_config.json there is one
//     carried over from an Azure box, whose token source a Google VM lacks.
//
// It also names a host session to the agent-secrets helper (dispatch://INFRA-3848):
// `agent-secrets register --session-id <id>`, run in the background, so a restart
// of the helper keeps the session's broker identity and its grants. The launcher
// (scripts/agent-secrets-session) registers the session before omp has a
// transcript, so it can name no id; the helper takes the name from inside the
// session it registered. A session no launcher registered (one resumed without the
// shims) is registered by the same call: since cybermonklabs/legion#4151
// (agent-secrets legion-envoy-v30.45.0), a register without --exec attaches the
// nearest omp above it, which is this process, and the helper refuses it when
// there is none. So every host top-level session runs it, whatever started it.
// A process names one id: the first the helper takes. After that a session switch
// or branch asks nothing more, since the helper refuses a process it has named
// another id, and the process's broker identity, with the requests and grants
// bound to it, stays under that first id for as long as the process runs. A
// register that failed named nothing, so the next id the process switches to is
// tried; no id is tried twice. It does nothing in a box (AGENTBOX_BOX: the box's
// launcher names its session), with no helper socket, for a subagent (below), and
// for a subagent transcript resumed on its own: that process commits as its
// session but is not it, and naming it would take that session's broker identity
// from the process that holds it. A refusal writes one line that says what to run instead, and never
// fails the session start; a refusal because the process runs inside another session's process tree
// (an omp a session started) writes one line saying it signs as that session. In a pod of Sami's
// image the name is the id with `.helper` after it (helperSessionName says why).
//
// omp binds this extension to every subagent too, and a subagent shares its
// parent's process and environment. A session family deliberately shares one
// identity (one set of eyes), so a subagent (`ctx.agent.kind === "sub"`)
// leaves the env alone. A top-level session — including a subagent transcript
// resumed on its own after a crash (`omp --resume <dir>/<Agent>.jsonl`) —
// exports the id of the session its transcript belongs to (see
// attributedSessionId). Session switch/branch re-points to the new session.
// A top-level session whose transcript names no session runs unattributed:
// it drops the identity it inherited (the launching session's, which did not
// write this session's commits) and says so at start.
//
// Attribution must degrade to *no* trailer, never a *wrong* one: stale
// overlays (from a parent OMP process or an earlier session) are stripped
// from the inherited chain, overlays are written atomically so a concurrent
// jj (e.g. the jj-snapshot hook) never reads a truncated layer, and a failed
// overlay write publishes the clean overlay-free base. Overlay files land in
// ~/.cache/omp/jj/ and are never cleaned up here: jj tolerates a missing
// path in JJ_CONFIG, and cache semantics make the directory safe to purge.
// session_start awaits the jj call below, so it is bounded: a jj that never
// answers (a PATH wrapper that loops) falls back to jj's default user config
// paths instead of holding the session past omp's 30 s extension-handler
// deadline.
//
// In an agent box it also tells the box's runner (scripts/agentbox-run.ts) which session the box
// runs, in one file the runner restarts from and nothing else: see BOX_SESSION_FILE below.
import { execFile, execFileSync } from "node:child_process";
import { existsSync, realpathSync, renameSync, statSync, writeFileSync } from "node:fs";
import { mkdir, rename, writeFile } from "node:fs/promises";
import { homedir } from "node:os";
import path from "node:path";
import { promisify } from "node:util";
import type { ExtensionAPI } from "@oh-my-pi/pi-coding-agent";
import { declareReducers, readsNoHistory } from "./session-reads";

const UUID = "[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}";
export const TOP_LEVEL_TRANSCRIPT = new RegExp(`^\\d{4}-\\d{2}-\\d{2}T[\\d-]+Z_(${UUID})\\.jsonl$`);
const SESSION_DIRECTORY = new RegExp(`^\\d{4}-\\d{2}-\\d{2}T[\\d-]+Z_(${UUID})$`);

/**
 * The session id a transcript's commits are attributed to: the top-level
 * session it belongs to. A top-level transcript is `<ts>Z_<uuid>.jsonl`; a
 * subagent's sits in that session's directory, `<ts>Z_<uuid>/<Agent>.jsonl`
 * (`<ts>Z_<uuid>/<Agent>/<Agent>.<Child>.jsonl` one level down), next to the
 * session's own `<ts>Z_<uuid>.jsonl`. So the nearest enclosing `<ts>Z_<uuid>`
 * directory names the owner, but only when that transcript sits beside it as a
 * regular file: a directory that merely looks like one (a cwd or scratch path
 * above a hand-placed transcript) names no session, and the transcript is
 * unattributed. Only the nearest such directory counts.
 *
 * Not the transcript's own header id: `omp --resume <header id>` of a subagent
 * transcript answers `Session "<id>" not found` (omp 18.16.0), and
 * `ls ~/.omp/agent/sessions/*\/*_<id>*.jsonl`, agentbox and
 * agent-spend find only top-level ids. The owning session's id is the one a
 * reader of a commit can follow back, and the one that subagent's commits
 * carried before its parent died. Keep it so.
 */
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

// Shared overlay filename grammar — the Legion extension emits the same shape
// so either implementation can recognize and strip the other's stale overlays.
const ATTRIBUTION_OVERLAY = /^omp-attribution-.*\.toml$/;
const OVERLAY_DIR = path.join(homedir(), ".cache", "omp", "jj");
// `jj config path --user` reads no repository and answers in milliseconds.
const JJ_CONFIG_PATH_TIMEOUT_MS = 10_000;
// The register the helper naming runs redials a helper that is starting for up to 10 s.
const AGENT_SECRETS_TIMEOUT_MS = 10_000;
const execFileAsync = promisify(execFile);
// The ids this process has asked the helper to take, and the one it took once a register
// succeeded. The registers run one after another on this chain, so a session switch while one
// runs waits for its answer.
const askedHelper = new Set<string>();
let helperName: Promise<string | undefined> = Promise.resolve(undefined);

function isSocket(file: string): boolean {
	try {
		return statSync(file).isSocket();
	} catch {
		return false;
	}
}

/**
 * The name a host session takes at the agent-secrets helper: its omp session id, except in a pod of
 * Sami's image (DOTFILES_AGENT_SECRETS_POD_DIR, scripts/agent-secrets-session). There the pod's own
 * enrollment holds the omp id as its session name (the session watch registered the pod under it),
 * and the broker refuses a second identity under a held name (403 SESSION_HELD), which leaves the
 * helper's session with no enrollment at all. So the helper's session takes the id with `.helper`
 * after it: a name of its own, the same at every start of the session, as a restart of the pod
 * needs.
 */
export function helperSessionName(id: string, env: NodeJS.ProcessEnv = process.env): string {
	return env.DOTFILES_AGENT_SECRETS_POD_DIR ? `${id}.helper` : id;
}

/**
 * The helper's refusal of a register from a process already inside another session's process tree
 * (`sessionAlreadyNamedMsg` in cybermonklabs/legion's packages/envoy/internal/cipher/helper/server.go),
 * naming that session: what an omp started from inside a session gets, a subagent's own process or
 * an `omp -p` review run from the session's shell. The helper refuses it by design, and every
 * agent-secrets call of that omp signs as the enclosing session.
 */
const CHILD_REFUSAL = /this process is in session (\S+), which cannot become session /;

/**
 * Names a host session to the agent-secrets helper in the background, unless this process has
 * named one already. The rules are in the header above.
 */
function nameSessionToHelper(id: string, report: (message: string) => void): void {
	if (process.env.AGENTBOX_BOX || askedHelper.has(id)) return;
	const sock =
		process.env.AGENT_SECRETS_HELPER_SOCK ||
		path.join(process.env.XDG_RUNTIME_DIR || `/run/user/${process.getuid?.() ?? 0}`, "agent-secrets", "helper.sock");
	if (!isSocket(sock)) return;
	askedHelper.add(id);
	const env = { ...process.env, AGENT_SECRETS_HELPER_SOCK: sock };
	const name = helperSessionName(id);
	helperName = helperName.then(async named => {
		if (named) return named;
		try {
			await execFileAsync("agent-secrets", ["register", "--session-id", name], { env, timeout: AGENT_SECRETS_TIMEOUT_MS });
			return name;
		} catch (error) {
			const stderr = error && typeof error === "object" && "stderr" in error && typeof error.stderr === "string" ? error.stderr.trim() : "";
			const why = stderr || String(error);
			const inside = CHILD_REFUSAL.exec(why);
			if (inside) {
				// The process signs as the enclosing session for as long as it runs, so a later
				// session switch asks nothing more.
				report(`session-env: this omp runs inside the process tree of session ${inside[1]}, so its agent-secrets calls sign as that session; it takes no broker identity of its own`);
				return inside[1];
			}
			report(
				`session-env: agent-secrets register --session-id ${name} failed, so this session may have no broker identity, and a helper restart ends any it has. Run that command again from this session's shell with --wait 10; if the helper refuses it again (it refuses a call with no omp above it), quit and run ~/.dotfiles/shims/omp --resume ${id}, which registers the session as it starts. Reason: ${why.split("\n").at(-1)}`,
			);
			return undefined;
		}
	});
}

function withoutOverlays(chain: string): string {
	return chain
		.split(":")
		.filter((entry) => entry && !ATTRIBUTION_OVERLAY.test(path.basename(entry)))
		.join(":");
}

const SCRIPTS = path.join(path.dirname(realpathSync(import.meta.path)), "..", "..", "scripts");
const GH_AGENT_CONFIG = path.join(SCRIPTS, "gh-agent-config");
const ON_GOOGLE_VM = path.join(SCRIPTS, "on-google-vm");

/** The GH_CONFIG_DIR an agent process gets: the caller's own, unless it is unset or the user's default. */
export function agentGhConfigDir(env: NodeJS.ProcessEnv = process.env, script = GH_AGENT_CONFIG): string | undefined {
	const userDir = path.join(env.XDG_CONFIG_HOME || path.join(env.HOME || homedir(), ".config"), "gh");
	const current = env.GH_CONFIG_DIR;
	if (current && path.resolve(current) !== path.resolve(userDir)) return current;
	try {
		return execFileSync(script, { env, encoding: "utf8", timeout: 10_000 }).trim() || undefined;
	} catch {
		return undefined;
	}
}

/** The ADC file an agent process gets: the caller's own, unless it is unset or the well-known file. */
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

// JJ_CONFIG replaces jj's default config lookup, so the overlay must chain
// the user layer explicitly. Honor a pre-existing JJ_CONFIG (captured before
// this extension ever overwrites it, minus any attribution overlays a parent
// process left in it); otherwise ask jj for its user config paths and chain
// them in .bashrc's order (sharedConfigLast).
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
		return undefined; // no jj on this machine, or none that answers — OMP_SESSION_ID still exported
	}
}

/**
 * jj's own user config files when it cannot be asked (`jj config path --user`
 * on jj 0.46). A path that does not exist is skipped by jj.
 */
function defaultUserConfigChain(env: NodeJS.ProcessEnv = process.env): string {
	const home = env.HOME || homedir();
	return [path.join(home, ".jjconfig.toml"), path.join(env.XDG_CONFIG_HOME || path.join(home, ".config"), "jj", "config.toml")].join(":");
}

/**
 * CHAIN with the shared ~/.jjconfig.toml (the link to the dotfiles' file) after every other
 * entry, as .bashrc's JJ_CONFIG has it. In jj's own order that file comes first, so the
 * per-machine ~/.config/jj/config.toml after it wins over its identity scopes, and every
 * repository commits with the per-machine user.email (.jjconfig.toml).
 */
export function sharedConfigLast(chain: string, env: NodeJS.ProcessEnv = process.env): string {
	const shared = path.join(env.HOME || homedir(), ".jjconfig.toml");
	const entries = chain.split(":");
	return entries.includes(shared) ? [...entries.filter((entry) => entry !== shared), shared].join(":") : chain;
}

function jjConfigBase(): Promise<string> {
	// Asked without JJ_CONFIG: jj prints JJ_CONFIG's own entries when it is set,
	// so an inherited chain of nothing but overlays came back as the "user"
	// chain and the launcher's trailer stayed on every jj commit. With no
	// answer, jj's default paths stand in: leaving JJ_CONFIG unset is no
	// remedy, since the bash tool's commands still saw the inherited value.
	const { JJ_CONFIG: _ignored, ...env } = process.env;
	basePromise ??= inheritedJjConfig
		? Promise.resolve(inheritedJjConfig)
		: userConfigChain(JJ_CONFIG_PATH_TIMEOUT_MS, env).then((chain) =>
				sharedConfigLast((chain && withoutOverlays(chain)) || defaultUserConfigChain(env), env),
			);
	return basePromise;
}

/**
 * JJ_CONFIG without any session's attribution overlay: the inherited chain
 * stripped, else the user chain. Never empty: an empty JJ_CONFIG drops the
 * user config, and with it commit signing.
 */
async function dropOverlays(): Promise<void> {
	process.env.JJ_CONFIG = (process.env.JJ_CONFIG ? withoutOverlays(process.env.JJ_CONFIG) : "") || (await jjConfigBase());
}

// The session file of an agent box (dispatch://INFRA-1720, spec v13): `version=1`, this omp's
// pid, the main session's id and its transcript path, one `key=value` per line. The box's runner
// restarts the session this file names, resumed by that path, and refuses when there is none. It
// used to guess instead -- the transcript omp held open, the newest file in a directory named
// after the box, its own `--resume` flag -- and each guess was wrong for some session: one that
// held no writer, worked in a shared tree, or had forked or switched since its launch.
//
// Only the omp the runner started writes it: AGENTBOX_RUNNER_PID is exported to every process in
// the box, so an `omp -p` that a tool runs (whose parent is a shell) must not overwrite the
// report of the session the box runs. Only for the main session: a subagent's and an advisor's
// events reach these handlers in the same process, with `ctx.agent.kind === "sub"`. omp fires no
// event when it changes a session's id silently or when /move moves its transcript, so turn_end,
// each tool call and a timer write again whenever the id or path differs from the last report;
// the in-box `agentbox restart` is itself a tool call, so the runner reads a current file. Each
// write first saves the session (ensureOnDisk, as omp's own /new does), so a session with no
// prompt yet has a transcript to resume. Written to a temporary file in the same directory and
// renamed over the old one, so a reader never sees half a file.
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
// One per process: omp rebinds this extension to every subagent session, in the same process.
/** The main session's manager, kept from the last main event, which the timer reads. */
let boxSession: SessionSource | undefined;
/** What this omp last wrote to the session file. */
let boxReported: { id: string; file: string } | undefined;
let boxTimerStarted = false;

async function reportBoxSession(session: SessionSource, always: boolean): Promise<void> {
	try {
		const id = session.getSessionId?.();
		const file = session.getSessionFile?.();
		if (!id || !file) return; // `--no-session`: nothing to resume
		if (!always && id === boxReported?.id && file === boxReported.file) return;
		await session.ensureOnDisk?.();
		// Read again after the save: a report that started later may already have written a newer
		// id, and this one must not put the older one back.
		const nowId = session.getSessionId?.();
		const nowFile = session.getSessionFile?.();
		if (!nowId || !nowFile || nowFile.includes("\n")) return;
		const tmp = `${BOX_SESSION_FILE}.${process.pid}.tmp`;
		writeFileSync(tmp, `version=1\npid=${process.pid}\nsession=${nowId}\nfile=${nowFile}\n`);
		renameSync(tmp, BOX_SESSION_FILE);
		boxReported = { id: nowId, file: nowFile };
	} catch {
		// Never fatal for omp. Without a report the runner refuses a restart and says why.
	}
}

async function reportBox(ctx: SessionContext, always: boolean): Promise<void> {
	if (!IN_BOX || ctx.agent?.kind === "sub" || !ctx.sessionManager) return;
	boxSession = ctx.sessionManager;
	await reportBoxSession(ctx.sessionManager, always);
}

// Its handlers read no entry, so a resumed session need not load its older ones for them (session-reads.ts).
const NO_HISTORY = readsNoHistory("session-env");

export default function (pi: ExtensionAPI) {
	declareReducers(pi, [NO_HISTORY]);
	const ghConfigDir = agentGhConfigDir();
	if (ghConfigDir) process.env.GH_CONFIG_DIR = ghConfigDir;
	const googleCredentials = agentGoogleCredentials();
	if (googleCredentials) process.env.GOOGLE_APPLICATION_CREDENTIALS = googleCredentials;
	const set = async (_event: unknown, ctx: SessionContext) => {
		if (ctx.agent?.kind === "sub") return; // a subagent keeps its family's identity
		const file = ctx.sessionManager?.getSessionFile?.();
		const id = file ? attributedSessionId(file) : undefined;
		if (!id) {
			// An unpersisted session (`--no-session`) started from another session's
			// shell is that session's work, so it keeps the inherited identity.
			if (!file && process.env.OMP_SESSION_ID) return;
			// Emptied, not deleted: with `delete`, the bash tool's commands still saw
			// the launcher's OMP_SESSION_ID and shims/git still wrote its trailer
			// (measured 2026-11-03, omp 18.16.0). shims/git ignores an empty id.
			process.env.OMP_SESSION_ID = "";
			process.env.PI_COMMIT_TRAILERS = "";
			await dropOverlays();
			const warning = file
				? `session-env: this session is NOT attributed. Its transcript ${file} belongs to no omp session found on disk: its file name is not <timestamp>Z_<uuid>.jsonl, and the nearest <timestamp>Z_<uuid> directory above it, if there is one, has no <timestamp>Z_<uuid>.jsonl transcript beside it. It runs with an empty OMP_SESSION_ID, and every commit it makes gets no Omp-Session trailer. Add "Omp-Session: <id>" by hand to each commit, with the id of the session this work belongs to.`
				: "session-env: this session is NOT attributed. It has no transcript and inherited no OMP_SESSION_ID, so every commit it makes gets no Omp-Session trailer. Add \"Omp-Session: <id>\" to each commit by hand.";
			if (ctx.hasUI && ctx.ui) ctx.ui.notify(warning, "error");
			else process.stderr.write(`${warning}\n`);
			return;
		}
		process.env.OMP_SESSION_ID = id;
		process.env.PI_COMMIT_TRAILERS = `Omp-Session: ${id}`;
		if (file && TOP_LEVEL_TRANSCRIPT.test(path.basename(file))) {
			nameSessionToHelper(id, message => {
				if (ctx.hasUI && ctx.ui) ctx.ui.notify(message, "warning");
				else process.stderr.write(`${message}\n`);
			});
		}
		const base = await jjConfigBase();
		const overlay = path.join(OVERLAY_DIR, `omp-attribution-${id}.toml`);
		if (process.env.JJ_CONFIG?.split(":").includes(overlay)) return; // already active — never rewrite a live layer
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
			process.env.JJ_CONFIG = base; // degrade to no trailer, never a stale one
		}
	};
	// The box's report first: `set` can wait on jj for seconds.
	const onSession = async (event: unknown, ctx: SessionContext) => {
		await reportBox(ctx, true);
		await set(event, ctx);
	};
	pi.on("session_start", onSession);
	pi.on("session_switch", onSession);
	pi.on("session_branch", onSession);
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
