import { afterEach, describe, expect, test } from "bun:test";
import * as path from "node:path";
import { dlopen, FFIType } from "bun:ffi";
import memoryLog, {
	createMemorySampler,
	DEFAULT_MEMORY_LOG_INTERVAL_MS,
	GLIBC_READ_LIMIT_MS,
	type GlibcSample,
	MAX_MEMORY_LOG_INTERVAL_MS,
	MEMORY_LOG_GLOBAL_KEY,
	MEMORY_LOG_INTERVAL_ENV,
	MEMORY_LOG_MESSAGE,
	type MemorySample,
	openGlibcReader,
	readMemorySample,
	resolveMemoryLogIntervalMs,
	startMemoryLog,
} from "../memory-log";

const MODULE_PATH = path.join(import.meta.dir, "..", "memory-log.ts");
const SAMPLE_KEYS = ["arrayBuffers", "external", "heapTotal", "heapUsed", "rss"];
const GLIBC_KEYS = ["glibcArena", "glibcFree", "glibcInUse", "glibcMmapped", "glibcReadMs"];
const ON_GLIBC_X64 = process.platform === "linux" && process.arch === "x64";
/** Whether glibc can be read here, checked apart from the module: Linux x64 with a libc.so.6. */
const HAS_GLIBC = ON_GLIBC_X64 && (() => {
	try {
		dlopen("libc.so.6", { mallinfo2: { args: [FFIType.ptr], returns: FFIType.ptr } }).close();
		return true;
	} catch {
		return false;
	}
})();
const MIB = 1024 * 1024;

type Line = [string, Record<string, unknown>];
type Shared = { [MEMORY_LOG_GLOBAL_KEY]?: () => void };

/** A timer that fires only when the test says so, and counts what the line did to it. */
function manualTimer() {
	const state = { callback: undefined as (() => void) | undefined, ms: 0, unrefs: 0, cleared: 0 };
	const handle = { unref: () => void (state.unrefs += 1) };
	return {
		state,
		setInterval: (callback: () => void, ms: number) => {
			state.callback = callback;
			state.ms = ms;
			return handle;
		},
		clearInterval: (timer: unknown) => {
			if (timer === handle) state.cleared += 1;
		},
		tick: () => state.callback?.(),
	};
}

/** A stand-in for omp's extension API that records the logger's calls. */
function fakePi() {
	const debug: Line[] = [];
	const warn: Line[] = [];
	const pi = {
		logger: {
			debug: (message: string, context: Record<string, unknown>) => debug.push([message, context]),
			warn: (message: string, context: Record<string, unknown>) => warn.push([message, context]),
		},
	} as never;
	return { pi, debug, warn };
}

function withInterval<T>(value: string, run: () => T): T {
	const saved = process.env[MEMORY_LOG_INTERVAL_ENV];
	process.env[MEMORY_LOG_INTERVAL_ENV] = value;
	try {
		return run();
	} finally {
		if (saved === undefined) delete process.env[MEMORY_LOG_INTERVAL_ENV];
		else process.env[MEMORY_LOG_INTERVAL_ENV] = saved;
	}
}

/** The change in each counter across `make`, with a full collection before each reading. */
function growth(make: () => unknown): { delta: MemorySample; held: unknown } {
	Bun.gc(true);
	const before = readMemorySample();
	const held = make();
	Bun.gc(true);
	const after = readMemorySample();
	const delta = Object.fromEntries(SAMPLE_KEYS.map(key => [key, after[key as keyof MemorySample] - before[key as keyof MemorySample]]));
	return { delta: delta as MemorySample, held };
}

afterEach(() => {
	// The extension's line is process-wide; stop it so each test, and each rerun, starts clean.
	const shared = globalThis as Shared;
	shared[MEMORY_LOG_GLOBAL_KEY]?.();
	delete shared[MEMORY_LOG_GLOBAL_KEY];
});

describe("memory-log", () => {
	test("a reading holds every counter as a non-negative number of bytes, and nothing else", () => {
		const sample = readMemorySample();
		expect(Object.keys(sample).sort()).toEqual(SAMPLE_KEYS);
		for (const value of Object.values(sample)) {
			expect(Number.isFinite(value)).toBe(true);
			expect(value).toBeGreaterThanOrEqual(0);
		}
		expect(sample.rss).toBeGreaterThan(0);
		expect(sample.heapTotal).toBeGreaterThan(0);
	});

	test("objects held in the heap raise the heap counters and not the buffer counters (planted)", () => {
		const { delta, held } = growth(() => Array.from({ length: 500_000 }, (_, i) => ({ i, s: `x${i}` })));
		expect(delta.heapTotal).toBeGreaterThan(8 * MIB);
		expect(delta.heapUsed).toBeGreaterThan(8 * MIB);
		expect(delta.arrayBuffers).toBeLessThan(MIB);
		expect(delta.external).toBeLessThan(16 * MIB);
		expect((held as unknown[]).length).toBe(500_000);
	});

	test("a buffer held outside the heap raises the buffer counters, not the heap's size (planted)", () => {
		const { delta, held } = growth(() => {
			const buffer = new ArrayBuffer(64 * MIB);
			new Uint8Array(buffer).fill(1);
			return buffer;
		});
		// 60 of the 64 MiB: other buffers the suite frees between the readings lower the counters a little.
		expect(delta.arrayBuffers).toBeGreaterThanOrEqual(60 * MIB);
		expect(delta.external).toBeGreaterThanOrEqual(60 * MIB);
		expect(delta.heapTotal).toBeLessThan(16 * MIB);
		expect((held as ArrayBuffer).byteLength).toBe(64 * MIB);
	});

	test("a Node Buffer held outside the heap raises `external` (planted)", () => {
		const { delta, held } = growth(() => Buffer.alloc(64 * MIB, 1));
		expect(delta.external).toBeGreaterThanOrEqual(60 * MIB);
		expect(delta.heapTotal).toBeLessThan(16 * MIB);
		expect((held as Buffer).length).toBe(64 * MIB);
	});

	test.if(HAS_GLIBC)("glibc's counters see memory malloc'd from glibc, mapped and in its arenas (planted)", () => {
		const read = openGlibcReader();
		if (!read) throw new Error("expected a glibc reader on Linux x64");
		const libc = dlopen("libc.so.6", {
			malloc: { args: [FFIType.u64], returns: FFIType.ptr },
			free: { args: [FFIType.ptr], returns: FFIType.void },
		});
		const before = read();
		const big = libc.symbols.malloc(64 * MIB);
		const small = Array.from({ length: 20_000 }, () => libc.symbols.malloc(1024));
		const held = read();
		libc.symbols.free(big);
		for (const pointer of small) libc.symbols.free(pointer);
		const after = read();
		expect(held.glibcMmapped - before.glibcMmapped).toBeGreaterThanOrEqual(64 * MIB);
		expect(held.glibcInUse - before.glibcInUse).toBeGreaterThanOrEqual(19 * MIB);
		expect(held.glibcArena).toBeGreaterThanOrEqual(held.glibcInUse);
		expect(held.glibcMmapped - after.glibcMmapped).toBeGreaterThanOrEqual(64 * MIB);
		expect(held.glibcInUse - after.glibcInUse).toBeGreaterThanOrEqual(19 * MIB);
	});

	test("without a libc to open there is no glibc reader, and the line keeps the base counters", () => {
		const reader = openGlibcReader(() => {
			throw new Error("no libc.so.6");
		});
		expect(reader).toBeUndefined();
		expect(Object.keys(createMemorySampler(reader)()).sort()).toEqual(SAMPLE_KEYS);
	});

	test("the sampler adds glibc's counters and their read time, and drops them after a read slower than the limit", () => {
		const counters: GlibcSample = { glibcArena: 4, glibcInUse: 3, glibcFree: 1, glibcMmapped: 9 };
		const clock = [0, 1.5, 10, 10 + GLIBC_READ_LIMIT_MS + 5];
		let tick = 0;
		let reads = 0;
		const sample = createMemorySampler(
			() => {
				reads += 1;
				return counters;
			},
			() => clock[tick++],
		);
		const first = sample();
		expect(first).toMatchObject({ ...counters, glibcReadMs: 1.5 });
		const slow = sample();
		expect(slow).toMatchObject({ ...counters, glibcReadMs: GLIBC_READ_LIMIT_MS + 5 });
		const later = sample();
		expect(Object.keys(later).sort()).toEqual(SAMPLE_KEYS);
		expect(reads).toBe(2);
		expect(Object.keys(createMemorySampler(undefined)()).sort()).toEqual(SAMPLE_KEYS);
	});

	test("writes one line at start and one per tick, on an unref'd timer, until it is stopped", () => {
		const timer = manualTimer();
		const lines: Line[] = [];
		let reading = 0;
		const stop = startMemoryLog({
			intervalMs: 1234,
			log: (message, context) => lines.push([message, context]),
			warn: () => {
				throw new Error("no warning expected");
			},
			sample: (): MemorySample => ({ rss: ++reading, heapTotal: 2, heapUsed: 3, external: 4, arrayBuffers: 5 }),
			setInterval: timer.setInterval,
			clearInterval: timer.clearInterval,
		});
		expect(timer.state.ms).toBe(1234);
		expect(timer.state.unrefs).toBe(1);
		expect(lines).toHaveLength(1);
		timer.tick();
		timer.tick();
		expect(lines.map(([message, context]) => [message, context.rss])).toEqual([
			[MEMORY_LOG_MESSAGE, 1],
			[MEMORY_LOG_MESSAGE, 2],
			[MEMORY_LOG_MESSAGE, 3],
		]);
		expect(Object.keys(lines[0][1]).sort()).toEqual(SAMPLE_KEYS);
		stop();
		stop();
		expect(timer.state.cleared).toBe(1);
	});

	test("a reading that throws stops the line and warns once", () => {
		const timer = manualTimer();
		const lines: Line[] = [];
		const warnings: Line[] = [];
		const stop = startMemoryLog({
			intervalMs: 10,
			log: (message, context) => lines.push([message, context]),
			warn: (message, context) => warnings.push([message, context]),
			sample: () => {
				throw new Error("no reading");
			},
			setInterval: timer.setInterval,
			clearInterval: timer.clearInterval,
		});
		expect(lines).toHaveLength(0);
		expect(timer.state.cleared).toBe(1);
		expect(warnings).toEqual([["memory-log: a reading failed, so the line stops", { error: "no reading" }]]);
		stop();
		expect(timer.state.cleared).toBe(1);
	});

	test("OMP_MEMORY_LOG_INTERVAL_MS: unset or blank is 5 minutes, 0 is off, a bad or too long value warns and is 5 minutes", () => {
		const warnings: Line[] = [];
		const warn = (message: string, context: Record<string, unknown>) => warnings.push([message, context]);
		expect(DEFAULT_MEMORY_LOG_INTERVAL_MS).toBe(300_000);
		expect(resolveMemoryLogIntervalMs(undefined, warn)).toBe(300_000);
		expect(resolveMemoryLogIntervalMs("  ", warn)).toBe(300_000);
		expect(resolveMemoryLogIntervalMs("60000", warn)).toBe(60_000);
		expect(resolveMemoryLogIntervalMs(String(MAX_MEMORY_LOG_INTERVAL_MS), warn)).toBe(2_147_483_647);
		expect(resolveMemoryLogIntervalMs("0", warn)).toBeUndefined();
		expect(warnings).toHaveLength(0);
		const bad = ["-5", "5s", "2.5", "1e400", "2147483648"];
		for (const value of bad) expect(resolveMemoryLogIntervalMs(value, warn)).toBe(300_000);
		expect(warnings.map(([, context]) => context.value)).toEqual(bad);
	});

	test("the extension writes its first line when omp binds it, and binding it again (a subagent) starts nothing more", () => {
		const { pi, debug, warn } = fakePi();
		withInterval("3600000", () => {
			memoryLog(pi);
			memoryLog(pi);
		});
		expect(debug.map(([message]) => message)).toEqual([MEMORY_LOG_MESSAGE]);
		expect(Object.keys(debug[0][1]).sort()).toEqual(HAS_GLIBC ? [...SAMPLE_KEYS, ...GLIBC_KEYS].sort() : SAMPLE_KEYS);
		expect(warn).toHaveLength(0);
	});

	test("a fresh import of the file (omp's /reload) starts no second line", async () => {
		const { pi, debug } = fakePi();
		// A dynamic import with a query is how omp loads a fresh copy; a static import cannot do that.
		const fresh = (await import(`${MODULE_PATH}?fresh=${Date.now()}`)) as { default: typeof memoryLog };
		expect(fresh.default).not.toBe(memoryLog);
		withInterval("3600000", () => {
			memoryLog(pi);
			fresh.default(pi);
		});
		expect(debug).toHaveLength(1);
	});

	test("a copy loaded in a worker thread (a subagent's worker) writes nothing", async () => {
		const source = [
			`import memoryLog from ${JSON.stringify(MODULE_PATH)};`,
			`const lines = [];`,
			`const log = (message) => lines.push(message);`,
			`process.env[${JSON.stringify(MEMORY_LOG_INTERVAL_ENV)}] = "3600000";`,
			`memoryLog({ logger: { debug: log, warn: log } });`,
			`postMessage(lines);`,
		].join("\n");
		const url = URL.createObjectURL(new Blob([source], { type: "text/javascript" }));
		const worker = new Worker(url);
		const done = Promise.withResolvers<unknown>();
		worker.onmessage = event => done.resolve(event.data);
		worker.onerror = event => done.reject(event);
		try {
			expect(await done.promise).toEqual([]);
		} finally {
			worker.terminate();
			URL.revokeObjectURL(url);
		}
	});

	test("the running line does not keep the session API object alive", async () => {
		const bind = () => {
			const { pi } = fakePi();
			withInterval("3600000", () => memoryLog(pi));
			return new WeakRef(pi as object);
		};
		const ref = bind();
		for (let i = 0; i < 5 && ref.deref() !== undefined; i++) {
			// Yield once so the stack frame that held `pi` is gone before the collection; no time passes.
			await Bun.sleep(0);
			Bun.gc(true);
		}
		expect((globalThis as Shared)[MEMORY_LOG_GLOBAL_KEY]).toBeDefined();
		expect(ref.deref()).toBeUndefined();
	});
});
