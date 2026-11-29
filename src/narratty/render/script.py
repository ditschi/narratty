"""The recording script: what to type, press and wait for, in order.

Both recorders run it: ``tape`` turns it into a VHS tape, ``cast`` plays it in a
pseudo-terminal. Generating it once keeps the two in step.
"""

from __future__ import annotations

import re
import sys
import tempfile
from dataclasses import dataclass, field, replace
from pathlib import Path

from narratty import diff, editor, sh
from narratty.editor import TERMINAL_TITLE
from narratty.end_card import CREDIT
from narratty.render.shell_hooks import exit_hook
from narratty.spec.model import (
    Action,
    CtrlSequence,
    Diff,
    Enter,
    Focus,
    Hold,
    Key,
    Reveal,
    Run,
    Scene,
    ShowBrowser,
    ShowOverlay,
    ShowSlide,
    Spec,
    TypeCommand,
    Wait,
)
from narratty.timeline import Pacing, SceneTiming, Timeline, pacing


@dataclass(frozen=True)
class Type:
    """Type ``text``, pausing ``speed_ms`` after each character."""

    text: str
    speed_ms: int


@dataclass(frozen=True)
class Press:
    """Press a named key (``Enter``, ``Down``, …) ``count`` times, ``speed_ms`` apart."""

    key: str
    speed_ms: int
    count: int | None = None


@dataclass(frozen=True)
class Ctrl:
    """Send Ctrl plus ``char``."""

    char: str


@dataclass(frozen=True)
class Sleep:
    """Pause."""

    ms: int


@dataclass(frozen=True)
class WaitScreen:
    """Block until the screen (or with ``line``, the cursor's line) matches ``pattern``.

    With ``fail``, a screen matching it ends the wait at once and fails the build; its
    first group is the message.
    """

    pattern: str
    timeout_ms: int
    line: bool = False
    fail: str | None = None


@dataclass(frozen=True)
class Hide:
    """Stop recording; what follows takes no time in the output."""


@dataclass(frozen=True)
class Show:
    """Resume recording."""


@dataclass(frozen=True)
class Mark:
    """Start of a section: a scene (``scene_id``) or the end card (``None``).

    With ``timelapse``, the scene is shown that many times faster until its
    :class:`TimelapseEnd`. ``fast`` is the scene's own choice about fast pauses
    (None: the build's).
    """

    scene_id: str | None
    hidden: bool = False
    timelapse: float | None = None
    fast: bool | None = None


@dataclass(frozen=True)
class TimelapseEnd:
    """End of a timelapse scene; its last frame is held for the narration.

    See :func:`narratty.timeline.timelapse_layout` for ``hold_ms`` and ``narration_after``.
    """

    scene_id: str
    hold_ms: int
    narration_after: bool = False


@dataclass(frozen=True)
class Cue:
    """A point in time to remember (where an overlay starts, where the last scene ends)."""

    label: str


Step = Type | Press | Ctrl | Sleep | WaitScreen | Hide | Show | Mark | TimelapseEnd | Cue

END_CUE = "end"

END_CARD_TIMEOUT_MS = 30_000
LAYOUT_TIMEOUT_MS = 15_000
BASELINE_TIMEOUT_MS = 300_000
PANES = {"explorer": ":.1", "terminal": ":.2"}


def _shell_quote(value: str) -> str:
    return "'" + value.replace("'", "'\\''") + "'"


def prompt_setup(shell: str, prompt: str, exit_log: Path | None = None) -> str:
    """Shell command that sets a fixed prompt and clears the screen.

    With ``exit_log``, it also installs the hook that logs exit codes there.
    """
    hook = exit_hook(shell, exit_log) if exit_log else None
    prefix = f"{hook}; " if hook else ""
    if shell == "fish":
        return f"{prefix}function fish_prompt; printf '%s' {_shell_quote(prompt)}; end; clear"
    return f"{prefix}PS1={_shell_quote(prompt)}; clear"


def prompt_pattern(prompt: str) -> str:
    """A line ending in ``prompt`` (RE2 and Python syntax): the last command has finished.

    The prompt starts the line, or follows output that did not end with a newline
    (``printf '{"a":1}'`` leaves ``{"a":1}$ ``); after a space it would also match a
    typed line such as ``echo $``.
    """
    escaped = re.sub(r"([\\.^$|?*+()\[\]{}])", r"\\\1", prompt.rstrip())
    return f"(?:^|\\S){escaped}\\s*$"


def hidden(steps: list[Step], settle_ms: int = 300) -> list[Step]:
    """``steps`` unrecorded, then ``settle_ms`` for the screen to catch up."""
    return [Hide(), *steps, Sleep(settle_ms), Show()]


def tmux_command(command: str) -> list[Step]:
    """Run a tmux command through its prompt (``Ctrl+b :``), whatever pane has focus."""
    return [Ctrl("B"), Type(":", 1), Type(command, 1), Press("Enter", 1)]


def _default_diff_base() -> str:
    return str(Path(tempfile.gettempdir()) / "narratty-diff")


@dataclass(frozen=True)
class HelperPlacement:
    """Where the parts of the demo run, decided by ``narratty.build``.

    ``diff_base`` is the diff baseline's directory, on the side that runs the diff
    commands. ``terminal`` is the editor layout's terminal pane command (default: the
    shell); with a project environment whose workspace narratty shares, it is the
    bridge, so tmux and yazi run here and only the shell runs there. ``bridged``: the
    recorder's own shell is the project environment's. ``where`` names that side in
    the message about a missing tool.
    """

    diff_base: str = field(default_factory=_default_diff_base)
    terminal: str | None = None
    bridged: bool = False
    where: str = "on this machine"

    def shell(self, spec: Spec) -> str:
        """The recorder's own shell: ``bash`` when the terminal pane is a bridge (the
        spec's shell may only exist in the environment), else the spec's. VHS's
        ``Set Shell`` rejects ``sh``; ``bash`` is on the narratty image."""
        return "bash" if self.terminal else spec.terminal.shell


@dataclass(frozen=True)
class Context:
    """What action steps depend on beyond the action: the layout, where its helpers run,
    the prompt (``wait: {prompt: true}`` waits for it) and the shell that runs commands."""

    editor: bool
    placement: HelperPlacement = field(default_factory=HelperPlacement)
    prompt: str = "$ "
    shell: str = "bash"


def diff_steps(action: Diff, context: Context) -> list[Step]:
    """Show the diff: a popup in the editor layout, else printed in the shell."""
    base = context.placement.diff_base
    if context.editor:
        show = sh.tmux_arg(diff.show_script(base, action.paths, wait=True))
        popup = f'display-popup -E -w 90% -h 85% -T " Diff " {show}'
        return hidden(tmux_command(popup), 1000)
    show = sh.command(diff.show_script(base, action.paths))
    return hidden([Type(f"clear; {show}", 1), Press("Enter", 1)], 1000)


def close_popup() -> list[Step]:
    """Close the diff popup (it waits for Enter)."""
    return hidden([Press("Enter", 1)])


def editor_steps(action: Focus | Reveal, context: Context) -> list[Step]:
    """Steps for the editor layout's own actions."""
    if isinstance(action, Focus):
        return hidden(tmux_command(f"select-pane -t {PANES[action.focus]}"), 100)
    reveal = sh.tmux_arg(editor.reveal_script(action.reveal))
    return hidden(tmux_command(f"run-shell {reveal}"), 600)


def _then_sleep(steps: list[Step], ms: int) -> list[Step]:
    return [*steps, Sleep(ms)] if ms else steps


def _key_steps(action: Enter | Key | CtrlSequence, pace: Pacing) -> list[Step]:
    if isinstance(action, Enter):
        return [Press("Enter", pace.speed)]
    if isinstance(action, Key):
        name, _, count = action.key.partition(" ")
        return [Press(name, pace.speed, int(count) if count else None)]
    return [Ctrl(action.ctrl_sequence.removeprefix("C-").upper())]


def _typed_lines(text: str, pace: Pacing) -> list[Step]:
    """Type ``text``; a line break is an Enter (VHS strings cannot hold one)."""
    steps: list[Step] = []
    for number, line in enumerate(text.split("\n")):
        if number:
            steps.append(Press("Enter", pace.speed))
        if line:
            steps.append(Type(line, pace.speed))
    return steps


def action_steps(action: Action, pace: Pacing, context: Context | None = None) -> list[Step]:
    """Steps for one action (``hold: auto`` is placed by the caller)."""
    context = context or Context(editor=False)
    if isinstance(action, Diff):
        return diff_steps(action, context)
    if isinstance(action, Focus | Reveal):
        return editor_steps(action, context)
    if isinstance(action, Run | TypeCommand):
        return _command_steps(action, pace, context)
    if isinstance(action, Enter | Key | CtrlSequence):
        return _then_sleep(_key_steps(action, pace), pace.pause_ms)
    if isinstance(action, Wait):
        return [_wait_step(action, context)]
    if isinstance(action, Hold) and action.hold != "auto":
        return [Sleep(action.hold)]
    return []


def _command_steps(action: Run | TypeCommand, pace: Pacing, context: Context) -> list[Step]:
    """Type a command; a ``run`` also submits it (or, masked, another one) and pauses."""
    if isinstance(action, TypeCommand):
        return _typed_lines(action.type_command, pace)
    if action.masked:
        return _then_sleep(masked_run_steps(action, pace, context), pace.run_hold_ms)
    return _then_sleep([*_typed_lines(action.run, pace), Press("Enter", pace.speed)], pace.run_hold_ms)


def _wait_step(action: Wait, context: Context) -> WaitScreen:
    """Wait for the action's screen pattern, or for the prompt at the cursor's line."""
    if action.wait.screen is None:
        return WaitScreen(prompt_pattern(context.prompt), action.wait.timeout_ms, line=True)
    return WaitScreen(action.wait.screen, action.wait.timeout_ms)


CONTINUATION = "> "
"""The prompt of a command's further lines (bash's and zsh's default ``PS2``)."""
MORE_LINES = "... (%d more lines)"


def masked_run_steps(action: Run, pace: Pacing, context: Context) -> list[Step]:
    """Type ``show`` (or ``run``), then, unrecorded, run ``run`` in its place.

    The typed line is replaced by ``run`` behind the scenes; that line starts with a
    ``printf`` that moves the cursor back over it and prints the shown command again,
    so the screen looks as if the shown command had run. With ``max_lines`` the
    command's output goes through ``awk``, which keeps the first lines and counts
    the rest.
    """
    shown = action.show if action.show is not None else action.run
    command = action.run.strip()
    if action.max_lines is not None:
        command = trimmed(command, action.max_lines, context.shell)
    multiline = "\n" in shown
    # A one-line command is erased with Ctrl+U. Of a longer one, the first lines are
    # already submitted, so Ctrl+C abandons it; the shell prints ^C after the last line.
    typed = []
    if multiline:
        rows = shown.split("\n")
        typed = [context.prompt + rows[0], *(CONTINUATION + row for row in rows[1:])]
        typed[-1] += "^C"
    line = redraw_line(shown, command, context.prompt, typed)
    return [
        *_typed_lines(shown, pace),
        Hide(),
        Ctrl("C" if multiline else "U"),
        Type(line, 1),
        Press("Enter", 1),
        Sleep(300),
        Show(),
    ]


def redraw_line(shown: str, command: str, prompt: str, typed: list[str] | None = None) -> str:
    """The line that runs ``command`` after drawing ``prompt`` + ``shown`` over itself.

    The screen rows to go back over are those of this line (and of the already
    submitted ``typed`` rows); how many rows a line takes depends on the terminal's
    width, which ``stty size`` tells when the line runs.
    """
    # printf's %b turns \n back into line breaks: the typed line must stay one line.
    display = (prompt + shown.replace("\n", "\n" + CONTINUATION)).replace("\\", "\\\\")
    display = display.replace("\n", "\\n")
    lengths = [len(row) for row in typed or []]

    def line(own: int) -> str:
        rows = " + ".join(f"({length} - 1) / c + 1" for length in [*lengths, own])
        script = f'c=$(stty size | cut -d" " -f2); printf "\\033[%dA\\r\\033[J%b\\n" $(( {rows} )) "$0"'
        return f"sh -c {_shell_quote(script)} {_shell_quote(display)}; {command}"

    own = len(prompt) + len(command)
    while (length := len(prompt) + len(line(own))) != own:
        own = length
    return line(own)


def trimmed(command: str, lines: int, shell: str) -> str:
    """``command`` with its output cut after ``lines`` lines, keeping its exit status."""
    awk = f"awk -v n={lines} 'NR<=n{{print;fflush()}} END{{if(NR>n)printf \"{MORE_LINES}\\n\",NR-n}}'"
    if shell == "fish":
        return f'begin; {command}; end 2>&1 | {awk}; sh -c "exit $pipestatus[1]"'
    piped = f"{{ {command}; }} 2>&1 | {awk}"
    if shell == "bash":
        return f"{piped}; (exit ${{PIPESTATUS[0]}})"
    if shell == "zsh":
        return f"{piped}; (exit $pipestatus[1])"
    return piped  # sh has no exit status of a pipe's first command; its exit codes are not checked


def overlay_cue(scene_id: str, index: int) -> str:
    """Label of the cue where the overlay or browser at ``actions[index]`` of a scene starts."""
    return f"overlay:{scene_id}:{index}"


def narration_cue(scene_id: str) -> str:
    """Label of the cue where a scene with ``narration_start: after_actions`` starts talking."""
    return f"narration:{scene_id}"


def _paced(pace: Pacing, timing: SceneTiming, index: int) -> Pacing:
    """``pace`` with the measured pause after the ``run`` at ``actions[index]``, if any."""
    hold = timing.run_hold(index, pace.run_hold_ms)
    return pace if hold == pace.run_hold_ms else replace(pace, run_hold_ms=hold)


def _sends_keys(action: Action) -> bool:
    return not isinstance(action, Hold | Wait | ShowOverlay | ShowBrowser | ShowSlide)


def _unhide(steps: list[Step]) -> list[Step]:
    """Inside a hidden scene, the steps without their own Hide/Show."""
    return [step for step in steps if not isinstance(step, Hide | Show)]


def _end_hidden(steps: list[Step], context: Context) -> list[Step]:
    """A hidden scene's steps (Mark, Hide, ...): one Hide, then clear and Show."""
    steps = [steps[0], steps[1], *_unhide(steps[2:])]
    # Clear what the hidden commands printed; hidden time is not recorded.
    if context.editor:
        return [*steps, *tmux_command("send-keys -t :.2 clear Enter"), Sleep(300), Show()]
    return [*steps, Type("clear", 1), Press("Enter", 1), Sleep(300), Show()]


def _timelapse_steps(scene: Scene, timing: SceneTiming, pace: Pacing, context: Context) -> list[Step]:
    """A timelapse scene: its actions between markers, the end holds for the narration."""
    actions = [
        step
        for index, action in enumerate(scene.actions)
        for step in (
            [Cue(overlay_cue(scene.id, index))]
            if isinstance(action, ShowOverlay | ShowBrowser | ShowSlide)
            else action_steps(action, _paced(pace, timing, index), context)
        )
    ]
    if context.editor and any(isinstance(action, Diff) for action in scene.actions):
        actions += close_popup()
    end = TimelapseEnd(scene.id, timing.hold_ms, timing.narration_after)
    return [Mark(scene.id, timelapse=timing.timelapse), *actions, end]


def scene_steps(
    spec: Spec, scene: Scene, timing: SceneTiming, *, placement: HelperPlacement | None = None
) -> list[Step]:
    """Steps for one scene, with its fill pause at ``hold: auto`` or at the end.

    In the editor layout a diff popup stays open until the next action that sends
    keys, or the end of the scene.
    """
    pace = pacing(spec, scene)
    context = Context(
        spec.terminal.layout == "editor",
        placement or HelperPlacement(),
        spec.terminal.prompt,
        spec.terminal.shell,
    )
    if timing.timelapse:
        return _timelapse_steps(scene, timing, pace, context)
    steps = _SceneSteps(scene, timing, pace, context)
    for index, action in enumerate(scene.actions):
        steps.add(index, action)
    return steps.finish()


class _SceneSteps:
    """The steps of a scene that is not a timelapse, collected action by action."""

    def __init__(self, scene: Scene, timing: SceneTiming, pace: Pacing, context: Context) -> None:
        self._scene, self._timing, self._pace, self._context = scene, timing, pace, context
        self._steps: list[Step] = [Mark(scene.id, scene.hidden, fast=scene.fast)]
        if scene.hidden:
            self._steps.append(Hide())
        self._filled = self._popup = False

    def add(self, index: int, action: Action) -> None:
        """The steps of ``action``, at ``actions[index]``."""
        if isinstance(action, ShowOverlay | ShowBrowser | ShowSlide):
            self._steps.append(Cue(overlay_cue(self._scene.id, index)))
            return
        if self._fills_at(action):
            if self._timing.fill_ms:
                self._steps.append(Sleep(self._timing.fill_ms))
            self._filled = True
            return
        if self._popup and _sends_keys(action):
            self._steps += close_popup()
            self._popup = False
        self._steps += action_steps(action, _paced(self._pace, self._timing, index), self._context)
        self._popup = self._popup or (self._context.editor and isinstance(action, Diff))

    def _fills_at(self, action: Action) -> bool:
        """Whether the fill pause goes at ``action``: a ``hold: auto`` while the narration plays."""
        auto_hold = isinstance(action, Hold) and action.hold == "auto"
        return auto_hold and self._scene.narration_start == "with_actions"

    def finish(self) -> list[Step]:
        """All steps: those of the actions, then the fill unless placed, a popup closed."""
        steps = self._steps + _closing_fill(self._scene, self._timing, filled=self._filled)
        if self._popup:
            steps += close_popup()
        return _end_hidden(steps, self._context) if self._scene.hidden else steps


def _closing_fill(scene: Scene, timing: SceneTiming, *, filled: bool) -> list[Step]:
    """The fill after the actions; ``after_actions`` marks where its narration starts."""
    steps: list[Step] = []
    talks_after = scene.narration_start == "after_actions" and not scene.hidden
    if talks_after and timing.audio_ms:
        steps.append(Cue(narration_cue(scene.id)))  # where the actions really ended
    if not filled and timing.fill_ms:
        steps.append(Sleep(timing.fill_ms))
    return steps


def end_card_steps(
    spec: Spec, timeline: Timeline, python: str, *, remote: bool = False, local_shell: str | None = None
) -> list[Step]:
    """Draw the end card while hidden, then keep it on screen for its duration.

    ``remote``: the shell runs in a project environment without narratty. Leaving it
    drops to a local ``sh`` (see ``narratty.bridge``), which draws the card.
    ``local_shell``: the recorder's shell, when it is not the spec's.
    """
    shell = "sh" if remote else spec.terminal.shell if local_shell is None else local_shell
    command = f"{prompt_setup(shell, '')}; {_shell_quote(python)} -m narratty.end_card"
    if not spec.end_card.qr:
        command += " --no-qr"
    leave: list[Step] = [Type("exit", 1), Press("Enter", 1), Sleep(500)] if remote else []
    return [
        Mark(None),
        Hide(),
        *leave,
        Type(command, 1),
        Press("Enter", 1),
        WaitScreen(CREDIT, END_CARD_TIMEOUT_MS),
        Show(),
        Sleep(timeline.end_card_ms),
    ]


def setup_steps(
    spec: Spec, placement: HelperPlacement | None = None, exit_log: Path | None = None
) -> list[Step]:
    """Unrecorded: record the diff baseline, set the prompt, clear, build the layout.

    With ``exit_log``, the demo's shell also logs its commands' exit codes there (in the
    editor layout, the shell in the terminal pane).
    """
    term = spec.terminal
    placement = placement or HelperPlacement()
    steps: list[Step] = [Hide()]
    if spec.uses_diff:
        steps += _baseline_steps(placement)
    # The pause is hidden, so it costs no time; it lets `clear` finish.
    in_editor = term.layout == "editor"
    setup = prompt_setup(placement.shell(spec), term.prompt, None if in_editor else exit_log)
    steps += [Type(setup, 1), Press("Enter", 1), Sleep(500)]
    if in_editor:
        steps += _layout_steps(spec, placement, exit_log)
    return [*steps, Show()]


def _baseline_steps(placement: HelperPlacement) -> list[Step]:
    """Record the diff baseline; a helper's ``narratty error:`` fails the build at once."""
    return [
        Type(diff.start_command(placement.diff_base, placement.where), 1),
        Press("Enter", 1),
        WaitScreen(diff.READY, BASELINE_TIMEOUT_MS, fail=sh.ERROR),
    ]


def _layout_steps(spec: Spec, placement: HelperPlacement, exit_log: Path | None) -> list[Step]:
    """Build the editor layout; with ``exit_log``, its terminal pane's shell logs exit codes there.

    A helper's ``narratty error:`` fails the build at once.
    """
    term = spec.terminal
    start = editor.start_command(
        term.shell,
        prompt_setup(term.shell, term.prompt, exit_log),
        terminal=placement.terminal,
        where=placement.where,
    )
    return [
        Type(start, 1),
        Press("Enter", 1),
        WaitScreen(TERMINAL_TITLE, LAYOUT_TIMEOUT_MS, fail=sh.ERROR),
        Sleep(1500),
    ]


def teardown_steps(spec: Spec) -> list[Step]:
    """Unrecorded: leave the editor layout, so the end card gets the whole terminal."""
    if spec.terminal.layout != "editor":
        return []
    return hidden(tmux_command("kill-server"), 500)


def build_script(
    spec: Spec,
    timeline: Timeline,
    *,
    python: str | None = None,
    exit_log: Path | None = None,
    placement: HelperPlacement | None = None,
) -> list[Step]:
    """Every step of the recording, from prompt setup to the end card.

    ``python`` is the interpreter that draws the end card (default: the running one);
    ``exit_log`` receives the commands' exit codes (see ``narratty.render.exits``);
    ``placement`` says where the shell and the helpers run.
    """
    python = python or sys.executable
    placement = placement or HelperPlacement()
    steps = setup_steps(spec, placement, exit_log)
    if timeline.lead_in_ms:
        steps.append(Sleep(timeline.lead_in_ms))
    for scene in spec.scenes:
        steps += scene_steps(spec, scene, timeline.scene(scene.id), placement=placement)
    steps.append(Cue(END_CUE))
    if timeline.tail_ms:
        steps.append(Sleep(timeline.tail_ms))
    if timeline.end_card_ms:
        steps += teardown_steps(spec) + end_card_steps(
            spec, timeline, python, remote=placement.bridged, local_shell=placement.shell(spec)
        )
    return steps
