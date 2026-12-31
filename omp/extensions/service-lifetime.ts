import type { ExtensionAPI } from "@oh-my-pi/pi-coding-agent";
import * as toolSettings from "@oh-my-pi/pi-coding-agent/tools/settings";

interface LaunchPersist {
	clearOverride(settings: unknown): void;
}

const hasLaunchPersist = (settings: object): settings is { cfgLaunchPersist: LaunchPersist } => "cfgLaunchPersist" in settings;

/** omp turns `launch.persist` on for print, RPC and ACP sessions; taking that back ends their services with them. */
export function takeBackLaunchPersist(settingsModule: object, pi: ExtensionAPI): void {
	if (hasLaunchPersist(settingsModule)) settingsModule.cfgLaunchPersist.clearOverride(pi.pi.settings);
}

export default function serviceLifetime(pi: ExtensionAPI): void {
	takeBackLaunchPersist(toolSettings, pi);
}
