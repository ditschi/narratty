"""``narratty doctor``: preflight checks for the selected runtime."""

from __future__ import annotations

from typing import TYPE_CHECKING

from narratty.cli.options import RuntimeOption
from narratty.runtime import Runtime

if TYPE_CHECKING:
    from rich.table import Table

    from narratty.doctor import CheckResult, ProviderCheck

_OK = "[green]ok[/]"
_MISSING = "[red]missing[/]"
_OPTIONAL = "[yellow]optional[/]"


def doctor_command(runtime: Runtime = RuntimeOption) -> None:
    """Check that the tools the selected runtime needs are installed."""
    # Imported lazily so ``--help`` and shell completion stay fast.
    from rich.table import Table

    from narratty.doctor import run_checks
    from narratty.errors import MissingDependencyError
    from narratty.runtime import resolve_runtime
    from narratty.ui.console import out

    resolved = resolve_runtime(runtime)
    out.print(f"runtime: [bold]{resolved.runtime.value}[/] ({resolved.reason})", highlight=False)

    table = Table(show_header=True, header_style="bold")
    table.add_column("tool")
    table.add_column("status")
    table.add_column("used for")
    table.add_column("path / how to install", overflow="fold")
    missing = _add_tools(table, run_checks(resolved))
    if resolved.runtime is Runtime.NATIVE:
        missing += _add_providers(table)
        _add_mermaid(table)
    out.print(table)

    if missing:
        raise MissingDependencyError(
            f"missing: {', '.join(missing)}",
            hint="Install the tools listed above, or use --runtime docker to render in a container.",
        )


def _add_tools(table: Table, results: list[CheckResult]) -> list[str]:
    """A row per tool looked up on PATH; returns the missing ones."""
    from rich.markup import escape

    for result in results:
        detail = result.path if result.path is not None else result.tool.install_hint
        table.add_row(result.tool.name, _OK if result.ok else _MISSING, result.tool.purpose, escape(detail))
    return [result.tool.name for result in results if not result.ok]


def _provider_status(check: ProviderCheck) -> str:
    """ok, missing (a required provider) or optional."""
    if check.ok:
        return _OK
    return _MISSING if check.required else _OPTIONAL


def _add_providers(table: Table) -> list[str]:
    """A row per TTS provider; returns the required ones that cannot run."""
    from rich.markup import escape

    from narratty.doctor import provider_checks
    from narratty.paths import data_dir

    checks = provider_checks(data_dir())
    for check in checks:
        purpose = "text-to-speech" + ("" if check.required else " (optional)")
        table.add_row(check.name, _provider_status(check), purpose, escape(check.reason or "installed"))
    return [check.name for check in checks if check.required and not check.ok]


def _add_mermaid(table: Table) -> None:
    """A row for the Mermaid script browser views use, which is optional."""
    from rich.markup import escape

    from narratty.errors import MissingDependencyError
    from narratty.render.browser import MERMAID_FILE, find_mermaid

    purpose = "Mermaid diagrams in browser views (optional)"
    try:
        table.add_row(MERMAID_FILE, _OK, purpose, escape(str(find_mermaid())))
    except MissingDependencyError as error:
        table.add_row(MERMAID_FILE, _OPTIONAL, purpose, escape(error.hint or error.message))
