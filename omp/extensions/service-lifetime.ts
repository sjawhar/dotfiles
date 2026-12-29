// Ends the background services of a print, RPC or ACP session with that session, as omp 18 does. omp 19 holds each of them
// until someone stops it (main.ts overrides `launch.persist` for these modes), so on a machine that lives for months an
// `omp -p` would leave its servers, with their memory and ports, for good. Without the override the setting is what the
// config files say, and its default is off. A service set to `persist` through proc://<name>/mode still outlives its
// session.
//
// experiments/index.ts runs this: the installer links that entry on every machine already, and an entry of its own would
// be missing wherever nobody ran the installer again.
import type { ExtensionAPI } from "@oh-my-pi/pi-coding-agent";
import * as settings from "@oh-my-pi/pi-coding-agent/tools/settings";

type Persist = { clearOverride(settings: ExtensionAPI["pi"]["settings"]): void };

export default function serviceLifetime(pi: ExtensionAPI): void {
	// omp 18 has no such setting.
	(settings as { cfgLaunchPersist?: Persist }).cfgLaunchPersist?.clearOverride(pi.pi.settings);
}
