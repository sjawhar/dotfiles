import { readFileSync, statSync } from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";

export type LiveAssignment = { experiment: string; issueKey: string | null; arm: string; text: string; claimUnknown?: true };
export type StaleWindow = { startedAt: string; endedAt: string | null; requests: number };
export type LiveRequestIntent = Omit<LiveAssignment, "text"> & {
	surface: "system_prompt"; intendedArm: string; intendedText: string; intendedClaimActive: boolean; stale?: StaleWindow;
};
export type LiveResolver = {
	resolve(root: string | undefined, previousIssueKey?: string | null): Promise<LiveAssignment>;
	systemPrompt(base: string[], assignment: LiveAssignment): string[];
};
export type ReadIssueClaim = (issue: string) => Promise<{ holder: string | null; createdAt: number } | undefined>;

const EXPERIMENT_NAME = /^[a-z0-9-]{1,32}$/;
const ISSUE_KEY = /^[A-Z][A-Z0-9]{1,9}-[1-9][0-9]*$/;
const SESSION_SEGMENT = /^[A-Za-z0-9._-]{1,128}$/;
const BUCKETS = 10_000;
const CLAIM_MARKER = "Live instruction trial claim is active.";

function fnv1a32(text: string): number {
	let hash = 0x811c9dc5;
	for (let i = 0; i < text.length; i++) hash = Math.imul(hash ^ text.charCodeAt(i), 0x01000193);
	return hash >>> 0;
}

function invalidConfig(reason: string): never {
	throw new Error(`experiments: OMP_LIVE_EXPERIMENT ${reason}`);
}

function parsePhaseDate(field: "startsAt" | "endsAt", value: unknown): number {
	const timestamp = typeof value === "string" && /^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$/.test(value) ? Date.parse(value) : NaN;
	if (!Number.isFinite(timestamp) || new Date(timestamp).toISOString().replace(".000Z", "Z") !== value) {
		invalidConfig(`requires ${field} in UTC RFC3339 with whole seconds`);
	}
	return timestamp;
}

function parsePhase(value: unknown): Phase {
	if (typeof value !== "object" || value === null || Array.isArray(value)) invalidConfig("requires each phase to be an object");
	const config = value as Record<string, unknown>;
	if (typeof config.name !== "string" || !EXPERIMENT_NAME.test(config.name)) {
		invalidConfig("requires a name of 1–32 lowercase letters, digits, or hyphens");
	}
	if (!Array.isArray(config.arms) || config.arms.length < 2) invalidConfig("requires at least two arms");
	const start = parsePhaseDate("startsAt", config.startsAt);
	const end = config.endsAt === undefined ? Infinity : parsePhaseDate("endsAt", config.endsAt);
	if (end <= start) invalidConfig("endsAt must be after startsAt");

	let total = 0n;
	const names = new Set<string>();
	const arms = config.arms.map((arm: { name?: unknown; weight?: unknown; text?: unknown } | null, i: number) => {
		if (typeof arm?.name !== "string" || !EXPERIMENT_NAME.test(arm.name) || names.has(arm.name)) {
			invalidConfig(`arms[${i}].name must be a unique name of 1–32 lowercase letters, digits, or hyphens`);
		}
		if (typeof arm.weight !== "number" || !Number.isSafeInteger(arm.weight) || arm.weight < 1) {
			invalidConfig(`arms[${i}].weight must be a positive safe integer`);
		}
		if (typeof arm.text !== "string") invalidConfig(`arms[${i}].text must be a string`);
		names.add(arm.name);
		total += BigInt(arm.weight);
		return { name: arm.name, text: arm.text, cutoff: total * BigInt(BUCKETS) };
	});
	if (total > BigInt(Number.MAX_SAFE_INTEGER)) invalidConfig("requires weights totaling at most 9007199254740991");
	const current = arms.find(arm => arm.name === config.current);
	if (!current) invalidConfig("requires current to name the baseline arm");
	return { name: config.name, current, start, end, arms, total };
}

type PhaseArm = { name: string; text: string; cutoff: bigint };
type Phase = {
	name: string;
	current: PhaseArm;
	start: number;
	end: number;
	arms: PhaseArm[];
	total: bigint;
};

function parseExperiment(setting: string): Phase[] {
	let config: unknown;
	try {
		config = JSON.parse(setting);
	} catch {
		invalidConfig("must be JSON");
	}
	const phases: Phase[] = [];
	for (const declaration of Array.isArray(config) ? config : [config]) {
		const phase = parsePhase(declaration);
		const previous = phases.at(-1);
		if (previous && phase.start < previous.end) invalidConfig("requires phases in chronological order without overlap");
		phases.push(phase);
	}
	if (phases.length === 0) invalidConfig("requires at least one phase");
	return phases;
}

type ClaimOutcome = {
	tool?: string;
	error?: string;
	details?: { issue?: string; claim?: { actor?: { kind?: string; id?: string }; at?: string } | null };
};

function claimCandidates(results: string, root: string, previous: string | null): string[] {
	const held = new Set<string>();
	// Missing history does not release a previously confirmed claim.
	if (previous !== null) held.add(previous);
	for (let start = 0, end = results.indexOf("\n"); end !== -1; start = end + 1, end = results.indexOf("\n", start)) {
		const line = results.slice(start, end);
		if (!line.includes('"dispatch_claim"')) continue;
		let outcome: ClaimOutcome | null;
		try {
			outcome = JSON.parse(line);
		} catch {
			// CLI writers can interleave; a damaged line carries no confirmation.
			continue;
		}
		const details = outcome?.tool === "dispatch_claim" && outcome.error === undefined ? outcome.details : undefined;
		if (typeof details?.issue !== "string" || !ISSUE_KEY.test(details.issue)) continue;
		const issue = details.issue;
		const claim = details.claim;
		if (claim === null) held.delete(issue);
		else if (typeof claim?.at === "string" && claim.actor?.kind === "session" && claim.actor.id === root) held.add(issue);
	}
	return [...held];
}

type LedgerRead = { path: string; device: number; inode: number; size: number; modified: number; issues: string[] };

export function configureLiveExperiment(setting: string | undefined, warn: (message: string) => void, readIssueClaim: ReadIssueClaim): LiveResolver | undefined {
	if (!setting) return undefined;
	const phases = parseExperiment(setting);
	let ledger: LedgerRead | undefined;
	let cached: { phase: Phase; exposure: LiveAssignment } | undefined;
	const texts = [...new Set(phases.flatMap(phase => phase.arms.map(arm => arm.text).filter(Boolean)))];
	texts.sort((a, b) => b.length - a.length);
	const passage = texts.length > 0
		? new RegExp(texts.map(text => text.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")).join("|"), "g")
		: undefined;

	function readCandidates(root: string, previous: string | null): string[] {
		if (!SESSION_SEGMENT.test(root) || root === "." || root === "..") return [];
		const state = process.env.DISPATCH_STATE_DIR || join(process.env.XDG_STATE_HOME || join(homedir(), ".local", "state"), "dispatch");
		const path = join(state, "sessions", root, "results.jsonl");
		try {
			const info = statSync(path, { throwIfNoEntry: false });
			if (info) {
				if (ledger?.path === path && ledger.device === info.dev && ledger.inode === info.ino
					&& ledger.size === info.size && ledger.modified === info.mtimeMs) return ledger.issues;
				const issues = claimCandidates(readFileSync(path, "utf8"), root, previous);
				ledger = { path, device: info.dev, inode: info.ino, size: info.size, modified: info.mtimeMs, issues };
				return issues;
			}
		} catch (error) {
			if ((error as NodeJS.ErrnoException).code !== "ENOENT") warn(`experiments: could not read the Dispatch claim ledger: ${String(error)}`);
		}
		return ledger?.path === path ? ledger.issues : previous ? [previous] : [];
	}

	async function resolve(root: string | undefined, previousIssueKey: string | null = null): Promise<LiveAssignment> {
		const candidates = root === undefined ? [] : readCandidates(root, previousIssueKey);
		// The CLI journal discovers candidates, but a takeover need not appear in that journal.
		const claims = await Promise.all(candidates.map(readIssueClaim));
		const unknown = claims.some(claim => claim === undefined);
		let held = -1;
		if (!unknown) {
			for (let i = 0; i < claims.length; i++) {
				if (claims[i]?.holder !== root) continue;
				if (held !== -1) {
					held = -1;
					break;
				}
				held = i;
			}
		}
		const createdAt = claims[held]?.createdAt;
		const when = createdAt ?? Date.now();
		const phase = phases.findLast(candidate => candidate.start <= when) ?? phases[0]!;
		const { name, current, start, end, arms, total } = phase;
		const issueKey = createdAt !== undefined && createdAt >= start && createdAt < end ? candidates[held]! : null;
		if (cached?.phase === phase && cached.exposure.issueKey === issueKey && Boolean(cached.exposure.claimUnknown) === unknown) {
			return cached.exposure;
		}
		let arm = current;
		if (issueKey !== null) {
			// GrowthBook v2 hashes the unsigned inner hash's decimal digits, then scales against relative weights.
			const bucket = BigInt(fnv1a32(String(fnv1a32(name + issueKey))) % BUCKETS) * total;
			arm = arms.find(candidate => bucket < candidate.cutoff)!;
		}
		const exposure: LiveAssignment = { experiment: name, issueKey, arm: arm.name, text: arm.text, ...(unknown ? { claimUnknown: true } : {}) };
		cached = { phase, exposure };
		return exposure;
	}

	function systemPrompt(base: string[], { issueKey, text }: LiveAssignment): string[] {
		let replaced = false;
		const result: string[] = [];
		for (const block of base) {
			if (block === CLAIM_MARKER) continue;
			const rendered = passage ? block.replace(passage, () => {
				if (replaced) return "";
				replaced = true;
				return text;
			}) : block;
			if (rendered !== "" || block === "") result.push(rendered);
		}
		if (!replaced && text !== "") result.push(text);
		if (issueKey !== null) result.push(CLAIM_MARKER);
		return result;
	}

	return { resolve, systemPrompt };
}

export function requestIntent(assignment: LiveAssignment, prepared: LiveAssignment, previous?: LiveRequestIntent): LiveRequestIntent {
	const { text, ...assigned } = assignment;
	const intendedClaimActive = prepared.issueKey !== null;
	let stale = previous?.stale;
	if (prepared.text !== text || intendedClaimActive !== (assignment.issueKey !== null)) {
		stale = stale?.endedAt === null
			? { ...stale, requests: stale.requests + 1 }
			: { startedAt: new Date().toISOString(), endedAt: null, requests: 1 };
	} else if (stale?.endedAt === null) {
		stale = { ...stale, endedAt: new Date().toISOString() };
	} else if (previous?.issueKey !== assignment.issueKey || previous?.experiment !== assignment.experiment || previous?.arm !== assignment.arm) {
		stale = undefined;
	}
	return {
		...assigned, surface: "system_prompt", intendedArm: prepared.arm, intendedText: prepared.text, intendedClaimActive,
		...(stale ? { stale } : {}),
	};
}
