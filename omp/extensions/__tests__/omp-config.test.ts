import { expect, test } from "bun:test";
import * as path from "node:path";

test("omp/config.yml keeps what bash calls leave running when a session ends or is replaced", async () => {
	const config = Bun.YAML.parse(await Bun.file(path.join(import.meta.dir, "..", "..", "config.yml")).text()) as {
		bash?: { reapBackground?: unknown };
	};
	expect(config.bash?.reapBackground).toBe(false);
});
