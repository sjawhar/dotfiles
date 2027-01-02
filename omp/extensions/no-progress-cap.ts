import type { ExtensionAPI } from "@oh-my-pi/pi-coding-agent";

export const NO_PROGRESS_LIMIT = 8;
export const NO_PROGRESS_MESSAGE = "no-progress-cap";
const MAX_REMEMBERED = 4096;
const VISIBLE = /[^\s\u200b-\u200d\u2060\ufeff]/u;

export type CallEvent = { toolName: string; toolCallId: string; input: Record<string, unknown> };
type Refusal = { extension: string; call: string };
type Message = { role: string; toolCallId?: string; content?: unknown };
type Ctx = {
	sessionManager: { getSessionId(): string };
	abort(): void;
	ui: { notify(message: string, type?: "info" | "warning" | "error"): void };
};

const refused = new Map<string, Refusal>();
const ran = new Set<string>();
const streaks = new Map<string, number>();

function bound(store: Map<string, unknown> | Set<string>): void {
	while (store.size > MAX_REMEMBERED) store.delete(store.keys().next().value as string);
}

export function describeCall(event: Pick<CallEvent, "toolName" | "input">): string {
	const { command, path, paths } = event.input;
	const named = [command, path, Array.isArray(paths) ? paths.filter(p => typeof p === "string").join(" ") : paths].find(
		(value): value is string => typeof value === "string" && value.trim() !== "",
	);
	if (named === undefined) return event.toolName;
	const line = named.replace(/\s+/g, " ").trim();
	return `${event.toolName} \`${line.length > 160 ? `${line.slice(0, 159)}…` : line}\``;
}

function visibleText(reply: Message): boolean {
	if (!Array.isArray(reply.content)) return typeof reply.content === "string" && VISIBLE.test(reply.content);
	return reply.content.some(block => block?.type === "text" && typeof block.text === "string" && VISIBLE.test(block.text));
}

function judge(pi: ExtensionAPI, messages: readonly Message[], ctx: Ctx): void {
	const at = messages.findLastIndex(message => message.role === "assistant");
	if (at === -1) return;
	let progress = visibleText(messages[at]);
	let last: Refusal | undefined;
	for (const message of messages.slice(at + 1)) {
		if (message.role === "user") progress = true;
		if (message.role !== "toolResult" || typeof message.toolCallId !== "string") continue;
		if (ran.delete(message.toolCallId)) progress = true;
		last = refused.get(message.toolCallId) ?? last;
		refused.delete(message.toolCallId);
	}
	const session = ctx.sessionManager.getSessionId();
	if (progress) {
		streaks.delete(session);
		return;
	}
	if (!last) return;
	const streak = (streaks.get(session) ?? 0) + 1;
	if (streak < NO_PROGRESS_LIMIT) {
		streaks.set(session, streak);
		return;
	}
	streaks.delete(session);
	ctx.abort();
	const text = `No-progress cap: the ${last.extension} refused ${last.call}, the ${NO_PROGRESS_LIMIT}th reply in a row whose tool calls were refused with no tool run, no new input and no visible output between them, so the turn ended before the next model request.`;
	pi.logger.warn(text, { session });
	ctx.ui.notify(text, "warning");
	const toModel = `${text} Do not send a refused call again unchanged: do what its refusal asks, or say what stops you.`;
	pi.sendMessage({ customType: NO_PROGRESS_MESSAGE, content: toModel, display: true }, { deliverAs: "nextTurn" }).catch(error =>
		pi.logger.warn("no-progress cap: the next-turn message was not queued", { error: error instanceof Error ? error.message : String(error) }),
	);
}

export function noProgressCap(pi: ExtensionAPI, extension: string): (event: CallEvent, reason: string) => { block: true; reason: string } {
	pi.on("tool_result", (event: { toolCallId: string }) => {
		ran.add(event.toolCallId);
		bound(ran);
		return undefined;
	});
	pi.on("context", (event: { messages: readonly Message[] }, ctx: Ctx) => {
		judge(pi, event.messages, ctx);
		return undefined;
	});
	return (event, reason) => {
		refused.set(event.toolCallId, { extension, call: describeCall(event) });
		bound(refused);
		return { block: true, reason };
	};
}
