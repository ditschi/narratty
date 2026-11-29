"""What ``narratty check`` adds to a run of the demo: commands as they are, their durations."""

from __future__ import annotations

from typing import TYPE_CHECKING

from narratty.paths import cache_dir
from narratty.pipeline.model import Log
from narratty.spec.model import Run, Spec

if TYPE_CHECKING:
    from narratty.render.cast import Recording


def runs(spec: Spec) -> list[Run]:
    """Every command of ``spec``."""
    return [action for scene in spec.scenes for action in scene.actions if isinstance(action, Run)]


def shown_only(spec: Spec) -> int:
    """How many commands are only shown (no-run): ``:`` runs in their place."""
    return sum(1 for run in runs(spec) if _no_run(run))


def _no_run(run: Run) -> bool:
    """Whether ``run`` only shows a command, running ``:`` in its place."""
    return run.show is not None and run.run.strip() == ":"


def unmasked(spec: Spec) -> Spec:
    """``spec`` with each ``run`` as it is: what the command prints is compared in full,
    and a ``show`` that stands in for it on screen is left out."""
    scenes = [
        scene.model_copy(
            update={
                "actions": [
                    action.model_copy(update={"show": None, "max_lines": None})
                    if isinstance(action, Run) and action.masked
                    else action
                    for action in scene.actions
                ]
            }
        )
        for scene in spec.scenes
    ]
    return spec.model_copy(update={"scenes": scenes})


def record_durations(spec: Spec, recording: Recording, say: Log) -> None:
    """Keep how long each ``run`` took (see ``narratty.durations``); never fails the check."""
    from narratty import durations

    measured = durations.match_runs(spec, recording.took_ms)
    if not measured:
        return
    try:
        durations.DurationStore(cache_dir()).record(spec, measured)
    except OSError as error:
        say(f"command durations not recorded: {error}")
        return
    slow = durations.describe(spec, measured)
    say(
        f"recorded how long {len(measured)} commands took"
        + (f"; plans now wait for the slow ones: {slow}" if slow else "")
    )
