"""Regression tests for safe startup failure classification and surfacing."""

from __future__ import annotations

import json
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from src.acp.startup_utils import (
    RetryPlan,
    SessionStartupCoordinator,
    SessionStartupRequest,
    StartupBackend,
    StartupFatalError,
)
from src.card.ui_text import UI_TEXT
from src.feishu.handler_context import HandlerContext
from src.feishu.handlers.programming import AGYModeHandler
from src.feishu.handlers.system import SystemHandler
from src.mode import InteractionMode
from src.project.manager import ProjectManager
from src.utils.errors import classify_startup_failure_reason, classify_timeout


def _make_context(tmp_path, agy_manager=None) -> tuple[HandlerContext, ProjectManager]:
    storage = tmp_path / "projects.json"
    projects = ProjectManager(str(storage))
    root = tmp_path / "repo"
    root.mkdir(exist_ok=True)
    _, _, project = projects.create_project("demo", "demo", str(root), "chat-1")
    assert project is not None

    backend_names = (
        "coco",
        "claude",
        "claude_w",
        "aiden",
        "codex",
        "codex_w",
        "gemini",
        "traex",
        "grok",
        "dsh",
        "agy",
        "agy_b",
        "freehand",
    )
    managers = {name: MagicMock() for name in backend_names}
    if agy_manager is not None:
        managers["agy"] = agy_manager
    mode_manager = MagicMock()
    mode_manager.get_mode.return_value = InteractionMode.SMART
    for name in backend_names:
        getattr(mode_manager, f"is_{name}_mode").return_value = False
    context_manager = MagicMock()
    context_manager.store.get.return_value = None

    ctx = HandlerContext(
        settings=SimpleNamespace(
            acp_startup_timeout=5.0,
            thread_programming_enabled=False,
            default_reply_mode="direct",
            card=SimpleNamespace(delivery_api_timeout=1.0),
            coco_execution_timeout=30.0,
            claude_execution_timeout=30.0,
        ),
        api_client_factory=MagicMock(),
        message_callback=MagicMock(),
        coco_manager=managers["coco"],
        claude_manager=managers["claude"],
        claude_w_manager=managers["claude_w"],
        aiden_manager=managers["aiden"],
        codex_manager=managers["codex"],
        codex_w_manager=managers["codex_w"],
        gemini_manager=managers["gemini"],
        traex_manager=managers["traex"],
        grok_manager=managers["grok"],
        dsh_manager=managers["dsh"],
        agy_manager=managers["agy"],
        agy_b_manager=managers["agy_b"],
        freehand_manager=managers["freehand"],
        intent_recognizer=MagicMock(),
        scheduler=MagicMock(),
        project_manager=projects,
        message_mapper=MagicMock(),
        message_linker=MagicMock(),
        mode_manager=mode_manager,
        context_manager=context_manager,
        deep_engine_manager=MagicMock(),
        progress_reporter=MagicMock(),
        spec_engine_manager=MagicMock(),
        spec_reporter=MagicMock(),
        thread_manager=MagicMock(),
        image_handler_factory=MagicMock(),
        managers=managers,
    )
    return ctx, projects


def _card_dict(raw: str) -> dict:
    return json.loads(raw)


def test_classify_import_error_direct_and_chained_hides_paths() -> None:
    direct = ImportError(
        "cannot import name 'resolve_executable' from 'src.utils.env' (/secret/path/env.py)"
    )
    reason = classify_startup_failure_reason(direct, tool_name="AGY")
    assert reason == "检测到本地代码或依赖已变更，运行中服务模块不一致，请执行 ./restart.sh 重启本地服务后重试"
    assert "/secret/path" not in reason

    wrapped = StartupFatalError("startup failed")
    wrapped.__cause__ = direct
    assert classify_startup_failure_reason(wrapped, tool_name="AGY") == reason


def test_classify_timeout_direct_and_chained() -> None:
    assert classify_startup_failure_reason(TimeoutError("boom"), tool_name="AGY") == "AGY 会话启动超时，请重试"

    wrapped = RuntimeError("启动 AGY 会话失败")
    wrapped.__cause__ = TimeoutError("deadline")
    assert classify_startup_failure_reason(wrapped, tool_name="AGY") == "AGY 会话启动超时，请重试"
    assert classify_startup_failure_reason(wrapped) == "ACP 会话启动超时，请重试"


def test_classify_missing_executable_sanitizes_full_path() -> None:
    plain = RuntimeError("未找到 AGY CLI 可执行文件: agy")
    assert (
        classify_startup_failure_reason(plain, tool_name="AGY")
        == "未找到 AGY 可执行文件（agy），请检查 CLI 安装与 PATH 环境后重试"
    )

    with_path = RuntimeError("未找到 AGY CLI 可执行文件: /private/bin/agy")
    reason = classify_startup_failure_reason(with_path, tool_name="AGY")
    assert reason == "未找到 AGY 可执行文件（agy），请检查 CLI 安装与 PATH 环境后重试"
    assert "/private/bin" not in reason

    detected = RuntimeError("未检测到 claude CLI 可执行文件")
    assert (
        classify_startup_failure_reason(detected, tool_name="Claude")
        == "未找到 Claude 可执行文件（claude），请检查 CLI 安装与 PATH 环境后重试"
    )

    not_found_path = RuntimeError("`codex-acp` was not found in PATH")
    assert (
        classify_startup_failure_reason(not_found_path, tool_name="Codex")
        == "未找到 Codex 可执行文件（codex-acp），请检查 CLI 安装与 PATH 环境后重试"
    )

    generic_enoent = RuntimeError("No such file or directory")
    assert (
        classify_startup_failure_reason(generic_enoent, tool_name="AGY")
        == "未找到 AGY 可执行文件，请检查 CLI 安装与 PATH 环境后重试"
    )

    fnf = FileNotFoundError("missing cwd")
    assert (
        classify_startup_failure_reason(fnf, tool_name="AGY")
        == "未找到 AGY 可执行文件或工作目录不存在，请检查 CLI 安装与项目路径后重试"
    )


def test_classify_permission_invalid_model_and_unclassified() -> None:
    assert (
        classify_startup_failure_reason(PermissionError("denied"), tool_name="AGY")
        == "AGY 启动权限不足，请检查 CLI 可执行权限或项目目录权限后重试"
    )
    assert (
        classify_startup_failure_reason(ValueError("invalid AGY model selection: bad"), tool_name="AGY")
        == "AGY 模型配置无效或不受支持，请返回模型选择重新选择"
    )
    assert classify_startup_failure_reason(RuntimeError("activation exploded"), tool_name="AGY") is None


def test_classify_handles_exception_chain_cycles() -> None:
    a = RuntimeError("outer")
    b = RuntimeError("inner")
    a.__cause__ = b
    b.__cause__ = a
    assert classify_startup_failure_reason(a, tool_name="AGY") is None


def test_startup_coordinator_preserves_timeout_cause() -> None:
    class _TimeoutSession:
        def __init__(self, **_kwargs) -> None:
            pass

        def start(self, startup_timeout: float = 60) -> str:
            del startup_timeout
            raise TimeoutError("backend timed out")

        def describe_agent(self) -> str:
            return "timeout-test-session"

        def close(self) -> None:
            pass

    coordinator = SessionStartupCoordinator(
        manager_agent_type="agy",
        session_telemetry=MagicMock(),
        sync_acp_session_cls=_TimeoutSession,
        get_settings_fn=lambda: SimpleNamespace(),
        sleep_fn=lambda _s: None,
    )
    request = SessionStartupRequest(
        key="chat\x1fproj\x1f",
        cwd="/tmp",
        startup_timeout=5.0,
        project_id="proj",
        session_id=None,
        effective_agent_type="agy",
        model_name="gemini-4-neon/high",
        retries=2,
        deadline_monotonic=time.monotonic() + 30.0,
    )
    with pytest.raises(RuntimeError) as exc_info:
        coordinator._start_backend_with_retry(
            request=request,
            backend=StartupBackend.ACP,
            cwd="/tmp",
            retry_plan=RetryPlan(attempts=2, startup_timeout=5.0),
            deadline=request.deadline_monotonic or (time.monotonic() + 30.0),
        )

    assert isinstance(exc_info.value.__cause__, TimeoutError)
    assert classify_timeout(exc_info.value) is True
    assert classify_startup_failure_reason(exc_info.value, tool_name="AGY") == "AGY 会话启动超时，请重试"


def test_enter_mode_silent_records_clears_and_isolates_failures(tmp_path) -> None:
    manager = MagicMock()
    ctx, projects = _make_context(tmp_path, agy_manager=manager)
    project = projects.get_project_for_chat("demo", "chat-1")
    assert project is not None
    handler = AGYModeHandler(ctx)
    handler.reply_text = MagicMock()
    handler.send_error_card = MagicMock()
    handler.add_reaction = MagicMock()
    handler.record_mode_transition = MagicMock()
    handler.get_working_dir = MagicMock(return_value=project.root_path)

    # 1. ImportError on chat-1/demo/t1
    manager.ensure_session.side_effect = ImportError(
        "cannot import name 'resolve_executable' from 'src.utils.env' (/secret/env.py)"
    )
    assert handler.enter_mode("m1", "chat-1", silent=True, project=project, thread_id="t1") is False

    # 2. TimeoutError on chat-1/demo/t2 (isolated from t1)
    manager.ensure_session.side_effect = TimeoutError("slow")
    assert handler.enter_mode("m2", "chat-1", silent=True, project=project, thread_id="t2") is False

    # 3. Missing CLI on chat-2/demo/None
    manager.ensure_session.side_effect = RuntimeError("未找到 AGY CLI 可执行文件: /usr/local/bin/agy")
    assert handler.enter_mode("m3", "chat-2", silent=True, project=project) is False

    assert (
        handler.consume_last_enter_mode_failure("chat-1", project_id="demo", thread_id="t1")
        == "检测到本地代码或依赖已变更，运行中服务模块不一致，请执行 ./restart.sh 重启本地服务后重试"
    )
    assert handler.consume_last_enter_mode_failure("chat-1", project_id="demo", thread_id="t1") is None
    assert (
        handler.consume_last_enter_mode_failure("chat-1", project_id="demo", thread_id="t2")
        == "AGY 会话启动超时，请重试"
    )
    assert (
        handler.consume_last_enter_mode_failure("chat-2", project_id="demo")
        == "未找到 AGY 可执行文件（agy），请检查 CLI 安装与 PATH 环境后重试"
    )

    # 4. Invalid project path
    orig_validate = projects.validate_project_path
    projects.validate_project_path = MagicMock(return_value=(False, "missing dir"))
    assert handler.enter_mode("m4", "chat-1", silent=True, project=project) is False
    assert (
        handler.consume_last_enter_mode_failure("chat-1", project_id="demo")
        == "项目路径无效，请检查项目目录后重试"
    )
    projects.validate_project_path = orig_validate

    # 5. Subsequent success clears stale failure reason
    manager.ensure_session.side_effect = TimeoutError("stale")
    assert handler.enter_mode("m5", "chat-1", silent=True, project=project) is False
    manager.ensure_session.side_effect = None
    manager.ensure_session.return_value = SimpleNamespace(session_id="sess-ok", message_count=0)
    assert handler.enter_mode("m6", "chat-1", silent=True, project=project) is True
    assert handler.consume_last_enter_mode_failure("chat-1", project_id="demo") is None

    # 6. Auto-created project records under both concrete project_id and None
    manager.ensure_session.side_effect = TimeoutError("auto-create-timeout")
    assert handler.enter_mode("m7", "chat-1", silent=True, project=None) is False
    assert (
        handler.consume_last_enter_mode_failure("chat-1", project_id=None)
        == "AGY 会话启动超时，请重试"
    )
    assert (
        handler.consume_last_enter_mode_failure("chat-1", project_id="demo")
        == "AGY 会话启动超时，请重试"
    )


def test_activate_acp_selection_surfaces_restart_hint_for_real_handler(tmp_path) -> None:
    manager = MagicMock()
    manager.get_session.return_value = None
    manager.ensure_session.side_effect = ImportError(
        "cannot import name 'resolve_executable' from 'src.utils.env' (/secret/path/env.py)"
    )
    ctx, projects = _make_context(tmp_path, agy_manager=manager)
    project = projects.get_project_for_chat("demo", "chat-1")
    assert project is not None

    agy_handler = AGYModeHandler(ctx)
    agy_handler.send_error_card = MagicMock()
    agy_handler.reply_text = MagicMock()
    ctx.handlers["agy"] = agy_handler

    system = SystemHandler(ctx)
    system.update_card = MagicMock(return_value=True)
    system.reply_error = MagicMock()
    ctx.scheduler.submit.side_effect = lambda _spec, callback: callback(None)

    system._activate_acp_selection(
        "om-1",
        "chat-1",
        "agy",
        "gemini-pro-orchestrator/gemini-4-neon:xhigh/gemini-4-neon:high",
        project,
        explicit_card=True,
        model_group="gemini-pro-orchestrator",
        model_profile="xhigh",
        model_effort="high",
        planner_model="gemini-4-neon",
        executor_model="gemini-4-neon",
    )

    assert len(system.update_card.call_args_list) == 2
    failed_card = _card_dict(system.update_card.call_args_list[-1].args[1])
    rendered = json.dumps(failed_card, ensure_ascii=False)
    assert failed_card["header"]["template"] == "orange"
    assert "./restart.sh" in rendered
    assert "/secret/path" not in rendered
    assert UI_TEXT["system_acp_activation_failed_safe"] not in rendered
    system.reply_error.assert_not_called()


def test_activate_acp_selection_surfaces_restart_hint_on_replace_session_error(tmp_path) -> None:
    live_session = SimpleNamespace(_model_name="old-model", _is_agy_cli_session=False)
    manager = MagicMock()
    manager.get_session.return_value = live_session
    manager.replace_session.side_effect = ImportError(
        "cannot import name 'resolve_executable' from 'src.utils.env' (/secret/path/env.py)"
    )
    ctx, projects = _make_context(tmp_path, agy_manager=manager)
    project = projects.get_project_for_chat("demo", "chat-1")
    assert project is not None

    agy_handler = AGYModeHandler(ctx)
    ctx.handlers["agy"] = agy_handler

    system = SystemHandler(ctx)
    system.update_card = MagicMock(return_value=True)
    system.reply_error = MagicMock()
    ctx.scheduler.submit.side_effect = lambda _spec, callback: callback(None)

    system._activate_acp_selection(
        "om-2",
        "chat-1",
        "agy",
        "gemini-pro-orchestrator/gemini-4-neon:xhigh/gemini-4-neon:high",
        project,
        explicit_card=True,
        model_group="gemini-pro-orchestrator",
        model_profile="xhigh",
        model_effort="high",
        planner_model="gemini-4-neon",
        executor_model="gemini-4-neon",
    )

    assert len(system.update_card.call_args_list) == 2
    failed_card = _card_dict(system.update_card.call_args_list[-1].args[1])
    rendered = json.dumps(failed_card, ensure_ascii=False)
    assert failed_card["header"]["template"] == "orange"
    assert "./restart.sh" in rendered
    assert "/secret/path" not in rendered
    system.reply_error.assert_not_called()


def test_activate_acp_selection_keeps_safe_fallback_for_mock_handler(tmp_path) -> None:
    ctx, projects = _make_context(tmp_path)
    project = projects.get_project_for_chat("demo", "chat-1")
    assert project is not None

    mock_handler = MagicMock()
    mock_handler.current_model = "old"
    mock_handler.enter_mode.return_value = False
    mock_handler._get_session_manager.return_value.get_session.return_value = None
    ctx.handlers["agy"] = mock_handler

    system = SystemHandler(ctx)
    system.update_card = MagicMock(return_value=True)
    system.reply_error = MagicMock()
    ctx.scheduler.submit.side_effect = lambda _spec, callback: callback(None)

    system._activate_acp_selection(
        "om-3",
        "chat-1",
        "agy",
        "gemini-4-neon/high",
        project,
        explicit_card=True,
        model_group="gemini-4-neon",
        model_profile=None,
        model_effort="high",
    )

    assert len(system.update_card.call_args_list) == 2
    failed_card = _card_dict(system.update_card.call_args_list[-1].args[1])
    rendered = json.dumps(failed_card, ensure_ascii=False)
    assert UI_TEXT["system_acp_activation_failed_safe"] in rendered


def test_handle_message_recovery_appends_classified_failure_reason(tmp_path) -> None:
    manager = MagicMock()
    manager.get_session.return_value = None
    manager.ensure_session.side_effect = ImportError(
        "cannot import name 'resolve_executable' from 'src.utils.env' (/secret/env.py)"
    )
    ctx, projects = _make_context(tmp_path, agy_manager=manager)
    project = projects.get_project_for_chat("demo", "chat-1")
    assert project is not None

    handler = AGYModeHandler(ctx)
    handler.reply_text = MagicMock()
    handler.send_error_card = MagicMock()
    handler.get_working_dir = MagicMock(return_value=project.root_path)

    handler.handle_message("om-msg", "chat-1", "hello", project=project)

    handler.reply_text.assert_called_once()
    sent_text = handler.reply_text.call_args.args[1]
    assert UI_TEXT["mode_session_fail_msg"].format(name="AGY", cmd="agy") in sent_text
    assert "原因：检测到本地代码或依赖已变更，运行中服务模块不一致，请执行 ./restart.sh 重启本地服务后重试" in sent_text
    assert "/secret/env.py" not in sent_text
