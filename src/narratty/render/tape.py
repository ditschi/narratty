"""Generate a byte-stable VHS tape from a spec and its timeline."""

from __future__ import annotations

import json
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from narratty.render.overlays import frame_px
from narratty.render.pauses import SETTLE_MS, Pause, command_keyword
from narratty.render.script import (
    END_CUE,
    Ctrl,
    Cue,
    HelperPlacement,
    Hide,
    Mark,
    Press,
    Show,
    Sleep,
    Step,
    TimelapseEnd,
    Type,
    WaitScreen,
    end_card_steps,
    hidden,
    prompt_setup,
    scene_steps,
    setup_steps,
    teardown_steps,
)
from narratty.spec.model import Spec, Terminal
from narratty.timeline import Timeline

__all__ = [
    "FRAMERATE",
    "Tape",
    "TapeOptions",
    "build_tape",
    "generate_tape",
    "prompt_setup",
    "quote_chunks",
    "uses_fast",
]

FRAMERATE = 30
# The shells VHS's `Set Shell` accepts (charmbracelet/vhs shell.go). Any other shell
# (``sh``) is started from bash.
VHS_SHELLS = frozenset({"bash", "zsh", "fish", "powershell", "pwsh", "cmd", "nu", "osh", "xonsh"})
FAIL_CHECK_MS = 1000
# VHS's default font list plus a Nerd Font fallback, so icons (yazi, eza --icons) render
# when the toolkit's Symbols Nerd Font is installed. Chromium does not fall back to it
# on its own.
FONT_FAMILY = (
    "JetBrains Mono,DejaVu Sans Mono,Menlo,Bitstream Vera Sans Mono,Inconsolata,"
    "Roboto Mono,Hack,Consolas,ui-monospace,Symbols Nerd Font Mono,monospace"
)
_DELIMITERS = ('"', "'", "`")


def vhs_theme(term: Terminal) -> str:
    """The value of VHS's ``Set Theme``: a theme name, or the JSON of a colour mapping."""
    if isinstance(term.theme, str):
        return json.dumps(term.theme)
    return json.dumps({"name": "narratty", **term.theme.palette()})


def _regex(pattern: str) -> str:
    return pattern.replace("/", "\\/")


def _wait_lines(step: WaitScreen) -> list[str]:
    scope = "Line" if step.line else "Screen"
    if step.fail is None:
        return [f"Wait+{scope}@{step.timeout_ms}ms /{_regex(step.pattern)}/"]
    # Stop at either; then only the pattern passes (a failure ends the build there).
    return [
        f"Wait+{scope}@{step.timeout_ms}ms /({_regex(step.pattern)})|({_regex(step.fail)})/",
        f"Wait+{scope}@{FAIL_CHECK_MS}ms /{_regex(step.pattern)}/",
    ]


def quote_chunks(text: str) -> list[str]:
    """Split ``text`` into VHS string literals.

    VHS strings have no escapes, only three possible delimiters, so text containing
    all of them is split into several literals.
    """
    chunks: list[str] = []
    current = ""
    usable = list(_DELIMITERS)
    for char in text:
        remaining = [d for d in usable if d != char]
        if not remaining:
            chunks.append(f"{usable[0]}{current}{usable[0]}")
            current, remaining = "", [d for d in _DELIMITERS if d != char]
        current += char
        usable = remaining
    chunks.append(f"{usable[0]}{current}{usable[0]}")
    return chunks


def marker_path(marks: Path, label: str) -> Path:
    """The screenshot that marks ``label`` (see ``narratty.render.timelapse``)."""
    return marks / f"{label}.png"


def _marker(marks: Path | None, label: str) -> list[str]:
    return [] if marks is None else [f"Screenshot {json.dumps(str(marker_path(marks, label)))}"]


def step_lines(step: Step, marks: Path | None = None) -> list[str]:
    """VHS commands for one step.

    With ``marks``, visible scene starts, timelapse ends and cues take a screenshot there;
    VHS logs it as it happens, which locates it in the video.
    """
    match step:
        case Type() | Press() | Ctrl():
            return _key_lines(step)
        case Sleep(ms):
            return [f"Sleep {ms}ms"]
        case WaitScreen():
            return _wait_lines(step)
        case Hide():
            return ["Hide"]
        case Show():
            return ["Show"]
        case Cue(label):
            return [f"# cue: {label}", *_marker(marks, f"cue-{label}")]
        case Mark() | TimelapseEnd():
            return _section_lines(step, marks)
    raise AssertionError(step)  # pragma: no cover


def _key_lines(step: Type | Press | Ctrl) -> list[str]:
    match step:
        case Type(text, speed):
            return [f"Type@{speed}ms {literal}" for literal in quote_chunks(text)]
        case Press(key, speed, count):
            return [f"{key}@{speed}ms" + (f" {count}" if count else "")]
        case Ctrl(char):
            return [f"Ctrl+{char}"]
    raise AssertionError(step)  # pragma: no cover


def _section_lines(step: Mark | TimelapseEnd, marks: Path | None) -> list[str]:
    match step:
        case Mark(None):
            return ["# end card"]
        case Mark(scene_id, True):
            return [f"# scene: {scene_id} (hidden)"]
        case Mark(scene_id, False, timelapse):
            comment = f"# scene: {scene_id}" + (f" (timelapse ×{timelapse:g})" if timelapse else "")
            return [comment, *_marker(marks, f"scene-{scene_id}")]
        case TimelapseEnd(scene_id):
            return [f"# timelapse end: {scene_id}", *_marker(marks, f"end-{scene_id}")]
    raise AssertionError(step)  # pragma: no cover


class _Writer:
    """Tape lines, the commands among them and, with ``fast``, the shortened pauses.

    A scene's own ``fast`` overrides the build's. Pauses in timelapse scenes are not
    shortened; those scenes are sped up anyway.
    """

    def __init__(self, fast: bool, marks: Path | None = None) -> None:
        self.fast = fast
        self.marks = marks
        self.lines: list[str] = []
        self.commands: list[str] = []
        self.pauses: list[Pause] = []
        self._hidden = False
        self._scene_fast = fast
        self._timelapse = False
        self._scene: str | None = None
        self._scene_command = 0

    def raw(self, *lines: str) -> None:
        for line in lines:
            self.lines.append(line)
            if line and not line.startswith("#"):
                self.commands.append(command_keyword(line))

    def steps(self, steps: Iterable[Step]) -> None:
        for step in steps:
            match step:
                case Hide() | Show():
                    self._hidden = isinstance(step, Hide)
                case Mark(scene_id, _, timelapse, scene_fast):
                    self._scene, self._scene_command = scene_id, len(self.commands)
                    self._timelapse = bool(timelapse)
                    self._scene_fast = self.fast if scene_fast is None else scene_fast
                case TimelapseEnd():
                    self._timelapse = False
                case Sleep(ms) if self._shortens(ms):
                    self.pauses.append(Pause(len(self.commands), ms, self._scene, self._scene_command))
                    step = Sleep(SETTLE_MS)
            self.raw(*step_lines(step, self.marks))

    def _shortens(self, ms: int) -> bool:
        return self._scene_fast and not self._hidden and not self._timelapse and ms > SETTLE_MS


@dataclass(frozen=True)
class Tape:
    """A tape, its commands' keywords (as VHS prints them) and its shortened pauses."""

    text: str
    commands: tuple[str, ...]
    pauses: tuple[Pause, ...]


@dataclass(frozen=True)
class TapeOptions:
    """How a tape records, beyond the spec and its timeline.

    ``python`` is the interpreter that draws the end card (default: the running one).
    ``marks`` is where scene markers go (needed to speed up timelapse scenes).
    ``exit_log`` receives the commands' exit codes (see ``narratty.render.exits``).
    ``placement`` says where the shell and narratty's helpers run. ``fast`` shortens
    long pauses (see ``narratty.render.pauses``); a scene's own ``fast`` overrides it.
    ``replay_scenes`` runs visible scenes without recording them; their actions still
    run in the same shell.
    """

    python: str | None = None
    framerate: int = FRAMERATE
    marks: Path | None = None
    exit_log: Path | None = None
    placement: HelperPlacement | None = None
    fast: bool = False
    replay_scenes: frozenset[str] = frozenset()


def uses_fast(spec: Spec, fast: bool) -> bool:
    """Whether any scene may have its pauses shortened."""
    return any(fast if scene.fast is None else scene.fast for scene in spec.scenes)


def generate_tape(spec: Spec, timeline: Timeline, output: Path, options: TapeOptions | None = None) -> str:
    """The complete tape rendering ``spec`` into ``output`` (see :class:`TapeOptions`)."""
    return build_tape(spec, timeline, output, options).text


def build_tape(spec: Spec, timeline: Timeline, output: Path, options: TapeOptions | None = None) -> Tape:
    """The tape rendering ``spec`` into ``output``, with its commands and shortened pauses."""
    builder = _TapeBuilder(spec, timeline, options or TapeOptions())
    builder.header(output)
    builder.scenes()
    builder.ending()
    tape = builder.tape
    return Tape("\n".join(tape.lines) + "\n", tuple(tape.commands), tuple(tape.pauses))


_RECORDING_STEPS = (Hide, Show, Mark, Cue, TimelapseEnd)


class _TapeBuilder:
    """Writes the parts of one tape: settings and setup, the scenes, the end."""

    def __init__(self, spec: Spec, timeline: Timeline, options: TapeOptions) -> None:
        self.spec, self.timeline, self.options = spec, timeline, options
        self.placement = options.placement or HelperPlacement()
        self.tape = _Writer(options.fast, options.marks)

    def header(self, output: Path) -> None:
        """The settings, then the steps that prepare the shell."""
        spec, term = self.spec, self.spec.terminal
        shell = self.placement.shell(spec)
        vhs_shell = shell if shell in VHS_SHELLS else "bash"
        self.tape.raw(
            f"# narratty tape for {json.dumps(spec.meta.title)}",
            f"Output {json.dumps(str(output))}",
            f"Set Shell {vhs_shell}",
            f"Set Width {term.width}",
            f"Set Height {term.height - frame_px(spec)}",
            f"Set FontSize {term.font_size}",
            f"Set FontFamily {json.dumps(FONT_FAMILY)}",
            f"Set Theme {vhs_theme(term)}",
            f"Set TypingSpeed {term.typing_speed_ms}ms",
            f"Set Framerate {self.options.framerate}",
        )
        if uses_fast(spec, self.options.fast):
            self.tape.raw("Set CursorBlink false")  # a repeated frame would stop the blinking
        self.tape.raw("")
        if shell != vhs_shell:
            self.tape.steps(hidden([Type(f"exec {shell}", 1), Press("Enter", 1)]))
        self.tape.steps(setup_steps(spec, self.placement, self.options.exit_log))
        if self.timeline.lead_in_ms:
            self.tape.steps([Sleep(self.timeline.lead_in_ms)])

    def scenes(self) -> None:
        """Each scene's steps; replayed scenes run hidden, without markers."""
        for scene in self.spec.scenes:
            self.tape.raw("")
            steps = scene_steps(self.spec, scene, self.timeline.scene(scene.id), placement=self.placement)
            if scene.id in self.options.replay_scenes and not scene.hidden:
                steps = [Hide(), *(step for step in steps if not isinstance(step, _RECORDING_STEPS)), Show()]
            self.tape.steps(steps)

    def ending(self) -> None:
        """The end cue, the tail and the end card."""
        spec, timeline = self.spec, self.timeline
        self.tape.raw("")
        self.tape.steps([Cue(END_CUE)])
        if timeline.tail_ms:
            self.tape.steps([Sleep(timeline.tail_ms)])
        if timeline.end_card_ms:
            self.tape.raw("")
            python = self.options.python or sys.executable
            card = end_card_steps(
                spec, timeline, python, remote=self.placement.bridged, local_shell=self.placement.shell(spec)
            )
            self.tape.steps(teardown_steps(spec) + card)
