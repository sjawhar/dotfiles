import type { TextOps } from "../viewport-selection";
import { random } from "./transcript-fixtures";

const GRAPHEMES = new Intl.Segmenter(undefined, { granularity: "grapheme" });
const ESC = "\x1b";
const TEXT_SIZED = /^\x1b\]66;([^;]*);([\s\S]*)(?:\x1b\\|\x07)$/;

function plainWidth(text: string): number {
	let width = 0;
	for (const { segment } of GRAPHEMES.segment(text)) width += Bun.stringWidth(segment);
	return width;
}

function textSized(sequence: string): { payload: string; scale: number; width: number } | undefined {
	const match = TEXT_SIZED.exec(sequence);
	if (!match) return undefined;
	let scale = 1;
	let explicit: number | undefined;
	for (const part of match[1]!.split(":")) {
		const [key, value] = part.split("=");
		const parsed = Number(value);
		if (key === "s" && Number.isInteger(parsed) && parsed >= 1 && parsed <= 7) scale = parsed;
		if (key === "w" && Number.isInteger(parsed) && parsed > 0) explicit = parsed;
	}
	const payload = match[2]!;
	return { payload, scale, width: scale * (explicit ?? plainWidth(payload)) };
}

function escapeLength(line: string, i: number): number | undefined {
	const next = line.charCodeAt(i + 1);
	if (Number.isNaN(next)) return undefined;
	const scan = (from: number, done: (code: number, at: number) => number | undefined): number | undefined => {
		for (let at = from; at < line.length; at++) {
			const end = done(line.charCodeAt(at), at);
			if (end !== undefined) return end - i;
		}
		return undefined;
	};
	const stringEnd = (code: number, at: number) =>
		code === 0x07 ? at + 1 : code === 0x1b && line.charCodeAt(at + 1) === 0x5c ? at + 2 : undefined;
	if (next === 0x5b) return scan(i + 2, (code, at) => (code >= 0x40 && code <= 0x7e ? at + 1 : undefined));
	if (next === 0x5d || next === 0x50 || next === 0x58 || next === 0x5e || next === 0x5f) return scan(i + 2, stringEnd);
	if (next >= 0x20 && next <= 0x2f) return scan(i + 2, (code, at) => (code >= 0x30 && code <= 0x7e ? at + 1 : undefined));
	if (next >= 0x40 && next <= 0x7e) return 2;
	return undefined;
}

type Token =
	| { kind: "lone" }
	| { kind: "escape"; text: string; sized?: { payload: string; scale: number; width: number } }
	| { kind: "grapheme"; text: string; width: number };

const tokenCache = new Map<string, Token[]>();

function tokens(line: string): Token[] {
	let cached = tokenCache.get(line);
	if (cached) return cached;
	cached = [];
	let i = 0;
	while (i < line.length) {
		if (line[i] === ESC) {
			const length = escapeLength(line, i);
			if (length === undefined) {
				cached.push({ kind: "lone" });
				i++;
			} else {
				const text = line.slice(i, i + length);
				cached.push({ kind: "escape", text, sized: textSized(text) });
				i += length;
			}
			continue;
		}
		let end = i;
		while (end < line.length && line[end] !== ESC) end++;
		for (const { segment } of GRAPHEMES.segment(line.slice(i, end))) {
			cached.push({ kind: "grapheme", text: segment, width: Bun.stringWidth(segment) });
		}
		i = end;
	}
	if (tokenCache.size > 4096) tokenCache.clear();
	tokenCache.set(line, cached);
	return cached;
}

export function standInSlice(line: string, startCol: number, length: number, strict: boolean): { text: string; width: number } {
	if (length === 0) return { text: "", width: 0 };
	const endCol = startCol + length;
	const all = tokens(line);
	let text = "";
	let width = 0;
	let col = 0;
	let pending = "";
	let t = 0;
	const emit = (fragment: string, cells: number) => {
		text += pending + fragment;
		pending = "";
		width += cells;
	};
	while (t < all.length && col < endCol) {
		const token = all[t]!;
		if (token.kind === "lone") {
			if (col >= startCol) text += ESC;
			t++;
			continue;
		}
		if (token.kind === "escape") {
			t++;
			const sized = token.sized;
			if (sized === undefined) {
				if (col >= startCol) text += token.text;
				else pending += token.text;
				continue;
			}
			const spanEnd = col + sized.width;
			if (col >= startCol && spanEnd <= endCol) emit(token.text, sized.width);
			else if (col < endCol && spanEnd > startCol) {
				const cutStart = Math.max(0, startCol - col);
				const cutEnd = Math.min(spanEnd, endCol) - col;
				const from = strict ? Math.ceil(cutStart / sized.scale) : Math.floor(cutStart / sized.scale);
				const to = strict ? Math.floor(cutEnd / sized.scale) : Math.ceil(cutEnd / sized.scale);
				let payloadCol = 0;
				for (const { segment } of GRAPHEMES.segment(sized.payload)) {
					if (payloadCol >= to) break;
					const cells = Bun.stringWidth(segment);
					if (payloadCol >= from && (!strict || payloadCol + cells <= to)) emit(segment, cells);
					payloadCol += cells;
				}
			}
			col = spanEnd;
			continue;
		}
		for (; t < all.length; t++) {
			const grapheme = all[t]!;
			if (grapheme.kind !== "grapheme") break;
			if (col >= endCol) continue;
			if (col >= startCol && (!strict || col + grapheme.width <= endCol)) emit(grapheme.text, grapheme.width);
			col += grapheme.width;
		}
	}
	for (; t < all.length; t++) {
		const token = all[t]!;
		if (token.kind !== "escape") break;
		if (token.sized === undefined) text += token.text;
	}
	return { text, width };
}

export const standInOps: TextOps = {
	visibleWidth: text => {
		let width = 0;
		for (const token of tokens(text)) {
			if (token.kind === "grapheme") width += token.width;
			else if (token.kind === "escape" && token.sized) width += token.sized.width;
		}
		return width;
	},
	sliceWithWidth: standInSlice,
	stripTerminalSequences: text => Bun.stripANSI(text),
	isImageLine: line => {
		const head = line.slice(0, 512);
		return head.includes("\x1b_G") || head.includes("\u{10eeee}");
	},
};

const WORDS = ["alpha", "b", "src/file.ts:12", "x=1", "(call)", "│", ",", "漢字", "漢", "wide漢b", "  ", " "];
const STYLES = ["\x1b[31m", "\x1b[1;32m", "\x1b[38;5;208m", "\x1b[4m", "\x1b[2m"];
const RESETS = ["\x1b[0m", "\x1b[39m", "\x1b[22m"];
const LINKS: Array<[string, string]> = [
	["\x1b]8;;https://x.io/a?b=1\x1b\\", "\x1b]8;;\x1b\\"],
	["\x1b]8;;https://x.io/c\x07", "\x1b]8;;\x07"],
];

export function generatedRows(seed: number, count: number, width: number): string[] {
	const next = random(seed);
	const pick = <T>(list: readonly T[]): T => list[Math.floor(next() * list.length)]!;
	return Array.from({ length: count }, () => {
		if (next() < 0.1) return "";
		let row = "";
		let used = 0;
		for (;;) {
			const word = pick(WORDS);
			const cells = Bun.stringWidth(word);
			if (used + cells > width) break;
			const style = next();
			if (style < 0.25) row += `${pick(STYLES)}${word}${pick(RESETS)}`;
			else if (style < 0.4) {
				const [open, close] = pick(LINKS);
				row += `${open}${word}${close}`;
			} else if (style < 0.5) row += `${pick(STYLES)}${word}`;
			else row += word;
			used += cells;
			if (next() < 0.08) break;
		}
		return next() < 0.3 ? `${row}\x1b[0m` : row;
	});
}

export function referenceText(row: string, from: number, to: number): string {
	const cells: Array<{ start: number; end: number; text: string }> = [];
	let col = 0;
	for (const { segment } of GRAPHEMES.segment(Bun.stripANSI(row))) {
		const width = Bun.stringWidth(segment);
		cells.push({ start: col, end: col + width, text: segment });
		col += width;
	}
	let start = from;
	let end = to;
	for (const cell of cells) {
		if (cell.start < from && from < cell.end) start = cell.start;
		if (cell.start <= to && to < cell.end) end = cell.end - 1;
	}
	return cells
		.filter(cell => cell.start >= start && cell.end - 1 <= end)
		.map(cell => cell.text)
		.join("")
		.trimEnd();
}
