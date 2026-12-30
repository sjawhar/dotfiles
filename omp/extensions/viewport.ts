import type { ExtensionAPI } from "@oh-my-pi/pi-coding-agent";
import * as tui from "@oh-my-pi/pi-tui";

export default async function viewport(pi: ExtensionAPI): Promise<void> {
	if (typeof Reflect.get(tui, "writeThroughActiveTerminal") !== "function") return;
	(await import("./viewport-mode")).default(pi);
}
