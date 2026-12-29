// How these extensions read a session's older entries, and what a compaction's resume record keeps
// of the entries they write, on every omp build that loads them.
//
// omp writes a resume record into each compaction, so that a resumed session reads only its
// entries from the newest compaction's cut on. A reader of older entries is a session reducer:
// the record stores its state, and `ctx.sessionManager.readReducer(reducer, query)` answers from
// that state and the entries since. Before `session_start`, `session_switch`, `session_branch` and
// `resources_discover`, omp loads every entry of the session for any extension that handles one of
// them and registers no reducer, so each extension here that handles one registers a reducer, if
// only one that keeps nothing. A reducer's owner is the path omp loaded the extension from: a
// record built under one path is not read under another. A carry rule (`registerCarryRule`) says
// which entries of a kind the record copies; a kind no rule names is copied wherever it lies, and a
// record past 256 KiB even without its id set is not written at all.
//
// On an omp without these calls, whose manager has no `readReducer`, each read below takes its
// `fallback`, the extension's own walk of `getEntries()` or `getBranch()`, as before. Each
// reducer's `step` is the same code as that walk, so both give the same answer.
//
// A reducer read on a session read from its newest compaction on throws omp's
// `SessionHistoryNotLoadedError` where its stored state cannot serve (a record built under other
// declarations, a clock behind it); `withHistory` then loads the older entries and runs the read
// again once.

type Entry = { type: string; [field: string]: unknown };

/** omp's `SessionReducer`, the members these extensions give. */
export interface Reducer<State, Answer, Query = void> {
	readonly id: string;
	readonly version: number;
	readonly scope: "path" | "file";
	readonly retains: string;
	init(): State;
	step(state: State, entry: Entry, context: { readonly onPath: boolean }): void;
	read(state: State, now: number, query: Query): Answer;
	validate(state: unknown): state is State;
}

/** The members of an extension's `pi` these helpers call; each is absent on an older omp. */
export type ReducerHost = {
	registerSessionReducer?: (reducer: never, settings?: unknown) => void;
	registerCarryRule?: (name: string, rule: unknown, options?: unknown) => void;
	logger?: { warn(message: string, fields?: Record<string, unknown>): void };
};

/** The members of a session manager these helpers call; each is absent on an older omp. */
export type ReducerManager = {
	readReducer?: (reducer: never, query?: never) => unknown;
	loadHistory?: (reason?: string) => Promise<void>;
};

/**
 * Registers `reducers` where omp has session reducers; `settings` joins each one's digest. A
 * reducer omp refuses is logged, and its reads then load the session's older entries first.
 */
export function declareReducers(pi: ReducerHost, reducers: ReadonlyArray<Reducer<never, unknown, never>>, settings?: unknown): void {
	const register = Reflect.get(pi, "registerSessionReducer");
	if (typeof register !== "function") return;
	for (const reducer of reducers) {
		try {
			Reflect.apply(register, pi, settings === undefined ? [reducer] : [reducer, settings]);
		} catch (error) {
			pi.logger?.warn("the host refused a session reducer; its reads load the session's older entries first", {
				id: reducer.id,
				error: error instanceof Error ? error.message : String(error),
			});
		}
	}
}

/**
 * Declares each carry rule of `rules` where omp has carry rules. A rule omp refuses is logged, and
 * the record then copies that kind whole.
 */
export function declareCarryRules(pi: ReducerHost, rules: ReadonlyArray<[name: string, rule: unknown]>): void {
	const register = Reflect.get(pi, "registerCarryRule");
	if (typeof register !== "function") return;
	for (const [name, rule] of rules) {
		try {
			Reflect.apply(register, pi, [name, rule]);
		} catch (error) {
			pi.logger?.warn("the host refused a carry rule; its resume records copy that kind whole", {
				name,
				error: error instanceof Error ? error.message : String(error),
			});
		}
	}
}

/** `reducer`'s answer for `query` from omp, or `fallback()` on an omp whose manager has no `readReducer`. */
export function readReducer<State, Answer, Query>(
	sm: ReducerManager,
	reducer: Reducer<State, Answer, Query>,
	query: Query,
	fallback: () => Answer,
): Answer {
	const read = Reflect.get(sm, "readReducer");
	if (typeof read !== "function") return fallback();
	return Reflect.apply(read, sm, [reducer, query]) as Answer;
}

/** Whether `error` is omp's fence: a read that needs entries before the cut the session has not loaded. */
export function isHistoryFence(error: unknown): boolean {
	return error instanceof Error && error.name === "SessionHistoryNotLoadedError";
}

/**
 * `act()`, whose reads come before anything it changes; where a read meets the fence, the
 * session's older entries are loaded (`reason` names why, for omp's log) and `act` runs once more.
 */
export function withHistory<T>(sm: ReducerManager, reason: string, act: () => T): T | Promise<T> {
	try {
		return act();
	} catch (error) {
		const load = Reflect.get(sm, "loadHistory");
		if (!isHistoryFence(error) || typeof load !== "function") throw error;
		return (Reflect.apply(load, sm, [reason]) as Promise<void>).then(act);
	}
}

/**
 * A reducer that keeps nothing: an extension whose identity-event handlers read no entry before
 * the cut registers it, so that omp does not load the whole session for them.
 */
export function readsNoHistory(owner: string): Reducer<Record<string, never>, undefined> {
	return {
		id: `${owner}.reads-no-history`,
		version: 1,
		scope: "path",
		retains: "nothing: the extension reads no entry before a compaction's cut",
		init: () => ({}),
		step: () => {},
		read: () => undefined,
		validate: (state: unknown): state is Record<string, never> =>
			typeof state === "object" && state !== null && !Array.isArray(state) && Object.keys(state).length === 0,
	};
}
