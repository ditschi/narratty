"""What the commands that run the demo share: handing over to a container, showing progress."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING

import typer

if TYPE_CHECKING:
    from pathlib import Path


def exit_if_delegated(code: int | None) -> None:
    """End the command with ``code`` when a container ran it (``delegate`` returned a code)."""
    if code is not None:
        raise typer.Exit(code)


@contextmanager
def progress(spec: Path, status: str) -> Iterator[Callable[[str], None]]:
    """Show ``status`` while working on ``spec``; yield a log that updates it and prints each message.

    Errors raised inside point at the spec's source (Markdown file and line) where they can.
    """
    from narratty.spec.compile import located
    from narratty.ui.console import err

    with err.status(status) as shown, located(spec):

        def log(message: str) -> None:
            shown.update(message)
            err.print(f"[dim]{message}[/]", highlight=False, soft_wrap=True)

        yield log
