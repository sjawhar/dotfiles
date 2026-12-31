import type { ExtensionAPI, ExtensionContext } from "@oh-my-pi/pi-coding-agent";
import {
	BRACKETED_PASTE_START,
	type Component,
	extractPrintableText,
	type KeyId,
	matchesKey,
	type OverlayOptions,
	parseSgrMouse,
	type SgrMouseEvent,
	sliceWithWidth,
	stripTerminalSequences,
	TERMINAL,
	type TUI,
	truncateToWidth,
	visibleWidth,
	writeThroughActiveTerminal,
} from "@oh-my-pi/pi-tui";
import {
	type ClickState,
	copyText,
	type Frame,
	frameAt,
	nextClick,
	paintRows,
	pinnedColumn,
	resolveSelection,
	type Selection,
	snapshotChanged,
	snapshotRows,
	spanAt,
	type TextOps,
	unitFor,
} from "./viewport-selection";
import {
	type Blocks,
	isTop,
	moveDown,
	moveUp,
	type Position,
	positionFromTail,
	resolve,
	scrolledBack,
	settle,
	top,
	trimBlankEdges,
} from "./viewport-window";

const WHEEL_ROWS = 3;
const TOGGLE_KEY = "ctrl+alt+f";
const EDGE_SCROLL_MS = 50;
const NOTICE_MS = 2000;
const BUTTON_BITS = 3 | 64 | 128;
const MODIFIER_BITS = 4 | 8 | 16;

const textOps: TextOps = {
	visibleWidth,
	sliceWithWidth,
	stripTerminalSequences,
	isImageLine: line => TERMINAL.isImageLine(line),
};

interface TranscriptView extends Component {
	children: Component[];
	renderTail(width: number, maxRows: number): readonly string[];
}

interface AllocationTarget {
	setTranscriptAllocation?(rows: number, frame: { tick: number; now: number }): void;
}

interface EditorView extends Component {
	focused: boolean;
	handleInput(data: string): void;
	setUseTerminalCursor?(useTerminalCursor: boolean): void;
}

function isTranscript(component: Component): component is TranscriptView {
	const candidate = component as Partial<Record<"renderTail" | "peekReplayBatch" | "children", unknown>>;
	return (
		typeof candidate.renderTail === "function" &&
		typeof candidate.peekReplayBatch === "function" &&
		Array.isArray(candidate.children)
	);
}

function findEditor(component: Component): EditorView | undefined {
	const candidate = component as Partial<EditorView & { getText: unknown; children: Component[] }>;
	if (typeof candidate.getText === "function" && typeof candidate.handleInput === "function" && "focused" in candidate) {
		return candidate as EditorView;
	}
	for (const child of candidate.children ?? []) {
		const editor = findEditor(child);
		if (editor) return editor;
	}
	return undefined;
}

const CLEARING_KEYS: KeyId[] = [
	"enter",
	"shift+enter",
	"ctrl+enter",
	"alt+enter",
	"ctrl+q",
	"backspace",
	"shift+backspace",
	"ctrl+backspace",
	"alt+backspace",
	"delete",
	"shift+delete",
	"ctrl+delete",
	"alt+delete",
	"tab",
	"shift+tab",
];

function clearsSelection(data: string): boolean {
	return (
		data.startsWith(BRACKETED_PASTE_START) ||
		extractPrintableText(data) !== undefined ||
		CLEARING_KEYS.some(key => matchesKey(data, key))
	);
}

let active: { close(): void; closed: Promise<void> } | undefined;

function open(ctx: ExtensionContext): void {
	if (active || ctx.mode !== "tui" || !ctx.hasUI) return;
	const unsubscribers: Array<() => void> = [];
	let finish: (() => void) | undefined;
	let closeRequested = false;
	let focusEditor: (() => void) | undefined;
	const closed = ctx.ui.custom<void>(
		(tui: TUI, theme, _keybindings, done) => {
			finish = () => done();
			if (closeRequested) queueMicrotask(finish);
			let pos: Position<Component> | undefined;
			let width = tui.terminal.columns;
			let height = 1;
			const blocksOf = (transcript: TranscriptView, renderWidth: number): Blocks<Component> => {
				const rendered = new Map<Component, readonly string[]>();
				const frame = { tick: 0, now: Date.now() };
				return {
					get length() {
						return transcript.children.length;
					},
					at: index => transcript.children[index]!,
					rows: block => {
						let rows = rendered.get(block);
						if (rows === undefined) {
							(block as Component & AllocationTarget).setTranscriptAllocation?.(Number.MAX_SAFE_INTEGER, frame);
							rows = trimBlankEdges(block.render(renderWidth));
							rendered.set(block, rows);
						}
						return rows;
					},
					get source() {
						return transcript.children;
					},
				};
			};
			let cursorEditor: EditorView | undefined;

			const locate = () => {
				const index = tui.children.findIndex(isTranscript);
				if (index < 0) return undefined;
				const transcript = tui.children[index] as TranscriptView;
				const editor = tui.children
					.slice(index + 1)
					.map(findEditor)
					.find(editor => editor !== undefined);
				return { index, transcript, editor };
			};

			const scrollBy = (delta: number) => {
				const found = locate();
				if (!found) return;
				const blocks = blocksOf(found.transcript, width);
				const current = pos === undefined ? undefined : resolve(blocks, pos);
				if (delta < 0) {
					const moved = current === undefined ? positionFromTail(blocks, -delta, height) : moveUp(blocks, current, -delta);
					pos = scrolledBack(blocks, moved, height);
				} else {
					pos = current === undefined ? undefined : moveDown(blocks, current, delta, height);
				}
				tui.requestRender();
			};
			const jumpTop = () => {
				const found = locate();
				if (!found) return;
				const blocks = blocksOf(found.transcript, width);
				pos = scrolledBack(blocks, top(blocks), height);
				tui.requestRender();
			};
			const jumpTail = () => {
				pos = undefined;
				tui.requestRender();
			};

			let selection: Selection<Component> | undefined;
			let drag:
				| { pressRow: number; movedVertically: boolean; pointer: { row: number; col: number }; timer?: Timer }
				| undefined;
			let clicks: ClickState | undefined;
			let drawn: Frame<Component> | undefined;
			let notice: { text: string; timer: Timer } | undefined;

			const stopEdge = () => {
				clearInterval(drag?.timer);
				if (drag) drag.timer = undefined;
			};
			const clearSelection = () => {
				stopEdge();
				selection = undefined;
				drag = undefined;
			};
			unsubscribers.push(() => {
				stopEdge();
				clearTimeout(notice?.timer);
			});
			const follow = () => {
				if (selection === undefined || drag === undefined || drawn === undefined) return;
				const { row, col } = drag.pointer;
				const column = pinnedColumn(row, col, drag.movedVertically, height, width);
				selection.focus = spanAt(textOps, drawn, row, column, selection.unit, width) ?? selection.focus;
			};
			const edgeTick = () => {
				const found = locate();
				if (tui.overlayStack.at(-1)?.component !== view || drag === undefined || !found) {
					stopEdge();
					return;
				}
				const up = drag.pointer.row <= 0;
				const blocks = blocksOf(found.transcript, width);
				if (up) {
					const current = pos === undefined ? positionFromTail(blocks, 0, height) : resolve(blocks, pos);
					if (current === undefined || isTop(blocks, current)) return;
				} else if (pos === undefined) return;
				scrollBy(up ? -WHEEL_ROWS : WHEEL_ROWS);
				drawn = frameAt(blocks, pos, height);
				follow();
			};
			const endDrag = (copy: boolean) => {
				stopEdge();
				drag = undefined;
				const found = locate();
				if (selection === undefined || !found) return;
				tui.requestRender();
				const blocks = blocksOf(found.transcript, width);
				const range = resolveSelection(blocks, selection);
				if (range === undefined || range.empty) {
					selection = undefined;
					return;
				}
				selection.snapshot = snapshotRows(blocks, range);
				if (!copy) return;
				const { text, lines } = copyText(textOps, blocks, range, width);
				if (text.length === 0) return;
				const written = writeThroughActiveTerminal(`\x1b]52;c;${Buffer.from(text).toString("base64")}\x07`);
				clearTimeout(notice?.timer);
				notice = {
					text: written ? `copied ${lines} line${lines === 1 ? "" : "s"}` : "copy failed: no active terminal",
					timer: setTimeout(() => {
						notice = undefined;
						tui.requestRender();
					}, NOTICE_MS),
				};
			};
			const onMouse = (mouse: SgrMouseEvent) => {
				if (!mouse.release && !mouse.motion) {
					if ((mouse.button & (BUTTON_BITS | MODIFIER_BITS)) !== 0) return;
					if (mouse.row >= height) {
						if (selection !== undefined) {
							clearSelection();
							tui.requestRender();
						}
						return;
					}
					const found = locate();
					if (!found) return;
					stopEdge();
					drawn ??= frameAt(blocksOf(found.transcript, width), pos, height);
					clicks = nextClick(clicks, performance.now(), mouse.row, mouse.col);
					const unit = unitFor(clicks.count);
					const anchor = spanAt(textOps, drawn, mouse.row, mouse.col, unit, width);
					selection = anchor && { anchor, focus: anchor, unit, width };
					drag = anchor && { pressRow: mouse.row, movedVertically: false, pointer: { row: mouse.row, col: mouse.col } };
					tui.requestRender();
					return;
				}
				if (drag === undefined) return;
				const button = mouse.button & BUTTON_BITS;
				if (mouse.release) {
					if (button === 0) endDrag(true);
					return;
				}
				if (button === 3) {
					endDrag(false);
					return;
				}
				if (button !== 0) return;
				drag.pointer = { row: mouse.row, col: mouse.col };
				if (mouse.row !== drag.pressRow) drag.movedVertically = true;
				follow();
				if (drag.movedVertically && (mouse.row <= 0 || mouse.row >= height)) {
					drag.timer ??= setInterval(edgeTick, EDGE_SCROLL_MS);
				} else {
					stopEdge();
				}
				tui.requestRender();
			};

			const view: Component & { ownsOverlayFocusTarget(component: Component): boolean } = {
				render(renderWidth: number): readonly string[] {
					width = renderWidth;
					const rows = tui.terminal.rows;
					const found = locate();
					if (!found) {
						queueMicrotask(() => done());
						return [theme.fg("warning", "viewport: transcript not found in this omp build; closing")];
					}
					found.editor?.setUseTerminalCursor?.(false);
					cursorEditor = found.editor;
					const chrome = tui.children.slice(found.index + 1).flatMap(child => child.render(renderWidth));
					height = Math.max(1, rows - chrome.length - 1);
					if (selection !== undefined && selection.width !== renderWidth) clearSelection();
					const blocks = blocksOf(found.transcript, renderWidth);
					let where: string | undefined;
					if (pos !== undefined) {
						pos = settle(blocks, pos, height);
						if (pos !== undefined) {
							where = isTop(blocks, pos)
								? "top of the transcript"
								: `block ${(pos.index + 1).toLocaleString("en-US")} of ${blocks.length.toLocaleString("en-US")}`;
						}
					}
					drawn = pos === undefined && selection === undefined ? undefined : frameAt(blocks, pos, height);
					let window = drawn?.rows ?? found.transcript.renderTail(renderWidth, height);
					if (drawn !== undefined && selection !== undefined) {
						const range = resolveSelection(blocks, selection);
						if (range === undefined || (selection.snapshot !== undefined && snapshotChanged(drawn, selection.snapshot))) {
							clearSelection();
						} else {
							window = paintRows(textOps, drawn, range, renderWidth);
						}
					}
					const status =
						notice !== undefined
							? theme.fg("accent", `── ${notice.text}`)
							: where !== undefined
								? theme.fg("accent", `── ↑ ${where} · Ctrl+End or PgDn to the live tail`)
								: theme.fg("dim", "── viewport · PgUp/PgDn scroll · Ctrl+Home top · Ctrl+Alt+F exit");
					const padding = Array.from({ length: Math.max(0, height - window.length) }, () => "");
					return [...padding, ...window, truncateToWidth(status, renderWidth), ...chrome];
				},
				handleInput(data: string): void {
					const editor = locate()?.editor;
					if (!editor) return;
					tui.setFocus(editor);
					editor.handleInput(data);
				},
				invalidate(): void {},
				ownsOverlayFocusTarget: () => true,
			};

			unsubscribers.push(
				tui.addInputListener(data => {
					if (tui.overlayStack.at(-1)?.component !== view) return undefined;
					if (matchesKey(data, TOGGLE_KEY)) {
						done();
						return { consume: true };
					}
					const mouse = data.startsWith("\x1b[<") ? parseSgrMouse(data) : null;
					if (mouse) {
						if (mouse.wheel === null) onMouse(mouse);
						else scrollBy(mouse.wheel * WHEEL_ROWS);
						return { consume: true };
					}
					if (selection !== undefined && clearsSelection(data)) {
						clearSelection();
						tui.requestRender();
					}
					const editor = locate()?.editor;
					if (!editor?.focused) return undefined;
					const page = Math.max(1, height - 2);
					if (matchesKey(data, "pageUp")) scrollBy(-page);
					else if (matchesKey(data, "pageDown")) scrollBy(page);
					else if (matchesKey(data, "ctrl+home")) jumpTop();
					else if (matchesKey(data, "ctrl+end")) jumpTail();
					else return undefined;
					return { consume: true };
				}),
			);
			unsubscribers.push(() => cursorEditor?.setUseTerminalCursor?.(tui.getShowHardwareCursor()));

			const lifted = new Map<OverlayOptions, OverlayOptions | undefined>();
			const originalShowOverlay = tui.showOverlay;
			const showOverlay: TUI["showOverlay"] = (component, options) => {
				if (options?.fullscreen === true) return originalShowOverlay.call(tui, component, options);
				const fullscreenOptions: OverlayOptions = {
					...options,
					fullscreen: true,
					mouseTracking: options?.mouseTracking ?? false,
				};
				lifted.set(fullscreenOptions, options);
				return originalShowOverlay.call(tui, component, fullscreenOptions);
			};
			tui.showOverlay = showOverlay;
			unsubscribers.push(() => {
				if (tui.showOverlay === showOverlay) tui.showOverlay = originalShowOverlay;
				for (const entry of tui.overlayStack) {
					if (entry.options && lifted.has(entry.options)) entry.options = lifted.get(entry.options);
				}
				tui.requestRender();
			});
			const originalHasOverlay = tui.hasOverlay;
			const hasOverlay: TUI["hasOverlay"] = () =>
				tui.overlayStack.some(
					entry =>
						entry.component !== view &&
						!entry.hidden &&
						(entry.options?.visible?.(tui.terminal.columns, tui.terminal.rows) ?? true),
				);
			tui.hasOverlay = hasOverlay;
			unsubscribers.push(() => {
				if (tui.hasOverlay === hasOverlay) tui.hasOverlay = originalHasOverlay;
			});
			focusEditor = () => {
				const editor = locate()?.editor;
				if (editor) tui.setFocus(editor);
			};
			return view;
		},
		{
			overlay: true,
			overlayOptions: { fullscreen: true, anchor: "top-left", width: "100%", maxHeight: "100%", margin: 0 },
			onHandle: () => focusEditor?.(),
		},
	);
	active = {
		close: () => {
			closeRequested = true;
			finish?.();
		},
		closed: closed.then(
			() => undefined,
			() => undefined,
		),
	};
	void active.closed.finally(() => {
		for (const unsubscribe of unsubscribers) unsubscribe();
		active = undefined;
	});
}

function toggle(ctx: ExtensionContext): void {
	if (active) active.close();
	else open(ctx);
}

export default function viewport(pi: ExtensionAPI): void {
	pi.registerCommand("viewport", {
		description: "Toggle the transcript viewport (alternate screen, composer pinned)",
		handler: async (_args, ctx) => toggle(ctx),
	});
	pi.registerShortcut(TOGGLE_KEY, {
		description: "Toggle the transcript viewport",
		handler: ctx => toggle(ctx),
	});
	pi.on("session_start", async (_event, ctx) => {
		if (process.env.OMP_VIEWPORT !== "0") open(ctx);
	});
}
