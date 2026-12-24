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
// Live instruction experiments (live.ts) change system prompt text for a share of root session trees,
// declared in the machine-local ~/.omp/live-experiment.json (OMP_LIVE_EXPERIMENT_FILE names another
// path). Each run's assignment and the sha256 of its blocks go into the same `experiments` entry,
// under `live`, whenever they differ from the last one the session recorded.
//
// The transform `vendor-base` puts the vendor's system prompt (Claude Code's on Anthropic models,
// Codex's on OpenAI models) in place of omp's base sections. Its code and the vendors' texts are
// installed from internal theorem-labs/agent-infra into <agent dir>/vendor-base/vendor-base.ts and
// never enter this public repository; with no installed file the transform does not apply.
import { statSync } from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";
import type { ExtensionAPI } from "@oh-my-pi/pi-coding-agent";
import bashGate from "./bash-gate";
import gateFile from "./gates.json" with { type: "json" };
import { ENTRY_TYPE, type ExperimentRecord, type Feature, resolve, resolveGates, rootIdFromPath, rootSessionId } from "./gates";
import judgeLog from "./judge-log";
import { type LiveModel, type LiveRecord, type LiveRun, liveExperiments, type NamedTransform } from "./live";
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

type SessionRecord = ExperimentRecord & { live?: LiveRecord };
type Handler = (event: unknown, ctx: unknown) => unknown;
type Ctx = {
	agent?: { kind: "main" | "sub"; name?: string };
	model?: { provider: string; id: string; api?: string };
	sessionManager: {
		getSessionFile(): string | undefined;
		getSessionId(): string;
		getEntries(): ReadonlyArray<{ type: string; customType?: string; data?: unknown }>;
	};
};

type VendorBase = {
	/** Absent before version 2 of the vendor code. */
	VERSION?: string;
	vendorBase(blocks: readonly string[], model: LiveModel | undefined, opts: { subagent: boolean }): string[] | undefined;
	vendorBasePayload(payload: unknown, model: LiveModel | undefined, opts: { subagent: boolean }): unknown;
};

// The agent directory of the running profile: omp's own resolver inside omp, else its override variable.
async function agentDir(): Promise<string> {
	try {
		// A runtime module of omp, absent outside it (in the tests).
		return (await import("@oh-my-pi/pi-utils")).getAgentDir();
	} catch {
		return process.env.PI_CODING_AGENT_DIR || join(homedir(), ".omp", "agent");
	}
}

// The file is checked at every use and imported again when it changed (a new install renames a new
// directory over the old), so running sessions take an install at their next run or request.
function vendorBaseTransform(): NamedTransform {
	let loaded: { key: string; module: Promise<VendorBase> } | undefined;
	const load = async (): Promise<VendorBase | undefined> => {
		const path = join(await agentDir(), "vendor-base", "vendor-base.ts");
		const info = statSync(path, { throwIfNoEntry: false });
		if (!info) {
			loaded = undefined;
			return undefined;
		}
		const key = `${info.dev}-${info.ino}-${info.size}-${info.mtimeMs}`;
		if (loaded?.key !== key) {
			// The query names a new module for a changed file; Bun would return the cached one otherwise.
			const module = import(`${path}?v=${key}`) as Promise<VendorBase>;
			loaded = { key, module };
			module.catch(() => {
				if (loaded?.module === module) loaded = undefined;
			});
		}
		return loaded.module;
	};
	return {
		blocks: async (blocks, model, run) => (await load())?.vendorBase(blocks, model, { subagent: run.subagent }),
		payload: async (payload, model, run) => (await load())?.vendorBasePayload(payload, model, { subagent: run.subagent }),
		version: async () => {
			const module = await load();
			return module && (module.VERSION ?? "v1");
		},
	};
}

export default function experiments(pi: ExtensionAPI): void {
	const gates = resolveGates(gateFile, process.env);
	const live = liveExperiments(process.env.OMP_LIVE_EXPERIMENT_FILE || join(homedir(), ".omp", "live-experiment.json"), {
		"vendor-base": vendorBaseTransform(),
	});
	let current: ExperimentRecord | undefined;
	const stopped = new Set<Feature>();
	const records = (sm: Ctx["sessionManager"]) =>
		sm.getEntries().filter(entry => entry.type === "custom" && entry.customType === ENTRY_TYPE).map(entry => entry.data as SessionRecord | undefined);
	const lastLive = (sm: Ctx["sessionManager"], layer: LiveRecord["layer"]) =>
		(sm.getEntries().findLast(entry => entry.type === "custom" && entry.customType === ENTRY_TYPE && (entry.data as SessionRecord | undefined)?.live?.layer === layer)?.data as SessionRecord | undefined)?.live;

	const resolveSession = (_event: unknown, ctx: Ctx) => {
		const sm = ctx.sessionManager;
		current = resolve(gates, rootSessionId(sm.getSessionFile(), sm.getSessionId()));
		stopped.clear();
		const last = records(sm).at(-1);
		const previous = last && { v: last.v, rootSessionId: last.rootSessionId, features: last.features };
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

	// A subagent whose file names no root gets no arm: its own id would split it from its root.
	const liveRun = (ctx: Ctx): LiveRun => {
		const sm = ctx.sessionManager;
		const subagent = ctx.agent?.kind === "sub";
		const model = ctx.model && { provider: ctx.model.provider, id: ctx.model.id, ...(ctx.model.api ? { api: ctx.model.api } : {}) };
		return { rootId: rootIdFromPath(sm.getSessionFile()) ?? (subagent ? undefined : sm.getSessionId()), agent: ctx.agent?.name, subagent, model, now: Date.now() };
	};
	const journal = (ctx: Ctx, run: LiveRun, record: LiveRecord) => {
		const sm = ctx.sessionManager;
		const previous = lastLive(sm, record.layer);
		// A session that never had an experiment and has none now records nothing.
		if (!previous && record.experiments.length === 0 && record.configError === undefined) return;
		if (Bun.deepEquals(previous, record)) return;
		const root = run.rootId ?? sm.getSessionId();
		pi.appendEntry(ENTRY_TYPE, { ...(current?.rootSessionId === root ? current : resolve(gates, root)), live: record });
	};
	pi.on("before_agent_start", async ({ reason, systemPrompt }, ctx) => {
		if (reason === "revive") return;
		try {
			const run = liveRun(ctx);
			const { blocks, record } = await live.prepare(systemPrompt, run);
			journal(ctx, run, record);
			return blocks ? { systemPrompt: blocks, replaceSystemPromptPrefix: true } : undefined;
		} catch (error) {
			pi.logger.error("experiments: live experiment preparation failed; the run keeps omp's prompt", { error: String(error) });
			return undefined;
		}
	});
	pi.on("before_provider_request", async ({ payload }, ctx) => {
		try {
			const run = liveRun(ctx);
			const { payload: corrected, record } = await live.request(payload, run);
			if (record) journal(ctx, run, record);
			return corrected;
		} catch (error) {
			pi.logger.error("experiments: live experiment request check failed; the request goes as omp built it", { error: String(error) });
			return undefined;
		}
	});
}
