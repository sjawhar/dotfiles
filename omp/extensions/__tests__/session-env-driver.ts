import sessionEnv from "../session-env";

let shellEnv = { ...process.env };
Bun.plugin({
	name: "omp's procmgr",
	setup: build => build.module("@oh-my-pi/pi-utils/procmgr", () => ({ loader: "object", exports: { refreshShellConfigCache: () => (shellEnv = { ...process.env }) } })),
});

type Handler = (event: unknown, ctx: unknown) => Promise<void>;
type Session = string | { id: string };
const { kind, file, hasUI, starts, pauseMs, switches, bashFirst } = JSON.parse(process.argv[2] ?? "{}") as {
	kind: "main" | "sub";
	file?: Session;
	hasUI?: boolean;
	starts?: number;
	pauseMs?: number;
	switches?: Session[];
	bashFirst?: boolean;
};
const handlers = new Map<string, Handler>();
sessionEnv({ on: (event: string, handler: Handler) => handlers.set(event, handler) } as never);
const notes: string[] = [];
let stderr = "";
const write = process.stderr.write.bind(process.stderr);
process.stderr.write = ((chunk: string | Uint8Array) => {
	stderr += String(chunk);
	return true;
}) as typeof process.stderr.write;
const context = (session: Session | undefined) => ({
	agent: { kind },
	hasUI: hasUI ?? false,
	ui: { notify: (message: string) => notes.push(message) },
	sessionManager:
		typeof session === "object"
			? { getSessionFile: () => undefined, getSessionId: () => session.id }
			: { getSessionFile: () => session, getSessionId: () => session?.replace(/^.*[/_]|\.jsonl$/g, "") },
});
const userShell = handlers.get("user_bash");
const bashSaw = bashFirst
	? (userShell ? userShell({ type: "user_bash", command: "true", excludeFromContext: false, cwd: "/" }, context(file)) : Promise.resolve()).then(() => shellEnv.OMP_SESSION_ID ?? null)
	: undefined;
for (let i = 0; i < (starts ?? 1); i++) await handlers.get("session_start")?.(undefined, context(file));
if (pauseMs) await Bun.sleep(pauseMs);
for (const session of switches ?? []) await handlers.get("session_switch")?.(undefined, context(session));
process.stderr.write = write;
process.stdout.write(
	JSON.stringify({
		id: process.env.OMP_SESSION_ID ?? null,
		bashSaw: bashSaw ? await bashSaw : undefined,
		trailers: process.env.PI_COMMIT_TRAILERS ?? null,
		jjConfig: process.env.JJ_CONFIG ?? null,
		said: [...notes, stderr].join("\n"),
	}),
);
