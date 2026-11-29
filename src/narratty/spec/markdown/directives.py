"""The options a doc gives in ``narratty:`` comments and in a block's ``narratty="…"`` attribute."""

# aihealth: disable=primitive_obsession -- checks raw YAML values and option text, plain values by nature

from __future__ import annotations

import base64
import re
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Any, TypeGuard

from narratty.spec.loader import SpecError
from narratty.spec.markdown.parse import Block, Code, Comment
from narratty.spec.markdown.source import fail
from narratty.spec.model import Overlay, to_ms

BLOCK_OPTIONS = ("no-run", "hidden", "expect-failure", "any-output", "show")
RUN_KEYS = ("say", "instead", "lines", "until", "then", "timeout")
"""Keys of the ``run`` comment, also written ``key=value`` in a block's ``narratty="…"``."""
SAY = ("before", "during", "after")
UNTIL_TIMEOUT_MS = 30_000
COMMENT_KINDS = (
    "skip",
    "skip-rest",
    "say",
    "overlay",
    "hidden",
    "browser",
    "pause",
    "table",
    "slide",
    "focus",
    "run",
    "clear",
    "spec",
)
LOOK_KEYS = ("title", "theme", "rows", "html", "focus")
SLIDE_KEYS = (*LOOK_KEYS, "hold")
TABLE_KEYS = ("say", "pause", "title", "theme", "rows", "hold")
HOLDS = ("next-block", "next-heading")
"""How long a slide stays for the text after it: up to the next block, or heading."""
MAX_URL_CHARS = 2 * 1024 * 1024  # Chromium does not load longer URLs
COMMENT = re.compile(r"^\s*narratty:\s*(?P<kind>[\w-]*)(?P<body>.*)$", re.DOTALL)


@dataclass(frozen=True)
class Origin:
    """Where options come from, for their errors: a block and what it is (``run comment``)."""

    block: Block
    what: str

    def error(self, message: str) -> SpecError:
        """An error about these options at their block (raise it)."""
        return fail(self.block.file, self.block.line, f"{self.what}: {message}")

    def part(self, key: str) -> Origin:
        """The origin of the option ``key`` of these options."""
        return Origin(self.block, f"{self.what}: {key}")


@dataclass(frozen=True)
class Directive:
    """A ``narratty:`` comment: its kind and the text after it."""

    block: Comment
    kind: str
    body: str

    @classmethod
    def parse(cls, block: Comment) -> Directive | None:
        """The directive ``block`` holds; None for an ordinary comment."""
        match = COMMENT.match(block.text)
        return None if match is None else cls(block, match["kind"], match["body"].strip())

    @property
    def origin(self) -> Origin:
        return Origin(self.block, f"{self.kind} comment")

    def error(self, message: str) -> SpecError:
        """An error about this comment (raise it)."""
        return self.origin.error(message)

    def value(self) -> Any:
        """The body read as YAML."""
        return yaml_value(self.body, self.block, self.kind)

    def options(self, keys: Sequence[str]) -> dict[str, Any]:
        """The mapping the comment takes, with only ``keys``."""
        options = self.value() if self.body else {}
        if not isinstance(options, dict):
            raise self.error(f"expected a mapping such as {{{keys[0]}: ...}}")
        if unknown := sorted(set(options) - set(keys)):
            raise self.error(f"unknown key {unknown[0]!r}; expected one of {', '.join(keys)}")
        return options

    def check_hold(self, options: dict[str, Any]) -> None:
        """The ``hold`` of a slide or table comment must be one of ``HOLDS``."""
        if "hold" in options and options["hold"] not in HOLDS:
            raise self.error(f"hold must be {' or '.join(HOLDS)}, got {options['hold']!r}")

    def embed_html(self, name: str) -> str:
        """The HTML file ``name`` next to the doc as a ``data:`` URL."""
        path = self.block.file.parent / name
        if not path.is_file():
            raise self.error(f"file not found: {name}")
        url = data_url("text/html", path.read_bytes())
        if len(url) > MAX_URL_CHARS:
            raise fail(
                self.block.file,
                self.block.line,
                f"{name} is too large to embed (Chromium loads data: URLs up to 2 MB)",
            )
        return url


def data_url(mime: str, data: bytes) -> str:
    return f"data:{mime};base64,{base64.b64encode(data).decode()}"


def yaml_value(text: str, block: Block, kind: str) -> Any:
    """``text`` read as YAML; an error names the ``kind`` of comment it comes from."""
    from ruamel.yaml import YAML
    from ruamel.yaml.error import YAMLError

    try:
        value = YAML(typ="safe").load(text)
    except YAMLError as error:
        raise fail(block.file, block.line, f"{kind} comment: invalid YAML: {error}") from error
    return value


def overlay_value(directive: Directive) -> Any:
    """An overlay comment's value: a ``{...}`` mapping, a mapping of overlay keys, else the text."""
    from ruamel.yaml import YAML
    from ruamel.yaml.error import YAMLError

    body = directive.body
    if body.startswith("{"):
        return directive.value()
    try:
        value = YAML(typ="safe").load(body)
    except YAMLError:
        return body
    if isinstance(value, dict) and {"text"} <= set(value) <= set(Overlay.model_fields):
        return value
    return body


def is_int(value: object) -> TypeGuard[int]:
    """Whether ``value`` is a whole number (``True`` is not)."""
    return isinstance(value, int) and not isinstance(value, bool)


def duration(value: Any, origin: Origin) -> int:
    """``value`` (``800ms``, ``1.5s``, a number of ms) in milliseconds."""
    ms = to_ms(value.strip() if isinstance(value, str) else value)
    if not (is_int(ms) and ms >= 0):
        raise origin.error(f"expected a duration such as 800ms or 1.5s, got {value!r}")
    return ms


def is_sayable(value: Any) -> bool:
    """Whether ``value`` is a text or a list of texts."""
    if isinstance(value, list):
        return all(isinstance(text, str) for text in value)
    return isinstance(value, str)


# ── block attribute ───────────────────────────────────────────────────────────


@dataclass(frozen=True)
class BlockOptions:
    """A code block with the words and the ``key=value`` options of its ``narratty="…"`` attribute."""

    block: Code
    words: set[str]
    keyed: dict[str, str]

    @classmethod
    def of(cls, block: Code) -> BlockOptions:
        """The options of ``block``, all known ones."""
        words = {word for word in block.options if "=" not in word}
        keyed = dict(word.split("=", 1) for word in block.options if "=" in word)
        if unknown := sorted(words - set(BLOCK_OPTIONS)) or sorted(set(keyed) - set(RUN_KEYS)):
            expected = ", ".join([*BLOCK_OPTIONS, *(f"{key}=…" for key in RUN_KEYS)])
            message = f"unknown narratty option {unknown[0]!r}; expected one of {expected}"
            raise fail(block.file, block.line, message)
        return cls(block, words, keyed)

    def error(self, message: str) -> SpecError:
        """An error at the block (raise it)."""
        return fail(self.block.file, self.block.line, message)

    def shown(self) -> BlockOptions:
        """These options with ``show``."""
        return replace(self, words=self.words | {"show"})

    def run_options(self) -> dict[str, Any]:
        """The ``key=value`` options, checked as run options."""
        return run_options(self.keyed, Origin(self.block, "narratty attribute"))

    def check_unkeyed(self) -> None:
        """A block that does not run takes no ``key=value`` options."""
        if self.keyed:
            raise self.error(f"'{sorted(self.keyed)[0]}=…' only applies to shell and console blocks")

    def check_none(self) -> None:
        """A Mermaid block takes no options at all."""
        if self.words or self.keyed:
            first = sorted(self.words)[0] if self.words else f"{sorted(self.keyed)[0]}=…"
            raise self.error(f"{first!r} only applies to shell and console blocks")


# ── run options ───────────────────────────────────────────────────────────────


def run_options(raw: dict[str, Any], origin: Origin) -> dict[str, Any]:
    """The options of a run comment or ``narratty`` attribute, checked and filled in."""
    options = dict(raw)
    _check_say_instead(options, origin)
    if "lines" in options:
        options["lines"] = _lines(options["lines"], origin)
    if "until" in options:
        return options | _until(options, origin)
    if extra := [key for key in ("then", "timeout") if key in options]:
        raise origin.error(f"{extra[0]} needs until")
    return options


def _check_say_instead(options: dict[str, Any], origin: Origin) -> None:
    if "say" in options and options["say"] not in SAY:
        raise origin.error(f"say must be one of {', '.join(SAY)}, got {options['say']!r}")
    if "instead" in options and not _is_command(options["instead"]):
        raise origin.error("instead must be the command to run")


def _is_command(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _lines(value: Any, origin: Origin) -> int:
    lines = int(value) if isinstance(value, str) and value.isdigit() else value
    if not (is_int(lines) and lines >= 1):
        raise origin.error(f"lines must be a number of lines such as 10, got {value!r}")
    return lines


def _until(options: dict[str, Any], origin: Origin) -> dict[str, Any]:
    """``until``, ``then`` (as an action) and ``timeout`` (in ms) of run options."""
    until = options["until"]
    if not isinstance(until, str) or not until:
        raise origin.error("until must be a regular expression")
    try:
        re.compile(until)
    except re.error as error:
        raise origin.error(f"until is not a valid regular expression: {error}") from error
    then = options.get("then", "C-c")
    if not isinstance(then, str):
        raise origin.error(f"then must be a key such as C-c or q, got {then!r}")
    return {
        "then": {"ctrl_sequence": then} if then.startswith("C-") else {"key": then},
        "timeout": duration(options.get("timeout", UNTIL_TIMEOUT_MS), origin.part("timeout")),
    }
