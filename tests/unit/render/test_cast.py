"""The asciicast recorder, with a real shell in a pseudo-terminal."""

from __future__ import annotations

import json
import os
import shutil
import sys
import time
from pathlib import Path

import pytest

from narratty.errors import RenderError
from narratty.render.cast import ScreenText, ShellSetup, ctrl_char, record, terminal_size
from narratty.render.script import build_script
from narratty.spec.loader import parse_spec
from narratty.spec.model import Terminal
from narratty.timeline import build_timeline

SPEC = """\
timing: {lead_in_ms: 100, tail_ms: 100, narration_buffer_ms: 0}
terminal: {typing_speed_ms: 5}
end_card: false
scenes:
  - id: setup
    hidden: true
    actions: [{type_command: "HIDDEN=secret; sleep 0.3"}, enter]
  - id: greet
    narration: Hello.
    actions:
      - type_command: "printf 'x%sy\\\\n' 42"
      - enter
      - wait: {screen: "x42y", timeout_ms: 3000}
"""


def _record(text: str, tmp_path: Path, audio_ms: int = 200) -> tuple[list[list[object]], dict[str, int], int]:
    spec = parse_spec(text, tmp_path / "t.narratty.yaml")
    timeline = build_timeline(spec, {"greet": audio_ms})
    recording = record(
        build_script(spec, timeline),
        terminal=spec.terminal,
        setup=ShellSetup(tmp_path, os.environ),
        title="T",
    )
    lines = recording.cast.splitlines()
    header = json.loads(lines[0])
    assert header["version"] == 2 and header["title"] == "T"
    assert (header["width"], header["height"]) == terminal_size(spec.terminal)
    return [json.loads(line) for line in lines[1:]], recording.scene_starts_ms, recording.duration_ms


def test_record_plays_the_script(tmp_path: Path) -> None:
    events, starts, duration = _record(SPEC, tmp_path)
    output = "".join(str(e[2]) for e in events if e[1] == "o")
    assert "x42y" in output
    assert ["m", "greet"] in [e[1:] for e in events], "visible scenes become markers"
    assert list(starts) == ["greet"]
    assert 100 <= starts["greet"] < 250, "hidden time is not recorded"
    assert float(str(events[-1][0])) * 1000 == pytest.approx(duration, abs=1), (
        "the last event sets the length"
    )
    times = [float(str(e[0])) for e in events]
    assert times == sorted(times)


def test_hidden_output_arrives_at_once(tmp_path: Path) -> None:
    events, _, _ = _record(SPEC, tmp_path)
    hidden = [e for e in events if "HIDDEN=secret" in str(e[2])]
    assert len(hidden) == 1, "hidden typing arrives in one event"
    assert "clear" in str(hidden[0][2]), "including the clear that ends the hidden scene"


def test_wait_times_out(tmp_path: Path) -> None:
    spec = SPEC.replace('screen: "x42y", timeout_ms: 3000', 'screen: "never", timeout_ms: 200')
    with pytest.raises(RenderError, match="/never/"):
        _record(spec, tmp_path)


def test_terminal_size_follows_pixels_and_font() -> None:
    assert terminal_size(Terminal()) == (81, 21)
    assert terminal_size(Terminal(width=1200, font_size=11)) == (163, 43)
    assert terminal_size(Terminal(width=100, height=100)) == (20, 5)


def test_ctrl_char() -> None:
    assert ctrl_char("C") == "\x03"
    assert ctrl_char("l") == "\x0c"


def test_screen_text_strips_escapes_and_follows_clears() -> None:
    screen = ScreenText(rows=2)
    screen.feed("old\r\n\x1b[H\x1b[2J\x1b[32mgreen\x1b[0m\x1b]0;title\x07\r\n")
    assert screen.text == "green\n"
    screen.feed("ab\bc\r\nlast")
    assert screen.text == "ac\nlast", "backspace erases, only the last rows count"


def test_screen_text_follows_carriage_returns_and_line_erases() -> None:
    """zsh's PROMPT_SP: `%`, spaces, carriage returns, then the prompt and erase-line."""
    screen = ScreenText(rows=3)
    screen.feed("hi\r\n\x1b[7m%\x1b[27m" + " " * 79 + "\r \r\r\x1b[J$ \x1b[K")
    assert screen.lines == ["hi", "$ "]
    screen.feed("\r 50%\r100%")
    assert screen.lines[-1] == "100%", "a progress line is redrawn in place"


def test_diff_shows_what_the_demo_changed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NARRATTY_DIFF_BASE", str(tmp_path / "base"))
    monkeypatch.setenv("PATH", f"{Path(shutil.which('git') or 'git').parent}:{os.defpath}")  # no delta or bat
    (tmp_path / "app.txt").write_text("old\n", encoding="utf-8")
    spec = """\
timing: {lead_in_ms: 0, tail_ms: 100, narration_buffer_ms: 0}
terminal: {typing_speed_ms: 5}
end_card: false
scenes:
  - id: greet
    narration: Change it.
    actions:
      - type_command: "echo new > app.txt"
      - enter
      - diff
      - wait: {screen: "\\\\+new", timeout_ms: 5000}
"""
    events, _, _ = _record(spec, tmp_path)
    output = "".join(str(e[2]) for e in events if e[1] == "o")
    assert "-old" in output and "+new" in output


def test_timelapse_scene_is_sped_up_and_held_for_its_narration(tmp_path: Path) -> None:
    spec = parse_spec(
        """\
timing: {lead_in_ms: 0, tail_ms: 0, narration_buffer_ms: 0}
terminal: {typing_speed_ms: 1}
end_card: false
scenes:
  - id: start
    actions: [{type_command: "sleep 2; echo fin''ished"}, enter]
  - id: fast
    timelapse: 8
    narration: Sped up.
    actions: [{wait: {screen: "finished", timeout_ms: 5000}}]
  - id: next
    actions: [{hold: 50}]
""",
        tmp_path / "t.narratty.yaml",
    )
    timeline = build_timeline(spec, {"fast": 600})
    recording = record(
        build_script(spec, timeline),
        terminal=spec.terminal,
        setup=ShellSetup(tmp_path, os.environ),
        title="T",
    )
    starts = recording.scene_starts_ms
    assert starts["next"] - starts["fast"] >= 590, "held until the narration ends"
    assert recording.narration_offsets_ms == {"fast": 0}
    assert recording.duration_ms < 1500, "2 s of waiting took about 0.25 s"


FAST_SPEC = """\
timing: {lead_in_ms: 0, tail_ms: 0, narration_buffer_ms: 0}
terminal: {typing_speed_ms: 5}
end_card: false
scenes:
  - id: greet
    narration: Hello.
    actions:
      - type_command: "sleep 1; echo late"
      - enter
  - id: after
    actions: [{type_command: "echo next"}, enter]
"""


def _record_timed(
    tmp_path: Path, spec_text: str = FAST_SPEC
) -> tuple[list[list[object]], dict[str, int], float]:
    spec = parse_spec(spec_text, tmp_path / "t.narratty.yaml")
    # A long pause, so a slow start-up (macOS runners, parallel CI workers: a Python program
    # took over 6 s to switch to raw mode) stays well inside what is skipped.
    timeline = build_timeline(spec, {"greet": 15000})
    started = time.monotonic()
    recording = record(
        build_script(spec, timeline),
        terminal=spec.terminal,
        setup=ShellSetup(tmp_path, os.environ),
        title="T",
        fast=True,
    )
    events = [json.loads(line) for line in recording.cast.splitlines()[1:]]
    return events, recording.scene_starts_ms, time.monotonic() - started


def _when(events: list[list[object]], text: str) -> float:
    return next(float(str(e[0])) for e in events if e[1] == "o" and text in str(e[2]))


def test_fast_skips_still_pauses_but_waits_for_running_commands(tmp_path: Path) -> None:
    events, starts, wall = _record_timed(tmp_path)
    assert _when(events, "late") >= 1.0, "a silent command is waited for, not skipped"
    assert starts["after"] >= 14950, "the clock moves on as if it had waited"
    assert _when(events, "next") * 1000 >= starts["after"] - 1
    assert wall < starts["after"] / 1000 - 0.5, "the rest of the pause is not waited out"


# Waits for one key in raw mode, like an editor or pager.
RAW_KEY = (
    "import sys, termios, tty; old = termios.tcgetattr(0); tty.setraw(0); sys.stdin.read(1); "
    "termios.tcsetattr(0, termios.TCSADRAIN, old); print('bye')"
)


def test_fast_skips_pauses_of_interactive_programs(tmp_path: Path) -> None:
    command = f"{sys.executable} -c {json.dumps(RAW_KEY)}"
    spec = FAST_SPEC.replace('"sleep 1; echo late"', json.dumps(command))
    spec = spec.replace('{type_command: "echo next"}, enter', "{type_command: q}")
    events, starts, wall = _record_timed(tmp_path, spec)
    assert _when(events, "bye") * 1000 >= starts["after"] - 1, "the program waited for the next scene's key"
    assert wall < starts["after"] / 1000 - 0.5, "a program waiting for keys counts as still"


def test_wait_for_the_prompt(tmp_path: Path) -> None:
    spec = SPEC.split("  - id: greet")[0] + (
        "  - id: greet\n    narration: Hello.\n    actions:\n"
        "      - type_command: 'sleep 0.5; printf \"do%se\\\\n\" n'\n      - enter\n"
        "      - wait: {prompt: true, timeout_ms: 3000}\n"
    )
    events, _, _ = _record(spec, tmp_path, audio_ms=10)
    output = "".join(str(e[2]) for e in events if e[1] == "o")
    assert "done" in output, "recorded until the command had finished"


def _prompt_scene(command: str, extra: str = "") -> str:
    return SPEC.split("  - id: greet")[0] + (
        "  - id: greet\n    narration: Hello.\n    actions:\n"
        f"      - type_command: {json.dumps(command)}\n      - enter\n{extra}"
        "      - wait: {prompt: true, timeout_ms: 2000}\n"
    )


def test_wait_for_the_prompt_after_output_without_a_newline(tmp_path: Path) -> None:
    """`printf '{"a":1}'` and `curl -s` leave the prompt right after their output."""
    events, _, _ = _record(_prompt_scene("""printf '{"a":1}'"""), tmp_path, audio_ms=10)
    assert '{"a":1}' in "".join(str(e[2]) for e in events if e[1] == "o")


def test_wait_for_the_prompt_after_late_background_output(tmp_path: Path) -> None:
    """A background job printing after the prompt leaves an empty cursor line."""
    spec = _prompt_scene("(sleep 0.2; echo late) &", "      - hold: 600\n")
    events, _, _ = _record(spec, tmp_path, audio_ms=10)
    assert "late" in "".join(str(e[2]) for e in events if e[1] == "o")


def test_prompt_timeouts_name_the_scene_and_no_pattern(tmp_path: Path) -> None:
    with pytest.raises(RenderError) as raised:
        _record(_prompt_scene("sleep 5").replace("timeout_ms: 2000", "timeout_ms: 300"), tmp_path)
    assert "in scene 'greet'" in raised.value.message
    assert raised.value.scene == "greet"
    assert raised.value.hint is not None and "pattern" not in raised.value.hint


@pytest.mark.parametrize("shell", ["bash", "zsh"])
def test_check_sees_the_prompt_in_real_shells(shell: str, tmp_path: Path) -> None:
    """zsh redraws its prompt after carriage returns (PROMPT_SP); the wait must follow."""
    if not shutil.which(shell):
        pytest.skip(f"{shell} is not installed")
    spec = _prompt_scene("echo hi").replace("terminal: {", f"terminal: {{shell: {shell}, ")
    events, _, _ = _record(spec, tmp_path, audio_ms=10)
    assert "hi" in "".join(str(e[2]) for e in events if e[1] == "o")
    spec = _prompt_scene("""printf '{"a":1}'""").replace("terminal: {", f"terminal: {{shell: {shell}, ")
    _record(spec, tmp_path, audio_ms=10)


def test_record_measures_how_long_each_command_ran(tmp_path: Path) -> None:
    spec = parse_spec(
        "end_card: false\ntiming: {lead_in_ms: 0, tail_ms: 0, run_hold_ms: 1000}\n"
        "terminal: {typing_speed_ms: 5}\nscenes:\n  - id: a\n    actions:\n"
        "      - run: sleep 0.6\n      - run: 'true'\n      - run: sleep 5\n      - ctrl_sequence: C-c\n"
        "      - run: echo done\n",
        tmp_path / "t.narratty.yaml",
    )
    recording = record(
        build_script(spec, build_timeline(spec, {})),
        terminal=spec.terminal,
        setup=ShellSetup(tmp_path, os.environ),
        title="T",
    )
    took = {line: ms for line, ms in recording.took_ms if line}
    assert took["sleep 0.6"] is not None and 550 <= took["sleep 0.6"] < 3000
    assert took["true"] is not None and took["true"] < 500
    assert took["sleep 5"] is None, "stopped with C-c, so not measured"


@pytest.mark.skipif(
    not Path("/proc/self/task").is_dir(), reason="finding commands without job control reads /proc (Linux)"
)
def test_record_measures_commands_without_job_control(tmp_path: Path) -> None:
    spec = parse_spec(
        "end_card: false\ntiming: {lead_in_ms: 0, tail_ms: 0, run_hold_ms: 1000}\n"
        "terminal: {typing_speed_ms: 5}\nscenes:\n"
        "  - id: setup\n    hidden: true\n    actions: [{run: set +m}]\n"
        "  - id: a\n    actions: [{run: sleep 0.6}]\n",
        tmp_path / "t.narratty.yaml",
    )
    recording = record(
        build_script(spec, build_timeline(spec, {})),
        terminal=spec.terminal,
        setup=ShellSetup(tmp_path, {**os.environ, "HOME": str(tmp_path)}),
        title="T",
    )
    took = {line: ms for line, ms in recording.took_ms if line}
    assert took["sleep 0.6"] is not None and 550 <= took["sleep 0.6"] < 3000
