import { describe, expect, test } from "bun:test";
import sessionProject from "../session-project";
import { declareCarryRules, declareReducers, readReducer, readsNoHistory, withHistory } from "../session-reads";
import { SessionHistoryNotLoadedError } from "./resumed-session";

/** A fake `pi` whose every other member is a callable no-op, so a factory binds without omp. */
function fakePi(members: Record<string, unknown>) {
	const noop: object = new Proxy(() => noop, { get: () => noop });
	return new Proxy(members, { get: (target, name: string) => (name in target ? target[name] : noop) }) as never;
}

describe("session-reads", () => {
	test("an omp without session reducers or carry rules declares nothing and throws nothing", () => {
		expect(() => declareReducers({}, [readsNoHistory("x")])).not.toThrow();
		expect(() => declareCarryRules({}, [["x", "none"]])).not.toThrow();
	});

	test("each reducer and carry rule is declared, a refused one is logged and the rest still are", () => {
		const reducers: unknown[][] = [];
		const rules: unknown[][] = [];
		const warnings: string[] = [];
		const pi = {
			registerSessionReducer: (reducer: { id: string }, ...rest: unknown[]) => {
				if (reducer.id === "a.reads-no-history") throw new Error("owned by another extension");
				reducers.push([reducer.id, ...rest]);
			},
			registerCarryRule: (name: string, rule: unknown) => {
				if (name === "skill-prompt") throw new Error("core entry type");
				rules.push([name, rule]);
			},
			logger: { warn: (message: string) => warnings.push(message) },
		};
		declareReducers(pi, [readsNoHistory("a"), readsNoHistory("b")]);
		declareReducers(pi, [readsNoHistory("c")], { head: 1 });
		declareCarryRules(pi, [["skill-prompt", "none"], ["mine", "none"]]);
		expect(reducers).toEqual([["b.reads-no-history"], ["c.reads-no-history", { head: 1 }]]);
		expect(rules).toEqual([["mine", "none"]]);
		expect(warnings).toHaveLength(2);
	});

	test("a read asks omp where its manager reads reducers, and walks the entries itself where not", () => {
		const reducer = readsNoHistory("x");
		expect(readReducer({ readReducer: () => "omp" } as never, reducer, undefined, () => "walk" as never)).toBe("omp");
		expect(readReducer({}, reducer, undefined, () => "walk" as never)).toBe("walk");
	});

	test("a read that meets the fence loads the older entries and runs once more; any other error is thrown", async () => {
		const loads: string[] = [];
		let loaded = false;
		const sm = { loadHistory: async (reason?: string) => { loads.push(reason ?? ""); loaded = true; } };
		const act = () => {
			if (!loaded) throw new SessionHistoryNotLoadedError("before the cut");
			return 7;
		};
		expect(await withHistory(sm, "why", act)).toBe(7);
		expect(loads).toEqual(["why"]);
		expect(withHistory(sm, "again", act)).toBe(7);
		expect(loads).toEqual(["why"]);
		expect(() => withHistory(sm, "other", () => { throw new TypeError("no"); })).toThrow(TypeError);
		expect(() => withHistory({}, "old omp", () => { throw new SessionHistoryNotLoadedError("x"); })).toThrow(SessionHistoryNotLoadedError);
	});

	test("the reducer that keeps nothing stores an empty state and reads nothing", () => {
		const reducer = readsNoHistory("x");
		const state = reducer.init();
		reducer.step(state, { type: "message" }, { onPath: true });
		expect(state).toEqual({});
		expect(reducer.validate(JSON.parse(JSON.stringify(state)))).toBe(true);
		expect(reducer.validate({ a: 1 })).toBe(false);
	});

	// attention-queue, session-env and viewport register theirs too; they bind only inside omp (a tmux
	// pane, a broker helper, @oh-my-pi/pi-tui), where the load check of the change ran them.
	test("session-project registers the reducer that keeps nothing", () => {
		const ids: string[] = [];
		sessionProject(fakePi({ registerSessionReducer: (reducer: { id: string }) => ids.push(reducer.id) }));
		expect(ids).toEqual(["session-project.reads-no-history"]);
	});
});
