// End a turn after NO_PROGRESS_LIMIT replies in a row whose tool calls these extensions refused, with
// nothing between them that counts as progress.
//
// omp answers a reply whose call a `tool_call` hook blocked with the block's reason as the call's
// result, and asks the model again; it keeps no count of such replies. On upstream can1357/oh-my-pi
// 228372bd, 30 replies whose call a hook blocked made 31 model requests, and the same host stopped
// them at 8 with hooks that exist today. A placement red-team ruled that this budget belongs in each
// host that refuses the model, not in omp (dispatch://INFRA-204, PlaceOmp2, 2026-12-18). The
// running-script guard, the decision-review gate, the path guard and the experiments extension's
// skill gate and bash gate are the extensions here that refuse calls, and each refuses through this.
//
// Progress is any of: a tool that runs (omp fires `tool_result` only for a call that executed, never
// for a blocked one); new input (a user message after the reply: a prompt, a follow-up or a steer);
// visible output (the reply's text holds a visible character; whitespace and zero-width characters
// do not count). A reply whose calls something else refused (omp itself, another extension) neither
// counts nor resets the count.
//
// How it counts: a refusal is remembered by its tool call id. The `context` hook, which omp awaits
// before every model request, reads the reply and the messages after it, so it judges each reply in
// the loop's own order; `message_end` is no use for this, because the loop does not wait for
// extensions to receive it. The count is per session (by session id) and shared by every extension
// that refuses through this, so refusals from different extensions in turn are one run. At the limit
// the hook calls `ctx.abort()`, so the request is not sent and the turn ends; the refusals stay in
// the transcript as the calls' results, a warning names the extension and the call, and a hidden
// message tells the model on its next turn why the turn ended.
//
// The limit, 8, is the shared no-progress budget of the omp branch the red-team ruled on
// (INFRA-204/no-progress-budget-upstream), and the bound of its host-side test. A hook that refuses
// to steer the model still gets 8 tries: the first 7 refusals in a row change nothing.
import type { ExtensionAPI } from "@oh-my-pi/pi-coding-agent";

/** Replies in a row whose calls were refused with no progress between them: the request after the last is not sent. */
export const NO_PROGRESS_LIMIT = 8;
/** The custom type of the message that tells the model, on its next turn, why its turn ended. */
export const NO_PROGRESS_MESSAGE = "no-progress-cap";
/** Ids each store keeps: a call whose result reaches no later request (a run that ended) is dropped oldest first. */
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

// Tool call ids are unique across sessions, so these two are shared by every session of the process.
/** Refusals no request has judged yet, by tool call id. */
const refused = new Map<string, Refusal>();
/** Calls that ran, by tool call id, until a request judges them. */
const ran = new Set<string>();
/** Each session's run of refused replies, by session id; a session with none has no entry. */
const streaks = new Map<string, number>();

function bound(store: Map<string, unknown> | Set<string>): void {
	while (store.size > MAX_REMEMBERED) store.delete(store.keys().next().value as string);
}

/** The call as a person names it: the tool, and the command or path it names on one line, cut at 160 characters. */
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

/** Before a request: count the reply it answers, or reset the count, and end the turn at the limit. */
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

/**
 * Joins `pi`'s session to the shared count, and returns what the extension's `tool_call` handler
 * returns to refuse a call: `{ block: true, reason }`, with the refusal remembered. Call it before the
 * extension registers its own handlers. Each extension registers the same two handlers; they act on
 * shared state and repeat nothing, so the count is the same with one extension loaded or all of them.
 */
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
