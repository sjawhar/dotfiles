import { describe, expect, test } from "bun:test";
import extension, { assignment, branchTail } from "../compaction-reminder";
import { cuts, type Resumed, resumed } from "./resumed-session";
import sddSkill from "../../../plugins/sjawhar/skills/sdd/SKILL.md" with { type: "text" };

type Pi = Parameters<typeof extension>[0];
type Sent = {
	message: { customType: string; content: string; display: boolean; details?: unknown };
	options: { deliverAs?: string };
};
type Entry = Record<string, unknown> & { type: string };
type Kind = "main" | "sub";

const PARENT = "Main";
const ASSIGNMENT = `# Target\n- \`omp/config.yml\` only\n\nNon-goals: the fork.\n\n${"Restate every constraint. ".repeat(80)}\n\nReport the commit sha.`;
const SHAKEN = "[shaken ~600 tokens — recover: artifact://7 (region 1)]";

const user = (text: string): Entry => ({ type: "message", message: { role: "user", content: [{ type: "text", text }] } });
const assistant = (text: string): Entry => ({ type: "message", message: { role: "assistant", content: [{ type: "text", text }] } });
const waitCall = { role: "assistant", content: [{ type: "toolCall", id: "wait-1", name: "wait", arguments: {} }] };
const waitResult = { role: "toolResult", toolCallId: "wait-1", toolName: "wait", content: [{ type: "text", text: "wait ended" }] };
const waitHistory = [waitCall, waitResult];
const waitEntries: Entry[] = waitHistory.map(message => ({ type: "message", message }));
const sessionInit = (task: string): Entry => ({ type: "session_init", systemPrompt: "you are a subagent", task, tools: [] });
const compaction: Entry = { type: "compaction", summary: "paraphrase" };
/** A pasted sdd invocation as omp puts it on the branch: the skill's body, then the arguments. */
const SDD_INVOCATION = `${sddSkill.replace(/^---\n[\s\S]*?\n---\n/, "").trim()}\n\nship it`;
const sddInvocation = user(SDD_INVOCATION);
/** The entry omp persists when the user invokes `/skill:sdd`. */
const sddSkillPrompt: Entry = {
	type: "custom_message",
	customType: "skill-prompt",
	content: `[IMPORTANT: User invoked the "sdd" skill; follow its instructions. Full skill below.]\n\n${sddSkill}`,
	display: true,
};
/** A model-invoked load: the assistant's `read` tool call on the skill URI. */
const sddSkillRead: Entry = {
	type: "message",
	message: { role: "assistant", content: [{ type: "toolCall", name: "read", arguments: { path: "skill://sdd" } }] },
};
/** An IRC message delivered to an idle agent, as the fork persists it. */
const ircIncoming = (from: string, message: string): Entry => ({
	type: "custom_message",
	customType: "irc:incoming",
	content: `<irc>\nIncoming IRC message from agent \`${from}\`:\n\n${message}\n</irc>`,
	display: true,
	details: { id: `${from}-1`, from, message },
});
/** The parent's IRC message to a running subagent: a steer rendered from the fork's parent-irc template. */
const parentSteer = (message: string): Entry => ({
	type: "message",
	message: {
		role: "user",
		content: `[Wait interrupted by message]\n<irc from="parent" agent="${PARENT}">\n${message}\n</irc>`,
		steering: true,
		attribution: "agent",
	},
});
const yieldReminder: Entry = {
	type: "message",
	message: { role: "user", content: "You must call yield.", attribution: "agent", synthetic: true },
};
/** What a binding's session manager is: every entry loaded (`getBranch`), or one resumed at a cut. */
type Manager = (branch: Entry[]) => Partial<Resumed["manager"]>;
const context = (kind: Kind, branch: Entry[], idle: boolean, tokens?: number, manager?: Manager) => ({
	agent: { kind, parentId: kind === "sub" ? PARENT : undefined },
	sessionManager: { getBranch: () => branch, getSessionId: () => SESSION_ID, ...manager?.(branch) },
	isIdle: () => idle,
	getContextUsage: () => (tokens === undefined ? undefined : { tokens, contextWindow: 1_000_000, percent: 0 }),
});

const SESSION_ID = "01a00000-0000-7000-8000-000000000001";

/** One session binding of the extension, driven through a fake `pi`; `extra` adds members to it. */
function bind(manager?: Manager, extra: Record<string, unknown> = {}) {
	const handlers = new Map<string, (event: unknown, ctx: unknown) => unknown>();
	const sent: Sent[] = [];
	const entries: Array<[string, unknown]> = [];
	const pi = {
		on: (event: string, handler: (event: unknown, ctx: unknown) => unknown) => handlers.set(event, handler),
		sendMessage: (message: Sent["message"], options: Sent["options"]) => sent.push({ message, options }),
		appendEntry: (customType: string, data: unknown) => entries.push([customType, data]),
		...extra,
	} as unknown as Pi;
	extension(pi);
	const emit = (event: string, payload: unknown, ctx?: unknown) => handlers.get(event)?.(payload, ctx);
	return {
		sent,
		entries,
		compact: (kind: Kind, branch: Entry[], idle: boolean) =>
			emit("session_compact", { compactionEntry: branch.findLast(entry => entry.type === "compaction") ?? compaction }, context(kind, branch, idle, undefined, manager)),
		request: async (kind: Kind, branch: Entry[], messages: unknown[]) => {
			const result = await emit("context", { type: "context", messages }, context(kind, branch, false, undefined, manager));
			return (result as { messages?: unknown[] } | undefined)?.messages ?? messages;
		},
		start: (kind: Kind, branch: Entry[]) => emit("session_start", { type: "session_start" }, context(kind, branch, true, undefined, manager)),
		shakeStart: (kind: Kind, tokens: number) =>
			emit("auto_compaction_start", { reason: "threshold", action: "shake" }, context(kind, [], false, tokens, manager)),
		shakeEnd: (kind: Kind, branch: Entry[], idle: boolean, outcome: Record<string, unknown>, tokens?: number) =>
			emit(
				"auto_compaction_end",
				{ action: "shake", result: undefined, aborted: false, willRetry: false, ...outcome },
				context(kind, branch, idle, tokens, manager)
			),
	};
}

/** What a binding sent, without the fields each send draws afresh. */
const sentShape = (sent: Sent[]) => sent.map(({ message: { customType, content, display }, options }) => ({ customType, content, display, options }));

const subagentLead = async () =>
	(await Bun.file(new URL("../compaction-reminder-subagent.md", import.meta.url)).text()).trim();

/**
 * Shake's top-level XML grammar, from `packages/agent/src/compaction/shake.ts`
 * (`OPENING_XML`, `CLOSING_XML`, `scanTextForBlockRanges`) at omp
 * 18.4.3-sami.20260929-152920. A matching tag on its own line opens a span, and a
 * span of 400+ tokens in a custom message is one elidable region — which is why the
 * restated text must not sit inside one. Models tags only: a fenced block inside the
 * restated text is still a region of its own. Re-prove against the fork with
 * `collectShakeRegions` when omp moves.
 */
function xmlSpansOf(text: string): Array<{ start: number; end: number }> {
	const opening = /^<([a-z_-]+)(?:\s+[^>]*)?>$/;
	const closing = /^<\/([a-z_-]+)>$/;
	const spans: Array<{ start: number; end: number }> = [];
	const stack: string[] = [];
	let start = -1;
	text.split("\n").forEach((line, index) => {
		const open = opening.exec(line);
		if (open) {
			if (stack.length === 0) start = index;
			stack.push(open[1]);
			return;
		}
		const close = closing.exec(line);
		if (close && stack.length > 0 && stack[stack.length - 1] === close[1]) {
			stack.pop();
			if (stack.length === 0) spans.push({ start, end: index });
		}
	});
	return spans;
}

describe("compaction-reminder", () => {
	test("a subagent's first compaction restates its assignment after the reminder text", async () => {
		const session = bind();
		session.compact("sub", [sessionInit(ASSIGNMENT), user(ASSIGNMENT), assistant("working"), compaction], true);

		expect(session.sent).toHaveLength(1);
		const [{ message }] = session.sent;
		expect(message.customType).toBe("post-compaction-subagent-reminder");
		expect(message.display).toBe(true);
		expect(message.content.startsWith(await subagentLead())).toBe(true);
		expect(message.content).toContain(ASSIGNMENT);
		expect(message.content).not.toContain("LATEST_FOLLOW_UP>");
	});

	test("the assignment is the branch's session_init task, not its first user message", () => {
		const session = bind();
		// A `/tan` clone: the fork carries the parent session's whole transcript, then
		// the clone records its own session_init and prompts with its own work.
		session.compact(
			"sub",
			[
				user("the parent's first prompt"),
				ircIncoming(PARENT, "a message to the parent session"),
				assistant("parent working"),
				sessionInit("the clone's own work"),
				user("the clone's own work"),
				compaction,
			],
			true
		);

		expect(session.sent).toHaveLength(1);
		expect(session.sent[0].message.content).toContain("the clone's own work");
		expect(session.sent[0].message.content).not.toContain("the parent's first prompt");
		expect(session.sent[0].message.content).not.toContain("a message to the parent session");
	});

	test("the dispatcher's latest follow-up is restated after the assignment", () => {
		const session = bind();
		session.compact(
			"sub",
			[
				sessionInit(ASSIGNMENT),
				user(ASSIGNMENT),
				assistant("done; yielding"),
				ircIncoming(PARENT, "round 2: fix the first finding"),
				ircIncoming("Peer", "a peer's chatter"),
				yieldReminder,
				ircIncoming(PARENT, "round 3: also fix the second; report both shas"),
				compaction,
			],
			true
		);

		const { content } = session.sent[0].message;
		expect(content).toContain(ASSIGNMENT);
		expect(content).toContain("<LATEST_FOLLOW_UP>\nround 3: also fix the second; report both shas\n</LATEST_FOLLOW_UP>");
		expect(content).not.toContain("round 2");
		expect(content).not.toContain("a peer's chatter");
		expect(content).not.toContain("You must call yield.");
		expect(content.indexOf("<ORIGINAL_ASSIGNMENT>")).toBeLessThan(content.indexOf("<LATEST_FOLLOW_UP>"));
	});

	test("a steer whose <irc> block a shake already swapped out is restated as it stands, not skipped", () => {
		const session = bind();
		const shakenSteer: Entry = {
			type: "message",
			message: { role: "user", content: `[Wait interrupted by message]\n${SHAKEN}`, steering: true, attribution: "agent" },
		};
		session.compact("sub", [sessionInit(ASSIGNMENT), user(ASSIGNMENT), ircIncoming(PARENT, "an older follow-up"), shakenSteer, compaction], true);

		expect(session.sent[0].message.content).toContain(`<LATEST_FOLLOW_UP>\n${SHAKEN}\n</LATEST_FOLLOW_UP>`);
		expect(session.sent[0].message.content).not.toContain("an older follow-up");
	});

	test("a parent's steer to a running subagent is restated by its body", () => {
		const session = bind();
		session.compact("sub", [sessionInit(ASSIGNMENT), user(ASSIGNMENT), parentSteer("stop at the tests"), compaction], true);

		const { content } = session.sent[0].message;
		expect(content).toContain("<LATEST_FOLLOW_UP>\nstop at the tests\n</LATEST_FOLLOW_UP>");
		expect(content).not.toContain("[Wait interrupted by message]");
	});

	test("a steer counts by its flag, whatever its wrapper says", () => {
		const session = bind();
		// The parent-irc template's first line, reworded: the steer is still the latest instruction.
		const reworded: Entry = {
			type: "message",
			message: {
				role: "user",
				content: `[Wait interrupted by a message]\n<irc from="parent" agent="${PARENT}">\nround 3: STOP, output TALLY-11 instead\n</irc>`,
				steering: true,
				attribution: "agent",
			},
		};
		const branch = [sessionInit(ASSIGNMENT), user(ASSIGNMENT), ircIncoming(PARENT, "round 2: output TALLY-10"), reworded, compaction];
		session.compact("sub", branch, true);

		const { content } = session.sent[0].message;
		expect(content).toContain("round 3: STOP, output TALLY-11 instead");
		expect(content).not.toContain("round 2: output TALLY-10");
	});

	test("a person's steer is a follow-up too", () => {
		const session = bind();
		const personSteer: Entry = {
			type: "message",
			message: { role: "user", content: "use the staging bucket", steering: true, attribution: "user" },
		};
		session.compact("sub", [sessionInit(ASSIGNMENT), user(ASSIGNMENT), ircIncoming(PARENT, "round 2"), personSteer, compaction], true);

		expect(session.sent[0].message.content).toContain("<LATEST_FOLLOW_UP>\nuse the staging bucket\n</LATEST_FOLLOW_UP>");
	});

	test("the executor's budget notice is not a follow-up, so the parent's steer before it stays the latest", () => {
		const session = bind();
		// `buildBudgetNotice` in the fork's task/executor.ts, sent as a steer with the parent's own fields.
		const budgetNotice: Entry = {
			type: "message",
			message: {
				role: "user",
				content: [{ type: "text", text: "[budget notice] You have used 200 requests in this run (soft budget: 200). Wrap up now." }],
				steering: true,
				attribution: "agent",
			},
		};
		const branch = [sessionInit(ASSIGNMENT), user(ASSIGNMENT), parentSteer("also fix the second finding; report both shas"), budgetNotice, compaction];
		session.compact("sub", branch, true);
		const noticeOnly = bind();
		noticeOnly.compact("sub", [sessionInit(ASSIGNMENT), user(ASSIGNMENT), budgetNotice, compaction], true);

		expect(session.sent[0].message.content).toContain(
			"<LATEST_FOLLOW_UP>\nalso fix the second finding; report both shas\n</LATEST_FOLLOW_UP>"
		);
		expect(session.sent[0].message.content).not.toContain("[budget notice]");
		expect(noticeOnly.sent[0].message.content).not.toContain("LATEST_FOLLOW_UP>");
	});

	test("a follow-up turn is restated, and the prompt that carried the assignment is not", () => {
		const followUp = bind();
		followUp.compact("sub", [sessionInit(ASSIGNMENT), user(ASSIGNMENT), assistant("done"), user("now the docs"), compaction], true);
		const initialOnly = bind();
		initialOnly.compact("sub", [sessionInit(ASSIGNMENT), user(ASSIGNMENT), assistant("working"), compaction], true);

		expect(followUp.sent[0].message.content).toContain("<LATEST_FOLLOW_UP>\nnow the docs\n</LATEST_FOLLOW_UP>");
		expect(initialOnly.sent[0].message.content).not.toContain("LATEST_FOLLOW_UP>");
	});

	test("a shaken user message does not reach the restatement", () => {
		const session = bind();
		session.compact("sub", [sessionInit(ASSIGNMENT), user(SHAKEN), compaction], true);

		expect(session.sent[0].message.content).toContain(ASSIGNMENT);
		expect(session.sent[0].message.content).not.toContain(SHAKEN);
	});

	test("a subagent whose branch has no session_init gets the reminder text alone", async () => {
		const session = bind();
		session.compact("sub", [user(ASSIGNMENT), ircIncoming(PARENT, "a follow-up"), compaction], true);

		expect(session.sent).toHaveLength(1);
		expect(session.sent[0].message.content).toBe(await subagentLead());
	});

	test("no span shake would elide encloses the restated assignment or follow-up", () => {
		const session = bind();
		const followUp = `round 2.\n\n${"Keep every constraint. ".repeat(80)}`;
		session.compact("sub", [sessionInit(ASSIGNMENT), user(ASSIGNMENT), ircIncoming(PARENT, followUp), compaction], true);
		const { content } = session.sent[0].message;

		const assignmentLine = content.split("\n").indexOf(ASSIGNMENT.split("\n")[0]);
		expect(assignmentLine).toBeGreaterThan(0);
		expect(content).toContain(followUp);
		expect(xmlSpansOf(content).filter(span => span.end >= assignmentLine)).toEqual([]);
	});

	test("a subagent's later compactions send nothing", () => {
		const session = bind();
		const branch = [sessionInit(ASSIGNMENT), compaction];
		session.compact("sub", branch, true);
		session.compact("sub", [...branch, compaction], true);

		expect(session.sent).toHaveLength(1);
	});

	test("each subagent binding gets its own first-compaction reminder", () => {
		const first = bind();
		const second = bind();
		first.compact("sub", [sessionInit(ASSIGNMENT), compaction], true);
		second.compact("sub", [sessionInit(ASSIGNMENT), compaction], true);

		expect(first.sent).toHaveLength(1);
		expect(second.sent).toHaveLength(1);
	});

	test("a shake that dropped content is a subagent's first compaction", () => {
		const session = bind();
		session.shakeEnd("sub", [sessionInit(ASSIGNMENT), user(SHAKEN), ...waitEntries], false, { skipped: false });

		expect(session.sent.map(s => [s.message.customType, s.options.deliverAs])).toEqual([
			["post-compaction-subagent-reminder", "aside"],
		]);
		expect(session.sent[0].message.content).toContain(ASSIGNMENT);
		session.compact("sub", [sessionInit(ASSIGNMENT), user(SHAKEN), compaction], false);
		expect(session.sent).toHaveLength(1);
	});

	test("a shake that drops nothing, falls through or aborts leaves the reminder to the compaction that follows", () => {
		const session = bind();
		const branch = [sessionInit(ASSIGNMENT)];
		const fellThrough = "Auto-shake reclaimed ~9000 tokens but context is still above the threshold; trying the next preferred compaction method.";
		session.shakeEnd("sub", branch, true, { skipped: true });
		session.shakeEnd("sub", branch, true, { skipped: false, errorMessage: fellThrough });
		session.shakeEnd("sub", branch, true, { aborted: true });
		expect(session.sent).toHaveLength(0);

		session.compact("sub", [...branch, compaction], true);
		expect(session.sent).toHaveLength(1);
	});

	test("a successful shake leaves a marker with the context size before and after, in any session", () => {
		const sub = bind();
		sub.shakeStart("sub", 64_235);
		sub.shakeEnd("sub", [sessionInit(ASSIGNMENT)], false, { skipped: false }, 41_020);
		const main = bind();
		main.shakeStart("main", 851_384);
		main.shakeEnd("main", [], false, { skipped: false }, 402_117);

		expect(sub.entries).toEqual([["compaction-marker", { action: "shake", tokensBefore: 64_235, tokensAfter: 41_020 }]]);
		expect(main.entries).toEqual([["compaction-marker", { action: "shake", tokensBefore: 851_384, tokensAfter: 402_117 }]]);
	});

	test("a shake that drops nothing, falls through or aborts leaves no marker", () => {
		const session = bind();
		for (const outcome of [{ skipped: true }, { skipped: false, errorMessage: "still above the threshold" }, { aborted: true }]) {
			session.shakeStart("sub", 64_000);
			session.shakeEnd("sub", [sessionInit(ASSIGNMENT)], false, outcome, 63_000);
		}

		expect(session.entries).toEqual([]);
	});

	test("a subagent compacting mid-run gets the reminder as an aside", () => {
		const session = bind();
		session.compact("sub", [sessionInit(ASSIGNMENT), ...waitEntries, compaction], false);

		expect(session.sent).toHaveLength(1);
		expect(session.sent[0].options.deliverAs).toBe("aside");
	});

	test.each(["compaction", "shake"])("the first request after a mid-run %s carries the reminder even if the message queue missed it", async (method) => {
		const session = bind();
		const branch = [sessionInit(ASSIGNMENT), user(ASSIGNMENT)];
		const history = [waitCall, waitResult];
		expect(await session.request("sub", branch, [])).toEqual([]);
		branch.push(...waitEntries);

		// The fork awaits maintenance, not the turn_end subscribers or the ensuing
		// sendMessage call. The next request can be prepared before either queue delivers.
		let next: unknown[];
		if (method === "compaction") {
			branch.push({ ...compaction, id: "cut-1" });
			next = await session.request("sub", branch, history);
			session.compact("sub", branch, false);
		} else {
			session.shakeStart("sub", 64_235);
			const request = session.request("sub", branch, history);
			session.shakeEnd("sub", branch, false, { skipped: false }, 41_020);
			next = await request;
		}
		expect(next).toEqual([
			...history,
			expect.objectContaining({
				role: "custom",
				customType: "post-compaction-subagent-reminder",
				content: expect.stringContaining(ASSIGNMENT),
			}),
		]);

		// Native delivery still owns the single transcript entry. Once it reaches
		// the request history, the extension must not inject a second copy.
		expect(session.sent).toHaveLength(1);
		expect(session.sent[0].options.deliverAs).toBe("aside");
		const recorded = { role: "custom", ...session.sent[0].message, timestamp: 1 };
		expect(recorded.display).toBe(true);
		expect(await session.request("sub", branch, [...history, recorded])).toEqual([...history, recorded]);
	});

	test("a pending next-turn reminder keeps its first request as the prefix of later requests", async () => {
		const session = bind();
		const last = { role: "assistant", content: [{ type: "text", text: "continue the work" }], timestamp: 100 };
		const branch = [sddInvocation, { type: "message", message: last }, { ...compaction, id: "cut-1" }];
		session.compact("main", branch, false);
		expect(session.sent.map(s => s.options.deliverAs)).toEqual(["nextTurn"]);

		const history = [last];
		const first = await session.request("main", branch, history);
		expect(first).toEqual([...history, expect.objectContaining({ customType: "post-compaction-reminder" })]);

		const next = await session.request("main", branch, [{ ...last }, ...waitHistory]);
		expect(JSON.stringify(next.slice(0, first.length))).toBe(JSON.stringify(first));
		expect(next.slice(first.length)).toEqual(waitHistory);

		const rewritten = [{ ...last, timestamp: 200 }];
		const afterRewrite = await session.request("main", branch, rewritten);
		expect(afterRewrite).toEqual([...rewritten, first[1]]);
		expect(await session.request("main", branch, [...rewritten, ...waitHistory])).toEqual([...afterRewrite, ...waitHistory]);
	});

	test("a subagent compacting while idle, or at the end of its run, gets the reminder on the next turn", () => {
		const idle = bind();
		idle.compact("sub", [sessionInit(ASSIGNMENT), ...waitEntries, compaction], true);
		const runEnd = bind();
		runEnd.compact("sub", [sessionInit(ASSIGNMENT), ...waitEntries, assistant("done"), compaction], false);

		expect(idle.sent.map(s => s.options.deliverAs)).toEqual(["nextTurn"]);
		expect(runEnd.sent.map(s => s.options.deliverAs)).toEqual(["nextTurn"]);
	});

	test("a top-level session that never invoked sdd gets nothing, compaction or shake", () => {
		const session = bind();
		session.compact("main", [sessionInit(ASSIGNMENT), user(ASSIGNMENT), compaction], true);
		// The skill text only quoted inside a message, or injected by the harness, is no invocation.
		const quoted = user(`Look at this:\n${SDD_INVOCATION}`);
		const synthetic: Entry = { type: "message", message: { role: "user", content: [{ type: "text", text: SDD_INVOCATION }], synthetic: true } };
		const otherSkill: Entry = { type: "custom_message", customType: "skill-prompt", content: '[IMPORTANT: User invoked the "analyze" skill; follow its instructions.]', display: true };
		const otherRead: Entry = { type: "message", message: { role: "assistant", content: [{ type: "toolCall", name: "read", arguments: { path: "skill://analyze" } }] } };
		session.compact("main", [quoted, synthetic, otherSkill, otherRead, compaction], true);
		session.shakeEnd("main", [quoted, synthetic, otherSkill, otherRead], true, { skipped: false });

		expect(session.sent).toHaveLength(0);
	});

	test.each([
		["pasted body", () => sddInvocation],
		["/skill:sdd", () => sddSkillPrompt],
		["read skill://sdd", () => sddSkillRead],
	])("a top-level session that invoked sdd by %s gets the sdd reminder on every compaction and shake", async (_name, invocation) => {
		const sddText = (await Bun.file(new URL("../compaction-reminder.md", import.meta.url)).text()).trim();
		const session = bind();
		const branch = [user(ASSIGNMENT), invocation(), compaction];
		session.compact("main", branch, true);
		session.compact("main", [...branch, ...waitEntries, compaction], false);
		session.shakeEnd("main", [...branch, ...waitEntries, compaction], false, { skipped: false });

		expect(session.sent.map(s => [s.message.customType, s.message.content, s.options.deliverAs])).toEqual([
			["post-compaction-reminder", sddText, "nextTurn"],
			["post-compaction-reminder", sddText, "aside"],
			["post-compaction-reminder", sddText, "aside"],
		]);
	});
});

/** A manager resumed at `cut` over the branch of each call, shared by every call of one binding. */
function resumedAt(cut: number, options: { fenceReads?: boolean } = {}) {
	let session: Resumed | undefined;
	let branch: Entry[] = [];
	const manager: Manager = current => {
		branch = current;
		session ??= resumed(() => branch, cut, options);
		return session.manager;
	};
	return { manager, loads: () => session?.loads ?? [] };
}

describe("compaction-reminder on a session resumed from a compaction's record", () => {
	const scenarios: Array<[name: string, kind: Kind, branch: Entry[], idle: boolean]> = [
		["a subagent's assignment, its parent's IRC and steer, another agent's IRC", "sub", [
			sessionInit(ASSIGNMENT), user(ASSIGNMENT), assistant("working"), ircIncoming(PARENT, "first follow-up"),
			parentSteer("stop at the tests"), ircIncoming("Other", "not the parent"), compaction,
		], true],
		["a clone's own session_init after its parent's", "sub", [
			user("the parent's prompt"), sessionInit("the parent's task"), user("the parent's task"), ircIncoming(PARENT, "to the parent"),
			sessionInit(ASSIGNMENT), user(ASSIGNMENT), compaction,
		], true],
		["a follow-up turn before the parent's latest IRC", "sub", [
			sessionInit(ASSIGNMENT), user(ASSIGNMENT), user("now the docs"), ircIncoming(PARENT, "and the changelog"), compaction,
		], true],
		["the parent's IRC before the latest follow-up turn", "sub", [
			sessionInit(ASSIGNMENT), user(ASSIGNMENT), ircIncoming(PARENT, "and the changelog"), yieldReminder, user("now the docs"), compaction,
		], true],
		["a subagent compacting mid-run", "sub", [sessionInit(ASSIGNMENT), ...waitEntries, compaction], false],
		["a subagent with no session_init", "sub", [user(ASSIGNMENT), ircIncoming(PARENT, "a follow-up"), compaction], true],
		["sdd by its pasted body", "main", [user(ASSIGNMENT), sddInvocation, ...waitEntries, compaction], false],
		["sdd by /skill:sdd", "main", [user(ASSIGNMENT), sddSkillPrompt, compaction, assistant("done"), compaction], true],
		["sdd by read skill://sdd", "main", [sddSkillRead, ...waitEntries, compaction], false],
		["a top-level session that never invoked sdd", "main", [sessionInit(ASSIGNMENT), user(`Look at this:\n${SDD_INVOCATION}`), compaction], true],
	];

	test.each(scenarios)("%s: every cut sends what a fully loaded session sends, and loads no older entry", (_name, kind, branch, idle) => {
		const full = bind();
		full.compact(kind, branch, idle);
		expect(full.sent.length).toBeLessThanOrEqual(1);
		for (const cut of cuts(branch.length)) {
			const at = resumedAt(cut);
			const session = bind(at.manager);
			expect(session.compact(kind, branch, idle)).not.toBeInstanceOf(Promise);
			expect({ cut, sent: sentShape(session.sent) }).toEqual({ cut, sent: sentShape(full.sent) });
			expect(at.loads()).toEqual([]);
		}
	});

	test("a resumed session's requests remind of a compaction after the start, not of one before it", async () => {
		const branch = [sessionInit(ASSIGNMENT), user(ASSIGNMENT), { ...compaction, id: "cut-1" }, assistant("working")];
		for (const cut of cuts(branch.length)) {
			const at = resumedAt(cut);
			const session = bind(at.manager);
			const current = [...branch];
			await session.start("sub", current);
			expect(await session.request("sub", current, [])).toEqual([]);
			current.push({ ...compaction, id: "cut-2" });
			const next = await session.request("sub", current, []);
			expect(next).toEqual([expect.objectContaining({ customType: "post-compaction-subagent-reminder", content: expect.stringContaining(ASSIGNMENT) })]);
			expect(session.sent).toHaveLength(1);
			expect(at.loads()).toEqual([]);
		}
	});

	test("a record omp cannot read loads the older entries once, and the reminder is sent once", async () => {
		const branch = [sessionInit(ASSIGNMENT), user(ASSIGNMENT), ircIncoming(PARENT, "a follow-up"), compaction];
		const full = bind();
		full.compact("sub", branch, true);
		const at = resumedAt(2, { fenceReads: true });
		const session = bind(at.manager);
		await session.compact("sub", branch, true);
		await session.compact("sub", [...branch, compaction], true);
		expect(sentShape(session.sent)).toEqual(sentShape(full.sent));
		expect(at.loads()).toEqual(["compaction-reminder: what the branch says to restate"]);

		const started = resumedAt(2, { fenceReads: true });
		await bind(started.manager).start("main", branch);
		expect(started.loads()).toEqual(["compaction-reminder: the branch's newest compaction"]);
	});

	test("a shake whose reminder waits for the older entries still leaves its marker and lets the next request through", async () => {
		const branch = [sddSkillPrompt, user(SHAKEN), ...waitEntries];
		const at = resumedAt(1, { fenceReads: true });
		const session = bind(at.manager);
		session.shakeStart("main", 64_235);
		const request = session.request("main", branch, waitHistory);
		await session.shakeEnd("main", branch, false, { skipped: false }, 41_020);
		expect(await request).toEqual([...waitHistory, expect.objectContaining({ customType: "post-compaction-reminder" })]);
		expect(session.entries).toEqual([["compaction-marker", { action: "shake", tokensBefore: 64_235, tokensAfter: 41_020 }]]);
		expect(session.sent.map(s => s.options.deliverAs)).toEqual(["aside"]);
		expect(at.loads()).toHaveLength(1);
	});

	test("it registers its two reducers with the sdd head, and copies no reminder or marker into a record", () => {
		const reducers: Array<[string, unknown]> = [];
		const rules: Array<[string, unknown]> = [];
		bind(undefined, {
			registerSessionReducer: (reducer: { id: string }, settings: unknown) => reducers.push([reducer.id, settings]),
			registerCarryRule: (name: string, rule: unknown) => rules.push([name, rule]),
		});
		const sddHead = sddSkill.replace(/^---\n[\s\S]*?\n---\n/, "").trim().split("\n")[0];
		expect(reducers).toEqual([[branchTail.id, { sddHead }], [assignment.id, { sddHead }]]);
		expect(rules).toEqual([["post-compaction-reminder", "none"], ["post-compaction-subagent-reminder", "none"], ["compaction-marker", "none"]]);
	});

	test("a host that refuses a reducer or a carry rule still binds the extension, and says so", () => {
		const warnings: string[] = [];
		const refuse = () => { throw new Error("refused"); };
		const session = bind(undefined, { registerSessionReducer: refuse, registerCarryRule: refuse, logger: { warn: (message: string) => warnings.push(message) } });
		session.compact("sub", [sessionInit(ASSIGNMENT), compaction], true);
		expect(session.sent).toHaveLength(1);
		expect(warnings).toHaveLength(5);
	});
});
