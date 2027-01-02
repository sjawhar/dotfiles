import { afterEach, beforeEach, describe, expect, test } from "bun:test";
import { chmodSync, existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { createServer, type Server } from "node:net";
import * as os from "node:os";
import * as path from "node:path";

const ROOT = "01a1a3bd-26a0-72f1-9e6e-a7a1f6ee18fe";
const OWNER = `2026-11-03T23-27-24-832Z_${ROOT}`;
const OTHER = "01a1a3c0-4d5e-7f60-8a1b-2c3d4e5f6071";

let home = "";
let calls = "";
let fakeBin = "";
let transcript = "";
let otherTranscript = "";
const servers: Server[] = [];

async function listen(file: string): Promise<string> {
	mkdirSync(path.dirname(file), { recursive: true });
	const server = createServer();
	servers.push(server);
	const { promise, resolve } = Promise.withResolvers<void>();
	server.listen(file, resolve);
	await promise;
	return file;
}

beforeEach(() => {
	home = mkdtempSync(path.join(os.tmpdir(), "se-reg-"));
	calls = path.join(home, "agent-secrets.calls");
	fakeBin = path.join(home, "bin");
	mkdirSync(fakeBin);
	writeFileSync(
		path.join(fakeBin, "agent-secrets"),
		[
			"#!/bin/sh",
			`printf '%s\\n' "$*" >> '${calls}'`,
			'case "$1" in',
			'identity) [ -z "$FAKE_IDENTITY_SOURCE" ] || printf \'%s\\n\' "$FAKE_IDENTITY_SOURCE"; exit "${FAKE_IDENTITY_EXIT:-0}" ;;',
			"register)",
			'	sleep "${FAKE_REGISTER_DELAY:-0}"',
			'	if [ -n "$FAKE_REGISTER_ERR" ] && [ "${FAKE_REFUSE_ID:-$3}" = "$3" ]; then printf \'%s\\n\' "$FAKE_REGISTER_ERR" >&2; exit 1; fi',
			`	named="$(cat '${home}/named' 2>/dev/null)"`,
			'	if [ -n "$named" ] && [ "$named" != "$3" ]; then',
			"		printf 'agent-secrets register: BAD_REQUEST: this process is in session %s, which cannot become session %s\\n' \"$named\" \"$3\" >&2",
			"		exit 1",
			"	fi",
			`	printf '%s\\n' "$3" > '${home}/named'`,
			"	;;",
			`self) cat '${home}/self.json' 2>/dev/null || echo '{}' ;;`,
			`status) cat '${home}/status.json' 2>/dev/null || echo null ;;`,
			"revoke|cancel)",
			`	printf '%s @ %s\\n' "$*" "$OMP_SESSION_ID" >> '${calls}'`,
			'	err="$FAKE_END_ERR"; [ "$1" != revoke ] || err="${FAKE_REVOKE_ERR:-$err}"',
			'	if [ -n "$err" ] && [ "${FAKE_END_ONLY:-$1}" = "$1" ]; then printf \'%s\\n\' "$err" >&2; exit 1; fi',
			"	;;",
			"esac",
			"",
		].join("\n"),
	);
	writeFileSync(path.join(fakeBin, "jj"), "#!/bin/sh\necho /u/default.toml\n");
	chmodSync(path.join(fakeBin, "agent-secrets"), 0o755);
	chmodSync(path.join(fakeBin, "jj"), 0o755);
	const bucket = path.join(home, ".omp", "agent", "sessions", "--work--");
	mkdirSync(path.join(bucket, OWNER), { recursive: true });
	transcript = path.join(bucket, `${OWNER}.jsonl`);
	writeFileSync(transcript, "");
	otherTranscript = path.join(bucket, `2026-11-04T01-02-03-004Z_${OTHER}.jsonl`);
	writeFileSync(otherTranscript, "");
});

afterEach(async () => {
	for (const server of servers.splice(0)) {
		const { promise, resolve } = Promise.withResolvers<void>();
		server.close(() => resolve());
		await promise;
	}
	rmSync(home, { recursive: true, force: true });
});

type Session = string | { id: string };
type Started = { id: string | null; bashSaw?: string | null; stderr: string };
async function start(
	ctx: { kind: "main" | "sub"; file: Session; starts?: number; pauseMs?: number; switches?: Session[]; bashFirst?: boolean },
	extraEnv: Record<string, string>,
): Promise<Started> {
	const env: Record<string, string | undefined> = { ...process.env, HOME: home, PATH: `${fakeBin}:${process.env.PATH ?? ""}` };
	for (const key of [
		"OMP_SESSION_ID",
		"PI_COMMIT_TRAILERS",
		"JJ_CONFIG",
		"GH_CONFIG_DIR",
		"XDG_CONFIG_HOME",
		"CLOUDSDK_CONFIG",
		"GOOGLE_APPLICATION_CREDENTIALS",
		"AGENT_SECRETS_HELPER_SOCK",
		"AGENTBOX_BOX",
		"DOTFILES_AGENT_SECRETS_POD_DIR",
	]) {
		delete env[key];
	}
	env.XDG_RUNTIME_DIR = path.join(home, "run");
	Object.assign(env, extraEnv);
	const child = Bun.spawn([process.execPath, path.join(import.meta.dir, "session-env-driver.ts"), JSON.stringify(ctx)], {
		env,
		stdout: "pipe",
		stderr: "pipe",
	});
	const [out, err, code] = await Promise.all([new Response(child.stdout).text(), new Response(child.stderr).text(), child.exited]);
	if (code !== 0) throw new Error(`driver exited ${code}: ${err}`);
	const exported = JSON.parse(out) as { id: string | null; bashSaw?: string | null; said: string };
	return { id: exported.id, bashSaw: exported.bashSaw, stderr: [exported.said, err].join("\n") };
}

function logged(): string[] {
	return existsSync(calls) ? readFileSync(calls, "utf8").split("\n").filter(Boolean) : [];
}

describe("a host omp session names itself to the secrets helper", () => {
	test("namesTheSessionToTheHelperOnce", async () => {
		const sock = await listen(path.join(home, "h.sock"));
		const started = await start({ kind: "main", file: transcript, starts: 2 }, { AGENT_SECRETS_HELPER_SOCK: sock });
		expect(logged()).toEqual([`register --session-id ${ROOT}`]);
		expect(started.id).toBe(ROOT);
	});

	test("finds the helper's default socket under XDG_RUNTIME_DIR, as the launcher does", async () => {
		await listen(path.join(home, "run", "agent-secrets", "helper.sock"));
		await start({ kind: "main", file: transcript }, {});
		expect(logged()).toEqual([`register --session-id ${ROOT}`]);
	});

	test("takesANameOfItsOwnInAPod", async () => {
		const sock = await listen(path.join(home, "h.sock"));
		const started = await start(
			{ kind: "main", file: transcript, starts: 2 },
			{ AGENT_SECRETS_HELPER_SOCK: sock, DOTFILES_AGENT_SECRETS_POD_DIR: path.join(home, "work", ".agent-secrets") },
		);
		expect(logged()).toEqual([`register --session-id ${ROOT}-helper`]);
		expect(started.id).toBe(ROOT);
	});

	test("namesASessionTheLauncherDidNotRegister", async () => {
		const sock = await listen(path.join(home, "h.sock"));
		const started = await start({ kind: "main", file: transcript }, { AGENT_SECRETS_HELPER_SOCK: sock, FAKE_IDENTITY_EXIT: "1" });
		expect(logged()).toEqual([`register --session-id ${ROOT}`]);
		expect(started.id).toBe(ROOT);
	});

	test.each([
		["after the register returned", { pauseMs: 1000 }, "0"],
		["while the register runs", {}, "1"],
	] as const)("keepsTheIdItNamedAcrossASessionSwitch: %s", async (_name, pause, delay) => {
		const sock = await listen(path.join(home, "h.sock"));
		const started = await start(
			{ kind: "main", file: transcript, ...pause, switches: [otherTranscript] },
			{ AGENT_SECRETS_HELPER_SOCK: sock, FAKE_REGISTER_DELAY: delay },
		);
		expect(started.id).toBe(OTHER);
		expect(logged().filter(line => line.startsWith("register"))).toEqual([`register --session-id ${ROOT}`]);
		expect(started.stderr.split("\n").filter(line => line.includes("session-env:"))).toEqual([]);
	});

	test("namesTheNextIdWhenTheFirstWasRefused", async () => {
		const sock = await listen(path.join(home, "h.sock"));
		const refusal = "agent-secrets register: helper unreachable";
		const started = await start(
			{ kind: "main", file: transcript, switches: [otherTranscript] },
			{ AGENT_SECRETS_HELPER_SOCK: sock, FAKE_REGISTER_ERR: refusal, FAKE_REFUSE_ID: ROOT },
		);
		expect(started.id).toBe(OTHER);
		expect(logged().filter(line => line.startsWith("register"))).toEqual([`register --session-id ${ROOT}`, `register --session-id ${OTHER}`]);
		const lines = started.stderr.split("\n").filter(line => line.includes("session-env:"));
		expect(lines).toHaveLength(1);
		expect(lines[0]).toContain(`agent-secrets register --session-id ${ROOT} failed`);
	});

	test.each([
		["in a box", "main", async () => ({ AGENT_SECRETS_HELPER_SOCK: await listen(path.join(home, "h.sock")), AGENTBOX_BOX: "agentbox-0123456789ab" })],
		["for a subagent", "sub", async () => ({ AGENT_SECRETS_HELPER_SOCK: await listen(path.join(home, "h.sock")) })],
		["with no socket", "main", async () => ({ AGENT_SECRETS_HELPER_SOCK: path.join(home, "absent.sock") })],
		[
			"with a plain file where the socket would be",
			"main",
			async () => {
				writeFileSync(path.join(home, "file.sock"), "");
				return { AGENT_SECRETS_HELPER_SOCK: path.join(home, "file.sock") };
			},
		],
	] as const)("doesNothingInABoxForASubagentOrWithNoSocket: %s", async (_name, kind, env) => {
		await start({ kind, file: transcript }, await env());
		expect(logged()).toEqual([]);
	});

	test("namesOnlyTheSessionItsOwnTranscriptIs", async () => {
		const sock = await listen(path.join(home, "h.sock"));
		const started = await start({ kind: "main", file: path.join(path.dirname(transcript), OWNER, "Probe.jsonl") }, { AGENT_SECRETS_HELPER_SOCK: sock });
		expect(started.id).toBe(ROOT);
		expect(logged()).toEqual([]);
	});

	test("saysAChildSessionSignsAsTheSessionItRunsInside", async () => {
		const sock = await listen(path.join(home, "h.sock"));
		const parent = "01a299ea-608a-7f05-bda7-7378ec1cd891-helper";
		const started = await start(
			{ kind: "main", file: transcript },
			{
				AGENT_SECRETS_HELPER_SOCK: sock,
				FAKE_REGISTER_ERR: `agent-secrets register: BAD_REQUEST: this process is in session ${parent}, which cannot become session ${ROOT}`,
			},
		);
		expect(started.id).toBe(ROOT);
		const lines = started.stderr.split("\n").filter(line => line.includes("session-env:"));
		expect(lines).toEqual([
			`session-env: this omp runs inside the process tree of session ${parent}, so its agent-secrets calls sign as that session; it takes no broker identity of its own`,
		]);
	});

	test.each([
		[
			"no omp above the call",
			"agent-secrets register: NOT_A_SESSION: pid 4242 is in no registered session and no session launcher (omp) is an ancestor of it, so a session registered for it would end with this command; relaunch the session under agent-secrets register --exec -- omp …",
		],
	] as const)("saysWhatToRunWhenTheHelperRefusesTheName: %s", async (_name, refusal) => {
		const sock = await listen(path.join(home, "h.sock"));
		const started = await start(
			{ kind: "main", file: transcript },
			{ AGENT_SECRETS_HELPER_SOCK: sock, FAKE_REGISTER_ERR: refusal },
		);
		expect(started.id).toBe(ROOT);
		const lines = started.stderr.split("\n").filter(line => line.includes("session-env:"));
		expect(lines).toHaveLength(1);
		expect(lines[0]).toContain(`agent-secrets register --session-id ${ROOT}`);
		expect(lines[0]).toContain(`~/.dotfiles/shims/omp --resume ${ROOT}`);
		expect(lines[0]).toContain(refusal);
	});

	test("aUserShellCommandSentBeforeTheSessionStartsGetsItsIdInItsShell", async () => {
		const started = await start({ kind: "main", file: transcript, bashFirst: true }, {});
		expect(started.bashSaw).toBe(ROOT);
	});
});

describe("a switch ends the broker grants of the session it left", () => {
	const brokerHolds = (...sessions: string[]) =>
		writeFileSync(
			path.join(home, "self.json"),
			JSON.stringify({
				grants: sessions.map(session => ({ grant_id: `g-${session}`, session_id: session })),
				pending_requests: sessions.map(session => ({ request_id: `p-${session}`, session_id: session })),
			}),
		);
	const ended = () => logged().filter(line => line.includes(" @ ")).sort();

	test("underASignInEachSwitchEndsOnlyTheLeftSessionsItemsAsThatSession", async () => {
		const sock = await listen(path.join(home, "h.sock"));
		brokerHolds(ROOT, OTHER);
		const started = await start(
			{ kind: "main", file: transcript, switches: [otherTranscript, transcript] },
			{ AGENT_SECRETS_HELPER_SOCK: sock, FAKE_IDENTITY_SOURCE: "sign-in: person@example.com" },
		);
		const each = (session: string) => [`cancel p-${session} @ ${session}`, `revoke g-${session} @ ${session}`];
		expect(ended()).toEqual([...each(OTHER), ...each(ROOT)].sort());
		expect(started.stderr).toContain(`session-env: ended 1 broker grant(s) and cancelled 1 pending request(s) of session ${ROOT}`);
	});

	test("underAHelperEndsEveryItemOfTheNameItRegistered", async () => {
		const sock = await listen(path.join(home, "h.sock"));
		brokerHolds(`${ROOT}-helper`, "another-process");
		await start(
			{ kind: "main", file: transcript, switches: [otherTranscript] },
			{ AGENT_SECRETS_HELPER_SOCK: sock, DOTFILES_AGENT_SECRETS_POD_DIR: path.join(home, "work", ".agent-secrets"), FAKE_IDENTITY_SOURCE: "helper: h.sock" },
		);
		expect(ended()).toEqual([`cancel p-${ROOT}-helper @ ${ROOT}-helper`, `revoke g-${ROOT}-helper @ ${ROOT}-helper`]);
	});

	test("aSessionStartedOnACustomTranscriptEndsTheItemsItsHelperSigned", async () => {
		const sock = await listen(path.join(home, "h.sock"));
		brokerHolds("handmade", "another-process");
		await start({ kind: "main", file: path.join(home, "notes", "handmade.jsonl"), switches: [otherTranscript] }, { AGENT_SECRETS_HELPER_SOCK: sock, FAKE_IDENTITY_SOURCE: "helper: h.sock" });
		expect(ended()).toEqual(["cancel p-handmade @ handmade", "revoke g-handmade @ handmade"]);
	});

	test("anOmpInsideAnotherSessionsTreeEndsNothing", async () => {
		const sock = await listen(path.join(home, "h.sock"));
		brokerHolds(ROOT);
		await start(
			{ kind: "main", file: transcript, switches: [otherTranscript] },
			{
				AGENT_SECRETS_HELPER_SOCK: sock,
				FAKE_IDENTITY_SOURCE: "sign-in: person@example.com",
				FAKE_REGISTER_ERR: `agent-secrets register: BAD_REQUEST: this process is in session ${ROOT}, which cannot become session ${ROOT}`,
			},
		);
		expect(ended()).toEqual([]);
	});

	test("inABoxEachSwitchEndsEveryItemOfTheBoxsEnrollment", async () => {
		brokerHolds(ROOT);
		await start(
			{ kind: "main", file: transcript, switches: [otherTranscript, transcript] },
			{ AGENTBOX_BOX: "agentbox-0123456789ab", AGENTBOX_RUNNER_PID: String(process.pid), FAKE_IDENTITY_SOURCE: "key-dir: AGENT_SECRETS_KEY_DIR" },
		);
		const each = [`cancel p-${ROOT} @ ${ROOT}`, `revoke g-${ROOT} @ ${ROOT}`];
		expect(ended()).toEqual([...each, ...each].sort());
	});

	test("aNestedOmpWithNoTranscriptEndsNoneOfItsParentsItems", async () => {
		brokerHolds(ROOT);
		await start({ kind: "main", file: { id: "in-memory-1" }, switches: [{ id: "in-memory-2" }] }, { OMP_SESSION_ID: ROOT, FAKE_IDENTITY_SOURCE: "sign-in: person@example.com" });
		expect(ended()).toEqual([]);
	});

	test("saysWhatToRunWhenTheBrokerRefuses", async () => {
		brokerHolds(ROOT);
		const started = await start({ kind: "main", file: transcript, switches: [otherTranscript] }, { FAKE_END_ERR: "agent-secrets: broker unreachable" });
		expect(started.stderr).toContain(`could not end grant g-${ROOT} of session ${ROOT} (agent-secrets: broker unreachable); from your own shell, run \`agent-secrets grant revoke g-${ROOT}\``);
		expect(started.stderr).toContain(
			`could not cancel pending request p-${ROOT} of session ${ROOT} (agent-secrets: broker unreachable); in this omp, run \`!OMP_SESSION_ID=${ROOT} agent-secrets cancel p-${ROOT}\``,
		);
		expect(started.stderr).not.toContain("session-env: ended");
		writeFileSync(path.join(home, "status.json"), JSON.stringify({ grant_id: "g-approved" }));
		const approved = await start(
			{ kind: "main", file: transcript, switches: [otherTranscript] },
			{ FAKE_END_ERR: "agent-secrets cancel: CONFLICT: not pending", FAKE_REVOKE_ERR: "agent-secrets revoke: broker unreachable" },
		);
		expect(approved.stderr).toContain(`could not end grant g-approved (approved from pending request p-${ROOT}) of session ${ROOT} (agent-secrets revoke: broker unreachable)`);
	});

	test("endsTheGrantARequestBecameBeforeItsCancel", async () => {
		brokerHolds(ROOT);
		writeFileSync(path.join(home, "status.json"), JSON.stringify({ grant_id: "g-approved" }));
		await start({ kind: "main", file: transcript, switches: [otherTranscript] }, { FAKE_END_ERR: "agent-secrets cancel: CONFLICT: not pending", FAKE_END_ONLY: "cancel" });
		expect(ended()).toEqual([`cancel p-${ROOT} @ ${ROOT}`, `revoke g-${ROOT} @ ${ROOT}`, `revoke g-approved @ ${ROOT}`]);
	});
});
