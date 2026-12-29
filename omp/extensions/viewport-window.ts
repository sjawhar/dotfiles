export interface Blocks<B> {
	readonly length: number;
	at(index: number): B;
	rows(block: B): readonly string[];
	readonly source: unknown;
}

export interface Position<B> {
	block: B;
	index: number;
	offset: number;
	source: unknown;
}

export function trimBlankEdges(rows: readonly string[]): readonly string[] {
	let start = 0;
	let end = rows.length;
	while (start < end && !/\S/.test(rows[start]!)) start++;
	while (end > start && !/\S/.test(rows[end - 1]!)) end--;
	return start === 0 && end === rows.length ? rows : rows.slice(start, end);
}

function nextNonEmpty<B>(blocks: Blocks<B>, from: number): number {
	for (let index = Math.max(0, from); index < blocks.length; index++) {
		if (blocks.rows(blocks.at(index)).length > 0) return index;
	}
	return -1;
}

function previousNonEmpty<B>(blocks: Blocks<B>, from: number): number {
	for (let index = Math.min(from, blocks.length - 1); index >= 0; index--) {
		if (blocks.rows(blocks.at(index)).length > 0) return index;
	}
	return -1;
}

function unitLength<B>(blocks: Blocks<B>, index: number): number {
	const rows = blocks.rows(blocks.at(index)).length;
	return rows === 0 ? 0 : rows + (nextNonEmpty(blocks, index + 1) >= 0 ? 1 : 0);
}

function indexOf<B>(blocks: Blocks<B>, block: B): number {
	for (let index = 0; index < blocks.length; index++) if (blocks.at(index) === block) return index;
	return -1;
}

function positionAt<B>(blocks: Blocks<B>, index: number, offset: number): Position<B> {
	return { block: blocks.at(index), index, offset, source: blocks.source };
}

export function top<B>(blocks: Blocks<B>): Position<B> | undefined {
	const index = nextNonEmpty(blocks, 0);
	return index < 0 ? undefined : positionAt(blocks, index, 0);
}

export function isTop<B>(blocks: Blocks<B>, pos: Position<B>): boolean {
	return pos.offset === 0 && previousNonEmpty(blocks, pos.index - 1) < 0;
}

export function resolve<B>(blocks: Blocks<B>, pos: Position<B>): Position<B> | undefined {
	if (blocks.length === 0) return undefined;
	const index =
		pos.index < blocks.length && blocks.at(pos.index) === pos.block ? pos.index : indexOf(blocks, pos.block);
	if (index >= 0) return positionAt(blocks, index, Math.min(pos.offset, Math.max(0, unitLength(blocks, index) - 1)));
	return pos.source === blocks.source ? positionAt(blocks, Math.min(pos.index, blocks.length - 1), 0) : undefined;
}

export function comparePositions<B>(blocks: Blocks<B>, a: Position<B>, b: Position<B>): number {
	const first = resolve(blocks, a);
	const second = resolve(blocks, b);
	if (first === undefined || second === undefined) throw new Error("comparePositions: a position no longer resolves");
	return first.index - second.index || first.offset - second.offset;
}

function take<B>(
	blocks: Blocks<B>,
	pos: Position<B>,
	count: number,
	positions?: Position<B>[],
	through?: Position<B>,
): string[] {
	const out: string[] = [];
	let offset = pos.offset;
	const lastIndex = through?.index ?? blocks.length - 1;
	for (let index = pos.index; index <= lastIndex && index < blocks.length && out.length < count; index++) {
		const rows = blocks.rows(blocks.at(index));
		const length = index === through?.index ? Math.min(unitLength(blocks, index), through.offset + 1) : unitLength(blocks, index);
		for (let row = offset; row < length && out.length < count; row++) {
			out.push(row < rows.length ? rows[row]! : "");
			positions?.push(positionAt(blocks, index, row));
		}
		offset = 0;
	}
	return out;
}

export function windowWithPositions<B>(
	blocks: Blocks<B>,
	pos: Position<B>,
	height: number,
): { rows: string[]; positions: Position<B>[]; atEnd: boolean } {
	const positions: Position<B>[] = [];
	const rows = take(blocks, pos, height + 1, positions);
	return { rows: rows.slice(0, height), positions: positions.slice(0, height), atEnd: rows.length <= height };
}

export function windowAt<B>(blocks: Blocks<B>, pos: Position<B>, height: number): { rows: string[]; atEnd: boolean } {
	const rows = take(blocks, pos, height + 1);
	return { rows: rows.slice(0, height), atEnd: rows.length <= height };
}

export function rowsBetween<B>(
	blocks: Blocks<B>,
	from: Position<B>,
	to: Position<B>,
): { rows: string[]; positions: Position<B>[] } {
	if (comparePositions(blocks, from, to) > 0) throw new Error("rowsBetween: `from` is after `to`");
	const positions: Position<B>[] = [];
	const rows = take(blocks, resolve(blocks, from)!, Number.POSITIVE_INFINITY, positions, resolve(blocks, to)!);
	return { rows, positions };
}

export function scrolledBack<B>(blocks: Blocks<B>, pos: Position<B> | undefined, height: number): Position<B> | undefined {
	return pos === undefined || windowAt(blocks, pos, height).atEnd ? undefined : pos;
}

export function settle<B>(blocks: Blocks<B>, pos: Position<B>, height: number): Position<B> | undefined {
	const current = resolve(blocks, pos);
	if (current === undefined) return undefined;
	const kept = scrolledBack(blocks, current, height);
	if (kept !== undefined) return kept;
	const tail = positionFromTail(blocks, 0, height);
	return tail === undefined || isTop(blocks, tail) ? undefined : tail;
}

export function positionFromTail<B>(blocks: Blocks<B>, back: number, height: number): Position<B> | undefined {
	let need = back + height;
	for (let index = previousNonEmpty(blocks, blocks.length - 1); index >= 0; index = previousNonEmpty(blocks, index - 1)) {
		const length = unitLength(blocks, index);
		if (need <= length) return positionAt(blocks, index, length - need);
		need -= length;
	}
	return top(blocks);
}

export function moveUp<B>(blocks: Blocks<B>, pos: Position<B>, rows: number): Position<B> {
	let index = pos.index;
	let offset = pos.offset - rows;
	while (offset < 0) {
		const previous = previousNonEmpty(blocks, index - 1);
		if (previous < 0) {
			offset = 0;
			break;
		}
		index = previous;
		offset += unitLength(blocks, index);
	}
	return positionAt(blocks, index, offset);
}

export function moveDown<B>(blocks: Blocks<B>, pos: Position<B>, rows: number, height: number): Position<B> | undefined {
	let index = pos.index;
	let offset = pos.offset + rows;
	while (index < blocks.length) {
		const length = unitLength(blocks, index);
		if (offset < length) break;
		offset -= length;
		index++;
	}
	return index >= blocks.length ? undefined : scrolledBack(blocks, positionAt(blocks, index, offset), height);
}
