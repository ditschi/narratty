"""The error of a ``wait`` that timed out, shared by the VHS and the asciicast recorders."""

from __future__ import annotations

from dataclasses import dataclass

from narratty.errors import RenderError

PATTERN_HINT = "Check the pattern against the command's output, or raise wait.timeout_ms."


@dataclass(frozen=True)
class TimedOutWait:
    """A ``wait`` that timed out: how long it waited, for what (``pattern`` None: for the
    prompt to come back), and in which scene."""

    timeout_ms: int
    pattern: str | None
    scene: str | None

    def error(self) -> RenderError:
        """The error that reports it."""
        where = f" in scene {self.scene!r}" if self.scene else ""
        if self.pattern is None:
            return RenderError(
                f"timed out after {self.timeout_ms} ms{where} waiting for the prompt to come back",
                hint="The command may still run (a server, a pager, a question for input): stop it "
                "with `C-c`, send it to the background with its output redirected, or raise "
                "wait.timeout_ms. Late output from a background job hides the prompt: redirect it "
                "(`server > server.log &`).",
                scene=self.scene,
            )
        return RenderError(
            f"timed out after {self.timeout_ms} ms{where} waiting for the screen to match /{self.pattern}/",
            hint=PATTERN_HINT,
            scene=self.scene,
        )
