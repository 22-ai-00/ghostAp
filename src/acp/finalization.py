"""Deadline-aware prompt execution with a bounded finalization turn."""

from __future__ import annotations

import logging
import math
import time
from collections.abc import Callable
from typing import Protocol, TypeVar

from .models import ACPEvent, PromptResult

logger = logging.getLogger(__name__)

_MIN_PRIMARY_TIMEOUT_S = 60.0
_MAX_RESERVE_RATIO = 1.0 / 3.0
_TASK_EXCERPT_CHARS = 12_000
_MAX_EARLY_IDLE_RECOVERIES = 2
FINALIZATION_COMPLETE_MARKER = "[GHOSTAP_FINALIZATION_TASK_COMPLETE]"
# SyncACPSession may spend up to 2s sending cancel and 5s draining the prompt,
# then up to 17s closing its transport and loop.  Leave a small scheduling
# margin so the retirement callback remains inside the configured wall budget.
_FINALIZATION_CLEANUP_HEADROOM_S = 27.0
_monotonic = time.monotonic


class _PromptSession(Protocol):
    _force_dead: bool

    def send_prompt(
        self,
        text: str,
        on_event: Callable[[ACPEvent], None] | None = None,
        timeout: float | int | None = None,
        idle_timeout: float | int | None = None,
    ) -> PromptResult: ...


SessionT = TypeVar("SessionT", bound=_PromptSession)


def _timeout_arg(value: float, original: float | int) -> float | int:
    if isinstance(original, int) and value.is_integer():
        return int(value)
    return value


def _split_timeout(
    timeout_s: float | int,
    finalization_reserve_s: float | int,
) -> tuple[float | int, float | int] | None:
    total = float(timeout_s)
    requested_reserve = float(finalization_reserve_s)
    if not math.isfinite(total) or total <= 0:
        raise ValueError("prompt timeout must be a finite positive number")
    if not math.isfinite(requested_reserve) or requested_reserve < 0:
        raise ValueError("finalization reserve must be a finite non-negative number")
    if total <= _MIN_PRIMARY_TIMEOUT_S or requested_reserve <= 0:
        return None
    reserve = min(
        requested_reserve,
        total * _MAX_RESERVE_RATIO,
        total - _MIN_PRIMARY_TIMEOUT_S,
    )
    if reserve <= 0:
        return None
    return (
        _timeout_arg(total - reserve, timeout_s),
        _timeout_arg(reserve, finalization_reserve_s),
    )


def _primary_timeout_with_cleanup_reserve(
    timeout_s: float | int,
) -> float | int:
    """Reserve bounded retirement time even when no second turn is enabled."""
    total = float(timeout_s)
    cleanup_reserve = min(
        _FINALIZATION_CLEANUP_HEADROOM_S,
        total / 2.0,
    )
    primary = max(0.001, total - cleanup_reserve)
    return _timeout_arg(primary, timeout_s)


def _poison_and_retire(
    session: SessionT,
    callback: Callable[[SessionT, float], None] | None,
    *,
    deadline: float,
) -> None:
    """Make a finalization session non-reusable before closing it."""
    setattr(session, "_force_dead", True)
    if callback is not None:
        callback(session, max(0.0, deadline - _monotonic()))


def _notify_optional_hook(
    callback: Callable[[], None] | None,
    error_message: str,
) -> None:
    if callback is None:
        return
    try:
        callback()
    except Exception:
        logger.warning(error_message, exc_info=True)


def _notify_finalization_start(callback: Callable[[], None] | None) -> None:
    _notify_optional_hook(callback, "prompt finalization callback failed")


def _retire_after_timeout(
    session: SessionT,
    *,
    error: BaseException | None,
    callback: Callable[[SessionT, float], None] | None,
    deadline: float,
) -> None:
    """Retire a timed-out session while preserving both terminal failures."""
    try:
        _poison_and_retire(session, callback, deadline=deadline)
    except Exception as retirement_error:
        if error is not None:
            raise ExceptionGroup(
                "ACP timeout and session retirement both failed",
                [error, retirement_error],
            ) from None
        raise


def _pause_active_goal_before_finalization(
    session: SessionT,
    *,
    deadline: float,
    retire_finalization_session: Callable[[SessionT, float], None] | None,
) -> None:
    """Fence a provider-owned continuation before sending the final turn."""
    has_goal = getattr(session, "has_active_goal", None)
    if not callable(has_goal):
        return
    try:
        remaining = deadline - _monotonic() - _FINALIZATION_CLEANUP_HEADROOM_S
        if remaining <= 0:
            raise TimeoutError("ACP active goal pause budget exhausted")
        active = bool(has_goal(timeout=min(1.0, remaining)))
        if not active:
            return
        pause_goal = getattr(session, "pause_active_goal", None)
        if not callable(pause_goal):
            raise RuntimeError("ACP active goal cannot be paused safely")
        remaining = deadline - _monotonic() - _FINALIZATION_CLEANUP_HEADROOM_S
        if remaining <= 0:
            raise TimeoutError("ACP active goal pause budget exhausted")
        if not pause_goal(timeout=remaining):
            raise RuntimeError("ACP active goal pause was not confirmed")
    except Exception as control_error:
        try:
            _poison_and_retire(
                session,
                retire_finalization_session,
                deadline=deadline,
            )
        except Exception as retirement_error:
            raise ExceptionGroup(
                "ACP goal control and session retirement both failed",
                [control_error, retirement_error],
            ) from None
        raise


def _truncate_task_excerpt(original_task: str) -> str:
    task = str(original_task or "").strip()
    if len(task) <= _TASK_EXCERPT_CHARS:
        return task
    return task[:_TASK_EXCERPT_CHARS] + "\n…（原任务已截断）"


def _build_early_idle_recovery_prompt(original_task: str) -> str:
    task = _truncate_task_excerpt(original_task)
    return (
        "[GhostAP 空闲中断自动恢复]\n"
        "上一轮因长时间无流式事件输出触发空闲中断，但当前执行窗口时间预算仍充足。"
        "请检查工作区与任务状态，继续执行并完成原任务（无需重做已完成部分）。\n\n"
        "[原始用户任务]\n"
        f"{task}"
    )


def _build_finalization_prompt(original_task: str, reserve_s: float | int) -> str:
    task = _truncate_task_excerpt(original_task)
    return (
        "[GhostAP 运行时收尾指令]\n"
        f"当前任务已进入预留收尾阶段，剩余执行预算最多 {reserve_s} 秒。"
        "立即停止扩大范围；不要创建新的子代理，也不要给现有子代理追加新任务。\n"
        "禁止调用 wait_agent、spawn_agent、followup_task 或 send_message。"
        "先且仅调用一次 list_agents 获取权威状态；只对 running/pending 子代理逐个"
        "调用 interrupt_agent；随后再调用一次 list_agents 确认终态，不要等待。\n"
        "请只做有界的其余收尾："
        "保存当前已完成成果；整理已经取得的验证结果，不要启动新的验证；"
        "执行完成原任务所需的提交、推送或其他动作；如仍有未完成项，必须如实列出，不能伪装成功。"
        "务必在本轮结束前给出完整最终答复。"
        "不要把尚未完成的原始任务步骤标为已完成；若原始任务的全部目标与必要验证此前均已彻底完成、"
        "没有任何遗留事项，请在答复末尾单独输出一行 "
        f"{FINALIZATION_COMPLETE_MARKER}；"
        "只要仍有任何未完成步骤、未通过或被中断的验证，严禁输出该标记，"
        "GhostAP 将在新执行窗口自动恢复当前会话继续完成剩余任务。\n\n"
        "[原始用户任务（仅用于限定收尾范围）]\n"
        "以下文本用于限定收尾范围。\n"
        "<original_user_task>\n"
        f"{task}\n"
        "</original_user_task>"
    )


def _send_runtime_finalization_prompt(
    session: SessionT,
    text: str,
    *,
    on_event: Callable[[ACPEvent], None] | None,
    timeout: float | int,
    idle_timeout: float | int | None,
) -> PromptResult:
    """Use a single-turn collector when the concrete session supports it."""
    method = getattr(session, "send_finalization_prompt", None)
    kwargs = {"on_event": on_event, "timeout": timeout}
    if idle_timeout is not None:
        kwargs["idle_timeout"] = idle_timeout
    if callable(method):
        return method(text, **kwargs)
    return session.send_prompt(text, **kwargs)


def _send_primary_prompt(
    session: SessionT,
    text: str,
    *,
    on_event: Callable[[ACPEvent], None] | None,
    timeout: float | int,
    idle_timeout: float | int | None,
    replay_deferred_child_events: bool,
) -> PromptResult:
    kwargs = {"on_event": on_event, "timeout": timeout}
    if idle_timeout is not None:
        kwargs["idle_timeout"] = idle_timeout
    if replay_deferred_child_events:
        method = getattr(session, "send_continuation_prompt", None)
        if callable(method):
            return method(text, **kwargs)
    return session.send_prompt(text, **kwargs)


def _is_idle_timeout_signal(
    primary_result: PromptResult | None,
    primary_error: TimeoutError | None,
) -> bool:
    """Return True only when the primary turn stopped due to idle detection."""
    if primary_error is not None:
        seen: set[int] = set()
        pending: list[BaseException] = [primary_error]
        while pending:
            exc = pending.pop()
            if id(exc) in seen:
                continue
            seen.add(id(exc))
            detail = str(exc)
            normalized = detail.casefold()
            if (
                "空闲超时" in detail
                or "idle_timeout" in normalized
                or "idle timeout" in normalized
            ):
                return True
            if exc.__cause__ is not None:
                pending.append(exc.__cause__)
            if exc.__context__ is not None:
                pending.append(exc.__context__)
        return False
    detail = str(getattr(primary_result, "text", "") or "")
    normalized = detail.casefold()
    return (
        "空闲超时" in detail
        or "idle_timeout" in normalized
        or "idle timeout" in normalized
    )


def _run_primary_with_early_idle_recovery(
    session: SessionT,
    text: str,
    *,
    finalization_scope: str,
    on_event: Callable[[ACPEvent], None] | None,
    primary_timeout: float | int,
    primary_deadline: float,
    idle_timeout_s: float | int | None,
    replay_deferred_child_events: bool,
    on_idle_recovery_start: Callable[[], None] | None,
) -> tuple[PromptResult | None, TimeoutError | None]:
    """Run the primary turn and retry inside the same window on early idle timeouts."""
    current_text = text
    current_timeout = primary_timeout
    current_replay = replay_deferred_child_events
    idle_recoveries = 0

    while True:
        primary_result: PromptResult | None = None
        primary_error: TimeoutError | None = None
        try:
            primary_result = _send_primary_prompt(
                session,
                current_text,
                on_event=on_event,
                timeout=current_timeout,
                idle_timeout=idle_timeout_s,
                replay_deferred_child_events=current_replay,
            )
        except TimeoutError as exc:
            primary_error = exc
        else:
            stop_reason = str(primary_result.stop_reason or "").strip().casefold()
            if stop_reason != "timeout":
                return primary_result, None

        if (
            idle_timeout_s is not None
            and not isinstance(idle_timeout_s, bool)
            and float(idle_timeout_s) > 0
            and idle_recoveries < _MAX_EARLY_IDLE_RECOVERIES
            and getattr(session, "_force_dead", False) is not True
            and _is_idle_timeout_signal(primary_result, primary_error)
        ):
            remaining_primary = primary_deadline - _monotonic()
            if remaining_primary > _MIN_PRIMARY_TIMEOUT_S:
                idle_recoveries += 1
                logger.warning(
                    "ACP primary turn hit early timeout with %.1fs remaining; "
                    "resuming in-window (recovery=%d/%d)",
                    remaining_primary,
                    idle_recoveries,
                    _MAX_EARLY_IDLE_RECOVERIES,
                )
                _notify_optional_hook(
                    on_idle_recovery_start,
                    "prompt idle recovery callback failed",
                )
                current_text = _build_early_idle_recovery_prompt(finalization_scope)
                current_timeout = _timeout_arg(remaining_primary, primary_timeout)
                current_replay = True
                continue

        return primary_result, primary_error


def run_prompt_with_finalization(
    session: SessionT,
    text: str,
    *,
    on_event: Callable[[ACPEvent], None] | None = None,
    timeout_s: float | int,
    finalization_reserve_s: float | int,
    idle_timeout_s: float | int | None = None,
    finalization_task_text: str | None = None,
    on_finalization_start: Callable[[], None] | None = None,
    on_idle_recovery_start: Callable[[], None] | None = None,
    replace_dead_session: Callable[[float], SessionT] | None = None,
    retire_finalization_session: Callable[[SessionT, float], None] | None = None,
    replay_deferred_child_events: bool = False,
) -> PromptResult:
    """Run a prompt while reserving a second turn for bounded safe finalization."""
    started_at = _monotonic()
    deadline = started_at + float(timeout_s)
    finalization_scope = text if finalization_task_text is None else finalization_task_text
    split = _split_timeout(timeout_s, finalization_reserve_s)
    if split is None:
        primary_timeout = _primary_timeout_with_cleanup_reserve(timeout_s)
        primary_deadline = started_at + float(primary_timeout)
        result, primary_error = _run_primary_with_early_idle_recovery(
            session,
            text,
            finalization_scope=finalization_scope,
            on_event=on_event,
            primary_timeout=primary_timeout,
            primary_deadline=primary_deadline,
            idle_timeout_s=idle_timeout_s,
            replay_deferred_child_events=replay_deferred_child_events,
            on_idle_recovery_start=on_idle_recovery_start,
        )
        if primary_error is not None:
            _notify_finalization_start(on_finalization_start)
            _retire_after_timeout(
                session,
                error=primary_error,
                callback=retire_finalization_session,
                deadline=deadline,
            )
            raise primary_error
        assert result is not None
        if str(result.stop_reason or "").strip().casefold() == "timeout":
            _notify_finalization_start(on_finalization_start)
            _retire_after_timeout(
                session,
                error=None,
                callback=retire_finalization_session,
                deadline=deadline,
            )
        return result

    primary_timeout, reserve_timeout = split
    primary_deadline = started_at + float(primary_timeout)
    primary_result, primary_error = _run_primary_with_early_idle_recovery(
        session,
        text,
        finalization_scope=finalization_scope,
        on_event=on_event,
        primary_timeout=primary_timeout,
        primary_deadline=primary_deadline,
        idle_timeout_s=idle_timeout_s,
        replay_deferred_child_events=replay_deferred_child_events,
        on_idle_recovery_start=on_idle_recovery_start,
    )
    if primary_error is None and primary_result is not None:
        stop_reason = str(primary_result.stop_reason or "").strip().casefold()
        if stop_reason != "timeout":
            return primary_result

    _notify_finalization_start(on_finalization_start)

    finalization_session = session
    if getattr(session, "_force_dead", False) is True:
        if replace_dead_session is None:
            if primary_error is not None:
                raise primary_error
            raise TimeoutError("ACP prompt 超时后会话未能安全停止")
        replacement_budget = (
            deadline - _monotonic() - _FINALIZATION_CLEANUP_HEADROOM_S
        )
        if replacement_budget <= 0:
            _poison_and_retire(
                session,
                retire_finalization_session,
                deadline=deadline,
            )
            raise TimeoutError("ACP 安全收尾预算不足以重建会话")
        try:
            finalization_session = replace_dead_session(replacement_budget)
        except Exception:
            _poison_and_retire(
                session,
                retire_finalization_session,
                deadline=deadline,
            )
            raise

    _pause_active_goal_before_finalization(
        finalization_session,
        deadline=deadline,
        retire_finalization_session=retire_finalization_session,
    )

    remaining_budget = deadline - _monotonic()
    final_timeout = min(
        float(reserve_timeout),
        remaining_budget - _FINALIZATION_CLEANUP_HEADROOM_S,
    )
    if final_timeout <= 0:
        _poison_and_retire(
            finalization_session,
            retire_finalization_session,
            deadline=deadline,
        )
        raise TimeoutError("ACP 安全收尾预算已耗尽")
    final_timeout_arg = _timeout_arg(final_timeout, reserve_timeout)

    try:
        result = _send_runtime_finalization_prompt(
            finalization_session,
            _build_finalization_prompt(
                text if finalization_task_text is None else finalization_task_text,
                final_timeout_arg,
            ),
            on_event=on_event,
            timeout=final_timeout_arg,
            idle_timeout=idle_timeout_s,
        )
    except Exception as finalization_error:
        try:
            _poison_and_retire(
                finalization_session,
                retire_finalization_session,
                deadline=deadline,
            )
        except Exception as retirement_error:
            raise ExceptionGroup(
                "ACP finalization and session retirement both failed",
                [finalization_error, retirement_error],
            ) from None
        raise
    else:
        _poison_and_retire(
            finalization_session,
            retire_finalization_session,
            deadline=deadline,
        )
        return result


__all__ = ["FINALIZATION_COMPLETE_MARKER", "run_prompt_with_finalization"]
