import { type Blocks, type Position, trimBlankEdges } from "../viewport-window";

export type Block = { id: number; rows: string[] };

export function random(seed: number): () => number {
	let state = seed;
	return () => (state = (state * 48271) % 2147483647) / 2147483647;
}

export function blocksOf(list: Block[]): Blocks<Block> {
	return {
		get length() {
			return list.length;
		},
		at: i => list[i]!,
		rows: b => trimBlankEdges(b.rows),
		source: list,
	};
}

export function compose(list: Block[]): string[] {
	const out: string[] = [];
	for (const block of list) {
		const rows = trimBlankEdges(block.rows);
		if (rows.length === 0) continue;
		if (out.length > 0) out.push("");
		out.push(...rows);
	}
	return out;
}

export function unitLengths(list: Block[]): number[] {
	const lengths = list.map(b => trimBlankEdges(b.rows).length);
	return lengths.map((n, i) => (n === 0 ? 0 : n + (lengths.slice(i + 1).some(m => m > 0) ? 1 : 0)));
}

export function rowOf(units: readonly number[], pos: Position<Block>): number {
	return units.slice(0, pos.index).reduce((a, b) => a + b, 0) + pos.offset;
}

export function originTable(list: Block[]): Array<{ index: number; offset: number }> {
	const origins: Array<{ index: number; offset: number }> = [];
	let above: { index: number; offset: number } | undefined;
	list.forEach((block, index) => {
		const rows = trimBlankEdges(block.rows).length;
		if (rows === 0) return;
		if (above) origins.push(above);
		for (let offset = 0; offset < rows; offset++) origins.push({ index, offset });
		above = { index, offset: rows };
	});
	return origins;
}

export function transcript(
	count: number,
	seed: number,
	emptyRate: number,
	row: (id: number, r: number) => string = (id, r) => `b${id}r${r}`,
): Block[] {
	const next = random(seed);
	return Array.from({ length: count }, (_, id) => {
		const kind = next();
		if (kind < emptyRate) return { id, rows: [] };
		if (kind < emptyRate + 0.05) return { id, rows: ["   ", "", "\t"] };
		const body = Array.from({ length: 1 + Math.floor(next() * 5) }, (_, r) => (next() < 0.1 ? "" : row(id, r)));
		body[0] ||= `b${id}first`;
		body[body.length - 1] ||= `b${id}last`;
		return { id, rows: kind < emptyRate + 0.2 ? ["", ...body, " "] : body };
	});
}
