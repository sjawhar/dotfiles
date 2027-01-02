import type { ExtensionAPI } from "@oh-my-pi/pi-coding-agent";
import { cfgRetryUsageReservePct } from "@oh-my-pi/pi-coding-agent/session/settings";
import { type FallbackCtx, newestModelChangeId, ownFallbackClaims } from "./fallback-event";

const EFFORT_SUFFIX = /:(off|minimal|low|medium|high|xhigh|max)$/;
const COOLDOWN_MS = Number(process.env.OMP_REFUSAL_COOLDOWN_MS ?? 60 * 60 * 1000);

interface Armed {
	restoreTo: string;
	due: number;
	entryId: string;
	fallbackLevel: string | undefined;
	autoEffort: boolean;
}

const sameModel = (a: { provider: string; id: string } | undefined, b: { provider: string; id: string } | undefined) =>
	!!a && !!b && a.provider === b.provider && a.id === b.id;

type UsageHealth = { state: string; accounts: Array<{ resetsAt?: number }> };
type HealthCtx = {
	sessionManager?: { getSessionId?(): string };
	modelRegistry?: {
		authStorage?: {
			health?: {
				model(
					provider: string,
					options: { modelId?: string; sessionId?: string; baseUrl?: string; reserveFraction: number },
				): Promise<UsageHealth>;
			};
		};
	};
};

async function nextUsableAt(
	ctx: HealthCtx,
	target: { provider: string; id: string; baseUrl?: string },
	now: number,
	reserveFraction: number,
): Promise<number> {
	const health = ctx.modelRegistry?.authStorage?.health;
	if (!health) return now;
	let report: UsageHealth;
	try {
		report = await health.model(target.provider, {
			modelId: target.id,
			sessionId: ctx.sessionManager?.getSessionId?.(),
			baseUrl: target.baseUrl,
			reserveFraction,
		});
	} catch {
		return now;
	}
	if (report.state !== "depleted" && report.state !== "reserve") return now;
	let reset = Infinity;
	for (const account of report.accounts) {
		if (account.resetsAt !== undefined && account.resetsAt > now) reset = Math.min(reset, account.resetsAt);
	}
	return Number.isFinite(reset) ? reset : now + COOLDOWN_MS;
}

export default function (pi: ExtensionAPI) {
	const armed = new Map<string, Armed>();
	const own = ownFallbackClaims();

	pi.on("retry_fallback_applied", async (event, ctx) => {
		if (event.role === "fireworks-fast") return undefined;
		if (/(^|\/)[a-z0-9-]*gateway[a-z0-9-]*\//i.test(event.from)) return undefined;
		const fallback = own(event, ctx as unknown as FallbackCtx);
		if (!fallback) return undefined;
		const previous = armed.get(ctx.agent.id);
		const continues = previous !== undefined && fallback.previousEntryId === previous.entryId;
		armed.set(ctx.agent.id, {
			restoreTo: continues ? previous.restoreTo : event.from,
			due: Date.now() + COOLDOWN_MS,
			entryId: fallback.entryId,
			fallbackLevel: pi.getThinkingLevel(),
			autoEffort: continues ? previous.autoEffort : fallback.autoEffort,
		});
		return undefined;
	});

	pi.on("context", async (_event, ctx) => {
		const pending = armed.get(ctx.agent.id);
		const now = Date.now();
		if (!pending || now < pending.due) return undefined;

		const target = ctx.models.resolve(pending.restoreTo);
		const current = ctx.models.current();
		const superseded = newestModelChangeId(ctx as unknown as FallbackCtx) !== pending.entryId;
		if (!target || !current || superseded || sameModel(current, target)) {
			armed.delete(ctx.agent.id);
			return undefined;
		}
		const usableAt = await nextUsableAt(ctx as unknown as HealthCtx, target, now, cfgRetryUsageReservePct.get(pi.pi.settings) / 100);
		if (usableAt > now) {
			pending.due = usableAt;
			return undefined;
		}
		armed.delete(ctx.agent.id);
		const levelBefore = pi.getThinkingLevel();
		if (!(await pi.setModel(target))) return undefined;
		const effort = EFFORT_SUFFIX.exec(pending.restoreTo)?.[1];
		if (effort && levelBefore === pending.fallbackLevel && !pending.autoEffort) {
			pi.setThinkingLevel(effort as Parameters<ExtensionAPI["setThinkingLevel"]>[0]);
		}
		return undefined;
	});
}
