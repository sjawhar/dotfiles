// Write omp's memory counters to its log when it starts and every 5 minutes after, so a session
// that grew can be read afterwards: did the main thread's JavaScript heap grow (`heapTotal`), its
// buffers outside the heap (`external`, `arrayBuffers`; Bun counts them in `heapUsed` too), glibc's
// malloc (`glibc*`), or only the process's resident memory (`rss`)? On 2026-12-29 the omp session
// CHKIN reached 108.4 GiB of anonymous memory and the kernel killed it at 10:08Z; its log had no
// line from 07:29 to 10:06, so nobody can say which of those grew (dispatch://INFRA-9191). On
// 2026-12-30 the omp of the pod session CULLLG held 43 GiB in one 64 GiB chunk from glibc's malloc,
// which omp's Rust natives use and which none of `process.memoryUsage()`'s counters sees. A
// placement red-team ruled that this line belongs here, in an extension, not in omp: the extension
// API gives it the logger and the main process, on the 18.18.6 release and on upstream v19.9.0
// alike (MemLeakIdle.MemLogPlacement, 2026-12-30).
//
// One line, `process.memory`, at debug level, all values in bytes. `process.memoryUsage()` read in
// 0.17 ms at 30 million live objects (bun 1.4.5, 2026-12-30). `rss` covers the whole process; the
// heap and buffer counters cover the main thread only, so a subagent in a worker thread shows up in
// `rss` alone. `rss` less the others is no estimate of native memory: an untouched buffer counts in
// `external` but not in `rss`. The glibc counters come from `mallinfo2()` through `bun:ffi`, on
// Linux x64 only (the call returns its struct through a hidden pointer, which is the first argument
// only in the x64 calling convention): `glibcMmapped` is memory in chunks glibc mapped on their own
// (large allocations, like CULLLG's), `glibcArena` the memory its arenas hold, of which
// `glibcInUse` is allocated and `glibcFree` is free. Like `rss`, they cover the whole process, worker
// threads included. Elsewhere, or when libc cannot be opened, the
// glibc counters are left out. `mallinfo2()` walks glibc's free lists: it took 0.002 ms on a fresh
// heap, 2.7 ms with 100,000 free chunks and 202 ms with 1.1 million (bun 1.4.5), and 0.15 to 2.83 ms
// per tick in an omp 18.18.6 running three subagents (2026-12-30), so each
// line carries `glibcReadMs`, and after the first read slower than 20 ms the line leaves the glibc
// counters out for the rest of the process. Known limit: that first slow read still blocks the event
// loop for its whole length (a review measured 57 ms with 400,000 free chunks, 2026-12-30).
// Left out on purpose: `bun:jsc`'s `heapStats()`, which walks the
// heap (about 1.2 s at 31 million objects, a multi-second event-loop block at every tick on the
// large sessions this line exists for); its `heapSize()`, which read the same as `heapUsed` at
// 4.5 ms; and its `memoryUsage()` allocator counters, which do not track live memory (`currentCommit`
// read 638 GB in an omp whose `rss` was 4.3 GB). No heap contents and no object type names are read.
// Known limit: the line goes through omp's logger like any other line; when the logger's buffer
// fills it writes to the log file synchronously, and that write, not the reading, sets the tick's
// worst-case cost (a review measured 14.65 ms behind a 12 ms slow write, 2026-12-30).
//
// One timer per process. omp binds this factory again for every subagent it runs in the same
// thread, imports this file afresh on `/reload`, and a subagent in a worker thread loads its own
// copy, so the factory starts the timer only in the main thread and only when no copy of this
// module has started one (a process-wide `Symbol.for` key). The timer is unref'd, so it never keeps
// omp alive, and it holds only the logger, not the session API object.
// OMP_MEMORY_LOG_INTERVAL_MS sets the interval in milliseconds; 0 turns the line off.
import { dlopen, FFIType } from "bun:ffi";
import type { ExtensionAPI } from "@oh-my-pi/pi-coding-agent";

export const MEMORY_LOG_INTERVAL_ENV = "OMP_MEMORY_LOG_INTERVAL_MS";
export const DEFAULT_MEMORY_LOG_INTERVAL_MS = 5 * 60_000;
/** The longest delay a timer keeps; Bun turns a longer one into 1 ms. */
export const MAX_MEMORY_LOG_INTERVAL_MS = 2_147_483_647;
export const MEMORY_LOG_MESSAGE = "process.memory";
/** Where the running line's stop function lives, shared by every copy of this module. */
export const MEMORY_LOG_GLOBAL_KEY = Symbol.for("dotfiles.omp.memory-log");

/** glibc malloc's totals from `mallinfo2()`, in bytes. */
export type GlibcSample = {
	glibcArena: number;
	glibcInUse: number;
	glibcFree: number;
	glibcMmapped: number;
};

/** One reading, in bytes. The glibc counters are present only where {@link openGlibcReader} works. */
export type MemorySample = {
	rss: number;
	heapTotal: number;
	heapUsed: number;
	external: number;
	arrayBuffers: number;
	/** How long the glibc read took, in milliseconds. */
	glibcReadMs?: number;
} & Partial<GlibcSample>;

type Log = (message: string, context: Record<string, unknown>) => void;
type Timer = { unref?(): unknown };

/**
 * A reader of glibc's `mallinfo2()`, or `undefined` off Linux x64 or when libc cannot be opened.
 * `struct mallinfo2` is ten `size_t` fields: arena, ordblks, smblks, hblks, hblkhd, usmblks, fsmblks,
 * uordblks, fordblks, keepcost.
 */
export function openGlibcReader(open: () => ReturnType<typeof openLibc> = openLibc): (() => GlibcSample) | undefined {
	if (process.platform !== "linux" || process.arch !== "x64") return undefined;
	let lib: ReturnType<typeof openLibc>;
	try {
		lib = open();
	} catch {
		return undefined;
	}
	const out = new BigUint64Array(10);
	return () => {
		lib.symbols.mallinfo2(out);
		return { glibcArena: Number(out[0]), glibcInUse: Number(out[7]), glibcFree: Number(out[8]), glibcMmapped: Number(out[4]) };
	};
}

function openLibc() {
	// The struct is returned through a hidden first pointer argument (x64 System V), so the call is
	// declared as taking that pointer.
	return dlopen("libc.so.6", { mallinfo2: { args: [FFIType.ptr], returns: FFIType.ptr } });
}

/** A glibc read slower than this is the last one: the line drops the glibc counters after it. */
export const GLIBC_READ_LIMIT_MS = 20;

/** The counters of `process.memoryUsage()`, in bytes. */
export function readMemorySample(): MemorySample {
	const { rss, heapTotal, heapUsed, external, arrayBuffers } = process.memoryUsage();
	return { rss, heapTotal, heapUsed, external, arrayBuffers };
}

/**
 * A reading function: {@link readMemorySample} plus, while `glibc` is given and fast, the glibc
 * counters and `glibcReadMs`, the time their read took. The first read slower than
 * {@link GLIBC_READ_LIMIT_MS} still reports its counters and its time, and later readings leave the
 * glibc counters out.
 */
export function createMemorySampler(
	glibc: (() => GlibcSample) | undefined,
	now: () => number = () => performance.now(),
): () => MemorySample {
	let reader = glibc;
	return () => {
		const sample = readMemorySample();
		if (!reader) return sample;
		const start = now();
		const counters = reader();
		const glibcReadMs = Math.round((now() - start) * 100) / 100;
		if (glibcReadMs > GLIBC_READ_LIMIT_MS) reader = undefined;
		return { ...sample, ...counters, glibcReadMs };
	};
}

/**
 * The interval OMP_MEMORY_LOG_INTERVAL_MS asks for: unset or blank gives the default, `0` gives
 * `undefined` (off), and anything but an integer from 0 to {@link MAX_MEMORY_LOG_INTERVAL_MS} is
 * reported to `warn` and gives the default.
 */
export function resolveMemoryLogIntervalMs(raw: string | undefined, warn: Log): number | undefined {
	const text = raw?.trim();
	if (!text) return DEFAULT_MEMORY_LOG_INTERVAL_MS;
	const value = Number(text);
	if (!Number.isInteger(value) || value < 0 || value > MAX_MEMORY_LOG_INTERVAL_MS) {
		warn(`memory-log: ignoring ${MEMORY_LOG_INTERVAL_ENV}; expected an integer from 0 to ${MAX_MEMORY_LOG_INTERVAL_MS}`, {
			value: text,
		});
		return DEFAULT_MEMORY_LOG_INTERVAL_MS;
	}
	return value === 0 ? undefined : value;
}

export type MemoryLogOptions = {
	intervalMs: number;
	log: Log;
	warn: Log;
	/** Injectable for tests. Default {@link createMemorySampler} over {@link openGlibcReader}. */
	sample?: () => MemorySample;
	/** Injectable for tests. Default `setInterval` and `clearInterval`. */
	setInterval?: (callback: () => void, ms: number) => Timer;
	clearInterval?: (timer: Timer) => void;
};

/**
 * Writes the line now and every `intervalMs` on an unref'd timer. A reading that throws stops the
 * line and is reported to `warn` once. Returns the function that stops it.
 */
export function startMemoryLog(options: MemoryLogOptions): () => void {
	const sample = options.sample ?? createMemorySampler(openGlibcReader());
	const schedule = options.setInterval ?? ((callback, ms) => setInterval(callback, ms));
	const cancel = options.clearInterval ?? (timer => clearInterval(timer as NodeJS.Timeout));
	const { log, warn } = options;
	let timer: Timer | undefined;
	const stop = () => {
		if (timer === undefined) return;
		cancel(timer);
		timer = undefined;
	};
	const write = () => {
		try {
			log(MEMORY_LOG_MESSAGE, { ...sample() });
		} catch (error) {
			stop();
			warn("memory-log: a reading failed, so the line stops", { error: error instanceof Error ? error.message : String(error) });
		}
	};
	timer = schedule(write, options.intervalMs);
	timer.unref?.();
	write();
	return stop;
}

type Shared = { [MEMORY_LOG_GLOBAL_KEY]?: () => void };

export default function memoryLog(pi: ExtensionAPI): void {
	const shared = globalThis as Shared;
	if (!Bun.isMainThread || shared[MEMORY_LOG_GLOBAL_KEY]) return;
	const logger = pi.logger;
	const warn: Log = (message, context) => logger.warn(message, context);
	const intervalMs = resolveMemoryLogIntervalMs(process.env[MEMORY_LOG_INTERVAL_ENV], warn);
	if (intervalMs === undefined) return;
	shared[MEMORY_LOG_GLOBAL_KEY] = startMemoryLog({ intervalMs, log: (message, context) => logger.debug(message, context), warn });
}
