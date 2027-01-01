import type { ExtensionAPI } from "@oh-my-pi/pi-coding-agent";
import * as toolSettings from "@oh-my-pi/pi-coding-agent/tools/settings";

/** omp turns `launch.persist` on for print, RPC and ACP sessions; taking that back ends their services with them. */
export default function serviceLifetime(pi: ExtensionAPI): void {
	toolSettings.cfgLaunchPersist?.clearOverride(pi.pi.settings);
}
