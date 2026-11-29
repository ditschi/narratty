"""Subtitles from the narration: one or more cues per clip, as SRT or WebVTT.

Cues show the narration as written in the spec (never the lexicon's respellings). A
clip's text is split at sentence ends, and long sentences at word boundaries, so a cue
fits in two lines; the clip's time is shared out by character count.
"""

from __future__ import annotations

import re
import textwrap
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

LINE_CHARS = 42
CUE_CHARS = 2 * LINE_CHARS
_SENTENCE_END = re.compile(r"(?<=[.!?…])\s+")


@dataclass(frozen=True)
class Narrated:
    """One narration as heard: its text, start and length in the output."""

    text: str
    start_ms: int
    duration_ms: int


@dataclass(frozen=True)
class Cue:
    """One subtitle."""

    start_ms: int
    end_ms: int
    text: str


def split_text(text: str) -> list[str]:
    """Sentences of ``text``, with sentences longer than :data:`CUE_CHARS` split between words."""
    chunks: list[str] = []
    for sentence in _SENTENCE_END.split(" ".join(text.split())):
        chunks.extend(_even_pieces(sentence) if len(sentence) > CUE_CHARS else [sentence])
    return [chunk for chunk in chunks if chunk]


def _even_pieces(sentence: str) -> list[str]:
    """``sentence`` split between words into even pieces of at most :data:`CUE_CHARS`.

    Even pieces instead of one full cue and a short leftover.
    """
    pieces = -(-len(sentence) // CUE_CHARS)
    target = len(sentence) / pieces
    chunks: list[str] = []
    current = ""
    for word in sentence.split(" "):
        candidate = f"{current} {word}".strip()
        piece_full = len(candidate) > CUE_CHARS or len(current) >= target
        if current and piece_full:
            chunks.append(current)
            candidate = word
        current = candidate
    chunks.append(current)
    return chunks


def cues_for(narrations: Iterable[Narrated]) -> list[Cue]:
    """Cues covering each narration, split by :func:`split_text`."""
    cues: list[Cue] = []
    for narrated in sorted(narrations, key=lambda n: n.start_ms):
        chunks = split_text(narrated.text)
        total = sum(len(chunk) for chunk in chunks) or 1
        elapsed = 0
        for chunk in chunks:
            start = narrated.start_ms + narrated.duration_ms * elapsed // total
            elapsed += len(chunk)
            end = narrated.start_ms + narrated.duration_ms * elapsed // total
            cues.append(Cue(start, end, chunk))
    return cues


class _Clock(Enum):
    """Timestamp style of a format: the separator before the milliseconds."""

    SRT = ","
    VTT = "."

    def stamp(self, ms: int) -> str:
        hours, rest = divmod(ms, 3_600_000)
        minutes, rest = divmod(rest, 60_000)
        seconds, millis = divmod(rest, 1000)
        return f"{hours:02d}:{minutes:02d}:{seconds:02d}{self.value}{millis:03d}"

    def span(self, cue: Cue) -> str:
        return f"{self.stamp(cue.start_ms)} --> {self.stamp(cue.end_ms)}"


def _lines(cue: Cue) -> str:
    return "\n".join(textwrap.wrap(cue.text, LINE_CHARS, break_long_words=False, break_on_hyphens=False))


def to_srt(cues: Sequence[Cue]) -> str:
    """SubRip text."""
    blocks = [f"{index}\n{_Clock.SRT.span(cue)}\n{_lines(cue)}\n" for index, cue in enumerate(cues, 1)]
    return "\n".join(blocks)


def _vtt_lines(cue: Cue) -> str:
    return _lines(cue).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def to_vtt(cues: Sequence[Cue]) -> str:
    """WebVTT text."""
    blocks = [f"{_Clock.VTT.span(cue)}\n{_vtt_lines(cue)}\n" for cue in cues]
    return "\n".join(["WEBVTT\n", *blocks])


@dataclass(frozen=True)
class SubtitleFiles:
    """The ``.srt`` and ``.vtt`` beside an output."""

    srt: Path
    vtt: Path

    @classmethod
    def beside(cls, output: Path) -> SubtitleFiles:
        """``demo.mp4`` → ``demo.srt`` and ``demo.vtt``."""
        return cls(output.with_suffix(".srt"), output.with_suffix(".vtt"))

    def write(self, cues: Sequence[Cue]) -> None:
        """Write both files."""
        self.srt.parent.mkdir(parents=True, exist_ok=True)
        self.srt.write_text(to_srt(cues), encoding="utf-8")
        self.vtt.write_text(to_vtt(cues), encoding="utf-8")
