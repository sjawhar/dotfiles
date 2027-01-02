import type { ExtensionAPI } from "@oh-my-pi/pi-coding-agent";
import { cfgBashInterceptorEnabled, cfgBashInterceptorPatterns } from "@oh-my-pi/pi-coding-agent/exec/settings";
import { checkBashInterception } from "@oh-my-pi/pi-coding-agent/tools/bash-interceptor";
import { extractFlatShellCommandSegments, extractLeadingCdTarget } from "@oh-my-pi/pi-coding-agent/tools/shell-tokenize";
import { type CallEvent, noProgressCap } from "../no-progress-cap";
import { type Interceptor, intercept } from "./bash-gate-core";

const OMP: Interceptor = { check: checkBashInterception, segments: extractFlatShellCommandSegments, leadingCd: extractLeadingCdTarget };

export default function bashGate(pi: ExtensionAPI, leadingOnly: () => boolean): void {
	cfgBashInterceptorEnabled.override(pi.pi.settings, false);
	const refuse = noProgressCap(pi, "bash gate");
	pi.on("tool_call", (event: CallEvent) => {
		if (event.toolName !== "bash") return undefined;
		const reason = intercept(OMP, event.input, cfgBashInterceptorPatterns.get(pi.pi.settings), pi.getActiveTools(), leadingOnly());
		return reason === undefined ? undefined : refuse(event, reason);
	});
}
