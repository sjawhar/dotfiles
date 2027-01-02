import { spawn } from "node:child_process";
import extension from "../attention-queue";

type Pi = Parameters<typeof extension>[0];

const handlers = new Map<string, (event: unknown, ctx: unknown) => unknown>();
extension({
	on: (event: string, handler: (event: unknown, ctx: unknown) => unknown) => handlers.set(event, handler),
	exec: (command: string, args: string[]) => {
		const { promise, resolve } = Promise.withResolvers<{ code: number; stdout: string; stderr: string }>();
		spawn(command, args, { stdio: ["ignore", "pipe", "pipe"] }).on("exit", (code) =>
			resolve({ code: code ?? 1, stdout: "", stderr: "" }),
		);
		return promise;
	},
} as unknown as Pi);
handlers.get("session_shutdown")?.({}, {
	agent: { kind: "main" },
	mode: "tui",
	hasUI: true,
	cwd: "/work/repo",
	hasPendingMessages: () => false,
	sessionManager: { getSessionId: () => "s", getSessionName: () => undefined },
	ui: { notify: () => undefined, onTerminalInput: () => () => undefined },
});
process.stdout.write("shut down\n");
setInterval(() => undefined, 1 << 30);
