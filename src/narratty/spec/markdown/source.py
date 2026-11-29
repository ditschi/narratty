"""Line-level preprocessing: snippet inclusion and content tab selection.

Both work on lines that remember their file and line number, so everything parsed
later can be reported where it was written, also inside an included snippet.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from narratty.spec.loader import Issue, SpecError

# pymdownx.snippets: `--8<-- "path"`, optionally `path:start:end` (1-based, inclusive).
_SNIPPET = re.compile(
    r"^(?P<indent>[ \t]*)(?P<escape>;?)-+8<-+[ \t]+(?P<q>[\"'])(?P<target>.*?)(?P=q)[ \t]*$"
)
_SNIPPET_BLOCK = re.compile(r"^[ \t]*-+8<-+[ \t]*$")
_LINES = re.compile(r"^(?P<path>.*?)(?::(?P<start>\d*)(?::(?P<end>\d*))?)?$")
_TAB = re.compile(r"^(?P<indent>[ \t]*)===\+?[ \t]+\"(?P<label>[^\"]*)\"[ \t]*$")
_FENCE = re.compile(r"^[ \t]*(?P<marker>`{3,}|~{3,})")
_MAX_DEPTH = 10


@dataclass(frozen=True)
class Line:
    """One line of text and where it was written (1-based)."""

    text: str
    file: Path
    number: int


def fail(file: Path, line: int | None, message: str) -> SpecError:
    """An error at ``file:line`` (raise it)."""
    return SpecError(file, [Issue("", message, line, 1 if line else None, file)])


def read_source(path: Path, tabs: Sequence[str] = ()) -> list[Line]:
    """The lines of the Markdown file at ``path`` with snippets inserted and one tab per set."""
    lines = _with_snippets(_read(path, None), _Includes(_snippet_bases(path)))
    return select_tabs(lines, tabs)


def _read(path: Path, at: Line | None) -> list[Line]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as error:
        where = at.file if at else path
        raise fail(
            where, at.number if at else None, f"cannot read {path}: {error.strerror or error}"
        ) from error
    return [Line(text, path, number) for number, text in enumerate(text.splitlines(), start=1)]


# ── snippets ──────────────────────────────────────────────────────────────────


def mkdocs_config(path: Path) -> tuple[Path, dict[Any, Any]] | None:
    """The folder and contents of the ``mkdocs.yml`` nearest above ``path`` (within the repo)."""
    from ruamel.yaml import YAML
    from ruamel.yaml.error import YAMLError

    for folder in path.resolve().parents:
        config = folder / "mkdocs.yml"
        if config.is_file():
            try:
                data = YAML(typ="rt").load(config.read_text(encoding="utf-8"))
            except (OSError, YAMLError):
                data = None
            return folder, data if isinstance(data, dict) else {}
        if (folder / ".git").exists():
            return None
    return None


def _snippet_bases(path: Path) -> list[Path]:
    """Where snippet paths are looked up: ``base_path`` from mkdocs.yml, else the repo root."""
    found = mkdocs_config(path)
    if found is not None:
        folder, data = found
        return [folder / base for base in _configured_bases(data)] or [folder]
    for folder in path.resolve().parents:
        if (folder / ".git").exists():
            return [folder]
    return [path.parent]


def _configured_bases(data: object) -> list[str]:
    extensions = data.get("markdown_extensions") if isinstance(data, dict) else None
    for extension in extensions if isinstance(extensions, list) else []:
        if isinstance(extension, dict) and isinstance(options := extension.get("pymdownx.snippets"), dict):
            bases = options.get("base_path", ["."])
            return [str(base) for base in ([bases] if isinstance(bases, str) else bases)]
    return []


@dataclass(frozen=True)
class _Includes:
    """Where snippet paths are looked up, and the snippets being included (outermost first)."""

    bases: list[Path]
    stack: tuple[Path, ...] = ()

    def find(self, target: str, at: Line) -> tuple[Path, re.Match[str]]:
        """The file ``target`` names and its parts (path, line range); fails if it cannot be included."""
        match = _LINES.match(target)
        assert match is not None  # the pattern matches any string
        candidates = (base / match["path"] for base in self.bases)
        path = next((candidate for candidate in candidates if candidate.is_file()), None)
        if path is None:
            hint = " (named sections are not supported)" if ":" in target and match["path"] != target else ""
            raise fail(at.file, at.number, f"snippet not found: {target}{hint}")
        if path.resolve() in self.stack or len(self.stack) >= _MAX_DEPTH:
            raise fail(at.file, at.number, f"snippet includes itself: {target}")
        return path, match

    def inside(self, path: Path) -> _Includes:
        """The includes within the snippet at ``path``."""
        return _Includes(self.bases, (*self.stack, path.resolve()))


def _with_snippets(lines: list[Line], includes: _Includes) -> list[Line]:
    out: list[Line] = []
    for line in lines:
        if _SNIPPET_BLOCK.match(line.text):
            raise fail(
                line.file,
                line.number,
                "block snippets (--8<-- on its own line) are not supported; "
                'include each file with --8<-- "path"',
            )
        match = _SNIPPET.match(line.text)
        if match is None:
            out.append(line)
        elif match["escape"]:
            out.append(Line(line.text.replace(";", "", 1), line.file, line.number))
        else:
            out += _snippet(match, line, includes)
    return out


def _snippet(snippet: re.Match[str], at: Line, includes: _Includes) -> list[Line]:
    """The lines a ``--8<--`` line includes, indented like it."""
    target = snippet["target"]
    if "://" in target:
        raise fail(at.file, at.number, f"URL snippets are not supported: {target}")
    path, parts = includes.find(target, at)
    lines = _read(path, at)
    start = int(parts["start"]) if parts["start"] else 1
    end = int(parts["end"]) if parts["end"] else len(lines)
    indent = snippet["indent"]
    lines = [
        Line(indent + line.text if line.text else "", line.file, line.number)
        for line in lines[start - 1 : end]
    ]
    return _with_snippets(lines, includes.inside(path))


# ── content tabs ──────────────────────────────────────────────────────────────


def select_tabs(lines: list[Line], preferred: Sequence[str]) -> list[Line]:
    """Keep one tab of each ``=== "label"`` set, dedented; the other lines become blank.

    Line numbers stay as they are. The kept tab is the first label in ``preferred`` that
    the set has, otherwise its first tab.
    """
    out: list[Line] = []
    fences = _Fences()
    cursor = _Cursor(lines)
    while (line := cursor.line) is not None:
        tab = None if fences.inside(line) else _TAB.match(line.text)
        if tab is None:
            out.append(cursor.take())
            continue
        out += _keep_one(_TabSet(len(tab["indent"])).read(cursor), preferred)
    return out


@dataclass
class _Fences:
    """Whether the lines read so far end inside a fenced code block."""

    fence: str | None = None

    def inside(self, line: Line) -> bool:
        """Whether ``line`` is in a fenced code block (its opening fence included)."""
        opener = _FENCE.match(line.text)
        if opener is None:
            return self.fence is not None
        marker = opener["marker"]
        if self.fence is None:
            self.fence = marker
        elif marker.startswith(self.fence) and not line.text.strip()[len(marker) :]:
            self.fence = None  # as long as the opening fence, of the same character, nothing after
        return self.fence is not None


@dataclass
class _Cursor:
    """Lines read one after the other."""

    lines: list[Line]
    index: int = 0

    @property
    def line(self) -> Line | None:
        """The next line; None at the end."""
        return self.lines[self.index] if self.index < len(self.lines) else None

    def take(self) -> Line:
        line = self.lines[self.index]
        self.index += 1
        return line


@dataclass(frozen=True)
class _Tab:
    """One tab of a set: its label, its ``===`` line and the lines inside it."""

    label: str
    header: Line
    body: list[Line]
    indent: int

    def dedented(self) -> list[Line]:
        """The lines inside the tab, without the tab's own indentation."""
        return [self._dedent(line) for line in self.body]

    def _dedent(self, line: Line) -> Line:
        text = line.text[: self.indent] + line.text[self.indent + 4 :] if line.text.strip() else ""
        return Line(text, line.file, line.number)


@dataclass(frozen=True)
class _TabSet:
    """The tabs whose ``===`` lines are indented by ``indent``."""

    indent: int

    def read(self, cursor: _Cursor) -> list[_Tab]:
        """The tabs starting at the cursor (on a tab's ``===`` line), moving past them."""
        tabs: list[_Tab] = []
        while (tab := self._header(cursor.line)) is not None:
            header = cursor.take()
            body: list[Line] = []
            while self._holds(cursor.line):
                body.append(cursor.take())
            tabs.append(_Tab(tab["label"], header, body, self.indent))
        return tabs

    def _header(self, line: Line | None) -> re.Match[str] | None:
        tab = _TAB.match(line.text) if line is not None else None
        return tab if tab and len(tab["indent"]) == self.indent else None

    def _holds(self, line: Line | None) -> bool:
        """Whether ``line`` is inside a tab: blank, or indented further than its ``===`` line."""
        if line is None:
            return False
        text = line.text
        return not text.strip() or len(text) - len(text.lstrip(" ")) >= self.indent + 4


def _keep_one(tabs: list[_Tab], preferred: Sequence[str]) -> list[Line]:
    """The chosen tab's lines (its own tabs selected too); the other tabs' lines blank."""
    labels = [tab.label for tab in tabs]
    chosen = next((labels.index(label) for label in preferred if label in labels), 0)
    out: list[Line] = []
    for number, tab in enumerate(tabs):
        out.append(_blank(tab.header))
        if number == chosen:
            out += select_tabs(tab.dedented(), preferred)
        else:
            out += [_blank(line) for line in tab.body]
    return out


def _blank(line: Line) -> Line:
    return Line("", line.file, line.number)
