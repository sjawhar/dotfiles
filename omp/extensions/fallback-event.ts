// Tells omp's own fallback of a session's model apart from an advisor's, for the extensions that
// act on `retry_fallback_applied` (refusal-cooldown.ts).
//
// omp emits that event from two places (omp 18.13.3): its turn recovery, when it moves the
// session's own model down `retry.fallbackChains`, and its advisor runtime, when an advisor's own
// model fails over. The payloads look the same, and an advisor's step leaves the session's model
// alone. Before emitting the first kind, omp appends a `model_change` entry naming the new model
// with role `fallback` and `resolvedModelIsFallback: true` (turn-recovery.ts,
// applyRetryFallbackCandidate and the Fireworks Fast degrade); the advisor path appends nothing,
// and omp's own restore appends role `fallback` with `resolvedModelIsFallback: false`. So an event
// is the session's own when the newest `model_change` on the branch is such an entry, names the
// event's target, has not been claimed by an earlier event, and follows a `model_change` naming the
// event's `from` (every model switch appends one; the session's first may predate the branch). The
// last two close two holes: an advisor event that follows a session fallback onto the same model
// finds the entry claimed, and one that lands between omp appending the entry and emitting the
// session's event (an awaited prompt rebuild sits between them) names the wrong `from`.
//
// The branch is read through the session reducer `modelChanges`, which keeps the two newest
// `model_change` entries and the effort before the newest, so a session resumed from its newest
// compaction's record need not load the entries before it; on an omp without reducers the same
// step runs over `getBranch()` (session-reads.ts).
import { type Reducer, type ReducerManager, readReducer } from "./session-reads";

type Model = { provider: string; id: string };
type BranchEntry = {
	type: string;
	id: string;
	model?: string;
	role?: string;
	resolvedModelIsFallback?: boolean;
	thinkingLevel?: string | null;
	configured?: string | null;
};
export type FallbackCtx = {
	agent: { id: string };
	models: { resolve(spec: string): Model | undefined };
	sessionManager: ReducerManager & { getBranch(): ReadonlyArray<BranchEntry> };
};

/** The session's own fallback: its `model_change` entry, and the entry before it on the branch. */
export interface OwnFallback {
	entryId: string;
	/** The `model_change` before this fallback's, when the branch holds one. */
	previousEntryId: string | undefined;
	/** Whether the effort configured before this fallback was `auto` (newest `thinking_level_change`). */
	autoEffort: boolean;
}

type Effort = { thinkingLevel?: string | null; configured?: string | null };
/** The branch's newest `model_change`, the one before it, and the newest effort set before the newest. */
type ModelChanges = {
	last?: { id: string; model?: string; role?: string; resolvedModelIsFallback?: boolean };
	before?: { id: string; model?: string };
	effort?: Effort;
	effortBeforeLast?: Effort;
};

export const modelChanges: Reducer<ModelChanges, ModelChanges> = {
	id: "fallback-event.model-changes",
	version: 1,
	scope: "path",
	retains: "the two newest model_change entries on the branch and the newest thinking_level_change before the newest",
	init: () => ({}),
	step: (state, raw) => {
		const entry = raw as BranchEntry;
		if (entry.type === "thinking_level_change") {
			state.effort = { thinkingLevel: entry.thinkingLevel, configured: entry.configured };
		} else if (entry.type === "model_change") {
			state.before = state.last && { id: state.last.id, model: state.last.model };
			state.last = { id: entry.id, model: entry.model, role: entry.role, resolvedModelIsFallback: entry.resolvedModelIsFallback };
			state.effortBeforeLast = state.effort;
		}
	},
	read: state => state,
	validate: (state: unknown): state is ModelChanges => typeof state === "object" && state !== null && !Array.isArray(state),
};

function readModelChanges(ctx: FallbackCtx): ModelChanges {
	return readReducer(ctx.sessionManager, modelChanges, undefined, () => {
		const state = modelChanges.init();
		for (const entry of ctx.sessionManager.getBranch()) modelChanges.step(state, entry, { onPath: true });
		return state;
	});
}

/** The newest `model_change` on the branch, the one a later model switch would supersede. */
export function newestModelChangeId(ctx: FallbackCtx): string | undefined {
	return readModelChanges(ctx).last?.id;
}

/**
 * Returns a claim check for one extension instance: `own(event, ctx)` gives the fallback once per
 * session fallback, and undefined for an advisor's fallback, a repeat, or an event with no entry.
 */
export function ownFallbackClaims(): (event: { from: string; to: string }, ctx: FallbackCtx) => OwnFallback | undefined {
	const claimed = new Set<string>();
	const same = (a: Model | undefined, b: Model | undefined) => !!a && !!b && a.provider === b.provider && a.id === b.id;
	return (event, ctx) => {
		const { last: entry, before, effortBeforeLast: effort } = readModelChanges(ctx);
		if (!entry?.model || entry.role !== "fallback" || entry.resolvedModelIsFallback !== true) return undefined;
		const key = `${ctx.agent.id}:${entry.id}`;
		if (claimed.has(key)) return undefined;
		if (!same(ctx.models.resolve(event.to), ctx.models.resolve(entry.model))) return undefined;
		const beforeModel = before?.model ? ctx.models.resolve(before.model) : undefined;
		const fromModel = ctx.models.resolve(event.from);
		// Lenient when either side does not resolve: a missed fallback costs more than this rare race.
		if (beforeModel && fromModel && !same(beforeModel, fromModel)) return undefined;
		claimed.add(key);
		return {
			entryId: entry.id,
			previousEntryId: before?.id,
			// Every session not on `auto` records its effort at creation; none recorded means `auto`.
			autoEffort: !effort || effort.configured === "auto" || effort.thinkingLevel === "auto",
		};
	};
}
