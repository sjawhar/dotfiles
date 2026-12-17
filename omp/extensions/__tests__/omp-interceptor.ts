// omp's own interceptor modules for the bash gate's tests: its rules (exec/settings), its
// checkBashInterception and its shell segment parser. Inside omp the extension imports them from
// omp's bundled copy; `bun test` resolves no @oh-my-pi package, so this asks Bun, outside the test
// runner, where it resolves @oh-my-pi/pi-coding-agent from this directory (its install cache), and
// imports those files by path. The rules module's settings registry imports @oh-my-pi/pi-utils,
// whose native addon does not load outside omp; it only logs there, so a stub stands in for it.
//
// The package is the npm release of the upstream version the dev box's omp builds on, the version
// part of mise.toml's `github:sjawhar/oh-my-pi` pin (18.18.6 of `18.18.6-sami.<stamp>`), so the tests
// check the rules and parser sessions run. Without a version Bun installs npm's latest, and from
// 19.4.10 (can1357/oh-my-pi c1bd7059: `&` jobs get job IDs) omp's defaults no longer refuse `nohup`
// or a trailing `&`, which the omp on the dev box still does.
import { mock } from "bun:test";
import { existsSync, readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import type { Interceptor, Rule } from "../experiments/bash-gate-core";

mock.module("@oh-my-pi/pi-utils", () => ({ logger: { debug() {}, warn() {}, error() {} }, parseFlag: (value: string) => ["1", "y", "yes", "true"].includes(value.toLowerCase()) }));

const MISE_TOML = join(import.meta.dir, "../../../mise.toml");
const pin = /^"github:sjawhar\/oh-my-pi" = "(\d+\.\d+\.\d+)(?:-[^"]*)?"/m.exec(readFileSync(MISE_TOML, "utf8"));
if (!pin) throw new Error(`omp-interceptor: ${MISE_TOML} has no "github:sjawhar/oh-my-pi" pin`);
/** The upstream omp version the dev box's omp pin builds on. */
export const OMP_VERSION = pin[1];

function locate(subpath: string): string {
	const specifier = `@oh-my-pi/pi-coding-agent@${OMP_VERSION}/${subpath}`;
	const found = Bun.spawnSync([process.execPath, "-e", `console.log(Bun.resolveSync(${JSON.stringify(specifier)}, process.cwd()))`], { cwd: import.meta.dir });
	if (found.exitCode !== 0) throw new Error(`omp-interceptor: Bun cannot resolve ${specifier}: ${found.stderr.toString()}`);
	return found.stdout.toString().trim();
}

/** The version in the package.json of the package that holds `file`. */
function packageVersion(file: string): string {
	for (let dir = dirname(file); dir !== dirname(dir); dir = dirname(dir)) {
		const manifest = join(dir, "package.json");
		if (existsSync(manifest)) return JSON.parse(readFileSync(manifest, "utf8")).version;
	}
	throw new Error(`omp-interceptor: no package.json holds ${file}`);
}

// Imported by the path `locate` found, which is known only at run time.
const interceptorPath = locate("tools/bash-interceptor");
const interceptor = await import(interceptorPath);
const tokenize = await import(locate("tools/shell-tokenize"));
const execSettings = await import(locate("exec/settings"));

/** The version of the omp package the modules below came from. */
export const LOADED_OMP_VERSION = packageVersion(interceptorPath);
export const ompModules = { interceptor, tokenize, execSettings };
export const OMP: Interceptor = { check: interceptor.checkBashInterception, segments: tokenize.extractFlatShellCommandSegments, leadingCd: tokenize.extractLeadingCdTarget };
export const DEFAULT_RULES: Rule[] = execSettings.DEFAULT_BASH_INTERCEPTOR_RULES;
