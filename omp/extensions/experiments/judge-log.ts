import * as fs from "node:fs/promises";
import * as os from "node:os";
import * as path from "node:path";
import type { ExtensionAPI } from "@oh-my-pi/pi-coding-agent";
import { type Api, type ApiKeyResolver, completeSimple, type Model, retryTransientCompletion } from "@oh-my-pi/pi-ai";
import { type CompleteRequest, type Completion, createJudgeLog } from "./judge-log-core";

type Ctx = { modelRegistry: { resolver: (model: Model<Api>, sessionId: string) => ApiKeyResolver } };

const LOG = path.join(os.homedir(), ".omp", "judge", "ratings.jsonl");

async function complete({ ctx, model, system, user, sessionId, signal }: CompleteRequest): Promise<Completion> {
	const full = model as Model<Api>;
	const message = await retryTransientCompletion(
		() =>
			completeSimple(
				full,
				{ systemPrompt: [system], messages: [{ role: "user", content: user, timestamp: Date.now() }] },
				{ apiKey: (ctx as Ctx).modelRegistry.resolver(full, sessionId), sessionId, cacheRetention: "none", maxTokens: 200, temperature: 0, signal },
			),
		{ maxAttempts: 2, provider: full.provider, signal },
	);
	const text = message.content.filter((b): b is { type: "text"; text: string } => b.type === "text").map(b => b.text).join("\n");
	return { text, error: message.stopReason === "error" ? (message.errorMessage ?? "error") : message.stopReason === "aborted" ? "aborted" : undefined };
}

async function append(line: string): Promise<void> {
	await fs.mkdir(path.dirname(LOG), { recursive: true, mode: 0o700 });
	await fs.appendFile(LOG, line, { mode: 0o600 });
}

export default function judgeLog(pi: ExtensionAPI): void {
	createJudgeLog({ complete, append, now: Date.now })(pi);
}
