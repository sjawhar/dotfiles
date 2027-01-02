import { mock } from "bun:test";
import { existsSync, readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import type { Interceptor, Rule } from "../experiments/bash-gate-core";

mock.module("@oh-my-pi/pi-utils", () => ({ logger: { debug() {}, warn() {}, error() {} }, parseFlag: (value: string) => ["1", "y", "yes", "true"].includes(value.toLowerCase()) }));

const MISE_TOML = join(import.meta.dir, "../../../mise.toml");
// mise.toml pins omp as one entry when Linux and macOS take one release, and as one row per OS when they differ.
const pin = /^"github:sjawhar\/oh-my-pi" = (?:\{ version = "(\d+\.\d+\.\d+)(?:-[^"]*)?"(?:, bump = false)? \}$|\[\{ version = "(\d+\.\d+\.\d+)(?:-[^"]*)?", os = \["linux"\])/m.exec(readFileSync(MISE_TOML, "utf8"));
if (!pin) throw new Error(`omp-interceptor: ${MISE_TOML} has no "github:sjawhar/oh-my-pi" pin for Linux (one entry, or a row with os = ["linux"])`);
export const OMP_VERSION = pin[1] ?? pin[2];

function locate(subpath: string): string {
	const specifier = `@oh-my-pi/pi-coding-agent@${OMP_VERSION}/${subpath}`;
	const found = Bun.spawnSync([process.execPath, "-e", `console.log(Bun.resolveSync(${JSON.stringify(specifier)}, process.cwd()))`], { cwd: import.meta.dir });
	if (found.exitCode !== 0) throw new Error(`omp-interceptor: Bun cannot resolve ${specifier}: ${found.stderr.toString()}`);
	return found.stdout.toString().trim();
}

function packageVersion(file: string): string {
	for (let dir = dirname(file); dir !== dirname(dir); dir = dirname(dir)) {
		const manifest = join(dir, "package.json");
		if (existsSync(manifest)) return JSON.parse(readFileSync(manifest, "utf8")).version;
	}
	throw new Error(`omp-interceptor: no package.json holds ${file}`);
}

const interceptorPath = locate("tools/bash-interceptor");
const interceptor = await import(interceptorPath);
const tokenize = await import(locate("tools/shell-tokenize"));
const execSettings = await import(locate("exec/settings"));

export const LOADED_OMP_VERSION = packageVersion(interceptorPath);
export const ompModules = { interceptor, tokenize, execSettings };
export const OMP: Interceptor = { check: interceptor.checkBashInterception, segments: tokenize.extractFlatShellCommandSegments, leadingCd: tokenize.extractLeadingCdTarget };
export const DEFAULT_RULES: Rule[] = execSettings.DEFAULT_BASH_INTERCEPTOR_RULES;
