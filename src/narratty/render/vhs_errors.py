"""What went wrong when VHS failed, and in which scene."""

from __future__ import annotations

import re
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from narratty.errors import RenderError

if TYPE_CHECKING:
    from narratty.render.media import LogLine

_VHS_TIMEOUT = re.compile(r'timeout waiting for "(Line|Screen) ')
_VHS_WAIT = re.compile(r"^Wait (\d+)ms ", re.MULTILINE)
_TAPE_SCENE = re.compile(r"# scene: (\S+)")


def vhs_error(tape: Path, log: Sequence[LogLine]) -> RenderError:
    """The error for a failed VHS run of ``tape`` that printed ``log``.

    A shell error or a timed-out ``Wait`` names its scene; any other failure shows the
    end of the log.
    """
    from narratty.sh import error_in

    text = "\n".join(line.text for line in log)
    if message := error_in(text):
        return RenderError(message, scene=failed_scene(tape, text))
    if timeout := vhs_timeout(tape, text):
        return timeout
    tail = "\n".join(line.text for line in log[-5:] if line.text) or "no output"
    return RenderError(f"VHS failed:\n{tail}", hint=f"The tape is at {tape}; run `vhs {tape}` to debug.")


def failed_scene(tape: Path, log: str) -> str | None:
    """The scene of the last ``Wait`` VHS ran, from its log and the tape's scene comments.

    VHS echoes each command as it runs, ``Wait`` ones as ``Wait <ms>ms ...``; the tape
    has one ``Wait+`` line for each, after the ``# scene:`` comment of its scene.
    """
    count = len(_VHS_WAIT.findall(log))
    if not count:
        return None
    try:
        lines = tape.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    scene = None
    for line in lines:
        if found := _TAPE_SCENE.match(line):
            scene = found.group(1)
        elif line.startswith("Wait+"):
            count -= 1
            if count == 0:
                return scene
        elif line == "# end card":
            scene = None
    return None


def vhs_timeout(tape: Path, log: str) -> RenderError | None:
    """The error for a VHS ``Wait`` that timed out, naming its scene; None for other failures."""
    from narratty.render.waits import TimedOutWait

    found = _VHS_TIMEOUT.search(log)
    if found is None:
        return None
    waits = _VHS_WAIT.findall(log)
    timeout_ms = int(waits[-1]) if waits else 0
    pattern = None
    if found.group(1) == "Screen":
        rest = log[found.end() :].split('" to match ', 1)[0]
        pattern = rest
    return TimedOutWait(timeout_ms, pattern, failed_scene(tape, log)).error()
