"""The text of a Confluence page or a Jira issue, and its chunks."""

from __future__ import annotations

import random
from typing import Any

import pytest

from wardowl.sync._text import Block, read_document, split


def text(words: str, **more: Any) -> dict[str, Any]:
    return {"type": "text", "text": words, **more}


def node(kind: str, *content: dict[str, Any], **attrs: Any) -> dict[str, Any]:
    return {"type": kind, "attrs": attrs, "content": list(content)}


def p(*words: str) -> dict[str, Any]:
    return node("paragraph", *(text(w) for w in words))


def doc(*content: dict[str, Any]) -> dict[str, Any]:
    return {"type": "doc", "version": 1, "content": list(content)}


def lines(*content: dict[str, Any]) -> list[str]:
    return [block.text for block in read_document(doc(*content))[0]]


def test_words_within_a_line() -> None:
    line = node(
        "paragraph",
        text("Ask ", marks=[{"type": "strong"}]),
        {"type": "mention", "attrs": {"id": "5b10", "text": "@Ann"}},
        text(" by "),
        {"type": "date", "attrs": {"timestamp": "1798761600000"}},
        text(" "),
        {"type": "emoji", "attrs": {"shortName": ":smile:"}},
        {"type": "hardBreak"},
        {"type": "status", "attrs": {"text": "DONE", "color": "green"}},
    )
    assert lines(line) == ["Ask @Ann by 2027-01-01 :smile:\nDONE"]


def test_lists_keep_their_marks_and_depth() -> None:
    inner = node("orderedList", node("listItem", p("one")), node("listItem", p("two")), order=3)
    tasks = node("taskList", node("taskItem", text("open"), state="TODO"), node("taskItem", text("shut"), state="DONE"))
    assert lines(node("bulletList", node("listItem", p("top"), inner), node("listItem", p("next"))), tasks) == [
        "- top",
        "  3. one",
        "  4. two",
        "- next",
        "[ ] open",
        "[x] shut",
    ]


def test_a_table_gives_one_line_for_each_row() -> None:
    head = node("tableRow", node("tableHeader", p("Name")), node("tableHeader", p("Role")))
    row = node("tableRow", node("tableCell", p("Ann"), p("Lee")), node("tableCell", node("bulletList")))
    assert lines(node("table", head, row)) == ["Name | Role", "Ann Lee | "]


def test_code_keeps_its_indentation() -> None:
    assert lines(node("codeBlock", text("if x:\n    y()\n"), language="python")) == ["if x:\n    y()"]


@pytest.mark.parametrize(
    "wrapper",
    [
        node("panel", p("inside"), panelType="info"),
        node("blockquote", p("inside")),
        node("layoutSection", node("layoutColumn", p("inside"), width=50)),
        node("bodiedSyncBlock", p("inside"), resourceId="r"),
        node(
            "bodiedExtension", p("inside"), extensionType="com.atlassian.confluence.macro.core", extensionKey="excerpt"
        ),
        node(
            "bodiedExtension",
            p("inside"),
            extensionType="com.atlassian.confluence.macro.core",
            extensionKey="excerpt",
            parameters={"macroParams": {"hidden": {"value": "false"}, "name": {"value": "first"}}},
        ),
    ],
)
def test_the_body_of_what_confluence_itself_wraps_is_read(wrapper: dict[str, Any]) -> None:
    assert read_document(doc(wrapper)) == ([Block("inside")], 0)


@pytest.mark.parametrize(
    "hidden",
    [
        # An app that shows its body to some readers only.
        node("bodiedExtension", p("secret"), extensionType="com.atlassian.ecosystem", extensionKey="visibility"),
        node("bodiedExtension", p("secret"), extensionType="com.atlassian.ecosystem", extensionKey="excerpt"),
        node(
            "bodiedExtension", p("secret"), extensionType="com.atlassian.confluence.macro.core", extensionKey="show-if"
        ),
        node(  # as a live site gave it on 2027-01-02: the page does not show this excerpt
            "bodiedExtension",
            p("secret"),
            extensionType="com.atlassian.confluence.macro.core",
            extensionKey="excerpt",
            parameters={"macroParams": {"hidden": {"value": "true"}, "name": {"value": "second"}}},
        ),
        node("multiBodiedExtension", node("extensionFrame", p("secret")), extensionKey="tabs"),
        node("extension", extensionKey="include", text="secret", parameters={"title": "secret"}),
        node("paragraph", {"type": "inlineExtension", "attrs": {"text": "secret"}}),
        node("somethingNew", p("secret")),
        node("bulletList", node("somethingNew", p("secret"))),
        node("table", node("somethingNew", p("secret"))),
        node("table", node("tableRow", node("somethingNew", p("secret")))),
        node("taskList", node("somethingNew", text("secret"))),
    ],
)
def test_what_may_have_readers_of_its_own_is_left_out_and_counted(hidden: dict[str, Any]) -> None:
    assert read_document(doc(p("before"), hidden, p("after"))) == ([Block("before"), Block("after")], 1)


def test_links_and_files_add_no_text() -> None:
    card = {"type": "inlineCard", "attrs": {"data": {"name": "secret"}, "url": "https://example.com/secret"}}
    assert read_document(
        doc(node("paragraph", text("see "), card), node("mediaSingle", node("media", alt="secret")))
    ) == (
        [Block("see")],
        0,
    )


@pytest.mark.parametrize("wrong", [None, "text", [], {}, {"type": "paragraph"}])
def test_only_a_document_is_read(wrong: Any) -> None:
    with pytest.raises(ValueError, match="not a document"):
        read_document(wrong)


@pytest.mark.parametrize("content", ["text", {"type": "text"}, ["text"], [None]])
def test_a_broken_document_is_an_error(content: Any) -> None:
    with pytest.raises(ValueError, match="list of nodes"):
        read_document({"type": "doc", "content": content})


def test_a_document_that_is_far_too_deep_is_an_error() -> None:
    deep = p("x")
    for _ in range(200):
        deep = node("blockquote", deep)
    with pytest.raises(ValueError, match="deep"):
        read_document(doc(deep))


def test_each_chunk_says_where_it_stands() -> None:
    blocks = [
        Block("Plan", 1),
        Block("a " * 90),
        Block("Costs", 2),
        Block("b " * 90),
        Block("Team", 1),
        Block("c " * 90),
    ]
    chunks = split("Project X", blocks, 250)
    assert [chunk.split("\n\n")[0] for chunk in chunks] == ["Project X", "Project X > Plan", "Project X"]
    assert [chunk.split("\n\n")[1].split("\n")[0] for chunk in chunks] == ["Plan", "Costs", "Team"]


def test_a_page_without_text_is_found_by_its_title() -> None:
    assert split("  Only a \n title ", []) == ["Only a title"]
    assert split("", []) == []


def test_a_size_that_leaves_no_room_is_refused() -> None:
    with pytest.raises(ValueError, match="200"):
        split("t", [], 100)


@pytest.mark.parametrize("seed", range(40))
def test_no_word_is_lost_and_no_chunk_is_too_long(seed: int) -> None:
    rng = random.Random(seed)  # noqa: S311
    count = 0

    def words(most: int) -> str:
        nonlocal count
        made = []
        for _ in range(rng.randint(1, most)):
            count += 1
            made.append(f"w{count}" + "x" * rng.choice([0, 3, 9]) + rng.choice(["", ".", "!"]))
        return " ".join(made)

    def some(depth: int) -> dict[str, Any]:
        kind = rng.choice(["p", "p", "h", "code", "list", "table", "panel"] if depth < 4 else ["p"])
        if kind == "h":
            return node("heading", text(words(6)), level=rng.randint(1, 6))
        if kind == "code":
            return node("codeBlock", text(words(30)))
        if kind == "list":
            items = [
                node("listItem", p(words(9)), *([some(depth + 1)] if rng.random() < 0.3 else [])) for _ in range(3)
            ]
            return node(rng.choice(["bulletList", "orderedList"]), *items)
        if kind == "table":
            return node("table", *(node("tableRow", *(node("tableCell", p(words(5))) for _ in "ab")) for _ in range(3)))
        return node("panel", some(depth + 1), some(depth + 1)) if kind == "panel" else p(words(150))

    blocks, left_out = read_document(doc(*(some(0) for _ in range(rng.randint(1, 25)))))
    size = rng.choice([200, 350, 1200])
    chunks = split("A title", blocks, size)
    assert left_out == 0
    assert max(map(len, chunks)) <= size
    bodies = " ".join(chunk.split("\n\n", 1)[1] for chunk in chunks).split()
    found = [int("".join(c for c in word if c.isdigit())) for word in bodies if word.startswith("w")]
    assert found == list(range(1, count + 1))  # every word once, in the order of the page
    assert split("A title", blocks, size) == chunks
