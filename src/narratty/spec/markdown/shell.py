"""Shell code from a doc's code blocks, split into the commands the video types.

A command ends where the shell would run it: outside quotes, heredocs and compound
commands (``if … fi``, ``for … done``, ``{ … }``), and not after a trailing ``\\``,
``|``, ``&&`` or ``||``. Comments are not typed. This is a scanner, not a shell
parser; it errs on the side of keeping lines together.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

_OPENERS = {"if", "case", "for", "while", "until", "select", "{"}
_CLOSERS = {"fi", "esac", "done", "}"}
# Words after which the next word is in command position again.
_COMMAND_START = {"", ";", "&", "|", "&&", "||", "(", ")", "{", "then", "do", "else", "elif", "!", "in"}
_HEREDOC = re.compile(r"<<(-?)[ \t]*(['\"]?)([A-Za-z_][\w-]*)\2")
_PLACEHOLDER = re.compile(r"<([A-Za-z][\w.-]*)>")
_CONTINUES = ("\\", "|", "&&", "||")


@dataclass
class Command:
    """One command as typed, with its first line's offset in the block (0-based)."""

    text: str
    offset: int
    placeholders: list[str] = field(default_factory=list)
    """``<name>`` found outside single quotes and heredoc bodies."""
    output: list[str] = field(default_factory=list)
    """The output a console block shows after the command."""


@dataclass
class _State:
    quote: str | None = None
    depth: int = 0
    parens: int = 0
    case: int = 0
    heredocs: list[tuple[str, bool]] = field(default_factory=list)
    previous: str = ""

    @property
    def open(self) -> bool:
        return bool(self.quote or self.depth > 0 or self.parens > 0 or self.heredocs)

    @property
    def in_heredoc(self) -> bool:
        """The next line belongs to a heredoc body."""
        return bool(self.heredocs) and not self.quote


def split_commands(content: str) -> list[Command]:
    """The commands of a ``bash``/``sh`` block, in order."""
    splitter = _Splitter()
    for offset, line in enumerate(content.splitlines()):
        if splitter.state.in_heredoc:
            splitter.heredoc_line(line)
        else:
            splitter.code_line(line, offset)
        splitter.end_line()
    return splitter.done()


def clean_command(command: str) -> Command:
    """A single command (a ``console`` line) without its trailing comment."""
    commands = split_commands(command)
    if not commands:
        return Command("", 0)
    first = commands[0]
    for more in commands[1:]:
        first.text += "\n" + more.text
        first.placeholders += more.placeholders
    return first


@dataclass
class _Splitter:
    """The commands found so far, the one being read and the scanner state."""

    commands: list[Command] = field(default_factory=list)
    current: Command | None = None
    state: _State = field(default_factory=_State)

    def heredoc_line(self, line: str) -> None:
        """A line of a heredoc body: typed as it is; the delimiter closes the heredoc."""
        assert self.current is not None
        self.current.text += "\n" + line
        delimiter, strip_tabs = self.state.heredocs[0]
        if (line.lstrip("\t") if strip_tabs else line) == delimiter:
            self.state.heredocs.pop(0)

    def code_line(self, line: str, offset: int) -> None:
        """A line of shell code: its code, without the comment, joins the current command."""
        placeholders = self.current.placeholders if self.current else []
        code = _Scanner(line, self.state, placeholders).code()
        if self.current is None:
            if code.strip():
                self.current = Command(code, offset, placeholders)
        elif code.strip() or self.state.quote:
            self.current.text += "\n" + code

    def end_line(self) -> None:
        """Close the current command when the shell would run it after this line."""
        command = self._complete()
        if command is not None:
            self.commands.append(command)
            self.current, self.state = None, _State()

    def done(self) -> list[Command]:
        """All commands, the last one also when it is left open."""
        if self.current is not None:
            self.commands.append(self.current)
        return self.commands

    def _complete(self) -> Command | None:
        """The current command if nothing keeps it open (quotes, compounds, a continuation)."""
        if self.current is None or self.state.open:
            return None
        return None if self.current.text.rstrip().endswith(_CONTINUES) else self.current


@dataclass
class _Scanner:
    """One line outside heredoc bodies: its code without the comment, updating ``state``."""

    line: str
    state: _State
    placeholders: list[str]
    out: list[str] = field(default_factory=list)
    word: str = ""
    index: int = 0

    def code(self) -> str:
        """``line`` without its comment (quotes, keywords and heredocs go into ``state``)."""
        self.state.previous = ""  # every line starts in command position
        while self.index < len(self.line) and not self._at_comment():
            taken = self._length()
            self.out.append(self.line[self.index : self.index + taken])
            self.index += taken
        self._end_word()
        return "".join(self.out).rstrip()

    def _at_comment(self) -> bool:
        """A ``#`` that starts a word outside quotes: a comment runs to the end of the line."""
        if self.state.quote or self.line[self.index] != "#":
            return False
        return not self.word and self._after_separator()

    def _after_separator(self) -> bool:
        return not self.out or self.out[-1][-1:] in " \t;&|("

    def _length(self) -> int:
        """Characters taken at ``index``, with what they do to the word and the state."""
        char = self.line[self.index]
        if self.state.quote:
            return self._quoted()
        if char == "\\":
            self.word += self.line[self.index + 1 : self.index + 2]
            return 2
        if char == "<":
            taken = self._angle()
            self.word += self.line[self.index : self.index + taken]
            return taken
        if char in " \t;&|()":
            self._end_word()
            self._operator()
        else:
            self.state.quote = char if char in "'\"" else None
            self.word += char
        return 1

    def _quoted(self) -> int:
        """Characters taken inside quotes; closes the quote at its end."""
        char = self.line[self.index]
        if self.state.quote == '"':
            if char == "\\":
                return 2
            if char == "<":
                self._placeholder()
        if char == self.state.quote:
            self.state.quote = None
        return 1

    def _angle(self) -> int:
        """Characters taken by a ``<`` outside quotes: a heredoc operator, or just the ``<``."""
        before = self.line[self.index - 1 : self.index]
        here_string = "<" in (before, self.line[self.index + 2 : self.index + 3])
        if not here_string and (heredoc := _HEREDOC.match(self.line, self.index)):
            self.state.heredocs.append((heredoc[3], heredoc[1] == "-"))
            return len(heredoc[0])
        if before != "<":
            self._placeholder()
        return 1

    def _placeholder(self) -> None:
        """Record the ``<name>`` at ``index``, if there is one."""
        if placeholder := _PLACEHOLDER.match(self.line, self.index):
            self.placeholders.append(placeholder[0])

    def _end_word(self) -> None:
        """Count the word just ended: a keyword in command position opens or closes a compound."""
        word, self.word = self.word, ""
        if not word:
            return
        state = self.state
        if state.previous in _COMMAND_START:
            if word in _OPENERS:
                state.depth += 1
                state.case += word == "case"
            elif word in _CLOSERS and state.depth:
                state.depth -= 1
                state.case -= word == "esac" and state.case > 0
        state.previous = word

    def _operator(self) -> None:
        """Count a separator at ``index``: parentheses outside ``case`` open a subshell."""
        char = self.line[self.index]
        if char in " \t":
            return
        if not self.state.case:
            if char == "(":
                self.state.parens += 1
            elif char == ")" and self.state.parens:
                self.state.parens -= 1
        self.state.previous = char
