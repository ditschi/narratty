"""Tape generation."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from narratty.render.script import HelperPlacement
from narratty.render.tape import (
    FONT_FAMILY,
    VHS_SHELLS,
    TapeOptions,
    generate_tape,
    prompt_setup,
    quote_chunks,
    vhs_theme,
)
from narratty.spec.loader import parse_spec
from narratty.timeline import build_timeline

SPEC = """\
meta: {title: Demo}
terminal: {shell: zsh, prompt: "demo> ", theme: Nord, width: 800, height: 400, font_size: 18}
scenes:
  - id: setup
    hidden: true
    actions: [{type_command: "cd /srv"}, enter]
  - id: intro
    narration: Hello.
    actions:
      - type_command: "make build"
      - enter
      - hold: auto
      - wait: {screen: "built a/b", timeout_ms: 2000}
      - key: Down 2
      - ctrl_sequence: C-l
"""


def _tape(text: str = SPEC, audio: dict[str, int] | None = None) -> str:
    spec = parse_spec(text, Path("t.narratty.yaml"))
    return generate_tape(spec, build_timeline(spec, audio or {"intro": 2000}), Path("/out/v.mp4"))


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("ls -la", ['"ls -la"']),
        ('say "hi"', ["'say \"hi\"'"]),
        ('it\'s "x"', ['`it\'s "x"`']),
        ("a\"b'c`d", ["`a\"b'c`", '"`d"']),
    ],
)
def test_quote_chunks(text: str, expected: list[str]) -> None:
    chunks = quote_chunks(text)
    assert chunks == expected
    assert "".join(chunk[1:-1] for chunk in chunks) == text


def test_prompt_setup_per_shell() -> None:
    assert prompt_setup("bash", "it's> ") == "PS1='it'\\''s> '; clear"
    assert prompt_setup("fish", "$ ").startswith("function fish_prompt;")


def test_header_and_setup() -> None:
    lines = _tape().splitlines()
    assert lines[:10] == [
        '# narratty tape for "Demo"',
        'Output "/out/v.mp4"',
        "Set Shell zsh",
        "Set Width 800",
        "Set Height 400",
        "Set FontSize 18",
        f"Set FontFamily {json.dumps(FONT_FAMILY)}",
        'Set Theme "Nord"',
        "Set TypingSpeed 40ms",
        "Set Framerate 30",
    ]
    assert "Type@1ms \"PS1='demo> '; clear\"" in lines


def test_theme_colours_are_passed_as_json() -> None:
    term = parse_spec(
        "terminal: {theme: {background: '#455a64'}}\nscenes: [{id: a}]\n", Path("/t.yaml")
    ).terminal
    theme = json.loads(vhs_theme(term))
    assert theme["background"] == "#455a64"
    assert theme["foreground"] == "#f8f8f2", "unset colours are Dracula's"
    assert theme["brightMagenta"] == "#ff79c6"
    assert vhs_theme(parse_spec("scenes: [{id: a}]\n", Path("/t.yaml")).terminal) == '"Dracula"'


def test_scenes() -> None:
    tape = _tape()
    hidden = tape.split("# scene: setup (hidden)\n", 1)[1].split("\n\n", 1)[0].splitlines()
    assert hidden[0] == "Hide" and hidden[-1] == "Show"
    assert 'Type@40ms "cd /srv"' in hidden
    intro = tape.split("# scene: intro\n", 1)[1].split("\n\n", 1)[0].splitlines()
    assert intro == [
        'Type@40ms "make build"',
        "Enter@40ms",
        "Sleep 100ms",  # timing.pause_ms after each key
        "Sleep 1960ms",  # 2000 audio + 500 buffer - (10 chars + Enter) × 40 ms - 1 pause, before the hold
        "Wait+Screen@2000ms /built a\\/b/",
        "Down@40ms 2",
        "Sleep 100ms",
        "Ctrl+L",
        "Sleep 100ms",
    ]


def test_fill_goes_last_without_hold_auto() -> None:
    tape = _tape(
        "scenes:\n  - id: a\n    narration: Hi.\n    actions: [{type_command: ls}, enter]\n", {"a": 1000}
    )
    scene = tape.split("# scene: a\n", 1)[1].split("\n\n", 1)[0].splitlines()
    assert scene == ['Type@40ms "ls"', "Enter@40ms", "Sleep 100ms", "Sleep 1280ms"]
    assert tape.endswith("Sleep 1000ms\n")


def test_run_types_presses_enter_and_holds() -> None:
    tape = _tape("timing: {run_hold_ms: 700}\nscenes:\n  - id: a\n    actions: [{run: ls}, {run: pwd}]\n")
    scene = tape.split("# scene: a\n", 1)[1].split("\n\n", 1)[0].splitlines()
    assert scene == [
        'Type@40ms "ls"',
        "Enter@40ms",
        "Sleep 700ms",
        'Type@40ms "pwd"',
        "Enter@40ms",
        "Sleep 700ms",
    ]


def test_tape_is_byte_stable() -> None:
    assert _tape() == _tape()


def test_replayed_scenes_run_without_recording_or_markers() -> None:
    from narratty.render.tape import build_tape

    spec = parse_spec(SPEC, Path("t.narratty.yaml"))
    tape = build_tape(
        spec,
        build_timeline(spec, {"intro": 2000}),
        Path("/out/v.mp4"),
        TapeOptions(marks=Path("/w/marks"), replay_scenes=frozenset({"intro"})),
    )
    replay = tape.text.split("# scene: setup (hidden)", 1)[1].split("# cue: end", 1)[0]
    assert 'Type@40ms "make build"' in replay
    assert 'Screenshot "/w/marks/scene-intro.png"' not in replay
    assert replay.count("Hide") == replay.count("Show") == 2


def test_replay_does_not_show_nested_hidden_steps() -> None:
    from narratty.render.tape import build_tape

    spec = parse_spec(
        "scenes:\n  - id: a\n    actions: [{diff: true}]\n  - id: b\n    actions: [{run: pwd}]\n",
        Path("t.narratty.yaml"),
    )
    tape = build_tape(
        spec, build_timeline(spec, {}), Path("/out/v.mp4"), TapeOptions(replay_scenes=frozenset({"a"}))
    )
    replay = tape.text.split("\n\n", 2)[2].split("# scene: b", 1)[0]
    assert replay.count("Hide") == 1
    assert replay.count("Show") == 1


def _card_tape(end_card: str, python: str = "/opt/py 3/bin/python") -> str:
    spec = parse_spec(SPEC + f"end_card: {end_card}\n", Path("t.narratty.yaml"))
    return generate_tape(
        spec, build_timeline(spec, {"intro": 2000}), Path("/out/v.mp4"), TapeOptions(python=python)
    )


def test_end_card_is_drawn_hidden_and_then_held() -> None:
    tape = _card_tape("{enabled: true, duration_ms: 2500}")
    card = tape.split("# end card\n", 1)[1].splitlines()
    assert card[0] == "Hide"
    assert card[1] == "Type@1ms \"PS1=''; clear; '/opt/py 3/bin/python' -m narratty.end_card\""
    assert card[2:] == ["Enter@1ms", "Wait+Screen@30000ms /Created with narratty/", "Show", "Sleep 2500ms"]
    assert tape.index("Sleep 1000ms\n\n# end card") > 0, "after the tail"


def test_end_card_without_qr() -> None:
    assert "-m narratty.end_card --no-qr" in _card_tape("{enabled: true, qr: false}")


@pytest.mark.parametrize("end_card", ["false", "{duration_ms: 3000}"])
def test_no_end_card_unless_enabled(end_card: str) -> None:
    assert "end card" not in _card_tape(end_card)


def test_timelapse_scenes_get_markers() -> None:
    spec = parse_spec(
        """\
scenes:
  - id: setup
    hidden: true
    actions: [{type_command: "cd /srv"}, enter]
  - id: pull
    timelapse: 8
    actions: [{wait: {screen: done, timeout_ms: 600000}}]
""",
        Path("t.narratty.yaml"),
    )
    timeline = build_timeline(spec, {})
    tape = generate_tape(spec, timeline, Path("/out/v.mp4"), TapeOptions(marks=Path("/w/marks")))
    assert "# scene: pull (timelapse ×8)" in tape
    assert 'Screenshot "/w/marks/scene-pull.png"' in tape
    assert 'Screenshot "/w/marks/end-pull.png"' in tape
    assert "scene-setup" not in tape, "hidden scenes are not recorded, so get no marker"
    assert 'Screenshot "/w/marks/cue-end.png"' in tape, "cues are located like scene starts"
    assert "Screenshot" not in generate_tape(spec, timeline, Path("/out/v.mp4"))


def test_wait_for_the_prompt() -> None:
    tape = _tape(
        SPEC.replace('{screen: "built a/b", timeout_ms: 2000}', "{prompt: true, timeout_ms: 600000}")
    )
    assert "Wait+Line@600000ms /(?:^|\\S)demo>\\s*$/" in tape.splitlines()


def test_wait_needs_one_condition() -> None:
    from narratty.spec.model import WaitSpec

    with pytest.raises(ValueError, match="either screen or prompt"):
        WaitSpec()
    with pytest.raises(ValueError, match="either screen or prompt"):
        WaitSpec(screen="x", prompt=True)


FAST_SCENES = """\
timing: {{lead_in_ms: 0, tail_ms: 0, narration_buffer_ms: 0}}
end_card: false
scenes:
  - id: slow
    {slow}
    narration: Hello.
    actions: [{{run: ls}}]
  - id: quick
    {quick}
    narration: Hello.
    actions: [{{run: ls}}]
"""


@pytest.mark.parametrize(
    ("fast", "slow", "quick", "shortened"),
    [
        (True, "", "", ["slow", "quick"]),
        (True, "fast: false", "", ["quick"]),
        (False, "", "fast: true", ["quick"]),
        (False, "", "", []),
    ],
)
def test_a_scene_overrides_fast(fast: bool, slow: str, quick: str, shortened: list[str]) -> None:
    from narratty.render.tape import build_tape

    spec = parse_spec(FAST_SCENES.format(slow=slow, quick=quick), Path("t.narratty.yaml"))
    timeline = build_timeline(spec, {"slow": 3000, "quick": 3000})
    tape = build_tape(spec, timeline, Path("/out/v.mp4"), TapeOptions(fast=fast))
    assert [pause.scene_id for pause in tape.pauses] == shortened
    assert ("Set CursorBlink false" in tape.text) == bool(shortened)


# VHS's `Set Shell` accepts only these (charmbracelet/vhs shell.go); kept separate from
# VHS_SHELLS so a change there does not silently pass.
VHS_ACCEPTS = {"bash", "zsh", "fish", "powershell", "pwsh", "cmd", "nu", "osh", "xonsh"}
LAYOUTS = ["plain", "editor"]
PLACEMENTS = {
    "local": HelperPlacement(),
    "bridged": HelperPlacement(bridged=True),
    "editor-bridge": HelperPlacement(terminal="docker exec -it env bash"),
}


def _set_shell(tape: str) -> str:
    return next(line for line in tape.splitlines() if line.startswith("Set Shell "))[len("Set Shell ") :]


def _terminal_tape(shell: str, layout: str, placement: HelperPlacement) -> str:
    terminal = f"terminal: {{shell: {shell}, layout: {layout}}}\n"
    text = f"meta: {{title: Demo}}\n{terminal}scenes: [{{id: a, narration: Hi.}}]\n"
    spec = parse_spec(text, Path("t.narratty.yaml"))
    return generate_tape(
        spec, build_timeline(spec, {"a": 1000}), Path("/out/v.mp4"), TapeOptions(placement=placement)
    )


@pytest.mark.parametrize("shell", ["bash", "zsh", "fish", "sh"])
@pytest.mark.parametrize("layout", LAYOUTS)
@pytest.mark.parametrize("where", PLACEMENTS)
def test_vhs_accepts_the_shell(shell: str, layout: str, where: str) -> None:
    assert _set_shell(_terminal_tape(shell, layout, PLACEMENTS[where])) in VHS_ACCEPTS
    assert VHS_SHELLS == VHS_ACCEPTS


def test_editor_bridge_records_from_bash() -> None:
    tape = _terminal_tape("zsh", "editor", PLACEMENTS["editor-bridge"])
    assert _set_shell(tape) == "bash"
    assert 'Type@1ms "exec ' not in tape


def test_sh_starts_from_bash() -> None:
    tape = _tape(SPEC.replace("shell: zsh", "shell: sh"))
    lines = tape.splitlines()
    assert _set_shell(tape) == "bash"
    start = lines.index('Type@1ms "exec sh"')
    assert lines[start - 1] == "Hide" and start < lines.index("Type@1ms \"PS1='demo> '; clear\"")
