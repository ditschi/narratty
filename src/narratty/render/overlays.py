"""Text overlays: chapter titles, file names and other text shown over the video.

An ``overlay`` action marks a point in its scene. The overlay shows from there until
the first of: its ``duration_ms`` has passed, another overlay takes its position, or
its scene ends (with ``keep``: the last scene). Styles layer: the built-in ``default``,
then ``overlay_styles.default``, then the named style, then the overlay's own keys.

The mp4 gets each overlay as a PNG (drawn with Pillow, sized around its text) that
ffmpeg fades in and out over the picture. The cast page shows them as HTML boxes timed
by the player's clock.
"""

from __future__ import annotations

import functools
import shutil
import subprocess
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from narratty.render.script import (
    END_CUE,
    Cue,
    Hide,
    Mark,
    Press,
    Show,
    Sleep,
    Step,
    Type,
    overlay_cue,
)
from narratty.spec.model import Overlay, OverlayPosition, OverlayStyle, Scene, ShowOverlay, Spec, Terminal

BUILTIN_STYLES: dict[str, OverlayStyle] = {
    "default": OverlayStyle(
        position="bottom-right",
        size="medium",
        color="#ffffff",
        background="#000000b3",
        box=True,
        bold=False,
        keep=False,
    ),
    # Top right: command lines rarely reach it.
    "chapter": OverlayStyle(position="top-right", size="large", bold=True, duration_ms=3000),
    # Headings of Markdown input (heading_overlays), the breadcrumb and file block titles.
    "heading-1": OverlayStyle(position="center", size="large", bold=True, duration_ms=2500),
    "heading-2": OverlayStyle(position="top-right", size="large", bold=True, duration_ms=3000),
    "heading-3": OverlayStyle(position="top-right", size="medium", duration_ms=3000),
    "heading-4": OverlayStyle(position="top-right", size="small", duration_ms=2500),
    "breadcrumb": OverlayStyle(position="top-right", size="small"),
    "file": OverlayStyle(position="top", size="small"),
    # The band of slides.frame: the heading stays there until the next one.
    "frame": OverlayStyle(position="frame", color="#bd93f9", box=False, bold=True, keep=True),
}
SIZES = {"small": 1.0, "medium": 1.3, "large": 1.8}
FADE_MS = 200
HEADING_STYLES = ("heading-1", "heading-2", "heading-3", "heading-4", "breadcrumb")
"""Styles of Markdown heading overlays; with ``slides.frame`` they are drawn in the frame."""
FRAME_HEIGHT = 2.6
"""Height of the frame, in font sizes."""
FRAME_TITLE = (51, 41)
"""Left edge and size of the frame's text, in pixels of the 1280 px wide slide (its title's)."""


def frame_px(spec: Spec) -> int:
    """Height of the band at the top of the video (``slides.frame``), 0 without one.

    Even, so the terminal below it keeps the even height video encoders need.
    """
    return 2 * round(spec.terminal.font_size * FRAME_HEIGHT / 2) if spec.slides.frame else 0


@dataclass(frozen=True)
class Look:
    """An overlay's resolved style."""

    position: OverlayPosition
    scale: float
    color: str
    background: str
    box: bool
    bold: bool
    keep: bool
    duration_ms: int | None


def resolve(spec: Spec, overlay: Overlay) -> Look:
    """The look of ``overlay``: built-in default, then ``overlay_styles``, then its own keys.

    With ``slides.frame``, heading overlays take the ``frame`` style instead of theirs.
    """
    values: dict[str, Any] = {}
    for layer in _layers(spec, overlay):
        values |= _set_keys(layer)
    size = values["size"]
    return Look(
        position=values["position"],
        scale=SIZES[size] if isinstance(size, str) else float(size),
        color=values["color"],
        background=values["background"],
        box=values["box"],
        bold=values["bold"],
        keep=values["keep"],
        duration_ms=values.get("duration_ms"),
    )


def _layers(spec: Spec, overlay: Overlay) -> list[OverlayStyle | None]:
    """The styles ``overlay`` layers, from the bottom; ``None`` where one is not set."""
    style = "frame" if spec.slides.frame and overlay.style in HEADING_STYLES else overlay.style
    named = style != "default"
    return [
        BUILTIN_STYLES["default"],
        spec.overlay_styles.get("default"),
        BUILTIN_STYLES.get(style) if named else None,
        spec.overlay_styles.get(style) if named else None,
        overlay,
    ]


def _set_keys(layer: OverlayStyle | None) -> dict[str, Any]:
    """The style keys ``layer`` sets."""
    if layer is None:
        return {}
    keys = layer.model_dump(include=set(OverlayStyle.model_fields))
    return {key: value for key, value in keys.items() if value is not None}


@dataclass(frozen=True)
class Shown:
    """One overlay as it appears in the output."""

    text: str
    look: Look
    start_ms: int
    end_ms: int


def planned_times(steps: Sequence[Step]) -> dict[str, int]:
    """When each visible scene starts and each cue is reached, by the planned timing.

    Matches the timeline: typing and key presses take their speed per key, sleeps their
    length, waits and control chords nothing; hidden steps take no time.
    """
    times: dict[str, int] = {}
    now, hidden = 0, False
    for step in steps:
        match step:
            case Hide() | Show():
                hidden = isinstance(step, Hide)
            case Mark(scene_id, scene_hidden) if scene_id is not None and not scene_hidden:
                times[scene_id] = now
            case Cue(label) if not hidden:
                times[label] = now
            case _ if not hidden:
                now += _step_ms(step)
    return times


def _step_ms(step: Step) -> int:
    """How long a visible step takes: typing and key presses per key, sleeps their length."""
    match step:
        case Type(text, speed):
            return len(text) * speed
        case Press(_, speed, count):
            return speed * (count or 1)
        case Sleep(ms):
            return ms
    return 0


def schedule(spec: Spec, times: Mapping[str, int]) -> list[Shown]:
    """Every overlay of ``spec`` with its start and end, given scene and cue ``times``."""
    shown: list[Shown] = []
    for item in _Planned(spec, times):
        _add(shown, item)
    return [item for item in _replaced(shown) if item.end_ms > item.start_ms]


@dataclass(frozen=True)
class _Planned:
    """The overlays of ``spec`` placed by scene and cue ``times``, each on its own."""

    spec: Spec
    times: Mapping[str, int]

    def __iter__(self) -> Iterator[Shown]:
        end = self.times[END_CUE]
        for scene, scene_end in self._visible_scenes(end):
            for index, action in enumerate(scene.actions):
                if not isinstance(action, ShowOverlay):
                    continue
                look = resolve(self.spec, action.overlay)
                start = self.times[overlay_cue(scene.id, index)]
                stop = end if look.keep else scene_end
                if look.duration_ms is not None and not _title_card(self.spec, scene, action.overlay):
                    stop = min(stop, start + look.duration_ms)
                yield Shown(action.overlay.text, look, start, stop)

    def _visible_scenes(self, end: int) -> Iterator[tuple[Scene, int]]:
        """Each visible scene and when it ends: the next one starts, or the video ``end``s."""
        visible = [scene for scene in self.spec.scenes if not scene.hidden]
        for number, scene in enumerate(visible):
            yield scene, self.times[visible[number + 1].id] if number + 1 < len(visible) else end


def _add(shown: list[Shown], item: Shown) -> None:
    """Append ``item``, or extend the same overlay still showing when it starts (repeated per scene)."""
    previous = _continued(shown, item)
    if previous is None:
        shown.append(item)
    else:
        shown[previous] = Shown(item.text, item.look, shown[previous].start_ms, item.end_ms)


def _replaced(shown: list[Shown]) -> list[Shown]:
    """``shown``, each ending where a later overlay at the same position starts."""
    for number, item in enumerate(shown):
        for later in shown[number + 1 :]:
            if later.look.position == item.look.position and later.start_ms < item.end_ms:
                shown[number] = item = Shown(item.text, item.look, item.start_ms, later.start_ms)
                break
    return shown


def _title_card(spec: Spec, scene: Scene, overlay: Overlay) -> bool:
    """A ``heading-1`` overlay with its built-in duration in a scene that only narrates.

    It stays until the scene ends, so a doc's intro is not spoken over an empty prompt.
    """
    styled = spec.overlay_styles.get("heading-1")
    return (
        overlay.style == "heading-1"
        and overlay.duration_ms is None
        and (styled is None or styled.duration_ms is None)
        and all(isinstance(action, ShowOverlay) for action in scene.actions)
    )


def _continued(shown: list[Shown], item: Shown) -> int | None:
    """The index of the same overlay as ``item`` still showing when it starts."""
    for index in range(len(shown) - 1, -1, -1):
        old = shown[index]
        if old.look.position == item.look.position:
            same = (old.text, old.look) == (item.text, item.look)
            return index if same and old.end_ms >= item.start_ms else None
    return None


def scaled(shown: Sequence[Shown], factor: float) -> list[Shown]:
    """``shown`` with every time multiplied by ``factor`` (planned → rendered length)."""
    return [
        Shown(item.text, item.look, round(item.start_ms * factor), round(item.end_ms * factor))
        for item in shown
    ]


# ── mp4: images for ffmpeg ────────────────────────────────────────────────────


@dataclass(frozen=True)
class OverlayImage:
    """A drawn overlay and where and when ffmpeg puts it."""

    path: Path
    x: str
    y: str
    start_ms: int
    end_ms: int
    # A tall image shows ``view_px`` rows at a time, scrolling down by ``scroll_px``
    # between ``scroll_ms`` (start and end).
    view_px: int = 0
    scroll_px: int = 0
    scroll_ms: tuple[int, int] = (0, 0)
    # False when the next image fades in over this one: it disappears under it instead.
    fade_out: bool = True


def margin_px(terminal: Terminal) -> int:
    """Distance of an overlay from the picture's edge: a line's height (the font size)."""
    return terminal.font_size


def placement(position: OverlayPosition, margin: int) -> tuple[str, str]:
    """ffmpeg ``overlay`` expressions for ``position`` (W/H: picture, w/h: overlay)."""
    vertical = horizontal = "center"
    for part in position.split("-"):
        if part in ("top", "bottom"):
            vertical = part
        elif part in ("left", "right"):
            horizontal = part
    x = {"left": str(margin), "center": "(W-w)/2", "right": f"W-w-{margin}"}[horizontal]
    y = {"top": str(margin), "center": "(H-h)/2", "bottom": f"H-h-{margin}"}[vertical]
    return x, y


def _rgba(color: str) -> tuple[int, int, int, int]:
    value = color.removeprefix("#")
    alpha = int(value[6:8], 16) if len(value) == 8 else 255
    return int(value[0:2], 16), int(value[2:4], 16), int(value[4:6], 16), alpha


@functools.cache
def _font_file(bold: bool) -> str | None:
    fc_match = shutil.which("fc-match")
    if fc_match is None:
        return None
    pattern = "DejaVu Sans:bold" if bold else "DejaVu Sans"
    result = subprocess.run(  # noqa: S603
        [fc_match, "-f", "%{file}", pattern], capture_output=True, text=True, check=False
    )
    path = result.stdout.strip()
    return path if result.returncode == 0 and path.endswith((".ttf", ".otf")) else None


def _font(bold: bool, size: int) -> Any:
    from PIL import ImageFont

    path = _font_file(bold)
    return ImageFont.truetype(path, size) if path else ImageFont.load_default(size)


def draw(text: str, look: Look, font_px: int, path: Path) -> Path:
    """Draw ``text`` into a transparent PNG at ``path``, in a box sized around it."""
    from PIL import Image, ImageDraw

    font = _font(look.bold, font_px)
    spacing = round(font_px * 0.3)
    stroke = 0 if look.box or look.position == "frame" else max(2, round(font_px / 10))
    ascent, descent = font.getmetrics()
    lines = text.splitlines() or [text]
    probe = ImageDraw.Draw(Image.new("RGBA", (1, 1)))
    left, _, right, _ = probe.multiline_textbbox(
        (0, 0), text, font=font, spacing=spacing, stroke_width=stroke
    )
    pad_x, pad_y = (round(font_px * 0.7), round(font_px * 0.4)) if look.box else (stroke, stroke)
    text_h = len(lines) * (ascent + descent) + (len(lines) - 1) * spacing
    width, height = round(right - left) + 2 * pad_x, text_h + 2 * pad_y
    image = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    canvas = ImageDraw.Draw(image)
    if look.box:
        canvas.rounded_rectangle(
            (0, 0, width - 1, height - 1), radius=round(font_px * 0.45), fill=_rgba(look.background)
        )
    y = pad_y
    for line in lines:
        canvas.text(
            (pad_x - left, y),
            line,
            font=font,
            fill=_rgba(look.color),
            stroke_width=stroke,
            stroke_fill=(0, 0, 0, 220),
        )
        y += ascent + descent + spacing
    path.parent.mkdir(parents=True, exist_ok=True)
    image.save(path)
    return path


def images(spec: Spec, shown: Sequence[Shown], directory: Path) -> list[OverlayImage]:
    """Draw each overlay into ``directory`` and say where ffmpeg puts it."""
    font_size = spec.terminal.font_size
    width = spec.terminal.width
    result = []
    for number, item in enumerate(shown):
        if item.look.position == "frame":  # where and as large as a slide's title
            left, size = (round(px * width / 1280) for px in FRAME_TITLE)
            png = draw(item.text, item.look, size, directory / f"overlay-{number}.png")
            x, y = str(left), f"({frame_px(spec) or round(font_size * FRAME_HEIGHT)}-h)/2"
        else:
            png = draw(
                item.text, item.look, round(font_size * item.look.scale), directory / f"overlay-{number}.png"
            )
            x, y = placement(item.look.position, margin_px(spec.terminal))
        result.append(OverlayImage(png, x, y, item.start_ms, item.end_ms))
    return result


def filter_graph(overlays: Sequence[OverlayImage], first_input: int, source: str) -> tuple[str, str]:
    """Filters laying ``overlays`` (inputs from ``first_input`` on) over ``source``.

    Returns the graph and the label of its output.
    """
    fade = FADE_MS / 1000
    parts, current = [], source
    for number, overlay in enumerate(overlays):
        start, end = overlay.start_ms / 1000, overlay.end_ms / 1000
        length = min(fade, (end - start) / 2)
        crop = ""
        if overlay.view_px:
            begin, until = (ms / 1000 for ms in overlay.scroll_ms)
            progress = f"clip((t-{begin:.3f})/{max(until - begin, 0.001):.3f},0,1)"
            crop = f"crop=w=iw:h={overlay.view_px}:x=0:y='{overlay.scroll_px}*{progress}',"
        fade_out = f",fade=t=out:st={end - length:.3f}:d={length:.3f}:alpha=1" if overlay.fade_out else ""
        parts.append(
            f"[{first_input + number}:v]{crop}format=rgba,"
            f"fade=t=in:st={start:.3f}:d={length:.3f}:alpha=1{fade_out}[ov{number}]"
        )
        parts.append(
            f"[{current}][ov{number}]overlay=x={overlay.x}:y={overlay.y}:eof_action=pass[vo{number}]"
        )
        current = f"vo{number}"
    return ";".join(parts), current


# ── cast: HTML boxes ──────────────────────────────────────────────────────────


def page_overlays(shown: Sequence[Shown], spec: Spec) -> list[dict[str, Any]]:
    """The overlays of ``spec`` as data for its cast page (times in seconds).

    ``size`` and ``margin`` are in percent of the player's width, matching the mp4; a
    ``frame`` overlay also gets its ``band`` (the frame's height).
    """
    from narratty.render.cast import CELL_WIDTH, terminal_size

    terminal, band = spec.terminal, frame_px(spec)

    cols, _ = terminal_size(terminal)
    font = 100 / (cols * CELL_WIDTH)  # terminal.font_size in percent of the width
    data = [
        {
            "text": item.text,
            "start": item.start_ms / 1000,
            "end": item.end_ms / 1000,
            "position": item.look.position,
            "size": round(font * item.look.scale, 3),
            "margin": round(font, 3),
            "color": item.look.color,
            "background": item.look.background if item.look.box else None,
            "bold": item.look.bold,
        }
        for item in shown
    ]
    left, size = (round(100 * px / 1280, 3) for px in FRAME_TITLE)
    height = round(100 * (band or terminal.font_size * FRAME_HEIGHT) / terminal.width, 3)
    for item in data:
        if item["position"] == "frame":
            item |= {"size": size, "margin": left, "band": height}
    return data
