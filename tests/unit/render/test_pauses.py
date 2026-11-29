"""Fast pauses: shortening the tape, finding the pauses in the video, planning the stills."""

from __future__ import annotations

import os
import tty
from dataclasses import dataclass
from pathlib import Path

import pytest

from narratty.errors import RenderError
from narratty.render.media import LogLine, MediaInfo
from narratty.render.pauses import (
    SETTLE_MS,
    Insert,
    JobWatch,
    Pause,
    Recorded,
    Stills,
    command_keyword,
    pause_ends_ms,
    plan_stills,
    running_command,
)
from narratty.render.tape import Tape, TapeOptions, build_tape
from narratty.spec.loader import parse_spec
from narratty.timeline import build_timeline

SPEC = """\
timing: {lead_in_ms: 300, tail_ms: 2000, narration_buffer_ms: 0}
end_card: false
scenes:
  - id: setup
    hidden: true
    actions: [{type_command: "cd /srv"}, enter, {hold: 5000}]
  - id: intro
    narration: Hello.
    actions: [{type_command: ls}, enter, {hold: auto}, {hold: 800}]
"""


def _tape(fast: bool) -> Tape:
    spec = parse_spec(SPEC, Path("t.narratty.yaml"))
    return build_tape(spec, build_timeline(spec, {"intro": 4000}), Path("/out/v.mp4"), TapeOptions(fast=fast))


def _sleeps_ms(text: str) -> list[int]:
    """The lengths of the tape's ``Sleep`` commands."""
    return [int(line[6:-2]) for line in text.splitlines() if line.startswith("Sleep")]


def _commands(text: str) -> list[str]:
    """The tape's command lines (no blank lines, no comments)."""
    return [line for line in text.splitlines() if line and not line.startswith("#")]


@pytest.mark.parametrize(
    ("line", "keyword"),
    [('Type@40ms "ls"', "Type"), ("Wait+Screen@3000ms /x/", "Wait"), ("Ctrl+C", "Ctrl"), ("Hide", "Hide")],
)
def test_command_keyword_is_what_vhs_prints(line: str, keyword: str) -> None:
    assert command_keyword(line) == keyword


def test_slow_tape_is_unchanged() -> None:
    tape = _tape(fast=False)
    assert tape.pauses == ()
    assert "CursorBlink" not in tape.text


def test_fast_tape_shortens_visible_pauses_only() -> None:
    slow, tape = _tape(fast=False), _tape(fast=True)
    assert "Set CursorBlink false" in tape.text, "a repeated frame must not stop a blinking cursor"
    assert "Sleep 5000ms" in tape.text, "hidden pauses cost no video time and stay"
    assert "Sleep 800ms" in tape.text, "short pauses stay"
    assert "Sleep 300ms" in tape.text
    planned = sorted(ms for ms in _sleeps_ms(slow.text) if ms > SETTLE_MS and ms != 5000)
    assert sorted(p.planned_ms for p in tape.pauses) == planned
    assert [p.scene_id for p in tape.pauses] == ["intro", "intro"], "the tail belongs to the last scene"


def test_fast_tape_knows_where_its_pauses_and_scenes_are() -> None:
    tape = _tape(fast=True)
    lines = _commands(tape.text)
    assert len(lines) == len(tape.commands)
    assert {lines[pause.command] for pause in tape.pauses} == {f"Sleep {SETTLE_MS}ms"}
    assert {lines[pause.scene_command] for pause in tape.pauses} == {'Type@40ms "ls"'}


def _printed(commands: tuple[str, ...], stamps: list[float]) -> list[LogLine]:
    return [LogLine(stamp, f"{keyword} x") for stamp, keyword in zip(stamps, commands, strict=False)]


def _recorded(log: list[LogLine], video_ms: int, *freezes: tuple[int, int | None]) -> Recorded:
    return Recorded(log, MediaInfo(video_ms, has_video=True, has_audio=False, frame_rate=25.0), freezes)


def test_pause_ends_skip_hidden_time_and_scale_to_the_video() -> None:
    commands = (
        "Output",
        "Set",
        "Hide",
        "Type",
        "Show",
        "Type",
        "Sleep",
        "Type",
        "Hide",
        "Sleep",
        "Show",
        "Sleep",
    )
    stamps = [0.0, 0.1, 0.2, 0.3, 5.0, 5.0, 6.0, 7.0, 8.0, 8.5, 20.0, 21.0]
    printed = [*_printed(commands, stamps), LogLine(21.5, "  "), LogLine(22.0, "Creating v.mp4...")]
    tape = Tape("", commands, (Pause(6, 3000, "a"), Pause(11, 2000, None)))
    # Visible: 5.0 → 8.0 (3 s) and 20.0 → 22.0 (2 s); the video is 10 % longer.
    assert pause_ends_ms(tape, _recorded(printed, 5500)) == [2200, 5500]


def test_pause_ends_need_vhs_to_print_the_tape_commands() -> None:
    with pytest.raises(RenderError, match="progress"):
        pause_ends_ms(
            Tape("", ("Hide", "Type"), ()), _recorded(_printed(("Hide", "Sleep"), [0.0, 0.1]), 1000)
        )


def _stills_tape(*pauses: Pause) -> tuple[Tape, list[LogLine]]:
    """A tape whose pauses end 2 s and 7 s into the recording (``Sleep`` 9 and 11 at 25 fps)."""
    commands = ("Output", "Type", "Sleep", "Type", "Sleep", "Type")
    return Tape("", commands, pauses), _printed(commands, [0.0, 0.0, 1.0, 2.0, 5.0, 7.0])


def test_plan_stills_repeats_a_frame_of_each_still_pause() -> None:
    tape, log = _stills_tape(Pause(2, 4000, "a"), Pause(4, 3000, "b"))
    stills = plan_stills(tape, _recorded(log, 7000, (500, 2000), (2600, 4100), (6000, None)))
    assert stills.moving == ()
    assert stills.inserts == (Insert(43, 75), Insert(168, 50))


def test_plan_stills_reports_pauses_that_kept_changing() -> None:
    tape, log = _stills_tape(Pause(2, 4000, "a"))
    stills = plan_stills(tape, _recorded(log, 7000, (1800, 3000)))
    assert stills.moving == tape.pauses
    assert len(stills.inserts) == 1, "a draft fills it anyway"


def test_plan_stills_reports_pauses_that_ended_busy() -> None:
    tape, log = _stills_tape(Pause(2, 4000, "a"), Pause(4, 3000, "b", scene_command=3))
    samples = iter([None, 42, None])  # at commands 0 (a's scene), 3 (a's end, b's scene), 5 (b's end)
    jobs = JobWatch(tape.pauses, sample=lambda pid: next(samples))
    for line in log:
        jobs.on_line(line, 1)
    stills = plan_stills(tape, _recorded(log, 7000, (0, None)), jobs)
    assert stills.moving == (tape.pauses[0],), "a's scene started job 42 and it ran at a's end; b ended idle"


def test_job_watch_only_flags_commands_the_scene_started() -> None:
    pauses = [Pause(5, 4000, "a", scene_command=3), Pause(9, 4000, "b", scene_command=7)]
    jobs = {3: None, 6: 42, 7: 50, 10: 50}
    watch = JobWatch(pauses, sample=lambda pid: jobs.get(current))
    for current in range(11):
        watch.on_line(LogLine(current, "Type x"), 1)
        watch.on_line(LogLine(current, " "), 1)  # not a progress line
    assert watch.busy(pauses[0]), "the scene started job 42 and it still runs"
    assert not watch.busy(pauses[1]), "job 50 ran before the scene (an editor, tmux)"
    assert watch.busy_pauses(pauses) == [pauses[0]]


@dataclass(frozen=True)
class _Stat:
    """A process for a fake ``/proc``: ``pgrp`` is its group, ``tpgid`` its terminal's foreground group."""

    pid: int
    name: str
    ppid: int
    pgrp: int
    tpgid: int = -1

    def write(self, proc: Path) -> None:
        (proc / str(self.pid)).mkdir(parents=True)
        fields = f"S {self.ppid} {self.pgrp} {self.pgrp} 34816 {self.tpgid} 4194560 0 0"
        (proc / str(self.pid) / "stat").write_text(f"{self.pid} ({self.name}) {fields}\n", encoding="utf-8")


@pytest.fixture
def proc(tmp_path: Path) -> Path:
    root = tmp_path / "proc"
    _Stat(10, "vhs", 1, 10).write(root)
    _Stat(11, "ttyd", 10, 10).write(root)
    return root


def _shell(proc: Path, tpgid: int, tty_path: str) -> None:
    _Stat(12, "bash", 11, 12, tpgid).write(proc)
    (proc / "12" / "fd").mkdir()
    (proc / "12" / "fd" / "0").symlink_to(tty_path)


def test_running_command_is_none_at_the_prompt(proc: Path) -> None:
    _shell(proc, 12, "/dev/null")
    assert running_command(10, proc) is None


def test_running_command_without_a_shell(proc: Path) -> None:
    assert running_command(10, proc) is None
    assert running_command(10, proc.parent / "missing") is None


def test_running_command_tells_commands_from_interactive_programs(proc: Path) -> None:
    master, slave = os.openpty()
    try:
        _shell(proc, 99, os.ttyname(slave))
        assert running_command(10, proc) == 99, "a terminal in line mode: a command runs"
        tty.setraw(slave)
        assert running_command(10, proc) is None, "raw mode: an interactive program waits for keys"
    finally:
        os.close(master)
        os.close(slave)


def test_stills_shift_positions_by_the_frames_filled_in_before() -> None:
    stills = Stills(30, (Insert(frame=10, count=30), Insert(frame=40, count=60)))
    positions = {"before": 300, "between": 1000, "after": 2000}
    assert stills.shifted(positions) == {"before": 300, "between": 2000, "after": 5000}
    assert Stills(30).shifted(positions) == positions
