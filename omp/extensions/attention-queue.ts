import * as os from "node:os";
import * as path from "node:path";
import type { ExtensionAPI } from "@oh-my-pi/pi-coding-agent";

const SCRIPT = process.env.TMUX_ATTENTION_SCRIPT ?? path.join(os.homedir(), ".dotfiles", "scripts", "tmux-attention");
const PANE = process.env.TMUX_PANE;
const SERVER = process.env.TMUX?.split(",")[1];
const TERMINAL_REPLY = /^(?:\x1b\[(?:6;\d+;\d+t|\d+;\d+R|[IO]|<[\d;]*[Mm]))+$/;
// omp 19's /reload replaces this extension while the session goes on, so a queued pane stays queued and the next
// instance must still clear it on the person's next keypress. The process outlives the reload, so globalThis carries it.
const KEPT: unique symbol = Symbol.for("dotfiles.attention-queue.kept-pane");
const kept = globalThis as { [KEPT]?: string };

type Ctx = {
	agent: { kind: "main" | "sub" };
	mode: string;
	hasUI: boolean;
	cwd: string;
	hasPendingMessages: () => boolean;
	sessionManager: { getSessionId: () => string; getSessionName: () => string | undefined };
	ui: { notify: (message: string, type?: "info" | "warning" | "error") => void; onTerminalInput: (handler: (data: string) => undefined) => () => void };
};
type Assistant = { role: string; stopReason?: string };

const answerable = (ctx: Ctx): boolean => ctx.agent.kind === "main" && ctx.mode === "tui" && ctx.hasUI;

export default function (pi: ExtensionAPI) {
	if (!PANE || !SERVER || !/^\d+$/.test(SERVER)) return;

	let queued = kept[KEPT] === PANE;
	delete kept[KEPT];
	let unsubscribe: (() => void) | undefined;
	let lastStamp = 0;
	const stamp = (): string => {
		lastStamp = Math.max(Date.now(), lastStamp + 1);
		return String(lastStamp);
	};

	const run = (ctx: Ctx, args: string[]): Promise<void> =>
		pi.exec("setsid", ["-w", SCRIPT, ...args]).then(
			(result) => {
				if (result.code !== 0) {
					ctx.ui.notify(`attention-queue: tmux-attention ${args[0]} failed (${result.code}): ${result.stderr.trim()}`, "error");
				}
			},
			(err: unknown) => {
				ctx.ui.notify(`attention-queue: tmux-attention ${args[0]} failed: ${String(err)}`, "error");
			},
		);
	const push = (ctx: Ctx): void => {
		const line = {
			pane: PANE,
			server: SERVER,
			session: ctx.sessionManager.getSessionId(),
			title: ctx.sessionManager.getSessionName() || path.basename(ctx.cwd),
			cwd: ctx.cwd,
			at: new Date().toISOString(),
		};
		queued = true;
		void run(ctx, ["push", JSON.stringify(line), stamp()]);
	};
	const drop = (ctx: Ctx): Promise<void> => {
		queued = false;
		return run(ctx, ["drop", PANE, stamp(), SERVER]);
	};

	const listen = (_event: unknown, ctx: Ctx): void => {
		if (!answerable(ctx)) return;
		unsubscribe?.();
		unsubscribe = ctx.ui.onTerminalInput((data) => {
			if (queued && !TERMINAL_REPLY.test(data)) void drop(ctx);
			return undefined;
		});
	};
	pi.on("session_start", listen);
	pi.on("session_switch", listen);
	pi.on("session_branch", listen);
	pi.on("agent_end", (event: { messages: Assistant[]; willContinue?: boolean }, ctx: Ctx) => {
		if (!answerable(ctx) || event.willContinue) return;
		const last = event.messages.findLast((m) => m.role === "assistant");
		if (last?.stopReason === "aborted") return;
		if (ctx.hasPendingMessages()) return;
		push(ctx);
	});
	pi.on("tool_execution_start", (event: { toolName: string }, ctx: Ctx) => {
		if (!answerable(ctx) || event.toolName !== "ask") return;
		push(ctx);
	});
	pi.on("tool_execution_end", (event: { toolName: string }, ctx: Ctx) => {
		if (!answerable(ctx) || event.toolName !== "ask") return;
		void drop(ctx);
	});
	pi.on("session_shutdown", (event: { reason?: string } | undefined, ctx: Ctx) => {
		if (!answerable(ctx)) return;
		if (event?.reason !== "reload") return drop(ctx);
		unsubscribe?.();
		unsubscribe = undefined;
		if (queued) kept[KEPT] = PANE;
	});
}
