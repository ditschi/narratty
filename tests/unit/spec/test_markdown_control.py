"""Markdown docs to scenes: per-block control comments and comment errors."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from narratty.render.script import build_script
from narratty.spec import SpecError
from narratty.spec.loader import parse_document
from narratty.spec.markdown import explain_entry
from narratty.spec.model import MarkdownEntry
from narratty.timeline import build_timeline
from tests.unit.spec.markdown_helpers import entry_error, expand, write_doc

# ── per-block control ─────────────────────────────────────────────────────────


def test_say_before_types_once_the_text_is_spoken(tmp_path: Path) -> None:
    body = "# Doc\n\nList it.\n\n<!-- narratty: run {say: before} -->\n```console\n$ ls\n```\n"
    (scene,) = expand(write_doc(tmp_path, body))
    assert scene["narration"] == "List it."
    assert scene["actions"] == [{"hold": "auto"}, {"run": "ls"}, {"wait": {"prompt": True}}]
    attribute = '# Doc\n\nList it.\n\n```console {narratty="say=before"}\n$ ls\n```\n'
    assert expand(write_doc(tmp_path, attribute)) == [{**scene, "source": "doc.md:5"}]


def test_the_entry_can_say_before_every_block(tmp_path: Path) -> None:
    body = (
        '# Doc\n\n```console\n$ pwd\n```\n\nList it.\n\n```console {narratty="say=during"}\n$ ls\n```\n\n'
        "Again.\n\n```console\n$ ls\n```\n"
    )
    scenes = expand(write_doc(tmp_path, body), say="before")
    assert [scene["actions"][0] for scene in scenes] == [{"run": "pwd"}, {"run": "ls"}, {"hold": "auto"}]


def test_say_after_speaks_the_text_after_the_block_once_it_has_run(tmp_path: Path) -> None:
    body = (
        "# Doc\n\nFirst this.\n\n<!-- narratty: run {say: after} -->\n```console\n$ ls\n```\n\n"
        "It lists the files.\n\n<!-- narratty: say And more. -->\n\n## Next\n\nOther text.\n"
    )
    scenes = expand(write_doc(tmp_path, body))
    assert [(scene["id"], scene.get("narration"), scene.get("narration_start")) for scene in scenes] == [
        ("doc-1", "First this.", None),
        ("doc-2", "It lists the files. And more.", "after_actions"),
        ("doc-next-1", "Other text.", None),
    ]
    assert scenes[1]["actions"] == [{"run": "ls"}, {"wait": {"prompt": True}}]


def test_say_after_without_text_after(tmp_path: Path) -> None:
    body = '# Doc\n\n```console {narratty="say=after"}\n$ ls\n```\n\n```console\n$ pwd\n```\n'
    scenes = expand(write_doc(tmp_path, body))
    assert [(scene["id"], scene.get("narration_start")) for scene in scenes] == [
        ("doc-1", None),
        ("doc-2", None),
    ]


def test_instead_shows_the_readers_command_and_runs_another(tmp_path: Path) -> None:
    body = (
        "# Doc\n\n```console {narratty=\"instead='pip install -e .'\"}\n$ pip install tally\nInstalled\n```\n"
    )
    (scene,) = expand(write_doc(tmp_path, body))
    assert scene["actions"] == [
        {"run": "pip install -e .", "show": "pip install tally"},
        {"wait": {"prompt": True}},
    ]
    comment = '# Doc\n\n<!-- narratty: run {instead: "pip install -e ."} -->\n'
    comment += "```console\n$ pip install <pkg>\n```\n"
    assert expand(write_doc(tmp_path, comment))[0]["actions"][0]["show"] == "pip install <pkg>", (
        "placeholders are fine"
    )


def test_lines_cut_the_output_on_screen_but_check_compares_all(tmp_path: Path) -> None:
    body = '# Doc\n\n```console {narratty="lines=2"}\n$ seq 9\n1\n...\n$ ls\n```\n'
    (scene,) = expand(write_doc(tmp_path, body))
    assert scene["actions"] == [
        {"run": "seq 9", "max_lines": 2, "expect_output": "1\n..."},
        {"wait": {"prompt": True}},
        {"run": "ls", "max_lines": 2},
        {"wait": {"prompt": True}},
    ]


def test_until_stops_a_long_running_command_before_the_prompt_wait(tmp_path: Path) -> None:
    body = (
        "# Doc\n\n<!-- narratty: run {until: Serving HTTP, timeout: 10s} -->\n"
        "```console\n$ cd site\n$ python -m http.server\n```\n"
    )
    (scene,) = expand(write_doc(tmp_path, body))
    assert scene["actions"] == [
        {"run": "cd site"},
        {"wait": {"prompt": True}},
        {"run": "python -m http.server"},
        {"wait": {"screen": "Serving HTTP", "timeout_ms": 10000}},
        {"ctrl_sequence": "C-c"},
        {"wait": {"prompt": True}},
    ]
    less = "# Doc\n\n<!-- narratty: run {until: README, then: q} -->\n```console\n$ less README.md\n```\n"
    assert expand(write_doc(tmp_path, less))[0]["actions"][1:3] == [
        {"wait": {"screen": "README", "timeout_ms": 30000}},
        {"key": "q"},
    ]


def test_run_options_in_the_plan(tmp_path: Path) -> None:
    body = '# Doc\n\n```console {narratty="instead=true lines=3 until=x"}\n$ make\n```\n'
    entry = MarkdownEntry.model_validate({"markdown": "doc.md"})
    (note,) = explain_entry(entry, write_doc(tmp_path, body), "all").notes
    assert note.what == (
        "console block: 1 command(s), shown, `true` runs instead, output cut after 3 lines, "
        "stopped once the screen matches /x/"
    )


@pytest.mark.parametrize(
    ("body", "message", "line"),
    [
        ("<!-- narratty: run {say: before} -->\nText.\n", "run comment: the next block is not a shell", 3),
        ("<!-- narratty: run {sai: before} -->\n```sh\nls\n```\n", "run comment: unknown key 'sai'", 3),
        (
            "<!-- narratty: run {say: later} -->\n```sh\nls\n```\n",
            "say must be one of before, during, after",
            3,
        ),
        ('```sh {narratty="then=C-d"}\nls\n```\n', "narratty attribute: then needs until", 3),
        ('```sh {narratty="lines=all"}\nls\n```\n', "lines must be a number of lines", 3),
        ('```sh {narratty="until=("}\nls\n```\n', "until is not a valid regular expression", 3),
        ('```sh {narratty="instead=true"}\nls\npwd\n```\n', "instead needs a block with one command", 3),
        ('```sh {narratty="no-run lines=3"}\nls\n```\n', "lines does not apply to no-run blocks", 3),
        ('```sh {narratty="hidden say=after"}\nls\n```\n', "say does not apply to hidden blocks", 3),
        ('```sh {narratty="speed=3"}\nls\n```\n', "unknown narratty option 'speed'", 3),
        ('```yaml {title="a.yaml" narratty="lines=3"}\na: 1\n```\n', "'lines=…' only applies to shell", 3),
    ],
)
def test_run_option_errors(tmp_path: Path, body: str, message: str, line: int) -> None:
    error, at = entry_error(tmp_path, "# Doc\n\n" + body)
    assert message in error
    assert at == line


def test_a_skipped_block_takes_its_run_comment_along(tmp_path: Path) -> None:
    body = "# Doc\n\n<!-- narratty: run {say: before} -->\n<!-- narratty: skip -->\n```sh\nls\n```\n\nText.\n"
    assert expand(write_doc(tmp_path, body))[0]["narration"] == "Text."


REAL = """\
# Doc

<!-- narratty: run {until: listening on, timeout: 5s} -->
```console
$ sh -c 'echo listening on 8000; sleep 60'
listening on 8000
...
```

```console {narratty="lines=2"}
$ seq 5
1
...
5
```

```console {narratty="no-run"}
$ rm -rf /
```

```console {narratty="instead='echo substituted'"}
$ pip install tally
```
"""


@pytest.mark.parametrize("unmask", [False, True], ids=["video", "check"])
def test_control_in_a_real_shell(tmp_path: Path, unmask: bool) -> None:
    from narratty.build import unmasked
    from narratty.render import exits, outputs
    from narratty.render.cast import ShellSetup, record

    (tmp_path / "doc.md").write_text(REAL, encoding="utf-8")
    spec = parse_document(
        "terminal: {typing_speed_ms: 1}\nend_card: false\nscenes:\n  - markdown: doc.md\n",
        tmp_path / "s.narratty.yaml",
    ).spec
    spec = unmasked(spec) if unmask else spec
    log = tmp_path / "exits.log"
    log.write_text("", encoding="utf-8")
    steps = build_script(spec, build_timeline(spec, {}), exit_log=log)
    cast = record(steps, terminal=spec.terminal, setup=ShellSetup(tmp_path, os.environ), title="T", fast=True)
    entries = exits.parse_log(log.read_text(encoding="utf-8"))
    assert [entry.status for entry in entries] == [130, 0, 0, 0], "the server is stopped with C-c"
    assert exits.problems(spec, entries) == []
    printed = {item.line: outputs.plain_lines(item.output, "$ ") for item in cast.submitted}
    if unmask:
        assert outputs.problems(spec, cast.submitted) == [], "check sees all of the output"
        assert printed["seq 5"] == ["1", "2", "3", "4", "5"]
    else:
        trimmed = next(lines for line, lines in printed.items() if "seq 5" in line)
        assert trimmed[1:] == ["1", "2", "... (3 more lines)"], "after the redrawn command line"
        assert not any("rm -rf" in line for line in printed if not line.startswith("sh -c"))


def test_clear_comment_clears_the_screen_with_the_next_scene(tmp_path: Path) -> None:
    body = "# Doc\n\nBefore.\n\n<!-- narratty: clear -->\n\n<!-- narratty: hidden\ncd /tmp\n-->\n\n"
    body += "After.\n\n```sh\nls\n```\n"
    scenes = expand(write_doc(tmp_path, body))
    assert [(scene["id"], scene.get("narration"), scene.get("actions", [])[:1]) for scene in scenes] == [
        ("doc-1", "Before.", []),
        ("doc-2", None, [{"run": "cd /tmp"}]),
        ("doc-3", "After.", [{"ctrl_sequence": "C-l"}]),
    ], "the hidden scene leaves it to the next visible one"


def test_clear_on_clears_at_each_section_with_its_heading_overlay(tmp_path: Path) -> None:
    body = (
        '# Doc\n\nIntro.\n\n## A\n\n### A1\n\nText.\n\n## B\n\n```sh {narratty="hidden"}\nls\n```\n\nMore.\n'
    )
    scenes = expand(write_doc(tmp_path, body), clear_on=2, heading_overlays=2)
    assert [(scene["id"], scene.get("actions")) for scene in scenes] == [
        ("doc-1", [{"overlay": {"text": "Doc", "style": "heading-1"}}]),  # nothing to clear yet
        ("doc-a1-1", [{"ctrl_sequence": "C-l"}, {"overlay": {"text": "A", "style": "heading-2"}}]),
        ("doc-b-1", [{"run": "ls"}, {"wait": {"prompt": True}}]),
        ("doc-b-2", [{"ctrl_sequence": "C-l"}, {"overlay": {"text": "B", "style": "heading-2"}}]),
    ]


def test_clear_comment_takes_no_value(tmp_path: Path) -> None:
    assert (
        entry_error(tmp_path, "# Doc\n\n<!-- narratty: clear all -->\n")[0]
        == "clear comment: takes no value, got 'all'"
    )


def test_yaml_errors_in_comments_hint_at_quoting(tmp_path: Path) -> None:
    from narratty.spec.loader import SCHEMA_HINT, SpecError, load_spec

    doc = tmp_path / "doc.md"
    doc.write_text("# Doc\n\n<!-- narratty: overlay {text: GET /orders/{id}} -->\n\n```bash\nls\n```\n")
    with pytest.raises(SpecError) as raised:
        load_spec(doc)
    assert "invalid YAML" in raised.value.message
    assert raised.value.hint and "Quote" in raised.value.hint and "schema" not in raised.value.hint
    doc.write_text("# Doc\n\n<!-- narratty: overlay {text: hi, colour: red} -->\n\n```bash\nls\n```\n")
    with pytest.raises(SpecError) as raised:
        load_spec(doc)
    assert raised.value.hint is None, "the schema lists YAML keys, not Markdown comments"
    assert SCHEMA_HINT not in raised.value.message


@pytest.mark.parametrize(
    ("comment", "overlay"),
    [
        ("not run: in this video", "not run: in this video"),
        ("{text: Hi, style: note}", {"text": "Hi", "style": "note"}),
        ("Plain text", "Plain text"),
        ("[a, b", "[a, b"),
    ],
)
def test_overlay_comment_text_may_contain_a_colon(tmp_path: Path, comment: str, overlay: object) -> None:
    body = f"# Doc\n\n<!-- narratty: overlay {comment} -->\nSaid.\n"
    (scene,) = expand(write_doc(tmp_path, body))
    assert scene["actions"][0] == {"overlay": overlay}


def test_markdown_errors_have_no_schema_hint(tmp_path: Path) -> None:
    doc = write_doc(tmp_path, "# Doc\n\n```bash\ngit clone <repo-url>\n```\n")
    with pytest.raises(SpecError) as info:
        expand(doc)
    assert "narratty schema" not in (info.value.hint or "")
