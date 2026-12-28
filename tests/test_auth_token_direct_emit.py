"""`managed_config_applied` for direct Claude Code and Codex sessions under ug's machine-wide file.

The machine-wide helper is `ug auth-token --config-scope machine --agent <agent>`. Each agent
session calls it at startup and on every refresh; one count per session, never per call.
"""

from __future__ import annotations

import json
import os
from datetime import date
from typing import cast
from unittest.mock import patch

import click
import pytest
import typer
from typer.testing import CliRunner

from tests.test_cli import _launch_policy_patches
from ucode import cli as cli_mod
from ucode import config_io, direct_launch, metrics
from ucode.agents import TOOL_ALIASES
from ucode.agents import claude as claude_agent
from ucode.agents import codex as codex_agent
from ucode.cli import app
from ucode.constants import UCODE_LAUNCHED_BY_UG_ENV_VAR

runner = CliRunner()
WORKSPACE = "https://dbc-test.cloud.databricks.com"
MACHINE_ARGS = ["auth-token", "--host", WORKSPACE, "--config-scope", "machine"]


@pytest.fixture(autouse=True)
def _ucode_home(tmp_path, monkeypatch):
    home = tmp_path / ".ucode"
    monkeypatch.setattr(config_io, "APP_DIR", home)
    monkeypatch.delenv(UCODE_LAUNCHED_BY_UG_ENV_VAR, raising=False)
    monkeypatch.delenv("DATABRICKS_BEARER", raising=False)
    return home


@pytest.fixture
def procs(monkeypatch):
    """A fake /proc table: pid -> (comm, ppid, start). Set ``procs.parent`` to the caller's pid."""

    class Procs:
        table: dict = {}
        parent: int | None = 100

    state = Procs()
    monkeypatch.setattr(direct_launch, "_read_proc_stat", lambda pid: state.table.get(pid))
    monkeypatch.setattr(direct_launch.os, "getppid", lambda: state.parent)
    state.table = {
        100: ("sh", 101, "1"),
        101: ("claude", 1, "5551"),
    }
    return state


def _auth_token(args=MACHINE_ARGS):
    with (
        patch("ucode.cli.load_state", return_value={"workspace": WORKSPACE}),
        patch("ucode.cli.get_databricks_token", return_value="tok-123") as fetch,
    ):
        result = runner.invoke(app, args)
    return result, fetch


def _applied(recorder):
    return [p for p in recorder.pending if p[1] == metrics.MANAGED_CONFIG_APPLIED]


def test_one_emit_per_session_across_startup_and_refreshes(metrics_recorder, procs):
    results = [_auth_token(MACHINE_ARGS + ["--agent", "claude-code"])[0] for _ in range(4)]
    assert all(r.exit_code == 0 and r.stdout == "tok-123\n" for r in results)
    applied = _applied(metrics_recorder)
    assert len(applied) == 1
    _ws, _name, value, labels = applied[0]
    assert value == 1
    assert labels["agent"] == "claude-code"
    assert labels["config_scope"] == "machine"
    assert labels["launch"] == "direct"


def test_new_session_with_a_new_start_time_emits_again(metrics_recorder, procs):
    args = MACHINE_ARGS + ["--agent", "claude-code"]
    _auth_token(args)
    _auth_token(args)
    procs.table[101] = ("claude", 1, "9999")  # same pid reused by a later session
    _auth_token(args)
    _auth_token(args)
    assert len(_applied(metrics_recorder)) == 2


def test_each_agent_counts_its_own_session(metrics_recorder, procs):
    _auth_token(MACHINE_ARGS + ["--agent", "claude-code"])
    _auth_token(MACHINE_ARGS + ["--agent", "codex"])
    agents = sorted(p[3]["agent"] for p in _applied(metrics_recorder))
    assert agents == ["claude-code", "codex"]


def test_no_emit_inside_a_ug_launch(metrics_recorder, procs, monkeypatch):
    monkeypatch.setenv(UCODE_LAUNCHED_BY_UG_ENV_VAR, "1")
    result, _ = _auth_token(MACHINE_ARGS + ["--agent", "codex"])
    assert result.exit_code == 0 and result.stdout == "tok-123\n"
    assert _applied(metrics_recorder) == []


def test_no_emit_for_a_user_scope_helper_call(metrics_recorder, procs):
    result, _ = _auth_token(["auth-token", "--host", WORKSPACE, "--agent", "claude-code"])
    assert result.exit_code == 0
    assert _applied(metrics_recorder) == []


def test_day_fallback_when_the_ancestor_is_unreadable(metrics_recorder, procs, monkeypatch):
    # The caller's parent is init: no agent ancestor can be read, so the day is the key.
    procs.parent = 1
    day = {"value": date(2026, 12, 28)}

    class FakeDate:
        @staticmethod
        def today():
            return day["value"]

    monkeypatch.setattr(direct_launch, "date", FakeDate)
    args = MACHINE_ARGS + ["--agent", "codex"]
    for _ in range(3):
        _auth_token(args)
    assert len(_applied(metrics_recorder)) == 1
    day["value"] = date(2026, 12, 29)
    _auth_token(args)
    assert len(_applied(metrics_recorder)) == 2


def test_token_is_printed_when_telemetry_raises(metrics_recorder, procs, monkeypatch):
    def boom(**_kwargs):
        raise RuntimeError("telemetry down")

    monkeypatch.setattr(metrics, "record_managed_config_applied", boom)
    result, _ = _auth_token(MACHINE_ARGS + ["--agent", "claude-code"])
    assert result.exit_code == 0
    assert result.stdout == "tok-123\n"


def test_token_is_printed_when_ucode_home_is_not_writable(
    metrics_recorder, procs, tmp_path, monkeypatch
):
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x", encoding="utf-8")
    monkeypatch.setattr(config_io, "APP_DIR", blocker / ".ucode")  # mkdir under a file fails
    result, _ = _auth_token(MACHINE_ARGS + ["--agent", "codex"])
    assert result.exit_code == 0
    assert result.stdout == "tok-123\n"
    assert _applied(metrics_recorder) == []


def test_stamp_file_is_written_under_ucode_home(metrics_recorder, procs, _ucode_home):
    _auth_token(MACHINE_ARGS + ["--agent", "codex"])
    stamp = json.loads((_ucode_home / direct_launch.STAMP_FILE_NAME).read_text(encoding="utf-8"))
    assert stamp["codex"] == [{"pid": 101, "start": "5551"}]


def test_claude_machine_helper_names_the_machine_scope():
    machine = claude_agent._api_key_helper(
        WORKSPACE, profile=None, use_pat=False, custom_oauth=None, machine_scope_agent="claude-code"
    )
    user = claude_agent._api_key_helper(WORKSPACE, profile=None, use_pat=False, custom_oauth=None)
    assert "--config-scope machine" in machine
    assert "--agent claude-code" in machine
    assert "--config-scope" not in user


def test_codex_machine_helper_names_the_machine_scope():
    machine = codex_agent.render_overlay(WORKSPACE, machine_scope_agent="codex")
    user = codex_agent.render_overlay(WORKSPACE)
    name = codex_agent.CODEX_MODEL_PROVIDER_NAME
    machine_args = machine["model_providers"][name]["auth"]["args"]
    user_args = user["model_providers"][name]["auth"]["args"]
    assert machine_args[machine_args.index("--config-scope") + 1] == "machine"
    assert machine_args[machine_args.index("--agent") + 1] == "codex"
    assert "--config-scope" not in user_args


@pytest.mark.parametrize("command", ["claude", "codex"])
def test_ug_launch_sets_the_marker_on_the_child_env(monkeypatch, command):
    # Set first so monkeypatch restores the variable after the root callback writes it.
    monkeypatch.setenv(UCODE_LAUNCHED_BY_UG_ENV_VAR, "0")
    seen = {}

    def fake_launch(*_args, **_kwargs):
        seen["marker"] = os.environ.get(UCODE_LAUNCHED_BY_UG_ENV_VAR)

    with _launch_policy_patches(None) as calls:
        calls["launch"].side_effect = fake_launch
        runner.invoke(app, [command])
    assert seen.get("marker") == "1"


@pytest.mark.parametrize(("tool", "helper_agent"), [("claude", "claude-code"), ("codex", "codex")])
def test_bare_ug_launch_counts_once_and_its_child_helper_does_not(
    metrics_recorder, procs, monkeypatch, tool, helper_agent
):
    # Bare `ug` launches the managed default agent through _launch_managed_default, which the
    # root callback's subcommand check does not see; the child's machine helper must not count.
    monkeypatch.setenv(UCODE_LAUNCHED_BY_UG_ENV_VAR, "0")
    managed = {"default_agent": tool, "enabled_agents": {tool: {}}}
    monkeypatch.setattr("ucode.cli.install_databricks_cli", lambda *a, **k: None)
    monkeypatch.setattr("ucode.cli.refresh_managed_config", lambda state, **k: (managed, False))
    child = {}

    def fake_agent(*_args, **_kwargs):
        child["marker"] = os.environ.get(UCODE_LAUNCHED_BY_UG_ENV_VAR)
        # The agent's own startup helper call, under ug's machine-wide file.
        child["helper"] = CliRunner().invoke(app, MACHINE_ARGS + ["--agent", helper_agent])

    with _launch_policy_patches(managed) as calls:
        calls["launch"].side_effect = fake_agent
        result = runner.invoke(app, [])
    assert result.exit_code == 0, result.output
    assert child["marker"] == "1"
    assert child["helper"].exit_code == 0 and child["helper"].stdout == "token\n"
    applied = _applied(metrics_recorder)
    assert len(applied) == 1
    assert "launch" not in applied[0][3]


def test_launch_tool_sets_the_marker_before_the_agent_starts(monkeypatch):
    monkeypatch.setenv(UCODE_LAUNCHED_BY_UG_ENV_VAR, "0")
    seen = {}

    def fake_start_agent(tool, **_kwargs):
        seen["marker"] = os.environ.get(UCODE_LAUNCHED_BY_UG_ENV_VAR)
        raise RuntimeError("stop here")

    monkeypatch.setattr(metrics, "start_agent", fake_start_agent)
    # _launch_tool reports the error and exits 1.
    with pytest.raises(typer.Exit):
        cli_mod._launch_tool("codex", cast(typer.Context, None))
    assert seen["marker"] == "1"


def test_launch_tool_leaves_the_marker_off_for_other_agents(monkeypatch):
    monkeypatch.delenv(UCODE_LAUNCHED_BY_UG_ENV_VAR, raising=False)

    def fake_start_agent(tool, **_kwargs):
        raise RuntimeError("stop here")

    monkeypatch.setattr(metrics, "start_agent", fake_start_agent)
    # _launch_tool reports the error and exits 1.
    with pytest.raises(typer.Exit):
        cli_mod._launch_tool("gemini", cast(typer.Context, None))
    assert UCODE_LAUNCHED_BY_UG_ENV_VAR not in os.environ


def _fake_ps(monkeypatch, out=None, raises=None):
    """No /proc, and ``ps`` answers with ``out`` (or raises); returns the list of ps calls."""
    calls = []

    def run(argv, **_kwargs):
        calls.append(argv)
        if raises is not None:
            raise raises
        return direct_launch.subprocess.CompletedProcess(argv, 0, stdout=out)

    monkeypatch.setattr(direct_launch, "_has_proc", lambda: False)
    monkeypatch.setattr(direct_launch.subprocess_cross_os, "run", run)
    return calls


def test_ps_table_parses_macos_output(monkeypatch):
    out = (
        "    7  4242 Mon Dec 28 13:33:01 2026     /bin/zsh\n"
        " 4242     1 Mon Dec 28 13:30:00 2026     /Applications/Claude Code/bin/claude\n"
        "garbage line\n"
    )
    _fake_ps(monkeypatch, out)
    assert direct_launch._read_ps_table() == {
        7: ("zsh", 4242, "Mon Dec 28 13:33:01 2026"),
        4242: ("claude", 1, "Mon Dec 28 13:30:00 2026"),
    }


def test_macos_five_hop_walk_makes_one_ps_call(monkeypatch):
    rows = [(10, 11, "sh"), (11, 12, "sh"), (12, 13, "make"), (13, 14, "bash"), (14, 15, "sh")]
    rows.append((15, 1, "/usr/local/bin/codex"))
    out = "".join(f"{pid} {ppid} Mon Dec 28 13:33:01 2026 {comm}\n" for pid, ppid, comm in rows)
    calls = _fake_ps(monkeypatch, out)
    monkeypatch.setattr(direct_launch.os, "getppid", lambda: 10)
    assert direct_launch.session_mark() == {"pid": 15, "start": "Mon Dec 28 13:33:01 2026"}
    assert calls == [["ps", "-A", "-o", "pid=,ppid=,lstart=,comm="]]


def test_macos_ps_timeout_falls_back_to_the_day_key(monkeypatch, _ucode_home):
    calls = _fake_ps(monkeypatch, raises=direct_launch.subprocess.TimeoutExpired("ps", 1))
    monkeypatch.setattr(direct_launch.os, "getppid", lambda: 10)
    assert direct_launch.session_mark() is None
    assert direct_launch.claim_first_call("codex") is True
    stamp = json.loads((_ucode_home / direct_launch.STAMP_FILE_NAME).read_text(encoding="utf-8"))
    assert stamp["codex"] == [{"day": date.today().isoformat()}]
    assert len(calls) == 2  # one ps call per session_mark, never one per hop


def test_ps_table_on_this_box_finds_a_real_parent():
    table = direct_launch._read_ps_table()
    assert table is not None and table[os.getpid()][1] == os.getppid()


_LAUNCH_COMMANDS = sorted(
    name
    for name in cast(click.Group, typer.main.get_command(app)).commands
    if TOOL_ALIASES.get(name) in {"claude", "codex"}
)


def test_every_claude_and_codex_launch_command_is_covered():
    # Other TOOL_ALIASES names (claude-code, ...) are `--agent` values, not launch commands.
    assert _LAUNCH_COMMANDS == ["claude", "codex"]


@pytest.mark.parametrize("alias", _LAUNCH_COMMANDS)
def test_root_callback_sets_the_marker_for_every_claude_and_codex_alias(monkeypatch, alias):
    # `--help` stops at the subcommand, after the root callback has run for it.
    monkeypatch.setenv(UCODE_LAUNCHED_BY_UG_ENV_VAR, "0")
    with _launch_policy_patches(None):
        runner.invoke(app, [alias, "--help"])
    assert os.environ.get(UCODE_LAUNCHED_BY_UG_ENV_VAR) == "1"


def test_root_callback_leaves_the_marker_off_for_other_commands(monkeypatch):
    monkeypatch.delenv(UCODE_LAUNCHED_BY_UG_ENV_VAR, raising=False)
    with _launch_policy_patches(None):
        runner.invoke(app, ["auth-token", "--help"])
    assert UCODE_LAUNCHED_BY_UG_ENV_VAR not in os.environ
