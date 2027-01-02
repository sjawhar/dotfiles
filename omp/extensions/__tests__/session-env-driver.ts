import sessionEnv from "../session-env";

type Handler = (event: unknown, ctx: unknown) => Promise<void>;
const { kind, file, hasUI, starts, pauseMs, switches } = JSON.parse(process.argv[2] ?? "{}") as {
	kind: "main" | "sub";
	file?: string;
	hasUI?: boolean;
	starts?: number;
	pauseMs?: number;
	switches?: string[];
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
const context = (transcript: string | undefined) => ({
	agent: { kind },
	hasUI: hasUI ?? false,
	ui: { notify: (message: string) => notes.push(message) },
	sessionManager: { getSessionFile: () => transcript, getSessionId: () => transcript?.replace(/^.*[/_]|\.jsonl$/g, "") },
});
for (let i = 0; i < (starts ?? 1); i++) await handlers.get("session_start")?.(undefined, context(file));
if (pauseMs) await Bun.sleep(pauseMs);
for (const transcript of switches ?? []) await handlers.get("session_switch")?.(undefined, context(transcript));
process.stderr.write = write;
process.stdout.write(
	JSON.stringify({
		id: process.env.OMP_SESSION_ID ?? null,
		trailers: process.env.PI_COMMIT_TRAILERS ?? null,
		jjConfig: process.env.JJ_CONFIG ?? null,
		said: [...notes, stderr].join("\n"),
	}),
);
