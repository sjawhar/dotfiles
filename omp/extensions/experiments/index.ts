// The experiments extension: one extension holding the gates of six experimental session features
// (gates.ts says how a gate is read and drawn), all run from here.
//
//   selfcompact       compacts early at a task boundary when the model says its history can be
//                     summarized (selfcompact.ts)
//   proactive_memory  a side agent keeps a knowledge bank and slips a reminder into the next
//                     request when it judges one useful (proactive-memory-core.ts)
//   skill_gate        refuses `gh pr create` until skill://opening-a-pr is read, and `jj git push`
//                     until skill://using-jj is read (skill-gate.ts)
//   judge_log         rates every subagent dispatch with the `@judgeLog` model role and appends the
//                     rating to ~/.omp/judge/ratings.jsonl, routing on nothing (judge-log-core.ts)
//   rules_refresh     before each prompt, quotes context-file paragraphs that changed on disk since
//                     the session loaded its system prompt (rules-refresh.ts)
//   bash_gate_leading omp's bash interceptor, run from here in both arms: on, a read, grep or glob
//                     rule blocks only the command's leading segment; off, every segment, as omp
//                     does (bash-gate-core.ts). Its handler is not gated: the arm is read per call
//
// A bad gate throws here, so omp loads none of it and says why. Each feature registers its
// handlers once, through a view of `pi` whose `on` runs a handler only while that feature is on
// for the current session; the gates resolve at session_start, and again at session_switch and
// session_branch, which move this binding to another session file. Each resolution appends one
// `experiments` custom entry naming every feature's gate, draw and outcome, unless the session's
// latest such entry already says the same (a resumed session). A handler that throws or rejects
// is logged through omp's logger and its feature stays off until the next resolution; the others
// keep running. The installer links only this file; its imports resolve from its real path.
//
// OMP_LIVE_EXPERIMENT accepts one declaration or a chronological array for the same passage.
// A root's confirmed Dispatch issue is assigned by creation time, including startsAt and excluding
// endsAt (if set). Outside a phase's assignment window, use the latest started phase's current
// arm, or the first phase's current arm before any start. Unclaimed sessions use the current time.
// OMP commits the system override at run preparation, not at each provider request.
// A claim changed within a run can therefore differ from the text the provider receives.
import type { ExtensionAPI } from "@oh-my-pi/pi-coding-agent";
import bashGate from "./bash-gate";
import gateFile from "./gates.json" with { type: "json" };
import { ENTRY_TYPE, type ExperimentRecord, type Feature, resolve, resolveGates, rootIdFromPath, rootSessionId } from "./gates";
import judgeLog from "./judge-log";
import { configureLiveExperiment, type LiveAssignment, type LiveRequestIntent, type LiveResolver, requestIntent } from "./live";
import proactiveMemory from "./proactive-memory";
import rulesRefresh from "./rules-refresh";
import selfcompact from "./selfcompact";
import skillGate from "./skill-gate";

/** Registration order is handler order within an event: SelfCompact reads the request's tail before the memory agent appends its reminder, and the context line goes on whatever is last. */
const REGISTRATIONS: ReadonlyArray<[Feature, (pi: ExtensionAPI) => void]> = [
	["selfcompact", selfcompact],
	["proactive_memory", proactiveMemory],
	["skill_gate", skillGate],
	["judge_log", judgeLog],
	["rules_refresh", rulesRefresh],
];

const LIVE_TEXT = "live-experiment-instructions";
type SessionRecord = ExperimentRecord & { live?: LiveRequestIntent };
type Handler = (event: unknown, ctx: unknown) => unknown;
type Ctx = {
	agent?: { kind: "main" | "sub" };
	sessionManager: {
		getSessionFile(): string | undefined;
		getSessionId(): string;
		getEntries(): ReadonlyArray<{ type: string; customType?: string; data?: unknown }>;
	};
};

export default function experiments(pi: ExtensionAPI): void {
	const gates = resolveGates(gateFile, process.env);
	let live: LiveResolver | undefined;
	try {
		live = configureLiveExperiment(process.env.OMP_LIVE_EXPERIMENT, message => pi.logger.warn(message), async issue => {
			try {
				// Return an unknown claim before Oh My Pi's 30-second context-hook deadline.
				const result = await pi.exec("dispatch", ["api", "--path", `/api/v1/issues/${issue}?exclude=artifacts`], { timeout: 25_000 });
				if (result.code !== 0) return undefined;
				const answer: { key?: string; created_at?: string; claim?: { actor?: { kind?: string; id?: string } } | null } = JSON.parse(result.stdout);
				const createdAt = Date.parse(answer.created_at ?? "");
				if (answer.key !== issue || !Number.isFinite(createdAt)) return undefined;
				if (answer.claim === null) return { holder: null, createdAt };
				const actor = answer.claim?.actor;
				if (typeof actor?.id !== "string") return undefined;
				return { holder: actor.kind === "session" ? actor.id : null, createdAt };
			} catch {
				return undefined;
			}
		});
	} catch (error) {
		pi.logger.error(`Live experiment disabled: ${String(error)}`);
	}
	let current: ExperimentRecord | undefined;
	let prepared: { session: string; assignment: LiveAssignment } | undefined;
	let pending: { session: string; record: ExperimentRecord; assignment: LiveAssignment } | undefined;
	const stopped = new Set<Feature>();
	const lastRecord = (sm: Ctx["sessionManager"], liveRoot?: string) =>
		sm.getEntries().findLast(entry => {
			if (entry.type !== "custom" || entry.customType !== ENTRY_TYPE) return false;
			if (liveRoot === undefined) return true;
			const record = entry.data as SessionRecord | undefined;
			return record?.live !== undefined && record.rootSessionId === liveRoot;
		})?.data as SessionRecord | undefined;

	const resolveSession = (_event: unknown, ctx: Ctx) => {
		const sm = ctx.sessionManager;
		current = resolve(gates, rootSessionId(sm.getSessionFile(), sm.getSessionId()));
		stopped.clear();
		prepared = undefined;
		pending = undefined;
		const last = lastRecord(sm);
		const previous = live && last?.live ? { v: last.v, rootSessionId: last.rootSessionId, features: last.features } : last;
		if (!Bun.deepEquals(previous, current)) pi.appendEntry(ENTRY_TYPE, current);
	};
	pi.on("session_start", resolveSession);
	pi.on("session_switch", resolveSession);
	pi.on("session_branch", resolveSession);
	// Before the first resolution a call gets the off arm, which is omp's own behavior.
	bashGate(pi, () => current?.features.bash_gate_leading.on === true);

	const fail = (feature: Feature, event: string, error: unknown) => {
		stopped.add(feature);
		pi.logger.error(`experiments: ${feature} failed in ${event}; it stays off for the rest of this session`, {
			error: error instanceof Error ? (error.stack ?? error.message) : String(error),
		});
		return undefined;
	};
	const gated = (feature: Feature, event: string, handler: Handler): Handler => (e, ctx) => {
		if (!current?.features[feature].on || stopped.has(feature)) return undefined;
		try {
			const result = handler(e, ctx);
			return result instanceof Promise ? result.catch(error => fail(feature, event, error)) : result;
		} catch (error) {
			return fail(feature, event, error);
		}
	};
	for (const [feature, register] of REGISTRATIONS) {
		const view = new Proxy(pi, {
			get(target, prop) {
				if (prop === "on") return (event: string, handler: Handler) => target.on(event as "session_start", gated(feature, event, handler) as never);
				const value = Reflect.get(target, prop, target);
				return typeof value === "function" ? value.bind(target) : value;
			},
		});
		register(view);
	}

	const selected = async (ctx: Ctx, resolveLive: LiveResolver) => {
		const sm = ctx.sessionManager;
		const session = sm.getSessionId();
		const ancestor = rootIdFromPath(sm.getSessionFile());
		const root = ancestor ?? session;
		const assignment = await resolveLive.resolve(ctx.agent?.kind === "sub" ? ancestor : session, lastRecord(sm, root)?.live?.issueKey);
		const record = current?.rootSessionId === root ? current : resolve(gates, root);
		return { session, record, assignment };
	};

	if (live) {
		const resolver = live;
		pi.on("before_agent_start", async ({ reason, systemPrompt }, ctx) => {
			if (reason === "revive") return;
			prepared = undefined;
			const { session, assignment } = await selected(ctx, resolver);
			prepared = { session, assignment };
			return { systemPrompt: resolver.systemPrompt(systemPrompt, assignment), replaceSystemPromptPrefix: true };
		});
		pi.on("before_provider_request", (_event, ctx) => {
			const sm = ctx.sessionManager;
			const session = sm.getSessionId();
			if (pending?.session !== session) return;
			if (prepared?.session !== session) return;
			const previous = lastRecord(sm, pending.record.rootSessionId);
			const live = requestIntent(pending.assignment, prepared.assignment, previous?.live);
			const record = { ...pending.record, live };
			if (!Bun.deepEquals(previous, record)) pi.appendEntry(ENTRY_TYPE, record);
		});
	}

	const isLiveText = (message: object) => "customType" in message && message.customType === LIVE_TEXT;
	pi.on("context", async (event, ctx) => {
		pending = live && await selected(ctx, live);
		// A resumed session can still have a developer message from an earlier extension.
		if (event.messages.some(isLiveText)) return { messages: event.messages.filter(message => !isLiveText(message)) };
	});
}
