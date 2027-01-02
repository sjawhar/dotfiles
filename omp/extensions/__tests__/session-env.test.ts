import { afterEach, beforeEach, describe, expect, test } from "bun:test";
import {
	chmodSync,
	existsSync,
	mkdirSync,
	mkdtempSync,
	readdirSync,
	readFileSync,
	rmSync,
	symlinkSync,
	watch,
	writeFileSync,
} from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { agentGhConfigDir, agentGoogleCredentials, sharedConfigLast, userConfigChain } from "../session-env";

const dirs: string[] = [];
function withJj(body: string): NodeJS.ProcessEnv {
	const dir = mkdtempSync(path.join(os.tmpdir(), "session-env-jj-"));
	dirs.push(dir);
	writeFileSync(path.join(dir, "jj"), `#!/bin/sh\n${body}\n`);
	chmodSync(path.join(dir, "jj"), 0o755);
	return { ...process.env, PATH: `${dir}:${process.env.PATH ?? ""}` };
}
afterEach(() => {
	for (const dir of dirs.splice(0)) rmSync(dir, { recursive: true, force: true });
});

describe("userConfigChain", () => {
	test("chains the user config files jj prints, in order", async () => {
		expect(await userConfigChain(5_000, withJj("printf '/u/a.toml\\n/u/b.toml\\n'"))).toBe("/u/a.toml:/u/b.toml");
	});

	test("gives up on a jj that never answers, so session_start never waits on it", async () => {
		const started = Date.now();
		expect(await userConfigChain(200, withJj("exec sleep 30"))).toBeUndefined();
		expect(Date.now() - started).toBeLessThan(4_000);
	}, 5_000);
});

describe("sharedConfigLast", () => {
	const env = { HOME: "/h" };
	test("puts the shared ~/.jjconfig.toml after the per-machine file, as .bashrc does", () => {
		expect(sharedConfigLast("/h/.jjconfig.toml:/h/.config/jj/config.toml", env)).toBe("/h/.config/jj/config.toml:/h/.jjconfig.toml");
	});

	test("keeps a chain without it as it is", () => {
		expect(sharedConfigLast("/u/a.toml:/u/b.toml", env)).toBe("/u/a.toml:/u/b.toml");
	});
});

describe("agentGhConfigDir", () => {
	const script = (body: string) => {
		const dir = mkdtempSync(path.join(os.tmpdir(), "session-env-gh-"));
		dirs.push(dir);
		writeFileSync(path.join(dir, "gh-agent-config"), `#!/bin/sh\n${body}\n`);
		chmodSync(path.join(dir, "gh-agent-config"), 0o755);
		return path.join(dir, "gh-agent-config");
	};
	const make = () => script("echo /home/u/.config/gh-agent");

	test("points an unset GH_CONFIG_DIR, or the user's own directory, at the agent directory", () => {
		expect(agentGhConfigDir({ HOME: "/home/u", PATH: process.env.PATH }, make())).toBe("/home/u/.config/gh-agent");
		expect(
			agentGhConfigDir({ HOME: "/home/u", GH_CONFIG_DIR: "/home/u/.config/gh/", PATH: process.env.PATH }, make()),
		).toBe("/home/u/.config/gh-agent");
	});

	test("keeps a directory a launcher chose", () => {
		expect(agentGhConfigDir({ HOME: "/home/u", GH_CONFIG_DIR: "/legion/state/gh" }, make())).toBe("/legion/state/gh");
	});

	test("keeps white space at the end of the directory's name, removing only the line's end", () => {
		expect(
			agentGhConfigDir({ HOME: "/home/u", PATH: process.env.PATH }, script("printf '/home/u/.config/gh \\n'")),
		).toBe("/home/u/.config/gh ");
	});

	// A gh run past shims/gh reads GH_CONFIG_DIR: unset, or the person's, it read the person's login.
	test("gives /dev/null, where gh reads no login and runs no command, where the script refuses", () => {
		expect(agentGhConfigDir({ HOME: "/home/u", PATH: process.env.PATH }, script("exit 1"))).toBe("/dev/null");
	});

	test("with scripts/gh-agent-config, the person's login stays out where the agent directory links to it", () => {
		const home = mkdtempSync(path.join(os.tmpdir(), "session-env-gh-home-"));
		dirs.push(home);
		const person = path.join(home, ".config", "gh");
		mkdirSync(person, { recursive: true });
		const login = "github.com:\n    user: some-person-login\n    oauth_token: gho_fake-person-token\n";
		writeFileSync(path.join(person, "hosts.yml"), login);
		symlinkSync("gh", path.join(home, ".config", "gh-agent"));
		expect(agentGhConfigDir({ HOME: home, PATH: process.env.PATH })).toBe("/dev/null");
		expect(readFileSync(path.join(person, "hosts.yml"), "utf8")).toBe(login);
	});

	test("takes any spelling of the person's directory in GH_CONFIG_DIR for the person's, and keeps another", () => {
		const home = mkdtempSync(path.join(os.tmpdir(), "session-env-gh-home-"));
		dirs.push(home);
		const person = path.join(home, ".config", "gh");
		mkdirSync(person, { recursive: true });
		mkdirSync(path.join(home, "own"));
		symlinkSync(person, path.join(home, "link"));
		const agent = script("echo /the/agent/directory");
		for (const given of [`${person}/.`, `${person}//`, `${person}/../gh`, path.join(home, "link")]) {
			expect(agentGhConfigDir({ HOME: home, GH_CONFIG_DIR: given, PATH: process.env.PATH }, agent)).toBe(
				"/the/agent/directory",
			);
		}
		const own = path.join(home, "own");
		expect(agentGhConfigDir({ HOME: home, GH_CONFIG_DIR: own, PATH: process.env.PATH }, agent)).toBe(own);
	});
});

describe("agentGoogleCredentials", () => {
	const home = (box: boolean) => {
		const dir = mkdtempSync(path.join(os.tmpdir(), "session-env-adc-"));
		dirs.push(dir);
		mkdirSync(path.join(dir, ".config", "gcloud"), { recursive: true });
		if (box) writeFileSync(path.join(dir, ".config", "gcloud", "box_credential_config.json"), "{}");
		return dir;
	};
	const NOT_GOOGLE = "/bin/false";
	const GOOGLE = "/bin/true";

	test("points an unset variable, or the well-known file, at the box identity", () => {
		const h = home(true);
		const box = path.join(h, ".config", "gcloud", "box_credential_config.json");
		expect(agentGoogleCredentials({ HOME: h }, NOT_GOOGLE)).toBe(box);
		expect(
			agentGoogleCredentials({ HOME: h, GOOGLE_APPLICATION_CREDENTIALS: `${h}/.config/gcloud/./application_default_credentials.json` }, NOT_GOOGLE),
		).toBe(box);
	});

	test("honours CLOUDSDK_CONFIG for both files", () => {
		const h = home(false);
		const cfg = path.join(home(true), ".config", "gcloud");
		const box = path.join(cfg, "box_credential_config.json");
		expect(agentGoogleCredentials({ HOME: h, CLOUDSDK_CONFIG: cfg }, NOT_GOOGLE)).toBe(box);
		expect(
			agentGoogleCredentials({
				HOME: h,
				CLOUDSDK_CONFIG: cfg,
				GOOGLE_APPLICATION_CREDENTIALS: path.join(cfg, "application_default_credentials.json"),
			}, NOT_GOOGLE),
		).toBe(box);
	});

	test("keeps a file a launcher chose", () => {
		const h = home(true);
		const own = path.join(h, ".config", "gcloud", "legacy_credentials", "someone@example.com", "adc.json");
		expect(agentGoogleCredentials({ HOME: h, GOOGLE_APPLICATION_CREDENTIALS: own }, NOT_GOOGLE)).toBe(own);
		expect(agentGoogleCredentials({ HOME: h, GOOGLE_APPLICATION_CREDENTIALS: own }, GOOGLE)).toBe(own);
	});

	test("sets nothing on a machine with no box identity", () => {
		expect(agentGoogleCredentials({ HOME: home(false) }, NOT_GOOGLE)).toBeUndefined();
	});

	test("sets nothing on a Google VM, whose ADC is the metadata server", () => {
		const h = home(true);
		expect(agentGoogleCredentials({ HOME: h }, GOOGLE)).toBeUndefined();
		const wellKnown = path.join(h, ".config", "gcloud", "application_default_credentials.json");
		expect(agentGoogleCredentials({ HOME: h, GOOGLE_APPLICATION_CREDENTIALS: wellKnown }, GOOGLE)).toBe(wellKnown);
	});
});

describe("the Python eval kernel's environment", () => {
	const OMP_BUILTIN_PREFIXES = ["LC_", "XDG_", "PI_"];
	const droppedByKernel = async (keys: string[]) => {
		const config = Bun.YAML.parse(await Bun.file(path.join(import.meta.dir, "..", "..", "config.yml")).text()) as {
			eval?: { envPassthrough?: { names?: string[]; prefixes?: string[] } };
		};
		const { names = [], prefixes = [] } = config.eval?.envPassthrough ?? {};
		const allowedPrefixes = [...OMP_BUILTIN_PREFIXES, ...prefixes];
		return keys.filter(key => !names.includes(key) && !allowedPrefixes.some(prefix => key.startsWith(prefix)));
	};

	test("admits every variable session-env exports", async () => {
		const source = await Bun.file(path.join(import.meta.dir, "..", "session-env.ts")).text();
		const exported = [...new Set(Array.from(source.matchAll(/process\.env\.([A-Z][A-Z0-9_]*)\s*=(?!=)/g), m => m[1]))];
		expect(exported).toEqual(
			expect.arrayContaining(["OMP_SESSION_ID", "PI_COMMIT_TRAILERS", "JJ_CONFIG", "GH_CONFIG_DIR", "GOOGLE_APPLICATION_CREDENTIALS"]),
		);
		expect(await droppedByKernel(exported)).toEqual([]);
	});

	test("admits the cache directories and session paths the session launchers set", async () => {
		const sessionVariables = [
			"GOCACHE",
			"GOMODCACHE",
			"UV_CACHE_DIR",
			"UV_LINK_MODE",
			"CARGO_HOME",
			"PIP_CACHE_DIR",
			"BUN_INSTALL_CACHE_DIR",
			"HF_HOME",
			"AGENT_SESSION_SCRATCH",
			"GOTMPDIR",
			"MISE_DATA_DIR",
			"MISE_CACHE_DIR",
			"PLAYWRIGHT_BROWSERS_PATH",
			"PLAYWRIGHT_SKIP_BROWSER_GC",
			"PUPPETEER_CACHE_DIR",
			"NPM_CONFIG_PREFIX",
		];
		expect(await droppedByKernel(sessionVariables)).toEqual([]);
		const repo = path.join(import.meta.dir, "..", "..", "..");
		const launchers = (
			await Promise.all(
				[".bashrc", "scripts/agent-session"].map(file => Bun.file(path.join(repo, file)).text()),
			)
		).join("\n");
		const unset = sessionVariables.filter(name => !new RegExp(`\\bexport\\b[^\\n]*\\b${name}=`).test(launchers));
		expect(unset).toEqual([]);
	});

	test("admits the secrets-broker route the bash tool has, and no credential beside it", async () => {
		const brokerRoute = [
			"AGENT_SECRETS_URL",
			"DOTFILES_AGENT_SECRETS_URL",
			"AGENT_SECRETS_MACHINE_IDENTITY",
			"AGENT_SECRETS_MACHINE_AUDIENCE",
			"AGENT_SECRETS_MACHINE_TOKEN_FILE",
			"AGENT_SECRETS_POOL_AUDIENCE",
			"AGENT_SECRETS_POOL_ACCOUNT",
			"AGENT_SECRETS_DEVICE_LOGIN_FILE",
			"AGENT_SECRETS_SIGNIN_CLIENT_ID",
			"AGENT_SECRETS_SIGNIN_CLIENT_SECRET_FILE",
			"AGENT_SECRETS_HELPER_SOCK",
			"AGENT_SECRETS_KEY_DIR",
			"AGENT_SECRETS_PROJECTS",
			"AGENT_SECRETS_SESSION",
			"AGENT_SECRETS_SIGNIN_DIR",
			"AGENT_SECRETS_PERSON",
			"AGENT_SECRETS_SIGNIN_ISSUER",
			"PERSON_SIGNIN_TRADE",
		];
		const credentials = [
			"ANTHROPIC_API_KEY",
			"OPENAI_API_KEY",
			"ACTIONS_ID_TOKEN_REQUEST_TOKEN",
			"AGENT_SECRETS_SIGNIN_CLIENT_SECRET",
		];
		expect(await droppedByKernel(credentials)).toEqual(credentials);
		expect(await droppedByKernel(brokerRoute)).toEqual([]);
	});

	test("admits DOTFILES_DIR, so a command run from an eval cell finds the dotfiles of its omp", async () => {
		expect(await droppedByKernel(["DOTFILES_DIR"])).toEqual([]);
	});

	test("admits the mise setup a pod's image sets, and no mise credential", async () => {
		const credentials = [
			"MISE_GITHUB_TOKEN",
			"MISE_GITHUB_ENTERPRISE_TOKEN",
			"MISE_GITLAB_TOKEN",
			"MISE_GITLAB_ENTERPRISE_TOKEN",
			"MISE_FORGEJO_TOKEN",
			"MISE_FORGEJO_ENTERPRISE_TOKEN",
			"MISE_SOPS_AGE_KEY",
		];
		const setup = ["MISE_GLOBAL_CONFIG_FILE", "MISE_CARGO_HOME", "MISE_RUSTUP_HOME", "RUSTUP_HOME"];
		expect(await droppedByKernel(credentials)).toEqual(credentials);
		expect(await droppedByKernel(setup)).toEqual([]);
	});

	test("admits every variable the pinned broker client reads, or says why one stays out", async () => {
		const plugins = path.join(import.meta.dir, "..", "..", "plugins");
		const pinned = (await Bun.file(path.join(plugins, "package.json")).json()).dependencies["@sjawhar/pi-envoy"];
		const client = path.join(plugins, "node_modules", "@sjawhar", "pi-envoy");
		if (!existsSync(path.join(client, "package.json")))
			throw new Error(`${client} is missing: run \`bun install --frozen-lockfile\` in ${plugins}`);
		expect((await Bun.file(path.join(client, "package.json")).json()).version).toBe(pinned);
		const bundle = await Bun.file(path.join(client, "dist", "envoy.js")).text();
		const lists = Array.from(bundle.matchAll(/(?<![\w$.])(?:var\s+)?BROKER_VARIABLES\s*=\s*\[([^\]]*)\]/g));
		expect(lists).toHaveLength(1);
		const list = lists[0];
		const unresolved: string[] = [];
		const read = (list?.[1] ?? "")
			.split(",")
			.map(entry => entry.trim())
			.filter(entry => entry !== "")
			.map(entry => {
				if (/^"[A-Z][A-Z0-9_]*"$/.test(entry)) return JSON.parse(entry) as string;
				const constants = /^[A-Za-z_$][\w$]*$/.test(entry)
					? Array.from(
							bundle.matchAll(
								new RegExp(`(?<![\\w$.])${entry.replaceAll("$", "\\$")}\\s*=\\s*("[A-Z][A-Z0-9_]*")[;,]`, "g"),
							),
						)
					: [];
				if (constants.length !== 1) unresolved.push(`${entry} (${constants.length} assignments)`);
				return constants.length === 1 ? (JSON.parse(constants[0][1]) as string) : entry;
			});
		expect(unresolved).toEqual([]);
		expect(read.length).toBeGreaterThanOrEqual(21);
		const constants = Array.from(
			bundle.matchAll(/(?<![\w$.])[A-Za-z_$][\w$]*\s*=\s*"((?:AGENT_SECRETS_|GCE_METADATA_|PERSON_)[A-Z0-9_]*)"[;,]/g),
			m => m[1],
		);
		expect(constants).toEqual(expect.arrayContaining(["GCE_METADATA_HOST", "AGENT_SECRETS_TRADE_ATTEMPT_MS"]));
		const names = [...new Set([...read, ...constants])];
		const staysOut: Record<string, string> = {
			ACTIONS_ID_TOKEN_REQUEST_URL: "half of the github-actions identity; useless without the token",
			ACTIONS_ID_TOKEN_REQUEST_TOKEN: "a GitHub Actions bearer credential",
			HOME: "omp's own fixed allowlist passes it, which droppedByKernel does not model",
			AGENT_SECRETS_TRADE_ATTEMPT_MS: "for tests only (legion cipher-client token-client.ts); no launcher sets it",
			AGENT_SECRETS_RENEW_TEST_SECOND: "for tests only (legion cipher-client settings-file.ts); not a client route",
			AGENT_SECRETS_PANE_REGISTRAR: "the pane identity's bearer subject token",
			CIPHER_TOKEN_FILE: "the runtime's token-file credential; the dotfiles launchers do not supply this route",
		};
		expect(await droppedByKernel(["ACTIONS_ID_TOKEN_REQUEST_URL", "ACTIONS_ID_TOKEN_REQUEST_TOKEN"])).toEqual([
			"ACTIONS_ID_TOKEN_REQUEST_URL",
			"ACTIONS_ID_TOKEN_REQUEST_TOKEN",
		]);
		expect(await droppedByKernel(["AGENT_SECRETS_RENEW_TEST_SECOND"])).toEqual(["AGENT_SECRETS_RENEW_TEST_SECOND"]);
		expect(await droppedByKernel(["CIPHER_TOKEN_FILE"])).toEqual(["CIPHER_TOKEN_FILE"]);
		expect(await droppedByKernel(["AGENT_SECRETS_PANE_REGISTRAR"])).toEqual(["AGENT_SECRETS_PANE_REGISTRAR"]);
		expect((await droppedByKernel(names)).filter(name => !Object.hasOwn(staysOut, name))).toEqual([]);
	});

	test("admits the metadata relay the bash tool has", async () => {
		expect(await droppedByKernel(["GCE_METADATA_HOST", "GCE_METADATA_ROOT", "GCE_METADATA_IP"])).toEqual([]);
	});
});

describe("the identity a session exports", () => {
	const ROOT = "01a1a3bd-26a0-72f1-9e6e-a7a1f6ee18fe";
	const LAUNCHER = "01a1a3b9-f15e-7307-af39-d0e9f1e3a3b4";
	const SUBAGENT_HEADER = "01a1a3bd-b5e5-713b-b06e-ccb715cbbcdb";
	const OWNER = `2026-11-03T23-27-24-832Z_${ROOT}`;
	let home = "";
	let bucket = "";
	let fakeJj = "";
	const overlayOf = (id: string) => path.join(home, ".cache", "omp", "jj", `omp-attribution-${id}.toml`);
	beforeEach(() => {
		home = mkdtempSync(path.join(os.tmpdir(), "session-env-home-"));
		dirs.push(home);
		bucket = path.join(home, ".omp", "agent", "sessions", "--work--");
		mkdirSync(path.join(bucket, OWNER, "Probe"), { recursive: true });
		writeFileSync(path.join(bucket, `${OWNER}.jsonl`), "");
		fakeJj = path.join(home, "bin");
		mkdirSync(fakeJj);
		writeFileSync(
			path.join(fakeJj, "jj"),
			`#!/bin/sh\n[ -n "$FAKE_JJ_FAIL" ] && exit 1\nif [ -n "$JJ_CONFIG" ]; then printf '%s\\n' "$JJ_CONFIG" | tr ':' '\\n'; elif [ -n "$FAKE_JJ_PATHS" ]; then printf '%s\\n' "$FAKE_JJ_PATHS" | tr ':' '\\n'; else echo /u/default.toml; fi\n`,
		);
		chmodSync(path.join(fakeJj, "jj"), 0o755);
	});

	type Exported = { id: string | null; trailers: string | null; jjConfig: string | null; said: string };
	async function start(
		ctx: { kind: "main" | "sub"; file?: string; hasUI?: boolean; starts?: number },
		inherited?: { id: string; jjConfig: string },
		extraEnv: Record<string, string> = {},
	): Promise<Exported> {
		const env: Record<string, string | undefined> = { ...process.env, HOME: home, PATH: `${fakeJj}:${process.env.PATH ?? ""}` };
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
			"DOTFILES_DIR",
		]) {
			delete env[key];
		}
		env.XDG_RUNTIME_DIR = home;
		if (inherited) {
			env.OMP_SESSION_ID = inherited.id;
			env.PI_COMMIT_TRAILERS = `Omp-Session: ${inherited.id}`;
			env.JJ_CONFIG = inherited.jjConfig;
		}
		Object.assign(env, extraEnv);
		const child = Bun.spawn([process.execPath, path.join(import.meta.dir, "session-env-driver.ts"), JSON.stringify(ctx)], {
			env,
			stdout: "pipe",
			stderr: "pipe",
		});
		const [out, err, code] = await Promise.all([new Response(child.stdout).text(), new Response(child.stderr).text(), child.exited]);
		if (code !== 0) throw new Error(`driver exited ${code}: ${err}`);
		return JSON.parse(out) as Exported;
	}
	const fromLauncher = () => ({ id: LAUNCHER, jjConfig: `/u/config.toml:${overlayOf(LAUNCHER)}` });

	test.each([
		["a top-level transcript", () => path.join(bucket, `${OWNER}.jsonl`)],
		["a subagent transcript resumed on its own", () => path.join(bucket, OWNER, "Probe.jsonl")],
		["a nested subagent's transcript resumed on its own", () => path.join(bucket, OWNER, "Probe", "Probe.Reader.jsonl")],
	])("%s commits as the session the transcript belongs to, not as the session that launched it", async (_name, file) => {
		const exported = await start({ kind: "main", file: file() }, fromLauncher());
		expect(exported).toMatchObject({
			id: ROOT,
			trailers: `Omp-Session: ${ROOT}`,
			jjConfig: `/u/config.toml:${overlayOf(ROOT)}`,
		});
		expect(await Bun.file(overlayOf(ROOT)).text()).toContain(`commit_trailers = '"Omp-Session: ${ROOT}"'`);
		expect(JSON.stringify(exported)).not.toContain(SUBAGENT_HEADER);
	});

	test("a subagent transcript resumed from a clean pane is attributed to its session", async () => {
		const exported = await start({ kind: "main", file: path.join(bucket, OWNER, "Probe.jsonl") });
		expect(exported).toMatchObject({ id: ROOT, jjConfig: `/u/default.toml:${overlayOf(ROOT)}` });
	});

	test("a launcher chain of nothing but its overlay is replaced by the user chain, not kept", async () => {
		const exported = await start(
			{ kind: "main", file: path.join(bucket, OWNER, "Probe.jsonl") },
			{ id: LAUNCHER, jjConfig: overlayOf(LAUNCHER) },
		);
		expect(exported.jjConfig).toBe(`/u/default.toml:${overlayOf(ROOT)}`);
	});

	test("a subagent running inside its parent's process keeps the parent's identity", async () => {
		const exported = await start({ kind: "sub", file: path.join(bucket, OWNER, "Probe.jsonl") }, fromLauncher());
		expect(exported).toMatchObject({ id: LAUNCHER, trailers: `Omp-Session: ${LAUNCHER}`, jjConfig: fromLauncher().jjConfig });
	});

	test.each([
		["names no session", false, () => path.join(home, "notes", "handmade.jsonl")],
		["sits under a directory that only looks like a session's", false, () => path.join(home, `2026-01-01T00-00-00-000Z_${LAUNCHER}`, "sessions", "orphan.jsonl")],
		[
			"sits under a session-shaped directory whose .jsonl sibling is a directory, not a transcript",
			false,
			() => {
				mkdirSync(path.join(home, `2026-01-01T00-00-00-000Z_${LAUNCHER}.jsonl`), { recursive: true });
				return path.join(home, `2026-01-01T00-00-00-000Z_${LAUNCHER}`, "sessions", "orphan.jsonl");
			},
		],
		["names no session (TUI)", true, () => path.join(home, "notes", "handmade.jsonl")],
	])("a session whose transcript %s drops the inherited identity and says so", async (_name, hasUI, file) => {
		const exported = await start({ kind: "main", file: file(), hasUI }, fromLauncher());
		expect(exported).toMatchObject({ id: "", trailers: "", jjConfig: "/u/config.toml" });
		expect(exported.said).toContain(file());
		expect(exported.said).toContain("no Omp-Session trailer");
	});

	test("an unattributed session whose inherited chain is only the launcher's overlay keeps no overlay", async () => {
		const exported = await start({ kind: "main", file: path.join(home, "notes", "handmade.jsonl") }, { id: LAUNCHER, jjConfig: overlayOf(LAUNCHER) });
		expect(exported).toMatchObject({ id: "", trailers: "", jjConfig: "/u/default.toml" });
	});

	test("a session that inherits no chain gets jj's user config files in .bashrc's order", async () => {
		const shared = path.join(home, ".jjconfig.toml");
		const machine = path.join(home, ".config", "jj", "config.toml");
		const exported = await start({ kind: "main", file: path.join(home, "notes", "handmade.jsonl") }, undefined, {
			FAKE_JJ_PATHS: `${shared}:${machine}`,
		});
		expect(exported).toMatchObject({ id: "", jjConfig: `${machine}:${shared}` });
	});

	test("with jj unable to name the user config, an unattributed session gets jj's default files in .bashrc's order, not the launcher's chain", async () => {
		const exported = await start(
			{ kind: "main", file: path.join(home, "notes", "handmade.jsonl") },
			{ id: LAUNCHER, jjConfig: overlayOf(LAUNCHER) },
			{ FAKE_JJ_FAIL: "1" },
		);
		expect(exported).toMatchObject({
			id: "",
			jjConfig: `${path.join(home, ".config", "jj", "config.toml")}:${path.join(home, ".jjconfig.toml")}`,
		});
	});

	test("with jj unable to name the user config, a resumed subagent transcript still carries its own trailer", async () => {
		const exported = await start(
			{ kind: "main", file: path.join(bucket, OWNER, "Probe.jsonl") },
			{ id: LAUNCHER, jjConfig: overlayOf(LAUNCHER) },
			{ FAKE_JJ_FAIL: "1" },
		);
		expect(exported.jjConfig).toBe(`${path.join(home, ".config", "jj", "config.toml")}:${path.join(home, ".jjconfig.toml")}:${overlayOf(ROOT)}`);
	});

	describe("the private overlay's jj config", () => {
		const OVERLAY_LINE = "comes from the private overlay at";
		const shared = () => path.join(home, ".jjconfig.toml");
		const machine = () => path.join(home, ".config", "jj", "config.toml");
		const place = (checkout: string) => {
			const file = path.join(checkout, ".secrets", "dotfiles", "jj", "config.toml");
			mkdirSync(path.dirname(file), { recursive: true });
			writeFileSync(file, "");
			return file;
		};
		const attributed = (starts = 1) => ({ kind: "main" as const, file: path.join(bucket, `${OWNER}.jsonl`), starts });

		test("a chain the session builds ends with it, after the shared file and before the trailer", async () => {
			const work = place(path.join(home, ".dotfiles"));
			const exported = await start(attributed(), undefined, { FAKE_JJ_PATHS: `${shared()}:${machine()}` });
			expect(exported.jjConfig).toBe(`${machine()}:${shared()}:${work}:${overlayOf(ROOT)}`);
			expect(exported.said).not.toContain(OVERLAY_LINE);
		});

		test("the overlay is DOTFILES_DIR's, not the one under HOME", async () => {
			place(path.join(home, ".dotfiles"));
			const work = place(path.join(home, "checkout"));
			const exported = await start(attributed(), undefined, {
				FAKE_JJ_PATHS: `${shared()}:${machine()}`,
				DOTFILES_DIR: path.join(home, "checkout"),
			});
			expect(exported.jjConfig).toBe(`${machine()}:${shared()}:${work}:${overlayOf(ROOT)}`);
		});

		test("with jj unable to name the user config, jj's default files come first", async () => {
			const work = place(path.join(home, ".dotfiles"));
			const exported = await start(attributed(), undefined, { FAKE_JJ_FAIL: "1" });
			expect(exported.jjConfig).toBe(`${machine()}:${shared()}:${work}:${overlayOf(ROOT)}`);
		});

		test("without it the chain is the user's alone, and one line says where it comes from", async () => {
			const exported = await start(attributed(2), undefined, { FAKE_JJ_PATHS: `${shared()}:${machine()}` });
			expect(exported.jjConfig).toBe(`${machine()}:${shared()}:${overlayOf(ROOT)}`);
			const lines = exported.said.split("\n").filter((line) => line.includes(OVERLAY_LINE));
			expect(lines).toHaveLength(1);
			expect(lines[0]).toContain("jj/config.toml");
			expect(lines[0]).toContain(path.join(home, ".dotfiles", ".secrets", "dotfiles"));
		});

		test("an inherited chain stays as its launcher built it, which already holds the overlay's file or said why not", async () => {
			place(path.join(home, ".dotfiles"));
			const exported = await start(attributed(), fromLauncher());
			expect(exported.jjConfig).toBe(`/u/config.toml:${overlayOf(ROOT)}`);
			expect(exported.said).not.toContain(OVERLAY_LINE);
		});
	});
});

describe("the session file of a box", () => {
	const A = "01a1e000-0000-7000-8000-00000000000a";
	const B = "01a1e000-0000-7000-8000-00000000000b";
	const C = "01a1e000-0000-7000-8000-00000000000c";
	const SUB = "01a1e000-0000-7000-8000-0000000000aa";
	const ADVISOR = "01a1e000-0000-7000-8000-0000000000ad";
	const MAIN = { kind: "main", id: "Main" } as const;
	const SUBAGENT = { kind: "sub", id: "0-Task" } as const;
	const ADVISING = { kind: "sub", id: "advisor" } as const;
	const HOUR = 3_600_000;
	let home = "";
	let runtime = "";
	const transcript = (id: string) => path.join(home, ".omp", "agent", "sessions", "--work--", `2026-11-15T10-00-00-000Z_${id}.jsonl`);
	const reportOf = (pid: number, id: string, file: string) => `version=1\npid=${pid}\nsession=${id}\nfile=${file}\n`;
	beforeEach(() => {
		home = mkdtempSync(path.join(os.tmpdir(), "session-env-box-"));
		dirs.push(home);
		runtime = path.join(home, "run");
		mkdirSync(runtime);
	});

	type Agent = { kind: "main" | "sub"; id: string };
	type Step =
		| { event: string; agent: Agent; manager: string }
		| { set: string; id?: string; file?: string }
		| { sleep: number }
		| { hold: "open" | "read" };
	type Snapshot = { content: string; ino: number } | null;
	type Run = {
		pid: number;
		snapshots: Snapshot[];
		saved: { manager: string; id: string | null; held: string | null }[];
		holds: (string | null)[];
	};
	async function run(
		script: { managers: Record<string, { id?: string; file?: string }>; steps: Step[] },
		{ runner = "parent", intervalMs = HOUR }: { runner?: "parent" | "grandparent" | "none"; intervalMs?: number } = {},
	): Promise<Run> {
		const env: Record<string, string | undefined> = {
			...process.env,
			HOME: home,
			XDG_RUNTIME_DIR: runtime,
			JJ_CONFIG: "/u/config.toml",
			GH_CONFIG_DIR: path.join(home, "gh"),
			OMP_AGENTBOX_SESSION_MS: String(intervalMs),
		};
		for (const key of [
			"OMP_SESSION_ID",
			"PI_COMMIT_TRAILERS",
			"AGENTBOX_RUNNER_PID",
			"XDG_CONFIG_HOME",
			"CLOUDSDK_CONFIG",
			"GOOGLE_APPLICATION_CREDENTIALS",
			"AGENT_SECRETS_HELPER_SOCK",
			"DOTFILES_AGENT_SECRETS_URL",
			"DOTFILES_DIR",
		]) {
			delete env[key];
		}
		// A switch ends the left session's broker grants through agent-secrets/broker-url.sh. A stand-in that holds no
		// broker identity keeps that off the caller's broker, and the fixture address keeps the script from refusing
		// for want of the private overlay.
		const bin = path.join(home, "bin");
		mkdirSync(bin, { recursive: true });
		writeFileSync(
			path.join(bin, "agent-secrets"),
			`#!/bin/sh\nprintf '%s\\n' "$*" >> '${path.join(home, "agent-secrets.calls")}'\necho 'agent-secrets: no broker identity' >&2\nexit 1\n`,
			{ mode: 0o755 },
		);
		env.PATH = `${bin}:${process.env.PATH ?? ""}`;
		env.AGENT_SECRETS_URL = "https://broker.example.invalid";
		if (runner !== "none") env.AGENTBOX_RUNNER_PID = String(process.pid);
		const driver = [process.execPath, path.join(import.meta.dir, "session-env-file-driver.ts"), JSON.stringify(script)];
		const argv = runner === "grandparent" ? ["sh", "-c", '"$@"; exit $?', "sh", ...driver] : driver;
		const child = Bun.spawn(argv, { env, stdout: "pipe", stderr: "pipe" });
		const [out, err, code] = await Promise.all([new Response(child.stdout).text(), new Response(child.stderr).text(), child.exited]);
		if (code !== 0) throw new Error(`driver exited ${code}: ${err}`);
		return JSON.parse(out) as Run;
	}

	test("sessionFileFollowsNewResumeAndBranch: each names its session whole, saved first, through a rename in the same directory", async () => {
		const seen: string[] = [];
		const watcher = watch(runtime, (_kind, name) => {
			if (name) seen.push(String(name));
		});
		const { pid, snapshots, saved, holds } = await run({
			managers: { main: { id: A, file: transcript(A) } },
			steps: [
				{ event: "session_start", agent: MAIN, manager: "main" },
				{ hold: "open" },
				{ set: "main", id: B, file: transcript(B) },
				{ event: "session_switch", agent: MAIN, manager: "main" },
				{ set: "main", id: C, file: transcript(C) },
				{ event: "session_branch", agent: MAIN, manager: "main" },
				{ hold: "read" },
			],
		});
		watcher.close();
		expect(holds).toEqual([reportOf(pid, A, transcript(A))]);
		expect(snapshots.map((s) => s?.content ?? null)).toEqual([
			reportOf(pid, A, transcript(A)),
			reportOf(pid, A, transcript(A)),
			reportOf(pid, A, transcript(A)),
			reportOf(pid, B, transcript(B)),
			reportOf(pid, B, transcript(B)),
			reportOf(pid, C, transcript(C)),
			reportOf(pid, C, transcript(C)),
		]);
		expect(saved).toEqual([
			{ manager: "main", id: A, held: null },
			{ manager: "main", id: B, held: reportOf(pid, A, transcript(A)) },
			{ manager: "main", id: C, held: reportOf(pid, B, transcript(B)) },
		]);
		expect(snapshots[3]?.ino).not.toBe(snapshots[0]?.ino);
		expect(snapshots[5]?.ino).not.toBe(snapshots[3]?.ino);
		expect(seen).toContain(`agentbox-session.${pid}.tmp`);
		expect(readdirSync(runtime)).toEqual(["agentbox-session"]);
		// The switch's grant cleanup asked the stand-in, not the caller's broker.
		expect(readFileSync(path.join(home, "agent-secrets.calls"), "utf8")).toContain("identity --source");
	}, 30_000);

	const everyTrigger = (agent: Agent, manager: string): Step[] =>
		["session_start", "session_switch", "session_branch", "turn_end", "tool_call"].map((event) => ({ event, agent, manager }));

	test.each([
		["an omp -p that a tool runs in a box, whose parent is a shell and not the runner", "grandparent"],
		["an omp outside any box", "none"],
	] as const)("noSessionFileFromANestedOmp: %s writes no session file and saves no session", async (_name, runner) => {
		const { snapshots, saved } = await run(
			{
				managers: { main: { id: A, file: transcript(A) } },
				steps: [
					...everyTrigger(MAIN, "main"),
					{ set: "main", id: B, file: transcript(B) },
					...everyTrigger(MAIN, "main"),
					{ sleep: 300 },
				],
			},
			{ runner, intervalMs: 50 },
		);
		expect(snapshots.filter((s) => s !== null)).toEqual([]);
		expect(saved).toEqual([]);
		expect(readdirSync(runtime)).toEqual([]);
	}, 15_000);

	test.each([
		["a subagent's", SUBAGENT, SUB],
		["an advisor's", ADVISING, ADVISOR],
	] as const)("%s events, and the timer after them, leave the main session's file as it was", async (_name, agent, id) => {
		const { pid, snapshots, saved } = await run(
			{
				managers: { main: { id: A, file: transcript(A) }, other: { id, file: transcript(id) } },
				steps: [{ event: "session_start", agent: MAIN, manager: "main" }, ...everyTrigger(agent, "other"), { sleep: 300 }],
			},
			{ intervalMs: 50 },
		);
		expect(snapshots.map((s) => s?.content)).toEqual(snapshots.map(() => reportOf(pid, A, transcript(A))));
		expect(snapshots.map((s) => s?.ino)).toEqual(snapshots.map(() => snapshots[0]?.ino));
		expect(saved).toEqual([{ manager: "main", id: A, held: null }]);
	}, 15_000);

	test.each([
		["turn_end", { event: "turn_end", agent: MAIN, manager: "main" }, HOUR],
		["tool_call", { event: "tool_call", agent: MAIN, manager: "main" }, HOUR],
		["the timer", { sleep: 400 }, 50],
	] as const)("%s rewrites the file when the session's id or path changed with no event, and only then", async (_name, trigger, intervalMs) => {
		const moved = path.join(home, "moved", `2026-11-15T10-00-00-000Z_${B}.jsonl`);
		const { pid, snapshots, saved } = await run(
			{
				managers: { main: { id: A, file: transcript(A) } },
				steps: [
					{ event: "session_start", agent: MAIN, manager: "main" },
					trigger,
					{ set: "main", id: B, file: transcript(B) },
					trigger,
					{ set: "main", id: B, file: moved },
					trigger,
					trigger,
					{ set: "main", id: C, file: moved },
					trigger,
				],
			},
			{ intervalMs },
		);
		expect(snapshots.map((s) => s?.content)).toEqual([
			reportOf(pid, A, transcript(A)),
			reportOf(pid, A, transcript(A)),
			reportOf(pid, A, transcript(A)),
			reportOf(pid, B, transcript(B)),
			reportOf(pid, B, transcript(B)),
			reportOf(pid, B, moved),
			reportOf(pid, B, moved),
			reportOf(pid, B, moved),
			reportOf(pid, C, moved),
		]);
		expect(snapshots[1]?.ino).toBe(snapshots[0]?.ino);
		expect(snapshots[6]?.ino).toBe(snapshots[5]?.ino);
		expect(saved).toEqual([
			{ manager: "main", id: A, held: null },
			{ manager: "main", id: B, held: reportOf(pid, A, transcript(A)) },
			{ manager: "main", id: B, held: reportOf(pid, B, transcript(B)) },
			{ manager: "main", id: C, held: reportOf(pid, B, moved) },
		]);
	}, 15_000);

	test("a session with no transcript (--no-session) writes no session file", async () => {
		const { snapshots } = await run({ managers: { main: { id: A } }, steps: everyTrigger(MAIN, "main") });
		expect(snapshots).toEqual([null, null, null, null, null]);
	});
});
