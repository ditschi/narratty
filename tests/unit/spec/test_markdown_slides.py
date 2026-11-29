"""Markdown docs to scenes: Mermaid diagrams, slide comments and held slides."""

from __future__ import annotations

import base64
from pathlib import Path
from typing import Any

import pytest

from narratty.spec import SpecError
from narratty.spec.loader import parse_document
from narratty.spec.markdown import explain_entry
from narratty.spec.model import MarkdownEntry
from tests.unit.spec.markdown_helpers import SAFETY, entry_error, expand, slides_of, write_doc

# ── diagrams and HTML pages ───────────────────────────────────────────────────────────

MERMAID = "```mermaid\nflowchart LR\n  a[A & B] --> b\n```\n"


def test_mermaid_block_shows_like_an_image(tmp_path: Path) -> None:
    doc = write_doc(tmp_path, "# Doc\n\nBefore.\n\n" + MERMAID + "\nAfter.\n\n```bash\nls\n```\n")
    diagram, command = expand(doc)
    assert diagram["narration"] == "Before. After."
    assert slides_of(diagram) == [{"mermaid": "flowchart LR\n  a[A & B] --> b\n"}]
    assert command["actions"][0] == {"run": "ls"}


def test_mermaid_blocks_follow_images_false(tmp_path: Path) -> None:
    doc = write_doc(tmp_path, "# Doc\n\n" + MERMAID)
    expansion = explain_entry(MarkdownEntry(markdown=doc.name, images=False), doc, "all")
    assert expansion.scenes == []
    assert "mermaid block: left out (images: false)" in [note.what for note in expansion.notes]


def test_mermaid_block_takes_no_options(tmp_path: Path) -> None:
    message, _ = entry_error(tmp_path, '# Doc\n\n```mermaid {narratty="hidden"}\ngraph TD\n```\n')
    assert message == "'hidden' only applies to shell and console blocks"


# ── slide comments ──────────────────────────────────────────────────────────────────────


def test_slide_comment_sets_the_look(tmp_path: Path) -> None:
    body = "# Doc\n\n<!-- narratty: slide {title: Flow, theme: light} -->\n" + MERMAID + "\nThe flow.\n"
    (scene,) = expand(write_doc(tmp_path, body))
    assert slides_of(scene) == [
        {"title": "Flow", "theme": "light", "mermaid": "flowchart LR\n  a[A & B] --> b\n"}
    ]


def test_slide_comment_can_focus_a_mermaid_node(tmp_path: Path) -> None:
    body = "# Doc\n\n<!-- narratty: slide {focus: api} -->\n" + MERMAID
    (scene,) = expand(write_doc(tmp_path, body))
    assert slides_of(scene) == [{"focus": "api", "mermaid": "flowchart LR\n  a[A & B] --> b\n"}]


def test_markdown_mermaid_walkthrough_reuses_one_diagram_source(tmp_path: Path) -> None:
    body = (
        "# Doc\n\n<!-- narratty: slide {focus: a} -->\n"
        + MERMAID
        + "The request arrives.\n\n<!-- narratty: focus b -->\n\nThe database stores it.\n"
    )
    first, second = expand(write_doc(tmp_path, body))
    assert body.count("```mermaid") == 1
    assert [scene["narration"] for scene in (first, second)] == [
        "The request arrives.",
        "The database stores it.",
    ]
    assert [slides_of(scene)[0]["focus"] for scene in (first, second)] == ["a", "b"]


@pytest.mark.parametrize(
    "between",
    [
        "## Next\n\nA new section.\n\n",
        "```bash\nls\n```\n\n",
        "![x](pic.png)\n\n",
        "<!-- narratty: slide -->\n| A |\n|---|\n| 1 |\n\n",
        "<!-- narratty: browser https://example.com -->\nThe site.\n\n",
    ],
    ids=["heading", "command", "image", "table", "browser"],
)
def test_focus_comment_does_not_bring_back_an_old_diagram(tmp_path: Path, between: str) -> None:
    (tmp_path / "pic.png").write_bytes(b"png")
    body = "# Doc\n\n" + MERMAID + "The flow.\n\n" + between + "More.\n\n<!-- narratty: focus b -->\n"
    message, _ = entry_error(tmp_path, body)
    assert message.startswith("focus comment: no Mermaid diagram on screen")


def test_focus_comment_still_follows_a_hidden_command(tmp_path: Path) -> None:
    body = "# Doc\n\n" + MERMAID + "The flow.\n\n<!-- narratty: hidden ls -->\n\n<!-- narratty: focus b -->\n"
    scenes = expand(write_doc(tmp_path, body))
    assert slides_of(scenes[-1]) == [{"mermaid": "flowchart LR\n  a[A & B] --> b\n", "focus": "b"}]


@pytest.mark.parametrize(
    ("keys", "note"),
    [
        ({"narration": "none"}, "focus comment: left out (narration: none)"),
        ({"images": False}, "focus comment: left out (images: false)"),
    ],
)
def test_focus_comment_is_left_out_with_the_diagram(
    tmp_path: Path, keys: dict[str, object], note: str
) -> None:
    doc = write_doc(tmp_path, "# Doc\n\n" + MERMAID + "The flow.\n\n<!-- narratty: focus b -->\n\nNext.\n")
    entry = MarkdownEntry.model_validate({"markdown": doc.name, **keys})
    expansion = explain_entry(entry, doc, entry.narration or "all")
    assert note in [n.what for n in expansion.notes]
    actions = [action for scene in expansion.scenes for action in scene.data.get("actions", [])]
    assert not any(action.get("slide", {}).get("focus") for action in actions)


def test_focus_comment_with_say_comments_and_narration_none(tmp_path: Path) -> None:
    body = (
        "# Doc\n\n" + MERMAID + "<!-- narratty: say The flow. -->\n\n"
        "<!-- narratty: focus b -->\n\n<!-- narratty: say The end. -->\n"
    )
    first, second = expand(write_doc(tmp_path, body), narration="none")
    assert [s.get("focus") for s in slides_of(first) + slides_of(second)] == [None, "b"]


@pytest.mark.parametrize("body", ["", "a b", "api.gateway", "{focus: a}", "a;b"])
def test_focus_comment_takes_one_id(tmp_path: Path, body: str) -> None:
    doc = "# Doc\n\n" + MERMAID + f"The flow.\n\n<!-- narratty: focus {body} -->\n"
    message, line = entry_error(tmp_path, doc)
    assert message.startswith("focus comment: expected one Mermaid node or subgraph ID")
    assert line == 9


def test_focus_comment_takes_ids_with_dashes_and_digits(tmp_path: Path) -> None:
    doc = "# Doc\n\n" + MERMAID + "The flow.\n\n<!-- narratty: focus api-gateway_2 -->\n\nNext.\n"
    scenes = expand(write_doc(tmp_path, doc))
    assert slides_of(scenes[-1])[0]["focus"] == "api-gateway_2"


def test_ragged_markdown_tables_get_even_rows(tmp_path: Path) -> None:
    body = "# Doc\n\n<!-- narratty: slide -->\n| A | B |\n|---|---|\n| 1 |\n| 2 | 3 | 4 |\n\nRows.\n"
    (scene,) = expand(write_doc(tmp_path, body))
    assert slides_of(scene)[0]["table"]["rows"] == [["1", ""], ["2", "3"]]


def test_slide_comment_shows_a_table_without_reading_it(tmp_path: Path) -> None:
    (scene,) = expand(write_doc(tmp_path, "# Doc\n\n<!-- narratty: slide -->\n" + SAFETY + "\nTwo risks.\n"))
    assert scene["narration"] == "Two risks."
    (slide,) = slides_of(scene)
    assert "highlight" not in slide and len(slide["table"]["rows"]) == 2


def test_table_pages_follow_pause_comments(tmp_path: Path) -> None:
    rows = "".join(f"| r{n} |\n" for n in range(1, 6))
    body = (
        "# Doc\n\n<!-- narratty: slide {rows: 2} -->\n| R |\n|---|\n" + rows + "\nFirst two.\n\n"
        "<!-- narratty: pause 1s -->\n\nNext two.\n\n```bash\nls\n```\n"
    )
    scenes = expand(write_doc(tmp_path, body))
    shown = [([s.get("page") for s in slides_of(scene)], scene.get("narration")) for scene in scenes]
    assert shown == [
        ([1], "First two."),
        ([2], None),  # the pause's silence already shows the next page
        ([2], "Next two."),
        ([3], None),  # left over: shown silently before the command
        ([], None),
    ]
    assert scenes[3]["actions"][1] == {"hold": 3000}


def test_slide_comment_shows_an_html_file(tmp_path: Path) -> None:
    (tmp_path / "slides").mkdir()
    (tmp_path / "slides" / "arch.html").write_text("<h1>Architecture</h1>", encoding="utf-8")
    body = "# Doc\n\nBefore.\n\n<!-- narratty: slide {html: slides/arch.html} -->\nThe parts.\n"
    before, scene = expand(write_doc(tmp_path, body))
    assert before["narration"] == "Before."
    (slide,) = slides_of(scene)
    prefix = "data:text/html;base64,"
    assert base64.b64decode(slide["html"].removeprefix(prefix)).decode() == "<h1>Architecture</h1>"
    assert scene["narration"] == "The parts."


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ("<!-- narratty: slide {html: missing.html} -->\n", "slide comment: file not found: missing.html"),
        (
            "<!-- narratty: slide -->\nText.\n",
            "slide comment: the next block is not a table, image or mermaid",
        ),
        ("<!-- narratty: slide {colour: red} -->\n" + MERMAID, "slide comment: unknown key 'colour'"),
    ],
)
def test_slide_comment_errors(tmp_path: Path, body: str, message: str) -> None:
    text, line = entry_error(tmp_path, "# Doc\n\n" + body)
    assert message in text
    assert line == 3


def test_slide_options_are_checked_with_the_spec(tmp_path: Path) -> None:
    doc = write_doc(tmp_path, "# Doc\n\n<!-- narratty: slide {rows: 2} -->\n" + MERMAID + "Text.\n")
    with pytest.raises(SpecError) as info:
        parse_document("scenes:\n  - markdown: doc.md\n", tmp_path / "s.narratty.yaml")
    (issue,) = info.value.issues
    assert "only apply to table slides" in issue.message
    assert (issue.file, issue.line) == (doc, 4)


def test_pages_too_large_to_embed(tmp_path: Path) -> None:
    (tmp_path / "big.html").write_bytes(b"x" * 1_600_000)
    message, _ = entry_error(tmp_path, "# Doc\n\n<!-- narratty: slide {html: big.html} -->\nText.\n")
    assert message == "big.html is too large to embed (Chromium loads data: URLs up to 2 MB)"


HELD = """\
# Doc

<!-- narratty: slide {title: Parts, hold: HOLD} -->
| Part | Does |
|---|---|
| A | a |

The first part.

<!-- narratty: pause 500ms -->

The second part.

<!-- narratty: pause -->

A command.

```sh
ls
```

After the command.

## Next

Elsewhere.
"""


def _slide_titles(scenes: list[dict[str, Any]]) -> list[tuple[str | None, str | None]]:
    return [
        (
            scene.get("narration"),
            next((a["slide"]["title"] for a in scene.get("actions", []) if "slide" in a), None),
        )
        for scene in scenes
    ]


def test_a_held_slide_stays_for_the_text_up_to_the_next_block(tmp_path: Path) -> None:
    scenes = expand(write_doc(tmp_path, HELD.replace("HOLD", "next-block")))
    assert _slide_titles(scenes) == [
        ("The first part.", "Parts"),
        (None, "Parts"),
        ("The second part.", "Parts"),
        ("A command.", None),
        ("After the command.", None),
        ("Elsewhere.", None),
    ]
    assert scenes[1]["actions"][1] == {"hold": 500}
    assert _slide_titles(expand(write_doc(tmp_path, HELD.replace(", hold: HOLD", ""))))[1:3] == [
        (None, None),
        ("The second part.", None),
    ], "without hold, as before"


def test_a_slide_held_to_the_next_heading_comes_back_after_commands(tmp_path: Path) -> None:
    scenes = expand(write_doc(tmp_path, HELD.replace("HOLD", "next-heading")))
    after = [("A command.", None), ("After the command.", "Parts"), ("Elsewhere.", None)]
    assert _slide_titles(scenes)[3:] == after


def test_a_read_table_can_stay_after_its_rows(tmp_path: Path) -> None:
    body = (
        "# Doc\n\n<!-- narratty: table {title: T, hold: next-block} -->\n"
        "| A | B |\n|---|---|\n| 1 | 2 |\n\nAfter the table.\n"
    )
    scenes = expand(write_doc(tmp_path, body))
    assert scenes[-1]["narration"] == "After the table."
    assert scenes[-1]["actions"] == [
        {"slide": {"title": "T", "table": {"header": ["A", "B"], "rows": [["1", "2"]]}}}
    ]


def test_hold_must_name_a_block_or_heading(tmp_path: Path) -> None:
    message, _ = entry_error(tmp_path, "# Doc\n\n<!-- narratty: slide {hold: forever} -->\n![x](x.png)\n")
    assert message == "slide comment: hold must be next-block or next-heading, got 'forever'"
