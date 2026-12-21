import { readFileSync, statSync } from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";

export type LiveExposure = { experiment: string; issueKey: string | null; arm: string; text: string };
export type LiveResolver = (root: string | undefined, previous?: LiveExposure) => LiveExposure;

const EXPERIMENT_NAME = /^[a-z0-9-]{1,32}$/;
const ISSUE_KEY = /^[A-Z][A-Z0-9]{1,9}-[1-9][0-9]*$/;
const SESSION_SEGMENT = /^[A-Za-z0-9._-]{1,128}$/;
const BUCKETS = 10_000;

function fnv1a32(text: string): number {
	let hash = 0x811c9dc5;
	for (let i = 0; i < text.length; i++) hash = Math.imul(hash ^ text.charCodeAt(i), 0x01000193);
	return hash >>> 0;
}

function invalidConfig(reason: string): never {
	throw new Error(`experiments: OMP_LIVE_EXPERIMENT ${reason}`);
}

function parseExperiment(setting: string) {
	let config: { name?: unknown; current?: unknown; arms?: unknown } | null;
	try {
		config = JSON.parse(setting);
	} catch {
		invalidConfig("must be JSON");
	}
	if (typeof config?.name !== "string" || !EXPERIMENT_NAME.test(config.name)) {
		invalidConfig("requires a name of 1–32 lowercase letters, digits, or hyphens");
	}
	if (!Array.isArray(config.arms) || config.arms.length < 2) invalidConfig("requires at least two arms");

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
	if (!current) invalidConfig("requires current to name the arm whose text unclaimed sessions receive");
	return { name: config.name, current, arms, total };
}

type ClaimOutcome = {
	tool?: string;
	error?: string;
	details?: { issue?: string; claim?: { actor?: { kind?: string; id?: string }; at?: string } | null };
};

function onlyHeldIssue(results: string, root: string, previous: string | null): string | null {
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
	return held.size === 1 ? held.values().next().value ?? null : null;
}

type LedgerRead = { path: string; device: number; inode: number; size: number; modified: number; issue: string | null };

export function configureLiveExperiment(setting: string | undefined, warn: (message: string) => void): LiveResolver | undefined {
	if (!setting) return undefined;
	const { name, current, arms, total } = parseExperiment(setting);
	let ledger: LedgerRead | undefined;
	let exposure: LiveExposure | undefined;

	function readClaim(root: string, previous: string | null): string | null {
		if (!SESSION_SEGMENT.test(root) || root === "." || root === "..") return null;
		const state = process.env.DISPATCH_STATE_DIR || join(process.env.XDG_STATE_HOME || join(homedir(), ".local", "state"), "dispatch");
		const path = join(state, "sessions", root, "results.jsonl");
		try {
			const info = statSync(path, { throwIfNoEntry: false });
			if (info) {
				if (ledger?.path === path && ledger.device === info.dev && ledger.inode === info.ino
					&& ledger.size === info.size && ledger.modified === info.mtimeMs) return ledger.issue;
				const issue = onlyHeldIssue(readFileSync(path, "utf8"), root, previous);
				ledger = { path, device: info.dev, inode: info.ino, size: info.size, modified: info.mtimeMs, issue };
				return issue;
			}
		} catch (error) {
			if ((error as NodeJS.ErrnoException).code !== "ENOENT") warn(`experiments: could not read the Dispatch claim ledger: ${String(error)}`);
		}
		return ledger?.path === path ? ledger.issue : previous;
	}

	return (root, previous) => {
		const issueKey = root === undefined ? null : readClaim(root, previous?.experiment === name ? previous.issueKey : null);
		if (exposure?.issueKey === issueKey) return exposure;
		let arm = current;
		if (issueKey !== null) {
			// GrowthBook v2 hashes the unsigned inner hash's decimal digits, then scales against relative weights.
			const bucket = BigInt(fnv1a32(String(fnv1a32(name + issueKey))) % BUCKETS) * total;
			arm = arms.find(candidate => bucket < candidate.cutoff)!;
		}
		exposure = { experiment: name, issueKey, arm: arm.name, text: arm.text };
		return exposure;
	};
}
