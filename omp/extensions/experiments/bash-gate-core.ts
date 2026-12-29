export type Rule = { pattern: string; flags?: string; tool: string; message: string };
export type Segment = { text: string; pipedStdin: boolean };

export interface Interceptor {
	check(command: string, tools: string[], rules: Rule[]): { block: boolean };
	segments(command: string): Segment[];
	leadingCd(command: string): { path: string; rest: string } | null;
}

export const READ_ONLY_TOOLS: Record<string, true> = { read: true, grep: true, glob: true };

function blockedStep(omp: Interceptor, command: string, tools: string[], rule: Rule): string {
	for (const segment of omp.segments(command)) {
		if (!segment.pipedStdin && omp.check(segment.text, tools, [rule]).block) return segment.text;
	}
	return command.trim();
}

function match(omp: Interceptor, raw: string, cwd: boolean, active: readonly Rule[], tools: string[], leadingOnly: boolean): { rule: Rule; scope: string } | undefined {
	let command = raw;
	if (!cwd) {
		const cd = omp.leadingCd(raw);
		if (cd) command = cd.rest;
	}
	for (const candidate of raw === command ? [raw] : [raw, command]) {
		for (const rule of active) {
			const scope = leadingOnly && READ_ONLY_TOOLS[rule.tool] ? (omp.segments(candidate)[0]?.text ?? candidate) : candidate;
			if (omp.check(scope, tools, [rule]).block) return { rule, scope };
		}
	}
	return undefined;
}

export function intercept(omp: Interceptor, input: Record<string, unknown>, rules: readonly Rule[], tools: string[], leadingOnly: boolean): string | undefined {
	const raw = input.command;
	if (typeof raw !== "string") return undefined;
	const service = typeof input.name === "string" && input.name.trim() !== "";
	const active = rules.filter(rule => !service || rule.tool !== "bash");
	const cwd = Boolean(input.cwd);
	const found = match(omp, raw, cwd, active, tools, leadingOnly);
	if (!found) return undefined;
	const step = blockedStep(omp, found.scope, tools, found.rule);
	const next = omp.segments(raw).length > 1 && step !== raw.trim() ? "\n\nNo step of this command ran." : "";
	return `Blocked: \`${step}\` has a dedicated tool, \`${found.rule.tool}\`. ${found.rule.message}${next}\n\nOriginal command: ${raw}`;
}
