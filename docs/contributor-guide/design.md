# narratty: setup & implementation plan (rev 2.3)

!!! note "Planning document"
    This is the original plan. Some of it is not built yet: chapters, the
    pronunciation lexicon, `manifest.json`, the requirements image and golden-frame
    checks. The user guide describes what exists.

> Renamed from *shellcast* on 2026-09-29: that name is taken on PyPI and npm and used
> by several terminal projects and a commercial iOS app.

`narratty` is the standalone terminal recorder for the Video-as-Code pipeline and
the symmetric peer to demo-machine. It turns a `.narratty.yaml` spec into a
narrated terminal video, doing its own TTS, timing, VHS rendering and muxing. It is
usable on its own, and the top-level `videogen` CLI also generates its spec from the
combined tutorial file.

> **What changed in rev 2** (vs. the pasted draft)
> 1. Two run modes: **native** (host-installed Python CLI + host tools) and
>    **sandboxed** (the same CLI re-executes itself inside `narratty-base` via
>    Docker/Podman). See [Run modes](#run-modes-native-and-sandboxed).
> 2. A concrete **modern Python stack** (uv, Typer, Pydantic v2, pydantic-settings,
>    Rich, ruff, mypy, nox, pytest + syrupy). See [Tech stack](#tech-stack).
> 3. **Shell completion** for bash/zsh/fish/PowerShell with dynamic completers
>    for voices, providers, scene ids and spec files. See [Shell completion](#shell-completion).
> 4. **Sync model fix**: the draft appended `Sleep <audio>` *after* the actions but
>    concatenated audio back-to-back, so narration drifts ahead of the video by the
>    typing time of every scene. Rev 2 computes an explicit timeline and places each
>    clip at its scene's start. See [Sync model](#sync-model).
> 5. New actions `wait` and `hidden` scenes, new commands (`init`, `schema`,
>    `voices`, `tape`, `cache`), and proposed answers to all open questions.
> 6. Kokoro via `kokoro-onnx` (the `kokoro` package is PyTorch-based, not ONNX) and
>    a licensing flag on Piper. See [TTS](#tts-pluggable-piper--kokoro).
> 7. **Writable workspaces** (rev 2.1): the read-only repo mount is replaced by a
>    `workspace` block with `snapshot` (default), `rw` and `ro` modes, persistent build
>    caches, artifact export and per-spec network, so demos can run builds that write
>    into the repo. See [Workspace & build outputs](#workspace--build-outputs).
> 8. **UX & flexibility** (rev 2.1): draft previews, subtitles, pronunciation lexicon,
>    deterministic prompt/env, hooks, spec reuse, plugins, and more. See
>    [UX & flexibility](#ux--flexibility-considerations).
> 9. **Sandbox permissions in the spec** (rev 2.2): network (`none`/`full`/`allowlist`
>    of host:port, for licence servers and remote caches), env passthrough and extra
>    mounts, with a consent prompt. See [Sandbox permissions](#sandbox-permissions).
> 10. **Layered pronunciation lexicon** (rev 2.2): built-in, user, project, spec.
>    See [Pronunciation lexicon](#pronunciation-lexicon).
> 11. **Tooling aligned with repo-env** (rev 2.2), plus the decisions confirmed so far.
>    See [Decisions](#decisions-confirmed).

---

## Goals

- Docs first (since 0.5): a Markdown doc is the recommended source, so one text is
  read on the page and watched as a video, and recording it runs every command in it.
  YAML scenes cover intros, transitions and demos without a doc.
- One command turns a `.narratty.yaml` into a narrated `.mp4`.
- Voiceover-synchronized: every narration clip starts exactly when its scene starts
  on screen, and a scene never ends before its narration does.
- Pluggable TTS with two supported local providers: Piper and Kokoro.
- Reproducible: pinned toolchain, hash-based audio cache, deterministic tapes.
- Runs **sandboxed** (container, spec declares tools and paths) **or natively**
  (after `uv tool install narratty`), with the same CLI and the same spec.
- First-class CLI ergonomics: rich errors with YAML line numbers, shell completion,
  JSON Schema for editor autocompletion of specs.

## Non-goals

- No browser/GUI automation (that is demo-machine / Track A).
- No authoring of the combined multi-engine file (that is the `videogen` CLI).
- No cloud TTS.
- No native Windows support in v1 (Windows users run sandboxed mode or WSL).

---

## Run modes: native and sandboxed

One Python package, one CLI. The mode only decides *where* the pipeline runs.

| | **native** | **sandboxed** (`docker` / `podman`) |
|---|---|---|
| Install | `uv tool install narratty` (or `pipx install narratty`); `narratty[kokoro]` for Kokoro | Same CLI on the host, plus Docker or Podman |
| Where commands run | Your shell, your user, your filesystem | Inside `narratty-base`, non-root, no network |
| Tools (`vhs`, `ffmpeg`, `ttyd`, `requires.tools`) | Must be on `PATH`; `doctor` checks and prints install hints | Baked into the image or the generated requirements layer |
| `workspace` | Same modes; snapshot is a scratch clone on the host | Same modes; the chosen dir is bind-mounted at `/work` |
| Reproducibility | Best effort; `doctor` warns on version drift from pinned versions | Pinned by image digest |
| Use for | Fast authoring loop, trusted specs, machines without Docker | CI, reference renders, specs you did not write |

### Selecting the mode

```
narratty build demo.narratty.yaml --runtime native|docker|podman|auto
```

Precedence: CLI flag > `NARRATTY_RUNTIME` env > user config
(`~/.config/narratty/config.toml`) > default `auto`.

`auto` resolves to: **native** when already inside the container
(`NARRATTY_IN_CONTAINER=1`), otherwise **docker**, then **podman** if either is
available, otherwise **native** with a one-line warning that the run is not
sandboxed. The resolved mode is always printed on the first line of output.

### How sandboxed mode works

The host CLI acts as a thin launcher:

1. Parse and validate the spec on the host (fast failure, good errors, no container
   start for typos).
2. Resolve the image: `narratty-base:<cli-version>@<digest>`, or the hash-tagged
   requirements layer when `requires.tools` exceeds the base (built with network,
   then run without).
3. Run one container, re-invoking the same subcommand inside it with
   `--runtime native`:

```bash
docker run --rm \
  --user "$(id -u):$(id -g)" \
  --read-only --tmpfs /tmp --tmpfs /home/narratty \
  --cap-drop ALL --security-opt no-new-privileges \
  --network none \
  -e NARRATTY_IN_CONTAINER=1 \
  -v "$WORKSPACE_DIR:/work:rw" \
  -v "$PWD/out:/out:rw" \
  -v "$CACHE_DIR:/cache:rw" \
  -v narratty-cache-bazel:/home/narratty/.cache/bazel \
  -w /work \
  narratty-base:0.1.0@sha256:... \
  build /work/demo.narratty.yaml -o /out/demo.mp4 --runtime native
```

- `$WORKSPACE_DIR` is the snapshot dir (default), the repo itself (`rw`), or the repo
  with `:ro`. `--network` follows `sandbox.network` (see
  [Sandbox permissions](#sandbox-permissions)). One named volume per entry in
  `workspace.caches`.
- The audio cache is a host directory (`platformdirs` user cache dir) mounted into
  the container, so native and sandboxed runs share cache hits.
- VHS drives headless Chromium; under `--cap-drop ALL` it needs its own sandbox
  disabled (`VHS_NO_SANDBOX=true`). The container is the sandbox.
- Podman runs rootless with the same flags (`--userns keep-id` instead of `--user`).
- The CLI version and the image tag are released together, so a given `narratty`
  always runs the image it was tested with.

### Safety note for native mode

A spec's `type_command` actions are real commands executed in a real shell as your
user. Native mode is for specs you trust. `narratty build` in native mode prints the
list of commands on first run of a spec and `--yes` / `NARRATTY_ASSUME_YES` skips the
prompt (CI). Sandboxed mode needs no prompt.

---

## Workspace & build outputs

Many demos run a build (`bazel build //...`, `cmake --build`, `npm run build`) that
writes into the repo: `bazel-*` symlinks, `build/`, `node_modules/`, lockfile
updates. A read-only repo mount breaks those demos, and a plain read-write mount has
two problems: it dirties your real checkout, and the second render starts from a
different state than the first (the build is already done, output looks different).

So the workspace gets an explicit mode:

| `workspace.mode` | What `/work` is | Use for |
|---|---|---|
| **`snapshot`** (default) | A disposable copy of the repo, writable, deleted after the render | Anything that builds or edits files; every render starts from the same clean state |
| `rw` | The real repo, bind-mounted read-write | When the demo must leave results behind, or the repo is too big to copy |
| `ro` | The real repo, read-only | Pure tours (`ls`, `cat`, `git log`); fastest, safest |

**How `snapshot` works** (identical in native and sandboxed mode):
1. `git clone --local --no-checkout` into a scratch dir under the narratty cache
   (objects are hard-linked, so it is fast even for big repos), then check out `HEAD`.
2. With `include_uncommitted: true` (default), copy modified and untracked,
   non-ignored files on top (`git ls-files -m -o --exclude-standard`), so you can
   demo work in progress without committing.
3. Non-git directories fall back to a copy honouring `.gitignore`/`.narrattyignore`.
4. Mount or `cd` into it, render, copy `artifacts` to `out/`, delete the snapshot
   (`--keep-workspace` keeps it for debugging and prints its path).

**Build caches.** Demo builds should be quick on screen. `workspace.caches` maps a
name to a path inside the session (e.g. `~/.cache/bazel`, `~/.npm`, `~/.m2`). In
sandboxed mode each becomes a named Docker volume `narratty-cache-<name>`; in native
mode the real cache dirs are used. Combine with a `hidden` warm-up scene or a
`before` hook (see UX below) so the recorded build shows a fast incremental run.

**Ownership.** Containers run with the caller's UID/GID (`--user` on Docker,
`--userns keep-id` on Podman), so anything written to an `rw` workspace or `out/` is
owned by you, not root.

**Network, secrets, extra mounts.** Declared in the spec's `sandbox` block, next to
`workspace`; see [Sandbox permissions](#sandbox-permissions).

**Guard rails.** `rw` mode requires a clean git tree unless `--allow-dirty` is passed,
and prints which paths the render changed afterwards (`git status --short`), so a demo
never silently mixes with your own edits.

---

## Sandbox permissions

Some demos need to reach the outside: a licence server for a commercial tool, a
Bazel/ccache remote cache, a package registry. Like `workspace.mode`, this is declared
in the spec, because the spec author knows what the demo needs.

```yaml
sandbox:
  network: none | allowlist | full   # default: none
  allow_hosts: [host:port, ...]      # only for allowlist
  env_passthrough: [NAME, ...]       # copied from your shell; values never live in the spec
  env: { NAME: value }               # fixed, non-secret values
  extra_mounts: [{ host, container, mode }]   # e.g. ~/.netrc, a licence file
  ssh_agent: false                   # forward SSH_AUTH_SOCK (e.g. git over ssh)
  docker: false                      # mount the engine socket (Docker outside of Docker)
```

**How `allowlist` works.** The container sits on an internal Docker network with no
route out. A small forwarder sidecar (part of narratty, same image) listens on each
allowed `host:port` and passes TCP through to the real host; `--add-host` maps each
name to the sidecar. Because it forwards plain TCP, it works for raw protocols
(FlexLM-style licence servers) and for TLS (remote caches, SNI and certificates
intact), and no proxy settings are needed inside the demo. Anything not listed fails
to resolve or connect.

**Who decides.** The spec declares what it needs; you stay in control:
- **Consent**: the first run of a spec that asks for more than `network: none`, any
  `env_passthrough`, `extra_mounts`, `ssh_agent` or `docker` shows a short summary and asks
  (questionary prompt). The approval is remembered per spec path and a hash of its
  `sandbox` block, so a changed spec asks again. `--yes` for CI.
- **Overrides**: `--network none|allowlist|full` and `--allow-host` on the command
  line; a user policy in `~/.config/narratty/config.toml` can cap what any spec may
  get (e.g. `max_network = "allowlist"`, `allow_env = ["LM_LICENSE_FILE"]`). A spec
  that needs more than the cap fails with a clear message rather than running
  half-broken.
- **Native mode** cannot enforce any of this. narratty says so once and runs with your
  normal environment and network.
- `manifest.json` records the effective permissions of every render, and `doctor`
  warns that network-dependent renders are less reproducible.

Milestones: `none`, `full`, env passthrough and extra mounts in v1; `allowlist` right
after (it needs the sidecar).

---

## Tech stack

Target **Python ≥ 3.12**. Heavy dependencies are lazy-imported so `--help` and
completion stay fast.

| Concern | Choice | Why |
|---|---|---|
| Project/env/lock | **uv** (`uv.lock`, `uv tool install`) | Same as repo-env |
| Build backend / version | **hatchling** + **hatch-vcs** | Version from git tags, same as repo-env |
| Task runner | **nox** (uv backend) | Same session layout as repo-env (`lint`, `check_types`, `tests`, `integration`) |
| Prompts | **questionary** | Consent prompts; same as repo-env |
| CLI | **Typer** (Click underneath) | Type-hint CLI, Rich help, built-in shell completion |
| Terminal output | **Rich** | Progress per stage, tables for `voices`/`doctor`, pretty errors |
| Spec models | **Pydantic v2** | Validation, discriminated unions for actions, JSON Schema export |
| Config/env | **pydantic-settings** | `NARRATTY_*` env + TOML user config, same models |
| YAML | **ruamel.yaml** (safe loader) | Keeps line/column so validation errors point at the YAML line |
| Paths | **platformdirs** | Correct cache/config dirs on Linux and macOS |
| Downloads (voices/models) | **httpx** + sha256 verification | Pinned model files, resumable, no network in container |
| Audio | `ffprobe`/`ffmpeg` subprocess; **soundfile** for WAV I/O in Kokoro | No heavyweight audio stack |
| Piper | **piper-tts** (Python package, provides `piper`) | Same package in native and container; no separate binary download |
| Kokoro | **kokoro-onnx** + onnxruntime (optional extra `narratty[kokoro]`) | ONNX, no PyTorch; ~300 MB model instead of multi-GB torch |
| Lint/format | **ruff** | Single fast tool |
| Types | **mypy** (strict on `src/`) | Same as repo-env |
| Docs | **mkdocs-material** + mkdocstrings, versioned with mike | Same as repo-env |
| Commits/releases | **commitizen**, CHANGELOG, release workflow | Same as repo-env |
| Tests | **pytest**, **syrupy** (snapshot tapes), **hypothesis** (timeline math) | Golden tapes as snapshots |
| Hooks/CI | **pre-commit** (ruff, mypy, codespell), GitHub Actions with a uv cache | |
| Code quality | vulture, fawltydeps | Same as repo-env |
| Container | Multi-stage Dockerfile, `uv sync --frozen` in the image | Same lockfile as native |

`pyproject.toml` sketch:

```toml
[project]
name = "narratty"
dynamic = ["version"]
license = { text = "MIT" }
requires-python = ">=3.12"
dependencies = [
  "typer>=0.12", "rich>=13", "questionary>=2.0", "pydantic>=2.7",
  "pydantic-settings>=2.3", "ruamel.yaml>=0.18", "platformdirs>=4", "httpx>=0.27",
  "piper-tts>=1.3",
]

[project.scripts]
narratty = "narratty.cli:app"

[build-system]
requires = ["hatchling", "hatch-vcs"]
build-backend = "hatchling.build"

[project.optional-dependencies]      # grouped like repo-env
kokoro = ["kokoro-onnx>=0.4", "soundfile>=0.12"]
test = ["pytest", "pytest-cov", "pytest-xdist", "syrupy", "hypothesis"]
lint = ["ruff"]
type-check = ["mypy"]
docs = ["mkdocs-material", "mkdocstrings[python]", "mike"]
dev = ["nox", "commitizen", "narratty[test,lint,type-check,docs,kokoro]"]
```

---

## Shell completion

Typer provides completion for **bash, zsh, fish and PowerShell**:

```bash
narratty --install-completion        # detects the current shell and installs it
narratty --show-completion zsh       # print the script (for dotfiles / packaging)
```

Dynamic completers (`autocompletion=` callbacks) on top of the built-in ones:

| Argument / option | Completes |
|---|---|
| `<spec>` | `*.narratty.yaml` / `*.narratty.yml` in the current tree |
| `--provider` | `piper`, `kokoro` (Kokoro only if the extra is installed) |
| `--voice` | voice ids for the provider in the spec or `--provider` (from the curated catalog, no model loading) |
| `--scene` / `--from-scene` | scene ids read from the spec on the command line |
| `--runtime` | `auto`, `native`, `docker`, `podman` |
| `--theme` | VHS theme names (static list shipped with the package) |

Rules that keep completion usable:
- Completers never import onnxruntime, piper or kokoro and never start a container;
  they read static catalogs and the spec file only. Target < 150 ms.
- In sandboxed mode completion still runs on the host CLI, so it works identically.
- A test runs each completer through Click's completion test harness.

---

## Project layout

```
narratty/
├── pyproject.toml            # package + entry point (narratty = narratty.cli:app)
├── uv.lock
├── README.md                 # this plan, later the user guide
├── Dockerfile                # narratty-base (VHS + ttyd + ffmpeg + Piper + CLIs)
├── Dockerfile.kokoro         # FROM narratty-base, adds kokoro-onnx + model
├── src/narratty/
│   ├── __init__.py
│   ├── cli.py                # Typer app: commands + completers
│   ├── settings.py           # pydantic-settings: env, config file, defaults
│   ├── model.py              # Pydantic models for .narratty.yaml
│   ├── parser.py             # ruamel load → model; errors with line/col
│   ├── schema.py             # JSON Schema export
│   ├── timeline.py           # scene start/end times from actions + audio
│   ├── tape.py               # timeline → byte-stable VHS .tape
│   ├── render.py             # run VHS → silent video
│   ├── mux.py                # place clips on the timeline, mux onto video
│   ├── workspace.py          # snapshot/rw/ro prep, caches, artifact export, cleanup
│   ├── runtime/
│   │   ├── base.py           # Runtime protocol: run(cmd, spec, settings)
│   │   ├── native.py         # subprocess on the host
│   │   └── container.py      # docker/podman launcher, mounts, image resolve
│   ├── tts/
│   │   ├── base.py           # TtsProvider protocol + registry
│   │   ├── normalize.py      # shared text normalization
│   │   ├── catalog.py        # curated voices: id, url, sha256, license
│   │   ├── piper.py
│   │   └── kokoro.py
│   ├── cache.py              # content-addressed audio cache
│   ├── media.py              # ffprobe helpers (durations, stream checks)
│   ├── doctor.py             # preflight per runtime
│   └── data/
│       ├── voices.toml       # curated catalog
│       └── themes.txt        # VHS theme names for completion
└── tests/
    ├── unit/                 # parser, timeline, tape snapshots, cache keys
    ├── contract/             # each TtsProvider against the protocol
    ├── cli/                  # CliRunner + completion tests
    └── integration/          # end-to-end build (marked, runs in container CI)
```

---

## The `.narratty.yaml` spec

```yaml
# yaml-language-server: $schema=https://raw.githubusercontent.com/ditschi/narratty/main/schema/v1.json
version: 1
meta:
  title: "Repository layout tour"
tts:
  provider: piper                 # piper | kokoro
  voice: en_US-lessac-medium      # provider-specific voice id
  # piper:  { length_scale: 1.0 }
  # kokoro: { speed: 1.0 }
timing:
  narration_buffer_ms: 500        # silence after each narration (matches demo-machine)
  lead_in_ms: 300                 # before the first scene
  tail_ms: 1000                   # after the last scene
terminal:
  width: 1200
  height: 700
  theme: "Dracula"
  font_size: 22
  typing_speed_ms: 40             # overridable per scene
  shell: bash
requires:                         # drives the container; checked by doctor in native mode
  tools: [bat, eza, yazi, bazelisk]
workspace:                        # see "Workspace & build outputs"
  source: .                       # repo to demo, relative to the spec file
  mode: snapshot                  # snapshot (default) | rw | ro
  include_uncommitted: true       # snapshot: carry over modified + untracked files
  caches:                         # persistent across renders, never part of the repo
    bazel: ~/.cache/bazel
  artifacts:                      # copied to out/ after the render
    - bazel-bin/app/app
sandbox:                          # what the demo may reach; see "Sandbox permissions"
  network: allowlist              # none (default) | allowlist | full
  allow_hosts:
    - license.example.com:27000   # e.g. a licence server (raw TCP)
    - cache.example.com:443       # e.g. a Bazel remote cache
  env_passthrough: [LM_LICENSE_FILE, BAZEL_REMOTE_CACHE_TOKEN]   # names only
  env:
    TERM: xterm-256color
  extra_mounts:
    - { host: ~/.netrc, container: ~/.netrc, mode: ro }

scenes:
  - id: setup
    hidden: true                  # runs but is not recorded (VHS Hide/Show)
    actions:
      - run: "cd /work && clear"

  - id: intro
    narration: >
      This is a quick tour of the repository layout.
    actions:
      - run: "eza --tree --level=1 ."
      - wait: { screen: '\$ $', timeout_ms: 5000 }   # wait for the prompt to return

  - id: wrap
    narration: >
      That is the high level map.
```

Changes vs. draft: top-level `version`, a `timing` block, `hidden` scenes, `wait`
action, `shell`, and a schema comment so editors autocomplete and validate specs
(`narratty schema > narratty.schema.json`).

### Actions (v1)

Modelled as a Pydantic discriminated union; unknown keys are errors.

| Action | Meaning | VHS emission |
|---|---|---|
| `run: "…"` | type a command, press Enter, pause `timing.run_hold_ms` | `Type "…"`, `Enter`, `Sleep` |
| `type_command: "…"` | type text at the scene's typing speed | `Type "…"` |
| `enter` | press Enter (legacy; write `key: Enter`) | `Enter` |
| `ctrl_sequence: "C-c"` | control chord | `Ctrl+C` |
| `hold: auto \| <ms>` | pause; `auto` = fill to the end of the narration | `Sleep <n>ms` |
| `wait: <regex>` or `wait: { screen: <regex>, timeout_ms }` | block until the regex matches the last line | `Wait+Screen@<t> /<regex>/` |
| `key: "<VHS key>"` | VHS key, case-insensitive, optional repeat count | `<key>` |

`narration` is scene-level (one voiceover per scene).

---

## Pipeline

```mermaid
flowchart LR
  S[.narratty.yaml] --> P[parser]
  P --> T[tts provider<br/>piper or kokoro]
  T <--> C[(audio cache)]
  T --> D[ffprobe durations]
  D --> L[timeline]
  P --> L
  L --> G[tape generator]
  G --> R[VHS render<br/>silent mp4]
  L --> M[mux: place clips<br/>at scene starts]
  T --> M
  R --> M
  M --> V[verify durations]
  V --> OUT[final .mp4]
```

1. **parse**: load and validate into typed models (host side, always).
2. **tts**: one clip per narrated scene; cache hit skips synthesis. Scenes are
   synthesized in parallel (thread pool, `--jobs`).
3. **durations**: `ffprobe` each clip for exact seconds.
4. **timeline**: compute each scene's start and length (below).
5. **tape**: emit the byte-stable `.tape`.
6. **render**: `vhs scene.tape` → silent `video.mp4`.
7. **mux**: build the narration track by placing each clip at its scene's recorded
   start (see [Sync model](#sync-model)), then mux onto the video.
8. **verify**: ffprobe the result; fail if a narration runs past its scene's
   recorded end by more than `--max-drift` of its length (without markers: if the
   total length differs from the timeline by more than `--max-drift`).

---

## Sync model

The draft emitted `actions` then `Sleep <audio>` per scene, but concatenated audio
back to back. Each scene's video was therefore `typing + audio` long while its audio
was only `audio` long, so narration drifted earlier with every scene.

Rev 2 makes the timeline explicit:

- Narration starts **when the scene starts**, so the voice talks while the command is
  typed (natural screencast feel). Option `narration_start: after_actions` per scene
  for the draft's behaviour.
- `action_ms` = deterministic time of the scene's actions: characters × typing
  speed, plus fixed key costs, plus literal `hold` values. `wait` counts its expected
  time as 0 and relies on the fill below.
- `scene_ms = max(action_ms, audio_ms + narration_buffer_ms)`; the tape appends
  `Sleep (scene_ms - action_ms)` after the actions. `hold: auto` is where that fill
  goes if it appears mid-scene.
- Scenes without narration use their literal timing. `hidden` scenes contribute 0 ms.
- The plan puts clip *n* at `lead_in_ms + Σ scene_ms[0..n-1]`; the mux puts it at
  its scene's *recorded* start (below), so an error in one scene never accumulates
  into later scenes' audio.

### Per-scene alignment (0.7)

Rev 2 placed clips at planned times and stretched the whole track linearly to the
measured video length. Real time differs per scene (a slow command, a long `wait`,
VHS dropping frames under load), so `hold: auto` and `after_actions` drifted by 1–3 s
and one slow scene shifted all later narration (found in the dual-use study).

- **Markers.** Every MP4 build takes a VHS `Screenshot` at each visible scene start,
  at each cue (overlays, browser views, slides, the end) and, for `after_actions`
  scenes, at a `narration:<scene>` cue where the actions ended. VHS logs each command
  as it runs it; `render/timelapse.py` turns the log times into video positions.
  `narratty render` (silent only) skips them.
- **Mapping.** `sync.narration_starts` puts each clip at its scene's recorded start
  plus its planned offset, at its narration cue for `after_actions`, or at the
  timelapse offset. Subtitles use the placed clips; overlays and views use their cue
  positions (`overlays.schedule`, `browser.schedule`). Without markers,
  `sync.linear_starts` stretches the plan as before. The cast build uses the same
  mapping with its recorder's marks.
- **Drift.** A longer scene only adds silence, so `verify` no longer compares total
  lengths when markers exist. `sync.overruns` finds narrations that end after their
  scene (the next scene's start, or the end cue), including clips the track pushed
  back; one longer than `--max-drift` × its length fails with exit 6, naming the
  scene and the cause (recorded shorter than planned / started late after the
  previous narration). Smaller ones are warnings.
- **Dropped frames.** VHS captures on a ticker and writes frames at a fixed rate, so
  missed ticks make the video shorter than the logged recording time. Right after
  recording, `sync.retime_factor` compares the two; above 3% and 500 ms the recording
  is stretched back with `setpts` + `fps` (frames repeat) and a warning is logged.
  Positions inside the video still assume the drops were spread evenly; matching
  marker screenshots to frames would remove that assumption.
- **Measured commands.** `narratty check` records how long each `run` ran (the cast
  recorder polls the pty's foreground process group from Enter until the shell has
  it back) in `<cache>/command-durations.json`, keyed by title, shell, layout, scene
  and command (`durations.py`). `build_timeline` turns a measurement longer than
  `run_hold_ms` into that `run`'s pause (`SceneTiming.run_holds`, plus 300 ms), so
  `plan`, `tape` and `build` give slow commands their time. Opt out with
  `timing.measured_durations: false`.

---

## TTS: pluggable Piper + Kokoro

```python
# tts/base.py
class TtsProvider(Protocol):
    name: ClassVar[str]
    model_version: str

    def synthesize(self, text: str, voice: str, out: Path, opts: ProviderOpts) -> Path: ...
    def list_voices(self) -> list[VoiceInfo]: ...
    def check(self) -> list[DoctorFinding]: ...  # used by doctor
```

| Provider | How | Voice ids | Notes |
|---|---|---|---|
| Piper | `piper-tts` package (`piper` CLI / Python API), text on stdin | `en_US-lessac-medium` | CPU, tiny models, fast; default and CI provider |
| Kokoro | `kokoro-onnx` + onnxruntime → 24 kHz WAV | `af_heart`, `am_adam` | 82M model, better prosody; optional extra and separate image |

- **Selection**: `tts.provider` + `tts.voice`; validation checks the voice against the
  catalog (see answers below).
- **Cache key**: `sha256(provider, voice, normalized_text, model_version, sorted opts)`.
  Content-addressed under the user cache dir; `narratty cache prune --older-than 30d`.
- **Normalization**: shared by both providers (whitespace, numbers, punctuation) so
  keys and prosody stay consistent.
- **Parity with demo-machine**: same provider + voice + normalization gives identical
  audio on both tracks. Share `normalize.py` and `voices.toml` with demo-machine if
  possible.
- **Failure handling**: missing package, model or voice fails in `doctor`/`validate`,
  never mid-render.
- **Licensing flag**: Piper development moved to OHF-Voice/piper1-gpl and current
  `piper-tts` releases are **GPL-3.0**; both Piper and Kokoro rely on espeak-ng (GPL)
  for phonemization. Individual voices have their own licences (recorded per voice in
  `voices.toml`). Calling Piper as a subprocess instead of importing it keeps
  narratty's own licence independent (e.g. MIT or Apache-2.0); importing it as a
  library would pull narratty towards GPL-3.0.

---

## VHS tape generation

- Header from `terminal`: `Output`, `Set Width/Height/FontSize/Theme/Shell/TypingSpeed`.
- Per scene: a `# scene: <id>` comment, then `Type`/`Enter`/`Ctrl+…`/`Wait`/`Sleep`.
- `hidden` scenes are wrapped in `Hide` … `Show`.
- Durations are emitted in integer milliseconds; ordering is deterministic, so the
  tape is byte-stable for a given spec and audio set (snapshot-tested).
- `narratty tape <spec>` prints the tape without rendering, for debugging.

## Asciicast output

`build --format cast` records without VHS. `render/script.py` turns spec and timeline
into steps (`Type`, `Press`, `Sleep`, `WaitScreen`, `Hide`, …); `render/tape.py`
prints them as a tape, `render/cast.py` plays them in a pseudo-terminal and writes
asciicast v2 events. Its clock stops while hidden, so hidden output lands at the
moment recording resumes. Visible scenes become markers; their recorded starts
place the clips. `render/player.py` writes the page (asciinema-player with
`audioUrl`, cast and MP3 embedded).

---

## Packaging & container

### Images

- **`narratty-base`**: pinned `debian:stable-slim` digest, Python 3.12, the
  `narratty` package installed with `uv sync --frozen`, `vhs` + `ttyd` + `ffmpeg`
  (pinned), Chromium for VHS, fontconfig + one monospace Nerd Font, Piper with one
  default voice, and the curated CLIs (`bat`, `eza`, `yazi`, `fd`, `ripgrep`, `git`,
  `jq`). Non-root user `narratty`. `ENTRYPOINT ["narratty"]`.
- **`narratty-base:<ver>-kokoro`**: `FROM narratty-base`, adds `kokoro-onnx`,
  onnxruntime and the pinned Kokoro model. Pulled only when `tts.provider: kokoro`.
- Both published to GHCR with the CLI release.

### Long-tail tools

If `requires.tools` names something outside the base, the launcher generates a thin
`FROM narratty-base` Dockerfile that installs only those tools with a pinned
installer (`mise` by default, version-pinned apt as fallback) and tags it
`narratty-req:<sha256(requires + base digest)>`. Cached locally, rebuilt only when the
requirements or the base change. Network is enabled only for that build.

In native mode the same list is only checked (`doctor` reports what is missing and how
to install it).

### Paths, mounts, sandboxing

- The workspace (see [Workspace & build outputs](#workspace--build-outputs)) is bind
  mounted at `/work`, the output dir at `/out`; repo data is never baked into an image.
- Non-root, read-only rootfs with tmpfs for `/tmp` and `$HOME`, `--cap-drop ALL`,
  `no-new-privileges`, `--network none`.
- `videogen` calls `narratty build` and gets the same runtime selection for free.

---

## CLI surface

Global options: `--runtime`, `--image`, `--cache-dir`, `--jobs`, `-v/-q`, `--json`
(machine-readable output for `videogen`), `--yes`, `--install-completion`,
`--show-completion`, `--version`.

| Command | Does |
|---|---|
| `narratty init [path]` | Scaffold a commented `.narratty.yaml` with the schema line |
| `narratty validate <spec>` | Parse + schema-validate; check voice, actions, `requires` |
| `narratty schema` | Print the JSON Schema for the spec |
| `narratty voices [--provider]` | List catalog voices, marking which are installed locally |
| `narratty voices pull <id>` | Download and verify a voice/model (native mode) |
| `narratty plan <spec>` | Print the timeline and total length without rendering (estimates if audio is not cached) |
| `narratty tts <spec>` | Synthesize or cache-hit all clips; print durations and the timeline |
| `narratty tape <spec>` | Print the generated `.tape` |
| `narratty render <spec>` | TTS + tape + VHS → silent video |
| `narratty build <spec> -o out.mp4` | Full pipeline + verify; `--scene`, `--draft`, `--workspace-mode`, `--keep-workspace`, `--network`, `--var k=v` |
| `narratty doctor [<spec>]` | Preflight for the chosen runtime: tools and versions, voices, mounts, container runtime, image availability |
| `narratty cache {info,prune}` | Inspect or prune the audio cache, snapshots and build-cache volumes |

Exit codes: 0 ok, 1 unexpected error, 2 usage error, 3 validation error, 4 missing
dependency (doctor), 5 render/mux failure, 6 sync verification failure, 7 a recorded
command exited contrary to its `expect_exit`.

---

## Determinism & caching

- Content-addressed audio cache (key above), shared between native and sandboxed runs.
- Byte-stable `.tape` for a given spec + audio set.
- Pinned: base image digest, Python lockfile, Piper and Kokoro model files (sha256 in
  `voices.toml`), VHS, ttyd, ffmpeg, font.
- `build --check`: rebuild and compare sampled frames (one per scene, at scene
  midpoint) against a golden set, like demo-machine's golden frames. Only meaningful in
  sandboxed mode.

---

## Testing

- **Unit**: parser errors with line numbers; action union; timeline math (hypothesis:
  clip *n* always starts at the sum of previous scene lengths, no scene shorter than
  its narration); tape snapshots (syrupy); cache key stability; settings precedence;
  runtime `auto` resolution; container command construction (snapshot of the
  `docker run` argv).
- **CLI**: `CliRunner` for every command; completion callbacks return expected values
  and do not import heavy modules.
- **Provider contract**: Piper and Kokoro satisfy `TtsProvider` and produce a readable,
  non-empty WAV for a fixture line (Kokoro tests skipped when the extra is missing).
- **Integration**: 3-scene fixture (one hidden) → `build` in the container → assert
  video + audio streams and duration ≈ timeline total; run once natively on a
  Linux CI runner with tools installed to keep native mode honest.
- CI runs without network; models are baked into the images, and native CI caches them.

---

## UX & flexibility considerations

Grouped by where they help. Items marked **v1** are worth building in the first
release; the rest are cheap to add later if the design leaves room now.

### Fast authoring loop
- **v1 `--draft`**: half resolution, low fps, audio from a length estimate
  (words ÷ speaking rate) instead of TTS. Lets you iterate on actions in seconds.
- **v1 `--scene intro --scene wrap`** and `--from-scene`: render a subset. The shell
  state still needs earlier scenes, so skipped scenes run `hidden`, not dropped.
- **v1 `narratty plan <spec>`**: prints the timeline table (scene, narration length,
  action length, total) and the total video length before anything renders.
- `narratty preview`: play the result (or open the draft) when done.

### Output quality and accessibility
- **v1 subtitles**: the timeline already knows each narration's start and length, so
  emit `.srt`/`.vtt` for free; `--burn-subtitles` to hard-code them.
- **v1 chapters**: scene ids/titles as MP4 chapter markers.
- **v1 pronunciation lexicon**: layered built-in, user, project and spec lists; see
  [Pronunciation lexicon](#pronunciation-lexicon). Technical words are where TTS
  sounds worst.
- More formats: `-o demo.webm`, `-o demo.gif` (GIF without audio, for READMEs).
- Per-scene voice/speed overrides, for a two-speaker dialogue or emphasis.
- Background music track with automatic ducking under narration.

### Pronunciation lexicon

Implemented without `ipa` and `--no-user-config`; the user guide's Pronunciation section
describes the shipped behaviour.

A mix of all levels, merged in this order (later wins):

| Level | Where | Holds |
|---|---|---|
| 1. Built-in | shipped with narratty, versioned | Common tech terms: `kubectl`, `nginx`, `sudo`, `YAML`, `CLI`, `GUI`… |
| 2. User | `~/.config/narratty/lexicon.toml` | Your personal preferences |
| 3. Project | `narratty.lexicon.toml` next to the spec or up to the repo root, or pulled in via `extends` | Terms of the subject being demoed, shared by a series of videos |
| 4. Spec | `tts.lexicon:` in `.narratty.yaml` | One-offs for this video |

```toml
# narratty.lexicon.toml
Bazel   = "Bay-zel"
kubectl = "cube control"
[nginx]
say = "engine x"                  # respelling, works with every provider
ipa = "ˈɛndʒɪn ˈɛks"              # used where the provider accepts phonemes
```

- Matching is whole-word; case-sensitive for entries with capitals, so `Bazel` and
  a variable called `bazel` can differ.
- **Reproducibility**: only the entries that actually change a narration go into that
  clip's cache key and into `manifest.json`, so a user entry can't silently change
  someone else's render; `--no-user-config` ignores level 2 (default in CI).
- **Sandboxed mode**: the host CLI resolves all levels and hands the container a fully
  merged spec, so user and project files never need mounting.
- `narratty lexicon show <spec>` prints the merged list with each entry's source;
  `narratty lexicon check <spec>` lists likely problem words in the narration
  (all-caps, camelCase, words with digits or dots) that no level covers.

### Predictable terminal content
- **v1 deterministic session**: clean `HOME`, fixed `PS1` (configurable, e.g.
  `prompt: "$ "` or a starship config), fixed `TZ`/`LANG`, fixed hostname/user in the
  container, `sandbox.env` for everything else. Stops real usernames, paths and
  timestamps from leaking into videos and golden frames.
- **v1 fail on command errors**: the prompt embeds an invisible exit-code marker;
  a `wait` or scene end that sees a non-zero exit fails the render with the scene id
  (opt out per action with `allow_fail: true`). Otherwise a broken demo is only
  noticed when someone watches the video.
- Redaction: `redact: ["ghp_[A-Za-z0-9]+", "$HOME"]` masks patterns in typed text.

### Flexible specs
- **v1 hooks**: `before`/`after` shell commands that run in the same workspace but are
  not recorded and do not open a VHS session (warm caches, seed files, fetch deps).
  `hidden` scenes stay for things that must happen in the recorded shell (`cd`, `export`).
- **v1 variables**: `${VAR}` and `${VAR:-default}` interpolation from `vars:` and the
  environment, so one spec serves several branches/targets (`--var target=//app:all`).
- `extends: ../common.narratty.yaml` to share terminal, TTS and lexicon settings
  across a series of videos; project-level `narratty.toml` for defaults.
- Scene snippets/includes for recurring sequences (e.g. "build and run").
- `narratty import demo.tape`: turn an existing VHS tape into a spec skeleton.

### Extensibility
- TTS providers and actions registered through Python entry points
  (`narratty.tts`, `narratty.actions`), so a team can add a provider without forking.
  Piper and Kokoro themselves are registered that way.
- Stable `--json` output and a `manifest.json` next to every render (spec hash, tool
  and model versions, image digest, per-scene timing, artifact list), which `videogen`
  and CI can consume.

### Output layout
```
out/<spec-name>/
├── <spec-name>.mp4
├── <spec-name>.srt / .vtt
├── manifest.json
├── artifacts/            # workspace.artifacts
└── debug/                # --keep-intermediates: tape, silent video, audio clips
```

### Behaviour people notice
- Ctrl+C stops the container, removes the snapshot and leaves no half-written `.mp4`
  (write to a temp name, rename on success).
- Every error names the scene id and the YAML line; unknown keys get "did you mean".
- A progress line per stage with timings; `-q` for CI, `-v` shows the exact
  `docker run` / `vhs` / `ffmpeg` commands so users can reproduce by hand.

---

## Markdown input

Agreed on 2026-11-11, implemented for 0.5 (`src/narratty/spec/markdown/`; the user
guide is `docs/user-guide/markdown.md`). A Markdown doc can be the source of a video, so one file is
both read and watched. Plain docs need no markup.

### Principles
- The YAML spec stays the entry point. A `scenes` item `markdown: <path>` expands into
  ordinary scenes and mixes with hand-written YAML scenes.
- The loader expands it into plain `Scene`s, so timeline, render, cache and exit checks
  are unchanged. Sandboxed runs get the expanded spec, because only the spec file is
  mounted into the container.
- The YAML decides everything at section level and above: which docs, which sections,
  their order, the narration rule and heading overlays. The doc only carries
  paragraph-level comments.
- Several videos from one doc are several YAML files.
- Additive: stays `version: 1`, gets "(since X.Y)" in the spec docs and a regenerated
  `schema/v1.json`.

### The `markdown` entry
```yaml
narration: all                      # default for every markdown entry
scenes:
  - markdown: docs/user-guide/environments.md
    sections: [images, compose]     # nested headings included; omitted = whole doc
    heading_overlays: 3
  - id: outro
    narration: That's all you need to get started.
  - markdown: docs/user-guide/building.md
    narration: none                 # only `say` comments are spoken
    heading_overlays: {levels: 3, breadcrumb: true}
    defaults: {typing_speed_ms: 40, pause_ms: 200}
    overrides:
      install:                      # block id from the fence, see Code blocks
        narration: Install it with uv.
        fast: true
        before: [{overlay: "pipx works too"}]
```
- `sections` match the mkdocs TOC slug, with the title as a fallback. A missing section
  is an error with "did you mean". Duplicate headings are addressed by a list path.
- `narration`: `all` speaks every paragraph, `none` only the `say` comments.
- `tabs` lists preferred tab labels, e.g. `tabs: [macOS]`; in each tab set the first
  listed label that exists is used, otherwise the first tab.
- `id_prefix` replaces the file stem in generated scene ids.
- `defaults` takes scene keys (`typing_speed_ms`, `pause_ms`, `fast`, `timelapse`,
  `narration_start`, `expect_exit`) for every scene of the entry.
- `overrides` is keyed by block id and takes the same scene keys plus `narration` and
  `before` / `after` action lists. This is how one video words or decorates a block
  differently from another. An id that is not in the doc is an error.
- Transitions between docs are normal scenes, e.g. a hidden `run: cd x && clear`
  followed by a scene with an overlay. There is no transition feature.

### How a doc becomes scenes
Pinned down with golden tests (`tests/unit/spec/markdown/`, Markdown fixture →
expanded YAML); every page of this repo's `docs/` must expand to a valid spec.

| Markdown | Result |
|---|---|
| Paragraphs before a code block, same section | Joined into the narration of the scene that runs the block |
| Paragraphs after the last block of a section | Scene without actions; the output stays on screen |
| Block without a paragraph before it | Silent scene |
| `console` block | `$ ` lines run, `> ` continues them; other lines are output |
| `bash` / `sh` block | Commands split by complete shell syntax (heredocs, `if`, `for`); trailing `# …` is not typed |
| Other language with a `title` | A hidden scene writes the file (heredoc), then `cat` shows it, with a `file` overlay |
| Other language without a title | Skipped |
| Inline code, links, emphasis | Read as plain text |
| Tables, images, raw HTML, footnotes | Not spoken |
| List items | Each item read as a sentence; a code block inside an item is a scene like any other |
| Blockquotes | Read like paragraphs |
| GitHub alerts (`> [!NOTE]`) | Read like paragraphs; the `[!NOTE]` marker is dropped |
| Admonitions `!!!` and open `???+` | Body read without the title; code blocks inside run as usual |
| Collapsed `???` and `<details>` | Skipped with everything inside; `say` comments or `overrides` bring parts back |
| Content tabs `=== "…"` | One tab per tab set: the first label listed in the entry's `tabs`, else the first tab |
| `--8<-- "path[:start:end]"` snippets | Inserted, relative to the snippets `base_path` in `mkdocs.yml` (else the repo root), before parsing |

- Every command is followed by `wait: {prompt: true}`, because `run` does not wait for
  the command to finish.
- The parser is markdown-it-py (already installed through Rich). Plain CommonMark reads
  `!!! note` as a paragraph and a `=== "Linux"` tab as a paragraph plus an indented code
  block, so admonitions need the mdit-py-plugins `admon` rule and tabs a small rule of
  our own. The plugin reads `!!! info inline end` as the title `inline end`; we drop
  the `inline` and `end` modifiers ourselves. mdit-py-plugins becomes a dependency (Rich
  only brings markdown-it-py). Other snippet forms (`--8<--` blocks, URLs, sections) are an
  error with a hint.
- Headings with an `attr_list` id (`## Title {#custom}`) are matched by that id; other
  slugs follow `pymdownx.slugs.slugify(case="lower")`, like this repo's TOC.
- Scene ids are `<prefix>-<heading-slug>-<n>`: the prefix defaults to the file stem,
  `n` counts within the section, and non-ASCII headings are transliterated. A block with
  an id uses `<prefix>-<id>`, which survives edits around it.

### Doc comments
```markdown
<!-- narratty: skip -->
<!-- narratty: say
Narration only the video has; it may span lines.
-->
<!-- narratty: overlay {text: compose.yaml, style: file} -->
<!-- narratty: hidden
git init demo && cd demo
-->
```
- `skip` leaves the next paragraph or block out of the video.
- `say` adds narration at its position; `skip` plus `say` replaces a paragraph.
- `overlay` takes the same value as the [overlay action](../user-guide/spec.md#overlays)
  and appears where the comment stands.
- `hidden` runs setup commands in the recorded shell without showing them.
- `browser` opens a link of the next paragraph (the first, `link: N` or `link: "text"`)
  or a given URL in a browser view; the paragraph starts a new scene. Relative doc links
  map to `site_url`.
- HTML comments cannot contain `--`; such text goes into a YAML scene.

### Code blocks
An id and per-block options go in one attribute list after the language:

````markdown
```console {#install narratty="no-run"}
$ uv tool install narratty
```

```yaml {#spec title="demo.narratty.yaml"}
scenes: []
```
````

- `#id` names the block for `overrides` and the scene id; mkdocs also makes it a link
  anchor.
- `narratty="…"` takes space-separated options: `no-run` (typed and left on screen; a
  `run` with `show` runs `:` in its place, since 0.7), `hidden`
  (run, not shown) and `expect-failure`. Leaving a block out entirely is the `skip`
  comment.
- Comments hold what the video adds (narration, overlays, setup); attributes describe
  the block they sit on.

### Placeholders
No substitution feature. Docs write placeholders as environment variables, which
readers can set and copy:

```console
$ narratty build "$SPEC" --var target="$TARGET"
```

- The video types `$SPEC` as written, so values, including secrets, never appear on
  screen.
- The value comes from `sandbox.env`, `sandbox.env_passthrough` (the user sets it on the
  host) or a `hidden` comment with an `export`. A value the doc itself sets, such as
  `export PROJECT=demo` in a block, runs like any other command.
- A command to be run that still contains an `<angle>` placeholder is an error with the
  hint to write it as `$NAME`.

### Verified rendering
Checked on 2026-11-11 with this repo's `markdown_extensions`, GitHub's Markdown API
(`gh api /markdown`, gfm) and markdown-it-py 4.2:

| Fence line | mkdocs | GitHub |
|---|---|---|
| `console narratty="no-run"`, `console no-run`, `console id="x"` | **Broken**: the block renders as inline text in a paragraph | Fine |
| `console title="Install"` | Fine, filename header | Fine |
| `console title="Install" {#x}` | **Broken** | Fine |
| `console {#x title="Install" narratty="no-run"}` | Fine: `id` on the block, `narratty` dropped | Fine, highlighted as `console` |

- HTML comments, including multi-line ones with blank lines, are invisible in mkdocs
  and on GitHub. markdown-it-py returns them as `html_block` tokens with line numbers.
- markdown-it-py keeps the whole info string (`console {#x …}`), so we parse the braces
  ourselves. VS Code's preview is markdown-it too and uses the first word as language.
- Material's copy button copies `$ `, `> ` and output lines of `console` blocks. A short
  `extra_css` rule fixes it, checked in a browser:

    ```css
    .highlight code[data-md-copying] .gp,
    .highlight code[data-md-copying] .go { display: none; }
    ```

### Documentation page
The user-guide page on Markdown input is written as a Markdown-input video source and
shows its own video:

- `docs/user-guide/markdown.md` explains the feature in plain docs prose.
- `examples/markdown/markdown.narratty.yaml` is a `markdown:` entry pointing at that
  page, plus the `overrides` and hidden setup the video needs.
- CI renders it to `docs/assets/examples/markdown.mp4` before each docs deploy
  (`examples/render-ci-videos.sh` in `.github/actions/render-docs-videos`, using the
  `edge` image with the checkout's wheel on top), so it is not committed; the page
  embeds it with `<video>` (raw HTML, so not spoken). PRs that touch docs, examples or
  code render it too and upload it as an artifact.
- The other docs videos are committed: `examples/render-docs.sh` renders them and
  stores `narratty compile --fingerprint` next to each spec, and
  `tests/unit/test_docs_videos.py` fails when a spec changed since.
- The page's blocks must run in the default sandbox; `narratty build` blocks are
  `no-run`.
- The docs switch to `console` only where output helps the reader, and get the copy CSS
  above.

### Overlays
- The `chapter` style changes its default to `keep: false`, `duration_ms: 3s`. The
  changelog names `overlay_styles: {chapter: {keep: true}}` for the old behaviour.
- `heading_overlays: N` shows headings down to level `N`, each level in its own
  built-in style. Users change them through `overlay_styles`.
- `breadcrumb: true` shows levels 2 to `N` as one overlay, `Environments › Compose ›
  Services`, in the built-in style `breadcrumb` (`top-right`, `small`); the `#` heading
  stays a title card. `separator` defaults to ` › ` and `max_length` to 50: middle parts
  become `…` first, then the last part is cut. Every scene in the section repeats the
  overlay and the renderer merges identical overlays at the same position in consecutive
  scenes, so the breadcrumb ends with the entry without `keep`.
- A block with `title="file"` gets an overlay in the new built-in `file` style (`top`,
  `small`); `file_titles: false` turns this off.

| Style | `position` | `size` | `bold` | `duration_ms` |
|---|---|---|---|---|
| `heading-1` | `center` | `large` | yes | `2.5s` |
| `heading-2` | `top-right` | `large` | yes | `3s` |
| `heading-3` | `top-right` | `medium` | no | `3s` |
| `heading-4` and deeper | `top-right` | `small` | no | `2.5s` |

### Tooling
- `narratty plan --sources` lists the derived scenes with the Markdown file and line,
  and why each paragraph is spoken or skipped.
- `narratty compile` writes the expanded YAML, as a way out and for frozen builds.
- Errors name the Markdown file and line; `Issue` gets a file next to its line.

### Not in v1
- Checking command output against the doc (`check_output`, `...` wildcards,
  `normalize`): narratty does not capture output yet. Exit codes are checked.
- Narration rules `lead` and `code`, `skip rest`, configurable admonitions.
- Highlighting the current part of a breadcrumb, and overlays synced to a spoken word.

### narratty in the recorded shell
The default sandbox records in the narratty image, which has `narratty` on `PATH`. Only
the spec is mounted (at `/spec`), so a docs page that runs `narratty plan` or
`narratty compile` on screen first writes its files into `/work` with a `hidden` comment.
`narratty build` blocks stay `no-run`. Project environments record in the project's
image, which has no `narratty`.

---

## Markdown input, round 2

Agreed on 2026-11-12 from the wishes of a user who turns safety docs into videos, and
implemented for 0.6. All of it is additive: the `slide` action and `slides.theme` are
new spec keys, the rest are doc comments; the spec stays `version: 1` and the docs say
"(since 0.6)". The user guide is `docs/user-guide/markdown.md`; this section adds to
[Markdown input](#markdown-input), whose "Tables, images …" rows now have the
exceptions below.

| Wish | Decision |
|---|---|
| Speak a table row by row, highlighted on screen | `table` comment, shown as a [slide](#slides) |
| Pause or split a scene inside a section | `pause` comment; `---` stays a plain rule |
| Lexicon for inline code (`` `uv` ``, `` `SHA256` ``) | Works already: inline code is read as plain text, so the lexicon applies. Documented, plus a test |
| A diagram, table or HTML slide from the doc, with a title | The `slide` action; Markdown makes slides from tables, `mermaid` fences and images, and the `slide` comment sets title and look |
| A spoken version of a paragraph | Works already: `skip` plus `say`. `say` keeps adding narration as in 0.5 |

Cropping a section of the built mkdocs page was considered and left for later: the
rendered page has to come from the published site (network, may lag behind the doc)
or a local `mkdocs build`, and a table far down a long section is still hard to show.
Slides are made from the doc's own lines, so they always match it.

### Slides
```yaml
slides: {theme: dark}                  # default; light is the other look
scenes:
  - id: risks
    actions:
      - slide:
          title: Safety risks
          table: {header: [Hazard, Fix], rows: [[Pinch point, Keep the guard closed]]}
          highlight: 1
          rows: 8                      # per page
      - slide: {mermaid: "flowchart LR\n  a --> b", theme: light}
      - slide: {image: docs/arch.svg}
      - slide: {html: slides/intro.html}
```
- Exactly one of `table`, `mermaid`, `image` and `html`. `highlight`, `rows` and `page`
  only go with `table`; `html` pages are shown as they are, without title or theme.
  Code, list and callout slides would fit the same page template later.
- A slide is a browser view of a page narratty generates (`render/slides.py`), full
  screen without the address bar. It is timed, replaced and composited like a
  `browser` action, so the timeline and the cast player need no other changes.
- The page is written to a file in the work directory and loaded from there, so
  workspace images load as files and embedded images have no URL length limit.
- Table cells are inline Markdown, rendered with raw HTML and images off. With `rows`,
  only the page of the highlighted row (or `page`) is rendered, with a page counter. A
  table taller than the slide is moved up by a small script until the highlighted row
  is in the middle.
- Colours follow the terminal's Dracula look in `dark`; `light` is white with the same
  accents. Mermaid gets its `dark` or `default` theme to match.

### Tables
```markdown
<!-- narratty: table {say: "{Hazard}: {Mitigation}", pause: 500ms, title: Risks} -->
| Hazard | Severity | Mitigation |
|---|---|---|
| Pinch point | high | Guard closed before start |
```
- Without a comment a table is still left out. A `table` or `slide` comment whose next
  block is not one it applies to is an error.
- `table`: narration still pending gets its own scene first. Then each body row is one
  scene with a slide of the whole table, that row highlighted. `title`, `theme` and
  `rows` set the slide's look.
- `say` is a template over the header names; a `{Name}` that is no header is an error
  with "did you mean". Without it a row reads `Hazard: Pinch point. Severity: high. …`,
  leaving out empty cells.
- Cells are read like paragraphs (inline code, links and emphasis as plain text), so
  the lexicon applies to them too. The slide shows the cells' Markdown source.
- `pause` puts `hold` after the row's slide and starts the narration after it
  (`narration_start: after_actions`): the row is highlighted, then spoken. A silent
  scene between rows would show the terminal for a moment. Without `pause` the gap is
  `timing.narration_buffer_ms`.
- Row scenes get ordinary ids (`<prefix>-<section>-<n>`) and their row's line.
- `slide` before a table shows it without reading it, like an image. With `rows`, each
  `pause` comment in the text after it brings up the next page; pages left when the
  view ends (next command, heading or section end) follow as silent scenes of 3 s.

### Pauses
```markdown
<!-- narratty: pause 800ms -->
```
- Ends the current scene where the comment stands: narration before it gets a scene of
  its own (without actions, so the screen stays).
- With a duration, a silent scene `{actions: [{hold: 800ms}]}` follows. The hold cannot
  go into the narrated scene, which lasts `max(actions, audio + buffer)` and would
  swallow it.
- Without a duration it only splits; the gap is `timing.narration_buffer_ms`.
- The duration takes the spec's duration syntax (`800ms`, `1.5s`).
- `---` does not split: it is visible markup with a meaning of its own, and reading it
  as a split would change the scene ids of existing docs.
- While a paged table is shown (see [Tables](#tables)), the comment brings up its next
  page; with a duration, the silent scene shows that page.

### Diagrams, images and HTML slides
- A `mermaid` fence becomes `slide: {mermaid: …}`, shown like an image while the text
  around it is spoken, and left out with `images: false`. GitHub renders these fences,
  and so does mkdocs with the `mermaid` custom fence of `pymdownx.superfences` (this
  repo has it).
- An image on its own line becomes `slide: {image: data:…}`: embedded, because the
  docs are not mounted into the sandbox.
- A `slide` comment before a table, fence or image adds `title`, `theme` and `rows`.
  `<!-- narratty: slide {html: slides/architecture.html} -->` shows a local HTML page
  from the next paragraph on, embedded as a `data:` URL; it must be self-contained
  (inline CSS, SVG, `data:` images) and stay under Chromium's 2 MB URL limit.
- When a captured page has `.mermaid` elements that are not drawn yet and no Mermaid of
  its own, the capture step evaluates the bundled `mermaid.min.js` over CDP
  (`Runtime.evaluate`), runs `mermaid.run()` and awaits it before the screenshot. The
  theme and optional focus ID come from body data attributes (set by slides), else
  Mermaid's defaults apply. After drawing, focus marks the one SVG node or cluster whose
  source ID it names (no prefix matches); none or several is a render error that lists
  the drawn IDs. The page does not link the script, so `data:` pages work too.
- So every browser view renders Mermaid offline, including `browser` actions in YAML
  and local HTML files; `docs/user-guide/spec.md` says so.
- A diagram Mermaid cannot parse is a render error with the scene id and Mermaid's
  message. `plan` cannot check it, because that needs a browser.

### Mermaid in the image
- The narratty image gets `mermaid.min.js` from the npm tarball in
  `/opt/narratty/mermaid/`, pinned with `ARG MERMAID_VERSION` and checked against
  `ARG MERMAID_SHA256`; `NARRATTY_MERMAID_JS` points at it (sandboxed runs mount the
  host's data directory over the image's). Chromium is already there; no Node and no
  mermaid-cli, whose Puppeteer would bring a second Chromium.
- The image also has Noto Color Emoji and the pinned Iconify `fa6-solid` JSON pack;
  Mermaid registers it offline as the `fa:` icon prefix. Native renders can point
  `NARRATTY_FONTAWESOME_JSON` at an equivalent Iconify pack.
- The wheel does not ship it. Native renders look for `NARRATTY_MERMAID_JS`, then
  `mermaid.min.js` in the data directory; otherwise a `MissingDependencyError` hints at
  `--runtime docker` or the download. `narratty doctor` lists it as optional.

### Tests and docs
- `tests/unit/render/test_slides.py` covers the slide checks, the generated pages
  (pages, highlight, themes, images) and how slides are scheduled and composited.
- `tests/unit/spec/test_markdown_media.py` covers tables, pauses and inline code with the
  lexicon; `tests/unit/spec/test_markdown_slides.py` covers table pages, the `slide` comment
  and `mermaid` fences.
- Capture tests render a Mermaid slide and report a broken one, next to the existing
  browser tests that need Chromium (skipped without `mermaid.min.js`).
- `docs/user-guide/markdown.md` gets a section per feature, which the Markdown example
  video includes; `docs/user-guide/spec.md` documents the `slide` action.

## Per-block control in Markdown

Agreed on 2026-11-12 from the dual-use study and implemented for 0.7: authors control
the order of voice and commands and the screen state per block without `overrides`,
and without changing the commands readers copy. All additive (`version: 1`):

| Wish | Decision |
|---|---|
| Explain, then run / run, then explain | `run {say: before\|during\|after}` comment or `say=…` attribute; the entry's `say` sets the default. `before` compiles to a leading `hold: auto`; `after` takes the text after the block, up to the next block, heading or `pause`, as narration with `narration_start: after_actions`, and the text before it gets a scene of its own |
| Show one command, run another | `instead` key; the `run` action's new `show` (typed) next to `run` (runs). `check` runs `run` as it is and compares nothing: the doc's output belongs to the shown command |
| `no-run` without `^C` | A `run: ":"` with `show`; an overlay note stays opt-in (`overlay` comment) |
| Long output | `lines` key; the `run` action's `max_lines` pipes through `awk` (exit code kept with `PIPESTATUS`/`pipestatus`). `check` drops it and compares all output with the doc's `...` |
| Servers, `tail -f` | `until`/`then`/`timeout` keys: `wait: {screen}`, the key, then the usual prompt wait |
| Clear the screen | `clear` comment and entry `clear_on`: Ctrl+L (readline's clear-screen) leads the next visible scene with its heading overlays; no command, so exit codes keep their scenes |
| Slide stays for the text after it | `hold: next-block\|next-heading` on `slide` and `table` comments repeats the slide action in the following text and pause scenes |

- One `run` comment with keys, mirrored as `key=value` attribute words (shell-quoted),
  rather than one comment kind per feature: one vocabulary in two places.
- `show` and `max_lines` are recorded unseen: after the shown command is typed,
  recording hides, Ctrl+U (Ctrl+C for a command with several lines) drops the line
  and the real line is typed. It starts with
  `sh -c 'printf "\033[%dA\r\033[J%b\n" …'`, which moves the cursor back over the rows
  of the typed line (computed from `stty size` when it runs) and prints the shown
  command, so the screen looks as if it had run. The exit log has the real line;
  `exits.typed_commands` builds it with the spec's prompt and shell.

## Docs first

Agreed on 2026-11-12 and implemented for 0.6, after the docs started to present a
Markdown doc as the recommended source of a video. All additive: `run` gets
`expect_output`, the markdown entry `check_output`, Markdown the `spec` comment and the
`any-output` block option; there is a new command `check` and a new exit code 8.

### A doc on its own
- Every command that takes `SPEC` also takes a `.md` / `.markdown` file. The loader
  (`spec/markdown/implicit.py`) turns it into the spec it implies: one `markdown`
  entry for the whole doc.
- A `<!-- narratty: spec … -->` comment holds YAML. Keys of a markdown entry
  (`sections`, `heading_overlays`, …) move into the entry, the rest stay top-level.
  The YAML is padded with blank lines to its line in the doc, so ruamel's positions
  are the doc's lines, also for keys moved into the entry. `scenes` is an error; two
  `spec` comments are too. A YAML spec pointing at the doc ignores the comment.
- Why a comment and not front matter: GitHub renders front matter as a table, and
  narratty's rule is that what only the video needs is invisible on the page.
- `workspace.source` defaults to the doc's git root (written into the implied spec, so
  `compile` shows it): docs assume commands run from the repository root. Outside a
  repository it is the doc's folder.
- Sandboxed runs mount the compiled spec as `/spec/<stem>.narratty.yaml`, so the
  container reads YAML, not Markdown.

### `narratty init --markdown DOC`
Writes `<stem>.narratty.yaml` in the current directory with `markdown: <doc relative
to it>` and commented `sections`, `heading_overlays`, an intro scene, `tts` and
`workspace`. It validates without hints.

### Comparing output: `narratty check`
- In a console block, the lines after a `$ ` command up to the next `$ ` line are its
  output; `> ` only continues a command right after it (before, any later `> ` line
  did). With `check_output` (default true) and without `any-output`, a command with
  output lines gets `expect_output`. Commands without output lines are not compared.
- `narratty check SPEC` plans a draft (no TTS, no end card) and plays the script in the
  asciicast recorder with fast pauses: no VHS, ffmpeg or voice. The recorder notes the
  raw-output offset at each Enter and where each prompt wait succeeded; a command's
  output is the text between its last Enter and the prompt, without escape sequences,
  `\r` redraws and the prompt line. It then checks exit codes and outputs.
- Matching: trailing spaces and surrounding blank lines are ignored; a line `...`
  matches any lines, `...` in a line any text (doctest's ELLIPSIS). A mismatch shows a
  unified diff and exits with 8 (`OutputError`).
- VHS builds do not compare output: VHS exposes no output stream, and `Wait+Screen`
  only sees the top of the buffer. The editor layout is not compared either: the
  recorder sees tmux's redraws, not the shell's output.
- Sandboxed, `check` runs in the narratty image like `build`, without fetching a voice.

## Docs as presentations

Agreed on 2026-11-19 for 0.8, after docs with more prose than commands showed an
unchanged terminal for most of their video. A comparison on `docs/user-guide/markdown.md`
(`Quick start` to `How a doc becomes scenes`, 2:30) found 70 % of the video without
anything new on screen; hand-written key-point slides fixed that, and a Marp deck with
the same narration looked more uniform, but needed a second source and showed commands
as pasted text. Key points derived from the doc by rules came close to the hand-written
ones. So the doc stays the only source, and three additions bring the video closer to a
presentation:

1. **Prose slides**: paragraphs that would leave the terminal unchanged show key points.
2. **Themes**: slides use semantic HTML and a CSS file can restyle them (Marp themes
   work); the terminal can take matching colours.
3. **Frame**: the section heading stays in a band at the top, the same over the
   terminal and over slides.

All additive (`version: 1`). Non-goals: a presenter mode, summaries by an LLM or a
cloud service, a hidden second structure in the doc (key-point comments), Node or Marp
in the image.

### 1. Prose slides
- Entry key `prose: terminal | slides`, default `terminal` (the behaviour so far).
- With `slides`, text that is not the narration of a command, file or slide scene gets
  slides: the text after the last block of a section, and all but the last paragraph
  before a command block or a slide (the last one introduces it and stays with it,
  unless it is a list item: a list is no introduction). Text
  that a slide, image or browser view already covers keeps that view.
- Each paragraph or list item becomes its own scene, so the slide changes with the
  narration. The new slide content `points` (a list of inline Markdown) with `current`
  (from 1) shows a bullet list, the current item marked and the others dimmed. Titled
  by the section heading.
- Paragraphs share one list of their key points. Consecutive list items get their own
  slide with the items as written; a list is already the summary.
- Key point of a paragraph, from its inline Markdown (`spec/markdown/prose.py`): the
  first sentence; parentheses removed; when longer than 75 characters, cut at the first
  `, `, `; ` or `: ` after 25 characters; trailing punctuation dropped. Inline code is
  never split.
- An untitled code block in another language is shown as a code slide, as with `show`,
  while its lead-in paragraph is spoken.
- `narratty plan --sources` lists each paragraph's key point, so authors see a weak one
  and improve the sentence. That is the only control: a doc sentence that makes a poor
  key point usually reads poorly too.
- Slide changes inside a section cross-fade (0.7.x fix: the next view fades in over the
  one before).

### 2. Themes
- Slide pages become semantic: `<section class="slide KIND">` with an `h1` title and
  `ul` (points), `table`, `pre` (code), `div.mermaid` (not a `pre`, which themes style as
  code) or `img` in a `div.content`. The built-in `dark` and
  `light` looks are CSS for these elements.
- `slides.css`: a CSS file, relative to the spec, added after the built-in CSS. A Marp
  theme (Marp themes are CSS for `section`, `h1`, `ul`, `table`, `pre`) works as is.
  Every page is laid out 1280 px wide, as Marp themes expect, and zoomed to the video
  width; the built-in look uses `:where()` selectors, so any rule of the file wins and
  what it leaves out keeps the built-in look. `slides.classes` sets classes on the
  section, such as Gaia's `invert` (`class` would clash with Python's keyword in the
  model).
- Remote `@import` and `url()` fonts need network, which the sandbox does not have:
  fonts must be installed in the image or embedded as `data:` URLs (documented).
- `terminal.theme` also takes a mapping of VHS theme colours (`background`,
  `foreground`, `black` … `brightWhite`, `cursor`, `selection`); missing keys come from
  Dracula. The cast page gets a matching player theme. Terminal and slides match by
  using the same colours; narratty does not parse CSS.

### 3. Frame
- `slides.frame: true` reserves a band at the top of the video (2.6 × font size). VHS
  records the terminal below it (`Set Height` minus the band); ffmpeg pads the band and
  fills it with the recording's top row, which is the terminal background whatever the
  theme. Slide pages leave the same band empty (the section starts below it, the page
  background is the terminal's when known).
- The band shows overlays at the new position `frame`: left where a slide title starts,
  at its size, centred in the band, no box or outline. The built-in style `frame`
  (accent colour, kept until the next one) is what Markdown heading overlays and
  breadcrumbs get at render time when the frame is on (`overlays.resolve`), so the
  section heading stays put while the picture below changes between terminal and
  slides. The Markdown expansion does not know about the frame; `heading_overlays`
  still decides which headings show.
- A slide whose title is the frame text when it appears drops the title
  (`browser.without_frame_titles`), so prose slides do not repeat the heading.
- Web pages start below the band; the cast recorder gets the smaller terminal; the cast
  page draws the band as a bar above the player (its colour from the palette, else the
  player's background).
- Without a matching slide background (step 2) the band changes colour with the
  picture. `dark` slides take the terminal background when it is known (Dracula, or a
  colour mapping), so the default look matches. `DRACULA` holds VHS's own values
  (background `#1e1f29`), not the Dracula spec's.

### Tests and docs
- Golden expansions for `prose: slides` (paragraphs, lists, lead-ins, code), unit tests
  for key points, slide pages, the theme mapping, the frame's ffmpeg graph and overlay.
- User guide: `markdown.md` (Prose slides), `spec.md` (`points`, `slides.css`,
  `slides.classes`, `slides.frame`, `terminal.theme` mapping), with "(since 0.8)".

---

## Milestones

0. **Scaffold**: uv project with repo-env's layout (hatch-vcs, nox, ruff, mypy, pytest,
   pre-commit, mkdocs, commitizen, CI and release workflows, MIT licence), Typer app with
   `--version` and working shell completion.
1. **Spec + validate**: Pydantic models, ruamel parser with line numbers, `validate`,
   `schema`, `init`, `doctor` (native tool checks).
2. **TTS layer**: `TtsProvider`, Piper backend, normalization, cache, durations,
   `voices`, `tts`.
3. **Timeline + tape + render**: timeline math, `tape`, VHS render to silent video
   (native).
4. **Mux + verify**: timeline-placed audio, mux, verify → first narrated `.mp4`
   natively.
5. **Workspace + sandboxed mode**: `snapshot`/`rw`/`ro` workspaces, caches, artifacts;
   `narratty-base` image, container runtime, hardening flags, shared cache;
   `--runtime auto`.
5a. **Sandbox permissions**: `sandbox` block, consent prompt, user policy caps;
   `none`/`full`, env passthrough, extra mounts. Then `allowlist` with the sidecar.
5b. **UX v1**: `plan`, `--draft`, subtitles, chapters, layered lexicon, deterministic
   session, exit-code checks, hooks, variables, `manifest.json`.
6. **Kokoro**: backend, `[kokoro]` extra, `-kokoro` image, voice validation for both.
7. **Requirements layer**: hash-tagged thin image from `requires.tools`.
8. **Reference render**: the Bazel-basics storyboard end to end in both modes, plus
   `--check` golden frames.

Native mode lands first (milestones 1–4) because it gives the fastest feedback loop;
sandboxed mode then wraps a pipeline that already works.

---

## Open questions: proposed answers

1. **Kokoro size in the base image** → Make it optional. Separate
   `narratty-base:<ver>-kokoro` image (pulled only when `tts.provider: kokoro`) and a
   `narratty[kokoro]` extra for native mode. Keeps the default image and CI lean and
   still gives one-command Kokoro renders.
   *Revised in 0.2:* Kokoro is the default provider and a regular dependency, and the
   one image contains it. The fp16 model (177 MB) keeps the size down; Piper stays
   for languages Kokoro lacks, such as German.
2. **Voice catalog: allowlist vs. discovery** → Both, layered. Ship a curated
   `voices.toml` (id, provider, language, download URL, sha256, licence) that drives
   validation, `voices` and completion, and accept any locally discovered model too
   (with a warning that it is uncatalogued and not pinned). Sandboxed mode accepts only
   voices baked into the image.
3. **Buffer / lead-in defaults** → Match demo-machine: `narration_buffer_ms: 500`.
   Add `lead_in_ms: 300` and `tail_ms: 1000`, all overridable in `timing` and per
   scene. Ideally both tools read the defaults from one shared place.

## Decisions (confirmed)

Confirmed by the user on 2026-09-29:
- **Default runtime**: `auto`, meaning Docker (or Podman) automatically when installed,
  otherwise native with a warning.
- **Repo home**: a public GitHub repo under `ditschi`; images on GHCR, package on PyPI.
- **macOS**: optional. Native mode on macOS is best-effort, with a non-blocking macOS
  smoke job in CI; sandboxed mode works there through Docker Desktop or Podman anyway.
- **Workspace and sandbox permissions are configured in the spec**, with CLI and user
  policy overrides.
- **Licence**: MIT (same as repo-env). Piper stays a subprocess so its GPL-3.0 does
  not apply to narratty.
- **Default workspace mode**: `snapshot`.

## Still open

Nothing blocking; the plan is ready to implement.
