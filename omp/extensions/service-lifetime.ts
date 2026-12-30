import type { ExtensionAPI } from "@oh-my-pi/pi-coding-agent";
import { cfgLaunchPersist } from "@oh-my-pi/pi-coding-agent/tools/settings";

/** omp turns `launch.persist` on for print, RPC and ACP sessions; taking that back ends their services with them. */
export default function serviceLifetime(pi: ExtensionAPI): void {
	cfgLaunchPersist.clearOverride(pi.pi.settings);
}
