"""Load ``.narratty.yaml`` into a :class:`Spec`, reporting errors with file positions."""

from __future__ import annotations

import base64
import difflib
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple

from packaging.version import Version
from pydantic import BaseModel, ValidationError
from pydantic_core import ErrorDetails
from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap, CommentedSeq
from ruamel.yaml.error import MarkedYAMLError

from narratty import __version__
from narratty.errors import ExitCode, NarrattyError
from narratty.spec.model import ACTION_KEYS, MarkdownEntry, MarkdownNarration, Spec, parse_requirement

if TYPE_CHECKING:
    from narratty.spec.markdown import ExpandedScene

SPEC_SUFFIXES = (".narratty.yaml", ".narratty.yml")
MARKDOWN_SUFFIXES = (".md", ".markdown")


def is_markdown(path: Path) -> bool:
    """Whether ``path`` is a Markdown doc, built on its own with the spec it implies."""
    return path.suffix.lower() in MARKDOWN_SUFFIXES


@dataclass(frozen=True)
class Issue:
    """One problem found in a spec, with a 1-based position when known.

    ``file`` is set when the problem is in another file than the spec (a Markdown doc).
    """

    path: str
    message: str
    line: int | None = None
    column: int | None = None
    file: Path | None = None

    def render(self, file: Path) -> str:
        """``file:line:col: path: message`` (position omitted when unknown)."""
        where = str(self.file or file)
        if self.line is not None:
            where += f":{self.line}:{self.column or 1}"
        prefix = f"{self.path}: " if self.path else ""
        return f"{where}: {prefix}{self.message}"


class SpecError(NarrattyError):
    """The spec could not be read or failed validation."""

    exit_code = ExitCode.VALIDATION

    def __init__(self, file: Path, issues: list[Issue]) -> None:
        self.file = file
        self.issues = issues
        count = len(issues)
        summary = f"{file}: {count} problem{'s' if count != 1 else ''}\n" + "\n".join(
            f"  {issue.render(file)}" for issue in issues
        )
        super().__init__(summary, hint=_hint(issues))


SCHEMA_HINT = "Run `narratty schema` for the full list of keys."
YAML_HINT = (
    "Quote YAML values that contain `{`, `}`, `[`, `:` followed by a space, `#` or a leading "
    '`/`, `*` or `&`: `{title: "GET /orders/{id}"}`.'
)


def _hint(issues: list[Issue]) -> str | None:
    """How to fix ``issues``: quoting for YAML that does not parse, else the schema."""
    if issues and all("invalid YAML" in issue.message for issue in issues):
        return YAML_HINT
    if issues and all(_in_markdown(issue) for issue in issues):
        return None  # a Markdown doc: the message says what to write, the schema does not
    return SCHEMA_HINT


def _in_markdown(issue: Issue) -> bool:
    """Whether ``issue`` is in a Markdown doc rather than in the spec."""
    return issue.file is not None and issue.file.suffix in MARKDOWN_SUFFIXES


def _field_names(model: type[BaseModel], seen: set[type[BaseModel]] | None = None) -> set[str]:
    """Every key used anywhere in the spec schema (for "did you mean" hints)."""
    seen = seen if seen is not None else set()
    if model in seen:
        return set()
    seen.add(model)
    names = set(model.model_fields)
    for field in model.model_fields.values():
        for candidate in _nested_models(field.annotation):
            names |= _field_names(candidate, seen)
    return names


def _nested_models(annotation: Any) -> list[type[BaseModel]]:
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return [annotation]
    found: list[type[BaseModel]] = []
    for arg in getattr(annotation, "__args__", ()) or ():
        found += _nested_models(arg)
    for meta in getattr(annotation, "__metadata__", ()) or ():
        found += _nested_models(meta)
    return found


_KNOWN_KEYS = sorted(_field_names(Spec) | _field_names(MarkdownEntry))


def format_path(loc: tuple[int | str, ...]) -> str:
    out = ""
    for part in loc:
        out += f"[{part}]" if isinstance(part, int) else (f".{part}" if out else str(part))
    return out


def position(data: Any, loc: tuple[int | str, ...]) -> tuple[int | None, int | None]:
    """Best-effort 1-based (line, column) of ``loc`` inside ruamel round-trip data."""
    line: int | None = None
    column: int | None = None
    node = data
    for part in loc:
        try:
            match node, part:
                case CommentedMap(), _ if part in node:
                    row, col = node.lc.key(part)
                case CommentedSeq(), int(index) if index < len(node):
                    row, col = node.lc.item(index)
                case _:
                    break
            node = node[part]
        except (KeyError, TypeError, AttributeError):  # pragma: no cover - defensive
            break
        line, column = row + 1, col + 1
    return line, column


def _message(error: ErrorDetails) -> str:
    kind = error["type"]
    if kind == "extra_forbidden":
        return _unknown_key(error)
    if kind == "invalid_action":
        return _unknown_action(error)
    if kind == "missing":
        return f"missing required key {_key(error)!r}"
    msg = str(error["msg"])
    return msg.removeprefix("Value error, ")


def _key(error: ErrorDetails) -> int | str:
    return error["loc"][-1] if error["loc"] else ""


def _unknown_key(error: ErrorDetails) -> str:
    key = _key(error)
    message = f"unknown key {key!r}"
    match = difflib.get_close_matches(str(key), _KNOWN_KEYS, n=1)
    if match and match[0] == key:  # a key of another place, or of a newer narratty here
        return (
            f"{message} here; narratty {__version__} knows it only elsewhere, "
            "so the spec may be meant for a newer narratty (or image)"
        )
    return f"{message} (did you mean {match[0]!r}?)" if match else message


def _unknown_action(error: ErrorDetails) -> str:
    given = error.get("input")
    if not (isinstance(given, dict) and len(given) == 1):
        return str(error["msg"])
    name = str(next(iter(given)))
    match = difflib.get_close_matches(name, ACTION_KEYS, n=1)
    hint = f" (did you mean {match[0]!r}?)" if match else ""
    return f"unknown action {name!r}{hint}"


def _strip_union_tags(loc: tuple[int | str, ...]) -> tuple[int | str, ...]:
    """Drop the discriminator tag Pydantic inserts for action unions (``…, 'hold', 'hold'``)."""
    out: list[int | str] = []
    for part in loc:
        if isinstance(part, str) and out[-1:] == [part]:
            continue
        out.append(part)
    return tuple(out)


def to_plain(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): to_plain(v) for k, v in value.items()}
    if isinstance(value, list):
        return [to_plain(v) for v in value]
    if isinstance(value, str):
        return str(value)
    return value


def parse_spec(text: str, file: Path) -> Spec:
    """Parse YAML ``text`` (from ``file``) into a validated :class:`Spec`."""
    return parse_document(text, file)[0]


def check_required_version(data: dict[Any, Any], file: Path, installed: str | None = None) -> None:
    """Fail early when ``requires.narratty`` excludes this narratty.

    Runs before validation, so a spec for a newer narratty reports the version it needs
    instead of its unknown keys. Untagged source builds (``0.0.0+unknown``) are not checked.
    """
    requires = data.get("requires")
    wanted = requires.get("narratty") if isinstance(requires, dict) else None
    current = installed or __version__
    if not isinstance(wanted, str) or current.startswith("0.0.0"):
        return
    try:
        specifier = parse_requirement(wanted)
    except ValueError:
        return  # reported with its position by model validation
    if not specifier.contains(Version(current), prereleases=True):
        line, column = position(data, ("requires", "narratty"))
        message = f"this spec needs narratty {wanted}, but {current} is installed; upgrade narratty"
        raise SpecError(file, [Issue("requires.narratty", message, line, column)])


class Document(NamedTuple):
    """A validated spec with the YAML as written and where each of its scenes came from."""

    spec: Spec
    data: dict[Any, Any]
    origins: list[int | ExpandedScene]
    """Per scene of ``spec``: its index in ``data["scenes"]``, or the Markdown it came from."""


def _load_yaml(text: str, file: Path) -> dict[Any, Any]:
    if is_markdown(file):
        return _implied(text, file)
    yaml = YAML(typ="rt")
    try:
        data = yaml.load(text)
    except MarkedYAMLError as error:
        raise SpecError(file, [_yaml_issue(error, text)]) from error
    if not isinstance(data, dict):
        raise SpecError(file, [Issue("", "the spec must be a YAML mapping with a 'scenes' list", 1, 1)])
    return data


def _yaml_issue(error: MarkedYAMLError, text: str) -> Issue:
    """Where and why ``text`` is not valid YAML."""
    message = f"invalid YAML: {error.problem}"
    mark = error.problem_mark
    if mark is None:
        return Issue("", message)
    line = mark.line + 1
    lines = text.splitlines()
    # a Markdown bullet (``* item``) used as a list marker
    if line <= len(lines) and lines[line - 1].lstrip().startswith("* "):
        message = "invalid YAML: list items start with '- ', not '* ' ('*' starts an alias in YAML)"
    return Issue("", message, line, mark.column + 1)


def _implied(text: str, doc: Path) -> dict[Any, Any]:
    """The spec of a doc built on its own; ``text`` is its spec comment's YAML."""
    from narratty.spec.markdown import implied_spec

    try:
        data = YAML(typ="rt").load(text) if text.strip() else CommentedMap()
    except MarkedYAMLError as error:
        mark = error.problem_mark
        line, column = (mark.line + 1, mark.column + 1) if mark is not None else (None, None)
        raise SpecError(
            doc, [Issue("", f"spec comment: invalid YAML: {error.problem}", line, column)]
        ) from error
    if not isinstance(data, CommentedMap):
        line = len(text) - len(text.lstrip("\n")) + 1
        raise SpecError(doc, [Issue("", "spec comment: expected a YAML mapping of spec keys", line)])
    return implied_spec(data, doc)


@dataclass(frozen=True)
class _Source:
    """The spec's YAML as written (with line numbers) and its file: where issues are placed."""

    data: dict[Any, Any]
    file: Path

    def issue(self, loc: tuple[int | str, ...], message: str) -> Issue:
        """An issue at ``loc``, positioned in the YAML."""
        return Issue(format_path(loc), message, *position(self.data, loc))


def _validation_issues(
    error: ValidationError, source: _Source, prefix: tuple[int | str, ...] = ()
) -> list[Issue]:
    return [
        source.issue((*prefix, *_strip_union_tags(tuple(item["loc"]))), _message(item))
        for item in error.errors()
    ]


def _expand_scenes(source: _Source) -> tuple[list[Any], list[int | ExpandedScene]]:
    """The spec's scenes with each ``markdown`` entry replaced by its scenes."""
    default: MarkdownNarration = "none" if source.data.get("narration") == "none" else "all"
    scenes: list[Any] = []
    origins: list[int | ExpandedScene] = []
    issues: list[Issue] = []
    for index, raw in enumerate(source.data["scenes"]):
        if not (isinstance(raw, dict) and "markdown" in raw):
            scenes.append(to_plain(raw))
            origins.append(index)
            continue
        try:
            expanded = _expand_markdown(source, index, default)
        except SpecError as error:
            issues += error.issues
            continue
        scenes += [scene.data for scene in expanded]
        origins += expanded
    if issues:
        raise SpecError(source.file, issues)
    return scenes, origins


def _expand_markdown(source: _Source, index: int, default: MarkdownNarration) -> list[ExpandedScene]:
    """The scenes of the ``markdown`` entry ``scenes[index]``; its problems raise :class:`SpecError`."""
    from narratty.spec.markdown import EntryError, expand_entry

    try:
        entry = MarkdownEntry.model_validate(to_plain(source.data["scenes"][index]))
    except ValidationError as error:
        raise SpecError(source.file, _validation_issues(error, source, ("scenes", index))) from error
    path = source.file.parent / entry.markdown
    if not path.is_file():
        raise SpecError(source.file, [source.issue(("scenes", index, "markdown"), f"no such file: {path}")])
    try:
        return expand_entry(entry, path, entry.narration or default)
    except SpecError as error:
        issues = [issue if issue.file else _in_file(issue, error.file) for issue in error.issues]
        raise SpecError(source.file, issues) from error
    except EntryError as error:
        raise SpecError(source.file, [source.issue(("scenes", index, *error.loc), error.message)]) from error


def _in_file(issue: Issue, file: Path) -> Issue:
    return Issue(issue.path, issue.message, issue.line, issue.column, file)


def _scene_index(loc: tuple[int | str, ...]) -> int | None:
    """The index of the scene ``loc`` points into, if any."""
    match loc:
        case ("scenes", int(index), *_):
            return index
    return None


def _scene_issue(item: ErrorDetails, origins: list[int | ExpandedScene], source: _Source) -> Issue:
    """An issue of the expanded spec, positioned where the scene was written."""
    loc = _strip_union_tags(tuple(item["loc"]))
    index = _scene_index(loc)
    origin = origins[index] if index is not None else None
    if isinstance(origin, int):
        loc = ("scenes", origin, *loc[2:])
    elif origin is not None:
        scene_id = origin.data.get("id")
        rest = format_path(loc[2:])
        path = f"scene {scene_id!r}" + (f": {rest}" if rest else "")
        return Issue(path, _message(item), origin.line, None, origin.file)
    return source.issue(loc, _message(item))


def parse_document(text: str, file: Path) -> Document:
    """Like :func:`parse_spec`, plus the YAML as written (with line numbers).

    ``markdown`` entries in ``scenes`` are expanded into the scenes of their doc.
    """
    data = _load_yaml(text, file)
    check_required_version(data, file)
    source = _Source(data, file)
    plain = to_plain(data)
    origins: list[int | ExpandedScene] = []
    if isinstance(data.get("scenes"), list):
        plain["scenes"], origins = _expand_scenes(source)
    _embed_slide_css(plain, source)
    try:
        return Document(Spec.model_validate(plain), data, origins)
    except ValidationError as error:
        issues = [_scene_issue(item, origins, source) for item in error.errors()]
        raise SpecError(file, issues) from error


def _embed_slide_css(plain: dict[str, Any], source: _Source) -> None:
    """``slides.css`` read from its file into a ``data:`` URL, so sandboxed runs have it too."""
    slides = plain.get("slides")
    if not isinstance(slides, dict):
        return
    css = slides.get("css")
    if not isinstance(css, str):
        return
    if not css or css.startswith("data:"):  # nothing to read
        return
    try:
        content = (source.file.parent / css).read_bytes()
    except OSError as error:
        message = f"cannot read {css}: {error.strerror or error}"
        raise SpecError(source.file, [source.issue(("slides", "css"), message)]) from error
    slides["css"] = "data:text/css;base64," + base64.b64encode(content).decode("ascii")
    source.data["slides"]["css"] = slides["css"]  # the compiled spec a container gets is written from this


def read_spec_text(path: Path) -> str:
    """The text of the spec at ``path``; for a Markdown doc, the YAML of its spec comment."""
    if is_markdown(path):
        from narratty.spec.markdown import spec_comment_text

        return spec_comment_text(path)
    try:
        return path.read_text(encoding="utf-8")
    except OSError as error:
        raise SpecError(path, [Issue("", f"cannot read file: {error.strerror or error}")]) from error


def load_spec(path: Path) -> Spec:
    """Read and validate the spec at ``path``."""
    return parse_spec(read_spec_text(path), path)
