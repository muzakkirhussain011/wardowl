"""A Confluence page's or a Jira issue's own text, from the Atlassian Document Format, split into chunks.

Only what the document itself holds is read. What a macro, a Smart Link or a synced block would fetch
from elsewhere is not in the document, and nothing here asks for it: it has readers of its own. The body
of a macro is read only for Confluence's own ones. An app's macro can show its body to some of the page's
readers and not to others, and the document does not say so. Such parts, and kinds of nodes this module
does not know, are left out and counted.
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

__all__ = ["Block", "read_document", "split"]

_DEPTH = 100  # nodes within nodes: real documents have about ten

# Nodes that only hold other blocks.
_GROUPS = frozenset(
    {"blockquote", "panel", "layoutSection", "layoutColumn", "mediaSingle", "bodiedSyncBlock", "decisionList"}
)
# Nodes without text of their own: what they show is a file, or is read from elsewhere.
_SILENT = frozenset(
    {"rule", "media", "mediaGroup", "mediaInline", "inlineCard", "blockCard", "embedCard", "placeholder"}
)
_MACROS = "com.atlassian.confluence.macro.core"
_OWN_TEXT = frozenset({"column", "details", "excerpt", "expand", "info", "note", "panel", "section", "tip", "warning"})


@dataclass(frozen=True)
class Block:
    """A paragraph, a list item, a table's row or a heading. `heading` is its level, 1 to 6, or 0."""

    text: str
    heading: int = 0


class _Reader:
    def __init__(self) -> None:
        self.blocks: list[Block] = []
        self.left_out = 0

    def add(self, text: str, prefix: str = "", heading: int = 0) -> None:
        lines = [line.strip() for line in text.split("\n")]
        text = "\n".join(line for line in lines if line)
        if text:
            self.blocks.append(Block(prefix + text, heading))

    # ---- text within a line ------------------------------------------------------------------------

    def inline(self, nodes: Any, depth: int) -> str:
        return "".join(self.word(node, depth) for node in _nodes(nodes, depth))

    def word(self, node: Mapping[str, Any], depth: int) -> str:
        kind, attrs = node.get("type"), _attrs(node)
        if kind == "text":
            return _string(node.get("text"))
        if kind == "hardBreak":
            return "\n"
        if kind in ("mention", "status"):
            return _string(attrs.get("text"))
        if kind == "emoji":
            return _string(attrs.get("text")) or _string(attrs.get("shortName"))
        if kind == "date":
            return _day(attrs.get("timestamp"))
        if kind not in _SILENT:
            self.left_out += 1
        return ""

    # ---- blocks ------------------------------------------------------------------------------------

    def read(self, nodes: Any, depth: int = 0, indent: str = "") -> None:
        for node in _nodes(nodes, depth):
            self.block(node, depth + 1, indent)

    def block(self, node: Mapping[str, Any], depth: int, indent: str) -> None:
        kind, attrs, content = node.get("type"), _attrs(node), node.get("content")
        if kind in ("paragraph", "caption", "decisionItem"):
            self.add(self.inline(content, depth), indent)
        elif kind == "heading":
            level = attrs.get("level")
            level = level if isinstance(level, int) and 1 <= level <= 6 else 6
            self.add(self.inline(content, depth).replace("\n", " "), "", level)
        elif kind == "codeBlock":
            code = self.inline(content, depth).strip("\n")
            if code.strip():
                self.blocks.append(Block(code))  # spaces at the start of a line mean something here
        elif kind in ("bulletList", "orderedList"):
            first = attrs.get("order")
            number = first if isinstance(first, int) else 1
            for n, item in enumerate(_nodes(content, depth), number):
                self.item(item, depth + 1, indent, "- " if kind == "bulletList" else f"{n}. ")
        elif kind == "taskList":
            for item in _nodes(content, depth):
                if item.get("type") == "taskList":
                    self.block(item, depth + 1, indent + "  ")
                elif item.get("type") in ("taskItem", "blockTaskItem"):
                    self.item(item, depth + 1, indent, "[x] " if _attrs(item).get("state") == "DONE" else "[ ] ")
                else:
                    self.left_out += 1
        elif kind == "table":
            for row in _nodes(content, depth):
                self.row(row, depth + 1)
        elif kind in ("expand", "nestedExpand"):
            self.add(_string(attrs.get("title")), indent)
            self.read(content, depth, indent)
        elif kind in _GROUPS or (kind == "bodiedExtension" and _shown(attrs)):
            self.read(content, depth, indent)
        elif kind not in _SILENT:
            self.left_out += 1

    def item(self, node: Mapping[str, Any], depth: int, indent: str, mark: str) -> None:
        """A list's item: its first line carries the mark, and what follows is set in below it."""
        before = len(self.blocks)
        if node.get("type") == "taskItem":  # holds words, where the other items hold blocks
            self.add(self.inline(node.get("content"), depth), indent)
        elif node.get("type") in ("listItem", "blockTaskItem"):
            self.read(node.get("content"), depth, indent + "  ")
        else:
            self.left_out += 1
        if len(self.blocks) > before:
            first = self.blocks[before]
            self.blocks[before] = Block(indent + mark + first.text.lstrip(), first.heading)

    def row(self, node: Mapping[str, Any], depth: int) -> None:
        if node.get("type") != "tableRow":
            self.left_out += 1
            return
        cells = []
        for cell in _nodes(node.get("content"), depth):
            inner = _Reader()
            if cell.get("type") in ("tableCell", "tableHeader"):
                inner.read(cell.get("content"), depth + 1)
            else:
                inner.left_out = 1
            self.left_out += inner.left_out
            cells.append(" ".join(" ".join(block.text.split()) for block in inner.blocks))
        if any(cells):
            self.blocks.append(Block(" | ".join(cells)))


def _nodes(nodes: Any, depth: int) -> Iterator[Mapping[str, Any]]:
    if depth > _DEPTH:
        raise ValueError(f"the document holds nodes more than {_DEPTH} deep")
    if nodes is None:
        return
    if not isinstance(nodes, list) or not all(isinstance(node, Mapping) for node in nodes):
        raise ValueError("the document holds something that is not a list of nodes")
    yield from nodes


def _shown(attrs: Mapping[str, Any]) -> bool:
    """Whether a macro's body is text of this page that the page shows: an excerpt, for one, can be hidden on it."""
    if attrs.get("extensionType") != _MACROS or attrs.get("extensionKey") not in _OWN_TEXT:
        return False
    found: Any = attrs
    for name in ("parameters", "macroParams", "hidden", "value"):
        found = found.get(name) if isinstance(found, Mapping) else None
    return found in (None, "", "false")


def _attrs(node: Mapping[str, Any]) -> Mapping[str, Any]:
    attrs = node.get("attrs")
    return attrs if isinstance(attrs, Mapping) else {}


def _string(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _day(value: Any) -> str:
    """A date node holds milliseconds since 1970, as text."""
    try:
        return datetime.fromtimestamp(int(value) / 1000, UTC).strftime("%Y-%m-%d")
    except (TypeError, ValueError, OverflowError, OSError):
        return ""


def read_document(document: Any) -> tuple[list[Block], int]:
    """The document's own text in reading order, and how many of its parts were left out."""
    if not isinstance(document, Mapping) or document.get("type") != "doc":
        raise ValueError("not a document in the Atlassian Document Format")
    reader = _Reader()
    reader.read(document.get("content"))
    return reader.blocks, reader.left_out


def _pieces(text: str, size: int) -> Iterator[str]:
    """`text` in parts of at most `size` characters, cut after a sentence, else at a space, else anywhere."""
    while len(text) > size:
        window = text[: size + 1]
        ends = [m.end() for m in re.finditer(r"[.!?]\s|\n", window)]
        cut = ends[-1] if ends and ends[-1] > size // 2 else window.rfind(" ") + 1
        cut = min(cut, size) if cut > size // 4 else size
        yield text[:cut].rstrip()
        text = text[cut:].lstrip()
    if text:
        yield text


def split(title: str, blocks: Sequence[Block], size: int = 1200) -> list[str]:
    """Chunks of at most `size` characters. Each starts with the title and the headings it stands under.

    A heading starts a new chunk when the current one is at least half full, so short sections stay
    together. A page without any text gives one chunk with its title, so that it can still be found.
    """
    if size < 200:
        raise ValueError("size must be 200 or more")
    title = " ".join(title.split())
    above: list[Block] = []  # the headings over the current place, one for each level
    chunks: list[str] = []
    lines: list[str] = []
    top, length = "", 0

    def start() -> str:
        path = [title, *(" ".join(h.text.split()) for h in above)]
        return " > ".join(part for part in path if part)[: size // 4].rstrip()

    def close() -> None:
        nonlocal lines, length
        if lines:
            chunks.append(top + "\n\n" + "\n".join(lines) if top else "\n".join(lines))
        lines, length = [], 0

    for block in blocks:
        if block.heading:
            if length >= size // 2:
                close()
            above = [h for h in above if h.heading < block.heading]
        for piece in _pieces(block.text, size - size // 4 - 2):
            if lines and len(top) + 2 + length + len(piece) > size:
                close()
            if not lines:
                top = start()
            lines.append(piece)
            length += len(piece) + 1
        if block.heading:
            above.append(block)
    close()
    return chunks or ([title[:size]] if title else [])
