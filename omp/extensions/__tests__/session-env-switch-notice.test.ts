import { afterEach, beforeEach, expect, test } from "bun:test";
import { chmodSync, mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import * as os from "node:os";
import * as path from "node:path";

const LEFT = "01a1a3bd-26a0-72f1-9e6e-a7a1f6ee18fe";
const NEXT = "01a1a3c0-4d5e-7f60-8a1b-2c3d4e5f6071";

let home = "";
beforeEach(() => {
	home = mkdtempSync(path.join(os.tmpdir(), "se-notice-"));
});
afterEach(() => rmSync(home, { recursive: true, force: true }));

function transcript(stamp: string, id: string): string {
	const file = path.join(home, ".omp", "agent", "sessions", "--work--", `${stamp}Z_${id}.jsonl`);
	mkdirSync(path.dirname(file), { recursive: true });
	writeFileSync(file, "");
	return file;
}

// omp 19.9 redraws the transcript after a /new or /resume switch, which drops a notify line.
test("a switch's notices show in a widget that the next switch replaces and the person's next input takes away", async () => {
	const bin = path.join(home, "bin");
	mkdirSync(bin);
	const self = JSON.stringify({ grants: [{ grant_id: "g-1", session_id: LEFT }], pending_requests: [] });
	writeFileSync(path.join(bin, "agent-secrets"), `#!/bin/sh\n[ "$1" != self ] || echo '${self}'\n`);
	writeFileSync(path.join(bin, "jj"), "#!/bin/sh\necho /u/default.toml\n");
	chmodSync(path.join(bin, "agent-secrets"), 0o755);
	chmodSync(path.join(bin, "jj"), 0o755);
	const [left, next] = [transcript("2026-11-03T23-27-24-832", LEFT), transcript("2026-11-04T01-02-03-004", NEXT)];
	const handmade = path.join(home, "notes", "handmade.jsonl");
	mkdirSync(path.dirname(handmade));
	writeFileSync(handmade, "");
	const steps = [
		["session_switch", left],
		["session_switch", next],
		["input", "extension"],
		["session_switch", handmade],
		["session_switch", left],
		["session_switch", next],
		["input", "interactive"],
	];
	const driver = `
		import sessionEnv from ${JSON.stringify(path.join(import.meta.dir, "..", "session-env.ts"))};
		const handlers = new Map();
		sessionEnv({ on: (event, handler) => handlers.set(event, handler) });
		const notified = [];
		let widget = null;
		let file;
		const ctx = () => ({
			agent: { kind: "main" },
			hasUI: true,
			ui: { notify: message => notified.push(message), setWidget: (_key, lines) => (widget = lines ?? null) },
			sessionManager: { getSessionFile: () => file, getSessionId: () => file.replace(/^.*[/_]|\\.jsonl$/g, "") },
		});
		const shown = [];
		for (const [event, arg] of ${JSON.stringify(steps)}) {
			if (event === "session_switch") file = arg;
			await handlers.get(event)(event === "input" ? { type: "input", text: "hi", source: arg } : undefined, ctx());
			shown.push(widget);
		}
		console.log(JSON.stringify({ notified, shown }));
	`;
	const env: Record<string, string | undefined> = { ...process.env, HOME: home, PATH: `${bin}:${process.env.PATH ?? ""}`, XDG_RUNTIME_DIR: path.join(home, "run") };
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
		"AGENTBOX_RUNNER_PID",
		"DOTFILES_AGENT_SECRETS_POD_DIR",
	]) {
		delete env[key];
	}
	const child = Bun.spawn([process.execPath, "-e", driver], { env, stdout: "pipe", stderr: "pipe" });
	const [out, err, code] = await Promise.all([new Response(child.stdout).text(), new Response(child.stderr).text(), child.exited]);
	expect({ code, err }).toEqual({ code: 0, err: "" });
	const ended = [`session-env: ended 1 broker grant(s) and cancelled 0 pending request(s) of session ${LEFT}`];
	expect(JSON.parse(out)).toEqual({
		notified: [],
		// Each switch to `next` leaves LEFT, which holds a grant; the others leave a session that holds nothing.
		shown: [null, ended, ended, [expect.stringContaining(`session-env: this session is NOT attributed. Its transcript ${handmade}`)], null, ended, null],
	});
});
