"""The actions of the scenes made from a doc: commands run, typed or written to files."""

# aihealth: disable=primitive_obsession -- shell command text in, action mappings of the spec out

from __future__ import annotations

import posixpath
import re
import shlex
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from narratty.spec.markdown.directives import BlockOptions
from narratty.spec.markdown.parse import Block, Code
from narratty.spec.markdown.shell import Command, clean_command, split_commands
from narratty.spec.markdown.source import fail
from narratty.spec.model import MarkdownEntry

CLEAR = {"ctrl_sequence": "C-l"}  # readline's clear-screen: no command, nothing in the exit log
NOTHING = ":"  # the shell command that does nothing, run in place of a no-run command
IMAGE_HOLD_MS = 3000  # an image scene without narration


@dataclass(frozen=True)
class SceneDraft:
    """A scene to add: the block it comes from, its id, its own actions and further keys."""

    block: Block
    scene_id: str
    actions: list[dict[str, Any]] = field(default_factory=list)
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class CommandBlock:
    """A shell or console block: its commands, options (words), run options and when it is told."""

    block: Code
    options: set[str]
    run: dict[str, Any]
    say: str
    check_output: bool
    commands: list[Command]

    @classmethod
    def of(cls, attrs: BlockOptions, run: dict[str, Any], entry: MarkdownEntry) -> CommandBlock:
        """The block with its commands, checked against its options (``entry``: the defaults)."""
        block = attrs.block
        commands = (
            console_commands(block.content) if block.lang == "console" else split_commands(block.content)
        )
        say = run.get("say", entry.say)
        command_block = cls(block, attrs.words, run, say, entry.check_output, commands)
        command_block.check()
        return command_block

    @property
    def hidden(self) -> bool:
        return "hidden" in self.options

    def check(self) -> None:
        """Options of a run comment or attribute that do not fit the block."""
        block, options, run = self.block, self.options, self.run
        if "hidden" in options and "say" in run:
            raise fail(block.file, block.line, "say does not apply to hidden blocks")
        no_run = [key for key in ("instead", "lines", "until") if key in run] if "no-run" in options else []
        if no_run:
            raise fail(block.file, block.line, f"{no_run[0]} does not apply to no-run blocks")
        self.check_count()

    def check_count(self) -> None:
        """``instead`` needs one command, ``until`` at least one."""
        block, run, count = self.block, self.run, len(self.commands)
        if "instead" in run and count != 1:
            raise fail(
                block.file, block.line, f"instead needs a block with one command; this one has {count}"
            )
        if not count and "until" in run:
            raise fail(block.file, block.line, "until needs a block with a command")

    def actions(self) -> tuple[list[dict[str, Any]], str]:
        """The actions of the commands and how they are done, for the note."""
        run = self.run
        actions, how = self._steps()
        if "lines" in run:
            how += f", output cut after {run['lines']} lines"
        if "until" in run:
            # Before the last command's prompt wait: wait for the pattern, then stop it.
            actions[-1:-1] = [{"wait": {"screen": run["until"], "timeout_ms": run["timeout"]}}, run["then"]]
            how += f", stopped once the screen matches /{run['until']}/"
        return actions, how

    def _steps(self) -> tuple[list[dict[str, Any]], str]:
        run, commands = self.run, self.commands
        trim = {"max_lines": run["lines"]} if "lines" in run else {}
        if "instead" in run:
            return [{"run": run["instead"], "show": commands[0].text, **trim}, wait()], (
                f"shown, `{run['instead']}` runs instead"
            )
        if "no-run" in self.options:
            return [action for command in commands for action in shown(command.text)], "typed, not run"
        check_placeholders(commands, self.block, 1)
        outputs = self.check_output and "any-output" not in self.options
        return runs(commands, outputs=outputs, trim=trim), "run"


def wait() -> dict[str, Any]:
    return {"wait": {"prompt": True}}


def runs(
    commands: Sequence[Command], *, outputs: bool = False, trim: dict[str, Any] | None = None
) -> list[dict[str, Any]]:
    """Run each command and wait until it has finished (``run`` does not wait).

    With ``outputs``, a command the block shows output for expects that output. ``trim``
    (``max_lines``) is added to each ``run``.
    """
    actions: list[dict[str, Any]] = []
    for command in commands:
        run: dict[str, Any] = {"run": command.text, **(trim or {})}
        if outputs and (expected := expected_output(command.output)):
            run["expect_output"] = expected
        actions += [run, wait()]
    return actions


def expected_output(lines: Sequence[str]) -> str:
    """The output lines without trailing spaces and surrounding blank lines."""
    return "\n".join(line.rstrip() for line in lines).strip("\n")


def shown(command: str) -> list[dict[str, Any]]:
    """Type a command and leave it on screen; ``:`` (do nothing) runs in its place."""
    return [{"run": NOTHING, "show": command}, wait()]


def check_placeholders(commands: Sequence[Command], block: Block, first_line: int) -> None:
    """Commands to run must not hold placeholders such as ``<name>``."""
    for command in commands:
        if command.placeholders:
            name = command.placeholders[0]
            variable = re.sub(r"\W", "_", name.strip("<>")).upper()
            raise fail(
                block.file,
                block.line + first_line + command.offset,
                f"{name} is a placeholder; write it as ${variable} and set it in sandbox.env, "
                "sandbox.env_passthrough or a hidden comment, or mark the block no-run",
            )


def console_commands(content: str) -> list[Command]:
    """``$ `` lines of a console block, with their ``> `` continuation lines and their output."""
    cleaned = [(clean_command(text), offset, output) for text, offset, output in _console_entries(content)]
    return [
        Command(command.text, offset, command.placeholders, output)
        for command, offset, output in cleaned
        if command.text.strip()
    ]


def _console_entries(content: str) -> list[tuple[str, int, list[str]]]:
    """``(command, offset, output lines)`` of each ``$ `` line of a console block."""
    raw: list[tuple[str, int, list[str]]] = []
    continues = False
    for offset, line in enumerate(content.splitlines()):
        if line.startswith("$ ") or line == "$":
            raw.append((line[2:], offset, []))
            continues = True
        elif continues and line.startswith("> "):
            raw[-1] = (raw[-1][0] + "\n" + line[2:], raw[-1][1], [])
        elif raw:
            raw[-1][2].append(line)
            continues = False
    return raw


def write_file(path: str, content: str) -> str:
    """A shell command that writes ``content`` to ``path`` (creating its directory)."""
    lines = content.removesuffix("\n").split("\n")
    delimiter = "NARRATTY_EOF"
    while delimiter in lines:
        delimiter += "_"
    folder = posixpath.dirname(path)
    mkdir = f"mkdir -p {shlex.quote(folder)} && " if folder else ""
    return f"{mkdir}cat > {shlex.quote(path)} <<'{delimiter}'\n" + "\n".join(lines) + f"\n{delimiter}"
