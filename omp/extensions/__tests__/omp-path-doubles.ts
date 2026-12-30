import { mock } from "bun:test";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { fileURLToPath } from "node:url";

const SCHEMES: Record<string, true> = { xd: true, local: true, agent: true, artifact: true, conflict: true, proc: true };
const URL_FORM = /^([a-z][a-z0-9+.-]*):\/\//i;

export function unwrapHashlineHeaderPath(target: string): string {
	const trimmed = target.trimEnd();
	if (trimmed.length < 2 || trimmed[0] !== "[" || trimmed[trimmed.length - 1] !== "]") return target;
	const inner = trimmed.slice(1, -1);
	const tag = /#[0-9A-Fa-f]{4}$/.exec(inner);
	const pathPart = tag ? inner.slice(0, tag.index) : inner;
	if (pathPart.length === 0 || (!tag && pathPart.includes("#"))) return target;
	return pathPart;
}

const router = {
	normalize: (input: string) => input,
	canHandle: (input: string) => SCHEMES[URL_FORM.exec(input)?.[1]?.toLowerCase() ?? ""] === true,
	peelWriteSelector: (input: string) => (router.canHandle(input) ? input.replace(/:(raw|conflicts)$/, "") : input),
};

export function resolveToCwd(filePath: string, cwd: string): string {
	let value = /^:(?=[/~]|\.\.?\/)/.test(filePath) ? filePath.slice(1) : filePath;
	if (/^@(?=\/|~$|~\/)/.test(value)) value = value.slice(1);
	value = value.replace(/[\u00a0\u2000-\u200a\u202f\u205f\u3000]/g, " ");
	if (value.toLowerCase().startsWith("file://")) value = fileURLToPath(value);
	if (value === "~") value = os.homedir();
	else if (value.startsWith("~/")) value = path.join(os.homedir(), value.slice(2));
	if (/^\/+$/.test(value)) return cwd;
	return path.resolve(cwd, value);
}

export const pathHooks: { expansion?: Promise<unknown> } = {};

async function expandDelimitedPathEntries(entries: readonly string[], cwd: string): Promise<string[]> {
	await pathHooks.expansion;
	return entries.flatMap(entry => {
		const trimmed = entry.trim();
		if (!trimmed.includes(",") || fs.existsSync(path.resolve(cwd, trimmed))) return [trimmed];
		return trimmed.split(",").map(part => part.trim()).filter(Boolean);
	});
}

mock.module("@oh-my-pi/pi-coding-agent/tools/hashline-header-path", () => ({ unwrapHashlineHeaderPath }));
mock.module("@oh-my-pi/pi-coding-agent/internal-urls/router", () => ({ InternalUrlRouter: { instance: () => router } }));
mock.module("@oh-my-pi/pi-coding-agent/tools/conflict-detect", () => ({
	recoverConflictUriPrefix: (raw: string) => ({ path: /^(.+):(conflict:\/\/.+)$/.exec(raw)?.[2] ?? raw }),
}));
mock.module("@oh-my-pi/pi-coding-agent/tools/path-utils", () => ({ resolveToCwd, expandDelimitedPathEntries }));
