"""Regression suite for multi-day/multi-week long-horizon execution hardening."""

from __future__ import annotations

import json
import os
import threading
import time
from concurrent.futures import Future
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

import src.card.programming_adapter as programming_adapter
from src.acp.continuation import (
    PromptContinuationResult,
    run_prompt_with_continuation,
)
from src.acp.execution_windows import (
    UNLIMITED_EXECUTION_WINDOWS_BACKSTOP,
    resolve_configured_execution_windows,
    run_prompt_across_execution_windows,
)
from src.acp.finalization import (
    FINALIZATION_COMPLETE_MARKER,
    run_prompt_with_finalization,
)
from src.acp.manager import ACPSessionManager
from src.acp.models import (
    ACPEvent,
    ACPEventType,
    PlanEntryInfo,
    PlanInfo,
    PromptResult,
    ToolCallInfo,
)
from src.acp.outcome import PromptOutcome, classify_prompt_result
from src.acp.sync_adapter import SyncACPSession
from src.agent_session.agy_cli import (
    AGYCLIConfig,
    SyncAGYCLISession,
    _parse_agy_update_steps_plan,
)
from src.agent_session.cli_base import _BaseCLISession, _CLIModuleHooks
from src.agent_session.process_cleanup import (
    _has_live_descendants_from_proc,
    _has_live_descendants_from_ps,
    has_live_descendant_processes,
)
from src.card.delivery.engine import CardDelivery
from src.card.programming_adapter import (
    ProgrammingCardSession,
    build_programming_metadata,
)
from src.card.session import CardSession
from src.card.session.config import SessionConfig
from src.config.settings import UNLIMITED_EXECUTION_TIMEOUT_BACKSTOP_S, Settings
from src.deep_engine.engine import DeepEngine, EngineRunState
from src.feishu.handlers.programming_support import _configured_execution_timeout
from src.project.mapper import MessageLinker, MessageProjectMapper
from src.thread.manager import _DEFAULT_TTL, ThreadContextManager
from src.workflow_engine.executor import _resolve_workflow_idle_timeout_s


class _FakeCardClient:
    def create_card(
        self,
        chat_id,
        card_json,
        *,
        reply_to=None,
        reply_in_thread=None,
        idempotency_key=None,
    ):
        del chat_id, card_json, reply_to, reply_in_thread, idempotency_key
        return "om_msg_1", "card_1"

    def update_card(self, card_id, card_json, *, sequence=0) -> None:
        del card_id, card_json, sequence
        return None

    def update_element(self, card_id, element_id, content, *, sequence=0) -> None:
        del card_id, element_id, content, sequence
        return None


# ---------------------------------------------------------------------------
# 1. dsh-ray incident reproduction: finalization handoff -> INCOMPLETE -> Window 2
# ---------------------------------------------------------------------------


def test_dsh_ray_finalization_without_completion_marker_rolls_over_and_reapplies_settings(
    tmp_path: Path,
) -> None:
    class _WindowSession:
        def __init__(self, session_id: str, behavior: str) -> None:
            self.session_id = session_id
            self.behavior = behavior
            self._force_dead = False
            self.calls: list[str] = []

        def send_prompt(
            self,
            text: str,
            on_event=None,
            timeout=None,
            idle_timeout=None,
            **kwargs,
        ) -> PromptResult:
            del on_event, timeout, idle_timeout, kwargs
            self.calls.append(text)
            if self.behavior == "window1":
                if len(self.calls) == 1:
                    raise TimeoutError("window 1 primary deadline")
                return PromptResult(
                    stop_reason="end_turn",
                    text="已完成 issue #10 问题一和问题三，问题二待下一窗口继续收尾",
                    plan=None,
                    modified_files={"part1.py"},
                )
            return PromptResult(
                stop_reason="end_turn",
                text="已完成全部问题二修复并全量回归通过",
                plan=PlanInfo(entries=[PlanEntryInfo(content="all", status="completed")]),
                modified_files={"part2.py"},
            )

    w1_session = _WindowSession("sid-dsh-1", "window1")
    w2_session = _WindowSession("sid-dsh-1", "window2")
    applied_runtime: list[tuple[object, object, str]] = []

    from tests.test_programming_response import _make_handler

    handler = _make_handler()
    handler._apply_saved_runtime_settings = (  # type: ignore[method-assign]
        lambda session, project, chat_id: applied_runtime.append(
            (session, project, chat_id)
        )
    )
    project = SimpleNamespace(project_id="proj-1", path=str(tmp_path), acp_tool="agy")

    def _execute(session: _WindowSession, prompt: str):
        return run_prompt_with_continuation(
            session,
            prompt,
            timeout_s=120,
            finalization_reserve_s=30,
        )

    def _resume(retired: _WindowSession, provider_sid: str) -> _WindowSession:
        assert retired is w1_session
        assert provider_sid == "sid-dsh-1"
        handler._apply_saved_runtime_settings(w2_session, project, "chat-1")
        return w2_session

    execution = run_prompt_across_execution_windows(
        w1_session,
        "完整修复 issue #10 所有问题并验证",
        max_windows=0,
        execute_window=_execute,
        resume_window=_resume,
    )

    assert execution.assessment.outcome is PromptOutcome.COMPLETED
    assert execution.execution_windows == 2
    assert execution.window_limit_reached is False
    assert execution.result.modified_files == {"part1.py", "part2.py"}
    assert applied_runtime == [(w2_session, project, "chat-1")]


# ---------------------------------------------------------------------------
# 2. FINALIZATION_COMPLETE_MARKER strips cleanly and avoids extra window
# ---------------------------------------------------------------------------


def test_finalization_completion_marker_strips_marker_and_completes_without_rollover() -> None:
    class _MarkedCompleteSession:
        def __init__(self) -> None:
            self.session_id = "sid-marked"
            self._force_dead = False
            self.calls = 0

        def send_prompt(
            self,
            text: str,
            on_event=None,
            timeout=None,
            idle_timeout=None,
            **kwargs,
        ) -> PromptResult:
            del text, on_event, timeout, idle_timeout, kwargs
            self.calls += 1
            if self.calls == 1:
                raise TimeoutError("primary budget used up right before reply")
            return PromptResult(
                stop_reason="end_turn",
                text=f"全部修复和验证均已结束。\n{FINALIZATION_COMPLETE_MARKER}",
                terminal_text=f"全部修复和验证均已结束。\n{FINALIZATION_COMPLETE_MARKER}",
                terminal_text_tracked=True,
                modified_files={"app.py"},
            )

    resumed_calls: list[str] = []
    session = _MarkedCompleteSession()

    execution = run_prompt_across_execution_windows(
        session,
        "fix and verify",
        max_windows=0,
        execute_window=lambda s, p: run_prompt_with_continuation(
            s,
            p,
            timeout_s=120,
            finalization_reserve_s=30,
        ),
        resume_window=lambda old, sid: resumed_calls.append(sid) or old,
    )

    assert execution.assessment.outcome is PromptOutcome.COMPLETED
    assert execution.entered_finalization is True
    assert execution.execution_windows == 1
    assert resumed_calls == []
    assert FINALIZATION_COMPLETE_MARKER not in execution.result.text
    assert FINALIZATION_COMPLETE_MARKER not in execution.result.terminal_text
    assert execution.result.text == "全部修复和验证均已结束。"


# ---------------------------------------------------------------------------
# 3. Retired-window non-terminal tool settlement & bounded tool history
# ---------------------------------------------------------------------------


def test_retired_window_tool_calls_settled_and_history_bounded() -> None:
    w1_tools = [
        ToolCallInfo(
            id="t-old-done",
            title="OldTool",
            kind="execute",
            status="completed",
            full_content={"huge": "x" * 1000},
        ),
        ToolCallInfo(
            id="t-hanging",
            title="RunTest",
            kind="execute",
            status="in_progress",
            content="running suite",
            full_content="heavy raw output",
            subagent_states=(
                {"id": "child-running", "status": "running"},
                {"id": "child-done", "status": "completed"},
            ),
        ),
        *[
            ToolCallInfo(
                id=f"w1-tc-{i}",
                title="Echo",
                kind="execute",
                status="completed",
            )
            for i in range(600)
        ],
    ]
    w1_result = PromptResult(
        stop_reason="end_turn",
        text="checkpoint",
        plan=PlanInfo(entries=[PlanEntryInfo(content="pending step", status="in_progress")]),
        tool_calls=w1_tools,
        tool_results=[f"w1-res-{i}" for i in range(300)],
        modified_files={"a.py"},
    )
    w1_exec = PromptContinuationResult(
        result=w1_result,
        assessment=classify_prompt_result(w1_result),
        automatic_continuations=0,
        entered_finalization=True,
    )

    w2_result = PromptResult(
        stop_reason="end_turn",
        text="finished",
        plan=PlanInfo(entries=[PlanEntryInfo(content="pending step", status="completed")]),
        tool_calls=[
            ToolCallInfo(
                id="w2-final",
                title="FinalCheck",
                kind="execute",
                status="completed",
            )
        ],
        tool_results=["w2-res-final"],
        modified_files={"b.py"},
    )
    w2_exec = PromptContinuationResult(
        result=w2_result,
        assessment=classify_prompt_result(w2_result),
        automatic_continuations=0,
        entered_finalization=False,
    )

    queue = [w1_exec, w2_exec]
    execution = run_prompt_across_execution_windows(
        SimpleNamespace(session_id="sid-bound"),
        "long task",
        max_windows=0,
        execute_window=lambda _s, _p: queue.pop(0),
        resume_window=lambda old, _sid: old,
    )

    assert execution.assessment.outcome is PromptOutcome.COMPLETED
    assert execution.assessment.incomplete_tool_calls == 0
    assert len(execution.result.tool_calls) == 512
    assert len(execution.result.tool_results) == 256
    assert execution.result.tool_calls[-1].id == "w2-final"
    assert execution.result.tool_results[-1] == "w2-res-final"

    from src.acp.execution_windows import _settle_retired_window_tool_calls

    settled = _settle_retired_window_tool_calls([w1_tools[1]])
    assert settled[0].status == "failed"
    assert settled[0].full_content is None
    assert settled[0].subagent_states == (
        {"id": "child-running", "status": "cancelled"},
        {"id": "child-done", "status": "completed"},
    )


# ---------------------------------------------------------------------------
# 4. Early idle recovery + open-tool idle extension (SyncACPSession & _BaseCLISession)
# ---------------------------------------------------------------------------


def test_early_idle_timeout_recovers_in_window_up_to_cap_then_finalizes() -> None:
    class _EarlyIdleSession:
        def __init__(self, fail_times: int) -> None:
            self.fail_times = fail_times
            self.calls: list[tuple[str, float | int | None]] = []
            self._force_dead = False

        def send_prompt(
            self,
            text: str,
            on_event=None,
            timeout=None,
            idle_timeout=None,
        ) -> PromptResult:
            del on_event, idle_timeout
            self.calls.append((text, timeout))
            if len(self.calls) <= self.fail_times:
                raise TimeoutError("ACP prompt 空闲超时 (120s 无活动, idle_timeout=120s)")
            if "[GhostAP 运行时收尾指令]" in text:
                return PromptResult(
                    stop_reason="end_turn",
                    text=f"收尾完成\n{FINALIZATION_COMPLETE_MARKER}",
                )
            return PromptResult(stop_reason="end_turn", text="in-window recovered ok")

    recoveries: list[str] = []
    finalizations: list[str] = []
    clock = iter([100.0, 220.0])

    with patch("src.acp.finalization._monotonic", side_effect=lambda: next(clock), create=True):
        s1 = _EarlyIdleSession(fail_times=1)
        r1 = run_prompt_with_finalization(
            s1,
            "run huge test suite",
            timeout_s=600,
            finalization_reserve_s=60,
            idle_timeout_s=120,
            on_idle_recovery_start=lambda: recoveries.append("recovered"),
            on_finalization_start=lambda: finalizations.append("finalized"),
        )

    assert r1.text == "in-window recovered ok"
    assert len(s1.calls) == 2
    assert "恢复" in s1.calls[1][0]
    assert recoveries == ["recovered"]
    assert finalizations == []

    # 3 consecutive idle timeouts: 2 early recoveries -> 3rd triggers finalization
    clock2 = iter([100.0, 200.0, 300.0, 400.0])
    recoveries.clear()
    finalizations.clear()
    with patch("src.acp.finalization._monotonic", side_effect=lambda: next(clock2), create=True):
        s2 = _EarlyIdleSession(fail_times=3)
        r2 = run_prompt_with_finalization(
            s2,
            "run huge test suite",
            timeout_s=600,
            finalization_reserve_s=60,
            idle_timeout_s=120,
            on_idle_recovery_start=lambda: recoveries.append("recovered"),
            on_finalization_start=lambda: finalizations.append("finalized"),
        )

    assert len(recoveries) == 2
    assert finalizations == ["finalized"]
    assert "[GhostAP 运行时收尾指令]" in s2.calls[-1][0]
    assert FINALIZATION_COMPLETE_MARKER in r2.text


def test_sync_acp_session_extends_idle_limit_only_when_tool_is_open() -> None:
    def _run_with_open_tool(*, leave_open: bool) -> PromptResult:
        sess = object.__new__(SyncACPSession)
        sess._closed = False
        sess._force_dead = False
        sess._loop = MagicMock()
        sess._timeout = 1200.0
        sess._idle_timeout = 60.0
        sess.message_count = 0
        sess.last_query = ""
        sess.last_active = 100.0
        sess._start_watchdog = lambda: None
        sess.cancel = lambda *args, **kwargs: True

        captured_on_event: list = []

        class _FakeInnerSession:
            def has_active_swarm_sync(self) -> bool:
                return False

        sess._acp_session = _FakeInnerSession()

        class _FakeFuture:
            def __init__(self, current_time: list[float]) -> None:
                self.polls = 0
                self._done = False
                self._current_time = current_time

            def done(self) -> bool:
                return self._done

            def cancel(self) -> bool:
                return True

            def result(self, timeout=None):
                del timeout
                self.polls += 1
                if self.polls == 1:
                    self._current_time[0] = 100.0
                    captured_on_event[0](
                        ACPEvent(
                            event_type=ACPEventType.TOOL_CALL_START,
                            tool_call=ToolCallInfo(
                                id="tc-long-1",
                                title="vitest",
                                kind="execute",
                                status="in_progress",
                            ),
                        )
                    )
                    if not leave_open:
                        captured_on_event[0](
                            ACPEvent(
                                event_type=ACPEventType.TOOL_CALL_DONE,
                                tool_call=ToolCallInfo(
                                    id="tc-long-1",
                                    title="vitest",
                                    kind="execute",
                                    status="completed",
                                ),
                            )
                        )
                    self._current_time[0] = 220.0
                    raise TimeoutError("poll timeout")
                self._done = True
                return PromptResult(stop_reason="end_turn", text="finished after tool")

        current_time = [100.0]
        fake_future = _FakeFuture(current_time)

        async def _fake_prompt(text, on_event=None, **_kwargs):
            del text
            captured_on_event.append(on_event)
            return PromptResult(stop_reason="end_turn")

        sess._acp_session.prompt = _fake_prompt

        def _capture_call(coro, loop):
            del loop
            captured_on_event.append(coro.cr_frame.f_locals["on_event"])
            coro.close()
            return fake_future

        with (
            patch(
                "src.acp.sync_adapter.asyncio.run_coroutine_threadsafe",
                side_effect=_capture_call,
            ),
            patch(
                "src.acp.sync_adapter.time.time",
                side_effect=lambda: current_time[0],
            ),
        ):
            return sess.send_prompt("run tests", timeout=1200.0, idle_timeout=60.0)

    res_open = _run_with_open_tool(leave_open=True)
    assert res_open.text == "finished after tool"

    from src.acp.finalization import _is_idle_timeout_signal

    with pytest.raises(TimeoutError) as exc_info:
        _run_with_open_tool(leave_open=False)
    assert "空闲超时" in str(exc_info.value.__cause__ or "")
    assert _is_idle_timeout_signal(None, exc_info.value) is True
    assert _is_idle_timeout_signal(None, TimeoutError("stream deadline")) is False


def test_cli_base_watchdog_extends_idle_when_open_tool_exists() -> None:
    read_fd, write_fd = os.pipe()
    read_stream = os.fdopen(read_fd, "r", encoding="utf-8", closefd=True)
    write_stream = os.fdopen(write_fd, "w", encoding="utf-8", closefd=True)

    tool_done_ready = threading.Event()

    class _FakeProc:
        def __init__(self) -> None:
            self.pid = 424242
            self.stdout = read_stream
            self.stderr = None
            self.stdin = None
            self.returncode = 0
            self._exited = False

        def poll(self):
            return 0 if self._exited else None

        def wait(self, timeout=None) -> int:
            del timeout
            return 0

    fake_proc = _FakeProc()

    class _MinimalCLI(_BaseCLISession):
        def _module_hooks(self) -> _CLIModuleHooks:
            return _CLIModuleHooks(
                popen=lambda *args, **kwargs: fake_proc,
                which=lambda cmd: cmd,
                terminate_and_reap=lambda *args, **kwargs: True,
                terminate_grace_s=0.1,
                logger=MagicMock(),
            )

        def _build_args(self, text: str, resumed: bool) -> list[str]:
            del text, resumed
            return ["fake-cli"]

        def _consume_stdout_line(self, line: str, output_chunks, emit) -> str:
            payload = json.loads(line)
            if payload["type"] == "tool_start":
                emit(
                    ACPEvent(
                        event_type=ACPEventType.TOOL_CALL_START,
                        tool_call=ToolCallInfo(
                            id="cli-tc-1",
                            title="vitest",
                            kind="execute",
                            status="in_progress",
                        ),
                    )
                )
            elif payload["type"] == "tool_done":
                emit(
                    ACPEvent(
                        event_type=ACPEventType.TOOL_CALL_DONE,
                        tool_call=ToolCallInfo(
                            id="cli-tc-1",
                            title="vitest",
                            kind="execute",
                            status="completed",
                        ),
                    )
                )
                output_chunks.append("done")
                tool_done_ready.set()
            return ""

        def _handle_process_exit(self, *, rc, out, err, state, backend_error, on_event):
            del rc, err, state, backend_error, on_event
            return PromptResult(stop_reason="end_turn", text=out)

    session = _MinimalCLI("/tmp", SimpleNamespace(command="fake-cli"))

    fake_clock = [1000.0]

    def _writer() -> None:
        write_stream.write(json.dumps({"type": "tool_start"}) + "\n")
        write_stream.flush()
        time.sleep(0.05)
        # Advance past 60s idle timeout while tool is open; watchdog must NOT kill process.
        fake_clock[0] = 1150.0
        time.sleep(0.15)
        write_stream.write(json.dumps({"type": "tool_done"}) + "\n")
        write_stream.flush()
        tool_done_ready.wait(timeout=2.0)
        fake_proc._exited = True
        write_stream.close()

    thread = threading.Thread(target=_writer, daemon=True)
    thread.start()

    with (
        patch("src.agent_session.cli_base.time.monotonic", side_effect=lambda: fake_clock[0]),
        patch(
            "src.agent_session.cli_base.has_live_descendant_processes",
            return_value=False,
        ),
        patch(
            "src.agent_session.cli_base.emit_referenced_changed_local_image_events",
            create=True,
        ),
    ):
        result = session.send_prompt("run long command", timeout=1800, idle_timeout=60)

    thread.join(timeout=2.0)
    assert result.stop_reason == "end_turn"
    assert result.text == "done"


# ---------------------------------------------------------------------------
# 5. Cross-platform process descendant probe (Linux /proc & Darwin / POSIX ps)
# ---------------------------------------------------------------------------


def test_has_live_descendant_processes_proc_and_ps_cross_platform(
    tmp_path: Path,
) -> None:
    def _write_proc_entry(pid: int, name: str, state: str, ppid: int, pgrp: int) -> None:
        p = tmp_path / str(pid)
        p.mkdir()
        (p / "stat").write_text(f"{pid} ({name}) {state} {ppid} {pgrp} 0 0", encoding="ascii")

    _write_proc_entry(100, "agy", "S", 1, 100)
    assert _has_live_descendants_from_proc(100, process_group_id=100, proc_root=tmp_path) is False

    # Zombie child must be ignored
    _write_proc_entry(200, "vitest", "Z", 100, 100)
    assert _has_live_descendants_from_proc(100, process_group_id=100, proc_root=tmp_path) is False

    # Live grandchild via ppid chain -> True
    _write_proc_entry(201, "sh", "S", 100, 999)
    _write_proc_entry(301, "node worker", "R", 201, 999)
    assert _has_live_descendants_from_proc(100, process_group_id=None, proc_root=tmp_path) is True

    # macOS / POSIX /bin/ps parser: zombie Z+ ignored, live child detected
    zombie_ps = SimpleNamespace(
        returncode=0,
        stdout="  100     1   100 S+\n  200   100   100 Z+\n",
    )
    with patch("src.agent_session.process_cleanup.subprocess.run", return_value=zombie_ps):
        assert _has_live_descendants_from_ps(100, process_group_id=100) is False

    live_ps = SimpleNamespace(
        returncode=0,
        stdout="  100     1   100 S\n  250   100   100 S\n",
    )
    with patch("src.agent_session.process_cleanup.subprocess.run", return_value=live_ps):
        assert _has_live_descendants_from_ps(100, process_group_id=100) is True

    assert has_live_descendant_processes(0) is False
    assert has_live_descendant_processes(-1) is False
    assert has_live_descendant_processes(True) is False  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 6. SyncAGYCLISession update_steps PlanInfo extraction
# ---------------------------------------------------------------------------


def test_agy_cli_update_steps_emits_plan_update_and_preserves_plan_on_timeout() -> None:
    plan = _parse_agy_update_steps_plan(
        {
            "parameters": json.dumps(
                {
                    "steps": [
                        {"title": "Implement core", "status": "done"},
                        {"title": "Run full suite", "status": "in_progress"},
                        {"title": "Deploy", "status": "pending"},
                    ]
                }
            )
        }
    )
    assert plan is not None
    assert [(e.content, e.status) for e in plan.entries] == [
        ("Implement core", "completed"),
        ("Run full suite", "in_progress"),
        ("Deploy", "pending"),
    ]

    sess = SyncAGYCLISession("/tmp", AGYCLIConfig())
    sess._reset_turn_tracking()
    events: list[ACPEvent] = []
    chunks: list[str] = []

    step_event = {
        "type": "step_update",
        "step_type": "tool",
        "step_index": 3,
        "state": "RUNNING",
        "tool_name": "update_steps",
        "tool_info": {
            "args": {
                "steps": [
                    {"title": "Fix bug", "status": "done"},
                    {"title": "Verify build", "status": "in_progress"},
                ]
            }
        },
    }
    sess._consume_stdout_line(json.dumps(step_event), chunks, events.append)

    plan_events = [ev for ev in events if ev.event_type is ACPEventType.PLAN_UPDATE]
    assert len(plan_events) == 1
    assert plan_events[0].plan is not None
    assert plan_events[0].plan.entries[1].status == "in_progress"

    normal_res = sess._handle_process_exit(
        rc=0,
        out="partial work",
        err="",
        state="exit",
        backend_error="",
        on_event=events.append,
    )
    assert normal_res.plan is not None
    assert classify_prompt_result(normal_res).outcome is PromptOutcome.INCOMPLETE

    # Also verify _send_prompt_once attaches _turn_plan when base class returns timeout result
    sess2 = SyncAGYCLISession("/tmp", AGYCLIConfig())

    def _fake_base_send_prompt_once(self_arg, *args, **kwargs):
        del args, kwargs
        self_arg._turn_plan = PlanInfo(
            entries=[PlanEntryInfo(content="Remaining step", status="pending")]
        )
        return PromptResult(stop_reason="timeout", text="❌ AGY 空闲超时")

    with patch.object(_BaseCLISession, "_send_prompt_once", _fake_base_send_prompt_once):
        timeout_res = sess2._send_prompt_once("do long task", timeout=60)

    assert timeout_res.plan is not None
    assert timeout_res.plan.entries[0].status == "pending"
    assert classify_prompt_result(timeout_res).outcome is PromptOutcome.INCOMPLETE


# ---------------------------------------------------------------------------
# 7. ACPSessionManager busy protection, 30d TTLs/touch, ticker & transcript cap
# ---------------------------------------------------------------------------


def test_acp_session_manager_never_evicts_busy_or_unlimited_timeout_sessions() -> None:
    mgr = ACPSessionManager("agy", session_timeout=60)
    key = mgr._session_key("chat-1", "proj-1")

    busy_session = SimpleNamespace(
        session_id="sid-busy",
        last_active=time.time() - 7200,
        _force_dead=False,
        active_prompt_generation=lambda: 7,
        is_server_running=MagicMock(return_value=False),
        is_server_healthy=MagicMock(return_value=False),
        close=MagicMock(),
    )
    mgr._sessions[key] = busy_session  # type: ignore[assignment]

    assert mgr.get_session("chat-1", project_id="proj-1") is busy_session
    busy_session.is_server_running.assert_not_called()

    ensured = mgr.ensure_session("chat-1", cwd="/tmp", project_id="proj-1")
    assert ensured is busy_session
    busy_session.is_server_healthy.assert_not_called()

    # Future or live _proc also counts as busy
    fut: Future = Future()
    assert ACPSessionManager._is_session_busy(SimpleNamespace(_active_prompt_future=fut)) is True
    assert (
        ACPSessionManager._is_session_busy(
            SimpleNamespace(_proc=SimpleNamespace(pid=999, poll=lambda: None))
        )
        is True
    )
    # MagicMock should NOT produce false positives
    assert ACPSessionManager._is_session_busy(MagicMock()) is False

    # Unlimited session_timeout=0 disables idle eviction even when not busy
    unlimited_mgr = ACPSessionManager("coco", session_timeout=0)
    idle_session = SimpleNamespace(
        session_id="sid-idle-forever",
        last_active=time.time() - 999999,
        _force_dead=False,
        is_server_running=MagicMock(return_value=True),
        is_server_healthy=MagicMock(return_value=True),
        close=MagicMock(),
    )
    k2 = unlimited_mgr._session_key("chat-1", "proj-1")
    unlimited_mgr._sessions[k2] = idle_session  # type: ignore[assignment]
    assert unlimited_mgr.get_session("chat-1", project_id="proj-1") is idle_session


def test_30_day_ttl_and_touch_refresh_across_mapper_linker_and_thread_manager() -> None:
    mapper = MessageProjectMapper()
    linker = MessageLinker()
    tm = ThreadContextManager(cleanup_interval=0)

    assert mapper._ttl == 30 * 86400
    assert linker._ttl == 30 * 86400
    assert _DEFAULT_TTL == 30 * 86400
    assert tm._ttl == 30 * 86400

    mapper.register("m-1", "proj-a")
    linker.register_origin("m-origin", chat_id="chat-1")
    linker.link_reply("m-origin", "m-reply")
    ctx = tm.register("thread-root-1", "chat-1", "proj-a")

    # Backdate internal timestamps, then refresh via touch()
    mapper._map["m-1"] = ("proj-a", time.time() - mapper._ttl + 5)
    orig_rec, _ = linker._origins["m-origin"]
    linker._origins["m-origin"] = (orig_rec, time.time() - linker._ttl + 5)
    ctx.last_active = time.time() - tm._ttl + 5

    assert mapper.touch("m-1") is True
    assert mapper._map["m-1"][1] > time.time() - 5
    assert mapper.get_project_id("m-1") == "proj-a"

    assert linker.touch("m-reply") is True
    assert linker._origins["m-origin"][1] > time.time() - 5
    assert linker.query("m-reply") is not None

    assert tm.touch("thread-root-1") is True
    assert ctx.last_active > time.time() - 5
    tm.close()


def test_programming_card_adaptive_ticker_backoff_and_bounded_main_transcript(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _FakeCardClient()
    metadata = build_programming_metadata("codex")
    card_session = CardSession(
        chat_id="chat-card",
        config=SessionConfig(
            metadata=metadata,
            reply_to="msg-orig",
            sync_delivery=True,
        ),
        delivery=CardDelivery(client),
        session_id="long-horizon-card-test",
    )
    prog = ProgrammingCardSession(card_session, base_metadata=metadata)

    now = time.monotonic()
    prog._last_content_activity_at = now
    assert prog._effective_ticker_min_interval(now) == pytest.approx(5.0)
    assert prog._effective_ticker_min_interval(now + 310.0) == pytest.approx(20.0)
    assert prog._effective_ticker_min_interval(now + 1900.0) == pytest.approx(60.0)

    # New content event resets backoff to 5s
    prog._last_content_activity_at = now - 2000.0
    assert prog._effective_ticker_min_interval(now) == pytest.approx(60.0)
    prog._on_event_unfenced(
        ACPEvent(event_type=ACPEventType.TEXT_CHUNK, text="fresh progress")
    )
    assert prog._effective_ticker_min_interval(time.monotonic()) == pytest.approx(5.0)

    # Bounded _main_text_transcript preserving _trusted_final_answer:*
    monkeypatch.setattr(programming_adapter, "_MAX_MAIN_TRANSCRIPT_CHARS", 100)
    prog._main_text_transcript.clear()
    prog._record_main_text("b1", "A" * 60)
    prog._record_main_text("_trusted_final_answer:1", "TRUSTED_FINAL_ANSWER_" + "X" * 40)
    prog._record_main_text("b2", "B" * 60)
    prog._record_main_text("b3", "C" * 50)

    ids = [eid for eid, _ in prog._main_text_transcript]
    assert "_trusted_final_answer:1" in ids
    assert "b1" not in ids
    assert "b2" not in ids
    assert ids[-1] == "b3"
    non_trusted_total = sum(
        len(txt)
        for eid, txt in prog._main_text_transcript
        if not eid.startswith("_trusted_final_answer:")
    )
    assert non_trusted_total <= 100

    # Oversized single latest non-trusted block front-trims with ellipsis
    prog._record_main_text("b3", "D" * 200)
    latest_id, latest_text = prog._main_text_transcript[-1]
    assert latest_id == "b3"
    assert latest_text.startswith("…")
    assert len(latest_text) == 100
    assert any(eid == "_trusted_final_answer:1" for eid, _ in prog._main_text_transcript)


# ---------------------------------------------------------------------------
# 8. Unlimited timeout & window settings/engine resolution smoke tests
# ---------------------------------------------------------------------------


def test_unlimited_timeout_and_window_resolution_across_engines(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert resolve_configured_execution_windows(SimpleNamespace(programming_max_execution_windows=0)) == 0
    assert resolve_configured_execution_windows(SimpleNamespace()) == 1
    assert UNLIMITED_EXECUTION_WINDOWS_BACKSTOP == 360

    zero_timeout_settings = SimpleNamespace(coco_execution_timeout=0, claude_execution_timeout=0)
    assert _configured_execution_timeout(zero_timeout_settings, is_coco=True) == UNLIMITED_EXECUTION_TIMEOUT_BACKSTOP_S
    assert _configured_execution_timeout(zero_timeout_settings, is_coco=False) == UNLIMITED_EXECUTION_TIMEOUT_BACKSTOP_S

    # Workflow idle timeout resolves to 0 when call_timeout_s <= 0 and idle not explicitly set
    wf_default = Settings(_env_file=None, workflow_agent_call_timeout_s=0)
    monkeypatch.setattr("src.config.get_settings", lambda: wf_default)
    assert _resolve_workflow_idle_timeout_s() == 0
    wf_explicit = Settings(_env_file=None, workflow_agent_call_timeout_s=0, workflow_agent_idle_timeout_s=900)
    monkeypatch.setattr("src.config.get_settings", lambda: wf_explicit)
    assert _resolve_workflow_idle_timeout_s() == 900

    # DeepEngine rollover across 2 windows with programming_max_execution_windows=0
    engine = DeepEngine("chat-1", "/tmp", agent_type="codex")
    engine.settings = SimpleNamespace(
        acp_tool="codex",
        default_acp_tool="codex",
        claude_execution_timeout=0,
        coco_execution_timeout=0,
        programming_max_execution_windows=0,
        programming_finalization_reserve_s=30,
        acp_startup_timeout=60,
    )
    engine._run_state = EngineRunState.RUNNING
    s1 = SimpleNamespace(session_id="deep-sid-1", send_prompt=MagicMock())
    s2 = SimpleNamespace(session_id="deep-sid-1", send_prompt=MagicMock(), load_session=MagicMock())
    engine._session = s1

    pending_res = PromptResult(
        stop_reason="end_turn",
        text="partial deep progress",
        plan=PlanInfo(entries=[PlanEntryInfo(content="step 1", status="pending")]),
    )
    done_res = PromptResult(
        stop_reason="end_turn",
        text="deep done",
        plan=PlanInfo(entries=[PlanEntryInfo(content="step 1", status="completed")]),
    )
    outcomes = iter(
        [
            PromptContinuationResult(
                result=pending_res,
                assessment=classify_prompt_result(pending_res),
                automatic_continuations=0,
                entered_finalization=True,
            ),
            PromptContinuationResult(
                result=done_res,
                assessment=classify_prompt_result(done_res),
                automatic_continuations=0,
                entered_finalization=False,
            ),
        ]
    )
    monkeypatch.setattr("src.deep_engine.engine.run_prompt_with_continuation", lambda *a, **kw: next(outcomes))
    monkeypatch.setattr("src.deep_engine.engine.create_engine_session", lambda **kw: s2)
    monkeypatch.setattr("src.deep_engine.engine.resolve_cwd", lambda *a, **kw: "/tmp")

    res, assessment = engine._send_prompt_autonomously("deep objective", None, UNLIMITED_EXECUTION_TIMEOUT_BACKSTOP_S)
    assert assessment.outcome is PromptOutcome.COMPLETED
    assert res.text == "deep done"
    s2.load_session.assert_called_once_with("deep-sid-1", timeout=60.0)
