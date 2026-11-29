"""Fast pauses: record long pauses briefly and fill them with still frames.

Most of a narrated video is pauses: the screen holds still while the narration
talks. VHS records in real time, so a 10 s pause costs 10 s of recording. With fast
pauses, a visible pause longer than ``SETTLE_MS`` is recorded for ``SETTLE_MS`` only,
and its last frame is repeated for the rest. That is only right when the screen is
still by then, so the recording is checked: the last ``STILL_MS`` of every shortened
pause must be unchanged, and no command the scene started may still be running (a
silent command would print later; see :func:`running_command`).

To find the pauses in the recording, VHS's progress output (one line per command, as
it starts) is timestamped and mapped to recorded time, and each pause is then matched
to a still stretch of the video.
"""

from __future__ import annotations

import os
import termios
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from narratty.errors import RenderError
from narratty.render.media import LogLine, MediaInfo, is_progress

if TYPE_CHECKING:
    from narratty.render.tape import Tape

SETTLE_MS = 1000
STILL_MS = 500
# How far a pause's estimated end may be off from where it is in the video.
TOLERANCE_MS = 150
_SETTINGS = ("Output", "Set")


@dataclass(frozen=True)
class Pause:
    """A pause recorded as ``SETTLE_MS``.

    ``command`` is its index among the tape's commands, ``scene_command`` that of its
    scene's first command.
    """

    command: int
    planned_ms: int
    scene_id: str | None
    scene_command: int = 0


@dataclass(frozen=True)
class Insert:
    """Repeat video frame ``frame`` ``count`` more times."""

    frame: int
    count: int


def command_keyword(line: str) -> str:
    """``Type@50ms "ls"`` → ``Type``, ``Wait+Screen@1s /x/`` → ``Wait``: the word VHS prints."""
    word = line.split(maxsplit=1)[0]
    return word.split("@")[0].split("+")[0]


@dataclass(frozen=True)
class Recorded:
    """The fast recording: VHS's log, what ffprobe says about the video, and its still
    stretches in milliseconds (end ``None``: until the end)."""

    log: Sequence[LogLine]
    info: MediaInfo
    freezes: Sequence[tuple[int, int | None]]


@dataclass(frozen=True)
class Stills:
    """Frames to repeat for the shortened pauses, the pauses that were not still, and the
    recording's frame rate."""

    frame_rate: float
    inserts: tuple[Insert, ...] = ()
    moving: tuple[Pause, ...] = ()

    def shifted(self, positions: Mapping[str, int]) -> dict[str, int]:
        """Where positions (ms) in the recording land once the ``inserts`` are filled in."""
        frame_ms = 1000 / self.frame_rate if self.frame_rate else 0.0
        return {
            label: position
            + round(
                sum(insert.count for insert in self.inserts if insert.frame * frame_ms < position) * frame_ms
            )
            for label, position in positions.items()
        }


def pause_ends_ms(tape: Tape, recorded: Recorded) -> list[int]:
    """Where each of the tape's pauses ends in the recorded video.

    VHS's progress lines carry the time each command started. Hidden stretches are left
    out, and the result is scaled to the video's real length, since VHS's frame rate
    drifts a little.
    """
    progress = _Progress(tape.commands, [line for line in recorded.log if is_progress(line)])
    progress.check()
    visible_before, total = progress.visible_seconds()
    scale = recorded.info.duration_ms / (total * 1000) if total else 1.0
    ends = []
    for pause in tape.pauses:
        after = pause.command + 1
        seconds = visible_before[after] if after < len(tape.commands) else total
        ends.append(round(seconds * 1000 * scale))
    return ends


@dataclass(frozen=True)
class _Progress:
    """VHS's progress lines for a tape's command keywords."""

    commands: Sequence[str]
    printed: list[LogLine]

    def check(self) -> None:
        """Fail unless VHS printed every command, in order."""
        for index, keyword in enumerate(self.commands):
            printed = self.printed[index].text.split(maxsplit=1)[0] if index < len(self.printed) else None
            if printed != keyword:
                raise RenderError(
                    "could not follow VHS's progress output to find the pauses",
                    hint="Build without --fast.",
                )

    def visible_seconds(self) -> tuple[list[float], float]:
        """Recorded seconds before each command starts, and in total; hidden time not counted."""
        count = len(self.commands)
        starts = [line.at for line in self.printed[:count]]
        end = self.printed[count].at if len(self.printed) > count else starts[-1]
        visible_before: list[float] = []
        recorded, visible, started = 0.0, False, False
        for index, keyword in enumerate(self.commands):
            if visible:
                recorded += starts[index] - starts[index - 1]
            visible_before.append(recorded)
            if not started and keyword not in _SETTINGS:
                started, visible = True, keyword != "Hide"  # recording starts after the settings
            elif keyword in ("Hide", "Show"):
                visible = keyword == "Show"
        return visible_before, recorded + (end - starts[-1] if visible else 0.0)


def plan_stills(tape: Tape, recorded: Recorded, jobs: JobWatch | None = None) -> Stills:
    """Frames to repeat for each of the tape's pauses, and the pauses that were not still.

    A pause counts as still when one still stretch covers its last ``STILL_MS``, allowing
    ``TOLERANCE_MS`` for the estimated end, and no command its scene started still ran at
    its end (see ``jobs``).
    """
    frame_rate = recorded.info.frame_rate
    inserts: list[Insert] = []
    moving: list[Pause] = []
    for pause, end in zip(tape.pauses, pause_ends_ms(tape, recorded), strict=True):
        low, high = end - STILL_MS + TOLERANCE_MS, end - TOLERANCE_MS
        if not any(start <= low and (stop is None or stop >= high) for start, stop in recorded.freezes):
            moving.append(pause)
        frame = int((end - STILL_MS / 2) * frame_rate / 1000)
        inserts.append(Insert(frame, round((pause.planned_ms - SETTLE_MS) * frame_rate / 1000)))
    busy = jobs.busy_pauses(tape.pauses) if jobs else []
    moving += [pause for pause in busy if pause not in moving]
    return Stills(frame_rate, tuple(inserts), tuple(moving))


def running_command(vhs_pid: int, proc: Path = Path("/proc")) -> int | None:
    """Process group of a command running in the foreground of the recorded shell.

    Only a command that is not reading keys counts: its terminal is in canonical
    (line) mode, as the shell leaves it. Interactive programs (editors, pagers, tmux)
    switch that off. ``None`` when the shell waits at its prompt, an interactive program
    runs, or it cannot be told (no ``/proc``, the shell not found). The shell is the
    child of VHS's ttyd.
    """
    processes = _Processes.read(proc)
    shell = processes.shell_under(vhs_pid)
    if shell is None or shell.foreground in (shell.group, -1):
        return None
    if not _line_mode(proc / str(shell.pid) / "fd" / "0"):
        return None
    return shell.foreground


@dataclass(frozen=True)
class _Process:
    """A process in ``/proc``: pid, name and the ``stat`` fields after the name."""

    pid: int
    name: str
    fields: list[str]

    @classmethod
    def read(cls, stat: Path) -> _Process | None:
        """The process whose ``stat`` file this is; None when it cannot be read (it ended)."""
        try:
            text = stat.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None
        name_end = text.rfind(")")
        return cls(int(stat.parent.name), text[text.find("(") + 1 : name_end], text[name_end + 2 :].split())

    # The fields: state, ppid, pgrp, session, tty_nr, tpgid, ...
    @property
    def parent(self) -> int:
        """The parent's pid."""
        return int(self.fields[1])

    @property
    def group(self) -> int:
        """The process group."""
        return int(self.fields[2])

    @property
    def foreground(self) -> int:
        """The foreground process group of its terminal (-1 without one)."""
        return int(self.fields[5])


@dataclass(frozen=True)
class _Processes:
    """The processes in ``/proc``, by pid."""

    by_pid: dict[int, _Process]

    @classmethod
    def read(cls, proc: Path) -> _Processes:
        processes = (_Process.read(entry) for entry in proc.glob("[0-9]*/stat"))
        return cls({process.pid: process for process in processes if process is not None})

    def shell_under(self, vhs_pid: int) -> _Process | None:
        """The shell VHS records: the child of the ``ttyd`` that VHS started."""
        processes = self.by_pid.values()
        ttyd = next((p.pid for p in processes if p.name == "ttyd" and vhs_pid in self._lineage(p)), None)
        return next((p for p in processes if p.parent == ttyd), None)

    def _lineage(self, process: _Process) -> Iterator[int]:
        """The pids of ``process`` and its ancestors, up to (not including) init."""
        pid = process.pid
        while pid > 1:
            yield pid
            known = self.by_pid.get(pid)
            pid = known.parent if known else 0


def _line_mode(tty: Path) -> bool:
    try:
        fd = os.open(tty, os.O_RDONLY | os.O_NOCTTY | os.O_NONBLOCK)
    except OSError:
        return False
    try:
        return bool(termios.tcgetattr(fd)[3] & termios.ICANON)
    except termios.error:
        return False
    finally:
        os.close(fd)


class JobWatch:
    """Notes the command running in the recorded shell at each scene start and pause end.

    A pause ends busy when a command runs that did not run when its scene started: the
    scene started it and it is still going, however still the screen looks.
    """

    def __init__(
        self, pauses: Sequence[Pause], sample: Callable[[int], int | None] = running_command
    ) -> None:
        self._points = {p.command + 1 for p in pauses} | {p.scene_command for p in pauses}
        self._sample = sample
        self.jobs: dict[int, int | None] = {}
        self._printed = 0

    def on_line(self, line: LogLine, vhs_pid: int) -> None:
        """``on_line`` for :func:`narratty.render.media.run_vhs`: VHS printed ``line``.

        Each progress line names the command that is about to start.
        """
        if not is_progress(line):
            return
        if self._printed in self._points:
            self.jobs[self._printed] = self._sample(vhs_pid)
        self._printed += 1

    def busy(self, pause: Pause) -> bool:
        """Whether a command this pause's scene started was still running at its end."""
        job = self.jobs.get(pause.command + 1)
        return job is not None and job != self.jobs.get(pause.scene_command)

    def busy_pauses(self, pauses: Sequence[Pause]) -> list[Pause]:
        """The ``pauses`` that ended busy (see :meth:`busy`)."""
        return [pause for pause in pauses if self.busy(pause)]
