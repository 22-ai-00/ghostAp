"""Regression tests for executable resolution under minimal service PATH."""

from __future__ import annotations

import os
import stat
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from src.acp.freehand_selection import _query_freehand_cli_models
from src.acp.helper import is_programming_tool_available
from src.acp.providers import CodexACPProvider
from src.acp.sync_adapter import _auto_update_agent, _update_attempted
from src.acp.tool_telemetry import _run_agy_slash_probe
from src.agent_session.agy_cli import AGYCLIConfig, SyncAGYCLISession
from src.agent_session.claude_cli import ClaudeCLIConfig, SyncClaudeCLISession
from src.agent_session.codex_cli import CodexCLIConfig, SyncCodexCLISession
from src.utils.env import build_clean_env, resolve_executable
from src.workflow_engine.bridge import RuntimeBridge
from src.workflow_engine.tool_registry import (
    _discover_acp_tools,
    _discover_tool_capabilities,
)


def _make_executable(directory: Path, name: str, script: str = "#!/bin/sh\nexit 0\n") -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / name
    target.write_text(script, encoding="utf-8")
    target.chmod(target.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return target


def _set_minimal_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> tuple[Path, Path]:
    """Point HOME to an isolated dir and shrink PATH to /usr/bin:/bin."""
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    minimal_path = str(tmp_path / "empty-bin")
    Path(minimal_path).mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", minimal_path)
    return home, Path(minimal_path)


def test_resolve_executable_finds_user_fallback_dirs_under_minimal_path(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    home, _ = _set_minimal_env(monkeypatch, tmp_path)
    local_bin = home / ".local" / "bin"
    npm_bin = home / ".npm-global" / "bin"
    fake_claude = _make_executable(npm_bin, "fake-claude-bin")
    fake_agy = _make_executable(local_bin, "fake-agy-bin")

    assert resolve_executable("fake-claude-bin") == str(fake_claude)
    assert resolve_executable("fake-agy-bin") == str(fake_agy)
    assert resolve_executable("   ") is None
    assert resolve_executable("definitely-missing-ghostap-bin") is None


def test_resolve_executable_preserves_explicit_path_precedence(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    home, primary_bin = _set_minimal_env(monkeypatch, tmp_path)
    primary = _make_executable(primary_bin, "tool-x")
    _make_executable(home / ".local" / "bin", "tool-x")

    assert resolve_executable("tool-x") == str(primary)


def test_resolve_executable_supports_homebrew_fallback_via_build_clean_env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _, minimal_bin = _set_minimal_env(monkeypatch, tmp_path)
    brew_bin = tmp_path / "opt-homebrew-bin"
    brew_claude = _make_executable(brew_bin, "ghostap-brew-claude")

    monkeypatch.setattr(
        "src.utils.env.build_clean_env",
        lambda base=None: {"PATH": f"{minimal_bin}{os.pathsep}{brew_bin}"},
    )

    assert resolve_executable("ghostap-brew-claude") == str(brew_claude)


def test_resolve_executable_handles_single_arg_which_mocks() -> None:
    assert resolve_executable("claude", which_fn=lambda _cmd: None) is None
    assert (
        resolve_executable(
            "claude",
            which_fn=lambda cmd: f"/mock/{cmd}" if cmd == "claude" else None,
        )
        == "/mock/claude"
    )


def test_resolve_executable_with_base_env_does_not_leak_os_environ(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    leaked_dir = tmp_path / "leaked-bin"
    _make_executable(leaked_dir, "ghostap-env-leak-test")
    monkeypatch.setenv("PATH", str(leaked_dir))

    isolated_home = tmp_path / "isolated-home"
    isolated_home.mkdir()
    isolated_env = {"PATH": str(tmp_path / "empty-bin"), "HOME": str(isolated_home)}

    assert resolve_executable("ghostap-env-leak-test", base_env=isolated_env) is None
    local_bin_tool = _make_executable(isolated_home / ".local" / "bin", "ghostap-env-leak-test")
    assert resolve_executable("ghostap-env-leak-test", base_env=isolated_env) == str(local_bin_tool)


def test_resolve_executable_skips_second_lookup_when_path_unchanged(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _, minimal_bin = _set_minimal_env(monkeypatch, tmp_path)
    calls: list[tuple[str, str | None]] = []

    def _recording_which(cmd: str, path: str | None = None) -> str | None:
        calls.append((cmd, path))
        return None

    monkeypatch.setattr(
        "src.utils.env.build_clean_env",
        lambda base=None: {"PATH": str(minimal_bin)},
    )

    assert resolve_executable("missing-cmd", which_fn=_recording_which) is None
    assert calls == [("missing-cmd", None)]


def test_cli_sessions_resolve_binaries_under_minimal_path(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    home, _ = _set_minimal_env(monkeypatch, tmp_path)
    npm_bin = home / ".npm-global" / "bin"
    local_bin = home / ".local" / "bin"
    _make_executable(npm_bin, "ghostap-test-claude")
    _make_executable(local_bin, "ghostap-test-codex-w")
    _make_executable(local_bin, "ghostap-test-agy")
    _make_executable(local_bin, "ghostap-test-agy-b")

    claude_session = SyncClaudeCLISession(
        cwd=str(tmp_path),
        config=ClaudeCLIConfig(command="ghostap-test-claude"),
    )
    session_id = claude_session.start()
    assert session_id

    missing_claude = SyncClaudeCLISession(
        cwd=str(tmp_path),
        config=ClaudeCLIConfig(command="ghostap-missing-claude"),
    )
    with pytest.raises(RuntimeError, match="未找到 Claude CLI 可执行文件"):
        missing_claude.start()

    codex_session = SyncCodexCLISession(
        cwd=str(tmp_path),
        config=CodexCLIConfig(command="ghostap-test-codex-w"),
    )
    codex_session._ensure_session_ready(codex_session._module_hooks().which)

    missing_codex = SyncCodexCLISession(
        cwd=str(tmp_path),
        config=CodexCLIConfig(command="ghostap-missing-codex-w"),
    )
    with pytest.raises(RuntimeError, match="未找到 Codex CLI 可执行文件"):
        missing_codex._ensure_session_ready(missing_codex._module_hooks().which)

    for cmd in ("ghostap-test-agy", "ghostap-test-agy-b"):
        agy_session = SyncAGYCLISession(
            cwd=str(tmp_path),
            config=AGYCLIConfig(command=cmd),
        )
        agy_session._ensure_session_ready(agy_session._module_hooks().which)

    missing_agy = SyncAGYCLISession(
        cwd=str(tmp_path),
        config=AGYCLIConfig(command="ghostap-missing-agy"),
    )
    with pytest.raises(RuntimeError, match="未找到 AGY CLI 可执行文件"):
        missing_agy._ensure_session_ready(missing_agy._module_hooks().which)


def test_is_programming_tool_available_resolves_cli_under_minimal_path(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    home, _ = _set_minimal_env(monkeypatch, tmp_path)
    _make_executable(home / ".npm-global" / "bin", "ghostap-test-claude")

    with (
        patch(
            "src.acp.helper.get_providers",
            return_value={"claude": SimpleNamespace(check_availability=lambda: False)},
        ),
        patch(
            "src.agent_session.backend_resolver.cli_command_for_agent",
            return_value="ghostap-test-claude",
        ),
    ):
        assert is_programming_tool_available("claude") is True

    with (
        patch(
            "src.acp.helper.get_providers",
            return_value={"claude": SimpleNamespace(check_availability=lambda: False)},
        ),
        patch(
            "src.agent_session.backend_resolver.cli_command_for_agent",
            return_value="ghostap-missing-claude",
        ),
    ):
        assert is_programming_tool_available("claude") is False


def test_codex_provider_fallback_resolves_npx_under_minimal_path(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    home, _ = _set_minimal_env(monkeypatch, tmp_path)
    provider = object.__new__(CodexACPProvider)
    _make_executable(home / ".npm-global" / "bin", "npx")

    assert provider._fallback_available() is True


def test_freehand_model_probe_resolves_binary_under_minimal_path(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    home, _ = _set_minimal_env(monkeypatch, tmp_path)
    fake_freehand = _make_executable(home / ".local" / "bin", "freehand")
    fake_proc = SimpleNamespace(returncode=0, stdout="m1  (Model 1)\n", stderr="")

    with patch("src.acp.freehand_selection.subprocess.run", return_value=fake_proc) as run_mock:
        models = _query_freehand_cli_models(timeout=1.0)

    assert models == [("m1", "Model 1")]
    assert run_mock.call_args.args[0] == [str(fake_freehand), "models"]
    assert run_mock.call_args.kwargs["env"]["PATH"] == build_clean_env()["PATH"]


def test_tool_telemetry_probe_resolves_agy_under_minimal_path(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    home, _ = _set_minimal_env(monkeypatch, tmp_path)
    fake_agy = _make_executable(home / ".local" / "bin", "agy")
    fake_proc = SimpleNamespace(returncode=0, stdout="", stderr="")

    with patch("src.acp.tool_telemetry.subprocess.run", return_value=fake_proc) as run_mock:
        _run_agy_slash_probe("/usage", cwd=str(tmp_path), timeout_s=1.0, command="agy")

    assert run_mock.call_args.args[0][0] == str(fake_agy)


def test_workflow_bridge_and_registry_resolve_under_minimal_path(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    home, _ = _set_minimal_env(monkeypatch, tmp_path)
    fake_node = _make_executable(home / ".npm-global" / "bin", "node")
    fake_claude = _make_executable(home / ".local" / "bin", "ghostap-wf-claude")

    with patch(
        "src.workflow_engine.bridge.subprocess.run",
        return_value=SimpleNamespace(returncode=0, stdout="v22.1.0\n", stderr=""),
    ) as run_mock:
        assert RuntimeBridge.check_node_available() is True
    assert run_mock.call_args.args[0] == [str(fake_node), "--version"]

    with (
        patch(
            "src.acp.providers.get_providers",
            return_value={"claude": SimpleNamespace(check_availability=lambda: False)},
        ),
        patch(
            "src.agent_session.backend_resolver.cli_command_for_agent",
            return_value="ghostap-wf-claude",
        ),
    ):
        tools = _discover_acp_tools(require_available=True)
        caps = _discover_tool_capabilities()

    assert "claude" in tools
    assert caps["claude"].available is True
    assert Path(str(fake_claude)).is_file()


def test_auto_update_agent_resolves_binary_and_passes_clean_env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    home, _ = _set_minimal_env(monkeypatch, tmp_path)
    fake_cmd = _make_executable(home / ".npm-global" / "bin", "ghostap-update-tool")
    _update_attempted.discard("ghostap-update-tool")
    run_mock = MagicMock(return_value=SimpleNamespace(returncode=0, stdout="ok", stderr=""))

    try:
        with (
            patch(
                "src.acp.sync_adapter.get_settings",
                return_value=SimpleNamespace(acp_auto_update=True, acp_auto_update_timeout=5),
            ),
            patch("src.acp.sync_adapter.subprocess.run", run_mock),
        ):
            assert _auto_update_agent("ghostap-update-tool") is True
    finally:
        _update_attempted.discard("ghostap-update-tool")

    assert run_mock.call_args.args[0] == [str(fake_cmd), "update"]
    assert run_mock.call_args.kwargs["env"]["PATH"] == build_clean_env()["PATH"]
