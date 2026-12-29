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
	sessionManager: { getBranch(): ReadonlyArray<BranchEntry> };
};

export interface OwnFallback {
	entryId: string;
	previousEntryId: string | undefined;
	autoEffort: boolean;
}

export function newestModelChangeId(ctx: FallbackCtx): string | undefined {
	return ctx.sessionManager.getBranch().findLast(e => e.type === "model_change")?.id;
}

export function ownFallbackClaims(): (event: { from: string; to: string }, ctx: FallbackCtx) => OwnFallback | undefined {
	const claimed = new Set<string>();
	const same = (a: Model | undefined, b: Model | undefined) => !!a && !!b && a.provider === b.provider && a.id === b.id;
	return (event, ctx) => {
		const branch = ctx.sessionManager.getBranch();
		const at = branch.findLastIndex(e => e.type === "model_change");
		const entry = branch[at];
		if (!entry?.model || entry.role !== "fallback" || entry.resolvedModelIsFallback !== true) return undefined;
		const key = `${ctx.agent.id}:${entry.id}`;
		if (claimed.has(key)) return undefined;
		if (!same(ctx.models.resolve(event.to), ctx.models.resolve(entry.model))) return undefined;
		const earlier = branch.slice(0, at);
		const before = earlier.findLast(e => e.type === "model_change");
		const beforeModel = before?.model ? ctx.models.resolve(before.model) : undefined;
		const fromModel = ctx.models.resolve(event.from);
		if (beforeModel && fromModel && !same(beforeModel, fromModel)) return undefined;
		claimed.add(key);
		const effort = earlier.findLast(e => e.type === "thinking_level_change");
		return {
			entryId: entry.id,
			previousEntryId: before?.id,
			autoEffort: !effort || effort.configured === "auto" || effort.thinkingLevel === "auto",
		};
	};
}
