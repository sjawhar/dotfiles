import type { ExtensionAPI } from "@oh-my-pi/pi-coding-agent";
import { rootSessionId } from "./experiments/gates";

export const ORGANIZATION_ATTR = "omp.gen_ai.auth.organization_id";
export const CREDENTIAL_ATTR = "omp.gen_ai.auth.credential";
export const AGENT_TYPE_ATTR = "omp.agent.type";
export const ROOT_SESSION_ATTR = "omp.session.root";
const OTEL_API = Symbol.for("opentelemetry.js.api.1");
const SPAN_KEY = Symbol.for("OpenTelemetry Context Key SPAN");
const COLLECTOR_VALUE = /^[A-Za-z0-9._@+-]{1,255}$/;
const collectorValue = (value: unknown) => (typeof value === "string" && COLLECTOR_VALUE.test(value) ? value : undefined);

interface ActiveSpan {
	readonly name?: string;
	setAttribute(key: string, value: string): unknown;
}

interface OtelGlobal {
	context?: { active(): { getValue(key: symbol): unknown } };
}

interface OAuthAccount {
	credentialId: number;
	accountId?: string;
}

function activeChatSpan(): ActiveSpan | undefined {
	const api = (globalThis as Record<symbol, OtelGlobal | undefined>)[OTEL_API];
	const span = api?.context?.active().getValue(SPAN_KEY) as ActiveSpan | undefined;
	if (!span || typeof span.setAttribute !== "function") return undefined;
	return typeof span.name === "string" && !span.name.startsWith("chat ") ? undefined : span;
}

export default function (pi: ExtensionAPI) {
	const skipped = (error: unknown) =>
		pi.logger.debug("span-account: span not labelled", { error: error instanceof Error ? error.message : String(error) });

	pi.on("after_provider_response", (event, ctx) => {
		try {
			const span = activeChatSpan();
			const organizationId =
				event.headers["anthropic-organization-id"]?.trim() || event.headers["llm_provider-anthropic-organization-id"]?.trim();
			if (span && organizationId) span.setAttribute(ORGANIZATION_ATTR, organizationId);
			if (!span) return;
			const agentType = collectorValue(ctx.agent.name);
			const sessionManager = ctx.sessionManager;
			const rootId = collectorValue(rootSessionId(sessionManager.getSessionFile(), sessionManager.getSessionId()));
			if (agentType) span.setAttribute(AGENT_TYPE_ATTR, agentType);
			if (rootId) span.setAttribute(ROOT_SESSION_ATTR, rootId);
		} catch (error) {
			skipped(error);
		}
	});

	pi.on("assistant_message", (event, ctx) => {
		try {
			const { credentialId, provider } = event.message;
			if (credentialId === undefined) return;
			const span = activeChatSpan();
			if (!span) return;
			const accounts: OAuthAccount[] = ctx.modelRegistry.authStorage.oauth.accounts(provider);
			const accountId = accounts.find(account => account.credentialId === credentialId)?.accountId?.trim();
			span.setAttribute(CREDENTIAL_ATTR, accountId && !accountId.includes("@") ? `account.${accountId}` : `credential.${credentialId}`);
		} catch (error) {
			skipped(error);
		}
	});
}
