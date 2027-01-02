import { statSync } from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";
import type { ExtensionAPI } from "@oh-my-pi/pi-coding-agent";
import bashGate from "./bash-gate";
import gateFile from "./gates.json" with { type: "json" };
import { ENTRY_TYPE, type ExperimentRecord, type Feature, resolve, resolveGates, rootIdFromPath, rootSessionId } from "./gates";
import judgeLog from "./judge-log";
import { type LiveModel, type LiveRecord, type LiveRun, liveExperiments, type NamedTransform } from "./live";
import serviceLifetime from "../service-lifetime";

const REGISTRATIONS: ReadonlyArray<[Feature, (pi: ExtensionAPI) => void]> = [["judge_log", judgeLog]];

type SessionRecord = ExperimentRecord & { live?: LiveRecord };
type Handler = (event: unknown, ctx: unknown) => unknown;
type Ctx = {
	agent?: { kind: "main" | "sub"; name?: string };
	model?: { provider: string; id: string; api?: string; maxTokens?: number };
	sessionManager: {
		getSessionFile(): string | undefined;
		getSessionId(): string;
		getEntries(): ReadonlyArray<{ type: string; customType?: string; data?: unknown }>;
	};
};

type VendorBase = {
	VERSION?: string;
	vendorBase(blocks: readonly string[], model: LiveModel | undefined, opts: { subagent: boolean; tools?: readonly string[] }): string[] | undefined;
	vendorBasePayload(payload: unknown, model: LiveModel | undefined, opts: { subagent: boolean; tools?: readonly string[] }): unknown;
};

async function agentDir(): Promise<string> {
	try {
		return (await import("@oh-my-pi/pi-utils")).getAgentDir();
	} catch {
		return process.env.PI_CODING_AGENT_DIR || join(homedir(), ".omp", "agent");
	}
}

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
			const module = import(`${path}?v=${key}`) as Promise<VendorBase>;
			loaded = { key, module };
			module.catch(() => {
				if (loaded?.module === module) loaded = undefined;
			});
		}
		return loaded.module;
	};
	return {
		blocks: async (blocks, model, run) => (await load())?.vendorBase(blocks, model, { subagent: run.subagent, tools: run.tools }),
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

	const liveRun = (ctx: Ctx): LiveRun => {
		const sm = ctx.sessionManager;
		const subagent = ctx.agent?.kind === "sub";
		const model = ctx.model && {
			provider: ctx.model.provider,
			id: ctx.model.id,
			...(ctx.model.api ? { api: ctx.model.api } : {}),
			...(ctx.model.maxTokens !== undefined ? { maxTokens: ctx.model.maxTokens } : {}),
		};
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
		const previous = lastLive(sm, record.layer);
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
