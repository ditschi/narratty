"""Scene actions: what a scene types, presses and waits for, and the ``Action`` union."""

from __future__ import annotations

import re
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Discriminator, Field, StringConstraints, Tag, field_validator, model_validator

from narratty.spec.base import Duration, ExpectExit, SpecModel, to_ms
from narratty.spec.visuals import ShowBrowser, ShowOverlay, ShowSlide

# Special keys VHS understands (optionally followed by a repeat count, e.g. "Down 3").
# VHS has no Home or End.
VHS_KEYS = (
    "Backspace",
    "Delete",
    "Down",
    "Enter",
    "Escape",
    "Insert",
    "Left",
    "PageDown",
    "PageUp",
    "Right",
    "Space",
    "Tab",
    "Up",
)
_KEY_PATTERN = re.compile(rf"^({'|'.join(VHS_KEYS)})( [1-9][0-9]*)?$", re.IGNORECASE)
_KEY_NAMES = {name.lower(): name for name in VHS_KEYS}


class TypeCommand(SpecModel):
    """Type text at the scene's typing speed without pressing Enter (use ``run`` for commands)."""

    type_command: str = Field(min_length=1)


class Run(SpecModel):
    """Type a command, press Enter, then pause for ``timing.run_hold_ms``."""

    run: str = Field(min_length=1)
    expect_exit: ExpectExit | None = Field(
        None, description="Exit code of this command: success, failure or any; overrides the scene's."
    )
    expect_output: str | None = Field(
        None,
        description="What the command prints, compared by `narratty check`. A line `...` stands for "
        "any lines, `...` within a line for any text.",
    )
    show: str | None = Field(
        None,
        min_length=1,
        description="Typed on screen instead of `run`, which runs in its place without being shown "
        "(since 0.7). `narratty check` runs `run` as it is.",
    )
    max_lines: int | None = Field(
        None,
        ge=1,
        description="Lines of output the video shows; the rest is cut with a note (since 0.7). "
        "`narratty check` sees all of it.",
    )

    @model_validator(mode="after")
    def _one_line_when_masked(self) -> Run:
        if self.masked and "\n" in self.run.strip():
            raise ValueError("with show or max_lines, run must be a single line")
        return self

    @property
    def masked(self) -> bool:
        """Whether the screen shows something else than the typed ``run`` (see ``show``)."""
        return self.show is not None or self.max_lines is not None


class Enter(SpecModel):
    """Press Enter. Legacy form of ``key: Enter``, written as the bare string ``enter``."""

    enter: Literal[True] = True


class CtrlSequence(SpecModel):
    """Send a control chord such as ``C-c``."""

    ctrl_sequence: str = Field(pattern=r"^C-[A-Za-z@\[\]\\^_]$")


def _is_positive_int(value: object) -> bool:
    """True for an int above 0 (``True`` is not a number of milliseconds)."""
    if isinstance(value, bool) or not isinstance(value, int):
        return False
    return value > 0


class Hold(SpecModel):
    """Pause. ``auto`` waits here until the narration has finished.

    Only needed mid-scene: after the last action, a scene always waits for its narration.
    """

    hold: Literal["auto"] | Duration

    @field_validator("hold", mode="before")
    @classmethod
    def _auto_or_ms(cls, value: Any) -> Any:
        if value == "auto":
            return value
        ms = to_ms(value)
        if _is_positive_int(ms):
            return ms
        raise ValueError(f"expected 'auto' or a positive duration (1500, 1.5s), got {value!r}")


class WaitSpec(SpecModel):
    """Wait until the screen matches a regular expression, or until the prompt is back."""

    screen: str | None = Field(None, min_length=1, description="Regular expression to wait for.")
    prompt: bool = Field(False, description="Wait until the command has finished and the prompt is back.")
    timeout_ms: Duration = Field(15000, gt=0)

    @field_validator("screen")
    @classmethod
    def _compiles(cls, value: str | None) -> str | None:
        if value is None:
            return value
        try:
            re.compile(value)
        except re.error as error:
            raise ValueError(f"not a valid regular expression: {error}") from error
        return value

    @model_validator(mode="after")
    def _one_condition(self) -> WaitSpec:
        if (self.screen is None) == (not self.prompt):
            raise ValueError("set either screen or prompt: true")
        return self


class Wait(SpecModel):
    """Block until ``wait.screen`` matches the terminal content, or the prompt is back.

    ``wait: "pattern"`` is short for ``wait: {screen: "pattern"}``.
    """

    wait: WaitSpec

    @field_validator("wait", mode="before")
    @classmethod
    def _pattern_shorthand(cls, value: Any) -> Any:
        return {"screen": value} if isinstance(value, str) else value


class Key(SpecModel):
    """Press a key, optionally repeated (``Down 3``). Names are case-insensitive."""

    key: str

    @field_validator("key")
    @classmethod
    def _known_key(cls, value: str) -> str:
        if not _KEY_PATTERN.match(value):
            raise ValueError(f"unknown key {value!r}; expected one of {', '.join(VHS_KEYS)}")
        name, _, count = value.partition(" ")
        return f"{_KEY_NAMES[name.lower()]} {count}" if count else _KEY_NAMES[name.lower()]


class Focus(SpecModel):
    """Move the keyboard to a pane of the editor layout."""

    focus: Literal["explorer", "terminal"]


class Reveal(SpecModel):
    """Select a file or directory in the editor layout's explorer."""

    reveal: str = Field(min_length=1, description="Path relative to the workspace.")


_Path = Annotated[str, StringConstraints(min_length=1)]
_Paths = Annotated[list[_Path], Field(min_length=1)]


class Diff(SpecModel):
    """Show what changed in the workspace since the recording started.

    Written as the bare string ``diff`` in YAML, or with paths to limit it to.
    """

    diff: Literal[True] | _Path | _Paths = True

    @property
    def paths(self) -> list[str]:
        """The paths the diff is limited to (empty: everything)."""
        if self.diff is True:
            return []
        return [self.diff] if isinstance(self.diff, str) else list(self.diff)


ACTION_KEYS = (
    "run",
    "type_command",
    "enter",
    "ctrl_sequence",
    "hold",
    "wait",
    "key",
    "focus",
    "reveal",
    "diff",
    "overlay",
    "browser",
    "slide",
)
BARE_ACTIONS = ("enter", "diff")
EDITOR_ACTIONS = ("focus", "reveal")


def _action_tag(value: Any) -> str | None:
    if isinstance(value, BaseModel):
        return next(k for k in ACTION_KEYS if k in type(value).model_fields)
    if isinstance(value, str):
        return value if value in BARE_ACTIONS else None
    if isinstance(value, dict):
        return _mapping_tag(value)
    return None


def _mapping_tag(mapping: dict[Any, Any]) -> str | None:
    """The action key of a mapping; its other keys are the action's options."""
    keys = [key for key in mapping if key in ACTION_KEYS]
    return keys[0] if len(keys) == 1 else None


def expand_shorthand(value: Any) -> Any:
    return {value: True} if isinstance(value, str) and value in BARE_ACTIONS else value


Action = Annotated[
    Annotated[Run, Tag("run")]
    | Annotated[TypeCommand, Tag("type_command")]
    | Annotated[Enter, Tag("enter")]
    | Annotated[CtrlSequence, Tag("ctrl_sequence")]
    | Annotated[Hold, Tag("hold")]
    | Annotated[Wait, Tag("wait")]
    | Annotated[Key, Tag("key")]
    | Annotated[Focus, Tag("focus")]
    | Annotated[Reveal, Tag("reveal")]
    | Annotated[Diff, Tag("diff")]
    | Annotated[ShowOverlay, Tag("overlay")]
    | Annotated[ShowBrowser, Tag("browser")]
    | Annotated[ShowSlide, Tag("slide")],
    Discriminator(
        _action_tag,
        custom_error_type="invalid_action",
        custom_error_message=(
            "expected 'enter', 'diff' or a mapping with exactly one of: " + ", ".join(ACTION_KEYS)
        ),
    ),
]
