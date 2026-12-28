"""`ug configure --global --mdm` fails with EXIT_DESKTOP when Desktop provisioning fails."""

import plistlib
import re
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest
from typer.testing import CliRunner

from ucode import cli, managed_files, metrics, published_agent_config
from ucode.agents.desktop import mdm
from ucode.agents.desktop import setup as desktop_setup

WORKSPACE = "https://workspace.example"
ROOT = Path(__file__).parent.parent


def _applied(recorder) -> list[dict]:
    return [p[3] for p in recorder.pending if p[1] == metrics.MANAGED_CONFIG_APPLIED]


@pytest.fixture
def merge_run(monkeypatch, tmp_path, metrics_recorder):
    """A `configure --global` merge where Claude Code's file is written, then Desktop runs."""
    settings = tmp_path / "claude-settings.json"
    monkeypatch.setattr(cli.sys, "platform", "darwin")
    monkeypatch.setattr(desktop_setup.sys, "platform", "darwin")
    monkeypatch.setattr(cli, "install_databricks_cli", lambda: None)
    monkeypatch.setattr(published_agent_config, "sign_in", lambda *a, **kw: "token")
    monkeypatch.setattr(published_agent_config, "fetch_published", lambda *a, **kw: None)

    def configure_workspace(*args, **kwargs):
        settings.write_text('{"configured": true}')
        desktop_setup.configure_claude_desktop({"workspace": WORKSPACE})
        return 0

    monkeypatch.setattr(cli, "_configure_workspace_command", configure_workspace)

    def run(*flags):
        return CliRunner().invoke(
            cli.app, ["configure", "--agents", "claude", "--workspace", WORKSPACE, *flags]
        )

    return run, settings


@pytest.mark.parametrize(
    "reason",
    ["Could not update Desktop plugin: sudo failed", "Could not read workspace configuration: 503"],
    ids=["failed-publication", "config-fetch-error"],
)
def test_mdm_desktop_failure_exits_with_the_desktop_code(monkeypatch, merge_run, reason):
    run, settings = merge_run
    monkeypatch.setattr(mdm, "configure", Mock(side_effect=RuntimeError(reason)))
    result = run("--global", "--mdm")
    assert result.exit_code == published_agent_config.EXIT_DESKTOP, result.output
    output = " ".join(result.output.split())
    assert f"Claude Desktop MDM provisioning failed: {reason}" in output
    assert settings.read_text() == '{"configured": true}'  # earlier settings stay applied
    assert not managed_files.machine_wide_only()


@pytest.mark.parametrize("flags", [["--global"], ["--user"], []])
def test_desktop_failure_without_mdm_only_warns(monkeypatch, merge_run, flags):
    run, _settings = merge_run
    monkeypatch.setattr(mdm, "configure", Mock(side_effect=RuntimeError("publication failed")))
    monkeypatch.setattr(desktop_setup, "_configure_claude_desktop_user_level", Mock())
    result = run(*flags)
    assert result.exit_code == 0, result.output
    if "--global" in flags:
        assert "Could not configure Claude Desktop: publication failed" in result.output


def test_mdm_success_exits_zero(monkeypatch, merge_run):
    run, _settings = merge_run
    monkeypatch.setattr(mdm, "configure", Mock())
    assert run("--global", "--mdm").exit_code == 0


@pytest.mark.parametrize("failed", [False, True])
def test_configure_counts_desktop_outcome(monkeypatch, merge_run, metrics_recorder, failed):
    run, _settings = merge_run
    monkeypatch.setattr(
        mdm, "configure", Mock(side_effect=RuntimeError("boom") if failed else None)
    )
    run("--global", "--mdm")
    applied = _applied(metrics_recorder)
    assert len(applied) == 1
    assert applied[0]["agent"] == "claude-desktop"
    assert applied[0]["config_scope"] == "machine"
    assert applied[0]["outcome"] == ("failed" if failed else "applied")
    assert applied[0]["cache_hit"] is False


def test_launch_counter_has_no_outcome(metrics_recorder):
    metrics.record_managed_config_applied(agent="claude", config_scope="user", cache_hit=True)
    assert "outcome" not in _applied(metrics_recorder)[0]


# The scripts' own exit handling.


def _hook(monkeypatch, event, *, ug_policy):
    import json

    monkeypatch.setattr(mdm, "policy_is_ug", lambda: ug_policy)
    monkeypatch.setattr(
        "ucode.agents.desktop.cowork_hooks.hook_output", lambda *a, **k: {}, raising=True
    )
    return CliRunner().invoke(
        cli.app,
        ["cowork-hook", "--host", WORKSPACE, "--server", "a=https://x.invalid/mcp"],
        input=json.dumps({"hook_event_name": event}),
    )


@pytest.mark.parametrize(
    ("event", "ug_policy", "count"),
    [
        ("SessionStart", True, 1),
        ("SessionStart", False, 0),
        ("UserPromptSubmit", True, 0),
        ("Stop", True, 0),
    ],
)
def test_cowork_hook_counts_session_start_with_ug_policy(
    monkeypatch, metrics_recorder, event, ug_policy, count
):
    assert _hook(monkeypatch, event, ug_policy=ug_policy).exit_code == 0
    applied = _applied(metrics_recorder)
    assert len(applied) == count
    for labels in applied:
        assert (labels["agent"], labels["config_scope"]) == ("claude-desktop", "machine")


def test_policy_is_ug_reads_the_installed_plist(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "darwin")
    policy = tmp_path / "policy.plist"
    monkeypatch.setattr(mdm, "POLICY_PATH", policy)
    assert mdm.policy_is_ug() is False
    policy.write_bytes(plistlib.dumps({"inferenceCredentialHelper": "/other/helper"}))
    assert mdm.policy_is_ug() is False
    policy.write_bytes(plistlib.dumps({"inferenceCredentialHelper": str(mdm.MDM_ROOT / "ug")}))
    assert mdm.policy_is_ug() is True


def test_windows_script_passes_the_desktop_exit_code_through():
    # pwsh is not available on every runner; windows-provision.Tests.ps1 covers it where it is.
    text = (ROOT / "scripts/mdm/windows-provision.ps1").read_text()
    code = published_agent_config.EXIT_DESKTOP
    assert f"$desktopExit = {code}" in text
    assert re.search(r"-ne \$desktopExit\) \{ throw", text)
    assert re.search(r"if \(\$configureExit -eq \$desktopExit\) \{[^}]*exit \$desktopExit", text)
    # The exit comes after the aliases and before the completion record.
    assert text.index("exit $desktopExit") < text.index("provisioned.json")
    assert text.index("Update-AgentProfile $text $block") < text.index("exit $desktopExit")


@pytest.fixture
def published_run(monkeypatch, tmp_path, metrics_recorder):
    """The stored-config path: a published config is fetched, Claude Code's file is written."""

    settings = tmp_path / "claude-settings.json"
    monkeypatch.setattr(cli.sys, "platform", "darwin")
    monkeypatch.setattr(desktop_setup.sys, "platform", "darwin")
    monkeypatch.setattr(cli, "current_os", lambda: managed_files.OS.MACOS)
    monkeypatch.setattr(cli, "_require_shared_installation", lambda: None)
    monkeypatch.setattr(cli, "install_databricks_cli", lambda **_k: None)
    monkeypatch.setattr(cli, "install_tool_binary", lambda *_a, **_k: True)
    monkeypatch.setattr(cli.claude_agent, "auto_configuration_enabled", lambda: True)
    monkeypatch.setattr(published_agent_config, "sign_in", lambda *a, **k: "token")
    monkeypatch.setattr(
        published_agent_config,
        "fetch_published",
        lambda *a, **k: {"enabled_agents": [{"agent": "CODING_AGENT_CLAUDE_CODE", "config": {}}]},
    )
    monkeypatch.setattr(published_agent_config, "check_privileges", lambda: None)
    monkeypatch.setattr(
        published_agent_config, "run", lambda **_k: settings.write_text('{"configured": true}')
    )

    def run(workspace=WORKSPACE, *flags):
        return CliRunner().invoke(
            cli.app, ["configure", "--agent", "claude", "--workspace", workspace, *flags]
        )

    return run, settings


@pytest.mark.parametrize("mdm_flag", [True, False])
def test_published_config_desktop_failure(monkeypatch, published_run, metrics_recorder, mdm_flag):
    run, settings = published_run
    monkeypatch.setattr(mdm, "configure", Mock(side_effect=RuntimeError("publish failed")))
    result = run(WORKSPACE, "--global", *(["--mdm"] if mdm_flag else []))
    assert result.exit_code == (published_agent_config.EXIT_DESKTOP if mdm_flag else 0), (
        result.output
    )
    assert settings.read_text() == '{"configured": true}'
    assert [a["outcome"] for a in _applied(metrics_recorder)] == ["failed"]
    if mdm_flag:
        assert "publish failed" in " ".join(result.output.split())


def test_shared_host_is_unsupported(monkeypatch, merge_run, metrics_recorder):
    run, _settings = merge_run
    monkeypatch.setattr(mdm, "validate_mdm_execution", lambda: None)
    monkeypatch.setattr(managed_files, "managed_settings_skipped", lambda: False)

    def configure_workspace(*args, **kwargs):
        desktop_setup.configure_claude_desktop({"workspace": "https://shared.example?w=123"})
        return 0

    monkeypatch.setattr(cli, "_configure_workspace_command", configure_workspace)
    result = run("--global", "--mdm")
    assert result.exit_code == 0, result.output
    assert "dedicated workspace hostname" in " ".join(result.output.split())
    assert [a["outcome"] for a in _applied(metrics_recorder)] == ["unsupported"]


@pytest.mark.parametrize("state", [{"use_pat": True}, {"custom_oauth": True}])
def test_pat_and_custom_oauth_are_unsupported(monkeypatch, merge_run, metrics_recorder, state):
    run, _settings = merge_run

    def configure_workspace(*args, **kwargs):
        desktop_setup.configure_claude_desktop({"workspace": WORKSPACE, **state})
        return 0

    monkeypatch.setattr(cli, "_configure_workspace_command", configure_workspace)
    result = run("--global", "--mdm")
    assert result.exit_code == 0, result.output
    assert "PAT/custom OAuth" in " ".join(result.output.split())
    assert [a["outcome"] for a in _applied(metrics_recorder)] == ["unsupported"]
