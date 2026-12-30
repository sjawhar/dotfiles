const workloadBytes = 100 * 1024;

const templateRead = `gh api repos/x/y/pulls/1 --template "{{.number}} repos/x/y/compare/{{.base.sha}}...{{.head.sha}}"; `;
const filteredRead = String.raw`gh api repos/x/y/pulls/1 --jq ".body | select(. == \"repos/x/y/compare/a...b\" or . == \"repos/x/y/compare/c...d\" or . == \"repos/x/y/compare/e...f\" or . == \"repos/x/y/compare/g...h\" or . == \"repos/x/y/compare/i...j\")"` + "\n";

export const doubleQuotedFilterWorkloads = [
	{
		name: "repeated pull reads with a double-quoted output template",
		input: {
			tool: "bash",
			snippet: JSON.stringify({ command: templateRead.repeat(Math.ceil(workloadBytes / templateRead.length)) }),
		},
		fires: false,
	},
	{
		name: "written shell script with repeated double-quoted output filters",
		input: {
			tool: "write",
			file: "synthetic.sh",
			snippet: filteredRead.repeat(Math.ceil(workloadBytes / filteredRead.length)),
		},
		fires: false,
	},
] as const;

const runLink = "https://github.com/o/r/actions/runs/52128802376";
const fixedRunRoute = "actions/runs/123";

export const fixedRunWorkloads = ([
	["written shell script with repeated one-off run reads", "check.sh", "gh run view 52128802376 --json status --jq .status\n"],
	["written table with repeated run commands", "checks.md", "| 52128802376 | failure | `gh run view 52128802376 --log-failed` |\n"],
	["written list of repeated run links", "checks.md", `- CI attempt 1: ${runLink}\n`],
	["written prose with while and repeated run links", "checks.md", `- while investigating, see ${runLink}\n`],
	["written Python comments with run links", "checks.py", `# until the next run, see ${runLink}\n# while investigating, see ${runLink}\n`],
] as const).map(([name, file, line]) => ({
	name,
	input: { tool: "write", file, snippet: line.repeat(Math.ceil(workloadBytes / line.length)) },
	fires: false,
}));

export const fixedRunShellWorkloads = ([
	["shell heredoc with prose and repeated run links", `while investigating, see ${runLink}\n`, "cat <<'EOF'\n", "EOF"],
	["repeated fixed run reads without a loop opener", `; do gh api repos/x/y/${fixedRunRoute} `, "", ""],
	["repeated while tokens and run paths without a loop body", `while ${"x".repeat(250)} ${fixedRunRoute} `, "", ""],
	["repeated one-off run view commands", "gh run view 1 ", "", ""],
	["repeated unadorned run paths", `${fixedRunRoute} x; `, "", ""],
] as const).map(([name, line, prefix, suffix]) => ({
	name,
	input: {
		tool: "bash",
		snippet: JSON.stringify({ command: prefix + line.repeat(Math.ceil(workloadBytes / line.length)) + suffix }),
	},
	fires: false,
}));

const logLoop = 'for f in *.log; do\n  grep -c error "$f"\ndone\n';
const closedLogLoops = logLoop.repeat(Math.ceil(workloadBytes / logLoop.length));
const runRead = `gh api repos/x/y/${fixedRunRoute} --jq .status`;
const runComment = `# see ${runLink}\n`;
const nestedLoop = 'for a in x; do for b in y; do echo "actions/unrelated/$b"; done; done; ';
const closedNestedLoops = nestedLoop.repeat(Math.ceil(workloadBytes / nestedLoop.length));
const sleepCommand = "sleep 1; ";
const denseSleeps = sleepCommand.repeat(Math.ceil(workloadBytes / sleepCommand.length));
const runView = "gh run view 52128802376 --log | tail -5\n";
const indentedRunGroup = `${" ".repeat(64)}# group of finished workflow runs\n${runView.repeat(12)}`;
const proseRunLink = `- CI attempt 1: ${runLink}\n`;
const sleepAndEcho = "sleep 1; echo ok; ";
const loopHeader = "for attempt in 1 2; ";
const loopAtScanBoundary = `${"#".repeat(1022 - loopHeader.length)}\n${loopHeader}do`;
const escapedRunView = "\\ngh run view 52128802376";
const incompleteWhile = `while echo ${fixedRunRoute}; `;
const whileProse = `- while investigating, see ${runLink}\n`;
const chainedSleep = "sleep 1 && ";
const runViewsBetweenDistantSleeps = `; sleep 1 ${"x".repeat(170)} ${"gh run view 1 ".repeat(60)}${"x".repeat(170)}`;
const runViewsBeforeBareDo = `echo ${"gh run view 1 ".repeat(18)}\ndo\n`;
const closedWhileBeforeRunViews = `while true; do :; done\n${runViewsBeforeBareDo.repeat(Math.ceil(2 * workloadBytes / runViewsBeforeBareDo.length))}`;
const wordsBeforeBareDo = `${"x".repeat(255)}\ndo\n`;
const invalidRunRoute = "for a in b; do echo actions/runs/1x; ";
const incompleteWorkflowRoute = "for a in b; do echo actions/workflows/x; ";
const runViewDistantFromSleep = `gh run view 1 ${"x".repeat(170)} 9; sleep 1 `;
const runViewDistantFromLoop = `${"for a in b; do :; ".repeat(30)}${"x".repeat(520)} gh run view 1 `;
const incompleteConditional = `while ${"x".repeat(249)}\ndo\n`;
const bareDoAndRunView = "gh run view 1\ndo\n";
const bareDoAfterTwoLoops = `while true; do :; done\nfor i in a; do :; done\n${bareDoAndRunView.repeat(Math.ceil(2 * workloadBytes / bareDoAndRunView.length))}`;
const closedLoopsBeforeBoundary = `gh run view 1 --json status\n${logLoop.repeat(3)}`;
const thirdScanSection = 2 * 1024;
const pollInPaddedScript = (poll: string, offset: number) =>
	`${closedLoopsBeforeBoundary}${"#".repeat(offset - closedLoopsBeforeBoundary.length - 1)}\n${poll}\n${"#".repeat(2600)}\n${logLoop.repeat(2)}`;
const pollingBody = "for i in 1 2 3; do gh run view 123 --json status; done";
const pollingCondition = "while gh run view 123 --json status | grep -q in_progress; do :; done";
const pollWithIndentedDo = (opener: "while" | "until", indentation: string, spacing = " ") =>
	pollInPaddedScript(`${opener} gh${spacing}run${spacing}view${spacing}123 --json status | grep -q completed;${indentation}do :; done`, thirdScanSection + 900 - opener.length - 1);
const shortRunViews = "gh run view 1 ".repeat(18);
const readsAfterClosedForLine = `for a in b; do :; done; echo \\ ${shortRunViews}\n`;
const readsAfterClosedUntilLine = `until :; do :; done\n${shortRunViews}; do :; done\n`;
const pollBetweenRunReadGroups = (line: string, poll: string) => {
	const group = line.repeat(Math.ceil(workloadBytes / line.length));
	return `${group}${poll}\n${group}${"#".repeat(2600)}\n${logLoop.repeat(2)}`;
};

export const loopDensityWorkloads = [
	...([
		["written closed loops followed by one run link", closedLogLoops + runComment, false],
		["written run link followed by closed loops", runComment + closedLogLoops, false],
		["written closed loops followed by one fixed run poll", `${closedLogLoops}for attempt in 1 2; do\n  ${runRead}\ndone\n`, true],
		["written sleep commands without a run read", denseSleeps.slice(0, workloadBytes), false],
		["escaped run view at the 512-character body limit across a scan boundary", loopAtScanBoundary + " ".repeat(512) + escapedRunView, true],
		["escaped run view beyond the 512-character body limit across a scan boundary", loopAtScanBoundary + " ".repeat(513) + escapedRunView, false],
		["escaped run view before a sleep across a scan boundary", `${"#".repeat(1023)}${escapedRunView}; sleep 1`, true],
		["watch and a fixed run view separated by a long space run", `watch${" ".repeat(2048)}gh run view 52128802376`, true],
		["watch beyond the 2048-space limit", `watch${" ".repeat(2049)}gh run view 52128802376`, false],
		["sleep duration preceded by a long space run", `sleep${" ".repeat(2048)}1; gh run view 52128802376`, true],
		["sleep duration followed by a long space run", `sleep 1${" ".repeat(2048)}; gh run view 52128802376`, true],
		["sleep and a fixed run view separated by a long space run after the separator", `sleep 1;${" ".repeat(2048)}gh run view 52128802376`, true],
		["a fixed run view and a following sleep separated by a long space run", `gh run view 52128802376;${" ".repeat(2048)}sleep 1`, true],
		["fixed run view with long spacing inside the command before a sleep", `gh run${" ".repeat(2048)}view 52128802376; sleep 1`, true],
		["distant run link before a watch with a long space run and no run read", `${runComment}${"#".repeat(600)}\nwatch${" ".repeat(workloadBytes)}echo ready`, false],
		["distant run link before densely chained sleeps", `${runComment}${"#".repeat(700)}\n${chainedSleep.repeat(Math.ceil(2 * workloadBytes / chainedSleep.length))}`, false],
		["dense loop bodies with invalid run IDs", invalidRunRoute.repeat(Math.ceil(2 * workloadBytes / invalidRunRoute.length)), false],
		["dense loop bodies with incomplete workflow paths", incompleteWorkflowRoute.repeat(Math.ceil(2 * workloadBytes / incompleteWorkflowRoute.length)), false],
		["closed while loop before repeated run views and bare do tokens", closedWhileBeforeRunViews, false],
		["closed while loop and run link before long lines with bare do tokens", `while true; do :; done\n${runComment}${wordsBeforeBareDo.repeat(Math.ceil(2 * workloadBytes / wordsBeforeBareDo.length))}`, false],
		["real for-loop poll after repeated run views and bare do tokens", `${closedWhileBeforeRunViews}for attempt in 1 2; do\n  ${runRead}\ndone\n`, true],
		["out-of-range reads after groups of open loop headers", runViewDistantFromLoop.repeat(Math.ceil(2 * workloadBytes / runViewDistantFromLoop.length)), false],
		["one run link followed by incomplete conditionals", `while true; do :; done\n${runComment}${incompleteConditional.repeat(Math.ceil(2 * workloadBytes / incompleteConditional.length))}`, false],
		["bare do tokens and fixed reads after two closed loops", bareDoAfterTwoLoops, false],
		["late poll after two closed loops and repeated bare do tokens", `${bareDoAfterTwoLoops}for attempt in 1 2; do\n  ${runRead}\ndone\n`, true],
		["loop poll with do ending at a scan section boundary", pollInPaddedScript(pollingBody, thirdScanSection - pollingBody.indexOf("do") - 2), true],
		["loop poll with for across a scan section boundary", pollInPaddedScript(pollingBody, thirdScanSection - 1), true],
		["conditional poll with while across a scan section boundary", pollInPaddedScript(pollingCondition, thirdScanSection - 3), true],
		["conditional poll with 2048 spaces before do", pollWithIndentedDo("while", " ".repeat(2048)), true],
		["conditional poll with 2049 spaces before do", pollWithIndentedDo("while", " ".repeat(2049)), false],
		["while poll between run reads after escaped shell arguments", pollBetweenRunReadGroups(readsAfterClosedForLine, `while [ "$(${runRead})" != completed ]; do :; done`), true],
		["run reads after escaped shell arguments outside closed loops", pollBetweenRunReadGroups(readsAfterClosedForLine, ""), false],
		["until poll between run reads near bare do tokens", pollBetweenRunReadGroups(readsAfterClosedUntilLine, "until gh run view 123 --json status -q .status | grep -q completed; do :; done"), true],
		["run reads near bare do tokens outside closed loops", pollBetweenRunReadGroups(readsAfterClosedUntilLine, ""), false],
	] as const).map(([name, snippet, fires]) => ({
		name,
		input: { tool: "write", file: "ci.sh", snippet },
		fires,
	})),
	...([
		["dense nested loops then an adjacent-sleep run poll", `${closedNestedLoops}sleep 1; ${runRead}`, true],
		["one fixed run read before dense nested loops", `${runRead}; ${closedNestedLoops}`, false],
		["dense for loop headers then one fixed run read", "for a in b; do ".repeat(Math.ceil(workloadBytes / 15)) + runRead, true],
		["dense while loop headers then one fixed run read", "while x; do ".repeat(Math.ceil(workloadBytes / 12)) + runRead, true],
		["dense sleep commands then one fixed run read", denseSleeps + runRead, true],
		["one closed loop followed by repeated literal run views", logLoop + runView.repeat(Math.ceil(workloadBytes / runView.length)), false],
		["one run link followed by repeated adjacent sleeps", runComment + sleepAndEcho.repeat(Math.ceil(workloadBytes / sleepAndEcho.length)), true],
		["distant sleep and closed loop before repeated literal run views", `sleep 1; echo ready\n${"#".repeat(256)}\n${logLoop}${runView.repeat(Math.ceil(workloadBytes / runView.length))}`, false],
		["distant sleep before one-off runs grouped by indented comments", `sleep 1; echo ready\n${"#".repeat(256)}\nfor i in 1 2; do echo $i; done\n${indentedRunGroup.repeat(Math.ceil(workloadBytes / indentedRunGroup.length))}`, false],
		["closed while loop before many incomplete while headers with run routes", `while true; do :; done; ${incompleteWhile.repeat(Math.ceil(2 * workloadBytes / incompleteWhile.length))}`, false],
		["repeated run views out of range of nearby sleeps", runViewsBetweenDistantSleeps.repeat(Math.ceil(2 * workloadBytes / runViewsBetweenDistantSleeps.length)), false],
		["distant reads and unrelated digits before repeated sleeps", runViewDistantFromSleep.repeat(Math.ceil(2 * workloadBytes / runViewDistantFromSleep.length)), false],
		["conditional poll with 2048 escaped tabs before do", pollWithIndentedDo("until", "\t".repeat(2048)), true],
		["conditional poll at the escaped tab limit between run arguments", pollWithIndentedDo("while", " ".repeat(2048), "\t".repeat(2048)), true],
	] as const).map(([name, command, fires]) => ({
		name,
		input: { tool: "bash", snippet: JSON.stringify({ command }) },
		fires,
	})),
	...[workloadBytes, 2 * workloadBytes].flatMap((bytes) => {
		const proseAfterLoop = logLoop + whileProse.repeat(Math.ceil(bytes / whileProse.length));
		return ([
			["closed loop before prose with many while tokens and run links", "", false],
			["direct run watch after a closed loop and long run-link prose", "gh run watch 123\n", true],
			["while condition polls a run after long run-link prose", `while [ "$(${runRead})" != completed ]; do :; done\n`, true],
			["until condition polls a run after long run-link prose", "until gh run view 123 --json status --jq .status | grep -q completed; do :; done\n", true],
		] as const).map(([name, suffix, fires]) => ({
			name: `${name} / ${bytes / 1024} KiB`,
			input: { tool: "write", file: "notes.md", snippet: proseAfterLoop + suffix },
			fires,
		}));
	}),
	{
		name: "unrelated run links after a prose line containing for and do",
		input: {
			tool: "write",
			file: "notes.md",
			snippet: "Use a for loop only when you must do it.\n\n" + proseRunLink.repeat(Math.ceil(workloadBytes / proseRunLink.length)),
		},
		fires: false,
	},
];
