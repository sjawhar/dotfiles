import { expect, mock, test } from "bun:test";

const settings = { name: "the session's settings" };

/** Loads the extension in an omp whose settings module, which resolves only inside omp, has these exports. The query makes Bun load it anew. */
async function loadIn(omp: string, exports: Record<string, unknown>): Promise<void> {
	mock.module("@oh-my-pi/pi-coding-agent/tools/settings", () => exports);
	const { default: serviceLifetime } = await import(`../service-lifetime?${omp}`);
	serviceLifetime({ pi: { settings } } as never);
}

test("a session's services end with it on omp 19, and omp 18 loads the extension without the setting", async () => {
	const calls: unknown[][] = [];
	await loadIn("19", { cfgLaunchPersist: { clearOverride: (...args: unknown[]) => calls.push(args) } });
	expect(calls).toEqual([[settings]]);
	await loadIn("18", { cfgLaunchPersist: undefined });
	expect(calls).toHaveLength(1);
});
