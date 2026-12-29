// The transcript viewport (viewport-mode.ts) for the omp releases that need it. omp 19 has a fullscreen view of its own
// (`tui.screen: fullscreen` in omp/config.yml), and its pi-tui no longer exports what the viewport is built from, so
// there this extension does nothing. The two are apart because an import of a name that pi-tui lacks fails the whole
// extension, with an error at every start.
import type { ExtensionAPI } from "@oh-my-pi/pi-coding-agent";
import * as tui from "@oh-my-pi/pi-tui";

export default async function viewport(pi: ExtensionAPI): Promise<void> {
	if (!("writeThroughActiveTerminal" in tui)) return;
	(await import("./viewport-mode")).default(pi);
}
