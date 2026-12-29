import { randomUUID } from "node:crypto";
import type { ContextEvent, ExtensionAPI } from "@oh-my-pi/pi-coding-agent";
import sddReminder from "./compaction-reminder.md" with { type: "text" };
import subagentReminder from "./compaction-reminder-subagent.md" with { type: "text" };
import sddSkill from "../../plugins/sjawhar/skills/sdd/SKILL.md" with { type: "text" };

const SDD_REMINDER = sddReminder.trim();
const SUBAGENT_REMINDER = subagentReminder.trim();
const SDD_HEAD = sddSkill.replace(/^---\n[\s\S]*?\n---\n/, "").trim().split("\n")[0];
if (!SDD_HEAD) throw new Error("compaction-reminder: sdd SKILL.md has no body line to recognise it by");
const SDD_SKILL_PROMPT = '"sdd" skill';
const SDD_SKILL_URI = "skill://sdd";
const PARENT_STEER_PREFIX = "[Wait interrupted by message]\n";
const PARENT_STEER_BODY = /^<irc from="parent" agent="[^"]*">\n([\s\S]*)\n<\/irc>$/;
const BUDGET_NOTICE_PREFIX = "[budget notice] ";

type BranchEntry = { type: string };
type InitEntry = { type: "session_init"; task: string };
type BranchMessage = {
	role: string;
	content: string | Array<{ type: string; text?: string; name?: string; arguments?: { path?: string } }>;
	steering?: boolean;
	synthetic?: boolean;
};
type MessageEntry = { type: "message"; message: BranchMessage };
type IrcEntry = { type: "custom_message"; customType: string; content?: string; details?: { from?: string; message?: string } };
type ShakeEndEvent = { action: string; aborted: boolean; skipped?: boolean; errorMessage?: string };
type CompactCtx = {
	agent: { kind: "main" | "sub"; parentId?: string };
	sessionManager: { getBranch: () => BranchEntry[]; getSessionId: () => string };
	isIdle: () => boolean;
	getContextUsage: () => { tokens: number } | undefined;
};
type Reminder = {
	role: "custom";
	customType: string;
	content: string;
	display: true;
	details: { compactionReminderId: string };
	timestamp: number;
};

function latestCompactionId(ctx: CompactCtx): string | undefined {
	const entry = ctx.sessionManager.getBranch().findLast(entry => entry.type === "compaction");
	return entry && "id" in entry && typeof entry.id === "string" ? entry.id : undefined;
}

function sddInvoked(ctx: CompactCtx): boolean {
	return ctx.sessionManager.getBranch().some(entry => {
		if (entry.type === "custom_message") {
			const { customType, content } = entry as IrcEntry;
			return customType === "skill-prompt" && (content ?? "").includes(SDD_SKILL_PROMPT);
		}
		if (entry.type !== "message") return false;
		const { message } = entry as MessageEntry;
		if (message.role === "user" && !message.synthetic) {
			return messageText(message).trimStart().startsWith(SDD_HEAD);
		}
		return Array.isArray(message.content) && message.content.some(part => part.type === "toolCall" && part.name === "read" && (part.arguments?.path ?? "").startsWith(SDD_SKILL_URI));
	});
}

function messageText(message: BranchMessage): string {
	if (typeof message.content === "string") return message.content;
	return message.content
		.filter(part => part.type === "text")
		.map(part => part.text)
		.join("\n");
}

function latestFollowUp(entries: BranchEntry[], parentId: string | undefined): string | undefined {
	let latest: string | undefined;
	let assignmentPrompt = true;
	for (const entry of entries) {
		if (entry.type === "custom_message") {
			const { customType, details } = entry as IrcEntry;
			if (customType === "irc:incoming" && details?.from === parentId) latest = details?.message ?? latest;
			continue;
		}
		if (entry.type !== "message") continue;
		const { message } = entry as MessageEntry;
		if (message.role !== "user" || message.synthetic) continue;
		if (assignmentPrompt && !message.steering) {
			assignmentPrompt = false;
			continue;
		}
		const text = messageText(message);
		if (message.steering && text.startsWith(BUDGET_NOTICE_PREFIX)) continue;
		const rest = text.startsWith(PARENT_STEER_PREFIX) ? text.slice(PARENT_STEER_PREFIX.length) : text;
		latest = PARENT_STEER_BODY.exec(rest)?.[1] ?? rest;
	}
	return latest;
}

function subagentRestatement(ctx: CompactCtx): string {
	const branch = ctx.sessionManager.getBranch();
	const initIndex = branch.findLastIndex(entry => entry.type === "session_init");
	if (initIndex < 0) return SUBAGENT_REMINDER;
	const { task } = branch[initIndex] as InitEntry;
	const followUp = latestFollowUp(branch.slice(initIndex + 1), ctx.agent.parentId);
	const blocks = [SUBAGENT_REMINDER];
	if (task) blocks.push(`<ORIGINAL_ASSIGNMENT>\n${task}\n</ORIGINAL_ASSIGNMENT>`);
	if (followUp) blocks.push(`<LATEST_FOLLOW_UP>\n${followUp}\n</LATEST_FOLLOW_UP>`);
	return blocks.join("\n\n");
}

export default function (pi: ExtensionAPI) {
	let subagentReminded = false;
	let shakeStartTokens: number | undefined;

	let sessionId: string | undefined;
	let lastCompactionId: string | undefined;
	let shakeDone: PromiseWithResolvers<void> | undefined;
	let pending: Reminder[] = [];
	let pendingSlot: { index: number; role: string | undefined; timestamp: number | undefined } | undefined;

	const resetSession = (_event: unknown, ctx: CompactCtx) => {
		sessionId = ctx.sessionManager.getSessionId();
		lastCompactionId = latestCompactionId(ctx);
		pending = [];
		pendingSlot = undefined;
		shakeDone?.resolve();
		shakeDone = undefined;
		shakeStartTokens = undefined;
	};
	const remind = (ctx: CompactCtx) => {
		sessionId = ctx.sessionManager.getSessionId();
		pending = [];
		pendingSlot = undefined;
		const idle = ctx.isIdle();
		const lastMessage = idle ? undefined
			: ctx.sessionManager.getBranch().findLast((entry): entry is MessageEntry => entry.type === "message");
		const deliverAs = lastMessage?.message.role === "toolResult" ? "aside" : "nextTurn";
		const deliver = (customType: string, content: string) => {
			const message: Reminder = {
				role: "custom", customType, content, display: true, timestamp: Date.now(),
				details: { compactionReminderId: randomUUID() },
			};
			if (!idle) pending.push(message);
			void pi.sendMessage(message, { deliverAs });
		};
		if (ctx.agent.kind === "main") {
			if (sddInvoked(ctx)) deliver("post-compaction-reminder", SDD_REMINDER);
			return;
		}
		if (subagentReminded) return;
		subagentReminded = true;
		deliver("post-compaction-subagent-reminder", subagentRestatement(ctx));
	};

	pi.on("session_start", resetSession);
	pi.on("session_switch", resetSession);
	pi.on("session_tree", resetSession);
	pi.on("session_compact", (event, ctx) => {
		const id = event.compactionEntry.id;
		if (id === lastCompactionId && id !== undefined) return;
		lastCompactionId = id;
		remind(ctx);
	});
	pi.on("context", async (event: ContextEvent, ctx) => {
		if (shakeDone) await shakeDone.promise;
		if (sessionId !== undefined && sessionId !== ctx.sessionManager.getSessionId()) resetSession(event, ctx);
		const id = latestCompactionId(ctx);
		if (id !== undefined && id !== lastCompactionId) {
			lastCompactionId = id;
			remind(ctx);
		}
		if (pending.length === 0) return;
		const missing = pending.filter(reminder => !event.messages.some(message => {
			if (message.role !== "custom") return false;
			const details = message.details;
			return details != null && typeof details === "object" &&
				"compactionReminderId" in details && details.compactionReminderId === reminder.details.compactionReminderId;
		}));
		if (missing.length === 0) {
			pending = [];
			pendingSlot = undefined;
			return;
		}
		const anchor = pendingSlot && event.messages[pendingSlot.index - 1];
		if (!pendingSlot || (pendingSlot.index > 0 &&
			(!anchor || anchor.role !== pendingSlot.role || anchor.timestamp !== pendingSlot.timestamp))) {
			const last = event.messages.at(-1);
			pendingSlot = { index: event.messages.length, role: last?.role, timestamp: last?.timestamp };
		}
		const { index } = pendingSlot;
		return { messages: [...event.messages.slice(0, index), ...missing, ...event.messages.slice(index)] };
	});
	pi.on("auto_compaction_start", (event, ctx) => {
		if (event.action !== "shake") return;
		shakeDone?.resolve();
		shakeDone = Promise.withResolvers<void>();
		shakeStartTokens = ctx.getContextUsage()?.tokens;
	});
	pi.on("auto_compaction_end", (event: ShakeEndEvent, ctx: CompactCtx) => {
		if (event.action !== "shake") return;
		try {
			if (event.aborted || event.skipped || event.errorMessage !== undefined) return;
			pi.appendEntry("compaction-marker", {
				action: event.action,
				tokensBefore: shakeStartTokens,
				tokensAfter: ctx.getContextUsage()?.tokens,
			});
			remind(ctx);
		} finally {
			shakeStartTokens = undefined;
			shakeDone?.resolve();
			shakeDone = undefined;
		}
	});
}
