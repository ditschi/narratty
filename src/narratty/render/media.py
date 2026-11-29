"""External media tools: VHS for the silent video, ffmpeg/ffprobe for audio and muxing."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import TYPE_CHECKING

from narratty.errors import MissingDependencyError, RenderError
from narratty.render.vhs_errors import vhs_error

if TYPE_CHECKING:
    from narratty.render.overlays import OverlayImage

Runner = Callable[..., subprocess.CompletedProcess[str]]


def _run(argv: Sequence[str], *, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(list(argv), cwd=cwd, capture_output=True, text=True, check=False)  # noqa: S603


def require(tool: str) -> str:
    """Absolute path of ``tool`` on PATH, or a missing-dependency error."""
    path = shutil.which(tool)
    if path is None:
        raise MissingDependencyError(
            f"{tool} is not installed",
            hint="`narratty doctor --runtime native` lists what to install, or use --runtime docker.",
        )
    return path


_TAIL_LINES = 5


def _tail(result: subprocess.CompletedProcess[str]) -> str:
    output = (result.stderr or result.stdout or "").strip().splitlines()
    return "\n".join(output[-_TAIL_LINES:]) or "no output"


def vhs_env(base: Mapping[str, str] | None = None) -> dict[str, str]:
    """Environment for VHS; Chromium's sandbox cannot run as root or in containers."""
    env = dict(os.environ if base is None else base)
    if _is_root() or env.get("NARRATTY_IN_CONTAINER"):
        env.setdefault("VHS_NO_SANDBOX", "true")
    return env


def _is_root() -> bool:
    return hasattr(os, "geteuid") and os.geteuid() == 0


@dataclass(frozen=True)
class LogLine:
    """A line VHS printed, and when (seconds after it started).

    VHS prints each command as it starts it, so the times locate markers in the video.
    """

    at: float
    text: str


_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07")


def is_progress(line: LogLine) -> bool:
    """Whether VHS printed ``line`` for a command it started (not blank, not ``File:``)."""
    text = line.text.strip()
    return bool(text) and not text.startswith("File:")


@contextmanager
def _stream(argv: Sequence[str], *, cwd: Path, env: Mapping[str, str]) -> Iterator[tuple[int, Iterator[str]]]:
    with subprocess.Popen(  # noqa: S603
        list(argv),
        cwd=cwd,
        env=dict(env),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        errors="replace",
    ) as proc:
        assert proc.stdout is not None  # noqa: S101
        yield proc.pid, proc.stdout
        if proc.wait() != 0:
            raise subprocess.CalledProcessError(proc.returncode, argv)


def run_vhs(
    tape: Path,
    cwd: Path,
    *,
    extra_env: Mapping[str, str] | None = None,
    on_line: Callable[[LogLine, int], None] | None = None,
    stream: Callable[..., AbstractContextManager[tuple[int, Iterator[str]]]] = _stream,
    clock: Callable[[], float] = time.monotonic,
) -> list[LogLine]:
    """Render ``tape`` with VHS, running the recorded shell in ``cwd``; returns its log.

    ``on_line(line, vhs_pid)`` is called as each line arrives.
    """
    env = {**vhs_env(), **(extra_env or {})}
    log: list[LogLine] = []
    start = clock()
    try:
        with stream([require("vhs"), str(tape)], cwd=cwd, env=env) as (pid, lines):
            for text in lines:
                line = LogLine(clock() - start, _ANSI.sub("", text).rstrip())
                log.append(line)
                if on_line is not None:
                    on_line(line, pid)
    except (subprocess.CalledProcessError, OSError):
        raise vhs_error(tape, log) from None
    return log


def drift_hint(drift: float) -> str:
    """What to do about a video ``drift`` (relative) longer or shorter than planned."""
    if drift >= 0:
        return (
            "A command or `wait` took longer than its scene; add a `hold` or move slow "
            "commands into a hidden scene."
        )
    try:
        average = f" (load average {os.getloadavg()[0]:.1f})"
    except OSError:
        average = ""
    return (
        f"VHS dropped frames; the machine may be overloaded{average}. Build again when it is idle, "
        "or check the timing with a lower frame rate (--draft)."
    )


@dataclass(frozen=True)
class MediaInfo:
    """What ffprobe reports about a media file."""

    duration_ms: int
    has_video: bool
    has_audio: bool
    frame_rate: float = 0.0


def probe(path: Path, *, runner: Runner = _run) -> MediaInfo:
    """Duration and stream types of ``path``."""
    argv = [
        require("ffprobe"),
        "-v",
        "error",
        "-show_entries",
        "format=duration:stream=codec_type,r_frame_rate",
        "-of",
        "json",
        str(path),
    ]
    result = runner(argv)
    if result.returncode != 0:
        raise RenderError(f"ffprobe could not read {path}:\n{_tail(result)}")
    data = json.loads(result.stdout)
    kinds = {stream.get("codec_type") for stream in data.get("streams", [])}
    duration = float(data.get("format", {}).get("duration", 0.0))
    rates = [s.get("r_frame_rate", "0/0") for s in data.get("streams", []) if s.get("codec_type") == "video"]
    rate = float(Fraction(rates[0])) if rates and rates[0] != "0/0" else 0.0
    return MediaInfo(round(duration * 1000), "video" in kinds, "audio" in kinds, rate)


# Opaque box behind the text; sizes are in libass's 384x288 script coordinates.
BURN_STYLE = (
    "FontName=DejaVu Sans,FontSize=14,BorderStyle=3,OutlineColour=&H80000000,Outline=2,Shadow=0,MarginV=12"
)


@dataclass(frozen=True)
class MuxOptions:
    """What :func:`mux` adds to the narration and the picture.

    ``band`` adds that many pixels on top (``slides.frame``), filled with the picture's top
    rows: the terminal's background (two, as 4:2:0 video needs an even height).

    ``subtitles`` (an SRT) becomes a soft subtitle track, or with ``burn`` is drawn
    into the picture. ``fast`` (drafts) scales the picture to half size and encodes it
    quickly. Burned subtitles, ``overlays`` and ``fast`` re-encode the video; otherwise
    the video stream is copied as is.
    """

    subtitles: Path | None = None
    burn: bool = False
    overlays: Sequence[OverlayImage] = ()
    fast: bool = False
    band: int = 0

    @property
    def burned(self) -> Path | None:
        """The subtitles drawn into the picture, if any."""
        return self.subtitles if self.burn else None

    @property
    def soft(self) -> Path | None:
        """The subtitles that become their own track, if any."""
        return None if self.burn else self.subtitles

    @property
    def reencodes(self) -> bool:
        """Whether the picture goes through a filter graph instead of being copied."""
        return self.burned is not None or bool(self.overlays) or self.fast or bool(self.band)

    def filter_graph(self) -> tuple[list[str], str]:
        """The filter graph's parts and the label of the picture it ends with."""
        from narratty.render.overlays import filter_graph

        graph, source = [], "0:v"
        if self.band:
            graph.append(
                f"[0:v]split[vhs][edge];[edge]crop=iw:2:0:0,scale=iw:{self.band}[strip];"
                f"[vhs]pad=iw:ih+{self.band}:0:{self.band}[padded];[padded][strip]overlay=0:0[framed]"
            )
            source = "framed"
        if self.burned is not None:
            graph.append(f"[{source}]subtitles={self.burned.name}:force_style='{BURN_STYLE}'[subs]")
            source = "subs"
        if self.overlays:
            layered, source = filter_graph(self.overlays, 2, source)
            graph.append(layered)
        if self.fast:
            # Last, so subtitles and overlays are drawn at full resolution.
            graph.append(f"[{source}]scale=trunc(iw/4)*2:trunc(ih/4)*2[small]")
            source = "small"
        return graph, source


def _looped_inputs(overlays: Sequence[OverlayImage]) -> list[str]:
    """Each overlay image as an input, a still image looped only while shown."""
    argv: list[str] = []
    for overlay in overlays:
        # Frames queued from t=0 exhausted memory on long videos.
        argv += [
            "-loop", "1",
            "-itsoffset", f"{overlay.start_ms / 1000:.3f}",
            "-t", f"{(overlay.end_ms - overlay.start_ms) / 1000:.3f}",
            "-i", str(overlay.path),
        ]  # fmt: skip
    return argv


def _picture(options: MuxOptions) -> tuple[list[str], list[str]]:
    """The picture's ``-map`` and codec arguments: copied as is, or through the filter graph."""
    if not options.reencodes:
        return ["-map", "0:v:0"], ["-c:v", "copy"]
    graph, source = options.filter_graph()
    fast = options.fast
    return ["-map", f"[{source}]"], [
        "-filter_complex", ";".join(graph),
        "-c:v", "libx264", "-preset", "ultrafast" if fast else "medium",
        "-crf", "28" if fast else "18", "-pix_fmt", "yuv420p",
    ]  # fmt: skip


def mux(
    video: Path, audio: Path, out: Path, *, options: MuxOptions | None = None, runner: Runner = _run
) -> None:
    """Combine the silent video with the narration track (AAC), as ``options`` say.

    ffmpeg runs in the SRT's directory so the filter graph only sees its plain file name.
    """
    options = options or MuxOptions()
    out.parent.mkdir(parents=True, exist_ok=True)
    argv = [require("ffmpeg"), "-y", "-v", "error", "-i", str(video), "-i", str(audio)]
    argv += _looped_inputs(options.overlays)
    maps, video_codec = _picture(options)
    maps += ["-map", "1:a:0"]
    # -shortest would also stop at the last subtitle, so a soft track ends at the video instead.
    length = ["-shortest"]
    if options.soft is not None:
        argv += ["-i", str(options.soft)]
        maps += ["-map", f"{2 + len(options.overlays)}:s:0"]
        video_codec += ["-c:s", "mov_text"]
    if options.soft is not None or options.overlays:
        # The looped images are inputs too; the picture decides the length.
        length = ["-t", f"{probe(video, runner=runner).duration_ms / 1000:.3f}"]
    argv += [
        *maps, *video_codec,
        "-c:a", "aac", "-b:a", "160k",
        *length, "-movflags", "+faststart",
        str(out),
    ]  # fmt: skip
    subtitles = options.subtitles
    result = runner(argv, cwd=subtitles.parent) if subtitles is not None else runner(argv)
    if result.returncode != 0:
        raise RenderError(f"ffmpeg failed to mux {out}:\n{_tail(result)}")


def encode_mp3(audio: Path, out: Path, *, runner: Runner = _run) -> None:
    """Encode ``audio`` as a mono MP3 (64 kbit/s, plenty for speech)."""
    out.parent.mkdir(parents=True, exist_ok=True)
    argv = [
        require("ffmpeg"), "-y", "-v", "error", "-i", str(audio),
        "-ac", "1", "-c:a", "libmp3lame", "-b:a", "64k", str(out),
    ]  # fmt: skip
    result = runner(argv)
    if result.returncode != 0:
        raise RenderError(f"ffmpeg failed to encode {out}:\n{_tail(result)}")


def join_recordings(
    parts: Sequence[tuple[Path, int, int | None]],
    out: Path,
    *,
    framerate: int,
    runner: Runner = _run,
) -> None:
    """Join ``(video, first frame, end frame or None)`` parts at frame-aligned boundaries."""
    argv = [require("ffmpeg"), "-y", "-v", "error"]
    graph = []
    for index, (video, start, end) in enumerate(parts):
        argv += ["-i", str(video)]
        trim = f"start_frame={start}" + (f":end_frame={end}" if end is not None else "")
        graph.append(f"[{index}:v]trim={trim},setpts=PTS-STARTPTS[p{index}]")
    labels = "".join(f"[p{index}]" for index in range(len(parts)))
    graph.append(f"{labels}concat=n={len(parts)}:v=1:a=0[out]")
    argv += [
        "-filter_complex", ";".join(graph), "-map", "[out]", "-an", "-c:v", "libx264",
        "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p", "-r", str(framerate), str(out),
    ]  # fmt: skip
    result = runner(argv)
    if result.returncode != 0:
        raise RenderError(f"ffmpeg failed to join cached scenes:\n{_tail(result)}")


def freezes(video: Path, *, runner: Runner = _run) -> list[tuple[int, int | None]]:
    """Stretches of ``video`` (ms) in which no pixel changes; the last may run to the end (None)."""
    argv = [
        require("ffmpeg"), "-v", "error", "-i", str(video),
        # -100 dB: a single typed dot on a 1600x900 frame is well above this.
        "-vf", "freezedetect=n=-100dB:d=0.1,metadata=mode=print:file=-",
        "-f", "null", "-",
    ]  # fmt: skip
    result = runner(argv)
    if result.returncode != 0:
        raise RenderError(f"ffmpeg could not analyse {video}:\n{_tail(result)}")
    stretches: list[tuple[int, int | None]] = []
    for line in result.stdout.splitlines():
        key, _, value = line.partition("=")
        if key == "lavfi.freezedetect.freeze_start":
            stretches.append((round(float(value) * 1000), None))
        elif key == "lavfi.freezedetect.freeze_end" and stretches:
            stretches[-1] = (stretches[-1][0], round(float(value) * 1000))
    return stretches


def repeat_frames(
    video: Path,
    inserts: Sequence[tuple[int, int]],
    out: Path,
    *,
    fast: bool = False,
    runner: Runner = _run,
) -> None:
    """Re-encode ``video`` with frame ``n`` repeated ``count`` more times, for each ``(n, count)``.

    ``inserts`` are sorted by frame; ``fast``: quicker, larger.
    """
    loops, shift = [], 0
    for frame, count in inserts:
        if count > 0:
            loops.append(f"loop=loop={count}:size=1:start={frame + shift}")
            shift += count
    graph = ",".join([*loops, "setpts=N/FRAME_RATE/TB"])
    argv = [
        require("ffmpeg"), "-y", "-v", "error", "-i", str(video),
        "-vf", graph,
        "-c:v", "libx264", "-preset", "ultrafast" if fast else "medium",
        "-crf", "28" if fast else "18", "-pix_fmt", "yuv420p", "-an",
        str(out),
    ]  # fmt: skip
    result = runner(argv)
    if result.returncode != 0:
        raise RenderError(f"ffmpeg failed to fill the pauses of {video}:\n{_tail(result)}")
