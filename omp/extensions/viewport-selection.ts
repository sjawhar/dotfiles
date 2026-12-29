import { type Blocks, type Position, positionFromTail, resolve, rowsBetween, windowWithPositions } from "./viewport-window";

export interface TextOps {
	visibleWidth(text: string): number;
	sliceWithWidth(line: string, startCol: number, length: number, strict: boolean): { text: string; width: number };
	stripTerminalSequences(text: string): string;
	isImageLine(line: string): boolean;
}

export type Unit = "char" | "word" | "line";

const TEXT_SIZED = /\x1b\]66;[^;\x07\x1b]*;([^\x07\x1b]*)(?:\x1b\\|\x07)/g;
const WORD_DELIMITER = /^["'`()[\]{}<>,;|│]$/u;

export function plainText(ops: TextOps, fragment: string): string {
	return ops.stripTerminalSequences(fragment.replace(TEXT_SIZED, "$1"));
}

function* characters(ops: TextOps, line: string): Generator<{ from: number; span: number; text: string }> {
	const lineWidth = ops.visibleWidth(line);
	const sized = new Map<number, number>();
	for (const match of line.matchAll(TEXT_SIZED)) {
		const cells = ops.visibleWidth(match[0]);
		if (cells > 0) sized.set(ops.visibleWidth(line.slice(0, match.index)), cells);
	}
	for (let cursor = 0; cursor < lineWidth; ) {
		const whole = sized.get(cursor);
		let slice = ops.sliceWithWidth(line, cursor, whole ?? 1, true);
		if (slice.width === 0) slice = ops.sliceWithWidth(line, cursor, 2, true);
		const span = Math.max(1, Math.min(whole ?? slice.width, lineWidth - cursor));
		yield { from: cursor, span, text: slice.text };
		cursor += span;
	}
}

export function snapToCell(ops: TextOps, line: string, col: number, expandRight: boolean): number {
	if (!expandRight && col <= 0) return col;
	if (col >= ops.visibleWidth(line) - (expandRight ? 1 : 0)) return col;
	for (const { from, span } of characters(ops, line)) {
		if (col < from + span) return expandRight ? from + span - 1 : from;
	}
	return col;
}

function wordColumns(ops: TextOps, line: string, col: number, width: number): { from: number; to: number } {
	const lineWidth = ops.visibleWidth(line);
	const cells: Array<{ from: number; to: number; kind: "space" | "delimiter" | "word" }> = [];
	for (const { from, span, text } of characters(ops, line)) {
		const plain = plainText(ops, text);
		const kind = !/\S/u.test(plain) ? "space" : WORD_DELIMITER.test(plain) ? "delimiter" : "word";
		cells.push({ from, to: from + span - 1, kind });
	}
	if (lineWidth < width) cells.push({ from: lineWidth, to: width - 1, kind: "space" });
	const hit = cells.findIndex(cell => col >= cell.from && col <= cell.to);
	if (hit < 0) return { from: col, to: col };
	const { kind } = cells[hit]!;
	if (kind === "delimiter") return { from: cells[hit]!.from, to: cells[hit]!.to };
	let first = hit;
	let last = hit;
	while (first > 0 && cells[first - 1]!.kind === kind) first--;
	while (last < cells.length - 1 && cells[last + 1]!.kind === kind) last++;
	return { from: cells[first]!.from, to: cells[last]!.to };
}

export function unitColumns(ops: TextOps, line: string, col: number, unit: Unit, width: number): { from: number; to: number } {
	if (unit === "line") return { from: 0, to: width - 1 };
	if (unit === "word") return wordColumns(ops, line, col, width);
	return { from: snapToCell(ops, line, col, false), to: snapToCell(ops, line, col, true) };
}

export function rowText(ops: TextOps, line: string, from: number, to: number): string {
	const start = snapToCell(ops, line, from, false);
	const end = snapToCell(ops, line, to, true);
	if (end < start) return "";
	return plainText(ops, ops.sliceWithWidth(line, start, end - start + 1, true).text).trimEnd();
}

export function highlightRow(ops: TextOps, line: string, from: number, to: number, width: number): string {
	const start = snapToCell(ops, line, from, false);
	const end = Math.min(width - 1, snapToCell(ops, line, to, true));
	if (end < start) return line;
	const prefix = ops.sliceWithWidth(line, 0, start, true).text;
	const selected = ops.sliceWithWidth(line, start, end - start + 1, true).text;
	const suffix = ops.sliceWithWidth(line, end + 1, Math.max(0, width - end - 1), true).text;
	let unstyled = "";
	let last = 0;
	for (const match of selected.matchAll(TEXT_SIZED)) {
		unstyled += ops.stripTerminalSequences(selected.slice(last, match.index)) + match[0];
		last = match.index + match[0].length;
	}
	unstyled += ops.stripTerminalSequences(selected.slice(last));
	return `${prefix}\x1b[7m${unstyled}\x1b[27m${suffix}`;
}

export function extendSpan<P>(
	anchor: { start: P; end: P },
	head: { start: P; end: P },
	compare: (a: P, b: P) => number,
): { start: P; end: P } {
	if (compare(head.start, anchor.start) >= 0) {
		return { start: anchor.start, end: compare(head.end, anchor.end) >= 0 ? head.end : anchor.end };
	}
	return { start: head.start, end: anchor.end };
}

export interface ClickState {
	at: number;
	row: number;
	col: number;
	count: number;
}

const MULTI_CLICK_MS = 400;

export function nextClick(previous: ClickState | undefined, now: number, row: number, col: number): ClickState {
	const repeat =
		previous !== undefined &&
		now - previous.at <= MULTI_CLICK_MS &&
		previous.row === row &&
		Math.abs(previous.col - col) <= 1;
	return { at: now, row, col, count: repeat ? (previous.count % 3) + 1 : 1 };
}

export function unitFor(count: number): Unit {
	return count === 2 ? "word" : count === 3 ? "line" : "char";
}

export interface UnitSpan<B> {
	pos: Position<B>;
	from: number;
	to: number;
}

export interface Selection<B> {
	anchor: UnitSpan<B>;
	focus: UnitSpan<B>;
	unit: Unit;
	width: number;
	snapshot?: Map<B, readonly string[]>;
}

export interface Frame<B> {
	rows: readonly string[];
	positions: readonly Position<B>[];
	padding: number;
}

export interface Range<B> {
	start: Position<B>;
	startCol: number;
	end: Position<B>;
	endCol: number;
	empty: boolean;
}

export function frameAt<B>(blocks: Blocks<B>, pos: Position<B> | undefined, height: number): Frame<B> {
	const first = pos ?? positionFromTail(blocks, 0, height);
	const { rows, positions } = first === undefined ? { rows: [], positions: [] } : windowWithPositions(blocks, first, height);
	return { rows, positions, padding: Math.max(0, height - rows.length) };
}

export function spanAt<B>(ops: TextOps, frame: Frame<B>, row: number, col: number, unit: Unit, width: number): UnitSpan<B> | undefined {
	if (frame.rows.length === 0) return undefined;
	const line = Math.min(frame.rows.length - 1, Math.max(0, row - frame.padding));
	const { from, to } = unitColumns(ops, frame.rows[line]!, Math.min(Math.max(0, col), width - 1), unit, width);
	return { pos: frame.positions[line]!, from, to };
}

export function pinnedColumn(row: number, col: number, movedVertically: boolean, height: number, width: number): number {
	if (row >= height) return width - 1;
	return movedVertically && row <= 0 ? 0 : col;
}

export function resolveSelection<B>(blocks: Blocks<B>, selection: Selection<B>): Range<B> | undefined {
	const anchor = resolve(blocks, selection.anchor.pos);
	const focus = resolve(blocks, selection.focus.pos);
	if (anchor?.block !== selection.anchor.pos.block || focus?.block !== selection.focus.pos.block) return undefined;
	const compare = (a: { pos: Position<B>; col: number }, b: { pos: Position<B>; col: number }) =>
		a.pos.index - b.pos.index || a.pos.offset - b.pos.offset || a.col - b.col;
	const anchorStart = { pos: anchor, col: selection.anchor.from };
	const focusStart = { pos: focus, col: selection.focus.from };
	const span = extendSpan(
		{ start: anchorStart, end: { pos: anchor, col: selection.anchor.to } },
		{ start: focusStart, end: { pos: focus, col: selection.focus.to } },
		compare,
	);
	return {
		start: span.start.pos,
		startCol: span.start.col,
		end: span.end.pos,
		endCol: span.end.col,
		empty: selection.unit === "char" && compare(focusStart, anchorStart) === 0,
	};
}

export function selectedColumns<B>(range: Range<B>, pos: Position<B>, width: number): { from: number; to: number } | undefined {
	const afterStart = pos.index - range.start.index || pos.offset - range.start.offset;
	const beforeEnd = range.end.index - pos.index || range.end.offset - pos.offset;
	if (afterStart < 0 || beforeEnd < 0) return undefined;
	return { from: afterStart === 0 ? range.startCol : 0, to: beforeEnd === 0 ? range.endCol : width - 1 };
}

export function paintRows<B>(ops: TextOps, frame: Frame<B>, range: Range<B>, width: number): readonly string[] {
	if (range.empty) return frame.rows;
	return frame.rows.map((row, i) => {
		const columns = selectedColumns(range, frame.positions[i]!, width);
		return columns === undefined || ops.isImageLine(row) ? row : highlightRow(ops, row, columns.from, columns.to, width);
	});
}

export function copyText<B>(ops: TextOps, blocks: Blocks<B>, range: Range<B>, width: number): { text: string; lines: number } {
	const { rows, positions } = rowsBetween(blocks, range.start, range.end);
	const text = rows
		.map((row, i) => {
			if (ops.isImageLine(row)) return "";
			const { from, to } = selectedColumns(range, positions[i]!, width)!;
			return rowText(ops, row, from, to);
		})
		.join("\n");
	return { text, lines: rows.length };
}

export function snapshotRows<B>(blocks: Blocks<B>, range: Range<B>): Map<B, readonly string[]> {
	const snapshot = new Map<B, readonly string[]>();
	for (let index = range.start.index; index <= range.end.index; index++) {
		const block = blocks.at(index);
		snapshot.set(block, blocks.rows(block).slice());
	}
	return snapshot;
}

export function snapshotChanged<B>(frame: Frame<B>, snapshot: Map<B, readonly string[]>): boolean {
	return frame.rows.some((row, i) => {
		const { block, offset } = frame.positions[i]!;
		const rows = snapshot.get(block);
		return rows !== undefined && row !== (offset < rows.length ? rows[offset] : "");
	});
}
