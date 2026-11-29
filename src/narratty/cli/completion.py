"""Shell-completion callbacks. They must stay cheap: no heavy imports, no I/O beyond listdir."""

from __future__ import annotations

import os

import typer

SPEC_SUFFIXES = (".narratty.yaml", ".narratty.yml", ".md", ".markdown")


def complete_spec_path(incomplete: str) -> list[str]:
    """Complete spec files (``*.narratty.yaml``), Markdown docs and directories to descend into."""
    directory, _, prefix = incomplete.rpartition("/")
    absolute = incomplete.startswith("/")
    try:
        entries = sorted(os.scandir(directory or ("/" if absolute else ".")), key=lambda entry: entry.name)
    except OSError:
        return []
    head = f"{directory}/" if directory or absolute else ""
    return [f"{head}{name}" for entry in entries if (name := _completion(entry, prefix)) is not None]


def _completion(entry: os.DirEntry[str], prefix: str) -> str | None:
    """``entry``'s name (with ``/`` for a directory) when it completes ``prefix``, else None."""
    if not _offered(entry.name, prefix):
        return None
    try:
        is_dir = entry.is_dir()
    except OSError:  # pragma: no cover - broken symlink race
        return None
    if is_dir:
        return f"{entry.name}/"
    return entry.name if entry.name.endswith(SPEC_SUFFIXES) else None


def _offered(name: str, prefix: str) -> bool:
    """Whether ``name`` starts with ``prefix``; hidden names only when the prefix asks for them."""
    hidden = name.startswith(".") and not prefix.startswith(".")
    return name.startswith(prefix) and not hidden


def complete_provider(incomplete: str) -> list[str]:
    """Complete TTS provider names."""
    from narratty.tts.catalog import PROVIDERS

    return [name for name in PROVIDERS if name.startswith(incomplete)]


def complete_voice(ctx: typer.Context, incomplete: str) -> list[str]:
    """Complete curated voice ids, of the ``--provider`` given on the command line if any."""
    from narratty.tts.catalog import voice_ids

    provider = ctx.params.get("provider")
    return [voice for voice in voice_ids(provider) if voice.startswith(incomplete)]
