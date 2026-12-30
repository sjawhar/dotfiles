import type { ExtensionAPI } from "@oh-my-pi/pi-coding-agent";
import * as settings from "@oh-my-pi/pi-coding-agent/tools/settings";

export default function serviceLifetime(pi: ExtensionAPI): void {
	const persist: unknown = Reflect.get(settings, "cfgLaunchPersist");
	if (persist && typeof persist === "object" && "clearOverride" in persist && typeof persist.clearOverride === "function") {
		persist.clearOverride(pi.pi.settings);
	}
}
