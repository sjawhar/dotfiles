const MISE_OS: Partial<Record<NodeJS.Platform, string>> = { linux: "linux", darwin: "macos" };

export function ompPin(miseToml: string, platform: NodeJS.Platform): string {
	const parsed: unknown = Bun.TOML.parse(miseToml);
	const tools = parsed && typeof parsed === "object" && "tools" in parsed && parsed.tools && typeof parsed.tools === "object" ? parsed.tools : {};
	const entry = "github:sjawhar/oh-my-pi" in tools ? tools["github:sjawhar/oh-my-pi"] : undefined;
	const rows: unknown[] = Array.isArray(entry) ? entry : [entry];
	const os = MISE_OS[platform];
	const versions = rows.flatMap(row => {
		if (typeof row === "string") return [row];
		if (row && typeof row === "object" && "version" in row && typeof row.version === "string") {
			const only = "os" in row && Array.isArray(row.os) ? row.os : undefined;
			return !only || (os !== undefined && only.includes(os)) ? [row.version] : [];
		}
		return [];
	});
	if (versions.length !== 1) throw new Error(`omp-pin: mise.toml pins ${versions.length} "github:sjawhar/oh-my-pi" versions for ${platform}, not one`);
	const pin = /^(\d+\.\d+\.\d+)(?:-.*)?$/.exec(versions[0]);
	if (!pin) throw new Error(`omp-pin: "github:sjawhar/oh-my-pi" = "${versions[0]}" is not a release version`);
	return pin[1];
}
