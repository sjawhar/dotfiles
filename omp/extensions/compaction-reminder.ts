// Re-assert what a compaction loses, in two cases: the sdd process contract for
// a top-level session that invoked the `sdd` skill, and what a subagent was
// told to do, on its first compaction. Every successful automatic shake also
// leaves a `compaction-marker` entry recording the context size before and
// after it.
//
// Until 2026-12-24 a third case re-sent a top-level session's goals document named
// by `STREAM_GOALS` or `~/.config/omp/stream-goals.json`; no session named one in
// the 30 days before, and it was deleted.
//
// A compaction summary paraphrases the conversation; a workflow contract the
// session was following (the sdd skill's agent mapping and gates) rarely
// survives that intact, and the model has no cue that it should re-read it.
// Firing on every compaction of every session was measured as noise: over 15
// sessions that invoked /sdd and 268 compactions, the reminder led to a re-read
// of sdd.md within 60 turns 22 times (8%), and most sessions were not running
// sdd at all. So the reminder is bound to the invocation: it fires only when the
// session branch shows this session loaded the skill. `/sdd` was a command until
// 2026-10-25 and is now the skill `plugins/sjawhar/skills/sdd`, which a session
// can reach three ways, so all three arm it: the `skill-prompt` entry omp
// persists when the user invokes `/skill:sdd`, a `read` of `skill://sdd`, and a
// non-synthetic user message starting with the first line of the skill's body
// (how omp expanded the old command, and how a pasted invocation still looks),
// read from the file itself so a new heading cannot silently disarm it. The
// branch is read at compaction time: it keeps entries from before a committed
// compaction, a shake leaves a markdown heading in place, and a resumed session
// reads the same persisted entries. Once armed, the reminder stays armed for the
// rest of the session; its text tells the model to re-read the skill only while
// it is still following that process. A goal cannot carry the binding: omp's
// `goal` tool is active only in goal mode, which the user enters, so the
// coordinator cannot open one.
//
// Two events carry a compaction. `session_compact` fires after every committed
// one — auto, /compact, remote, snapcompact, handoff, soft — once the summary
// has replaced the history. A shake commits nothing: it swaps old tool output,
// and fenced or XML blocks of 400+ tokens in any message, for recovery
// placeholders in place, and reports only through `auto_compaction_end` with
// action `shake`. That end counts here only when the shake dropped content and
// brought the context back under its threshold (not aborted, not skipped, no
// errorMessage); a shake that fell through leaves it to the method that commits
// after it. Both reminders fire on both events: a shake can drop the
// coordinator's re-read of sdd.md, a plain file read, as readily as a summary
// can. A successful shake also appends a `compaction-marker` custom entry,
// never sent to the model, with the context size before and after it, in every
// session: it is the only record of the size a shake leaves, for any audit of
// what compaction costs (`compaction-event-audit.py` on AGENTC-1288 is one
// reader, counting markers beside committed compaction entries). The fork
// logs the trigger size it decided on at debug level ("Mid-run compaction ran
// between provider calls", "Pre-prompt context maintenance triggered …"), but
// does not pass it to extensions — `auto_compaction_start` carries only
// `reason` and `action` — so both marker figures are `ctx.getContextUsage()`,
// the session's anchored estimate (the last provider-reported prompt size plus
// a local count of what came after it): `tokensBefore` read at
// `auto_compaction_start`, `tokensAfter` after the shake, which folds its own
// savings into that estimate. The fork's trigger figure is computed differently
// (from the last response's billed usage and a stored-context estimate), so
// `tokensBefore` need not equal the logged number. Oh My Pi records each
// reminder as a displayed custom message. While idle or stopping, `nextTurn`
// does not start a request. While working, `aside` normally joins the next
// request at the tool boundary. Maintenance has already saved the tool result
// even if `turn_end` has not reached extensions. If the send misses that
// boundary, the `context` hook supplies the reminder until the native message
// arrives, without writing a second transcript entry or waking an idle agent.
//
// Subagents rebind the parent's extensions to their own runtime, so these
// handlers also run for their compactions. `ctx.agent.kind` tells the two
// apart: `"sub"` for anything spawned — a task subagent, an eval agent, a
// `/tan` clone — and `"main"` for the top-level session. Only the top-level
// session is the coordinator following the sdd process, so the sdd reminder is
// for it alone. A subagent instead gets back what it was told: a summary
// paraphrases the scope limits, forbidden files and required output, and a
// shake can swap a large block of them for a placeholder. So on its first
// compaction it is told to re-check them, and handed, verbatim, the assignment
// it was spawned with and the latest instruction it received after it.
// Later compactions stay quiet: one restatement per session binding. A cold
// revive rebinds fresh extension instances, so a revived subagent gets one
// more, which then carries the follow-up that woke it. State lives in the
// factory closure, never at module scope shared across sessions.
//
// The assignment is the `task` of the branch's `session_init` (the latest,
// should there be more than one): the string the runtime recorded before
// prompting this session with it. A task subagent records it before its first
// prompt, and a `/tan` clone, which forks its parent's whole transcript,
// records its own after the fork — so in a clone the first user message on the
// branch is the parent's prompt, and only `session_init` is this session's
// work. Shake scans only `message` and `custom_message` entries, so
// `session_init` also survives every shake and a cold revive. With no
// `session_init` — nothing spawned through the task executor or `/tan`
// recorded one — the reminder text goes alone.
//
// The assignment is shown for its constraints, not as the current request:
// most subagents reach their first compaction while working on a follow-up,
// and a follow-up never writes a `session_init`. The follow-up restated is the
// latest, after that `session_init`, of: an `irc:incoming` custom message from
// `ctx.agent.parentId` (the parent's message to an idle agent; its raw body is
// `details.message`); any user message flagged `steering`, which is a message
// to a running agent (the parent's IRC message, a person's, or any other
// queued steer, such as an extension's `sendUserMessage` with `deliverAs:
// "steer"`), except the executor's soft-request-budget notice; and a user message
// that is neither synthetic, a steer, nor the prompt that carried the
// assignment (a follow-up turn). A steer counts by its flag; the fork's
// parent-irc template only shapes its text, so when the text still carries that
// wrapper it is unwrapped, and otherwise — a reworded template, or an `<irc>`
// block a shake already swapped for a placeholder — it is restated as it stands.
// The budget notice is a runtime warning, not a decision on the task, and the
// executor enforces the budget itself; persisted, it carries the same role,
// `steering` flag and attribution as a parent's IRC steer, so it is told apart
// by the fork's `[budget notice] ` prefix. A reworded notice would only be
// restated again, never drop an instruction. The root fix is in the fork: send
// the notice as a hidden custom message, as the goal runtime sends its
// `goal-budget-limit`, and this skip goes.
// The lead says a later instruction wins where the two conflict. Only the latest
// one is restated: earlier follow-ups survive through the summary, so an
// intermediate decision that changed a spawn constraint is recalled only as well
// as the summary keeps it, though the lead still ranks it above the original.
//
// A `/tan` clone's committed compaction is restated here and, when the summary
// dropped the request, by the fork's own `/tan` restore as well. The lead's
// "not a new request" framing makes that duplicate harmless, and no compacted
// clone showed up in a 14-day sample, so it is accepted rather than special-
// cased.
//
// The restatement is wrapped in `<ORIGINAL_ASSIGNMENT>` and `<LATEST_FOLLOW_UP>`
// rather than lowercase tags: shake reads a lowercase tag alone on its line as one
// top-level XML span, and would elide a whole 400+ token block as a single
// region the next time it ran. Its opening grammar is lowercase-only (still so
// in pi-agent-core 18.13.1's `shake.ts`), so an uppercase name never matches. A
// large fenced or lowercase-XML block *inside* the restated text is still a
// region of its own.
//
// Everything above that reads the branch reads it through two session reducers
// (session-reads.ts), so a session resumed from its newest compaction's record
// reads no entry before that compaction: `branchTail` keeps the newest
// compaction's id and the role of the newest message, read at every session
// change and request; `assignment` keeps whether the branch shows the sdd skill
// loaded, and the newest `session_init`'s task with the follow-ups after it,
// read only when a reminder is due. On an omp without reducers the same steps
// run over `getBranch()`. Neither the reminders nor the markers are read back,
// so a compaction's record copies none of them (carry rule `none`).
import { randomUUID } from "node:crypto";
import type { ContextEvent, ExtensionAPI } from "@oh-my-pi/pi-coding-agent";
import sddReminder from "./compaction-reminder.md" with { type: "text" };
import subagentReminder from "./compaction-reminder-subagent.md" with { type: "text" };
import sddSkill from "../../plugins/sjawhar/skills/sdd/SKILL.md" with { type: "text" };
import { declareCarryRules, declareReducers, type Reducer, type ReducerManager, readReducer, withHistory } from "./session-reads";

const SDD_REMINDER = sddReminder.trim();
const SUBAGENT_REMINDER = subagentReminder.trim();
/** The first line of the sdd skill's body: how a pasted or expanded invocation starts on the branch. */
const SDD_HEAD = sddSkill.replace(/^---\n[\s\S]*?\n---\n/, "").trim().split("\n")[0];
if (!SDD_HEAD) throw new Error("compaction-reminder: sdd SKILL.md has no body line to recognise it by");
/** How omp labels the `skill-prompt` entry it writes when the user invokes `/skill:sdd`. */
const SDD_SKILL_PROMPT = '"sdd" skill';
/** The skill's own URI: a model-invoked load is a `read` tool call on it. */
const SDD_SKILL_URI = "skill://sdd";
/** The fork's `prompts/steering/parent-irc.md` wrapper, stripped from a steer when present. */
const PARENT_STEER_PREFIX = "[Wait interrupted by message]\n";
const PARENT_STEER_BODY = /^<irc from="parent" agent="[^"]*">\n([\s\S]*)\n<\/irc>$/;
/** The fork's `buildBudgetNotice` (task/executor.ts): a runtime steer, not an instruction. */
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
	sessionManager: ReducerManager & { getBranch: () => BranchEntry[]; getSessionId: () => string };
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

/** The newest compaction on the branch and the role of its newest message. */
type BranchTail = { compactionId: string | null; lastMessageRole: string | null };

function stepTail(state: BranchTail, entry: BranchEntry): void {
	if (entry.type === "compaction") state.compactionId = "id" in entry && typeof entry.id === "string" ? entry.id : null;
	else if (entry.type === "message") state.lastMessageRole = (entry as Partial<MessageEntry>).message?.role ?? null;
}

/** True when `entry` shows this session loaded the sdd skill, in any of its three forms. */
function loadsSdd(entry: BranchEntry): boolean {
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
}

/** Text parts of a message, joined. */
function messageText(message: BranchMessage): string {
	if (typeof message.content === "string") return message.content;
	return message.content
		.filter(part => part.type === "text")
		.map(part => part.text)
		.join("\n");
}

/**
 * The instructions received after the newest `session_init`, as the branch holds them: the latest
 * follow-up turn and the latest IRC message of each sender, each with its place among the entries
 * after that `session_init`, so that the latest from the parent can be told once its name is known.
 */
type FollowUps = { assignmentPrompt: boolean; seen: number; user: [number, string] | null; irc: Record<string, [number, string]> };
/** What the subagent reminder restates: the newest `session_init`'s task and the follow-ups after it. */
type Assignment = { sdd: boolean; init: null | { task: string; followUps: FollowUps } };

/** The key of an IRC sender: `details.from` as `===` compares the parent's name with it. */
const senderKey = (from: unknown) => (from === undefined ? "u" : typeof from === "string" ? `s${from}` : `j${JSON.stringify(from)}`);

function stepFollowUps(state: FollowUps, entry: BranchEntry): void {
	const at = state.seen++;
	if (entry.type === "custom_message") {
		const { customType, details } = entry as IrcEntry;
		if (customType === "irc:incoming" && details?.message != null) state.irc[senderKey(details.from)] = [at, details.message];
		return;
	}
	if (entry.type !== "message") return;
	const { message } = entry as MessageEntry;
	if (message.role !== "user" || message.synthetic) return;
	if (state.assignmentPrompt && !message.steering) {
		// The first plain user message after `session_init` is the prompt that carried the assignment.
		state.assignmentPrompt = false;
		return;
	}
	const text = messageText(message);
	// A reworded notice only gets restated, as before; no instruction is ever dropped.
	if (message.steering && text.startsWith(BUDGET_NOTICE_PREFIX)) return;
	const rest = text.startsWith(PARENT_STEER_PREFIX) ? text.slice(PARENT_STEER_PREFIX.length) : text;
	state.user = [at, PARENT_STEER_BODY.exec(rest)?.[1] ?? rest];
}

function stepAssignment(state: Assignment, entry: BranchEntry): void {
	if (!state.sdd && loadsSdd(entry)) state.sdd = true;
	if (entry.type === "session_init") {
		state.init = { task: (entry as InitEntry).task, followUps: { assignmentPrompt: true, seen: 0, user: null, irc: {} } };
	} else if (state.init) {
		stepFollowUps(state.init.followUps, entry);
	}
}

/** The latest instruction received after the assignment: a follow-up turn, or an IRC message from `parentId`. */
function latestFollowUp(followUps: FollowUps, parentId: string | undefined): string | undefined {
	const fromParent = followUps.irc[senderKey(parentId)];
	const latest = followUps.user && (!fromParent || followUps.user[0] > fromParent[0]) ? followUps.user : fromParent;
	return latest?.[1];
}

/** The subagent reminder: the lead, then the assignment and the latest follow-up when on record. */
function subagentRestatement(assignment: Assignment, parentId: string | undefined): string {
	if (!assignment.init) return SUBAGENT_REMINDER;
	const { task, followUps } = assignment.init;
	const followUp = latestFollowUp(followUps, parentId);
	const blocks = [SUBAGENT_REMINDER];
	if (task) blocks.push(`<ORIGINAL_ASSIGNMENT>\n${task}\n</ORIGINAL_ASSIGNMENT>`);
	if (followUp) blocks.push(`<LATEST_FOLLOW_UP>\n${followUp}\n</LATEST_FOLLOW_UP>`);
	return blocks.join("\n\n");
}

const isObject = (state: unknown): state is Record<string, unknown> => typeof state === "object" && state !== null && !Array.isArray(state);

export const branchTail: Reducer<BranchTail, BranchTail> = {
	id: "compaction-reminder.branch-tail",
	version: 1,
	scope: "path",
	retains: "the id of the newest compaction on the branch and the role of the newest message",
	init: () => ({ compactionId: null, lastMessageRole: null }),
	step: stepTail,
	read: state => state,
	validate: (state: unknown): state is BranchTail => isObject(state) && "compactionId" in state && "lastMessageRole" in state,
};

export const assignment: Reducer<Assignment, Assignment> = {
	id: "compaction-reminder.assignment",
	version: 1,
	scope: "path",
	retains: "whether the branch loaded the sdd skill; the newest session_init's task, its latest follow-up turn and each sender's latest IRC message after it",
	init: () => ({ sdd: false, init: null }),
	step: stepAssignment,
	read: state => state,
	validate: (state: unknown): state is Assignment => isObject(state) && typeof state.sdd === "boolean" && "init" in state,
};

/** `reducer`'s answer, or on an omp without reducers its steps over `getBranch()`. */
function readBranch<State>(ctx: CompactCtx, reducer: Reducer<State, State>): State {
	return readReducer(ctx.sessionManager, reducer, undefined, () => {
		const state = reducer.init();
		for (const entry of ctx.sessionManager.getBranch()) reducer.step(state, entry, { onPath: true });
		return state;
	});
}

export default function (pi: ExtensionAPI) {
	let subagentReminded = false;
	let shakeStartTokens: number | undefined;

	let sessionId: string | undefined;
	let lastCompactionId: string | undefined;
	let shakeDone: PromiseWithResolvers<void> | undefined;
	let pending: Reminder[] = [];
	let pendingSlot: { index: number; role: string | undefined; timestamp: number | undefined } | undefined;

	// The skill's first line joins the digest: a state folded under another head is not read.
	declareReducers(pi, [branchTail, assignment], { sddHead: SDD_HEAD });
	declareCarryRules(pi, ["post-compaction-reminder", "post-compaction-subagent-reminder", "compaction-marker"].map(name => [name, "none"]));

	const resetSession = (_event: unknown, ctx: CompactCtx) => {
		sessionId = ctx.sessionManager.getSessionId();
		pending = [];
		pendingSlot = undefined;
		shakeDone?.resolve();
		shakeDone = undefined;
		shakeStartTokens = undefined;
		return withHistory(ctx.sessionManager, "compaction-reminder: the branch's newest compaction", () => {
			lastCompactionId = readBranch(ctx, branchTail).compactionId ?? undefined;
		});
	};
	const remind = (ctx: CompactCtx) => {
		sessionId = ctx.sessionManager.getSessionId();
		pending = [];
		pendingSlot = undefined;
		const idle = ctx.isIdle();
		const main = ctx.agent.kind === "main";
		if (!main) {
			if (subagentReminded) return;
			subagentReminded = true;
		}
		return withHistory(ctx.sessionManager, "compaction-reminder: what the branch says to restate", () => {
			const lastMessageRole = idle ? undefined : readBranch(ctx, branchTail).lastMessageRole;
			const said = readBranch(ctx, assignment);
			const deliverAs = lastMessageRole === "toolResult" ? "aside" : "nextTurn";
			const deliver = (customType: string, content: string) => {
				const message: Reminder = {
					role: "custom", customType, content, display: true, timestamp: Date.now(),
					details: { compactionReminderId: randomUUID() },
				};
				if (!idle) pending.push(message);
				void pi.sendMessage(message, { deliverAs });
			};
			if (!main) deliver("post-compaction-subagent-reminder", subagentRestatement(said, ctx.agent.parentId));
			else if (said.sdd) deliver("post-compaction-reminder", SDD_REMINDER);
		});
	};

	pi.on("session_start", resetSession);
	pi.on("session_switch", resetSession);
	pi.on("session_tree", resetSession);
	pi.on("session_compact", (event, ctx) => {
		const id = event.compactionEntry.id;
		if (id === lastCompactionId && id !== undefined) return;
		lastCompactionId = id;
		return remind(ctx);
	});
	pi.on("context", async (event: ContextEvent, ctx) => {
		// Shake itself makes no provider call. Its end notification can still
		// be running when the loop reaches this request.
		if (shakeDone) await shakeDone.promise;
		if (sessionId !== undefined && sessionId !== ctx.sessionManager.getSessionId()) await resetSession(event, ctx);
		const id = await withHistory(ctx.sessionManager, "compaction-reminder: the branch's newest compaction", () =>
			readBranch(ctx, branchTail).compactionId ?? undefined);
		if (id !== undefined && id !== lastCompactionId) {
			// A committed compaction can resume the loop before its notification.
			lastCompactionId = id;
			await remind(ctx);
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
		// A provider that matches only whole stored prefixes re-bills the full history on every
		// request if the reminder moves behind each new message. So it keeps the slot of its first
		// request until native delivery, or takes the current end if the history lost that anchor.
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
		const settle = () => {
			shakeStartTokens = undefined;
			shakeDone?.resolve();
			shakeDone = undefined;
		};
		// A shake that fell through carries an errorMessage; the method after it commits and reminds.
		let reminding: Promise<void> | undefined;
		try {
			if (event.aborted || event.skipped || event.errorMessage !== undefined) return;
			pi.appendEntry("compaction-marker", {
				action: event.action,
				tokensBefore: shakeStartTokens,
				tokensAfter: ctx.getContextUsage()?.tokens,
			});
			const result = remind(ctx);
			if (result instanceof Promise) reminding = result;
		} finally {
			// A remind that waits for the session's older entries settles the shake once it has sent.
			if (!reminding) settle();
		}
		return reminding?.finally(settle);
	});
}
