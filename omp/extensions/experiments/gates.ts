import { createHash } from "node:crypto";

export const FEATURES = ["judge_log", "bash_gate_leading"] as const;
export type Feature = (typeof FEATURES)[number];
export const GATES = ["on", "off", "random"] as const;
export type Gate = (typeof GATES)[number];
export type Gates = Record<Feature, Gate>;
export type Resolution = { gate: Gate; draw: "on" | "off"; on: boolean };
export type ExperimentRecord = { v: 1; rootSessionId: string; features: Record<Feature, Resolution> };

export const ENTRY_TYPE = "experiments";
const ENV_PREFIX = "OMP_EXPERIMENT_";
const UUID = "[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}";
const ROOT_IN_PATH = new RegExp(`Z_(${UUID})`);
const BARE_ID = new RegExp(`^${UUID}$`);

const isFeature = (name: string): name is Feature => (FEATURES as readonly string[]).includes(name);
const isGate = (value: unknown): value is Gate => typeof value === "string" && (GATES as readonly string[]).includes(value);

export const envName = (feature: Feature) => `${ENV_PREFIX}${feature.toUpperCase()}`;

export function resolveGates(file: unknown, env: Record<string, string | undefined>): Gates {
	if (typeof file !== "object" || file === null || Array.isArray(file)) {
		throw new Error(`experiments: gates.json must map each feature (${FEATURES.join(", ")}) to on, off or random`);
	}
	const gates = {} as Gates;
	for (const [name, value] of Object.entries(file)) {
		if (!isFeature(name)) throw new Error(`experiments: gates.json names unknown feature "${name}" (features: ${FEATURES.join(", ")})`);
		if (!isGate(value)) throw new Error(`experiments: gates.json gives feature "${name}" the gate ${JSON.stringify(value)}; a gate is on, off or random`);
		gates[name] = value;
	}
	for (const feature of FEATURES) {
		if (!Object.hasOwn(gates, feature)) throw new Error(`experiments: gates.json has no gate for feature "${feature}"`);
	}
	for (const [name, value] of Object.entries(env)) {
		if (!name.startsWith(ENV_PREFIX) || value === undefined) continue;
		const feature = name.slice(ENV_PREFIX.length).toLowerCase();
		if (!isFeature(feature) || envName(feature) !== name) {
			throw new Error(`experiments: ${name} names no feature (variables: ${FEATURES.map(envName).join(", ")})`);
		}
		if (!isGate(value)) throw new Error(`experiments: ${name} must be on, off or random, got ${JSON.stringify(value)}`);
		gates[feature] = value;
	}
	return gates;
}

export function rootIdFromPath(sessionPath: string | undefined): string | undefined {
	if (!sessionPath) return undefined;
	if (BARE_ID.test(sessionPath)) return sessionPath;
	return ROOT_IN_PATH.exec(sessionPath)?.[1];
}

export const rootSessionId = (sessionFile: string | undefined, sessionId: string) => rootIdFromPath(sessionFile) ?? sessionId;

export function draw(rootId: string, feature: Feature): boolean {
	return (createHash("sha256").update(`${rootId}\0${feature}`).digest()[0] & 1) === 1;
}

export function resolve(gates: Gates, rootId: string): ExperimentRecord {
	const features = {} as Record<Feature, Resolution>;
	for (const feature of FEATURES) {
		const drawn = draw(rootId, feature);
		const gate = gates[feature];
		features[feature] = { gate, draw: drawn ? "on" : "off", on: gate === "on" || (gate === "random" && drawn) };
	}
	return { v: 1, rootSessionId: rootId, features };
}
