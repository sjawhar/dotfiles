// The experiments extension: one extension holding the gates of experimental session features
// (gates.ts says how a gate is read and drawn), all run from here.
//
//   judge_log         rates every subagent dispatch with the `@judgeLog` model role and appends the
//                     rating to ~/.omp/judge/ratings.jsonl, routing on nothing (judge-log-core.ts)
//   bash_gate_leading omp's bash interceptor, run from here in both arms: on, a read, grep or glob
//                     rule blocks only the command's leading segment; off, every segment, as omp
//                     does (bash-gate-core.ts). Its handler is not gated: the arm is read per call
//
// selfcompact, proactive_memory, skill_gate and rules_refresh were gated off from October and
// November 2026 and deleted on 2026-12-24.
//
// A bad gate throws here, so omp loads none of it and says why. Each feature registers its
// handlers once, through a view of `pi` whose `on` runs a handler only while that feature is on
// for the current session; the gates resolve at session_start, and again at session_switch and
// session_branch, which move this binding to another session file. Each resolution appends one
// `experiments` custom entry naming every feature's gate, draw and outcome, unless the session's
// latest such entry already says the same (a resumed session). That latest entry, and the latest
// live record of each layer, are read through a session reducer (journal.ts), so a resumed
// session reads them without its entries before the newest compaction. A handler that throws or
// rejects is logged through omp's logger and its feature stays off until the next resolution; the
// others keep running. The installer links only this file; its imports resolve from its real path.
//
// Live instruction experiments (live.ts) change system prompt text for a share of root session trees,
// declared in the machine-local ~/.omp/live-experiment.json (OMP_LIVE_EXPERIMENT_FILE names another
// path). Each run's assignment and the sha256 of its blocks go into the same `experiments` entry,
// under `live`, whenever they differ from the last one the session recorded.
//
// The transform `vendor-base` puts the vendor's system prompt (Claude Code's on Anthropic models,
// Codex's on OpenAI models) in place of omp's base sections, in an experiment's arm or, as the
// configuration's `default`, for every tree no active transform experiment decides. Its code and
// the vendors' texts are installed from internal theorem-labs/agent-infra into
// <agent dir>/vendor-base/vendor-base.ts and never enter this public repository; with no installed
// file the transform does not apply.
import { statSync } from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";
import type { ExtensionAPI } from "@oh-my-pi/pi-coding-agent";
import bashGate from "./bash-gate";
import gateFile from "./gates.json" with { type: "json" };
import { ENTRY_TYPE, type ExperimentRecord, type Feature, resolve, resolveGates, rootIdFromPath, rootSessionId } from "./gates";
import { foldJournal, JOURNAL_CARRY_RULE, type Journal, journalReducer } from "./journal";
import judgeLog from "./judge-log";
import { type LiveModel, type LiveRecord, type LiveRun, liveExperiments, type NamedTransform } from "./live";
import serviceLifetime from "../service-lifetime";
import { declareCarryRules, declareReducers, type ReducerManager, readReducer, withHistory } from "../session-reads";

const REGISTRATIONS: ReadonlyArray<[Feature, (pi: ExtensionAPI) => void]> = [["judge_log", judgeLog]];

type Handler = (event: unknown, ctx: unknown) => unknown;
type Ctx = {
	agent?: { kind: "main" | "sub"; name?: string };
	model?: { provider: string; id: string; api?: string; maxTokens?: number };
	sessionManager: ReducerManager & {
		getSessionFile(): string | undefined;
		getSessionId(): string;
		getEntries(): ReadonlyArray<{ type: string; customType?: string; data?: unknown }>;
	};
};

type VendorBase = {
	/** Absent before version 2 of the vendor code. */
	VERSION?: string;
	// `tools`: the session's active tools. A row about a tool applies only when the session has it; code before
	// INFRA-9191 ignores the option.
	vendorBase(blocks: readonly string[], model: LiveModel | undefined, opts: { subagent: boolean; tools?: readonly string[] }): string[] | undefined;
	vendorBasePayload(payload: unknown, model: LiveModel | undefined, opts: { subagent: boolean; tools?: readonly string[] }): unknown;
	/** Defined when the module has a text for the model. */
	resolveVariant?(model: LiveModel | undefined, opts: { subagent: boolean }): unknown;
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
function vendorBaseTransform(logger: ExtensionAPI["logger"]): NamedTransform {
	let warned = false;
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
		blocks: async (blocks, model, run) => {
			const module = await load();
			const replaced = module?.vendorBase(blocks, model, { subagent: run.subagent, tools: run.tools });
			// The module has a text for this model and did not find omp's base prompt: an omp whose headings changed.
			if (!replaced && !warned && module?.resolveVariant?.(model, { subagent: run.subagent })) {
				warned = true;
				logger.warn("vendor base: omp's base prompt was not found, so the model gets omp's own prompt", { model: `${model?.provider}/${model?.id}`, version: module.VERSION });
			}
			return replaced;
		},
		payload: async (payload, model, run) => (await load())?.vendorBasePayload(payload, model, { subagent: run.subagent, tools: run.tools }),
		version: async () => {
			const module = await load();
			return module && (module.VERSION ?? "v1");
		},
	};
}

export default function experiments(pi: ExtensionAPI): void {
	const gates = resolveGates(gateFile, process.env);
	const live = liveExperiments(process.env.OMP_LIVE_EXPERIMENT_FILE || join(homedir(), ".omp", "live-experiment.json"), {
		"vendor-base": vendorBaseTransform(pi.logger),
	});
	let current: ExperimentRecord | undefined;
	const stopped = new Set<Feature>();
	declareReducers(pi, [journalReducer]);
	declareCarryRules(pi, [[ENTRY_TYPE, JOURNAL_CARRY_RULE]]);
	const readJournal = (sm: Ctx["sessionManager"]): Journal => readReducer(sm, journalReducer, undefined, () => foldJournal(sm.getEntries()));

	// The arm depends on the root id alone; the journal read only decides whether to append.
	const resolveSession = (_event: unknown, ctx: Ctx) => {
		const sm = ctx.sessionManager;
		const resolved = resolve(gates, rootSessionId(sm.getSessionFile(), sm.getSessionId()));
		current = resolved;
		stopped.clear();
		return withHistory(sm, "experiments: the latest gates the session recorded", () => {
			if (!Bun.deepEquals(readJournal(sm).gates, resolved)) pi.appendEntry(ENTRY_TYPE, resolved);
		});
	};
	pi.on("session_start", resolveSession);
	pi.on("session_switch", resolveSession);
	pi.on("session_branch", resolveSession);
	// Before the first resolution a call gets the off arm, which is omp's own behavior.
	bashGate(pi, () => current?.features.bash_gate_leading.on === true);
	serviceLifetime(pi);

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
		const model = ctx.model && {
			provider: ctx.model.provider,
			id: ctx.model.id,
			...(ctx.model.api ? { api: ctx.model.api } : {}),
			...(ctx.model.maxTokens !== undefined ? { maxTokens: ctx.model.maxTokens } : {}),
		};
		// Read at each hook, so a run whose tools changed is changed for the tools it has now. Without them the vendor
		// base's prompt blocks leave out every row about a tool (its request rewrite then takes the request's tools), so
		// a failure is logged rather than hidden.
		let tools: string[] | undefined;
		try {
			tools = pi.getActiveTools();
		} catch (error) {
			pi.logger.error("experiments: getActiveTools failed; the vendor base takes the tools from each request", { error: String(error) });
		}
		return { rootId: rootIdFromPath(sm.getSessionFile()) ?? (subagent ? undefined : sm.getSessionId()), agent: ctx.agent?.name, subagent, model, tools, now: Date.now() };
	};
	const journal = (ctx: Ctx, run: LiveRun, record: LiveRecord) => {
		const sm = ctx.sessionManager;
		return withHistory(sm, "experiments: the latest live record the session recorded", () => {
			const previous = readJournal(sm).live[record.layer];
			// A session that never had an experiment and has none now records nothing.
			if (!previous && record.experiments.length === 0 && record.configError === undefined) return;
			if (Bun.deepEquals(previous, record)) return;
			const root = run.rootId ?? sm.getSessionId();
			pi.appendEntry(ENTRY_TYPE, { ...(current?.rootSessionId === root ? current : resolve(gates, root)), live: record });
		});
	};
	pi.on("before_agent_start", async ({ reason, systemPrompt }, ctx) => {
		if (reason === "revive") return;
		try {
			const run = liveRun(ctx);
			const { blocks, record } = await live.prepare(systemPrompt, run);
			await journal(ctx, run, record);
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
			if (record) await journal(ctx, run, record);
			return corrected;
		} catch (error) {
			pi.logger.error("experiments: live experiment request check failed; the request goes as omp built it", { error: String(error) });
			return undefined;
		}
	});
}
