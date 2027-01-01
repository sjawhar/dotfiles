import { expect, test } from "bun:test";
import * as path from "node:path";

test("omp/config.yml names each top-level key once", async () => {
	const text = await Bun.file(path.join(import.meta.dir, "..", "..", "config.yml")).text();
	const written = [...text.matchAll(/^([^\s#-][^:]*):/gm)].map(match => match[1]);
	expect(written).toEqual(Object.keys(Bun.YAML.parse(text) as object));
});
