"""Exit codes of recorded commands against each scene's ``expect_exit``."""

from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest

from narratty.errors import CommandError, ExitCode
from narratty.render.cast import ShellSetup, record
from narratty.render.exits import Exit, Typed, assign, check, parse_log, problems, typed_commands
from narratty.render.script import build_script, prompt_setup
from narratty.render.shell_hooks import exit_hook
from narratty.spec.loader import parse_spec
from narratty.spec.model import Spec
from narratty.timeline import build_timeline

SPEC = """\
end_card: false
scenes:
  - id: setup
    hidden: true
    actions: [{type_command: "cd demo"}, enter]
  - id: build
    actions:
      - type_command: "make "
      - type_command: "all"
      - key: Enter
      - enter
  - id: broken
    expect_exit: failure
    actions: [{type_command: "cat missing"}, enter, {type_command: "oops"}, {ctrl_sequence: C-u}]
  - id: flaky
    expect_exit: any
    actions: [{type_command: "curl example.org"}, enter]
"""


def _spec(text: str = SPEC) -> Spec:
    return parse_spec(text, Path("t.narratty.yaml"))


def test_expect_exit_is_unset_by_default() -> None:
    assert [s.expect_exit for s in _spec().scenes] == [None, None, "failure", "any"]


def test_typed_commands_are_the_lines_submitted_with_enter() -> None:
    assert typed_commands(_spec()) == [
        Typed("setup", "cd demo", hidden=1),
        Typed("setup", "clear", "any", internal=True),
        Typed("build", "make all"),
        Typed("broken", "cat missing"),
        Typed("flaky", "curl example.org"),
    ]


def test_parse_log_skips_malformed_rows() -> None:
    assert parse_log("0\tls -la \n\nnope\n2\tgrep x\tfile\n") == [Exit(0, "ls -la"), Exit(2, "grep x\tfile")]


def test_assign_ties_entries_to_scenes() -> None:
    entries = [Exit(0, "PS1=x; clear"), Exit(0, "cd demo"), Exit(0, "make all -j"), Exit(2, "make clean")]
    assert [(typed and typed.scene_id, entry) for typed, entry in assign(_spec(), entries)] == [
        (None, Exit(0, "PS1=x; clear")),
        ("setup", Exit(0, "cd demo")),
        ("build", Exit(0, "make all -j")),
        ("build", Exit(2, "make clean")),
    ], "a completed line matches its prefix; unmatched lines join the line before"


def test_all_expectations_met() -> None:
    entries = [Exit(0, "cd demo"), Exit(0, "make all"), Exit(1, "cat missing"), Exit(6, "curl example.org")]
    assert problems(_spec(), entries) == []


def test_failures_are_reported_per_scene() -> None:
    entries = [Exit(1, "cd demo"), Exit(2, "make all"), Exit(0, "cat missing")]
    assert problems(_spec(), entries) == [
        "scene 'setup': hidden command 1 exited with 1",
        "scene 'build': `make all` exited with 2",
        "scene 'broken' expects a command to fail, but `cat missing` succeeded",
    ]


def test_expected_failure_needs_a_command() -> None:
    assert problems(_spec(), []) == [
        "scene 'broken' expects a command to fail but ran none at the shell prompt"
    ]


def test_interrupted_commands_are_not_failures() -> None:
    entries = [Exit(130, "make all"), Exit(148, "make all"), Exit(130, "cat missing")]
    assert problems(_spec(), entries) == [
        "scene 'broken' expects a command to fail, but `cat missing` succeeded",
    ]


def test_failure_before_the_first_scene() -> None:
    assert problems(_spec(), [Exit(127, "setup-hook")]) == [
        "before the first scene: `setup-hook` exited with 127 (command not found)",
        "scene 'broken' expects a command to fail but ran none at the shell prompt",
    ]


RUN_SPEC = """\
end_card: false
scenes:
  - id: mixed
    actions:
      - run: make lint
      - run: make typo
        expect_exit: failure
      - run: curl example.org
        expect_exit: any
  - id: loose
    expect_exit: any
    actions:
      - run: make test
        expect_exit: success
"""


def test_a_run_action_overrides_its_scene() -> None:
    entries = [Exit(0, "make lint"), Exit(2, "make typo"), Exit(6, "curl example.org"), Exit(1, "make test")]
    assert problems(_spec(RUN_SPEC), entries) == ["scene 'loose': `make test` exited with 1"]


def test_a_run_action_expected_to_fail() -> None:
    assert problems(_spec(RUN_SPEC), [Exit(0, "make lint"), Exit(0, "make typo")]) == [
        "scene 'mixed': `make typo` is expected to fail but succeeded"
    ]
    assert problems(_spec(RUN_SPEC), [Exit(0, "make lint")]) == [
        "scene 'mixed': `make typo` is expected to fail but did not run at the shell prompt"
    ]


def test_the_default_applies_only_where_nothing_is_set() -> None:
    entries = [Exit(1, "make lint"), Exit(0, "make typo"), Exit(1, "make test")]
    assert problems(_spec(RUN_SPEC), entries, default="any") == [
        "scene 'mixed': `make typo` is expected to fail but succeeded",
        "scene 'loose': `make test` exited with 1",
    ]
    assert problems(_spec(), [Exit(127, "setup-hook"), Exit(2, "make all")], default="any") == [
        "scene 'broken' expects a command to fail but ran none at the shell prompt"
    ], "explicit scene settings still count"


def test_check_raises_with_its_own_exit_code(tmp_path: Path) -> None:
    log = tmp_path / "exits.log"
    log.write_text("0\tcd demo\n2\tmake all\n1\tcat missing\n", encoding="utf-8")
    with pytest.raises(CommandError, match="`make all` exited with 2") as raised:
        check(_spec(), log, output=tmp_path / "v.mp4")
    assert raised.value.exit_code == ExitCode.COMMAND == 7
    assert raised.value.hint and "expect_exit: any" in raised.value.hint and "v.mp4" in raised.value.hint


def test_check_skips_sh_and_missing_logs(tmp_path: Path) -> None:
    log = tmp_path / "exits.log"
    log.write_text("1\tmake all\n", encoding="utf-8")
    check(_spec(SPEC.replace("end_card: false", "end_card: false\nterminal: {shell: sh}")), log)
    check(_spec(), tmp_path / "absent.log")


def test_hook_goes_before_the_prompt(tmp_path: Path) -> None:
    log = tmp_path / "it's.log"
    assert exit_hook("sh", log) is None
    assert prompt_setup("sh", "$ ", log) == "PS1='$ '; clear"
    for shell in ("bash", "zsh", "fish"):
        setup = prompt_setup(shell, "$ ", log)
        assert setup.startswith(str(exit_hook(shell, log)) + "; ")
        assert setup.endswith("; clear")


RECORDED = """\
terminal: {{shell: {shell}, typing_speed_ms: 5}}
timing: {{lead_in_ms: 0, tail_ms: 0, narration_buffer_ms: 0}}
end_card: false
scenes:
  - id: fine
    actions: [{{type_command: "true"}}, enter, enter, {{type_command: "  "}}, enter]
  - id: broken
    actions: [{{type_command: "echo 'it''s'; false"}}, enter]
  - id: completed
    expect_exit: failure
    actions: [{{type_command: "grep -q x /dev/nul"}}, {{key: Tab}}, enter, {{hold: 300}}]
"""


def _as_bash_3(shell: str, log: Path) -> str | None:
    """The hook as bash 3.2 (macOS) takes it: from history instead of READLINE_LINE."""
    return str(exit_hook(shell, log)).replace(">= 4", ">= 99").replace("< 4", "< 99")


@pytest.mark.parametrize("shell", ["bash", "bash-3", "zsh", "fish"])
def test_hook_logs_real_shells(shell: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    if shell == "bash-3":
        shell = "bash"
        monkeypatch.setattr("narratty.render.script.exit_hook", _as_bash_3)
    if not shutil.which(shell):
        pytest.skip(f"{shell} is not installed")
    spec = parse_spec(RECORDED.format(shell=shell), tmp_path / "t.narratty.yaml")
    log = tmp_path / "exit's.log"
    log.write_text("", encoding="utf-8")
    steps = build_script(spec, build_timeline(spec, {}), exit_log=log)
    record(steps, terminal=spec.terminal, setup=ShellSetup(tmp_path, os.environ), title="T")
    entries = parse_log(log.read_text(encoding="utf-8"))
    assert [e for e in entries if not e.line.startswith("function ")] == [
        Exit(0, "true"),
        Exit(1, "echo 'it''s'; false"),
        Exit(1, "grep -q x /dev/null"),
    ], "one entry per command line, none for empty lines"
    assert problems(spec, entries) == ["scene 'broken': `echo 'it''s'; false` exited with 1"]


MASKED = """\
terminal: {{shell: {shell}, typing_speed_ms: 1}}
timing: {{lead_in_ms: 0, tail_ms: 0, narration_buffer_ms: 0}}
end_card: false
scenes:
  - id: shown
    actions:
      - {{run: "false", show: "pip install tally"}}
      - {{wait: {{prompt: true}}}}
  - id: trimmed
    expect_exit: failure
    actions:
      - {{run: "(seq 5; exit 3)", max_lines: 2}}
      - {{wait: {{prompt: true}}}}
"""


def test_masked_runs_report_the_exit_code_of_what_ran(tmp_path: Path) -> None:
    spec = parse_spec(MASKED.format(shell="bash"), tmp_path / "t.yaml")
    log = tmp_path / "exits.log"
    log.write_text("", encoding="utf-8")
    steps = build_script(spec, build_timeline(spec, {}), exit_log=log)
    recording = record(steps, terminal=spec.terminal, setup=ShellSetup(tmp_path, os.environ), title="T")
    entries = parse_log(log.read_text(encoding="utf-8"))
    assert [e.status for e in entries if not e.line.startswith("function ")] == [1, 3]
    assert problems(spec, entries) == [f"scene 'shown': `{typed_commands(spec)[0].line}` exited with 1"], (
        "the failure of the substitute is reported, the trimmed one was expected"
    )
    printed = recording.submitted[-1].output
    assert "1\r\n2\r\n... (3 more lines)" in printed


HIDDEN_CLEARS = """\
end_card: false
scenes:
  - id: install-shown
    actions: [{type_command: "pip install tally"}, {ctrl_sequence: C-c}]
  - id: install
    hidden: true
    actions: [{run: "export TOKEN=s3cret"}, {run: clear}]
  - id: broken
    expect_exit: failure
    actions: [{run: "tally --bogus"}]
  - id: again
    hidden: true
    actions: [{run: clear}]
  - id: last
    actions: [{run: "tally report"}]
"""


def test_a_clear_in_a_hidden_scene_does_not_shift_attribution(tmp_path: Path) -> None:
    """narratty's own clear after a hidden scene is logged too; it must not take a later `clear`."""
    log = tmp_path / "exits.log"
    log.write_text(
        "0\texport TOKEN=s3cret\n0\tclear\n0\tclear\n2\ttally --bogus\n0\tclear\n0\tclear\n0\ttally report\n",
        encoding="utf-8",
    )
    spec = _spec(HIDDEN_CLEARS)
    assert [(t and t.scene_id, t and t.internal) for t, _ in assign(spec, parse_log(log.read_text()))] == [
        ("install", False),
        ("install", False),
        ("install", True),
        ("broken", False),
        ("again", False),
        ("again", True),
        ("last", False),
    ]
    check(spec, log)


def test_hidden_command_lines_are_redacted_from_the_log_and_messages(tmp_path: Path) -> None:
    log = tmp_path / "exits.log"
    log.write_text("1\texport TOKEN=s3cret\n0\tclear\n0\tclear\n2\ttally --bogus\n", encoding="utf-8")
    with pytest.raises(CommandError) as raised:
        check(_spec(HIDDEN_CLEARS), log)
    assert "s3cret" not in str(raised.value)
    assert "scene 'install': hidden command 1 exited with 1" in str(raised.value)
    text = log.read_text(encoding="utf-8")
    assert "s3cret" not in text
    assert text.splitlines()[:2] == ["1\t<hidden: install #1>", "0\t<hidden: install #2>"]
    assert "2\ttally --bogus" in text


def test_redaction_leaves_logs_without_hidden_scenes_alone(tmp_path: Path) -> None:
    log = tmp_path / "exits.log"
    original = "0\tmake lint\n2\tmake typo\n"
    log.write_text(original, encoding="utf-8")
    check(_spec(RUN_SPEC), log, default="any")
    assert log.read_text(encoding="utf-8") == original


def test_hidden_clear_with_a_real_shell(tmp_path: Path) -> None:
    if not shutil.which("bash"):
        pytest.skip("bash is not installed")
    spec = parse_spec(
        HIDDEN_CLEARS.replace(
            "end_card: false", "end_card: false\nterminal: {shell: bash, typing_speed_ms: 5}"
        )
        .replace("tally --bogus", "false")
        .replace("tally report", "true"),
        tmp_path / "t.narratty.yaml",
    )
    log = tmp_path / "exits.log"
    log.write_text("", encoding="utf-8")
    steps = build_script(spec, build_timeline(spec, {}), exit_log=log)
    record(steps, terminal=spec.terminal, setup=ShellSetup(tmp_path, os.environ), title="T")
    check(spec, log)
    assert "s3cret" not in log.read_text(encoding="utf-8")


def test_a_missing_command_is_named_in_the_hint(tmp_path: Path) -> None:
    log = tmp_path / "exits.log"
    log.write_text("0\tcd demo\n127\tFOO=1 jq . data.json\n", encoding="utf-8")
    spec = _spec("end_card: false\nscenes:\n  - id: a\n    actions: [{run: 'FOO=1 jq . data.json'}]\n")
    with pytest.raises(CommandError, match=r"exited with 127 \(command not found\)") as raised:
        check(spec, log)
    assert raised.value.hint and "`jq` was not found" in raised.value.hint
    assert "environment.packages" in raised.value.hint
