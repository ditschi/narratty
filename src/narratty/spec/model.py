"""Pydantic models for ``.narratty.yaml``.

Every model forbids unknown keys, so typos surface as validation errors instead
of being silently ignored. Scenes and the top-level sections live here; the
building blocks, actions, visuals and ``markdown`` entries have modules of their
own and are re-exported, so ``narratty.spec.model`` names every model.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from narratty.spec.actions import (
    ACTION_KEYS,
    BARE_ACTIONS,
    EDITOR_ACTIONS,
    VHS_KEYS,
    Action,
    CtrlSequence,
    Diff,
    Enter,
    Focus,
    Hold,
    Key,
    Reveal,
    Run,
    TypeCommand,
    Wait,
    WaitSpec,
    expand_shorthand,
)
from narratty.spec.base import (
    DURATION_PATTERN,
    HOST_PORT_PATTERN,
    SCENE_ID_PATTERN,
    Duration,
    ExpectExit,
    SpecModel,
    parse_requirement,
    to_ms,
)
from narratty.spec.entries import (
    ADMONITION_FIELDS,
    BlockOverride,
    HeadingOverlays,
    MarkdownEntry,
    MarkdownNarration,
    SceneDefaults,
    Section,
    SectionFilter,
    SectionPath,
    Sections,
)
from narratty.spec.visuals import (
    BUILTIN_OVERLAY_STYLES,
    SLIDE_CONTENT,
    SLIDE_IMAGE_TYPES,
    Browser,
    Overlay,
    OverlayPosition,
    OverlayStyle,
    ShowBrowser,
    ShowOverlay,
    ShowSlide,
    Slide,
    Slides,
    SlideTable,
    SlideTheme,
)

__all__ = [
    "ACTION_KEYS",
    "ADMONITION_FIELDS",
    "BARE_ACTIONS",
    "BUILTIN_OVERLAY_STYLES",
    "COLOR",
    "DEFAULT_VOICES",
    "DRACULA",
    "DURATION_PATTERN",
    "EDITOR_ACTIONS",
    "ENV_SOURCES",
    "HOST_PORT_PATTERN",
    "PACKAGE_MANAGERS",
    "PACKAGE_PATTERN",
    "SCENE_ID_PATTERN",
    "SLIDE_CONTENT",
    "SLIDE_IMAGE_TYPES",
    "VHS_KEYS",
    "Action",
    "BlockOverride",
    "Browser",
    "CtrlSequence",
    "Diff",
    "Duration",
    "EndCard",
    "Enter",
    "EnvCompose",
    "Environment",
    "ExpectExit",
    "Focus",
    "HeadingOverlays",
    "Hold",
    "Key",
    "KokoroOptions",
    "MarkdownEntry",
    "MarkdownNarration",
    "Meta",
    "Mount",
    "Overlay",
    "OverlayPosition",
    "OverlayStyle",
    "PiperOptions",
    "Requires",
    "Reveal",
    "Run",
    "Sandbox",
    "Scene",
    "SceneDefaults",
    "Section",
    "SectionFilter",
    "SectionPath",
    "Sections",
    "ShowBrowser",
    "ShowOverlay",
    "ShowSlide",
    "Slide",
    "SlideTable",
    "SlideTheme",
    "Slides",
    "Spec",
    "SpecModel",
    "Terminal",
    "TerminalColors",
    "Timing",
    "TtsConfig",
    "TypeCommand",
    "Wait",
    "WaitSpec",
    "Workspace",
    "parse_requirement",
    "to_ms",
]


# What a hidden scene may not show, and how its error names it.
_HIDDEN_VISUALS = ((ShowOverlay, "an overlay"), (ShowBrowser, "a browser"), (ShowSlide, "a slide"))


class Scene(SpecModel):
    """One narrated (or silent) step of the video."""

    id: str = Field(pattern=SCENE_ID_PATTERN)
    narration: str | None = None
    actions: list[Action] = []
    hidden: bool = False
    typing_speed_ms: Annotated[Duration, Field(gt=0)] | None = None
    pause_ms: Annotated[Duration, Field(ge=0)] | None = Field(
        None,
        description="Pause after each `key` and `ctrl_sequence` in this scene; defaults to timing.pause_ms.",
    )
    narration_start: Literal["with_actions", "after_actions"] = "with_actions"
    timelapse: float | None = Field(
        None,
        gt=1,
        le=1000,
        description="Show the scene this many times faster (e.g. a long download).",
    )
    expect_exit: ExpectExit | None = Field(
        None,
        description="Exit codes of the scene's commands: success (all exit 0, the default), "
        "failure (at least one fails) or any (not checked).",
    )
    fast: bool | None = Field(
        None,
        description="Fill long pauses with still frames (true) or record them in full (false); "
        "overrides --fast.",
    )

    @field_validator("actions", mode="before")
    @classmethod
    def _shorthand(cls, value: Any) -> Any:
        return [expand_shorthand(item) for item in value] if isinstance(value, list) else value

    @field_validator("narration")
    @classmethod
    def _normalize_narration(cls, value: str | None) -> str | None:
        if value is None:
            return None
        text = " ".join(value.split())
        return text or None

    @model_validator(mode="after")
    def _consistent(self) -> Scene:
        if self.hidden and self.narration:
            raise ValueError("a hidden scene cannot have narration")
        self._check_auto_holds()
        self._check_timelapse()
        self._check_hidden_visuals()
        return self

    def _auto_hold_count(self) -> int:
        return sum(1 for a in self.actions if isinstance(a, Hold) and a.hold == "auto")

    def _check_auto_holds(self) -> None:
        auto_holds = self._auto_hold_count()
        if auto_holds > 1:
            raise ValueError("only one 'hold: auto' is allowed per scene")
        if auto_holds and not self.narration:
            raise ValueError("'hold: auto' needs narration to take its length from")

    def _check_timelapse(self) -> None:
        if self.timelapse is None:
            return
        if self.hidden:
            raise ValueError("a hidden scene cannot have a timelapse")
        if self._auto_hold_count():
            raise ValueError("a timelapse scene cannot use 'hold: auto'; narration is waited for anyway")

    def _check_hidden_visuals(self) -> None:
        if not self.hidden:
            return
        for kind, shown in _HIDDEN_VISUALS:
            if any(isinstance(a, kind) for a in self.actions):
                raise ValueError(f"a hidden scene cannot show {shown}")


# ── top-level sections ────────────────────────────────────────────────────────


class Meta(SpecModel):
    title: str = "Untitled"


class PiperOptions(SpecModel):
    length_scale: float = Field(1.0, gt=0)
    sentence_silence: float = Field(0.2, ge=0)


class KokoroOptions(SpecModel):
    speed: float = Field(1.0, gt=0)
    lang: str | None = Field(None, description="Language code; defaults to the voice's language.")


DEFAULT_VOICES = {"kokoro": "af_heart", "piper": "en_US-lessac-medium"}


class TtsConfig(SpecModel):
    provider: str = "kokoro"
    voice: str = Field(
        "af_heart",
        description="Voice id; defaults to af_heart for kokoro and en_US-lessac-medium for piper.",
    )
    piper: PiperOptions = PiperOptions()
    kokoro: KokoroOptions = KokoroOptions()
    lexicon: dict[Annotated[str, Field(min_length=1)], Annotated[str, Field(min_length=1)]] = Field(
        {},
        description=(
            "How to say terms the narration spells literally, e.g. {'k8s': 'kubernetes'}. "
            "Overrides the built-in, user and project lexicons."
        ),
    )

    @model_validator(mode="before")
    @classmethod
    def _provider_default_voice(cls, data: Any) -> Any:
        if isinstance(data, dict) and "voice" not in data:
            provider = data.get("provider", "kokoro")
            if provider in DEFAULT_VOICES:
                return {**data, "voice": DEFAULT_VOICES[provider]}
        return data

    def provider_options(self) -> dict[str, Any]:
        """Options of the selected provider, as a plain dict (part of the cache key).

        The lexicon is not an option: it changes the spoken text, which is in the key.
        """
        options = getattr(self, self.provider, None)
        return options.model_dump() if isinstance(options, BaseModel) else {}


class Timing(SpecModel):
    narration_buffer_ms: Duration = Field(500, ge=0)
    lead_in_ms: Duration = Field(300, ge=0)
    tail_ms: Duration = Field(1000, ge=0)
    run_hold_ms: Duration = Field(500, ge=0, description="Pause after each `run` action.")
    pause_ms: Duration = Field(100, ge=0, description="Pause after each `key` and `ctrl_sequence`.")
    measured_durations: bool = Field(
        True,
        description="Wait after each `run` as long as `narratty check` measured its command; "
        "false plans with `run_hold_ms` only.",
    )


COLOR = r"^#[0-9a-fA-F]{6}$"
DRACULA = {
    "background": "#1e1f29",
    "foreground": "#f8f8f2",
    "selection": "#44475a",
    "cursor": "#bbbbbb",
    "black": "#000000",
    "red": "#ff5555",
    "green": "#50fa7b",
    "yellow": "#f1fa8c",
    "blue": "#bd93f9",
    "magenta": "#ff79c6",
    "cyan": "#8be9fd",
    "white": "#bbbbbb",
    "brightBlack": "#555555",
    "brightRed": "#ff5555",
    "brightGreen": "#50fa7b",
    "brightYellow": "#f1fa8c",
    "brightBlue": "#bd93f9",
    "brightMagenta": "#ff79c6",
    "brightCyan": "#8be9fd",
    "brightWhite": "#ffffff",
}
"""VHS's Dracula theme: the default terminal colours, and the base of a theme mapping."""


class TerminalColors(SpecModel):
    """Terminal colours as in a VHS theme; unset ones are Dracula's (since 0.8)."""

    background: str | None = Field(None, pattern=COLOR)
    foreground: str | None = Field(None, pattern=COLOR)
    selection: str | None = Field(None, pattern=COLOR)
    cursor: str | None = Field(None, pattern=COLOR)
    black: str | None = Field(None, pattern=COLOR)
    red: str | None = Field(None, pattern=COLOR)
    green: str | None = Field(None, pattern=COLOR)
    yellow: str | None = Field(None, pattern=COLOR)
    blue: str | None = Field(None, pattern=COLOR)
    magenta: str | None = Field(None, pattern=COLOR)
    cyan: str | None = Field(None, pattern=COLOR)
    white: str | None = Field(None, pattern=COLOR)
    brightBlack: str | None = Field(None, pattern=COLOR)  # noqa: N815 (VHS's key)
    brightRed: str | None = Field(None, pattern=COLOR)  # noqa: N815
    brightGreen: str | None = Field(None, pattern=COLOR)  # noqa: N815
    brightYellow: str | None = Field(None, pattern=COLOR)  # noqa: N815
    brightBlue: str | None = Field(None, pattern=COLOR)  # noqa: N815
    brightMagenta: str | None = Field(None, pattern=COLOR)  # noqa: N815
    brightCyan: str | None = Field(None, pattern=COLOR)  # noqa: N815
    brightWhite: str | None = Field(None, pattern=COLOR)  # noqa: N815

    def palette(self) -> dict[str, str]:
        """All colours, Dracula's where unset."""
        return DRACULA | self.model_dump(exclude_none=True)


class Terminal(SpecModel):
    width: int = Field(1200, ge=100)
    height: int = Field(700, ge=100)
    theme: str | TerminalColors = Field(
        "Dracula", description="A VHS theme name, or colours of one (since 0.8); unset colours are Dracula's."
    )

    font_size: int = Field(22, ge=6)
    typing_speed_ms: Duration = Field(40, gt=0)
    shell: Literal["bash", "zsh", "fish", "sh"] = "bash"
    prompt: str = "$ "
    layout: Literal["plain", "editor"] = Field(
        "plain", description="`editor`: a file explorer with preview on top, the shell below (tmux + yazi)."
    )

    def palette(self) -> dict[str, str] | None:
        """The terminal colours when known: a mapping, or the default Dracula."""
        if isinstance(self.theme, TerminalColors):
            return self.theme.palette()
        return dict(DRACULA) if self.theme.strip().casefold() == "dracula" else None


class Requires(SpecModel):
    tools: list[str] = []
    narratty: str | None = Field(
        None,
        description="narratty versions this spec needs, e.g. '>=0.3' (checked before the rest of the spec).",
    )

    @field_validator("narratty")
    @classmethod
    def _specifier(cls, value: str | None) -> str | None:
        if value is not None:
            parse_requirement(value)
        return value


class Workspace(SpecModel):
    source: str = "."
    mode: Literal["snapshot", "rw", "ro"] = "snapshot"
    include_uncommitted: bool = True
    caches: dict[str, str] = {}
    artifacts: list[str] = []


class Mount(SpecModel):
    host: str
    container: str
    mode: Literal["ro", "rw"] = "ro"


class Sandbox(SpecModel):
    network: Literal["none", "allowlist", "full"] = "none"
    allow_hosts: list[Annotated[str, Field(pattern=HOST_PORT_PATTERN)]] = []
    env_passthrough: list[Annotated[str, Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")]] = []
    env: dict[str, str] = {}
    extra_mounts: list[Mount] = []
    ssh_agent: bool = False
    docker: bool = Field(
        False,
        description="Give the demo your Docker or Podman engine. This is full control of the host.",
    )

    @model_validator(mode="after")
    def _hosts_need_allowlist(self) -> Sandbox:
        if self.allow_hosts and self.network != "allowlist":
            raise ValueError("allow_hosts only applies with 'network: allowlist'")
        if self.network == "allowlist" and not self.allow_hosts:
            raise ValueError("'network: allowlist' needs at least one entry in allow_hosts")
        return self

    @property
    def elevated(self) -> bool:
        """True when the sandbox asks for more than the locked-down default."""
        return bool(
            self.network != "none"
            or self.env_passthrough
            or self.extra_mounts
            or self.ssh_agent
            or self.docker
        )


ENV_SOURCES = ("image", "compose", "container")
PACKAGE_MANAGERS = ("apt", "apk", "dnf", "microdnf", "yum", "zypper")
PACKAGE_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9.+_:=~<>*-]*$"


class EnvCompose(SpecModel):
    """A service of the project's Compose file (path relative to the spec)."""

    file: str | list[str] = Field("compose.yaml", description="Compose file, or several merged in order.")
    service: str = Field(min_length=1, description="Service the demo shell runs in.")


class Environment(SpecModel):
    """A project container the demo shell runs in; the rest of narratty stays outside it."""

    image: str | None = Field(None, min_length=1, description="Image to run the demo shell in.")
    compose: EnvCompose | None = Field(None, description="Run in a service of a Compose file.")
    container: str | None = Field(None, min_length=1, description="Run in this running container.")
    workdir: str | None = Field(
        None,
        pattern=r"^/",
        description="Where the shell starts; for image also where the workspace is mounted "
        "(default /work). compose and container default to the container's working directory.",
    )
    user: str = Field(
        "host",
        pattern=r"^(host|image|[0-9]+(:[0-9]+)?|[a-z_][a-z0-9_-]*)$",
        description="host: your user id, so files stay yours; image: the image's user; a user name; "
        "or UID[:GID].",
    )
    env: dict[str, str] = Field({}, description="Variables set in the environment's container.")
    read_only: bool = Field(False, description="Mount the image's root filesystem read-only.")
    packages: list[Annotated[str, Field(pattern=PACKAGE_PATTERN)]] = Field(
        [], description="Packages to add for the demo, with the image's package manager."
    )
    package_manager: Literal["auto", "apt", "apk", "dnf", "microdnf", "yum", "zypper"] = Field(
        "auto", description="auto detects it in the image."
    )
    setup: list[Annotated[str, Field(min_length=1)]] = Field(
        [], description="Shell commands run as root when the image is built (after packages)."
    )
    toolkit: Literal["prefer", "fallback", "off"] = Field(
        "prefer",
        description="Mount narratty's demo toolkit: first on PATH (prefer), last (fallback) or not (off).",
    )

    @model_validator(mode="after")
    def _one_source(self) -> Environment:
        given = [name for name in ENV_SOURCES if getattr(self, name) is not None]
        if len(given) != 1:
            raise ValueError(f"set exactly one of: {', '.join(ENV_SOURCES)}")
        if self.container is not None and self.layered:
            raise ValueError("packages and setup cannot be added to a running container")
        if self.container is not None and self.env:
            raise ValueError("env cannot be set for a running container")
        return self

    @property
    def mount_point(self) -> str:
        """Where image environments mount the workspace."""
        return self.workdir or "/work"

    @property
    def layered(self) -> bool:
        """True when narratty adds packages or setup commands on top of the image."""
        return bool(self.packages or self.setup)

    @property
    def source(self) -> str:
        """The key naming where the container comes from (``image``, …)."""
        return next(name for name in ENV_SOURCES if getattr(self, name) is not None)


class EndCard(SpecModel):
    """The closing "Created with narratty" card with a link and QR code to the docs."""

    enabled: bool | None = Field(
        None, description="Show the card. Unset follows ~/.config/narratty/config.toml (on by default)."
    )
    duration_ms: Duration = Field(4000, ge=1000, description="How long the card stays on screen.")
    qr: bool = Field(True, description="Show a QR code of the docs link when the terminal is large enough.")


class Spec(SpecModel):
    """A complete ``.narratty.yaml`` document."""

    version: Literal[1] = 1
    meta: Meta = Meta()
    tts: TtsConfig = TtsConfig()
    timing: Timing = Timing()
    terminal: Terminal = Terminal()
    requires: Requires = Requires()
    workspace: Workspace = Workspace()
    sandbox: Sandbox = Sandbox()
    environment: Environment | None = None
    end_card: EndCard = EndCard()
    subtitles: Literal["none", "files", "track", "burn"] = Field(
        "none",
        description="Subtitles from the narration: files (.srt/.vtt beside the output), "
        "track (soft track in the mp4) or burn (drawn into the video).",
    )
    overlay_styles: dict[Annotated[str, Field(pattern=SCENE_ID_PATTERN)], OverlayStyle] = Field(
        {},
        description="Named overlay styles, used as `overlay: {text: ..., style: <name>}`. "
        "The built-in styles (default, chapter, heading-1 to heading-4, breadcrumb, file) "
        "can be changed here.",
    )
    narration: MarkdownNarration = Field(
        "all", description="Default narration rule of `markdown` entries in scenes."
    )
    slides: Slides = Slides()
    scenes: list[Scene] = Field(min_length=1)

    @field_validator("end_card", mode="before")
    @classmethod
    def _end_card_shorthand(cls, value: Any) -> Any:
        """``end_card: false`` is short for ``end_card: {enabled: false}``."""
        return {"enabled": value} if isinstance(value, bool) else value

    @model_validator(mode="after")
    def _container_runs_in_place(self) -> Spec:
        in_container = self.environment is not None and bool(self.environment.container)
        if in_container and self.workspace.mode != "rw":
            raise ValueError(
                "environment.container runs in the container's own files; set workspace.mode to rw"
            )
        return self

    @model_validator(mode="after")
    def _unique_scene_ids(self) -> Spec:
        seen: set[str] = set()
        for scene in self.scenes:
            if scene.id in seen:
                raise ValueError(f"duplicate scene id {scene.id!r}")
            seen.add(scene.id)
        return self

    @model_validator(mode="after")
    def _known_overlay_styles(self) -> Spec:
        known = {*BUILTIN_OVERLAY_STYLES, *self.overlay_styles}
        for scene in self.scenes:
            for action in scene.actions:
                if isinstance(action, ShowOverlay) and action.overlay.style not in known:
                    raise ValueError(
                        f"scene {scene.id!r}: unknown overlay style {action.overlay.style!r}; "
                        f"expected one of {', '.join(sorted(known))}"
                    )
        return self

    @model_validator(mode="after")
    def _editor_actions_need_the_layout(self) -> Spec:
        if self.terminal.layout == "editor":
            return self
        for scene in self.scenes:
            for action in scene.actions:
                name = next(iter(type(action).model_fields))
                if name in EDITOR_ACTIONS:
                    raise ValueError(f"scene {scene.id!r}: '{name}' needs 'terminal.layout: editor'")
        return self

    @property
    def uses_diff(self) -> bool:
        """True when a scene shows a diff (the recording then starts with a baseline)."""
        return any(isinstance(action, Diff) for scene in self.scenes for action in scene.actions)

    @property
    def narrated_scenes(self) -> list[Scene]:
        """Scenes that have narration, in order."""
        return [scene for scene in self.scenes if scene.narration]
