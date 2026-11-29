"""Conservative keys for recordings whose scenes share shell state."""

# aihealth: disable=primitive_obsession -- keys are hex digests, entries JSON and positions
# milliseconds: the on-disk format, which must stay byte-identical; wrappers add nothing.

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import time
import uuid
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from narratty.spec.model import Spec
from narratty.timeline import Timeline


def _digest(value: Any) -> str:
    data = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def scene_keys(spec: Spec, timeline: Timeline, recording_context: str) -> dict[str, str]:
    """Hash each scene and its entire preceding state, including recording context."""
    settings = spec.model_dump(mode="json", exclude={"scenes", "tts", "subtitles"})
    previous = _digest({"format": 2, "settings": settings, "context": recording_context})
    keys: dict[str, str] = {}
    for scene in spec.scenes:
        timing = asdict(timeline.scene(scene.id))
        timing.pop("start_ms")
        previous = _digest(
            {
                "previous": previous,
                "scene": scene.model_dump(mode="json", exclude={"narration"}),
                "timing": timing,
            }
        )
        keys[scene.id] = previous
    return keys


def _git_files(root: Path) -> set[str] | None:
    """Tracked and untracked, not ignored files under ``root``; None outside a Git work tree."""
    git = shutil.which("git")
    if git is None:
        return None
    result = subprocess.run(  # noqa: S603
        [git, "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
        cwd=root,
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        return None
    return {os.fsdecode(name) for name in result.stdout.split(b"\0") if name}


def _canonical(path: Path) -> Path:
    # The walk starts at a resolved root and does not follow links: only links need resolving.
    return path.resolve() if path.is_symlink() else path


def workspace_digest(
    workspace: Path, *, exclude: frozenset[Path] = frozenset(), ignore_bytecode: bool = False
) -> str:
    """Hash the workspace files before the recorded commands run.

    Only the files count, not the Git history: a commit that changes no file keeps the key.
    In a Git work tree, files Git ignores (``.venv``, ``node_modules``, build output) count
    by size and modification time instead of their contents, which is much cheaper.
    """
    root = workspace.resolve()
    tree = _Tree(root, frozenset(path.resolve() for path in exclude), ignore_bytecode, _git_files(root))
    digest = hashlib.sha256()
    for path in tree.paths():
        for chunk in tree.entry(path):
            digest.update(chunk)
    return digest.hexdigest()


@dataclass(frozen=True)
class _Tree:
    """The entries of a workspace that count, and the bytes each one adds to its digest.

    ``listed`` are the files Git does not ignore; None outside a Git work tree.
    """

    root: Path
    excluded: frozenset[Path]
    ignore_bytecode: bool
    listed: set[str] | None

    def paths(self) -> Iterator[Path]:
        """Every entry in walk order, each folder's entries sorted by name, links not followed."""
        for directory, folders, files in os.walk(self.root, followlinks=False):
            parent = Path(directory)
            folders[:] = sorted(folder for folder in folders if self._descends(parent / folder))
            for name in sorted([*folders, *files]):
                if _canonical(parent / name) not in self.excluded:
                    yield parent / name

    def _descends(self, folder: Path) -> bool:
        bytecode = self.ignore_bytecode and folder.name == "__pycache__"
        return folder.name != ".git" and not bytecode and _canonical(folder) not in self.excluded

    def entry(self, path: Path) -> Iterator[bytes]:
        """The name, mode and content of ``path`` as the digest sees them."""
        info = path.lstat()
        relative = path.relative_to(self.root).as_posix()
        yield os.fsencode(relative) + b"\0"
        yield str(info.st_mode).encode() + b"\0"
        if stat.S_ISLNK(info.st_mode):
            yield os.fsencode(os.readlink(path))
        elif stat.S_ISREG(info.st_mode) and self._ignored(relative):
            yield f"{info.st_size}:{info.st_mtime_ns}".encode()
        elif stat.S_ISREG(info.st_mode):
            yield from _contents(path)
        yield b"\0"

    def _ignored(self, relative: str) -> bool:
        return self.listed is not None and relative not in self.listed


def _contents(path: Path) -> Iterator[bytes]:
    with path.open("rb") as source:
        yield from iter(lambda: source.read(1024 * 1024), b"")


# Where the narratty image records the ID it was given at build time (see the Dockerfile).
IMAGE_ID_FILE = Path("/opt/narratty/image-id")
IMAGE_ID_ENV = "NARRATTY_IMAGE_ID"
_TOOLS = ("vhs", "ttyd", "ffmpeg", "ffprobe", "bash", "zsh", "fish", "tmux")
# Where VHS's browser launcher (go-rod) looks for a browser on Linux and macOS.
_BROWSERS = (
    "chrome",
    "google-chrome",
    "chromium",
    "chromium-browser",
    "/opt/google/chrome/chrome",
    "/usr/bin/google-chrome",
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
    "/snap/bin/chromium",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
)


def _file_identity(executable: Path) -> tuple[str, int, int] | None:
    """The resolved file behind ``executable``, with its size and modification time."""
    try:
        real = executable.resolve()
        if real.name == "snap" and executable.parent == Path("/snap/bin"):
            # Snap commands all link to /usr/bin/snap; the revision is in the package's path.
            real = Path("/snap", executable.name, "current").resolve()
        info = real.stat()
    except OSError:
        return None
    return str(real), info.st_size, info.st_mtime_ns


def _output(argv: list[str]) -> str:
    try:
        result = subprocess.run(argv, capture_output=True, text=True, timeout=30, check=False)  # noqa: S603
    except (OSError, subprocess.SubprocessError):
        return ""
    return result.stdout + result.stderr


def tool_fingerprint() -> dict[str, Any]:
    """The recorder's tools, browser, fonts and image, as far as they change the footage."""
    tools = {}
    for name in (*_TOOLS, *_BROWSERS):
        executable = shutil.which(name)
        if executable and (identity := _file_identity(Path(executable))):
            tools[name] = identity
    rod = Path.home() / ".cache" / "rod" / "browser"
    try:
        downloaded = sorted(path.name for path in rod.iterdir())
    except OSError:
        downloaded = []
    vhs, fc_list = shutil.which("vhs"), shutil.which("fc-list")
    fonts = sorted(_output([fc_list]).splitlines()) if fc_list else []
    try:
        image_file = IMAGE_ID_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        image_file = ""
    return {
        "tools": tools,
        "rod_browsers": downloaded,
        "vhs_version": _output([vhs, "--version"]).strip() if vhs else "",
        "fonts": _digest(fonts),
        "image": [os.environ.get(IMAGE_ID_ENV, ""), image_file],
    }


# Variables that change how the recorded shell and its programs draw. The spec's own
# ``sandbox.env`` is part of the scene keys already; its ``env_passthrough`` names are added.
_ENVIRONMENT = frozenset({"TERM", "COLORTERM", "LANG", "LANGUAGE", "TZ", "SHELL", "PATH", "HOME", "NO_COLOR"})


def recording_context(
    workspace: Path, *, exclude: frozenset[Path] = frozenset(), passthrough: Iterable[str] = ()
) -> str:
    """Fingerprint the workspace, recorder code, tools and the environment that shapes output.

    The recorder code is narratty's own files (not its version, which a development
    install derives from the Git revision).
    """
    names = _ENVIRONMENT | set(passthrough)
    environment = {key: value for key, value in os.environ.items() if key in names or key.startswith("LC_")}
    return _digest(
        {
            "workspace": workspace_digest(workspace, exclude=exclude),
            "code": workspace_digest(Path(__file__).resolve().parents[1], ignore_bytecode=True),
            "tools": tool_fingerprint(),
            "python": sys.version,
            "environment": environment,
        }
    )


# Storage. A build that reuses cached scenes joins their footage to a fresh recording,
# re-encoding both. Storing that joined video would re-encode the oldest scenes again on
# every later reuse (generational loss, and frame rounding that adds up). So the cache
# never stores a join: it stores each fresh recording as VHS wrote it, and an entry lists
# the parts of stored recordings that make up its scenes. Entries of reused scenes stay
# as they are; only freshly recorded scenes get new entries, whose parts are the reused
# prefix's parts plus the new recording. Every build re-encodes each frame once, from
# VHS's own output.


@dataclass(frozen=True)
class Footage:
    """The part of a stored recording between two positions of its own."""

    video: Path
    start_ms: int
    end_ms: int


@dataclass(frozen=True)
class SceneRecording:
    """The footage of a scene prefix and where its scenes start once the parts are joined."""

    parts: tuple[Footage, ...]
    starts_ms: dict[str, int]
    cut_ms: int


@dataclass(frozen=True)
class SceneCacheStats:
    """The number and size of stored scene recordings."""

    entries: int
    recordings: int
    bytes: int
    partial: int = 0  # files left by interrupted writes; their size counts in ``bytes``


@dataclass(frozen=True)
class ScenePositions:
    """Where the scenes start in a video, and where the last one ends."""

    starts_ms: dict[str, int]
    end_ms: int

    def cut_after(self, scenes: Sequence[str], index: int) -> int:
        """Where scene ``index`` of ``scenes`` ends: where the next one starts, or the end."""
        following = scenes[index + 1] if index + 1 < len(scenes) else None
        return self.starts_ms[following] if following else self.end_ms


_PARTIAL_GRACE_S = 3600


def _position(value: Any) -> bool:
    return type(value) is int and value >= 0


@dataclass(frozen=True)
class _StoredPart:
    """A part as an entry lists it, not checked yet."""

    video: Any
    start_ms: Any
    end_ms: Any

    @property
    def valid(self) -> bool:
        """Whether it names a recording in the cache and a span of it."""
        return self._names_recording() and _position(self.start_ms) and self._spans()

    def _names_recording(self) -> bool:
        name = self.video
        return isinstance(name, str) and Path(name).name == name and name.endswith(".mp4")

    def _spans(self) -> bool:
        return _position(self.end_ms) and self.start_ms < self.end_ms


@dataclass(frozen=True)
class _StoredEntry:
    """An entry as its file holds it, not checked yet."""

    parts: Any
    starts_ms: Any
    cut_ms: Any

    def recording(self, videos: Path) -> SceneRecording | None:
        """The recording it describes, or None when it is damaged or a recording is missing."""
        footage = self._footage(videos)
        if footage is None or not self._positions_valid():
            return None
        if not all(part.video.is_file() for part in footage):
            return None
        return SceneRecording(footage, self.starts_ms, self.cut_ms)

    def _footage(self, videos: Path) -> tuple[Footage, ...] | None:
        if not isinstance(self.parts, list) or not self.parts:
            return None
        parts = [_StoredPart(part["video"], part["start_ms"], part["end_ms"]) for part in self.parts]
        if not all(part.valid for part in parts):
            return None
        return tuple(Footage(videos / part.video, part.start_ms, part.end_ms) for part in parts)

    def _positions_valid(self) -> bool:
        return self._starts_valid() and self._cut_valid()

    def _starts_valid(self) -> bool:
        starts = self.starts_ms
        return isinstance(starts, dict) and all(
            isinstance(scene, str) and _position(position) for scene, position in starts.items()
        )

    def _cut_valid(self) -> bool:
        cut = self.cut_ms
        return _position(cut) and cut != 0 and all(position < cut for position in self.starts_ms.values())


@dataclass(frozen=True)
class _FreshRecording:
    """A newly stored recording of the scenes after the reused ones, and their entries.

    ``prefix`` are the reused scenes' parts and ``first_ms`` is where the fresh scenes
    start in the recording; ``positions`` are in the build's video, ``own`` in the recording.
    """

    name: str
    prefix: list[dict[str, Any]]
    first_ms: int
    positions: ScenePositions
    own: ScenePositions

    def entries(self, scenes: Sequence[str], reused: set[str]) -> Iterator[tuple[str, dict[str, Any]]]:
        """Each fresh scene that has footage of its own, with its entry."""
        for index, scene in enumerate(scenes):
            if scene in reused:
                continue
            data = self._entry(scenes, index)
            if data is not None:
                yield scene, data

    def _entry(self, scenes: Sequence[str], index: int) -> dict[str, Any] | None:
        """The entry of scene ``index``; None when the scene has no footage of its own."""
        cut, own_cut = self.positions.cut_after(scenes, index), self.own.cut_after(scenes, index)
        if cut <= self.positions.starts_ms[scenes[index]] or own_cut <= self.first_ms:
            return None
        return {
            "parts": [*self.prefix, {"video": self.name, "start_ms": self.first_ms, "end_ms": own_cut}],
            "starts_ms": {other: self.positions.starts_ms[other] for other in scenes[: index + 1]},
            "cut_ms": cut,
        }


class SceneCache:
    """Recordings referenced by cumulative scene keys."""

    def __init__(self, root: Path) -> None:
        self.root = root / "scenes"

    def _entry(self, key: str) -> Path:
        return self.root / "keys" / f"{key}.json"

    def has(self, key: str) -> bool:
        """Whether an entry exists for ``key``, usable or not."""
        return self._entry(key).is_file()

    def get(self, key: str) -> SceneRecording | None:
        """Return a complete cache entry, or None for a missing or damaged entry."""
        entry = self._entry(key)
        try:
            data = json.loads(entry.read_text(encoding="utf-8"))
            stored = _StoredEntry(data["parts"], data["starts_ms"], data["cut_ms"])
            recording = stored.recording(self.root / "videos")
        except (OSError, ValueError, TypeError, KeyError):
            return None
        if recording is not None:
            # Marks the entry as used for `cache prune`; a read-only cache is still usable.
            _touch(entry, *(part.video for part in recording.parts))
        return recording

    def put(
        self,
        keys: dict[str, str],
        video: Path,
        positions: ScenePositions,
        *,
        base: SceneRecording | None = None,
        video_positions: ScenePositions | None = None,
    ) -> None:
        """Atomically publish a recording after the build has passed its checks.

        ``keys`` are the visible scenes in order and ``positions`` where they are in the
        build's video. Without ``base`` that video is ``video``. With it, the first
        scenes were reused from ``base`` and keep their entries; ``video`` is the fresh
        recording of the rest, and ``video_positions`` are positions in it.
        """
        reused = set(base.starts_ms) if base else set()
        fresh = [scene for scene in keys if scene not in reused]
        if not fresh:
            return
        own = video_positions or positions
        (self.root / "videos").mkdir(parents=True, exist_ok=True)
        (self.root / "keys").mkdir(parents=True, exist_ok=True)
        recording = _FreshRecording(
            self._store_video(video),
            _listed_parts(base),
            own.starts_ms[fresh[0]] if base else 0,
            positions,
            own,
        )
        for scene, data in recording.entries(list(keys), reused):
            _write_atomically(self._entry(keys[scene]), json.dumps(data, sort_keys=True))

    def _store_video(self, video: Path) -> str:
        """Copy ``video`` into the cache under a new name, and return that name."""
        videos = self.root / "videos"
        name = f"{uuid.uuid4().hex}.mp4"
        staged = videos / f"{name}.part"
        try:
            shutil.copyfile(video, staged)
            os.replace(staged, videos / name)
        finally:
            staged.unlink(missing_ok=True)
        return name

    def _partial(self) -> list[Path]:
        return [*(self.root / "videos").glob("*.part"), *(self.root / "keys").glob("*.part")]

    def stats(self) -> SceneCacheStats:
        entries = list((self.root / "keys").glob("*.json"))
        files = [*(self.root / "videos").glob("*.mp4"), *(partial := self._partial())]
        return SceneCacheStats(
            len(entries), len(files) - len(partial), sum(_size(path) for path in files), len(partial)
        )

    def prune(self, older_than_s: float, *, now: float | None = None) -> SceneCacheStats:
        """Remove stale entries, unreferenced recordings and leftovers of interrupted writes.

        Leftovers younger than an hour may belong to a running build and are kept.
        """
        now = time.time() if now is None else now
        cutoff = now - older_than_s
        entries = list((self.root / "keys").glob("*.json"))
        removed = [entry for entry in entries if entry.stat().st_mtime < cutoff]
        for entry in removed:
            entry.unlink()
        videos = self._unreferenced([entry for entry in entries if entry not in removed], cutoff)
        partial_cutoff = min(cutoff, now - _PARTIAL_GRACE_S)
        partial = [path for path in self._partial() if path.stat().st_mtime < partial_cutoff]
        size = _remove([*videos, *partial])
        return SceneCacheStats(len(removed), len(videos), size, len(partial))

    def _unreferenced(self, entries: Sequence[Path], cutoff: float) -> list[Path]:
        """Recordings older than ``cutoff`` that none of ``entries`` lists."""
        referenced = _referenced(entries)
        return [
            video
            for video in (self.root / "videos").glob("*.mp4")
            if video.name not in referenced and video.stat().st_mtime < cutoff
        ]


def _listed_parts(base: SceneRecording | None) -> list[dict[str, Any]]:
    """The parts of ``base`` as an entry lists them (none without a base)."""
    return [asdict(part) | {"video": part.video.name} for part in base.parts] if base else []


def _remove(paths: Sequence[Path]) -> int:
    """Remove ``paths``; returns the bytes they took."""
    size = sum(_size(path) for path in paths)
    for path in paths:
        path.unlink(missing_ok=True)
    return size


def _touch(*paths: Path) -> None:
    for path in paths:
        with contextlib.suppress(OSError):
            path.touch()


def _write_atomically(path: Path, data: str) -> None:
    pending = path.with_name(f"{path.name}.{uuid.uuid4().hex}.part")
    try:
        pending.write_text(data, encoding="utf-8")
        os.replace(pending, path)
    finally:
        pending.unlink(missing_ok=True)


def _referenced(entries: Sequence[Path]) -> set[str]:
    """The recordings that the readable ``entries`` list."""
    referenced: set[str] = set()
    for entry in entries:
        try:
            parts = json.loads(entry.read_text(encoding="utf-8"))["parts"]
            referenced.update(part["video"] for part in parts)
        except (OSError, ValueError, TypeError, KeyError):
            continue
    return referenced


def _size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:  # removed by a concurrent build
        return 0
