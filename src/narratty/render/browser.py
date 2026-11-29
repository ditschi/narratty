"""Browser views: a web page or local HTML file shown over the terminal.

A ``browser`` action marks a point in its scene, like an overlay. Headless Chromium
(VHS records with it, so it is already there) captures the page at the video's width.
The view covers the picture under a slim address bar from there until its scene ends
or ``duration_ms`` has passed, and with ``scroll`` moves down the page meanwhile.

The mp4 gets the bar and the page as images for ffmpeg (see ``overlays.filter_graph``);
the cast page shows the same images over the player. Slides (:mod:`.slides`) are views
of a generated page, full screen without the bar.

Mermaid diagrams (``.mermaid`` elements) on a page that does not draw them itself are
drawn with a local ``mermaid.min.js`` before the capture, so they need no network.
"""

# aihealth: disable=primitive_obsession -- the DevTools protocol speaks in method names, session
# ids, file descriptors and pixel sizes; wrapping each in a class would only add indirection.

from __future__ import annotations

import base64
import contextlib
import glob
import json
import os
import select
import shutil
import signal
import subprocess
import tempfile
import time
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, TypeGuard

from narratty.errors import MissingDependencyError, RenderError
from narratty.render import slides
from narratty.render.overlays import FADE_MS, OverlayImage, Shown, frame_px
from narratty.render.script import END_CUE, overlay_cue
from narratty.spec.model import (
    Action,
    Browser,
    Scene,
    ShowBrowser,
    ShowOverlay,
    ShowSlide,
    Slide,
    Spec,
    Terminal,
)

CHROMIUM_NAMES = (
    "chromium",
    "chromium-browser",
    "google-chrome",
    "google-chrome-stable",
    "chrome",
    "chrome-headless-shell",
    "headless_shell",
)
# Where VHS (go-rod) downloads its own Chromium when none is installed.
ROD_BROWSERS = "~/.cache/rod/browser/*/chrome"
MAX_SCREENS = 4
SCROLL_PAUSE_MS = 1000
SETTLE_MS = 500
SLIDE_LOAD_MS = 5000
STARTUP_S = 90
PAGE_HEIGHT_JS = "Math.max(document.documentElement.scrollHeight, document.body?.scrollHeight ?? 0)"
MERMAID_ENV = "NARRATTY_MERMAID_JS"
MERMAID_FILE = "mermaid.min.js"
FONTAWESOME_ENV = "NARRATTY_FONTAWESOME_JSON"
# Diagrams not drawn yet, on a page that does not bring its own Mermaid.
NEEDS_MERMAID_JS = (
    "typeof window.mermaid === 'undefined' && [...document.querySelectorAll('.mermaid:not(section)')]"
    ".some(e => !e.shadowRoot && !e.querySelector('svg') && !e.dataset.processed)"
)
NEEDS_FONTAWESOME = (
    "[...document.querySelectorAll('.mermaid:not(section)')].some(e => /\\bfa:[\\w-]+/.test(e.textContent))"
)
# The focus ID names exactly one node or subgraph: its data-id, or its SVG id without the
# diagram's prefix (Mermaid 11 writes "<svg id>-flowchart-<node id>-<n>" and "<svg id>-<subgraph id>").
# In a sequence diagram it names a participant (both its boxes, top and bottom): a box is a
# <rect class="actor" name="<id>"> in a <g>, an actor figure a <g class="actor-man" name="<id>">.
# Mermaid sizes each label by measuring it, and a page zoom (slides zoom their 1280 px layout to
# the video) scales those measurements but not the text, which then overflows its box and is
# clipped. So the diagrams are drawn unzoomed; the page zoom scales them afterwards, text and all.
RUN_MERMAID_JS = (
    "const page = document.documentElement.style, zoom = page.getPropertyValue('zoom'),"
    " important = page.getPropertyPriority('zoom');"
    "page.setProperty('zoom', '1', 'important');"
    "mermaid.initialize({startOnLoad: false, theme: document.body.dataset.mermaidTheme || 'default', "
    "fontFamily: 'DejaVu Sans, Noto Color Emoji, sans-serif'});"
    "mermaid.run({querySelector: '.mermaid:not(section)'})"
    ".then(() => {"
    "const focus = document.body.dataset.mermaidFocus;"
    "if (!focus) return;"
    "const name = e => {"
    "if (e.hasAttribute('data-id')) return e.getAttribute('data-id');"
    "const svg = e.closest('svg');"
    "const id = svg && svg.id && e.id.startsWith(svg.id + '-') ? e.id.slice(svg.id.length + 1) : e.id;"
    "const node = e.classList.contains('node') && /^flowchart-(.+)-\\d+$/.exec(id);"
    "return node ? node[1] : id;"
    "};"
    "const targets = [...document.querySelectorAll('svg .node, svg .cluster')];"
    "const actors = [...document.querySelectorAll('svg rect.actor[name], svg g.actor-man[name]')];"
    "const found = targets.filter(e => name(e) === focus);"
    "const people = actors.filter(e => e.getAttribute('name') === focus);"
    "if (!found.length && people.length) {"
    "people.forEach(e => (e.tagName.toLowerCase() === 'rect' ? e.parentElement : e)"
    ".classList.add('narratty-focus'));"
    "return;"
    "}"
    "const names = [...targets.map(name), ...new Set(actors.map(e => e.getAttribute('name')))];"
    "const ids = ' (rendered ids: ' + names.filter(Boolean).join(', ') + ')';"
    "if (!found.length) throw new Error('no Mermaid node or subgraph with id ' + focus + ids);"
    "if (found.length > 1) throw new Error(found.length + ' Mermaid nodes or subgraphs have the id ' "
    "+ focus + ids);"
    "found[0].classList.add('narratty-focus');"
    "})"
    ".catch(e => { throw new Error((e && (e.message || e.str)) || String(e)); })"
    ".finally(() => page.setProperty('zoom', zoom, important))"
)


def capture_note(spec: Spec) -> str | None:
    """The log line for drawing the spec's browser views and slides, or None without any."""
    actions = [action for scene in spec.scenes for action in scene.actions]
    counts = (
        (sum(isinstance(action, ShowBrowser) for action in actions), "browser view"),
        (sum(isinstance(action, ShowSlide) for action in actions), "slide"),
    )
    parts = [f"{count} {noun}{'s' if count != 1 else ''}" for count, noun in counts if count]
    return f"capturing {' and '.join(parts)}" if parts else None


@dataclass(frozen=True)
class View:
    """One browser view or slide (then ``browser`` is None) as it appears in the output."""

    browser: Browser | None
    start_ms: int
    end_ms: int
    scene_id: str = ""
    slide: Slide | None = None
    # Follows the view before it with no terminal in between: it fades in over that view,
    # which stays up underneath instead of fading out.
    joined: bool = False


def schedule(spec: Spec, times: Mapping[str, int]) -> list[View]:
    """Every browser view and slide of ``spec`` with its start and end, given scene and cue ``times``.

    A later view in the same scene replaces an earlier one. A view that ends with its scene
    stays up until the next scene's first view when only text overlays come before that one,
    so a change of slide (or of a table's highlighted row) never shows the terminal.
    """
    end = times[END_CUE]
    visible = [scene for scene in spec.scenes if not scene.hidden]
    planner = _Planner(times)
    for number, scene in enumerate(visible):
        planner.add(scene, times[visible[number + 1].id] if number + 1 < len(visible) else end)
    return [view for view in planner.views if view.end_ms > view.start_ms]


def _planned(scene_id: str, action: Action) -> tuple[View, int | None] | None:
    """The view ``action`` shows and how long it may stay up; None for other actions."""
    if isinstance(action, ShowBrowser):
        return View(action.browser, 0, 0, scene_id), action.browser.duration_ms
    if isinstance(action, ShowSlide):
        return View(None, 0, 0, scene_id, action.slide), action.slide.duration_ms
    return None


class _Planner:
    """The views in order; a view that replaces or follows another ends that one."""

    def __init__(self, times: Mapping[str, int]) -> None:
        self.times = times
        self.views: list[View] = []

    def add(self, scene: Scene, scene_end: int) -> None:
        """Add the views of ``scene``, which ends at ``scene_end``."""
        for index, action in enumerate(scene.actions):
            planned = _planned(scene.id, action)
            if planned is None:
                continue
            view, duration = planned
            start = self.times[overlay_cue(scene.id, index)]
            stop = scene_end if duration is None else min(scene_end, start + duration)
            joined = bool(self.views) and self._end_last(start, scene, index)
            self.views.append(replace(view, start_ms=start, end_ms=stop, joined=joined))

    def _end_last(self, start: int, scene: Scene, index: int) -> bool:
        """End the last view at ``start`` if it is still up then, or if only text overlays
        come between its end at the start of ``scene`` and action ``index``."""
        last = self.views[-1]
        bridged = last.end_ms == self.times[scene.id] and all(
            isinstance(before, ShowOverlay) for before in scene.actions[:index]
        )
        if last.end_ms >= start or bridged:
            self.views[-1] = replace(last, end_ms=start)
            return True
        return False


def without_frame_titles(views: Sequence[View], shown: Sequence[Shown]) -> list[View]:
    """``views`` without the title of a slide whose title the frame shows as it appears."""
    result = []
    for view in views:
        slide = view.slide
        if _titled(slide) and any(_frames_title(item, slide, view) for item in shown):
            view = replace(view, slide=slide.model_copy(update={"title": None}))
        result.append(view)
    return result


def _titled(slide: Slide | None) -> TypeGuard[Slide]:
    """Whether ``slide`` is a generated slide with a title."""
    return slide is not None and bool(slide.title) and slide.html is None


def _frames_title(item: Shown, slide: Slide, view: View) -> bool:
    """Whether ``item`` shows the title of ``slide`` in the frame as ``view`` appears."""
    at_start = item.start_ms <= view.start_ms < item.end_ms
    return item.look.position == "frame" and item.text == slide.title and at_start


def scaled(views: Sequence[View], factor: float) -> list[View]:
    """``views`` with every time multiplied by ``factor`` (planned → rendered length)."""
    return [replace(v, start_ms=round(v.start_ms * factor), end_ms=round(v.end_ms * factor)) for v in views]


# ── capture ───────────────────────────────────────────────────────────────────


def find_chromium() -> str:
    """Path of a Chromium (or Chrome) binary."""
    for name in CHROMIUM_NAMES:
        found = shutil.which(name)
        if found:
            return found
    downloaded = sorted(glob.glob(os.path.expanduser(ROD_BROWSERS)))
    if downloaded:
        return downloaded[-1]
    raise MissingDependencyError(
        "browser views need Chromium or Chrome",
        hint="install chromium, or render in the narratty image (--runtime docker)",
    )


def find_mermaid() -> Path:
    """Path of ``mermaid.min.js``: ``NARRATTY_MERMAID_JS``, else the one in the data directory."""
    from narratty.paths import data_dir

    path = Path(os.environ.get(MERMAID_ENV) or data_dir() / MERMAID_FILE)
    if path.is_file():
        return path
    raise MissingDependencyError(
        f"Mermaid diagrams need {MERMAID_FILE}, which is not at {path}",
        hint=f"render in the narratty image (--runtime docker), or put {MERMAID_FILE} "
        f"from the mermaid npm package at {path} or name its path in {MERMAID_ENV}",
    )


def page_url(url: str, workspace: Path) -> str:
    """``url`` as Chromium loads it: web and data URLs as they are, files from the workspace."""
    if url.startswith(("http://", "https://", "file://", "data:")):
        return url
    path = (workspace / url).resolve()
    if not path.is_file():
        raise RenderError(f"browser: {url} is not a file in the workspace")
    return path.as_uri()


def check_network(spec: Spec, url: str) -> None:
    """A web page cannot load in the container without network access."""
    offline = bool(os.environ.get("NARRATTY_IN_CONTAINER")) and spec.sandbox.network == "none"
    if offline and url.startswith(("http://", "https://")):
        raise RenderError(
            f"browser: {url} needs network access",
            hint="set 'sandbox: {network: full}' in the spec, or show a local HTML file",
        )


class _DevTools:
    """Chromium's DevTools protocol over ``--remote-debugging-pipe`` (fds 3 and 4)."""

    def __init__(self, process: subprocess.Popen[bytes], send_fd: int, receive_fd: int) -> None:
        self.process, self._send, self._receive = process, send_fd, receive_fd
        self._buffer, self._next_id = b"", 0
        self.events: list[dict[str, Any]] = []

    def _message(self, deadline: float) -> dict[str, Any]:
        while b"\0" not in self._buffer:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([self._receive], [], [], remaining)[0]:
                raise TimeoutError
            chunk = os.read(self._receive, 1 << 16)
            if not chunk:
                raise RenderError("browser: Chromium exited unexpectedly")
            self._buffer += chunk
        raw, _, self._buffer = self._buffer.partition(b"\0")
        message: dict[str, Any] = json.loads(raw)
        return message

    def call(self, method: str, session: str | None = None, timeout_s: float = 30, **params: Any) -> Any:
        """Send one command and wait for its result; events meanwhile are kept."""
        self._next_id += 1
        command: dict[str, Any] = {"id": self._next_id, "method": method, "params": params}
        if session:
            command["sessionId"] = session
        os.write(self._send, json.dumps(command).encode() + b"\0")
        deadline = time.monotonic() + timeout_s
        while True:
            message = self._message(deadline)
            if message.get("id") == self._next_id:
                if "error" in message:
                    raise RenderError(f"browser: {method} failed: {message['error'].get('message')}")
                return message.get("result", {})
            self.events.append(message)

    def wait_for(self, method: str, timeout_s: float) -> bool:
        """Wait until the event ``method`` arrives; False after ``timeout_s``."""
        deadline = time.monotonic() + timeout_s
        while not any(event.get("method") == method for event in self.events):
            try:
                self.events.append(self._message(deadline))
            except TimeoutError:
                return False
        return True


def _pipe_fds(commands: int, replies: int) -> None:
    """In the child: put the pipe ends where Chromium expects them (fds 3 and 4)."""
    commands, replies = os.dup(commands), os.dup(replies)
    os.dup2(commands, 3)
    os.dup2(replies, 4)


@dataclass(frozen=True)
class Capture:
    """A page to capture: ``url`` in a ``width`` × ``view_px`` viewport.

    The capture waits up to ``load_ms`` for the page to load. The image is taller than the
    viewport by the distance to ``scroll``: ``none``, a number of pixels, or with ``auto``
    the rest of the page, at most ``MAX_SCREENS`` screens in all.
    """

    url: str
    width: int
    view_px: int
    scroll: str | int = "none"
    load_ms: int = SLIDE_LOAD_MS

    def scroll_px(self, page_px: Any) -> int:
        """The distance to scroll on a page ``page_px`` high (None: unknown)."""
        if page_px is None:
            page_px = self.view_px
        if self.scroll == "auto":
            return max(0, min(int(page_px), self.view_px * MAX_SCREENS) - self.view_px)
        return 0 if self.scroll == "none" else int(self.scroll)


def capture(page: Capture, path: Path, *, chromium: str) -> int:
    """Screenshot ``page`` into ``path`` (PNG); returns the distance it scrolls."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with _headless(chromium) as tools:
        try:
            tab = _Tab.open(tools, page)
            tab.draw_mermaid()
            distance = page.scroll_px(tab.evaluate(PAGE_HEIGHT_JS))
            path.write_bytes(tab.screenshot(page.width, page.view_px + distance))
            with contextlib.suppress(RenderError, TimeoutError, OSError):
                tools.call("Browser.close", timeout_s=5)
        except TimeoutError as error:
            raise RenderError(f"browser: Chromium did not answer while capturing {page.url}") from error
    return distance


def _chromium_argv(chromium: str, profile: str) -> list[str]:
    argv = [
        chromium,
        "--headless",
        "--disable-gpu",
        "--hide-scrollbars",
        "--no-first-run",
        "--remote-debugging-pipe",
        f"--user-data-dir={profile}",
    ]
    if os.environ.get("VHS_NO_SANDBOX") or os.geteuid() == 0:
        argv.append("--no-sandbox")
    return argv


@contextlib.contextmanager
def _headless(chromium: str) -> Iterator[_DevTools]:
    """A headless Chromium on a fresh profile, stopped with its helper processes afterwards."""
    to_chromium, chromium_in = os.pipe()
    chromium_out, from_chromium = os.pipe()
    # Chromium's helper processes may still write to the profile while it is removed.
    with tempfile.TemporaryDirectory(prefix="narratty-chromium-", ignore_cleanup_errors=True) as profile:
        # Chromium reads commands from fd 3 and writes replies to fd 4.
        process = subprocess.Popen(  # noqa: S603
            _chromium_argv(chromium, profile),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,  # chatty; an undrained pipe would block it
            pass_fds=(3, 4),
            preexec_fn=lambda: _pipe_fds(to_chromium, from_chromium),  # noqa: PLW1509
            start_new_session=True,  # so its helper processes can be stopped with it
        )
        os.close(to_chromium)
        os.close(from_chromium)
        try:
            yield _DevTools(process, chromium_in, chromium_out)
        finally:
            os.close(chromium_in)
            os.close(chromium_out)
            with contextlib.suppress(subprocess.TimeoutExpired):
                process.wait(timeout=5)
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            process.wait()


class _Tab:
    """A page open in Chromium, attached over DevTools."""

    def __init__(self, tools: _DevTools, session: str) -> None:
        self.tools, self.session = tools, session

    @classmethod
    def open(cls, tools: _DevTools, page: Capture) -> _Tab:
        """Load ``page`` in a new tab and give it time to settle."""
        # The first start of a fresh profile can take a while on slow machines.
        target = tools.call("Target.createTarget", timeout_s=STARTUP_S, url="about:blank")["targetId"]
        tab = cls(tools, tools.call("Target.attachToTarget", targetId=target, flatten=True)["sessionId"])
        tab.call(
            "Emulation.setDeviceMetricsOverride",
            width=page.width,
            height=page.view_px,
            deviceScaleFactor=1,
            mobile=False,
        )
        tab.call("Page.enable")
        navigation = tab.call("Page.navigate", url=page.url)
        if navigation.get("errorText"):
            raise RenderError(f"browser: could not load {page.url}: {navigation['errorText']}")
        tools.wait_for("Page.loadEventFired", page.load_ms / 1000)
        time.sleep(SETTLE_MS / 1000)  # web fonts, late layout
        return tab

    def call(self, method: str, timeout_s: float = 30, **params: Any) -> Any:
        """Send one command to the page (see :meth:`_DevTools.call`)."""
        return self.tools.call(method, self.session, timeout_s=timeout_s, **params)

    def evaluate(self, expression: str, *, timeout_s: float = 30, await_promise: bool = False) -> Any:
        """The value of ``expression`` in the page; a thrown error becomes a :class:`RenderError`."""
        reply = self.call(
            "Runtime.evaluate",
            timeout_s=timeout_s,
            expression=expression,
            returnByValue=True,
            awaitPromise=await_promise,
        )
        if details := reply.get("exceptionDetails"):
            exception = details.get("exception") or {}
            message = exception.get("description") or exception.get("value") or details.get("text", "")
            lines = [line for line in str(message).splitlines() if not line.startswith("    at ")]
            raise RenderError("\n".join(lines).removeprefix("Error: ").strip())
        return reply["result"].get("value")

    def draw_mermaid(self) -> None:
        """Draw the page's Mermaid diagrams with the local ``mermaid.min.js`` if it does not."""
        if not self.evaluate(NEEDS_MERMAID_JS):
            return
        self.evaluate(find_mermaid().read_text(encoding="utf-8"), timeout_s=60)
        try:
            if self.evaluate(NEEDS_FONTAWESOME):
                self._register_fontawesome()
            self.evaluate(RUN_MERMAID_JS, timeout_s=60, await_promise=True)
        except RenderError as error:
            raise RenderError(f"browser: Mermaid cannot draw a diagram: {error.message}") from error

    def _register_fontawesome(self) -> None:
        """Register the bundled Iconify Font Awesome pack before Mermaid draws a diagram."""
        path = os.environ.get(FONTAWESOME_ENV)
        if not path:
            raise MissingDependencyError(
                "Mermaid Font Awesome icons need the fa6-solid Iconify pack",
                hint=f"set {FONTAWESOME_ENV} to its icons.json file or render in the narratty image",
            )
        try:
            icons = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            raise RenderError(
                f"browser: cannot load the Font Awesome icon pack at {path}: {error}"
            ) from error
        pack = json.dumps({"name": "fa", "icons": icons}, separators=(",", ":"))
        self.evaluate(f"mermaid.registerIconPacks([{pack}]);", timeout_s=60)

    def screenshot(self, width: int, height: int) -> bytes:
        """The top ``width`` × ``height`` pixels of the page as a PNG, beyond the viewport too."""
        shot = self.call(
            "Page.captureScreenshot",
            timeout_s=60,
            format="png",
            captureBeyondViewport=True,
            clip={"x": 0, "y": 0, "width": width, "height": height, "scale": 1},
        )
        return base64.b64decode(shot["data"])


# ── drawing ───────────────────────────────────────────────────────────────────


def bar_height(terminal: Terminal) -> int:
    """Height of the address bar above the page."""
    return round(terminal.font_size * 1.8)


def draw_bar(url: str, width: int, height: int, path: Path) -> Path:
    """A minimal browser title bar: three window dots and the address."""
    from PIL import Image, ImageDraw

    from narratty.render.overlays import _font

    image = Image.new("RGBA", (width, height), (40, 42, 54, 255))
    canvas = ImageDraw.Draw(image)
    dot = max(4, height // 6)
    for number, color in enumerate(((255, 85, 85), (241, 250, 140), (80, 250, 123))):
        x = height // 2 + number * dot * 3
        canvas.ellipse((x - dot, height // 2 - dot, x + dot, height // 2 + dot), fill=color)
    left = height // 2 + 9 * dot
    pad = height // 6
    canvas.rounded_rectangle(
        (left, pad, width - height // 2, height - pad), radius=(height - 2 * pad) // 2, fill=(68, 71, 90)
    )
    font = _font(False, round(height * 0.45))
    address = url.removeprefix("https://").removeprefix("http://")
    canvas.text((left + height // 2, height // 2), address, font=font, fill=(248, 248, 242), anchor="lm")
    path.parent.mkdir(parents=True, exist_ok=True)
    image.save(path)
    return path


@dataclass(frozen=True)
class Shot:
    """A captured view: the bar (none for a slide), the page and how far it scrolls."""

    view: View
    bar: Path | None
    page: Path
    view_px: int
    scroll_px: int

    @property
    def scroll_ms(self) -> tuple[int, int]:
        """When scrolling starts and ends: a pause at the top and at the bottom."""
        pause = min(SCROLL_PAUSE_MS, (self.view.end_ms - self.view.start_ms) // 4)
        return self.view.start_ms + pause, self.view.end_ms - pause


def shoot(spec: Spec, views: Sequence[View], workspace: Path, directory: Path) -> list[Shot]:
    """Capture each view's page and draw its bar into ``directory``."""
    if not views:
        return []
    camera = _Camera(spec, workspace, directory, find_chromium())
    shots = []
    for number, view in enumerate(views):
        try:
            shots.append(camera.shot(view, number))
        except RenderError as error:
            if not view.scene_id:
                raise
            raise RenderError(f"scene {view.scene_id}: {error.message}", hint=error.hint) from error
    return shots


@dataclass(frozen=True)
class _Camera:
    """Captures the views of ``spec`` with ``chromium`` into ``directory``."""

    spec: Spec
    workspace: Path
    directory: Path
    chromium: str

    def shot(self, view: View, number: int) -> Shot:
        """View ``number`` captured: a slide full screen, a web page below the frame and its bar."""
        if view.slide is not None:
            return self._slide(view, view.slide, number)
        browser = view.browser
        assert browser is not None
        spec, page = self.spec, self.directory / f"browser-{number}.png"
        width, bar_px = spec.terminal.width, bar_height(spec.terminal)
        url = page_url(browser.url, self.workspace)
        check_network(spec, url)
        height = spec.terminal.height - frame_px(spec)  # a web page stays below the frame
        request = Capture(url, width, height - bar_px, browser.scroll, browser.load_ms)
        scroll_px = capture(request, page, chromium=self.chromium)
        bar = draw_bar(
            browser.address or browser.url, width, bar_px, self.directory / f"browser-{number}-bar.png"
        )
        return Shot(view, bar, page, height - bar_px, scroll_px)

    def _slide(self, view: View, slide: Slide, number: int) -> Shot:
        if slide.html is not None:
            url = page_url(slide.html, self.workspace)
        else:
            html_file = self.directory / f"slide-{number}.html"
            html_file.parent.mkdir(parents=True, exist_ok=True)
            html_file.write_text(
                slides.page(slide, slides.look_of(self.spec), self.workspace), encoding="utf-8"
            )
            url = html_file.as_uri()
        width, height = self.spec.terminal.width, self.spec.terminal.height
        page = self.directory / f"browser-{number}.png"
        capture(Capture(url, width, height), page, chromium=self.chromium)
        return Shot(view, None, page, height, 0)


def _overlap_ms(shots: Sequence[Shot], number: int) -> int:
    """How long shot ``number`` stays up under the next one while that one fades in (0: not joined)."""
    following = shots[number + 1].view if number + 1 < len(shots) else None
    if following is None or not following.joined:
        return 0
    return min(FADE_MS, following.end_ms - following.start_ms)


def images(shots: Sequence[Shot], bar_px: int, band: int = 0) -> list[OverlayImage]:
    """Each shot as images for ffmpeg: the page (scrolling) and the bar above it.

    Web pages start below a frame ``band`` pixels high; slides draw it themselves.
    """
    result = []
    for number, shot in enumerate(shots):
        overlap = _overlap_ms(shots, number)
        start, end, fade_out = shot.view.start_ms, shot.view.end_ms + overlap, not overlap
        top = str(band + bar_px) if shot.bar else "0"
        result.append(
            OverlayImage(
                shot.page, "0", top, start, end, shot.view_px, shot.scroll_px, shot.scroll_ms, fade_out
            )
        )
        if shot.bar:
            result.append(OverlayImage(shot.bar, "0", str(band), start, end, fade_out=fade_out))
    return result


def page_views(shots: Sequence[Shot], terminal: Terminal, band: int = 0) -> list[dict[str, Any]]:
    """The views as data for the cast page (times in seconds, sizes in percent of the width).

    ``top`` keeps web pages below a frame ``band`` pixels high; slides draw it themselves.
    """

    def data_url(path: Path) -> str:
        return "data:image/png;base64," + base64.b64encode(path.read_bytes()).decode("ascii")

    width = terminal.width
    palette = terminal.palette()
    return [
        {
            "start": shot.view.start_ms / 1000,
            "end": (shot.view.end_ms + _overlap_ms(shots, number)) / 1000,
            "scroll": [shot.scroll_ms[0] / 1000, shot.scroll_ms[1] / 1000],
            "bar": data_url(shot.bar) if shot.bar else None,
            "page": data_url(shot.page),
            "bar_height": round(100 * bar_height(terminal) / width, 3) if shot.bar else 0,
            "view_height": round(100 * shot.view_px / width, 3),
            "scroll_by": round(100 * shot.scroll_px / width, 3),
            "fade": FADE_MS / 1000,
            "top": round(100 * band / width, 3) if shot.bar else 0,
            # Behind a slide where the player is taller than the video: the terminal's colour.
            "background": None if shot.bar or palette is None else palette["background"],
        }
        for number, shot in enumerate(shots)
    ]
