import * as path from "node:path";
import type { HookAPI } from "@oh-my-pi/pi-coding-agent/extensibility/hooks";

const MUTATING_TOOLS: Record<string, true> = {
	edit: true,
	write: true,
	bash: true,
	eval: true,
	ast_edit: true,
	lsp: true,
};

const SLOW_MS = 120_000;
const LOCK_BUSY = 75;
const FLOCK = Bun.which("flock");

export interface SnapshotResult {
	busy: boolean;
	code: number | null;
	stderr: string;
}

export async function snapshot(
	root: string,
	opts: { slowMs?: number; onSlow?: () => void } = {},
): Promise<SnapshotResult> {
	const { slowMs = SLOW_MS, onSlow } = opts;
	const jj = ["jj", "util", "snapshot"];
	const argv = FLOCK
		? [
				FLOCK,
				"--nonblock",
				"--no-fork",
				"--conflict-exit-code",
				String(LOCK_BUSY),
				path.join(root, ".jj", "omp-jj-snapshot.lock"),
				...jj,
			]
		: jj;
	const proc = Bun.spawn(argv, { cwd: root, detached: true, stdin: "ignore", stdout: "ignore", stderr: "pipe" });
	const slowTimer = onSlow ? setTimeout(onSlow, slowMs) : undefined;
	try {
		const [stderr, code] = await Promise.all([new Response(proc.stderr).text(), proc.exited]);
		return { busy: Boolean(FLOCK) && code === LOCK_BUSY, code, stderr: stderr.trim() };
	} finally {
		clearTimeout(slowTimer);
	}
}

export default function jjSnapshot(pi: HookAPI): void {
	const roots = new Map<string, string | null>();
	const inflight = new Set<string>();

	async function jjRoot(cwd: string): Promise<string | null> {
		const cached = roots.get(cwd);
		if (cached !== undefined) return cached;
		const res = await pi.exec("jj", ["root", "--ignore-working-copy"], {
			cwd,
			timeout: 5_000,
		});
		const root = res.code === 0 ? res.stdout.trim() : null;
		roots.set(cwd, root);
		return root;
	}

	pi.on("tool_result", async (event, ctx) => {
		if (!MUTATING_TOOLS[event.toolName]) return;
		const root = await jjRoot(ctx.cwd);
		if (!root || inflight.has(root)) return;
		inflight.add(root);
		void snapshot(root, {
			onSlow: () =>
				pi.logger.warn("jj-snapshot: 'jj util snapshot' is still running; this root's snapshots skip until it ends", {
					root,
					slowMs: SLOW_MS,
				}),
		})
			.then((res) => {
				if (res.busy || res.code === 0) return;
				pi.logger.warn("jj-snapshot: 'jj util snapshot' failed; this working copy is not being recorded", {
					root,
					code: res.code,
					stderr: res.stderr,
				});
			})
			.catch((err: unknown) => {
				pi.logger.warn("jj-snapshot: could not run 'jj util snapshot'", { root, err: String(err) });
			})
			.finally(() => {
				inflight.delete(root);
			});
	});
}
