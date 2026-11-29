"""Markdown docs to scenes: golden fixtures, sections, parsing, tabs, snippets and commands.

Regenerate the golden files with ``NARRATTY_UPDATE_GOLDEN=1 pytest tests/unit/spec/test_markdown.py``
and review the diff.
"""

from __future__ import annotations

import io
import os
from pathlib import Path

import pytest
from ruamel.yaml import YAML

from narratty.spec import SpecError
from narratty.spec.loader import parse_document
from narratty.spec.markdown import EntryError, explain_entry
from narratty.spec.markdown.parse import Heading, parse_blocks, parse_info, slugify
from narratty.spec.markdown.scenes import breadcrumb_text, write_file
from narratty.spec.markdown.shell import split_commands
from narratty.spec.markdown.source import Line, read_source, select_tabs
from narratty.spec.model import HeadingOverlays, MarkdownEntry
from tests.unit.spec.markdown_helpers import FIXTURES, entry_error, expand, write_doc

ROOT = Path(__file__).parents[3]
DOCS = sorted((ROOT / "docs").rglob("*.md"))


def _dump(data: object) -> str:
    yaml = YAML()
    yaml.width = 100
    out = io.StringIO()
    yaml.dump(data, out)
    return out.getvalue()


@pytest.mark.parametrize(
    ("name", "keys"),
    [
        ("constructs", {}),
        ("tabs", {}),
        ("tabs-macos", {"tabs": ["Windows", "macOS"]}),
        ("constructs-silent", {"narration": "none", "defaults": {"typing_speed_ms": 20}}),
        ("features", {"heading_overlays": 3}),
        (
            "features-breadcrumb",
            {"heading_overlays": {"levels": 3, "breadcrumb": True}, "file_titles": False},
        ),
        ("prose", {"prose": "slides", "heading_overlays": 2}),
        (
            "features-overrides",
            {"overrides": {"typed": {"narration": "Run it like this.", "before": ["enter"], "fast": True}}},
        ),
    ],
)
def test_golden(name: str, keys: dict[str, object]) -> None:
    source = FIXTURES / f"{name.split('-')[0]}.md"
    golden = FIXTURES / f"{name}.yaml"
    actual = _dump(expand(source, **keys))
    if os.environ.get("NARRATTY_UPDATE_GOLDEN"):
        golden.write_text(actual, encoding="utf-8")
    assert actual == golden.read_text(encoding="utf-8")


@pytest.mark.parametrize("path", DOCS, ids=lambda path: str(path.relative_to(ROOT / "docs")))
def test_every_doc_page_expands(path: Path) -> None:
    """This repo's docs are the corpus: each page becomes a valid spec."""
    rel = path.relative_to(ROOT)
    document = parse_document(f"scenes:\n  - markdown: {rel}\n", ROOT / "corpus.narratty.yaml")
    assert document.spec.scenes
    slides = parse_document(
        f"scenes:\n  - markdown: {rel}\n    prose: slides\n", ROOT / "corpus.narratty.yaml"
    )
    assert slides.spec.scenes


# ── sections ──────────────────────────────────────────────────────────────────


def test_sections_in_the_entrys_order() -> None:
    scenes = expand(FIXTURES / "constructs.md", sections=["callouts", "lists"])
    assert [scene["id"] for scene in scenes] == [
        "constructs-callouts-1",
        "constructs-lists-1",
        "constructs-lists-2",
    ]


def test_section_by_title_and_nested_headings() -> None:
    scenes = expand(FIXTURES / "tabs.md", sections=["Tabs"])
    assert [scene["id"] for scene in scenes][-1] == "tabs-snippets-2"  # the H1 includes "Snippets"


def test_missing_section_suggests_a_slug() -> None:
    with pytest.raises(EntryError) as info:
        expand(FIXTURES / "constructs.md", sections=["lists", "calouts"])
    assert info.value.loc == ("sections", 1)
    assert info.value.message == "no section 'calouts' in the doc (did you mean 'callouts'?)"


def test_list_path_reaches_into_a_section() -> None:
    scenes = expand(FIXTURES / "constructs.md", sections=[["constructs", "callouts_1"]])
    assert [scene["id"] for scene in scenes] == ["constructs-callouts_1-1"]
    with pytest.raises(EntryError, match="no section 'lists'"):
        expand(FIXTURES / "constructs.md", sections=[["callouts", "lists"]])


def test_entry_errors_are_positioned_in_the_yaml(tmp_path: Path) -> None:
    (tmp_path / "doc.md").write_text("# A\n\n## B\n", encoding="utf-8")
    file = tmp_path / "s.narratty.yaml"
    with pytest.raises(SpecError) as info:
        parse_document("scenes:\n  - markdown: doc.md\n    sections: [b, c]\n", file)
    assert [issue.render(file) for issue in info.value.issues] == [
        f"{file}:3:19: scenes[0].sections[1]: no section 'c' in the doc"
    ]


def test_title_matching_several_headings_needs_a_path(tmp_path: Path) -> None:
    doc = tmp_path / "doc.md"
    doc.write_text("# Doc\n\n## A\n\n### Setup\n\n## B\n\n### Setup\n", encoding="utf-8")
    with pytest.raises(EntryError, match=r"'Setup' names 2 headings \(lines 5, 9\)"):
        expand(doc, sections=["Setup"])
    assert expand(doc, sections=[["b", "setup"]]) == []


# ── parsing ───────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "title",
    ["Spec reference", "`narratty env` up", "Äpfel & Birnen", "A — B", "Run (native)", "x_y.z"],
)
def test_slugs_match_the_mkdocs_toc(title: str) -> None:
    slugs = pytest.importorskip("pymdownx.slugs")
    expected = slugs.slugify(case="lower")(title.replace("`", ""), "-")
    assert slugify(title.replace("`", "")) == expected


def test_heading_attr_list_id() -> None:
    lines = [Line(text, Path("d.md"), n) for n, text in enumerate(["## Title {#custom .x}"], 1)]
    (heading,) = parse_blocks(lines)
    assert isinstance(heading, Heading)
    assert (heading.title, heading.slug) == ("Title", "custom")


@pytest.mark.parametrize(
    ("info", "expected"),
    [
        ("console", ("console", {})),
        (
            'console {#install narratty="no-run hidden" title="Install"}',
            ("console", {"#": "install", "narratty": "no-run hidden", "title": "Install"}),
        ),
        ('yaml title="demo.narratty.yaml"', ("yaml", {"title": "demo.narratty.yaml"})),
        ("Bash {.numberLines}", ("bash", {})),
    ],
)
def test_fence_info(info: str, expected: tuple[str, dict[str, str]]) -> None:
    assert parse_info(info) == expected


# ── tabs and snippets ─────────────────────────────────────────────────────────


def _lines(text: str) -> list[Line]:
    return [Line(line, Path("d.md"), n) for n, line in enumerate(text.splitlines(), 1)]


def test_tabs_keep_line_numbers() -> None:
    text = '=== "A"\n\n    a\n\n=== "B"\n\n    b\nafter\n'
    kept = select_tabs(_lines(text), ["B"])
    assert [(line.number, line.text) for line in kept if line.text] == [(7, "b"), (8, "after")]


def test_tabs_inside_fences_are_text() -> None:
    text = '```\n=== "A"\n    a\n```\n'
    assert [line.text for line in select_tabs(_lines(text), [])] == text.splitlines()


def test_nested_tabs() -> None:
    text = '=== "A"\n\n    === "A1"\n\n        a1\n\n    === "A2"\n\n        a2\n'
    kept = select_tabs(_lines(text), ["A2"])
    assert [line.text for line in kept if line.text] == ["a2"]


def test_snippet_lines_remember_their_file() -> None:
    lines = read_source(FIXTURES / "tabs.md")
    echo = next(line for line in lines if line.text == "echo one")
    assert (echo.file.name, echo.number) == ("setup.sh", 2)


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ('--8<-- "missing.md"', "snippet not found: missing.md"),
        ("--8<--", "block snippets"),
        ('--8<-- "https://example.com/a.md"', "URL snippets are not supported"),
        ('--8<-- "self.md"', "snippet includes itself"),
    ],
)
def test_snippet_errors(tmp_path: Path, text: str, message: str) -> None:
    (tmp_path / ".git").mkdir()
    doc = tmp_path / "self.md"
    doc.write_text(f"# Doc\n\n{text}\n", encoding="utf-8")
    with pytest.raises(SpecError) as info:
        read_source(doc)
    (issue,) = info.value.issues
    assert message in issue.message
    assert (issue.file, issue.line) == (doc, 3)


# ── commands, comments and options ────────────────────────────────────────────


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("ls\npwd\n", ["ls", "pwd"]),
        ("# only a comment\nls  # list\n", ["ls"]),
        ("echo 'a # b' \"c # d\" e#f\n", ["echo 'a # b' \"c # d\" e#f"]),
        ("cat <<-END\n\tx\n\tEND\nls\n", ["cat <<-END\n\tx\n\tEND", "ls"]),
        ("cat <<< here\nls\n", ["cat <<< here", "ls"]),
        ("while true; do\n  break\ndone\n", ["while true; do\n  break\ndone"]),
        ("{\n  echo a\n}\n", ["{\n  echo a\n}"]),
        ("echo ${HOME} $(pwd\n)\n", ["echo ${HOME} $(pwd\n)"]),
        ("make &&\n  make test\n", ["make &&\n  make test"]),
        ("echo 'multi\nline'\n", ["echo 'multi\nline'"]),
        (
            "case $1 in\n  a) echo a ;;\n  *) echo b ;;\nesac\n",
            ["case $1 in\n  a) echo a ;;\n  *) echo b ;;\nesac"],
        ),
        ("echo done\necho fi\n", ["echo done", "echo fi"]),
    ],
)
def test_shell_blocks_split_into_commands(code: str, expected: list[str]) -> None:
    assert [command.text for command in split_commands(code)] == expected


@pytest.mark.parametrize(
    ("code", "found"),
    [
        ("git clone <url>", ["<url>"]),
        ('git commit -m "<message>"', ["<message>"]),
        ("echo '<b>'", []),
        ("sort < input.txt", []),
        ("cat <<EOF\n<html>\nEOF", []),
    ],
)
def test_placeholders(code: str, found: list[str]) -> None:
    assert [name for command in split_commands(code) for name in command.placeholders] == found


def test_console_output_becomes_expect_output(tmp_path: Path) -> None:
    body = (
        "# Doc\n\n```console\n$ for i in 1 2; do\n>   echo $i\n> done\n1\n> 2\n\n"
        "$ true\n$ echo  hi  \nhi  \n```\n"
    )
    actions = expand(write_doc(tmp_path, body))[0]["actions"]
    runs = [action for action in actions if "run" in action]
    assert runs == [
        {"run": "for i in 1 2; do\n  echo $i\ndone", "expect_output": "1\n> 2"},
        {"run": "true"},
        {"run": "echo  hi", "expect_output": "hi"},
    ]


@pytest.mark.parametrize(
    ("info", "keys"),
    [('console {narratty="any-output"}', {}), ("console", {"check_output": False})],
)
def test_output_comparison_can_be_turned_off(tmp_path: Path, info: str, keys: dict[str, object]) -> None:
    doc = write_doc(tmp_path, f"# Doc\n\n```{info}\n$ date\nThu Jan  1\n```\n")
    assert expand(doc, **keys)[0]["actions"][0] == {"run": "date"}


def test_placeholder_in_a_command_to_run_is_an_error(tmp_path: Path) -> None:
    message, line = entry_error(tmp_path, "# Doc\n\n```bash\nls\ngit clone <repo-url>\n```\n")
    assert line == 5
    assert message.startswith("<repo-url> is a placeholder; write it as $REPO_URL")
    no_run = '# Doc\n\n```bash {narratty="no-run"}\ngit clone <repo-url>\n```\n'
    assert expand(write_doc(tmp_path, no_run))[0]["actions"][0] == {
        "run": ":",
        "show": "git clone <repo-url>",
    }


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ("<!-- narratty: speak hi -->\n", "unknown narratty comment 'speak'"),
        ('```bash {narratty="norun"}\nls\n```\n', "unknown narratty option 'norun'"),
        ('```yaml {title="a.yaml" narratty="no-run"}\na: 1\n```\n', "'no-run' only applies to shell"),
        ("<!-- narratty: overlay {text: [ -->\n", "overlay comment: invalid YAML"),
    ],
)
def test_comment_and_option_errors(tmp_path: Path, body: str, message: str) -> None:
    assert message in entry_error(tmp_path, "# Doc\n\n" + body)[0]


def test_unknown_override_id(tmp_path: Path) -> None:
    doc = write_doc(
        tmp_path,
        "# Doc\n\n## Setup\n\n```bash {#install}\nls\n```\n\n## Other\n\n```bash {#other}\npwd\n```\n",
    )
    with pytest.raises(EntryError) as info:
        expand(doc, overrides={"instal": {"fast": True}})
    assert (info.value.loc, info.value.message) == (
        ("overrides", "instal"),
        "no block 'instal' in the doc (did you mean 'install'?)",
    )
    with pytest.raises(EntryError, match="no block 'other' in the selected sections"):
        expand(doc, sections=["setup"], overrides={"other": {"fast": True}})


def test_override_on_a_file_block_changes_its_visible_scene(tmp_path: Path) -> None:
    doc = write_doc(tmp_path, '# Doc\n\n```toml {#cfg title="a.toml"}\nx = 1\n```\n')
    scenes = expand(doc, overrides={"cfg": {"narration": "The config."}})
    assert [(scene["id"], scene.get("narration")) for scene in scenes] == [
        ("doc-cfg-write", None),
        ("doc-cfg", "The config."),
    ]


@pytest.mark.parametrize(
    ("parts", "max_length", "expected"),
    [
        (["Environments", "Compose"], 50, "Environments › Compose"),
        (["Environments", "Compose files", "Services"], 30, "Environments › … › Services"),
        (["A", "B", "C", "D"], 9, "A › … › D"),
        (["Environments", "A very long section name"], 20, "Environments › A ve…"),
    ],
)
def test_breadcrumb_text(parts: list[str], max_length: int, expected: str) -> None:
    settings = HeadingOverlays(levels=4, breadcrumb=True, max_length=max(max_length, 10))
    assert breadcrumb_text(parts, settings.model_copy(update={"max_length": max_length})) == expected


def test_write_file_picks_a_free_delimiter() -> None:
    command = write_file("dir/my file.txt", "a\nNARRATTY_EOF\n")
    assert (
        command == "mkdir -p dir && cat > 'dir/my file.txt' <<'NARRATTY_EOF_'\na\nNARRATTY_EOF\nNARRATTY_EOF_"
    )


def test_notes_explain_every_part(tmp_path: Path) -> None:
    doc = write_doc(tmp_path, "# Doc\n\nSpoken.\n\n| a |\n|---|\n| b |\n\n```yaml\na: 1\n```\n")
    entry = MarkdownEntry(markdown=doc.name)
    notes = [(note.line, note.scene, note.what) for note in explain_entry(entry, doc, "all").notes]
    assert notes == [
        (3, "doc-1", "paragraph: spoken"),
        (5, None, "table: not part of the video"),
        (9, None, 'yaml block: left out (no title; add a title or narratty="show")'),
    ]
