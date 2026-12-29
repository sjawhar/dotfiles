// A fake of omp's session manager for a session resumed from a compaction's resume record: what
// the extensions' session reducers (../session-reads.ts) read there. Up to `cut`, a reducer's state
// is folded and stored as the record stores it, as JSON; a read checks the stored state with the
// reducer's `validate` and steps it over the entries from the cut on, which the manager holds.
// `getEntries()` and `getBranch()` throw omp's fence until `loadHistory()` loads every entry, and
// with `fenceReads` so does a reducer read (a record built under other rules or a later clock).
// The session is one branch, so the file's entries and the branch are the same list.
import type { Reducer } from "../session-reads";

type Entry = { type: string; [field: string]: unknown };

export class SessionHistoryNotLoadedError extends Error {
	override name = "SessionHistoryNotLoadedError";
}

export type Resumed = {
	/** The reasons `loadHistory` was called with, in order. */
	readonly loads: string[];
	readonly manager: {
		readReducer: (reducer: never, query?: never) => unknown;
		loadHistory: (reason?: string) => Promise<void>;
		getEntries: () => Entry[];
		getBranch: () => Entry[];
	};
};

/** A manager over `entries()` (read at each call, so appends count) resumed at `cut`. */
export function resumed(entries: () => Entry[], cut: number, options: { fenceReads?: boolean } = {}): Resumed {
	const loads: string[] = [];
	let loaded = false;
	const fenced = (read: string) => {
		if (!loaded) throw new SessionHistoryNotLoadedError(`${read} before the cut on a partial open`);
		return entries();
	};
	const fold = <State>(reducer: Reducer<State, unknown, unknown>, state: State, from: number, to: number) => {
		for (const entry of entries().slice(from, to)) reducer.step(state, entry, { onPath: true });
		return state;
	};
	return {
		loads,
		manager: {
			readReducer: ((reducer: Reducer<unknown, unknown, unknown>, query?: unknown) => {
				if (loaded) return reducer.read(fold(reducer, reducer.init(), 0, entries().length), Date.now(), query);
				if (options.fenceReads) throw new SessionHistoryNotLoadedError("read a resume record after its rules or clock changed");
				const stored: unknown = JSON.parse(JSON.stringify(fold(reducer, reducer.init(), 0, cut)));
				if (!reducer.validate(stored)) throw new Error(`${reducer.id}: its stored state does not validate`);
				return reducer.read(fold(reducer, stored, cut, entries().length), Date.now(), query);
			}) as never,
			loadHistory: async (reason?: string) => {
				loads.push(reason ?? "");
				loaded = true;
			},
			getEntries: () => fenced("getEntries"),
			getBranch: () => fenced("getBranch"),
		},
	};
}

/** Every cut of a session of `length` entries: before its first entry, between any two, after its last. */
export const cuts = (length: number) => Array.from({ length: length + 1 }, (_, cut) => cut);
