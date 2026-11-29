"""The text on a terminal's screen, followed from what the programs print.

The cast recorder matches ``wait`` patterns against it, without a full terminal emulator.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

_CLEAR = re.compile(r"\x1b\[2J|\x1bc")
ESCAPE = re.compile(
    r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b\[[0-?]*[ -/]*[@-~]|\x1b[()*+].|\x1b[@-Z\\-_]|\x1b."
)


_ERASE_LINE = re.compile(r"\x1b\[0?K")


@dataclass
class ScreenText:
    """The printed text since the last clear, without escape sequences.

    Close enough to the screen for ``wait`` patterns on command output: a carriage
    return moves to the start of the line, and what follows overwrites it (zsh redraws
    its prompt that way); erase to the end of the line is followed. Other cursor
    movement inside full-screen programs is not modelled.
    """

    rows: int
    lines: list[str] = field(default_factory=lambda: [""])
    column: int = 0

    def feed(self, data: str) -> None:
        """Add printed output."""
        cleared = list(_CLEAR.finditer(data))
        if cleared:
            self.lines, self.column = [""], 0
            data = data[cleared[-1].end() :]
        position = 0
        for escape in ESCAPE.finditer(data):
            self._text(data[position : escape.start()])
            if _ERASE_LINE.fullmatch(escape.group()):
                self.lines[-1] = self.lines[-1][: self.column]
            position = escape.end()
        self._text(data[position:])
        del self.lines[: -self.rows]

    def _text(self, text: str) -> None:
        for char in text:
            if char == "\n":
                self.lines.append("")
                self.column = 0
            elif char == "\r":
                self.column = 0
            elif char == "\b":
                self.column = max(0, self.column - 1)
            elif char >= " " or char == "\t":
                line = self.lines[-1]
                if self.column == len(line):  # the usual case: appending
                    self.lines[-1] = line + char
                else:
                    line = line.ljust(self.column)
                    self.lines[-1] = line[: self.column] + char + line[self.column + 1 :]
                self.column += 1

    @property
    def text(self) -> str:
        """The visible lines."""
        return "\n".join(self.lines)
