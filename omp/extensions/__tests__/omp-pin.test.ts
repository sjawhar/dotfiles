import { expect, test } from "bun:test";
import * as path from "node:path";
import { ompPin } from "./omp-pin";

const rows = (linux: string, macos: string) =>
	`[tools]\n"github:sjawhar/oh-my-pi" = [{ version = "${linux}", os = ["linux"], bump = false }, { version = "${macos}", os = ["macos"], bump = false }]\n`;

test("the tests load the omp of mise.toml's row for the platform they run on", async () => {
	const text = await Bun.file(path.join(import.meta.dir, "..", "..", "..", "mise.toml")).text();
	const linux = ompPin(text, "linux");
	const macos = ompPin(text, "darwin");
	expect(linux).toMatch(/^\d+\.\d+\.\d+$/);
	expect(macos).toMatch(/^\d+\.\d+\.\d+$/);
	expect(ompPin(rows("19.9.0-sami.1", "18.18.6-sami.2"), "linux")).toBe("19.9.0");
	expect(ompPin(rows("19.9.0-sami.1", "18.18.6-sami.2"), "darwin")).toBe("18.18.6");
	expect(ompPin(`[tools]\n"github:sjawhar/oh-my-pi" = "19.9.0-sami.1"\n`, "darwin")).toBe("19.9.0");
});

test("a platform with no row, or with two, stops the load", () => {
	expect(() => ompPin(rows("19.9.0-sami.1", "18.18.6-sami.2"), "win32")).toThrow(/pins 0/);
	expect(() => ompPin(rows("19.9.0-sami.1", "18.18.6-sami.2").replace('["macos"]', '["linux"]'), "linux")).toThrow(/pins 2/);
	expect(() => ompPin("[tools]\n", "linux")).toThrow(/pins 0/);
});
