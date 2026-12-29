import { createHash } from "node:crypto";
import { readFileSync, statSync } from "node:fs";

export type LiveStatus = "applied" | "control" | "not_applicable" | "failed" | "excluded" | "inactive";
export type LiveExposure = { experiment: string; arm: string | null; status: LiveStatus; detail?: string; version?: string };
export type LiveRecord = {
	v: 2;
	layer: "run" | "request";
	configSha256: string | null;
	configError?: string;
	agent: string | null;
	model: string | null;
	experiments: LiveExposure[];
	promptSha256?: string;
};
export type LiveModel = { provider: string; id: string; api?: string; maxTokens?: number };
export type LiveRun = { rootId: string | undefined; agent: string | undefined; subagent: boolean; model: LiveModel | undefined; tools?: readonly string[]; now: number };
export type NamedTransform = {
	blocks(blocks: string[], model: LiveModel | undefined, run: LiveRun): string[] | undefined | Promise<string[] | undefined>;
	payload?(payload: unknown, model: LiveModel | undefined, run: LiveRun): unknown;
	version?(): string | undefined | Promise<string | undefined>;
};
export type PreparedRun = { blocks?: string[]; record: LiveRecord };
export type PreparedRequest = { payload?: unknown; record?: LiveRecord };
export type LiveExperiments = {
	prepare(blocks: string[], run: LiveRun): Promise<PreparedRun>;
	request(payload: unknown, run: LiveRun): Promise<PreparedRequest>;
};

const EXPERIMENT_NAME = /^[a-z0-9-]{1,48}$/;
const BUCKETS = 10_000;

type Arm = { name: string; cutoff: bigint };
type Passages = { kind: "passages"; passages: Record<string, string>[]; agents?: string[] };
type Experiment = {
	name: string;
	current: string;
	start: number;
	end: number;
	arms: Arm[];
	total: bigint;
	when?: { experiment: string; arm: string };
	change: Passages | { kind: "transform"; name: string };
};
type Config = { experiments: Experiment[]; default?: { transform: string } };
const DEFAULT = "default";

function fnv1a32(text: string): number {
	let hash = 0x811c9dc5;
	for (let i = 0; i < text.length; i++) hash = Math.imul(hash ^ text.charCodeAt(i), 0x01000193);
	return hash >>> 0;
}

const sha256 = (text: string) => createHash("sha256").update(text).digest("hex");

class ConfigError extends Error {}
function invalid(reason: string): never {
	throw new ConfigError(reason);
}

function parseDate(name: string, field: string, value: unknown): number {
	const time = typeof value === "string" && /^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$/.test(value) ? Date.parse(value) : NaN;
	if (!Number.isFinite(time) || new Date(time).toISOString().replace(".000Z", "Z") !== value) {
		invalid(`${name}: ${field} must be a UTC time in RFC 3339 with whole seconds, such as 2026-12-24T11:00:00Z`);
	}
	return time;
}

function parsePassages(name: string, config: Record<string, unknown>, arms: Arm[], current: string): Passages {
	if (!Array.isArray(config.passages) || config.passages.length === 0) invalid(`${name}: passages must be a non-empty list`);
	const passages = config.passages.map((passage: unknown, i: number) => {
		const texts = typeof passage === "object" && passage !== null && "texts" in passage ? passage.texts : undefined;
		if (typeof texts !== "object" || texts === null || Array.isArray(texts)) invalid(`${name}: passages[${i}].texts must map each arm to its text`);
		const byArm: Record<string, string> = {};
		for (const [arm, text] of Object.entries(texts)) {
			if (!arms.some(candidate => candidate.name === arm)) invalid(`${name}: passages[${i}].texts names ${arm}, which is not an arm`);
			if (typeof text !== "string") invalid(`${name}: passages[${i}].texts.${arm} must be a string`);
			byArm[arm] = text;
		}
		for (const arm of arms) if (!(arm.name in byArm)) invalid(`${name}: passages[${i}].texts has no text for arm ${arm.name}`);
		if (byArm[current] === "") invalid(`${name}: passages[${i}].texts.${current} must not be empty: it is the text in today's prompt`);
		return byArm;
	});
	const texts = passages.flatMap(byArm => Object.values(byArm).filter(text => text !== ""));
	for (const a of texts) for (const b of texts) if (a !== b && b.includes(a)) invalid(`${name}: one passage text contains another, so a match would be ambiguous`);
	if (config.agents === undefined) return { kind: "passages", passages };
	if (!Array.isArray(config.agents) || config.agents.length === 0 || !config.agents.every(agent => typeof agent === "string" && agent !== "")) {
		invalid(`${name}: agents must be a non-empty list of agent names`);
	}
	return { kind: "passages", passages, agents: config.agents };
}

function transformName(label: string, value: unknown, transforms: ReadonlySet<string>): string {
	if (typeof value !== "string" || !transforms.has(value)) invalid(`${label}: transform must be one of: ${[...transforms].join(", ") || "(none registered)"}`);
	return value;
}

function parseExperiment(value: unknown, earlier: Map<string, Experiment>, transforms: ReadonlySet<string>): Experiment {
	if (typeof value !== "object" || value === null || Array.isArray(value)) invalid("each experiment must be an object");
	const config = value as Record<string, unknown>;
	const name = config.name;
	if (typeof name !== "string" || !EXPERIMENT_NAME.test(name)) invalid("each experiment needs a name of 1–48 lowercase letters, digits or hyphens");
	if (earlier.has(name)) invalid(`${name}: the name is used twice`);
	if (name === DEFAULT) invalid(`${DEFAULT}: the name is kept for the default's record`);
	const start = parseDate(name, "startsAt", config.startsAt);
	const end = config.endsAt === undefined ? Infinity : parseDate(name, "endsAt", config.endsAt);
	if (end <= start) invalid(`${name}: endsAt must be after startsAt`);

	if (!Array.isArray(config.arms) || config.arms.length < 2) invalid(`${name}: needs at least two arms`);
	let total = 0n;
	const arms: Arm[] = config.arms.map((arm: { name?: unknown; weight?: unknown } | null, i: number) => {
		if (typeof arm?.name !== "string" || !EXPERIMENT_NAME.test(arm.name)) invalid(`${name}: arms[${i}].name must be 1–48 lowercase letters, digits or hyphens`);
		if (typeof arm.weight !== "number" || !Number.isSafeInteger(arm.weight) || arm.weight < 1) invalid(`${name}: arms[${i}].weight must be a positive safe integer`);
		total += BigInt(arm.weight);
		return { name: arm.name, cutoff: total * BigInt(BUCKETS) };
	});
	if (new Set(arms.map(arm => arm.name)).size !== arms.length) invalid(`${name}: arm names must be unique`);
	if (total > BigInt(Number.MAX_SAFE_INTEGER)) invalid(`${name}: weights must total at most ${Number.MAX_SAFE_INTEGER}`);
	const current = config.current;
	if (typeof current !== "string" || !arms.some(arm => arm.name === current)) invalid(`${name}: current must name the arm with today's text`);

	let when: Experiment["when"];
	if (config.when !== undefined) {
		const w = config.when as { experiment?: unknown; arm?: unknown } | null;
		const outer = typeof w?.experiment === "string" ? earlier.get(w.experiment) : undefined;
		if (!outer) invalid(`${name}: when.experiment must name an experiment declared before it`);
		const arm = w?.arm;
		if (typeof arm !== "string" || !outer.arms.some(candidate => candidate.name === arm)) invalid(`${name}: when.arm must name an arm of ${outer.name}`);
		when = { experiment: outer.name, arm };
	}

	const hasPassages = config.passages !== undefined;
	if (hasPassages === (config.transform !== undefined)) invalid(`${name}: give exactly one of passages and transform`);
	if (hasPassages) return { name, current, start, end, arms, total, when, change: parsePassages(name, config, arms, current) };
	return { name, current, start, end, arms, total, when, change: { kind: "transform", name: transformName(name, config.transform, transforms) } };
}

export function parseConfig(text: string, transforms: ReadonlySet<string> = new Set()): Config {
	let config: unknown;
	try {
		config = JSON.parse(text);
	} catch (error) {
		invalid(`not JSON: ${String(error)}`);
	}
	const list = typeof config === "object" && config !== null && "experiments" in config ? config.experiments : undefined;
	if (!Array.isArray(list)) invalid(`must be an object whose "experiments" is a list`);
	const experiments = new Map<string, Experiment>();
	for (const value of list) {
		const experiment = parseExperiment(value, experiments, transforms);
		experiments.set(experiment.name, experiment);
	}
	const fallback = typeof config === "object" && config !== null && "default" in config ? config.default : undefined;
	if (fallback === undefined) return { experiments: [...experiments.values()] };
	if (typeof fallback !== "object" || fallback === null || Array.isArray(fallback)) invalid(`${DEFAULT} must be an object naming a transform`);
	const transform = "transform" in fallback ? fallback.transform : undefined;
	return { experiments: [...experiments.values()], default: { transform: transformName(DEFAULT, transform, transforms) } };
}

export function assign(experiment: Pick<Experiment, "name" | "arms" | "total">, rootId: string): string {
	const scaled = BigInt(fnv1a32(String(fnv1a32(experiment.name + rootId))) % BUCKETS) * experiment.total;
	return experiment.arms.find(arm => scaled < arm.cutoff)!.name;
}

type Plan = { state: "not_applicable" | "failed"; detail: string } | { state: "ok"; texts: string[]; corrected: boolean };

function planPassages(change: Passages, target: string, texts: readonly string[], agent: string | undefined): Plan {
	const listed = change.agents !== undefined;
	if (listed && (agent === undefined || !change.agents!.includes(agent))) return { state: "not_applicable", detail: `agent ${agent ?? "unknown"}` };
	const found = change.passages.map(byArm => {
		const matches: { text: number; at: number; arm: string }[] = [];
		for (const [arm, text] of Object.entries(byArm)) {
			if (text === "") continue;
			texts.forEach((block, i) => {
				for (let at = block.indexOf(text); at !== -1; at = block.indexOf(text, at + text.length)) matches.push({ text: i, at, arm });
			});
		}
		return matches;
	});
	const counts = found.map(matches => matches.length);
	if (counts.every(count => count === 0)) return listed ? { state: "failed", detail: "no passage in the prompt" } : { state: "not_applicable", detail: "no passage in the prompt" };
	if (counts.some(count => count > 1)) return { state: "failed", detail: `passage counts ${counts.join(",")}, each must be 1` };
	const pending = found.some(matches => matches.length === 1 && matches[0].arm !== target);
	const missing = found.some((matches, i) => matches.length === 0 && (pending || change.passages[i][target] !== ""));
	if (missing) return { state: "failed", detail: `passage counts ${counts.join(",")}, each must be 1` };
	if (!pending) return { state: "ok", texts: [...texts], corrected: false };
	const next = [...texts];
	const edits = found.flatMap((matches, i) => matches.map(match => ({ ...match, from: change.passages[i][match.arm], to: change.passages[i][target] })));
	edits.sort((a, b) => b.text - a.text || b.at - a.at);
	for (const edit of edits) {
		if (edit.arm === target) continue;
		next[edit.text] = next[edit.text].slice(0, edit.at) + edit.to + next[edit.text].slice(edit.at + edit.from.length);
	}
	return { state: "ok", texts: next, corrected: true };
}

type Surface = { get(): string; set(text: string): void };

function textField(holder: Record<string, unknown>, key: string, out: Surface[]): void {
	if (typeof holder[key] === "string") out.push({ get: () => holder[key] as string, set: text => { holder[key] = text; } });
}

function contentSurfaces(content: unknown, holder: Record<string, unknown>, key: string, out: Surface[]): void {
	if (typeof content === "string") textField(holder, key, out);
	else if (Array.isArray(content)) for (const part of content) if (typeof part === "object" && part !== null) textField(part, "text", out);
}

function systemSurfaces(payload: unknown): Surface[] {
	const out: Surface[] = [];
	if (typeof payload !== "object" || payload === null) return out;
	const body = payload as Record<string, unknown>;
	contentSurfaces(body.system, body, "system", out);
	textField(body, "instructions", out);
	for (const key of ["input", "messages"]) {
		const items = body[key];
		if (!Array.isArray(items)) continue;
		for (const item of items) {
			if (typeof item !== "object" || item === null) continue;
			const role = (item as Record<string, unknown>).role;
			if (role === "system" || role === "developer") contentSurfaces((item as Record<string, unknown>).content, item as Record<string, unknown>, "content", out);
		}
	}
	for (const holder of [body, body.config]) {
		if (typeof holder !== "object" || holder === null) continue;
		const instruction = (holder as Record<string, unknown>).systemInstruction;
		if (typeof instruction === "object" && instruction !== null) contentSurfaces((instruction as Record<string, unknown>).parts, instruction as Record<string, unknown>, "parts", out);
	}
	return out;
}

type Stamp = { version?: string };

async function transformBlocks(named: NamedTransform, blocks: string[], run: LiveRun): Promise<{ failure: string } | { changed: string[] | undefined; stamp: Stamp }> {
	try {
		const changed = await named.blocks([...blocks], run.model, run);
		const version = await named.version?.();
		return { changed, stamp: version === undefined ? {} : { version } };
	} catch (failure) {
		return { failure: String(failure) };
	}
}

async function transformPayload(named: NamedTransform, payload: unknown, run: LiveRun): Promise<{ changed: unknown; stamp: Stamp } | undefined> {
	if (!named.payload) return undefined;
	const changed = await named.payload(structuredClone(payload), run.model, run);
	if (changed === undefined || Bun.deepEquals(changed, payload)) return undefined;
	const version = await named.version?.();
	return { changed, stamp: version === undefined ? {} : { version } };
}

export function liveExperiments(path: string, transforms: Readonly<Record<string, NamedTransform>> = {}): LiveExperiments {
	const names = new Set(Object.keys(transforms));
	type Loaded = Config & { sha: string | null; error?: string };
	let cached: (Loaded & { device: number; inode: number; size: number; modified: number; changed: number }) | undefined;

	function config(): Loaded {
		try {
			const info = statSync(path, { throwIfNoEntry: false });
			if (!info) {
				cached = undefined;
				return { sha: null, experiments: [] };
			}
			if (!cached || cached.device !== info.dev || cached.inode !== info.ino || cached.size !== info.size || cached.modified !== info.mtimeMs || cached.changed !== info.ctimeMs) {
				const text = readFileSync(path, "utf8");
				const file = { device: info.dev, inode: info.ino, size: info.size, modified: info.mtimeMs, changed: info.ctimeMs, sha: sha256(text) };
				try {
					cached = { ...file, ...parseConfig(text, names) };
				} catch (error) {
					if (!(error instanceof ConfigError)) throw error;
					cached = { ...file, experiments: [], error: error.message };
				}
			}
			return cached;
		} catch (error) {
			return { sha: null, experiments: [], error: `cannot read ${path}: ${String(error)}` };
		}
	}

	function decide(run: LiveRun, experiments: Experiment[]) {
		const arms = new Map<string, string>();
		return experiments.map(experiment => {
			if (!(experiment.start <= run.now && run.now < experiment.end)) {
				return { experiment, arm: null, target: experiment.current, status: "inactive" as const };
			}
			if (run.rootId === undefined) {
				return { experiment, arm: null, target: experiment.current, status: "excluded" as const, detail: "no root session id" };
			}
			const arm = assign(experiment, run.rootId);
			arms.set(experiment.name, arm);
			const outer = experiment.when && arms.get(experiment.when.experiment);
			if (experiment.when && outer !== undefined && outer !== experiment.when.arm) {
				return { experiment, arm, target: experiment.current, status: "excluded" as const, detail: `${experiment.when.experiment} arm ${outer}` };
			}
			return { experiment, arm, target: arm, status: undefined };
		});
	}

	function header(run: LiveRun, layer: LiveRecord["layer"], sha: string | null, error: string | undefined) {
		return {
			v: 2 as const, layer, configSha256: sha, ...(error ? { configError: error } : {}),
			agent: run.agent ?? null, model: run.model ? `${run.model.provider}/${run.model.id}` : null,
		};
	}

	async function prepare(base: string[], run: LiveRun): Promise<PreparedRun> {
		const { sha, experiments, default: fallback, error } = config();
		const exposures: LiveExposure[] = [];
		let blocks = base;
		let decided = false;
		for (const { experiment, arm, target, status, detail } of decide(run, experiments)) {
			const control = arm === experiment.current;
			if (experiment.change.kind === "passages") {
				const plan = planPassages(experiment.change, target, blocks, run.agent);
				if (plan.state === "ok" && plan.corrected) blocks = plan.texts;
				if (status !== undefined) exposures.push({ experiment: experiment.name, arm, status, ...(detail ? { detail } : {}) });
				else if (plan.state === "ok") exposures.push({ experiment: experiment.name, arm, status: control ? "control" : "applied" });
				else exposures.push({ experiment: experiment.name, arm, status: plan.state, detail: plan.detail });
				continue;
			}
			if (status !== undefined) {
				exposures.push({ experiment: experiment.name, arm, status, ...(detail ? { detail } : {}) });
				continue;
			}
			decided = true;
			const call = await transformBlocks(transforms[experiment.change.name], blocks, run);
			if ("failure" in call) {
				exposures.push({ experiment: experiment.name, arm, status: "failed", detail: call.failure });
				continue;
			}
			if (call.changed === undefined) {
				exposures.push({ experiment: experiment.name, arm, status: "not_applicable", detail: "the transform does not apply", ...call.stamp });
				continue;
			}
			if (!control) blocks = call.changed;
			exposures.push({ experiment: experiment.name, arm, status: control ? "control" : "applied", ...call.stamp });
		}
		if (fallback && !decided) {
			const call = await transformBlocks(transforms[fallback.transform], blocks, run);
			if ("failure" in call) {
				exposures.push({ experiment: DEFAULT, arm: null, status: "failed", detail: call.failure });
			} else if (call.changed === undefined) {
				exposures.push({ experiment: DEFAULT, arm: null, status: "not_applicable", detail: "the transform does not apply", ...call.stamp });
			} else {
				blocks = call.changed;
				exposures.push({ experiment: DEFAULT, arm: null, status: "applied", ...call.stamp });
			}
		}
		const record: LiveRecord = { ...header(run, "run", sha, error), experiments: exposures, promptSha256: sha256(JSON.stringify(blocks)) };
		return blocks === base ? { record } : { blocks, record };
	}

	async function request(payload: unknown, run: LiveRun): Promise<PreparedRequest> {
		const { sha, experiments, default: fallback, error } = config();
		if (error || (experiments.length === 0 && !fallback)) return {};
		let current = payload;
		const corrected: LiveExposure[] = [];
		let decided = false;
		for (const { experiment, arm, target, status, detail } of decide(run, experiments)) {
			const exposure: LiveExposure = { experiment: experiment.name, arm, status: status ?? (arm === experiment.current ? "control" : "applied"), ...(detail ? { detail } : {}) };
			try {
				if (experiment.change.kind === "transform") {
					if (status !== undefined) continue;
					decided = true;
					if (arm === experiment.current) continue;
					const call = await transformPayload(transforms[experiment.change.name], current, run);
					if (!call) continue;
					current = call.changed;
					Object.assign(exposure, call.stamp);
				} else {
					const plan = planPassages(experiment.change, target, systemSurfaces(current).map(surface => surface.get()), run.agent);
					if (plan.state !== "ok" || !plan.corrected) continue;
					const copy = structuredClone(current);
					const surfaces = systemSurfaces(copy);
					plan.texts.forEach((text, i) => surfaces[i].set(text));
					current = copy;
				}
			} catch {
				continue;
			}
			corrected.push(exposure);
		}
		if (fallback && !decided) {
			try {
				const call = await transformPayload(transforms[fallback.transform], current, run);
				if (call) {
					current = call.changed;
					corrected.push({ experiment: DEFAULT, arm: null, status: "applied", ...call.stamp });
				}
			} catch {
			}
		}
		if (corrected.length === 0) return {};
		return { payload: current, record: { ...header(run, "request", sha, error), experiments: corrected } };
	}

	return { prepare, request };
}
