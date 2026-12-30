import { expect, mock, test } from "bun:test";

const OMP_18_TUI = {
	BRACKETED_PASTE_START: "\x1b[200~",
	extractPrintableText: (data: string) => data,
	matchesKey: () => false,
	parseSgrMouse: () => undefined,
	sliceWithWidth: (line: string) => ({ text: line, width: line.length }),
	stripTerminalSequences: (line: string) => line,
	TERMINAL: { isImageLine: () => false },
	truncateToWidth: (line: string) => line,
	visibleWidth: (line: string) => line.length,
	writeThroughActiveTerminal: () => undefined,
};
// omp 19's pi-tui has no writeThroughActiveTerminal. Bun keeps a mocked module's export names from its first mock, so
// the omp 19 mock names the same exports as omp 18's and leaves this one undefined: a key it lacked could not come
// back in the omp 18 case.
const OMP_19_TUI = { ...OMP_18_TUI, writeThroughActiveTerminal: undefined };

async function loadIn(omp: string, tui: Record<string, unknown>): Promise<string[]> {
	mock.module("@oh-my-pi/pi-tui", () => tui);
	const registered: string[] = [];
	const pi = {
		registerCommand: (name: string) => registered.push(`command ${name}`),
		registerShortcut: (key: string) => registered.push(`shortcut ${key}`),
		on: (event: string) => registered.push(`on ${event}`),
	};
	const { default: extension } = await import(`../viewport?${omp}`);
	await extension(pi as never);
	return registered;
}

test("on omp 19 the viewport extension loads and does nothing: omp's own fullscreen view replaces it", async () => {
	expect(await loadIn("19", OMP_19_TUI)).toEqual([]);
});

test("on omp 18 the viewport extension registers the viewport as before", async () => {
	expect(await loadIn("18", OMP_18_TUI)).toEqual(["command viewport", "shortcut ctrl+alt+f", "on session_start"]);
});
