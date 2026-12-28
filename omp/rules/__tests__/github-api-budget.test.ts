import { afterAll, expect, test } from "bun:test";
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { basename, extname, join, resolve } from "node:path";
import {
	doubleQuotedFilterWorkloads,
	fixedRunShellWorkloads,
	fixedRunWorkloads,
	loopDensityWorkloads,
} from "./github-api-budget.workloads";

// Run with an installed Omp: bun test omp/rules/__tests__/github-api-budget.test.ts
const omp = Bun.which(process.env.OMP_BIN ?? "omp");
if (!omp) throw new Error("Install Omp or set OMP_BIN to the Omp executable");

const rule = resolve(process.env.GITHUB_API_BUDGET_RULE ?? join(import.meta.dir, "../github-api-budget.md"));
const ruleName = basename(rule, extname(rule));
const home = mkdtempSync(join(tmpdir(), "omp-budget-test-"));
afterAll(() => rmSync(home, { recursive: true, force: true }));

// Omp scans serialized arguments for bash and eval, and unescaped file content for write.
const bash = (command: string) => ({ tool: "bash", snippet: JSON.stringify({ command }) });
const python = (code: string) => ({ tool: "eval", snippet: JSON.stringify({ language: "py", code }) });
const write = (file: string, snippet: string) => ({ tool: "write", file, snippet });

// The gateway watcher paged through a workflow's runs, then paged each run's jobs, every 120 seconds.
const listWorkflowRuns = `for pg in 1 2 3; do ./ghr.sh api "repos/x/y/actions/workflows/ci.yaml/runs?per_page=100&page=$pg&created=>=$since" --jq '.workflow_runs[].id'; done`;
const denseShell = 'for a in x; do for b in y; do echo "actions/unrelated/$b"; done; done; '.repeat(1_500);
const queuedCompare = `repo=repos/x/y
cat > "$tmp/requests" <<EOF
$repo/compare/main...feature?per_page=100 compare.json
EOF`;

const cases: { name: string; input: { tool: string; snippet: string; file?: string }; fires: boolean }[] = [
	{
		name: "check annotations in a Python eval cell",
		input: python(`for check_id in check_ids:
    requests.get(f"{api}/repos/x/y/check-runs/{check_id}/annotations")`),
		fires: true,
	},
	{
		name: "annotation URL assigned before the suffix",
		input: python(`for check_id in check_ids:
    check_url = f"https://api.github.com/repos/x/y/check-runs/{check_id}"
    requests.get(f"{check_url}/annotations")`),
		fires: true,
	},
	{
		name: "job logs in a Python eval cell",
		input: python(`for job_id in job_ids:
    urlopen(f"{api}/repos/x/y/actions/jobs/{job_id}/logs")`),
		fires: true,
	},
	{
		name: "fixed job log retried in a shell loop",
		input: bash(`for retry in 1 2 3; do
  curl -fsS 'https://api.github.com/repos/x/y/actions/jobs/123/logs'
  sleep 30
done`),
		fires: true,
	},
	{
		name: "deployment status loop with curl",
		input: bash(`for deployment in 12 34; do
  curl -fsS "https://api.github.com/repos/x/y/deployments/$deployment/statuses"
done`),
		fires: true,
	},
	{
		name: "fixed deployment status in a bash wait loop",
		input: bash(`while :; do
  gh api repos/x/y/deployments/123/statuses
  sleep 30
done`),
		fires: true,
	},
	{
		name: "fixed commit compare in a bash wait loop",
		input: bash("while :; do gh api repos/x/y/compare/abc...def; sleep 120; done"),
		fires: true,
	},
	{
		name: "fixed deployment poll at the start of an eval cell",
		input: python(`while True:
    httpx.get("https://api.github.com/repos/x/y/deployments/123/statuses")
    time.sleep(30)`),
		fires: true,
	},
	{
		name: "fixed compare after an inner loop still inside the outer loop",
		input: bash(`for region in us eu; do
  for name in preview apply; do
    printf '%s\\n' "$name"
  done
  gh api "repos/x/y/compare/123abcd...456defa"
done`),
		fires: true,
	},
	{
		name: "fixed compare after an inner loop on the same shell line",
		input: bash(`for region in us eu; do for stage in preview apply; do printf '%s\\n' "$stage"; done; gh api "repos/x/y/compare/123abcd...456defa"; done`),
		fires: true,
	},
	{
		name: "commit compare loop with a fixed base and variable head",
		input: bash(`for head in "$@"; do
  gh api "repos/x/y/compare/main...$head"
done`),
		fires: true,
	},
	{
		name: "commit compare endpoint on a continued shell line",
		input: bash(`for head in "$@"; do
  gh api \\
    "repos/x/y/compare/main...$head"
done`),
		fires: true,
	},
	{
		name: "commit compare loop through an API wrapper",
		input: bash(`for sha in "$@"; do
  inc=$(./ghr.sh api repos/x/y/compare/$base...$sha --jq '.status')
  [ "$inc" = ahead ] && break
done`),
		fires: true,
	},
	{
		name: "commit compare loop in a written Python script using format and httpx",
		input: write("compare.py", `for head in heads:
    httpx.get("https://api.github.com/repos/x/y/compare/{base}...{head}".format(base=base, head=head))`),
		fires: true,
	},
	{
		name: "absolute compare request with a Python argument on the next line",
		input: python(`requests.get(
    url=f"https://api.github.com/repos/x/y/compare/main...{head}"
)`),
		fires: true,
	},
	{
		name: "absolute compare URL assigned on the first line of a Python tool call",
		input: python(`url = "https://api.github.com/repos/x/y/compare/main...feature"
import requests
requests.get(url)`),
		fires: true,
	},
	{
		name: "absolute compare request with long curl options and a continuation",
		input: bash(`for head in "$@"; do
  curl -q -sS -H "User-Agent: ${"worker".repeat(20)}" -o compare.json \\
    "https://api.github.com/repos/x/y/compare/main...$head"
done`),
		fires: true,
	},
	{
		name: "compare loop with the repository URL in a shell variable",
		input: bash(`for sha in $before $after; do
  timeout 25 gh api "$repo_url/compare/main...$sha?per_page=100"
done`),
		fires: true,
	},
	{
		name: "compare loop with 40 commit hashes in the loop header",
		input: bash(`for sha in ${Array.from({ length: 40 }, (_, index) => index.toString(16).padStart(40, "0")).join(" ")}; do
  gh api "repos/x/y/compare/main...$sha"
done`),
		fires: true,
	},
	{
		name: "compare loop with a variable repository and a request header",
		input: bash(`while read -r sha; do
  gh api -H "Accept: application/vnd.github+json" "repos/$repo/compare/$base...$sha"
done`),
		fires: true,
	},
	{
		name: "compare request after a quoted body filter argument",
		input: bash(`gh api --jq '.status' "repos/x/y/compare/main...feature"`),
		fires: true,
	},
	{
		name: "absolute compare request after a quoted body filter argument",
		input: bash(`gh api --jq '.status' 'https://api.github.com/repos/x/y/compare/main...feature'`),
		fires: true,
	},
	{
		name: "compare loop with a variable URL and ref through curl",
		input: bash(`for ref in "$@"; do
  curl -fsS "$repo_url/compare/$ref"
done`),
		fires: true,
	},
	{
		name: "compare loop through a wrapper that takes the route directly",
		input: bash(`for sha in "$@"; do
  ./fetch-api.sh "repos/x/y/compare/main...$sha"
done`),
		fires: true,
	},
	{
		name: "standalone compare request through a relative shell wrapper",
		input: bash(`./fetch-api.sh "repos/x/y/compare/main...feature"`),
		fires: true,
	},
	{
		name: "compare loop with an assigned Python URL and a variable repository",
		input: python(`for head in heads:
    url = f"https://api.github.com/repos/{repo}/compare/{base}...{head}"
    requests.get(url)`),
		fires: true,
	},
	{
		name: "opaque compare URL through a wrapper in a written shell script",
		input: write("compare.sh", `for sha in "$@"; do
	./fetch-api.sh \\
		"$repo_url/compare/main...$sha"
done`),
		fires: true,
	},
	{
		name: "compare path queued for the GitHub request wrapper",
		input: bash(`${queuedCompare}
bash "$tmp/gh.sh" < "$tmp/requests"`),
		fires: true,
	},
	{
		name: "compare path written as standalone heredoc data",
		input: bash(queuedCompare),
		fires: false,
	},
	{
		name: "opaque compare URL built before a Python request",
		input: python(`for head in heads:
\turl = "{}/compare/{}...{}".format(repo_url, base, head)
\tsession.get(url)`),
		fires: true,
	},
	{
		name: "job logs with a positional format field in a written Python script",
		input: write("collect.py", `for job_id in job_ids:
    requests.get("https://api.github.com/repos/x/y/actions/jobs/{}/logs".format(job_id))`),
		fires: true,
	},
	{
		name: "paged run and job watcher",
		input: bash(`while :; do
  for id in $(${listWorkflowRuns} | sort -u); do
    j=$(for jp in 1 2 3; do ./ghr.sh api "repos/x/y/actions/runs/$id/jobs?per_page=100&page=$jp" --jq '.jobs[] | select(.status=="completed") | .id'; done | head -1)
    [ -n "$j" ] && printf '%s\\n' "$j"
  done
  sleep 120
done`),
		fires: true,
	},
	{
		name: "paged workflow-run listing before the job requests",
		input: bash(listWorkflowRuns),
		fires: true,
	},
	{
		name: "historical parallel gh sweep",
		input: bash("xargs -P 25 -I % gh api repos/x/y/pulls/%"),
		fires: true,
	},
	{
		name: "parallel gh sweep inside a quoted shell script",
		input: bash(`xargs -P8 -I % sh -c 'printf "%s" "$1"; gh pr checks "$1"' _ %`),
		fires: true,
	},
	{
		name: "historical per-run job sweep",
		input: bash(`for id in "$@"; do gh api "repos/x/y/actions/runs/$id/jobs"; done`),
		fires: true,
	},
	{
		name: "historical fixed-run polling in a written bash script",
		input: write("wait.sh", `while :; do
  gh run view 123
  sleep 30
done`),
		fires: true,
	},
	{
		name: "fixed-run polling after a newline in serialized bash",
		input: bash(`set +x
while :; do
  gh api "repos/x/y/actions/runs/123/jobs"
  sleep 30
done`),
		fires: true,
	},
	{
		name: "fixed run status poll through the REST endpoint",
		input: bash(`for attempt in 1 2 3; do
  state=$(gh api "repos/x/y/actions/runs/123" --jq .status)
done`),
		fires: true,
	},
	{
		name: "fixed run status poll after a tab-indented do",
		input: bash(`for attempt in 1 2 3\n\tdo\n\t\tgh api repos/x/y/actions/runs/123 --jq .status\n\tdone`),
		fires: true,
	},
	{
		name: "fixed run status poll in an until condition",
		input: bash(`until [ "$(gh api repos/x/y/actions/runs/123 --jq .status)" = completed ]; do sleep 30; done`),
		fires: true,
	},
	{
		name: "watch repeats a fixed run view",
		input: bash(`watch -n 5 'gh run view 123 --json status'`),
		fires: true,
	},
	{
		name: "fixed run status read before a sleep",
		input: bash(`gh api repos/x/y/actions/runs/123 --jq .status; sleep 15`),
		fires: true,
	},
	{
		name: "fixed run view before a tab-indented sleep",
		input: bash("gh run view 123 --json status\n\tsleep 30"),
		fires: true,
	},
	{
		name: "fixed run status read after a sleep",
		input: bash(`sleep 15; gh api repos/x/y/actions/runs/123 --jq .status`),
		fires: true,
	},
	{
		name: "fixed run view after a sleep with tab indentation",
		input: bash("sleep 15\n\t\tgh run view 123 --json status"),
		fires: true,
	},
	{
		name: "ordinary pull read after a sleep with tab indentation",
		input: bash("sleep 15\n\t\tgh api repos/x/y/pulls/123"),
		fires: false,
	},
	{
		name: "fixed run watch with tab-separated arguments",
		input: bash("gh\trun\twatch\t123"),
		fires: true,
	},
	{
		name: "fixed run view and sleep with tab-separated arguments",
		input: bash("sleep\t15\t;\tgh\trun\tview\t123"),
		fires: true,
	},
	{
		name: "single fixed run status API read",
		input: bash(`gh api repos/x/y/actions/runs/123 --jq .status`),
		fires: false,
	},
	{ name: "gh run watch on a fixed run", input: bash("gh run watch 123"), fires: true },
	{
		name: "unpaged workflow run listing in a shell loop",
		input: bash(`for workflow in ci.yaml build.yaml; do
  gh api "repos/x/y/actions/workflows/$workflow/runs"
done`),
		fires: true,
	},
	{
		name: "workflow run lookup by variable head in a loop",
		input: bash(`for head in "$@"; do gh api "repos/x/y/actions/runs?head_sha=$head"; done`),
		fires: true,
	},
	{
		name: "single workflow run lookup by variable head",
		input: bash(`gh api "repos/x/y/actions/runs?head_sha=$head"`),
		fires: false,
	},
	{ name: "single fixed run view", input: bash("gh run view 123"), fires: false },
	{
		name: "legacy per-job metadata",
		input: bash(`gh api "repos/x/y/actions/jobs/$job_id"`),
		fires: true,
	},
	{
		name: "legacy per-commit run lookup",
		input: bash("gh run list --commit $sha"),
		fires: true,
	},
	{
		name: "legacy variable run view",
		input: bash("gh run view $id"),
		fires: true,
	},
	{
		name: "legacy variable pull lookup",
		input: bash("gh api repos/x/y/pulls/$id"),
		fires: true,
	},
	{
		name: "legacy variable pull lookup with a repository path in a variable",
		input: bash(`R=repos/x/y; for id in 123 456; do gh api "$R/pulls/$id" --jq .state; done`),
		fires: true,
	},
	{
		name: "legacy check runs lookup with a repository path in a variable",
		input: bash(`for sha in "$@"; do gh api "$R/commits/$sha/check-runs?per_page=100"; done`),
		fires: true,
	},
	{ name: "single pull request view", input: bash("gh pr view 123"), fires: false },
	{
		name: "single pull request view with unrelated compare text in the body filter",
		input: bash(`gh pr view 123 --json body --jq '.body | contains("repos/x/y/compare/main...$head")'`),
		fires: false,
	},
	{ name: "single literal pulls API read", input: bash("gh api repos/x/y/pulls/123"), fires: false },
	{
		name: "single literal pulls API read with compare text in the body filter",
		input: bash(`gh api repos/x/y/pulls/123 --jq '.body | contains("repos/x/y/compare/main...$head")'`),
		fires: false,
	},
	{
		name: "single pull read with compare command text in the body filter",
		input: bash(`gh api repos/x/y/pulls/123 --jq '.body | contains("gh api repos/x/y/compare/main...feature")'`),
		fires: false,
	},
	{
		name: "single pull request view with a full compare URL in the body filter",
		input: bash(`gh pr view 123 --json body --jq '.body | contains( "https://api.github.com/repos/x/y/compare/main...feature")'`),
		fires: false,
	},
	{
		name: "single literal pulls API read with a full compare URL in the body filter",
		input: bash(`gh api repos/x/y/pulls/123 --jq 'select(.body == "https://api.github.com/repos/x/y/compare/main...feature")'`),
		fires: false,
	},
	{
		name: "single literal pulls API read with a compare URL assigned in the body filter",
		input: bash(`gh api repos/x/y/pulls/123 --jq '.compare_url = "https://api.github.com/repos/x/y/compare/main...feature"'`),
		fires: false,
	},
	{
		name: "single literal pulls API read with a compare path assigned in a long body filter",
		input: bash(
			`gh api repos/x/y/pulls/123 --jq '${". | ".repeat(260)}.compare_path = "repos/x/y/compare/main...feature"'`,
		),
		fires: false,
	},
	{
		name: "single pull read with a compare path in a continued output filter",
		input: bash(`gh api repos/x/y/pulls/123 --jq \\
  '.compare_path = "repos/x/y/compare/main...feature"'`),
		fires: false,
	},
	{
		name: "single pull read with a compare path in a dollar-quoted filter",
		input: bash(`gh api repos/x/y/pulls/123 --jq $'.compare_path = "repos/x/y/compare/main...feature"'`),
		fires: false,
	},
	{
		name: "compare request executed inside an output filter command substitution",
		input: bash(`gh api repos/x/y/pulls/123 --jq "$(curl -s https://api.github.com/repos/x/y/compare/main...feature)"`),
		fires: true,
	},
	{
		name: "written JSON with compare URL text",
		input: write("pull.json", '{"body":"https://api.github.com/repos/x/y/compare/main...feature"}'),
		fires: false,
	},
	{ name: "single workflow run list", input: bash(`gh run list --workflow "$workflow"`), fires: false },
	{
		name: "single workflow API read after a completed loop",
		input: bash(`for file in a b; do
  printf '%s\\n' "$file"
done
./ghr.sh api "repos/x/y/actions/workflows/ci.yaml/runs"`),
		fires: false,
	},
	// Known quota-heavy endpoints also trigger the advisory on a single read.
	{
		name: "single literal job-log read",
		input: write("collect.py", `requests.get("https://api.github.com/repos/x/y/actions/jobs/123/logs")`),
		fires: true,
	},
	{
		name: "single job-log read using curl",
		input: bash("curl -fsS 'https://api.github.com/repos/x/y/actions/jobs/123/logs'"),
		fires: true,
	},
	{
		name: "single deployment status read outside the Python loop",
		input: python(`for artifact in artifacts:
    print(artifact)
httpx.get("https://api.github.com/repos/x/y/deployments/123/statuses")`),
		fires: true,
	},
	{
		name: "single literal compare read",
		input: python(`httpx.get("https://api.github.com/repos/x/y/compare/abc...def")`),
		fires: true,
	},
	{
		name: "single literal compare read in bash",
		input: bash("gh api repos/x/y/compare/abc...def"),
		fires: true,
	},
	{
		name: "single compare after the only shell loop closes",
		input: bash(`for name in a b; do
  printf '%s\\n' "$name"
done
gh api "repos/x/y/compare/main...$head"`),
		fires: true,
	},
	{
		name: "single compare after an indented closing done",
		input: bash(`for name in a b; do
  printf '%s\\n' "$name"
  done
gh api "repos/x/y/compare/123abcd...456defa"`),
		fires: true,
	},
	{
		name: "local file comparison loop",
		input: bash(`for entry in "$@"; do
  cmp -s "archive/kunit_compare/$entry" "$working/compare/$entry"
done`),
		fires: false,
	},
	{
		name: "local comparison after an unrelated HTTP request in the loop",
		input: bash(`for ref in "$@"; do
  curl -fsS "https://example.com/artifacts/$ref"
  cmp -s "$archive/$ref" "$repo_url/compare/$ref"
done`),
		fires: false,
	},
	{
		name: "loop printing GitHub web links",
		input: bash(`for sha in "$@"; do
  echo "https://github.com/$repo/compare/main...$sha"
done`),
		fires: false,
	},
	{
		name: "large TypeScript write with unrelated loops and comments",
		input: write(
			"sum.ts",
			"// see actions/workflows/ for examples\nfor (let i = 0; i < n; i++) { total += i; }\n".repeat(2_000),
		),
		fires: false,
	},
	{
		name: "compare loop at the end of dense nested shell text",
		input: bash(`${denseShell}for outer in x; do for inner in y; do echo "$inner"; done; gh api "repos/x/y/compare/main...$outer"; done`),
		fires: true,
	},
	{
		name: "single compare read after dense nested shell text",
		input: bash(`${denseShell}gh api "repos/x/y/compare/main...$sha"`),
		fires: true,
	},
	{
		name: "unscoped tool with a matching payload",
		input: { tool: "edit", snippet: "xargs -P 25 -I % gh api repos/x/y/pulls/%" },
		fires: false,
	},
	...doubleQuotedFilterWorkloads,
	...fixedRunWorkloads,
	...fixedRunShellWorkloads,
	...loopDensityWorkloads,
];

type RuleMatch = { name: string; path: string };
type DryRunReport = {
	source: string;
	tool: string;
	evaluated: number;
	triggered: RuleMatch[];
	notTriggered: RuleMatch[];
};

test.each(cases)("$name", ({ input, fires }) => {
	const args = [omp, "ttsr", "test", "--rule", rule, "--source", "tool", "--tool", input.tool, "--file", "-", "--json"];
	if (input.file) args.push("--path", input.file);
	const result = Bun.spawnSync(args, {
		stdin: Buffer.from(input.snippet),
		cwd: home,
		env: { HOME: home, TMPDIR: home, PATH: process.env.PATH ?? "" },
		timeout: 15_000,
	});
	if (result.exitCode !== 0) throw new Error(`omp ttsr test exited ${result.exitCode}: ${result.stderr.toString()}`);

	const report: DryRunReport = JSON.parse(result.stdout.toString());
	expect(report.source).toBe("tool");
	expect(report.tool).toBe(input.tool);
	expect(report.evaluated).toBe(1);
	expect([...report.triggered, ...report.notTriggered].map(({ name, path }) => ({ name, path }))).toEqual([
		{ name: ruleName, path: rule },
	]);
	expect(report.triggered.map(({ name }) => name)).toEqual(fires ? [ruleName] : []);
}, 20_000);
