"""Markdown docs to scenes: images, browser comments, pauses and tables."""

from __future__ import annotations

from pathlib import Path

import pytest

from narratty.render import browser
from narratty.render.overlays import planned_times
from narratty.render.script import build_script
from narratty.spec.markdown import explain_entry
from narratty.spec.model import MarkdownEntry, Spec
from narratty.timeline import build_timeline
from tests.unit.spec.markdown_helpers import FIXTURES, SAFETY, entry_error, expand, slides_of, write_doc

# ── images ────────────────────────────────────────────────────────────────────


def _image_doc(tmp_path: Path, body: str) -> Path:
    (tmp_path / "pic.png").write_bytes((FIXTURES / "image.png").read_bytes())
    return write_doc(tmp_path, "# Doc\n\n" + body)


def test_an_image_shows_with_the_text_around_it(tmp_path: Path) -> None:
    doc = _image_doc(tmp_path, "Before.\n\n![A picture](pic.png)\n\nAfter.\n\n## Next\n\nNext text.\n")
    first, second = expand(doc)
    assert first["narration"] == "Before. After."
    (action,) = first["actions"]
    assert action["slide"]["image"].startswith("data:image/png;base64,")
    assert "actions" not in second


def test_an_image_never_covers_commands(tmp_path: Path) -> None:
    doc = _image_doc(tmp_path, "Look.\n\n![A picture](pic.png)\n\n```bash\nls\n```\n")
    image, command = expand(doc)
    assert [next(iter(action)) for action in image["actions"]] == ["slide"]
    assert command["actions"][0] == {"run": "ls"}
    assert "narration" not in command


def test_an_image_without_text_is_held(tmp_path: Path) -> None:
    (scene,) = expand(_image_doc(tmp_path, "![A picture](pic.png)\n"))
    assert scene["actions"][-1] == {"hold": 3000}


@pytest.mark.parametrize(
    ("body", "keys", "what"),
    [
        ("![x](pic.png)\n", {"images": False}, "image: left out (images: false)"),
        ("![x](https://example.com/a.png)\n", {}, "image: left out (not a local file)"),
        ("![x](notes.pdf)\n", {}, "image: left out (.pdf files are not shown)"),
        ("<!-- narratty: skip -->\n![x](pic.png)\n", {}, "image: left out by a skip comment"),
    ],
)
def test_images_left_out(tmp_path: Path, body: str, keys: dict[str, object], what: str) -> None:
    doc = _image_doc(tmp_path, body)
    entry = MarkdownEntry.model_validate({"markdown": doc.name, **keys})
    expansion = explain_entry(entry, doc, "all")
    assert expansion.scenes == []
    assert what in [note.what for note in expansion.notes]


def test_missing_image_is_an_error(tmp_path: Path) -> None:
    message, line = entry_error(tmp_path, "# Doc\n\n![x](missing.png)\n")
    assert (message, line) == ("image not found: missing.png", 3)


# ── browser comments ──────────────────────────────────────────────────────────

COMPOSE = (
    "Intro text.\n\n"
    "<!-- narratty: browser {scroll: auto, duration_ms: 6s} -->\n"
    "The [Compose file reference](https://docs.docker.com/compose/) lists every key.\n\n"
    "More about it.\n\n"
    "```bash\nls\n```\n"
)


def test_browser_comment_opens_the_first_link(tmp_path: Path) -> None:
    intro, page, command = expand(write_doc(tmp_path, "# Doc\n\n" + COMPOSE))
    assert intro["narration"] == "Intro text."
    assert page["narration"] == "The Compose file reference lists every key. More about it."
    assert page["actions"] == [
        {"browser": {"url": "https://docs.docker.com/compose/", "scroll": "auto", "duration_ms": "6s"}}
    ]
    assert command["actions"][0] == {"run": "ls"}, "the page never covers commands"


@pytest.mark.parametrize(
    ("options", "url"),
    [
        ("{link: 2}", "https://b.example/"),
        ('{link: "First"}', "https://a.example/"),
        ("https://c.example/", "https://c.example/"),
    ],
)
def test_browser_comment_picks_a_link(tmp_path: Path, options: str, url: str) -> None:
    body = f"# Doc\n\n<!-- narratty: browser {options} -->\nSee [First](https://a.example/) and [Second](https://b.example/).\n"
    (scene,) = expand(write_doc(tmp_path, body))
    assert scene["actions"][0]["browser"]["url"] == url


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ("<!-- narratty: browser -->\nNo link here.\n", "the next paragraph has no link"),
        ("<!-- narratty: browser -->\n## Heading\n", "the next paragraph has no link"),
        ("<!-- narratty: browser {link: 3} -->\n[a](https://a.example/)\n", "the paragraph has 1 link(s)"),
        (
            "<!-- narratty: browser {link: Fist} -->\n[First](https://a.example/)\n",
            "no link 'Fist' (did you mean 'First'?)",
        ),
        ("<!-- narratty: browser -->\nSee [spec](spec.md).\n", "set site_url in mkdocs.yml"),
    ],
)
def test_browser_comment_errors(tmp_path: Path, body: str, message: str) -> None:
    (tmp_path / ".git").mkdir()
    text, line = entry_error(tmp_path, "# Doc\n\n" + body)
    assert message in text
    assert line == 3


def test_relative_links_open_the_published_page(tmp_path: Path) -> None:
    (tmp_path / "mkdocs.yml").write_text("site_url: https://example.org/docs/\n", encoding="utf-8")
    guide = tmp_path / "docs" / "guide"
    guide.mkdir(parents=True)
    doc = guide / "intro.md"
    doc.write_text(
        "# Intro\n\n<!-- narratty: browser -->\nSee [overlays](../spec.md#overlays).\n\n"
        "<!-- narratty: browser -->\nOr [home](../index.md) and [here](#intro).\n",
        encoding="utf-8",
    )
    first, second = expand(doc)
    assert first["actions"][0]["browser"]["url"] == "https://example.org/docs/spec/#overlays"
    assert second["actions"][0]["browser"]["url"] == "https://example.org/docs/"


def test_fingerprint_follows_what_the_video_shows(tmp_path: Path) -> None:
    from narratty.spec.compile import fingerprint

    doc = write_doc(tmp_path, "# Doc\n\nSay this.\n\n```bash\nls\n```\n")
    spec = tmp_path / "demo.narratty.yaml"
    spec.write_text("scenes:\n  - markdown: doc.md\n", encoding="utf-8")
    first = fingerprint(spec)
    doc.write_text(
        "# Doc\n\n\n\nSay this.\n<!-- a comment -->\n\n```bash\nls  # typed? no\n```\n", encoding="utf-8"
    )
    assert fingerprint(spec) == first, "moved lines, comments and dropped shell comments change nothing"
    doc.write_text("# Doc\n\nSay this.\n\n```console\n$ ls\nREADME.md\n```\n", encoding="utf-8")
    assert fingerprint(spec) == first, "the output a console block shows is not typed"
    doc.write_text("# Doc\n\nSay that.\n\n```bash\nls\n```\n", encoding="utf-8")
    assert fingerprint(spec) != first


# ── pauses ──────────────────────────────────────────────────────────────────────────────


def test_pause_ends_the_scene_and_holds(tmp_path: Path) -> None:
    doc = write_doc(
        tmp_path,
        "# Doc\n\nFirst.\n\n<!-- narratty: pause 800ms -->\n\nSecond.\n\n"
        "<!-- narratty: pause -->\nThird.\n\n```bash\nls\n```\n",
    )
    scenes = expand(doc)
    assert [(s["id"], s.get("narration"), s.get("actions")) for s in scenes] == [
        ("doc-1", "First.", None),
        ("doc-2", None, [{"hold": 800}]),
        ("doc-3", "Second.", None),
        ("doc-4", "Third.", [{"run": "ls"}, {"wait": {"prompt": True}}]),
    ]
    notes = [note.what for note in explain_entry(MarkdownEntry(markdown=doc.name), doc, "all").notes]
    assert "pause comment: 800 ms of silence" in notes
    assert "pause comment: the scene ends here" in notes


def test_pause_needs_a_duration(tmp_path: Path) -> None:
    message, line = entry_error(tmp_path, "# Doc\n\n<!-- narratty: pause soon -->\n")
    assert (message, line) == ("pause comment: expected a duration such as 800ms or 1.5s, got 'soon'", 3)


# ── tables ──────────────────────────────────────────────────────────────────────────────


def test_table_rows_are_spoken_one_by_one(tmp_path: Path) -> None:
    doc = write_doc(tmp_path, "# Doc\n\nThe risks.\n\n<!-- narratty: table -->\n" + SAFETY + "\nAfter.\n")
    intro, first, second, after = expand(doc)
    assert intro["narration"] == "The risks."
    assert first["narration"] == "Hazard: Pinch point. Severity: high. Mitigation: Keep the guard closed."
    assert second["narration"] == "Hazard: Hot surface. Mitigation: Wear gloves always."
    assert (first["source"], second["source"]) == ("doc.md:8", "doc.md:9")
    (slide,) = slides_of(second)
    assert slide["highlight"] == 2
    assert slide["table"]["header"] == ["Hazard", "Severity", "Mitigation"]
    assert slide["table"]["rows"][1] == ["Hot surface", "", "Wear `gloves` <b>always</b>"]
    assert slides_of(first)[0]["table"] is slide["table"], "one table, shared by the row slides"
    assert after["narration"] == "After."
    assert "actions" not in after, "the table is gone after its rows"


def test_table_highlights_follow_each_row_narration(tmp_path: Path) -> None:
    doc = write_doc(tmp_path, "# Doc\n\n<!-- narratty: table -->\n" + SAFETY)
    first, second = expand(doc)
    scenes = [{key: value for key, value in scene.items() if key != "source"} for scene in (first, second)]
    spec = Spec.model_validate({"timing": {"narration_buffer_ms": 250}, "end_card": False, "scenes": scenes})
    audio_ms = {str(first["id"]): 1800, str(second["id"]): 2400}
    timeline = build_timeline(spec, audio_ms)
    times = planned_times(build_script(spec, timeline))

    views = browser.schedule(spec, times)
    assert [view.slide.highlight for view in views if view.slide is not None] == [1, 2]
    for scene in spec.scenes:
        view = next(view for view in views if view.scene_id == scene.id)
        timing = timeline.scene(scene.id)
        assert view.start_ms == timing.start_ms
        assert view.end_ms == timing.start_ms + audio_ms[scene.id] + spec.timing.narration_buffer_ms


def test_table_template_pause_and_look(tmp_path: Path) -> None:
    comment = (
        '<!-- narratty: table {say: "{hazard}: {Mitigation}", pause: 500ms, title: Risks, rows: 1} -->\n'
    )
    first, second = expand(write_doc(tmp_path, "# Doc\n\n" + comment + SAFETY))
    assert first["narration"] == "Pinch point: Keep the guard closed"
    assert [next(iter(action)) for action in first["actions"]] == ["slide", "hold"]
    assert first["actions"][1] == {"hold": 500}
    assert first["narration_start"] == "after_actions"
    assert {key: slides_of(second)[0][key] for key in ("title", "rows", "highlight")} == {
        "title": "Risks",
        "rows": 1,
        "highlight": 2,
    }


def test_table_say_list_pairs_custom_voiceover_with_row_highlights(tmp_path: Path) -> None:
    comment = "<!-- narratty: table {say: ['We guard against pinching.', 'Avoid hot surfaces.']} -->\n"
    first, second = expand(write_doc(tmp_path, "# Doc\n\n" + comment + SAFETY))
    assert first["narration"] == "We guard against pinching."
    assert second["narration"] == "Avoid hot surfaces."
    assert slides_of(first)[0]["highlight"] == 1
    assert slides_of(second)[0]["highlight"] == 2


def test_tables_without_a_comment_stay_out(tmp_path: Path) -> None:
    assert expand(write_doc(tmp_path, "# Doc\n\n" + SAFETY)) == []


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ("<!-- narratty: table -->\nNo table.\n", "table comment: the next block is not a table"),
        ("<!-- narratty: table -->\n", "table comment: the next block is not a table"),
        (
            "<!-- narratty: table {say: '{Hazzard}'} -->\n" + SAFETY,
            "no column 'Hazzard' (did you mean 'Hazard'?)",
        ),
        (
            "<!-- narratty: table {say: ['First row only']} -->\n" + SAFETY,
            "table comment: say has 1 phrase(s) for 2 row(s)",
        ),
        ("<!-- narratty: table {speak: x} -->\n" + SAFETY, "table comment: unknown key 'speak'"),
        ("<!-- narratty: table {pause: soon} -->\n" + SAFETY, "table comment: pause: expected a duration"),
        ("<!-- narratty: table -->\n| a | b |\n|---|---|\n", "table comment: the table has no rows"),
    ],
)
def test_table_comment_errors(tmp_path: Path, body: str, message: str) -> None:
    text, line = entry_error(tmp_path, "# Doc\n\n" + body)
    assert message in text
    assert line == 3


def test_inline_code_reaches_the_lexicon(tmp_path: Path) -> None:
    from narratty.tts.lexicon import Entry, Lexicon

    (scene,) = expand(write_doc(tmp_path, "# Doc\n\nInstall `uv` and check the `SHA256` sum.\n"))
    lexicon = Lexicon([Entry("uv", "you vee", "spec"), Entry("SHA256", "shah two fifty six", "spec")])
    assert lexicon.apply(str(scene["narration"])) == "Install you vee and check the shah two fifty six sum."
