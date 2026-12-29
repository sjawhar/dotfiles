import { describe, expect, test } from "bun:test";
import { type FallbackCtx, modelChanges, newestModelChangeId, ownFallbackClaims } from "../fallback-event";
import { cuts, resumed } from "./resumed-session";

type Entry = { type: string; id: string; [field: string]: unknown };
const OPUS_55 = "anthropic/claude-opus-5-5";
const OPUS_5 = "anthropic/claude-opus-5";
const OPUS_48 = "anthropic/claude-opus-4-8";
const roster = [OPUS_55, OPUS_5, OPUS_48];
const resolve = (spec: string) => {
	const name = spec.replace(/:[a-z]+$/, "");
	return roster.includes(name) ? { provider: "anthropic", id: name.split("/")[1] } : undefined;
};
const change = (id: string, model: string, fallback = false): Entry =>
	fallback ? { type: "model_change", id, model, role: "fallback", resolvedModelIsFallback: true } : { type: "model_change", id, model, resolvedModelIsFallback: false };
const effort = (id: string, fields: Record<string, string>): Entry => ({ type: "thinking_level_change", id, ...fields });
const message: Entry = { type: "message", id: "m", message: { role: "assistant", content: [] } };

const branches: Array<[name: string, branch: Entry[], event: { from: string; to: string }]> = [
	["a first fallback, effort auto", [effort("t0", { configured: "auto" }), change("c0", OPUS_55), message, change("c1", OPUS_5, true)], { from: `${OPUS_55}:xhigh`, to: OPUS_5 }],
	["a second step of the chain, effort set before the first", [change("c0", OPUS_55), effort("t0", { configured: "high", thinkingLevel: "high" }), change("c1", OPUS_5, true), message, effort("t1", { thinkingLevel: "low" }), change("c2", OPUS_48, true)], { from: OPUS_5, to: OPUS_48 }],
	["an advisor's event after the session's own fallback", [change("c0", OPUS_55), change("c1", OPUS_5, true)], { from: OPUS_48, to: OPUS_5 }],
	["a newest change that is no fallback", [change("c0", OPUS_55), change("c1", OPUS_5, true), change("c2", OPUS_55)], { from: OPUS_5, to: OPUS_55 }],
	["a branch with no model change", [message, effort("t0", { configured: "auto" })], { from: OPUS_55, to: OPUS_5 }],
];

const ctxOf = (sessionManager: FallbackCtx["sessionManager"]): FallbackCtx => ({ agent: { id: "a" }, models: { resolve }, sessionManager });

describe("fallback-event on a session resumed from a compaction's record", () => {
	test.each(branches)("%s: every cut answers what the whole branch answers, and loads no older entry", (_name, branch, event) => {
		const full = ctxOf({ getBranch: () => branch });
		const claim = ownFallbackClaims()(event, full);
		const newest = newestModelChangeId(full);
		for (const cut of cuts(branch.length)) {
			const opened = resumed(() => branch, cut);
			const ctx = ctxOf(opened.manager as unknown as FallbackCtx["sessionManager"]);
			const claims = ownFallbackClaims();
			expect({ cut, claim: claims(event, ctx), newest: newestModelChangeId(ctx) }).toEqual({ cut, claim, newest });
			// A claimed fallback is claimed once, from the record as from the whole branch.
			expect(claims(event, ctx)).toBeUndefined();
			expect(opened.loads).toEqual([]);
		}
	});

	test("the reducer keeps two model changes and an effort, however long the branch", () => {
		const branch = Array.from({ length: 200 }, (_, i) => (i % 3 === 0 ? effort(`t${i}`, { thinkingLevel: "high" }) : change(`c${i}`, i % 2 ? OPUS_5 : OPUS_55, i % 2 === 1)));
		const state = modelChanges.init();
		for (const entry of branch) modelChanges.step(state, entry, { onPath: true });
		expect(Object.keys(state).sort()).toEqual(["before", "effort", "effortBeforeLast", "last"]);
		expect(JSON.stringify(state).length).toBeLessThan(400);
	});
});
