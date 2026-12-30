import { afterAll, expect, test } from "bun:test";
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

const omp = Bun.which(process.env.OMP_BIN ?? "omp");
if (!omp) throw new Error("Install Omp or set OMP_BIN to the Omp executable");

// The JSON condition is right only for a tool whose arguments are the Slack payload; bash and eval get the send pattern.
const MCP_RULE = "slack-shared-channels";
const CODE_RULE = "slack-shared-channels-code";
const rules = [MCP_RULE, CODE_RULE];
const home = mkdtempSync(join(tmpdir(), "omp-slack-rule-test-"));
afterAll(() => rmSync(home, { recursive: true, force: true }));

const dm = "D0123456789";
const channel = "C0123456789";
const python = (code: string) => ({ tool: "eval", snippet: JSON.stringify({ language: "py", code }) });
const bash = (command: string) => ({ tool: "bash", snippet: JSON.stringify({ command }) });
const mcp = (tool: string, id: string) => ({ tool, snippet: JSON.stringify({ channel_id: id, message: "hi" }) });
const xd = (tool: string, id: string) => ({ ...mcp("write", id), file: `xd://${tool}` });

const cases: { name: string; input: { tool: string; snippet: string; file?: string }; fires: string[] }[] = [
	{ name: "eval cell reads a direct message", input: python(`slack.read_channel({"channel_id": "${dm}"})`), fires: [] },
	{ name: "eval cell sends a direct message", input: python(`slack.send_message({"channel_id": "${dm}", "text": "hi"})`), fires: [CODE_RULE] },
	{ name: "eval cell sends to a channel", input: python(`slack.send_message({"channel_id": "${channel}", "text": "hi"})`), fires: [] },
	// A tool whose arguments reach the matcher as raw code, not JSON: the JSON condition would fire on this read.
	{ name: "raw eval code reads a direct message", input: { tool: "eval", snippet: `slack.read_channel({"channel_id": "${dm}"})` }, fires: [] },
	{ name: "raw eval code sends a direct message", input: { tool: "eval", snippet: `slack.send_message({"channel_id": "${dm}"})` }, fires: [CODE_RULE] },
	{ name: "bash sends a direct message", input: bash(`mcp-slack send_message --channel-id ${dm} --text hi`), fires: [CODE_RULE] },
	{ name: "bash reads a direct message", input: bash(`mcp-slack read_channel --channel-id ${dm}`), fires: [] },
	{ name: "bash pipes a direct message payload to a read", input: bash(`echo '{"channel_id": "${dm}"}' | mcp-slack read_channel`), fires: [] },
	{ name: "MCP send to a direct message", input: mcp("mcp__slack_send_message", dm), fires: [MCP_RULE] },
	{ name: "MCP draft to a direct message", input: mcp("mcp__slack_send_message_draft", dm), fires: [MCP_RULE] },
	{ name: "MCP schedule to a direct message", input: mcp("mcp__slack_schedule_message", dm), fires: [MCP_RULE] },
	{ name: "MCP send to a channel", input: mcp("mcp__slack_send_message", channel), fires: [] },
	{ name: "MCP read of a direct message", input: mcp("mcp__slack_read_channel", dm), fires: [] },
	{ name: "xd write sends a direct message", input: xd("mcp__slack_send_message", dm), fires: [MCP_RULE] },
	{ name: "xd write sends to a channel", input: xd("mcp__slack_send_message", channel), fires: [] },
];

type DryRunReport = { source: string; tool: string; evaluated: number; triggered: { name: string }[] };

test.each(cases)("$name", ({ input, fires }) => {
	const fired = rules.filter(name => {
		const args = [omp, "ttsr", "test", "--rule", join(import.meta.dir, `../${name}.md`), "--source", "tool", "--tool", input.tool, "--file", "-", "--json"];
		if (input.file) args.push("--path", input.file);
		const result = Bun.spawnSync(args, {
			stdin: Buffer.from(input.snippet),
			cwd: home,
			env: { HOME: home, TMPDIR: home, PATH: process.env.PATH ?? "" },
			timeout: 60_000,
		});
		if (result.exitCode !== 0) throw new Error(`omp ttsr test exited ${result.exitCode}: ${result.stderr.toString()}`);
		const report: DryRunReport = JSON.parse(result.stdout.toString());
		expect([report.source, report.tool, report.evaluated]).toEqual(["tool", input.tool, 1]);
		return report.triggered.some(rule => rule.name === name);
	});
	expect(fired).toEqual(fires);
}, 150_000);
