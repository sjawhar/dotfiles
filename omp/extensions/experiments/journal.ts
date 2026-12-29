// What the experiments extension reads back of the session's `experiments` entries (index.ts), and
// what a compaction's resume record keeps of them (../session-reads.ts says how both work).
//
// Every arm comes from the root session id alone (gates.ts `resolve`, live.ts `assign`): no entry
// decides one. The entries are read only so that a resolution or a live record the session's
// latest entry already says is not appended again: the newest entry of the whole file, any writer's
// (pi-legion's trial and Legion's vendor base write the same `customType`), for the gates, and the
// newest whose `live.layer` is `run` or `request` for each layer. The reducer keeps just those, so
// a resumed session reads them from the record without its older entries; on an omp without
// reducers the same `stepJournal` runs over `getEntries()`.
import { ENTRY_TYPE, type ExperimentRecord } from "./gates";
import type { LiveRecord } from "./live";
import type { Reducer } from "../session-reads";

type Layer = LiveRecord["layer"];
/** A resolution as compared with the next one: the latest entry's `v`, `rootSessionId` and `features`. */
type Gates = Pick<ExperimentRecord, "v" | "rootSessionId" | "features">;
export type Journal = {
	/** The latest entry's gates, or null where the session has no entry or the latest holds no data. */
	gates: Gates | null;
	/** The `live` record of the latest entry of each layer. */
	live: Partial<Record<Layer, LiveRecord>>;
};

const LAYERS: readonly Layer[] = ["run", "request"];

export function stepJournal(state: Journal, entry: { type: string; customType?: unknown; data?: unknown }): void {
	if (entry.type !== "custom" || entry.customType !== ENTRY_TYPE) return;
	const data = entry.data as (ExperimentRecord & { live?: LiveRecord }) | undefined;
	state.gates = data ? { v: data.v, rootSessionId: data.rootSessionId, features: data.features } : null;
	const layer = data?.live?.layer;
	if (layer !== undefined && LAYERS.includes(layer)) state.live[layer] = data!.live;
}

export const journalReducer: Reducer<Journal, Journal> = {
	id: "experiments.journal",
	version: 1,
	// getEntries() order: every entry of the file, every branch's.
	scope: "file",
	retains: "the gates of the newest experiments entry and the live record of the newest entry of each layer",
	init: () => ({ gates: null, live: {} }),
	step: stepJournal,
	read: state => state,
	validate: (state: unknown): state is Journal =>
		typeof state === "object" && state !== null && "gates" in state && "live" in state &&
		typeof state.live === "object" && state.live !== null,
};

/** The journal folded from `entries` in file order: the reducer's answer on an omp without reducers. */
export function foldJournal(entries: ReadonlyArray<{ type: string; customType?: unknown; data?: unknown }>): Journal {
	const state = journalReducer.init();
	for (const entry of entries) stepJournal(state, entry);
	return state;
}

/**
 * The carry rule of `experiments` entries: the newest of the file for the gates, and the newest of
 * each live layer, as the reducer reads them. omp digests the key function's source text, so it
 * names no helper.
 */
export const JOURNAL_CARRY_RULE = {
	rule: "newest",
	key: (entry: { data?: unknown }): string[] => {
		const layer = (entry.data as { live?: { layer?: unknown } } | null | undefined)?.live?.layer;
		return layer === "run" || layer === "request" ? ["gates", `live:${layer}`] : ["gates"];
	},
};
