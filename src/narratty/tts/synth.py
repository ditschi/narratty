"""Turn a spec's narration into WAV clips, reusing the audio cache."""

from __future__ import annotations

import tempfile
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from narratty.cache import AudioCache, ClipSource
from narratty.errors import MissingDependencyError
from narratty.spec.model import Scene, Spec
from narratty.tts.audio import wav_duration_ms
from narratty.tts.base import TtsProvider
from narratty.tts.lexicon import Lexicon
from narratty.tts.normalize import normalize_text

Log = Callable[[str], None]


@dataclass(frozen=True)
class Clip:
    """One synthesized narration."""

    scene_id: str
    path: Path
    duration_ms: int
    cached: bool


@dataclass(frozen=True)
class SynthesisOptions:
    """How :func:`synthesize_spec` gets the voice, what it says and whom it tells.

    ``download`` fetches a missing voice (else it is an error); ``lexicon`` rewrites the
    narration into what the engine should say; ``on_clip`` sees each clip in scene order
    and ``log`` how many clips are synthesized.
    """

    download: bool = True
    show_progress: bool = True
    lexicon: Lexicon | None = None
    on_clip: Callable[[Clip], None] | None = None
    log: Log | None = None


@dataclass(frozen=True)
class _Planned:
    """A narrated scene's clip: what it says, and its cached file when there is one."""

    scene_id: str
    source: ClipSource
    cached: Path | None


def prepare_voice(provider: TtsProvider, voice: str, *, download: bool, show_progress: bool = True) -> None:
    """Fail early when the provider cannot run, and fetch the voice when allowed."""
    reason = provider.unavailable_reason()
    if reason is not None:
        raise MissingDependencyError(reason, hint="`narratty doctor` shows what is missing.")
    if provider.is_installed(voice):
        return
    if not download:
        raise MissingDependencyError(
            f"{provider.name} voice {voice!r} is not installed",
            hint=f"Run `narratty voices pull {voice} --provider {provider.name}`.",
        )
    provider.install(voice, show_progress=show_progress)


def _synthesize(provider: TtsProvider, cache: AudioCache, source: ClipSource) -> Path:
    with tempfile.TemporaryDirectory(prefix="narratty-tts-") as tmp:
        fresh = Path(tmp) / "clip.wav"
        provider.synthesize(source.text, source.voice, fresh, source.options)
        return cache.put(source.key, fresh)


def _spoken(scene: Scene, lexicon: Lexicon | None) -> str:
    """The scene's narration as the engine should say it."""
    text = normalize_text(scene.narration or "")
    return text if lexicon is None else lexicon.apply(text)


def _plan(spec: Spec, provider: TtsProvider, cache: AudioCache, lexicon: Lexicon | None) -> list[_Planned]:
    """One clip per narrated scene, in scene order, with its cached file if any."""
    voice = spec.tts.voice
    options = spec.tts.provider_options()
    version = provider.model_version(voice)
    planned: list[_Planned] = []
    for scene in spec.narrated_scenes:
        source = ClipSource(provider.name, voice, _spoken(scene, lexicon), version, options)
        planned.append(_Planned(scene.id, source, cache.get(source.key)))
    return planned


def synthesize_spec(
    spec: Spec, provider: TtsProvider, cache: AudioCache, options: SynthesisOptions | None = None
) -> list[Clip]:
    """Synthesize (or fetch from cache) one clip per narrated scene, in scene order.

    The text the lexicon rewrote is what the cache key hashes. Missing clips are
    synthesized up to ``provider.concurrency`` at a time; ``on_clip`` still sees them in
    scene order.
    """
    options = options or SynthesisOptions()
    prepare_voice(provider, spec.tts.voice, download=options.download, show_progress=options.show_progress)
    planned = _plan(spec, provider, cache, options.lexicon)
    missing = _missing(planned)
    if missing and options.log is not None:
        options.log(
            f"{len(missing)} of {len(planned)} narration clips not cached, synthesizing with {provider.name}"
        )
    return _collect(planned, provider, cache, options.on_clip)


def _missing(planned: list[_Planned]) -> dict[str, ClipSource]:
    """The clips not in the cache, by key (scenes saying the same share one)."""
    return {item.source.key: item.source for item in planned if item.cached is None}


def _collect(
    planned: list[_Planned], provider: TtsProvider, cache: AudioCache, on_clip: Callable[[Clip], None] | None
) -> list[Clip]:
    """The clips in scene order; the missing ones are synthesized in parallel."""
    clips: list[Clip] = []
    with ThreadPoolExecutor(max_workers=max(1, provider.concurrency)) as pool:
        jobs: dict[str, Future[Path]] = {
            key: pool.submit(_synthesize, provider, cache, source)
            for key, source in _missing(planned).items()
        }
        for item in planned:
            path = item.cached or jobs[item.source.key].result()
            clip = Clip(item.scene_id, path, wav_duration_ms(path), item.cached is not None)
            clips.append(clip)
            if on_clip is not None:
                on_clip(clip)
    return clips
