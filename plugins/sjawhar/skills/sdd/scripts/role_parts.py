#!/usr/bin/env -S uv run --quiet --script
# /// script
# requires-python = ">=3.12"
# dependencies = ["markdown-it-py==4.4.0", "mdurl==0.1.2"]
# ///
"""Reads Legion's role parts as CommonMark for brief-parts.sh.

The modes approve, cut and pod read one part on stdin and write its text for the brief on stdout:

- approve: keeps the line variants that Legion's markers name for approve reviews and
  for a task given by command, without their markers, and drops the other variants.
- cut: the role text above its "Working with Legion" heading, then approve.
- pod: the three sections of pod.md that every brief gives, read after Legion applies the markers to all of
  pod.md. approve checks only the lines of the three sections.

The mode join reads the files it is given, the parts of the brief in order, and writes the
brief: the parts with a blank line between them.

When this script cannot say what the brief needs, it writes the reason to stderr,
nothing to stdout, and exits 3.
"""

import re
import sys
from collections import Counter
from collections.abc import Iterator
from html.parser import HTMLParser
from pathlib import Path
from typing import Literal, override

from markdown_it import MarkdownIt
from markdown_it.renderer import RendererHTML
from markdown_it.token import Token

type Label = Literal["Comments and guides", "GitHub App budget", "CI reads"]
type Shape = tuple[str, str, int, str, str, list[tuple[str, str | int | float]], str]

STOP = 3


class CommonMark(MarkdownIt):
    """markdown-it's commonmark preset without two limits that CommonMark does not have.

    markdown-it reads no link whose destination starts with javascript:, vbscript:, file: or data:, and it
    stops reading blocks and inline elements at maxNesting (20 in the preset): deeper blocks read as nothing
    and deeper inline elements as plain text. The checks here compare what the parser reads, so they could not
    see a difference there. This script renders nothing for anyone to open. With this maxNesting, deep nesting
    meets Python's recursion limit first, and main() stops on the RecursionError.
    """

    def __init__(self) -> None:
        super().__init__("commonmark", {"maxNesting": 1_000_000})

    @override
    def validateLink(self, url: str) -> bool:
        return True


MD = CommonMark()
HTML = RendererHTML()
MARKERS = (("review_on_github", "approve", "comment"), ("task_by_command", "yes", "no"))
CUT = "Working with Legion"
LABELS: tuple[Label, ...] = ("Comments and guides", "GitHub App budget", "CI reads")
POD_HEADING = "## From the pod role prompt"
POD_TEXT = (
    "These sections are not Legion-only steps: follow them. Where the role text tells you to give a worker"
    + " the shared **Comments and guides** rule, give it that section. The CI instructions name the"
    + " **GitHub App budget** section, and the **CI reads** section says to give it and **CI reads** to each"
    + " brief that can read GitHub: give both with the CI instructions in each brief you write that can read GitHub."
)


class Stop(Exception):
    """A part whose text for the brief this script cannot say."""

    def __init__(self, *reasons: str) -> None:
        super().__init__(*reasons)
        self.reasons: tuple[str, ...] = reasons


class Html(HTMLParser):
    """The text of rendered inline HTML, and the text of a strong element that opens it, perhaps inside em elements."""

    def __init__(self, html: str) -> None:
        super().__init__(convert_charrefs=True)
        self.text: str = ""
        self.lead: str = ""
        # start: no text and no element but em yet; strong: inside the first strong element;
        # closed: that element has ended; other: the HTML opens with something else.
        self.state: Literal["start", "strong", "closed", "other"] = "start"
        self.depth: int = 0
        self.feed(html)
        self.close()

    @override
    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self.state == "strong":
            self.depth += tag == "strong"
        elif not (self.state == "start" and tag == "em"):
            self.node(tag == "strong")

    @override
    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        # HTML ignores the slash of <strong/>: the element stays open.
        self.handle_starttag(tag, attrs)

    @override
    def handle_endtag(self, tag: str) -> None:
        if self.state == "strong" and tag == "strong":
            if self.depth:
                self.depth -= 1
            else:
                self.state = "closed"

    @override
    def handle_data(self, data: str) -> None:
        self.text += data
        if self.state == "strong":
            self.lead += data
        elif self.state == "start" and collapse(data):
            self.state = "other"

    @override
    def handle_comment(self, data: str) -> None:
        self.node(False)

    @override
    def handle_decl(self, decl: str) -> None:
        self.node(False)

    @override
    def handle_pi(self, data: str) -> None:
        self.node(False)

    @override
    def unknown_decl(self, data: str) -> None:
        self.node(False)

    def node(self, strong: bool) -> None:
        if self.state == "start":
            self.state = "strong" if strong else "other"


def collapse(text: str) -> str:
    """Text with each run of HTML white space as one space, as a browser shows it."""
    return re.sub(r"[ \t\n\r\f]+", " ", text).strip(" ")


def lines_of(text: str) -> list[str]:
    """The lines of a part, split where CommonMark ends a line: at a line feed, a carriage return, or both."""
    lines: list[str] = re.split(r"\r\n|\r|\n", text)
    if lines[-1] == "":
        _ = lines.pop()
    return lines


def document(lines: list[str]) -> str:
    return "".join(line + "\n" for line in lines)


def blank(line: str) -> bool:
    return not re.search(r"[^ \t\n\r\f\v]", line)


def render(token: Token) -> str:
    return HTML.renderInline(token.children or [], MD.options, {})


def shape(tokens: list[Token]) -> list[Shape]:
    """What the tokens render, apart from their source lines and whether their list is tight."""
    base = tokens[0].level if tokens else 0
    return [
        (t.type, t.tag, t.level - base, t.markup, t.info, sorted(t.attrs.items()), render(t) if t.type == "inline" else t.content)
        for t in tokens
    ]


def comments(tokens: list[Token]) -> Iterator[str]:
    """The HTML comments that CommonMark reads in the tokens and their children, such as an image's alt text."""
    for token in tokens:
        if token.type == "html_inline" and token.content.startswith("<!--"):
            yield token.content
        elif token.type == "html_block":
            yield from (match.group() for match in re.finditer(r"<!--.*?-->", token.content, re.DOTALL))
        yield from comments(token.children or [])


def keep(line: str) -> str | None:
    """Legion's marker rule (keepLines in prompts.go) for one line: the line without a kept marker, or None."""
    for name, kept, dropped in MARKERS:
        if line.endswith(f" <!-- {name}: {kept} -->"):
            return line.removesuffix(f" <!-- {name}: {kept} -->")
        if line.endswith(f" <!-- {name}: {dropped} -->"):
            return None
    return line


def approve(text: str) -> str:
    """Legion's marker rule on the part's CommonMark lines, when every comment in the part is a marker that it applies."""
    lines = lines_of(text)
    problems: list[str] = []
    for line in lines:
        if line.count("<!--") > 1:
            problems.append(f"a line holds more than one <!--: {line}")
            continue
        problems += [
            f"a {name} marker names neither {kept} nor {dropped} at the end of its line: {line}"
            for name, kept, dropped in MARKERS
            if f"<!-- {name}:" in line and keep(line) == line
        ]
    if problems:
        raise Stop(*problems)
    out = document([kept for line in lines if (kept := keep(line)) is not None])
    if "<!--" in out:
        raise Stop("the brief still holds <!--")
    markers = Counter(line[line.index("<!--") :] for line in lines if keep(line) != line)
    if markers != Counter(comments(MD.parse(document(lines)))):
        raise Stop("a marker at the end of a line is not an HTML comment as CommonMark reads it, for example in a code block")
    return out


def cut_heads(tokens: list[Token]) -> list[int]:
    """The top-level level-2 headings whose text is the cut's."""
    return [
        i
        for i, t in enumerate(tokens)
        if t.type == "heading_open" and t.tag == "h2" and t.level == 0 and collapse(Html(render(tokens[i + 1])).text) == CUT
    ]


def cut(text: str) -> str:
    lines = lines_of(text)
    tokens = MD.parse(document(lines))
    heads = [i for i in cut_heads(tokens) if keep(lines[span(tokens[i])[0]]) is not None]
    if len(heads) != 1:
        raise Stop(f'the role file holds {len(heads)} "## {CUT}" headings that the markers keep, not 1')
    start = span(tokens[heads[0]])[0]
    if all(blank(line) for line in lines[:start]):
        raise Stop(f'the role file holds no text above "## {CUT}"')
    above = approve(document(lines[:start]))
    together = MD.parse(above + document(lines[start:]))
    again = cut_heads(together)
    if not again or shape(MD.parse(above)) != shape(together[: again[0]]):
        raise Stop(f'the text above "## {CUT}" reads differently without the text below it')
    return above


def span(token: Token) -> tuple[int, int]:
    """The source lines of a block token: the first, and the one after the last."""
    start, after = token.require_map()
    return start, after


def label_of(tokens: list[Token], i: int) -> Label | None:
    """The label of the list item that opens at tokens[i]: its first block is a paragraph that opens with a strong element whose text is the label and its period."""
    if tokens[i + 1].type != "paragraph_open":
        return None
    html = Html(render(tokens[i + 2]))
    if html.state != "closed":
        return None
    return next((label for label in LABELS if collapse(html.lead) == label + "."), None)


def top_items(tokens: list[Token]) -> Iterator[tuple[int, int, int | None]]:
    """Each top-level list item: its opening and closing token, and the number CommonMark shows for it (None in a bullet list)."""
    number: int | None = None
    for i, token in enumerate(tokens):
        if token.level == 0 and token.type in ("bullet_list_open", "ordered_list_open"):
            number = int(token.attrs.get("start", 1)) if token.type == "ordered_list_open" else None
        elif token.level == 1 and token.type == "list_item_open":
            yield i, next(j for j in range(i + 1, len(tokens)) if tokens[j].type == "list_item_close" and tokens[j].level == 1), number
            number = None if number is None else number + 1


def pod(text: str) -> str:
    source = lines_of(text)
    kept = [(n, line) for n, raw in enumerate(source) if (line := keep(raw)) is not None]
    lines = [line for _, line in kept]
    tokens = MD.parse(document(lines))
    sections = [(label, i, close, number) for i, close, number in top_items(tokens) if (label := label_of(tokens, i)) is not None]
    count = Counter(label for label, _, _, _ in sections)
    if any(count[label] != 1 for label in LABELS):
        held = ", ".join(f'{count[label]} "{label}"' for label in LABELS[:-1]) + f' and {count[LABELS[-1]]} "{LABELS[-1]}"'
        raise Stop(f"the pod role file holds {held} sections, not 1 of each")
    items: list[str] = []
    for _, i, _, _ in sections:
        start, after = span(tokens[i])
        while blank(lines[after - 1]):
            after -= 1
        # Legion applies the markers to all of pod.md, and only the sections reach the brief: the rest of the
        # file may hold any comment. approve() checks the section's own lines, the dropped ones among them too.
        items.append(approve(document(source[kept[start][0] : kept[after - 1][0] + 1])))
    out = f"{POD_HEADING}\n\n{POD_TEXT}\n\n" + "".join(items)
    again = MD.parse(out)
    if [(number, shape(again[i : close + 1])) for i, close, number in top_items(again)] != [
        (number, shape(tokens[i : close + 1])) for _, i, close, number in sections
    ]:
        raise Stop(
            "the three sections read differently when put together, for example an item that becomes part of the item above it"
            + " or shows another number"
        )
    return out


def join(parts: list[str]) -> str:
    """The parts with a blank line between them, when each part reads in the brief as it reads alone."""
    texts = [part.rstrip("\n") for part in parts]
    out = "\n\n".join(texts) + "\n"
    if shape(MD.parse(out)) != shape([token for text in texts for token in MD.parse(text + "\n")]):
        raise Stop("the parts of the brief read differently when put together, for example a list that runs on into the next part")
    return out


def main() -> int:
    modes = {"approve": approve, "cut": cut, "pod": pod}
    mode = sys.argv[1] if len(sys.argv) > 1 else ""
    try:
        if mode == "join" and len(sys.argv) > 2:
            out = join([Path(path).read_bytes().decode("utf-8") for path in sys.argv[2:]])
        elif mode in modes and len(sys.argv) == 2:
            # CommonMark reads U+0000 as U+FFFD: so do the source lines this script prints.
            out = modes[mode](sys.stdin.buffer.read().decode("utf-8").replace("\0", "\ufffd"))
        else:
            print("usage: role_parts.py approve|cut|pod <PART, or role_parts.py join PART...", file=sys.stderr)
            return 2
    except UnicodeDecodeError as error:
        print(f"the part is not UTF-8: {error}", file=sys.stderr)
        return STOP
    except Stop as stop:
        for reason in stop.reasons:
            print(reason, file=sys.stderr)
        return STOP
    except RecursionError:
        print("the part nests deeper than this script can read", file=sys.stderr)
        return STOP
    _ = sys.stdout.buffer.write(out.encode("utf-8"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
