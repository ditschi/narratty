"""Helpers shared by the Markdown entry tests: expanding a doc and reading its scenes."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from narratty.spec import SpecError
from narratty.spec.markdown import expand_entry
from narratty.spec.model import MarkdownEntry

FIXTURES = Path(__file__).parent / "markdown"

SAFETY = (
    "| Hazard | Severity | Mitigation |\n"
    "|---|---|---|\n"
    "| Pinch point | high | Keep the guard closed |\n"
    "| Hot surface | | Wear `gloves` <b>always</b> |\n"
)


def expand(path: Path, **keys: object) -> list[dict[str, object]]:
    """The scenes of the Markdown entry ``path`` with ``keys``, each tagged with its source."""
    entry = MarkdownEntry.model_validate({"markdown": path.name, **keys})
    return [
        {"source": f"{scene.file.relative_to(path.parent)}:{scene.line}", **scene.data}
        for scene in expand_entry(entry, path, entry.narration or "all")
    ]


def write_doc(tmp_path: Path, body: str) -> Path:
    """Write ``body`` to doc.md in ``tmp_path``."""
    doc = tmp_path / "doc.md"
    doc.write_text(body, encoding="utf-8")
    return doc


def entry_error(tmp_path: Path, body: str, **keys: object) -> tuple[str, int | None]:
    """The message and line of the one error expanding ``body`` raises."""
    doc = write_doc(tmp_path, body)
    entry = MarkdownEntry.model_validate({"markdown": doc.name, **keys})
    with pytest.raises(SpecError) as info:
        expand_entry(entry, doc, "all")
    (issue,) = info.value.issues
    assert issue.file == doc
    return issue.message, issue.line


def slides_of(scene: dict[str, object]) -> list[dict[str, Any]]:
    """The slides a scene shows."""
    actions = scene["actions"]
    assert isinstance(actions, list)
    return [action["slide"] for action in actions if "slide" in action]
