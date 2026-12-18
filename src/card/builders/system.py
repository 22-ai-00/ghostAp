from __future__ import annotations

import json
import math
import re
from functools import lru_cache
from typing import TYPE_CHECKING, Optional, Sequence

from src.acp import native_commands as _native_commands_mod
from src.acp.agy_selection import (
    canonical_agy_model_group,
    collapse_agy_orchestrator_group_names,
    format_agy_orchestrator_summary,
    format_agy_role_option_label,
    is_agy_orchestrator_model,
)
from src.acp.native_commands import (
    get_featured_native_commands,
    get_zero_arg_quick_commands,
    normalize_acp_available_commands,
)
from src.card.error_diagnostics import register_error_diagnostic
from src.utils.errors import GhostAPError, get_error_detail

from ..actions import dispatch as action_ids
from ..backend_meta import get_backend_meta
from ..shared import build_callback_button, build_responsive_layout
from ..themes import PANEL_STYLES
from ..thresholds import THRESHOLDS
from ..ui_text import UI_TEXT
from .core import CoreBuilder
from .lock import build_lock_help_body

if TYPE_CHECKING:
    from src.command_executor import CommandExecutionResult
    from src.project.context import ProjectContext

# Sentinel injected into the lru_cache'd help card; replaced post-cache
# with live lock state so dynamic info is never frozen.
# Use a UUID-based token to avoid any collision with user-generated content.
_LOCK_BODY_PLACEHOLDER = "{{__LOCK_BODY_c0f1e2d3a4b5__}}"


class SystemBuilder:
    """System-related card building utilities."""

    _SAFE_ACTION_KEYS = {
        "action",
        "chat_id",
        "origin_message_id",
        "diagnostic_token",
        "trace_id",
        "request_id",
        "project_id",
        "degraded_to",
        "mode",
    }
    _SENSITIVE_TOKEN_RE = re.compile(
        r"(?i)\b(cmd|cwd|path|args|token|secret|password|passwd|key)\s*=\s*[^\s\n]+"
    )
    _PATH_RE = re.compile(r"(?<![\w])(?:/[\w.\-]+){2,}")


    @staticmethod
    def _compact_help_path(path: object, *, limit: int = 42) -> str:
        text = str(path or "~").strip() or "~"
        if len(text) <= limit:
            return text
        parts = [part for part in text.split("/") if part]
        if len(parts) >= 3:
            compact = ".../" + "/".join(parts[-3:])
            if len(compact) <= limit:
                return compact
        return "..." + text[-max(1, limit - 3):]

    @staticmethod
    def build_directory_change_card(
        project: Optional[ProjectContext],
        path: str,
        success: bool = True,
    ) -> Optional[tuple[str, str]]:
        """Build a card for directory change result."""
        from .core import CoreBuilder
        from .project import ProjectBuilder

        if success:
            banner_msg = UI_TEXT["project_dir_switched_banner"].format(path=path)
            banner = CoreBuilder._build_banner_element(banner_msg, type="success")
            title = UI_TEXT["system_dir_changed_title"]
            detail = UI_TEXT["project_dir_switched_detail"].format(path=path)
        else:
            banner_msg = UI_TEXT["project_dir_switch_failed_banner"].format(path=path)
            banner = CoreBuilder._build_banner_element(banner_msg, type="error")
            title = UI_TEXT["system_error_title"]
            detail = UI_TEXT["project_dir_switch_failed_detail"].format(path=path)

        if project:
            return ProjectBuilder.build_project_response_card(
                project,
                title,
                detail,
                show_buttons=True,
                banner=banner,
            )
        return None

    @staticmethod
    def build_coco_status_content(
        current_model: Optional[str],
        models: list,
    ) -> str:
        """Build the Markdown content for Coco status info."""
        status_lines = [UI_TEXT["system_coco_status_title"]]
        status_lines.append(UI_TEXT["system_coco_current_model"].format(model=current_model or UI_TEXT["system_not_set"]))

        status_lines.append(UI_TEXT["system_coco_available_models"])
        for m in models:
            mark = "✅ " if m.name == current_model else "   "
            status_lines.append(f"{mark}`{m.name}` - {m.description}")

        return "\n".join(status_lines)

    @staticmethod
    def build_error_card(
        exc: Exception | str,
        title: str = "",
        project: Optional[ProjectContext] = None,
        *,
        summary: Optional[str] = None,
        details: Optional[str] = None,
        detail_action: Optional[dict] = None,
        continue_action: Optional[dict] = None,
        retry_action: Optional[dict] = None,
        severity: str = "fatal",
    ) -> tuple[str, str]:
        from ..shared import build_quick_actions

        if not title:
            title = UI_TEXT["system_error_title"]

        message = SystemBuilder._card_safe_summary(exc, summary=summary, severity=severity)
        severity_map = {
            "recoverable": ("orange", "🟠 可恢复错误", "可重试或自动恢复的问题"),
            "degraded": ("yellow", "🟡 降级错误", "功能已降级，核心流程会尽量继续"),
            "fatal": ("red", "🔴 致命错误", "需要停止当前操作并暴露根因"),
        }
        header_template, severity_label, severity_hint = severity_map.get(severity, severity_map["fatal"])
        quick_actions = []
        context = {}

        if isinstance(exc, GhostAPError):
            quick_actions = exc.quick_actions
            context = exc.context

        detail_binding = {
            **SystemBuilder._safe_action_payload(context),
            **SystemBuilder._safe_action_payload(detail_action),
        }
        has_trusted_detail_binding = bool(detail_binding.get("chat_id"))
        exposes_details = has_trusted_detail_binding and (
            severity == "degraded"
            or (bool(detail_action) and not quick_actions)
        )
        exposes_retry = bool(
            severity != "degraded" and not quick_actions and retry_action
        )
        exposes_quick_actions = bool(
            severity != "degraded" and quick_actions
        )
        status_text = SystemBuilder._current_status_text(
            severity,
            continue_action,
            context,
            has_details=exposes_details,
            has_retry=exposes_retry,
            has_quick_actions=exposes_quick_actions,
        )
        detail_hint = (
            f"\n\n{UI_TEXT['card_lifecycle_details_collapsed']}"
            if exposes_details
            else ""
        )
        elements = []
        if project:
            elements.append(CoreBuilder._build_directory_element(project))
            elements.append({"tag": "hr"})

        elements.append(
            CoreBuilder._build_content_element(
                f"{severity_label}\n{severity_hint}\n\n"
                f"❌ **错误摘要**\n{message}\n\n"
                f"**错误场景**\n{title}\n\n"
                f"**当前状态**\n{status_text}"
                f"{detail_hint}"
            )
        )

        # project info is handled by project_response_card if needed, but build_error_card
        # is often used for generic errors. Original code had optional project.
        # We'll stick to a simpler interactive card here or wrap it.

        if severity == "degraded" and exposes_details:
            detail_payload = SystemBuilder._build_detail_action(
                detail_action,
                title=title,
                summary=message,
                details=details,
                context=context,
            )
            elements.extend(
                build_responsive_layout(
                    [
                        build_callback_button(
                            text=UI_TEXT["card_lifecycle_show_details"],
                            action=detail_payload,
                            button_type="default",
                        )
                    ],
                    layout="mobile",
                )
            )

            # Safe work and recovery continue automatically; the card only
            # exposes diagnostics and never waits for a continue decision.
        elif quick_actions:
            buttons = build_quick_actions(quick_actions, context)
            elements.extend(build_responsive_layout(buttons))
        else:
            buttons = []
            if exposes_details:
                safe_detail_action = SystemBuilder._build_detail_action(
                    detail_action,
                    title=title,
                    summary=message,
                    details=details,
                    context=context,
                )
                buttons.append(
                    build_callback_button(
                        text=UI_TEXT["card_lifecycle_show_details"],
                        action=safe_detail_action,
                        button_type="default",
                    )
                )
            if retry_action:
                retry_button_text = UI_TEXT["card_lifecycle_restart"]
                buttons.append(
                    build_callback_button(
                        text=retry_button_text,
                        action=SystemBuilder._safe_action_payload(retry_action),
                        button_type="primary" if severity == "recoverable" else "default",
                    )
                )
            if buttons:
                elements.extend(build_responsive_layout(buttons))

        card = CoreBuilder._wrap_card(
            UI_TEXT["system_error_prompt_title"],
            header_template,
            elements,
        )
        notification_summary = {
            "recoverable": "操作遇到可恢复错误，打开卡片查看处理建议",
            "degraded": (
                "功能已降级，打开卡片查看当前状态与诊断"
                if exposes_details
                else "功能已降级，打开卡片查看当前状态"
            ),
            "fatal": "操作已停止，打开卡片查看错误摘要与处理建议",
        }.get(severity, "操作状态异常，打开卡片查看错误摘要")
        card["config"]["summary"] = {
            "content": notification_summary
        }
        return "interactive", json.dumps(card, ensure_ascii=False)

    @staticmethod
    def _safe_action_payload(payload: Optional[dict]) -> dict:
        return {key: value for key, value in dict(payload or {}).items() if key in SystemBuilder._SAFE_ACTION_KEYS}

    @staticmethod
    def _sanitize_card_text(text: object, *, fallback: str) -> str:
        value = str(text or "").strip()
        if not value:
            return fallback
        value = SystemBuilder._SENSITIVE_TOKEN_RE.sub(lambda match: f"{match.group(1)}=<redacted>", value)
        value = SystemBuilder._PATH_RE.sub("<path>", value)
        return value[:600].rstrip() or fallback

    @staticmethod
    def _card_safe_summary(exc: Exception | str, *, summary: Optional[str], severity: str) -> str:
        fallback = "操作未能按原模式完成，已进入安全降级路径。" if severity == "degraded" else UI_TEXT["system_unknown_error"]
        if severity == "degraded":
            # Degraded cards are often built from startup/runtime exceptions that
            # include commands, paths or stack traces.  The user-visible body must
            # always stay on a fixed safe boundary; raw details are disclosed only
            # through the diagnostic store after context validation.
            return fallback
        if summary is not None:
            return SystemBuilder._sanitize_card_text(summary, fallback=fallback)
        if isinstance(exc, Exception):
            return SystemBuilder._sanitize_card_text(get_error_detail(exc), fallback=fallback)
        return SystemBuilder._sanitize_card_text(exc, fallback=fallback)

    @staticmethod
    def _resolve_degraded_mode(action: Optional[dict], context: Optional[dict]) -> str:
        payload = {**dict(context or {}), **dict(action or {})}
        return str(payload.get("degraded_to") or "")

    @staticmethod
    def _current_status_text(
        severity: str,
        continue_action: Optional[dict],
        context: Optional[dict],
        *,
        has_details: bool,
        has_retry: bool,
        has_quick_actions: bool,
    ) -> str:
        if severity == "degraded":
            mode = SystemBuilder._resolve_degraded_mode(continue_action, context)
            if mode:
                return f"可继续使用 {SystemBuilder._display_mode_label(mode)}；原能力恢复由系统自动处理。"
            return "当前暂未确定可继续模式；系统将继续安全的可执行部分，或进入明确失败终态。"
        if has_quick_actions:
            return "当前操作未完成；可按卡片操作继续处理。"
        if severity == "recoverable":
            if has_details and has_retry:
                return "当前操作未完成；可查看脱敏诊断或按卡片按钮重试。"
            if has_details:
                return "当前操作未完成；可查看脱敏诊断后重新发起。"
            if has_retry:
                return "当前操作未完成；可按卡片按钮重试。"
            return "当前操作未完成；请按错误摘要中的提示重新发起。"
        if has_details and has_retry:
            return "当前操作已停止；可查看脱敏诊断或按卡片按钮重试。"
        if has_details:
            return "当前操作已停止；可查看脱敏诊断并按提示重新发起。"
        if has_retry:
            return "当前操作已停止；可按卡片按钮重试。"
        return "当前操作已停止；请按错误摘要中的提示重新发起。"

    @staticmethod
    def _display_mode_label(mode: str) -> str:
        raw = str(mode or "").strip()
        meta = get_backend_meta(raw)
        if meta is not None:
            return meta.display_name
        return "Claude CLI" if raw.lower() == "claude cli" else raw

    @staticmethod
    def _build_detail_action(
        detail_action: Optional[dict],
        *,
        title: str,
        summary: str,
        details: Optional[str],
        context: Optional[dict],
    ) -> dict:
        raw_payload = dict(detail_action or {})
        payload = {**SystemBuilder._safe_action_payload(context), **SystemBuilder._safe_action_payload(raw_payload)}
        payload["action"] = str(payload.get("action") or action_ids.SHOW_ERROR_DETAILS)
        if not payload.get("diagnostic_token"):
            raw_details = (
                raw_payload.get("details")
                or raw_payload.get("detail")
                or raw_payload.get("stderr")
                or raw_payload.get("error")
                or details
                or summary
            )
            payload["diagnostic_token"] = register_error_diagnostic(
                title=title,
                summary=summary,
                details=str(raw_details or "本次错误暂无更多诊断上下文。"),
                chat_id=payload.get("chat_id"),
                origin_message_id=payload.get("origin_message_id"),
                request_id=payload.get("request_id"),
                trace_id=payload.get("trace_id"),
            )
        return payload

    @staticmethod
    def build_shell_result_card(
        cmd: str,
        result: "CommandExecutionResult",
        working_dir: Optional[str] = None,
        project: Optional[ProjectContext] = None,
    ) -> tuple[str, str]:
        """Build an interactive card for shell command execution results."""
        if result.success:
            header_title = UI_TEXT["system_shell_success_title"]
            header_template = "turquoise"
        else:
            header_title = UI_TEXT["system_shell_failed_title"]
            header_template = "red"

        elements = [
            CoreBuilder._build_directory_element(project, working_dir),
            {"tag": "hr"},
            {"tag": "markdown", "content": f"> 🖥️ `{cmd}`"},
        ]

        if result.error_message:
            elements.append(
                {
                    "tag": "markdown",
                    "content": f"🚫 **{result.error_message}**",
                }
            )
        elif result.stdout or result.stderr:
            from ..truncation import truncate_bash_output

            _shell_notice = UI_TEXT["shell_truncated"]

            if result.stdout:
                stdout_content = truncate_bash_output(
                    result.stdout,
                    max_chars=THRESHOLDS["SHELL_STDOUT_MAX"],
                    max_lines=999999,  # no line limit for shell result cards
                    notice=_shell_notice,
                )
                elements.append(
                    {
                        "tag": "markdown",
                        "content": f"```BASH\n{stdout_content}\n```",
                    }
                )
            if result.stderr:
                stderr_content = truncate_bash_output(
                    result.stderr,
                    max_chars=THRESHOLDS["SHELL_STDERR_MAX"],
                    max_lines=999999,
                    notice=_shell_notice,
                )
                elements.append(
                    {
                        "tag": "markdown",
                        "content": f"{UI_TEXT['system_shell_stderr_label']}\n```BASH\n{stderr_content}\n```",
                    }
                )
        else:
            elements.append(
                {
                    "tag": "markdown",
                    "content": UI_TEXT["system_shell_no_output"],
                }
            )

        elements.append(
            {
                "tag": "markdown",
                "content": UI_TEXT["system_shell_return_code"].format(code=result.return_code),
                "text_size": "notation",
            }
        )

        card = CoreBuilder._wrap_card(header_title, header_template, elements)
        return "interactive", json.dumps(card, ensure_ascii=False)

    @staticmethod
    def _compact_chat_id(chat_id: object) -> str:
        raw = str(chat_id or "").strip()
        if len(raw) > 16:
            return f"{raw[:7]}…{raw[-4:]}"
        return raw or "N/A"

    @staticmethod
    def build_command_menu_card(
        project: Optional[ProjectContext] = None,
        *,
        current_tool: Optional[str] = None,
        current_model: Optional[str] = None,
        active_mode_key: Optional[str] = None,
    ) -> tuple[str, str]:
        """Build a mobile-friendly quick command menu card."""
        raw_pid = getattr(project, "project_id", None) if project else None
        project_id = raw_pid if isinstance(raw_pid, str) else None
        raw_pname = getattr(project, "project_name", None) if project else None
        project_name = raw_pname if isinstance(raw_pname, str) and raw_pname.strip() else None

        if project and project_name:
            compact_path = CoreBuilder._compact_path(getattr(project, "root_path", None), limit=42)
            project_line = f"📁 **{project_name}** · `{compact_path}`"
        else:
            project_line = "📁 当前未绑定项目 · 发送 `/projects` 切换或 `/new` 创建"

        effective_key = active_mode_key or current_tool
        meta = get_backend_meta(effective_key) if isinstance(effective_key, str) and effective_key else None
        if meta is not None:
            status_tag = "（运行中）" if active_mode_key else "（已选默认）"
            model_tag = (
                f" · `{current_model.strip()}`"
                if isinstance(current_model, str) and current_model.strip()
                else ""
            )
            channel_line = f"⚡ 当前通道：{meta.emoji} **{meta.display_name}**{model_tag}{status_tag}"
        else:
            channel_line = "💭 当前通道：智能模式"

        tool_extra = (
            {"tool_name": current_tool}
            if isinstance(current_tool, str) and current_tool.strip()
            else {}
        )

        card_buttons = [
            build_callback_button(
                UI_TEXT["system_menu_btn_switch_project"],
                {"action": action_ids.SWITCH_PROJECT, "project_id": project_id},
                button_type="primary",
                compact=True,
            ),
            build_callback_button(
                UI_TEXT["system_menu_btn_settings"],
                {"action": action_ids.OPEN_TOOL_SETTINGS, "project_id": project_id, **tool_extra},
                button_type="primary",
                compact=True,
            ),
            build_callback_button(
                UI_TEXT["system_menu_btn_usage"],
                {"action": action_ids.OPEN_TOOL_USAGE, "project_id": project_id, **tool_extra},
                compact=True,
            ),
            build_callback_button(
                UI_TEXT["system_menu_btn_cmds"],
                {"action": action_ids.SHOW_TOOL_COMMANDS, "project_id": project_id, **tool_extra},
                compact=True,
            ),
            build_callback_button(
                UI_TEXT["system_menu_btn_workflow_config"],
                {"action": action_ids.WF_OPEN_CONFIG, "project_id": project_id},
                compact=True,
            ),
            build_callback_button(
                UI_TEXT["system_menu_btn_deep_task"],
                {"action": action_ids.ENTER_DEEP_PROMPT, "project_id": project_id},
                compact=True,
            ),
            build_callback_button(
                UI_TEXT["system_menu_btn_new_project"],
                {"action": action_ids.NEW_PROJECT_PROMPT, "project_id": project_id},
                compact=True,
            ),
            build_callback_button(
                UI_TEXT["system_menu_btn_help"],
                {"action": action_ids.SHOW_HELP_MENU, "project_id": project_id},
                compact=True,
            ),
        ]

        elements = [
            {"tag": "markdown", "content": f"{project_line}\n{channel_line}"},
            {"tag": "hr"},
            {"tag": "markdown", "content": UI_TEXT["system_menu_header"]},
            *build_responsive_layout(
                card_buttons,
                layout="responsive",
                mobile_force_vertical=False,
            ),
            {"tag": "hr"},
            {
                "tag": "markdown",
                "text_size": "notation",
                "content": UI_TEXT["system_menu_footer_hint"],
            },
        ]

        subtitle = f"项目：{project_name}" if project_name else ""
        card = CoreBuilder._wrap_card(
            UI_TEXT["system_menu_title"],
            "blue",
            elements,
            subtitle=subtitle,
            update_multi=True,
            summary="GhostAP 快捷菜单 · 常用指令与驾驶舱",
        )
        return "interactive", json.dumps(card, ensure_ascii=False)

    @staticmethod
    def build_help_card(
        project: Optional[ProjectContext] = None,
        category: str = "main",
        working_dir: Optional[str] = None,
        current_mode: any = None,
        is_admin: bool = False,
        lock_enabled: bool = False,
        chat_id: str = "",
        no_admin_configured: bool = False,
        *,
        session_idle_timeout: Optional[int] = None,
        session_idle_warn_at_remaining: Optional[int] = None,
        lock_undo_window_seconds: Optional[int] = None,
    ) -> tuple[str, str]:
        """Build a categorized help card."""
        from ...config import get_settings
        from ...mode import InteractionMode

        if session_idle_timeout is None:
            session_idle_timeout = get_settings().card.session_idle_timeout
        if session_idle_warn_at_remaining is None:
            session_idle_warn_at_remaining = get_settings().card.session_idle_warn_at_remaining
        if lock_undo_window_seconds is None:
            lock_undo_window_seconds = get_settings().lock_undo_window_seconds

        meta = (
            get_backend_meta(current_mode)
            if current_mode and current_mode != InteractionMode.SMART
            else None
        )
        mode_value = getattr(current_mode, "value", current_mode)
        current_mode_str = (
            (UI_TEXT.get(f"system_mode_{mode_value}") if mode_value else None)
            or (f"{meta.emoji} {meta.display_name} 编程模式" if meta else None)
            or UI_TEXT["system_mode_smart"]
        )

        # Extract primitives for caching
        project_name = project.project_name if project else None
        root_path = project.root_path if project else None
        project_id = project.project_id if project else None

        # Bucketize timeout params to reduce lru_cache key space (ceil to nearest 60s,
        # matching the math.ceil display logic inside the cached builder)
        _bucketed_timeout = math.ceil(session_idle_timeout / 60) * 60
        _bucketed_warn = math.ceil(session_idle_warn_at_remaining / 60) * 60

        msg_type, card_json = SystemBuilder._build_help_card_cached(
            project_name=project_name,
            root_path=root_path,
            project_id=project_id,
            category=category,
            working_dir=working_dir,
            current_mode_str=current_mode_str,
            is_admin=is_admin,
            lock_enabled=lock_enabled,
            session_idle_timeout=_bucketed_timeout,
            session_idle_warn_at_remaining=_bucketed_warn,
        )

        # Post-cache injection: replace the lock-body placeholder with
        # live lock state so that lru_cache never freezes stale lock info.
        if lock_enabled and _LOCK_BODY_PLACEHOLDER in card_json:
            live_body = build_lock_help_body(is_admin=is_admin, chat_id=chat_id, lock_undo_window_seconds=lock_undo_window_seconds)
            # FS-09: Append admin guidance when ADMIN_USER_IDS is empty
            if no_admin_configured:
                live_body += "\n\n💡 如需群锁定功能，请联系 Bot 部署者完成配置"
            # The placeholder lives inside a json.dumps'd string, so we must
            # escape the replacement to keep the JSON valid (e.g. \n → \\n).
            _escaped = json.dumps(live_body, ensure_ascii=False)[1:-1]  # strip surrounding quotes
            card_json = card_json.replace(_LOCK_BODY_PLACEHOLDER, _escaped)

        return msg_type, card_json

    @staticmethod
    @lru_cache(maxsize=64)
    def _build_help_card_cached(
        project_name: Optional[str],
        root_path: Optional[str],
        project_id: Optional[str],
        category: str,
        working_dir: Optional[str],
        current_mode_str: str,
        is_admin: bool = False,
        lock_enabled: bool = False,
        session_idle_timeout: int | None = None,
        session_idle_warn_at_remaining: int | None = None,
    ) -> tuple[str, str]:
        """Build a documentation-only help card with collapsible command sections.

        The ``category`` parameter is accepted for backward compatibility but
        no longer drives tab switching — the card always renders every section
        so users see all commands at once.
        """
        del category, project_id  # kept for call-site/cache compatibility; unused

        project_info = f"**{project_name}**" if project_name else UI_TEXT["system_no_project"]
        cwd_display = SystemBuilder._compact_help_path(working_dir or root_path or "~")

        # All command sections stay in one card; only the first is expanded initially.
        sections = [
            (
                UI_TEXT["system_help_section_modes"],
                UI_TEXT["system_help_section_modes_body"]
            ),
            (
                UI_TEXT["system_help_section_deep"],
                UI_TEXT["system_help_section_deep_body"]
            ),
            (
                UI_TEXT["system_help_section_spec"],
                UI_TEXT["system_help_section_spec_body"]
            ),
            (
                UI_TEXT["system_help_section_project"],
                UI_TEXT["system_help_section_project_body"]
            ),
            (
                UI_TEXT["system_help_section_workflow"],
                UI_TEXT["system_help_section_workflow_body"]
            ),
        ]

        # F-12: Only show lock section when lock feature is enabled
        if lock_enabled:
            _lock_title = UI_TEXT["system_help_section_lock"] if is_admin else UI_TEXT["system_help_section_lock_nonadmin"]
            sections.append((
                _lock_title,
                _LOCK_BODY_PLACEHOLDER,
            ))

        if session_idle_timeout is None or session_idle_warn_at_remaining is None:
            # Fallback defaults (should not normally be reached since build_help_card
            # always passes values, but kept for safety / direct test calls).
            session_idle_timeout = session_idle_timeout if session_idle_timeout is not None else 1800
            session_idle_warn_at_remaining = session_idle_warn_at_remaining if session_idle_warn_at_remaining is not None else 300
        timeout_seconds = session_idle_timeout
        warn_before_seconds = session_idle_warn_at_remaining
        # NOTE: config validator enforces minimum=300, sub-60s branch intentionally removed
        timeout_minutes = max(1, math.ceil(timeout_seconds / 60))
        if timeout_minutes >= 120:
            hours = timeout_minutes // 60
            timeout_display = f"{hours} 小时" if timeout_seconds % 3600 == 0 else f"约 {hours} 小时"
        else:
            timeout_display = f"{timeout_minutes} 分钟" if timeout_seconds % 60 == 0 else f"约 {timeout_minutes} 分钟"
        warn_minutes = max(1, math.ceil(warn_before_seconds / 60))
        if warn_before_seconds % 60 == 0:
            warn_display = f"{warn_minutes} 分钟"
        else:
            warn_display = f"约 {warn_minutes} 分钟"
        tips = UI_TEXT["system_help_tips"].format(
            timeout_display=timeout_display,
            warn_display=warn_display,
        )

        elements = [
            {
                "tag": "markdown",
                "text_size": "notation",
                "content": UI_TEXT["system_help_status_header"].format(
                    mode=current_mode_str,
                    cwd=cwd_display,
                    project=project_info
                ),
            },
        ]
        elements.append({"tag": "hr"})

        for idx, (title, body) in enumerate(sections):
            elements.append({
                "tag": "collapsible_panel",
                "expanded": idx == 0,
                "header": {
                    "title": {"tag": "markdown", "content": f"**{title}**"},
                    "vertical_align": "center",
                },
                "border": {"color": "grey", "corner_radius": PANEL_STYLES["corner_radius"]},
                "vertical_spacing": PANEL_STYLES["vertical_spacing"],
                "padding": PANEL_STYLES["padding_standard"],
                "elements": [{"tag": "markdown", "content": body}],
            })

        elements.append({"tag": "hr"})
        elements.append({"tag": "markdown", "content": tips, "text_size": "notation"})

        card = CoreBuilder._wrap_card(UI_TEXT["system_help_title"], "blue", elements)
        return "interactive", json.dumps(card, ensure_ascii=False)

    @staticmethod
    def build_acp_model_cascade_card(
        models: list,
        tool_name: str,
        project_id: Optional[str] = None,
        current_model: Optional[str] = None,
        thread_root_id: Optional[str] = None,
        *,
        pending_group: Optional[str] = None,
        pending_profile: Optional[str] = None,
        pending_effort: Optional[str] = None,
        pending_planner_model: Optional[str] = None,
        pending_executor_model: Optional[str] = None,
        context_markdown: Optional[str] = None,
        group_action: str = action_ids.SELECT_ACP_MODEL_GROUP,
        profile_action: str = action_ids.SELECT_ACP_MODEL_PROFILE,
        effort_action: str = action_ids.SELECT_ACP_MODEL_EFFORT,
        planner_model_action: str = action_ids.SELECT_ACP_ORCH_PLANNER_MODEL,
        executor_model_action: str = action_ids.SELECT_ACP_ORCH_EXECUTOR_MODEL,
        select_action: str = action_ids.SELECT_ACP_MODEL,
        refresh_action: str = action_ids.REFRESH_ACP_MODELS,
        value_extra: Optional[dict] = None,
    ) -> tuple[str, str]:
        """Build the explicit model picker without activating a programming mode."""
        from src.card.render.model_cascade import (
            format_model_option_labels,
            format_model_selection_label,
            resolve_agy_orchestrator_cascade,
            resolve_model_cascade,
        )

        max_cascade_model_options = 80

        tool = str(tool_name or "").strip().lower()
        is_agy_tool = tool in {"agy", "agy_b"}
        state = resolve_model_cascade(
            models,
            current_model=current_model,
            selected_model=pending_group,
            selected_profile=pending_profile,
            selected_effort=pending_effort,
        )
        group_values = (
            collapse_agy_orchestrator_group_names(state.model_names)
            if (is_agy_tool and state.model_names)
            else state.model_names
        )
        if is_agy_tool and group_values:
            if pending_group:
                selected_group = canonical_agy_model_group(pending_group, group_values)
            elif current_model:
                cur_cand = canonical_agy_model_group(current_model, group_values)
                selected_group = (
                    cur_cand
                    if cur_cand in group_values
                    else canonical_agy_model_group(state.selected_model, group_values)
                )
            else:
                selected_group = canonical_agy_model_group(state.selected_model, group_values)
        else:
            selected_group = state.selected_model

        is_agy_orchestrator = is_agy_tool and is_agy_orchestrator_model(selected_group)
        orch_state = (
            resolve_agy_orchestrator_cascade(
                models,
                orchestrator_model=selected_group,
                current_model=current_model,
                pending_planner_model=pending_planner_model,
                pending_planner_effort=pending_profile,
                pending_executor_model=pending_executor_model,
                pending_executor_effort=pending_effort,
            )
            if is_agy_orchestrator
            else None
        )
        use_orch_roles = bool(orch_state is not None and orch_state.has_role_models)
        active_profile = orch_state.selected_planner_effort if (use_orch_roles and orch_state) else state.selected_profile
        active_effort = orch_state.selected_executor_effort if (use_orch_roles and orch_state) else state.selected_effort
        active_selection = orch_state.selection if (use_orch_roles and orch_state) else state.selection

        def payload(action: str, **updates: object) -> dict:
            value = dict(value_extra or {})
            value.update(
                {
                    "action": action,
                    "tool_name": tool,
                    "project_id": project_id,
                    "current_model": current_model,
                    "model_group": selected_group,
                    "model_profile": active_profile,
                    "model_effort": active_effort,
                }
            )
            if use_orch_roles and orch_state is not None:
                value["planner_model"] = orch_state.selected_planner_model
                value["executor_model"] = orch_state.selected_executor_model
            if thread_root_id:
                value["thread_root_id"] = thread_root_id
            value.update(updates)
            return value

        def select_static(
            *,
            name: str,
            placeholder: str,
            values: tuple[str, ...],
            selected: Optional[str],
            action: str,
            option_items: Optional[Sequence[tuple[str, str]]] = None,
        ) -> dict:
            callback = payload(action)
            items = list(option_items) if option_items is not None else [(value, value) for value in values]
            element = {
                "tag": "select_static",
                "name": name,
                "placeholder": {"tag": "plain_text", "content": placeholder},
                "options": [
                    {
                        "text": {"tag": "plain_text", "content": label},
                        "value": value,
                    }
                    for value, label in items
                ],
                "value": callback,
                "behaviors": [{"type": "callback", "value": callback}],
            }
            if selected in {value for value, _label in items}:
                element["initial_option"] = selected
            return element

        def _orch_pair_row(
            left_label: str,
            left_select: dict,
            right_label: str,
            right_select: dict,
        ) -> dict:
            return {
                "tag": "column_set",
                "flex_mode": "none",
                "horizontal_spacing": "small",
                "columns": [
                    {
                        "tag": "column",
                        "width": "weighted",
                        "weight": 3,
                        "vertical_align": "top",
                        "elements": [
                            {"tag": "markdown", "text_size": "notation", "content": left_label},
                            left_select,
                        ],
                    },
                    {
                        "tag": "column",
                        "width": "weighted",
                        "weight": 2,
                        "vertical_align": "top",
                        "elements": [
                            {"tag": "markdown", "text_size": "notation", "content": right_label},
                            right_select,
                        ],
                    },
                ],
            }

        elements: list[dict] = [
            {
                "tag": "markdown",
                "content": UI_TEXT["system_acp_model_select_intro"],
            }
        ]
        if context_markdown:
            elements.append({"tag": "markdown", "content": str(context_markdown)})
        elements.append({"tag": "hr"})

        # The model picker must not depend on optional profile/effort metadata.
        if state.model_names:
            capped_group_values = group_values
            if len(group_values) > max_cascade_model_options:
                kept: list[str] = []
                for pinned in ("default", selected_group):
                    if pinned and pinned in group_values and pinned not in kept:
                        kept.append(pinned)
                for candidate in group_values:
                    if len(kept) >= max_cascade_model_options:
                        break
                    if candidate not in kept:
                        kept.append(candidate)
                capped_group_values = tuple(kept)
            group_option_items = format_model_option_labels(
                models,
                capped_group_values,
                is_agy=is_agy_tool,
            )
            elements.extend(
                [
                    {
                        "tag": "markdown",
                        "content": UI_TEXT["system_acp_model_group_label"],
                    },
                    select_static(
                        name="model_group",
                        placeholder=UI_TEXT["system_acp_model_group_placeholder"],
                        values=capped_group_values,
                        selected=selected_group,
                        action=group_action,
                        option_items=group_option_items,
                    ),
                ]
            )
            if len(group_values) > len(capped_group_values):
                elements.append(
                    {
                        "tag": "markdown",
                        "text_size": "notation",
                        "content": (
                            f"共发现 {len(group_values)} 个模型，下拉框展示前 {len(capped_group_values)} 个；"
                            "其余可通过 `/model <模型名>` 指定，或发送 `/model list` 查看全量列表。"
                        ),
                    }
                )
            elif not is_agy_tool and len(group_values) > 2:
                elements.append(
                    {
                        "tag": "markdown",
                        "text_size": "notation",
                        "content": f"当前共 {len(group_values)} 个可选模型；也可发送 `/model list` 查看完整列表。",
                    }
                )
            if use_orch_roles and orch_state is not None:
                p_models = orch_state.planner_model_names or orch_state.role_model_names
                e_models = orch_state.executor_model_names or orch_state.role_model_names
                planner_select = select_static(
                    name="planner_model",
                    placeholder=UI_TEXT["system_acp_agy_orchestrator_planner_model_placeholder"],
                    values=p_models,
                    selected=orch_state.selected_planner_model,
                    action=planner_model_action,
                    option_items=[(m, format_agy_role_option_label(m)) for m in p_models],
                )
                planner_effort_select = (
                    select_static(
                        name="model_profile",
                        placeholder=UI_TEXT["system_acp_agy_orchestrator_planner_effort_placeholder"],
                        values=orch_state.planner_efforts,
                        selected=orch_state.selected_planner_effort,
                        action=profile_action,
                        option_items=[
                            (p, "default（原生预设）" if p == "default" else p)
                            for p in orch_state.planner_efforts
                        ],
                    )
                    if orch_state.planner_efforts
                    else None
                )
                executor_select = select_static(
                    name="executor_model",
                    placeholder=UI_TEXT["system_acp_agy_orchestrator_executor_model_placeholder"],
                    values=e_models,
                    selected=orch_state.selected_executor_model,
                    action=executor_model_action,
                    option_items=[(m, format_agy_role_option_label(m)) for m in e_models],
                )
                executor_effort_select = (
                    select_static(
                        name="model_effort",
                        placeholder=UI_TEXT["system_acp_agy_orchestrator_executor_effort_placeholder"],
                        values=orch_state.executor_efforts,
                        selected=orch_state.selected_executor_effort,
                        action=effort_action,
                        option_items=[
                            (e, "default（跟随预设）" if e == "default" else e)
                            for e in orch_state.executor_efforts
                        ],
                    )
                    if orch_state.executor_efforts
                    else None
                )
                elements.append(
                    {
                        "tag": "markdown",
                        "text_size": "notation",
                        "content": UI_TEXT["system_acp_agy_orchestrator_section_hint"],
                    }
                )
                if planner_effort_select is not None:
                    elements.append(
                        _orch_pair_row(
                            UI_TEXT["system_acp_agy_orchestrator_planner_model_label"],
                            planner_select,
                            UI_TEXT["system_acp_agy_orchestrator_planner_effort_label"],
                            planner_effort_select,
                        )
                    )
                else:
                    elements.extend(
                        [
                            {
                                "tag": "markdown",
                                "content": UI_TEXT["system_acp_agy_orchestrator_planner_model_label"],
                            },
                            planner_select,
                        ]
                    )
                if executor_effort_select is not None:
                    elements.append(
                        _orch_pair_row(
                            UI_TEXT["system_acp_agy_orchestrator_executor_model_label"],
                            executor_select,
                            UI_TEXT["system_acp_agy_orchestrator_executor_effort_label"],
                            executor_effort_select,
                        )
                    )
                else:
                    elements.extend(
                        [
                            {
                                "tag": "markdown",
                                "content": UI_TEXT["system_acp_agy_orchestrator_executor_model_label"],
                            },
                            executor_select,
                        ]
                    )
                elements.append(
                    {
                        "tag": "markdown",
                        "text_size": "notation",
                        "content": UI_TEXT["system_acp_agy_orchestrator_summary_line"].format(
                            summary=format_agy_orchestrator_summary(active_selection)
                        ),
                    }
                )
            else:
                if state.profiles:
                    profile_label = (
                        UI_TEXT["system_acp_agy_orchestrator_planner_effort_label"]
                        if is_agy_orchestrator
                        else UI_TEXT["system_acp_model_profile_label"]
                    )
                    profile_placeholder = (
                        UI_TEXT["system_acp_agy_orchestrator_planner_effort_placeholder"]
                        if is_agy_orchestrator
                        else UI_TEXT["system_acp_model_profile_placeholder"]
                    )
                    elements.extend(
                        [
                            {
                                "tag": "markdown",
                                "content": profile_label,
                            },
                            select_static(
                                name="model_profile",
                                placeholder=profile_placeholder,
                                values=state.profiles,
                                selected=state.selected_profile,
                                action=profile_action,
                            ),
                        ]
                    )
                if state.efforts:
                    effort_label = (
                        UI_TEXT["system_acp_agy_orchestrator_executor_effort_label"]
                        if is_agy_orchestrator
                        else UI_TEXT["system_acp_model_effort_label"]
                    )
                    effort_placeholder = (
                        UI_TEXT["system_acp_agy_orchestrator_executor_effort_placeholder"]
                        if is_agy_orchestrator
                        else UI_TEXT["system_acp_model_effort_placeholder"]
                    )
                    elements.extend(
                        [
                            {
                                "tag": "markdown",
                                "content": effort_label,
                            },
                            select_static(
                                name="model_effort",
                                placeholder=effort_placeholder,
                                values=state.efforts,
                                selected=state.selected_effort,
                                action=effort_action,
                            ),
                        ]
                    )

            default_button = build_callback_button(
                text=UI_TEXT["system_acp_default_model_option"],
                action=payload(
                    select_action,
                    model_name=None,
                    use_default_model=True,
                ),
            )
            confirm_display = format_model_selection_label(models, active_selection)
            confirm_button = build_callback_button(
                text=UI_TEXT["system_acp_confirm_model"].format(
                    model=confirm_display,
                ),
                action=payload(
                    select_action,
                    model_name=active_selection,
                    use_default_model=False,
                ),
                button_type="primary",
            )
            elements.extend(build_responsive_layout([default_button, confirm_button], layout="mobile"))
        else:
            buttons = [
                build_callback_button(
                    text=UI_TEXT["system_acp_default_model_option"],
                    action=payload(
                        select_action,
                        model_name=None,
                        use_default_model=True,
                    ),
                    button_type="primary" if not current_model else "default",
                )
            ]
            elements.extend(build_responsive_layout(buttons, layout="mobile"))
            if not state.model_names:
                elements.append(
                    {
                        "tag": "markdown",
                        "text_size": "notation",
                        "content": UI_TEXT["system_acp_no_models_hint"],
                    }
                )

        elements.append({"tag": "hr"})
        elements.extend(
            build_responsive_layout(
                [
                    build_callback_button(
                        text=UI_TEXT["system_acp_refresh_models"],
                        action=payload(refresh_action),
                    )
                ],
                layout="mobile",
            )
        )
        card = CoreBuilder._wrap_card(
            UI_TEXT["system_acp_model_select_title"].format(tool=SystemBuilder._display_mode_label(tool)),
            "blue",
            elements,
        )
        return "interactive", json.dumps(card, ensure_ascii=False)

    @staticmethod
    def build_acp_model_loading_card(
        tool_name: str,
        project_id: Optional[str] = None,
        thread_root_id: Optional[str] = None,
    ) -> tuple[str, str]:
        """Build the in-place frame shown while official model data loads."""
        del project_id, thread_root_id
        tool = str(tool_name or "").strip().lower()
        card = CoreBuilder._wrap_card(
            UI_TEXT["system_acp_model_loading_title"].format(tool=SystemBuilder._display_mode_label(tool)),
            "blue",
            [
                {
                    "tag": "markdown",
                    "content": UI_TEXT["system_acp_model_loading_body"].format(tool=tool),
                }
            ],
        )
        return "interactive", json.dumps(card, ensure_ascii=False)

    @staticmethod
    def build_acp_model_error_card(
        tool_name: str,
        project_id: Optional[str] = None,
        thread_root_id: Optional[str] = None,
    ) -> tuple[str, str]:
        """Build the retryable frame shown when official model discovery fails."""
        tool = str(tool_name or "").strip().lower()
        retry_value = {
            "action": action_ids.REFRESH_ACP_MODELS,
            "tool_name": tool,
            "project_id": project_id,
        }
        if thread_root_id:
            retry_value["thread_root_id"] = thread_root_id
        elements = [
            {
                "tag": "markdown",
                "content": UI_TEXT["system_acp_model_error_body"].format(tool=tool),
            },
            {"tag": "hr"},
            *build_responsive_layout(
                [
                    build_callback_button(
                        text=UI_TEXT["system_acp_refresh_models"],
                        action=retry_value,
                        button_type="primary",
                    )
                ],
                layout="mobile",
            ),
        ]
        card = CoreBuilder._wrap_card(
            UI_TEXT["system_acp_model_error_title"].format(tool=SystemBuilder._display_mode_label(tool)),
            "red",
            elements,
        )
        return "interactive", json.dumps(card, ensure_ascii=False)

    @staticmethod
    def build_acp_programming_initializing_card(
        tool_name: str,
        model_name: Optional[str],
        project_id: Optional[str] = None,
        thread_root_id: Optional[str] = None,
    ) -> tuple[str, str]:
        """Build the immediate frame while the selected ACP session starts."""
        del project_id, thread_root_id
        tool = str(tool_name or "").strip().lower()
        model = str(model_name or UI_TEXT["system_acp_default_model_option"])
        card = CoreBuilder._wrap_card(
            UI_TEXT["system_acp_programming_initializing_title"].format(tool=SystemBuilder._display_mode_label(tool)),
            "blue",
            [
                {
                    "tag": "markdown",
                    "content": UI_TEXT["system_acp_programming_initializing_body"].format(model=model),
                }
            ],
        )
        card["config"]["summary"] = {
            "content": "编程模式正在初始化，打开卡片查看进度"
        }
        return "interactive", json.dumps(card, ensure_ascii=False)

    @staticmethod
    def build_acp_programming_ready_card(
        tool_name: str,
        model_name: Optional[str],
        project_id: Optional[str] = None,
        thread_root_id: Optional[str] = None,
        *,
        live_commands: Optional[Sequence] = None,
    ) -> tuple[str, str]:
        """Build the final frame after the selected ACP session is ready."""
        tool = str(tool_name or "").strip().lower()
        model = str(model_name or UI_TEXT["system_acp_default_model_option"])
        switch_value = {
            "action": action_ids.OPEN_ACP_MODEL_PICKER,
            "tool_name": tool,
            "project_id": project_id,
            "current_model": model_name,
        }
        cmds_value = {
            "action": action_ids.SHOW_TOOL_COMMANDS,
            "tool_name": tool,
            "project_id": project_id,
        }
        usage_value = {
            "action": action_ids.OPEN_TOOL_USAGE,
            "tool_name": tool,
            "project_id": project_id,
        }
        settings_value = {
            "action": action_ids.OPEN_TOOL_SETTINGS,
            "tool_name": tool,
            "project_id": project_id,
        }
        if thread_root_id:
            switch_value["thread_root_id"] = thread_root_id
            cmds_value["thread_root_id"] = thread_root_id
            usage_value["thread_root_id"] = thread_root_id
            settings_value["thread_root_id"] = thread_root_id

        body_lines = [UI_TEXT["system_acp_programming_ready_body"].format(model=model)]
        featured = get_featured_native_commands(tool, live_commands=live_commands, limit=4)
        if featured:
            examples = " · ".join(f"`/{cmd.name}`" for cmd in featured)
            body_lines.append(UI_TEXT["system_acp_ready_native_hint"].format(examples=examples))

        elements = [
            {
                "tag": "markdown",
                "content": "\n".join(body_lines),
            },
            {"tag": "hr"},
            *build_responsive_layout(
                [
                    build_callback_button(
                        text=UI_TEXT["system_acp_switch_model_btn"],
                        action=switch_value,
                    ),
                    build_callback_button(
                        text=UI_TEXT["system_acp_native_cmds_btn"],
                        action=cmds_value,
                        button_type="primary",
                    ),
                    build_callback_button(
                        text=UI_TEXT["system_tool_usage_btn"],
                        action=usage_value,
                    ),
                    build_callback_button(
                        text=UI_TEXT["system_tool_settings_btn"],
                        action=settings_value,
                    ),
                ],
                layout="responsive",
                mobile_force_vertical=False,
            ),
        ]
        card = CoreBuilder._wrap_card(
            UI_TEXT["system_acp_programming_ready_title"].format(tool=SystemBuilder._display_mode_label(tool)),
            "green",
            elements,
        )
        card["config"]["update_multi"] = True
        card["config"]["summary"] = {
            "content": "编程模式已就绪，打开卡片查看当前模型"
        }
        return "interactive", json.dumps(card, ensure_ascii=False)

    @staticmethod
    def _truncate_native_cmd_desc(desc: object, limit: int = 72) -> str:
        """Truncate a native command/skill description to at most *limit* characters."""
        compact = " ".join(str(desc or "").split())
        if len(compact) <= limit:
            return compact
        return compact[: max(1, limit - 1)].rstrip() + "…"

    @staticmethod
    def _partition_native_commands_and_skills(
        tool_name: str,
        commands: Sequence,
    ) -> tuple[tuple, tuple]:
        """Split *commands* into ``(core_commands, skill_commands)`` safely."""
        partition_fn = getattr(_native_commands_mod, "partition_commands_and_skills", None)
        if callable(partition_fn):
            try:
                core, skills = partition_fn(tool_name, commands)
                return tuple(core), tuple(skills)
            except TypeError:
                pass
        core_list: list = []
        skill_list: list = []
        skill_desc_re = re.compile(r"(?i)(?:\bskill\b|\[skill\]|\(skill\)|技能)")
        for cmd in commands:
            name_lower = str(getattr(cmd, "name", "") or "").strip().casefold()
            desc = str(getattr(cmd, "description", "") or "").strip()
            is_skill = bool(getattr(cmd, "is_skill", False))
            if not is_skill and name_lower != "skills":
                if name_lower.startswith(("skill:", "skills:", "$")) or ":" in name_lower:
                    is_skill = True
                elif skill_desc_re.search(desc):
                    is_skill = True
            if is_skill:
                skill_list.append(cmd)
            else:
                core_list.append(cmd)
        return tuple(core_list), tuple(skill_list)

    @staticmethod
    def build_tool_native_commands_card(
        tool_name: str,
        commands: Sequence,
        *,
        source: str = "static",
        project_id: Optional[str] = None,
        thread_root_id: Optional[str] = None,
    ) -> tuple[str, str]:
        """Build a card showcasing native slash commands & skills for a coding tool."""
        tool = str(tool_name or "").strip().lower() or "tool"
        normalized = normalize_acp_available_commands(commands)
        core_cmds, skill_cmds = SystemBuilder._partition_native_commands_and_skills(
            tool,
            normalized,
        )
        source_key = "system_tool_cmds_source_live" if source == "live" else "system_tool_cmds_source_static"
        elements: list[dict] = [
            {
                "tag": "markdown",
                "content": UI_TEXT[source_key].format(count=len(normalized)),
            }
        ]

        def _nav_payload(action: str) -> dict:
            data = {"action": action, "tool_name": tool, "project_id": project_id}
            if thread_root_id:
                data["thread_root_id"] = thread_root_id
            return data

        nav_buttons = [
            build_callback_button(
                text=UI_TEXT["system_tool_usage_cmd_btn"],
                action=_nav_payload(action_ids.OPEN_TOOL_USAGE),
            ),
            build_callback_button(
                text=UI_TEXT["system_tool_settings_cmd_btn"],
                action=_nav_payload(action_ids.OPEN_TOOL_SETTINGS),
            ),
        ]

        if not normalized:
            elements.append(
                {
                    "tag": "markdown",
                    "content": UI_TEXT["system_tool_cmds_empty"].format(tool=tool),
                }
            )
            elements.append({"tag": "hr"})
            elements.extend(
                build_responsive_layout(nav_buttons, layout="responsive", mobile_force_vertical=False)
            )
        else:
            quick_source = core_cmds or normalized
            quick_cmds = get_zero_arg_quick_commands(quick_source, limit=6)
            if quick_cmds:
                elements.append({"tag": "markdown", "content": UI_TEXT["system_tool_cmds_quick_header"]})
                quick_buttons = []
                for idx, cmd in enumerate(quick_cmds):
                    payload = {
                        "action": action_ids.RUN_NATIVE_TOOL_COMMAND,
                        "tool_name": tool,
                        "command": f"/{cmd.name}",
                        "project_id": project_id,
                    }
                    if thread_root_id:
                        payload["thread_root_id"] = thread_root_id
                    quick_buttons.append(
                        build_callback_button(
                            text=f"▶ /{cmd.name}",
                            action=payload,
                            button_type="primary" if idx == 0 else "default",
                        )
                    )
                elements.extend(
                    build_responsive_layout(quick_buttons, layout="responsive", mobile_force_vertical=False)
                )

            elements.append({"tag": "hr"})
            display_core = core_cmds if core_cmds else normalized
            list_lines = [UI_TEXT["system_tool_cmds_list_header"]]
            display_limit = 14
            for cmd in display_core[:display_limit]:
                usage = f"/{cmd.name} {cmd.input_hint}".strip() if cmd.input_hint else f"/{cmd.name}"
                short_desc = SystemBuilder._truncate_native_cmd_desc(cmd.description, limit=72)
                desc = f" — {short_desc}" if short_desc else ""
                list_lines.append(f"• `{usage}`{desc}")
            if len(display_core) > display_limit:
                list_lines.append(f"• …及另外 {len(display_core) - display_limit} 条核心命令")
            elements.append({"tag": "markdown", "content": "\n".join(list_lines)})

            # Separate Skills summary so long skill lists never bloat the command list.
            if skill_cmds:
                skill_lines = [UI_TEXT["system_tool_cmds_skills_header"].format(count=len(skill_cmds))]
                skill_detail_limit = 6
                for skill in skill_cmds[:skill_detail_limit]:
                    short_desc = SystemBuilder._truncate_native_cmd_desc(skill.description, limit=72)
                    desc = f" — {short_desc}" if short_desc else ""
                    skill_lines.append(f"• `/{skill.name}`{desc}")
                if len(skill_cmds) > skill_detail_limit:
                    remainder = skill_cmds[skill_detail_limit : skill_detail_limit + 12]
                    chips = "、".join(f"`{s.name}`" for s in remainder)
                    more_count = len(skill_cmds) - skill_detail_limit
                    suffix = f" 等共 {more_count} 个" if len(skill_cmds) > skill_detail_limit + 12 else ""
                    skill_lines.append(f"• 其余已加载：{chips}{suffix}")
                elements.append({"tag": "markdown", "content": "\n".join(skill_lines)})
            else:
                elements.append(
                    {
                        "tag": "markdown",
                        "text_size": "notation",
                        "content": UI_TEXT["system_tool_cmds_skills_empty"],
                    }
                )

            elements.append({"tag": "hr"})
            elements.extend(
                build_responsive_layout(nav_buttons, layout="responsive", mobile_force_vertical=False)
            )
            elements.append(
                {
                    "tag": "markdown",
                    "content": f"<font color='grey'>{UI_TEXT['system_tool_cmds_footer_hint'].format(tool=tool)}</font>",
                }
            )

        card = CoreBuilder._wrap_card(
            UI_TEXT["system_tool_cmds_title"].format(tool=SystemBuilder._display_mode_label(tool)),
            "blue",
            elements,
        )
        card["config"]["update_multi"] = True
        card["config"]["summary"] = {
            "content": f"{SystemBuilder._display_mode_label(tool)} 原生命令与 Skills"
        }
        return "interactive", json.dumps(card, ensure_ascii=False)

    @staticmethod
    def build_acp_programming_failed_card(
        tool_name: str,
        model_name: Optional[str],
        reason: str,
        project_id: Optional[str] = None,
        thread_root_id: Optional[str] = None,
        *,
        model_group: Optional[str] = None,
        model_profile: Optional[str] = None,
        model_effort: Optional[str] = None,
        planner_model: Optional[str] = None,
        executor_model: Optional[str] = None,
    ) -> tuple[str, str]:
        """Build the retryable terminal frame after ACP startup fails."""
        tool = str(tool_name or "").strip().lower()
        model = str(model_name or UI_TEXT["system_acp_default_model_option"])
        base = {"tool_name": tool, "project_id": project_id}
        if thread_root_id:
            base["thread_root_id"] = thread_root_id
        retry_value = {
            **base,
            "action": action_ids.SELECT_ACP_MODEL,
            "model_group": model_group,
            "model_profile": model_profile,
            "model_effort": model_effort,
            "model_name": model_name,
            "use_default_model": model_name is None,
        }
        if planner_model:
            retry_value["planner_model"] = planner_model
        if executor_model:
            retry_value["executor_model"] = executor_model
        back_value = {
            **base,
            "action": action_ids.REFRESH_ACP_MODELS,
            "current_model": model_name,
        }
        safe_reason = SystemBuilder._sanitize_card_text(
            reason,
            fallback=UI_TEXT["system_acp_activation_failed_safe"],
        )
        elements = [
            {
                "tag": "markdown",
                "content": UI_TEXT["system_acp_programming_failed_body"].format(
                    model=model,
                    reason=safe_reason,
                ),
            },
            {"tag": "hr"},
            *build_responsive_layout(
                [
                    build_callback_button(
                        text=UI_TEXT["system_acp_retry_activation_btn"],
                        action=retry_value,
                        button_type="primary",
                    ),
                    build_callback_button(
                        text=UI_TEXT["system_acp_back_to_models_btn"],
                        action=back_value,
                    ),
                ],
                layout="mobile",
            ),
        ]
        card = CoreBuilder._wrap_card(
            UI_TEXT["system_acp_programming_failed_title"].format(tool=SystemBuilder._display_mode_label(tool)),
            "orange",
            elements,
        )
        card["config"]["summary"] = {
            "content": "编程模式初始化失败，可在卡片中重试"
        }
        return "interactive", json.dumps(card, ensure_ascii=False)

    @staticmethod
    def build_acp_programming_superseded_card(
        tool_name: str,
        model_name: Optional[str],
        reason: str,
    ) -> tuple[str, str]:
        """Build a terminal frame for an activation that cannot take effect."""
        tool = str(tool_name or "").strip().lower()
        model = str(model_name or UI_TEXT["system_acp_default_model_option"])
        safe_reason = SystemBuilder._sanitize_card_text(
            reason,
            fallback=UI_TEXT["system_acp_activation_superseded"],
        )
        card = CoreBuilder._wrap_card(
            UI_TEXT["system_acp_programming_superseded_title"].format(
                tool=SystemBuilder._display_mode_label(tool)
            ),
            "grey",
            [
                {
                    "tag": "markdown",
                    "content": UI_TEXT[
                        "system_acp_programming_superseded_body"
                    ].format(model=model, reason=safe_reason),
                }
            ],
        )
        card["config"]["summary"] = {
            "content": "本次模型初始化未生效，打开卡片查看状态"
        }
        return "interactive", json.dumps(card, ensure_ascii=False)

    @staticmethod
    def build_tools_list_card(
        tools: list[dict],
        project: Optional[ProjectContext] = None,
        *,
        current_tool: Optional[str] = None,
    ) -> tuple[str, str]:
        """Build a card showing all available ACP tools."""
        elements = []
        raw_pid = getattr(project, "project_id", None) if project else None
        project_id = raw_pid if isinstance(raw_pid, str) else None
        normalized_current = current_tool.strip() if isinstance(current_tool, str) and current_tool.strip() else None
        visible_tool_names = {t["name"] for t in tools if isinstance(t, dict) and t.get("name")}
        visible_current = normalized_current if (normalized_current and normalized_current in visible_tool_names) else None
        cur_meta = get_backend_meta(visible_current) if visible_current else None

        if project:
            compact_path = CoreBuilder._compact_path(getattr(project, "root_path", None), limit=42)
            top_line = f"📁 `{compact_path}`"
            if cur_meta is not None:
                top_line += f" · 当前默认：{cur_meta.emoji} **{cur_meta.display_name}**"
            elements.append({"tag": "markdown", "content": top_line})
            elements.append({"tag": "hr"})
        elif cur_meta is not None:
            elements.append({"tag": "markdown", "content": f"当前默认：{cur_meta.emoji} **{cur_meta.display_name}**"})
            elements.append({"tag": "hr"})

        directory_lines = [UI_TEXT["system_tools_list_header"]]
        buttons = []
        for tool in tools:
            tool_name = tool["name"]
            emoji = tool.get("emoji", "🤖")
            description = tool.get("description", "")
            is_available = bool(tool.get("available", False))
            is_current = bool(visible_current and tool_name == visible_current)
            label = SystemBuilder._display_mode_label(tool_name)

            line = f"• {emoji} **{label}**"
            if description:
                line += f" — {description}"
            if is_current:
                line += " · ✓ 当前"
            elif not is_available:
                line += " · ⚠️ 未就绪"
            directory_lines.append(line)

            btn_text = f"{emoji} {label}"
            if is_current:
                btn_text += " ✓"
            elif not is_available:
                btn_text += " ⚠️"

            _btn_val = {"action": f"enter_{tool_name}", "project_id": project_id}
            _btn = {
                "tag": "button",
                "text": {"tag": "plain_text", "content": btn_text},
                "type": "primary" if (is_available and is_current) else "default",
                "disabled": not is_available,
                "value": _btn_val,
            }
            if is_available:
                _btn["behaviors"] = [{"type": "callback", "value": dict(_btn_val)}]
            buttons.append(_btn)

        elements.append({"tag": "markdown", "content": "\n".join(directory_lines)})
        elements.extend(
            build_responsive_layout(buttons, layout="responsive", mobile_force_vertical=False)
        )

        # Cockpit shortcuts
        tool_extra = {"tool_name": visible_current} if visible_current else {}
        elements.append({"tag": "hr"})
        elements.extend(
            build_responsive_layout(
                [
                    build_callback_button(
                        UI_TEXT["system_tool_usage_settings_btn"],
                        {"action": action_ids.OPEN_TOOL_SETTINGS, "project_id": project_id, **tool_extra},
                        button_type="default" if visible_current else "primary",
                        compact=True,
                    ),
                    build_callback_button(
                        UI_TEXT["system_tool_usage_btn"],
                        {"action": action_ids.OPEN_TOOL_USAGE, "project_id": project_id, **tool_extra},
                        compact=True,
                    ),
                ],
                layout="responsive",
                mobile_force_vertical=False,
            )
        )

        # Status indicator
        available_count = sum(1 for t in tools if t.get("available", False))
        elements.append(
            {
                "tag": "markdown",
                "text_size": "notation",
                "content": UI_TEXT["system_tools_list_footer"].format(
                    available=available_count,
                    total=len(tools),
                ),
            }
        )

        card = CoreBuilder._wrap_card(
            UI_TEXT["system_tools_list_title"],
            "blue",
            elements,
            update_multi=True,
            summary=f"编程工具选择 · {available_count}/{len(tools)} 可用",
        )
        return "interactive", json.dumps(card, ensure_ascii=False)

    @staticmethod
    def build_tools_status_card(
        tools: list[dict],
        active_sessions: dict[str, dict] = None,
        project: Optional[ProjectContext] = None,
        *,
        current_tool: Optional[str] = None,
    ) -> tuple[str, str]:
        """Build a card showing detailed status of all tools."""
        active_sessions = active_sessions or {}
        elements = []
        raw_pid = getattr(project, "project_id", None) if project else None
        project_id = raw_pid if isinstance(raw_pid, str) else None
        normalized_current = current_tool.strip() if isinstance(current_tool, str) and current_tool.strip() else None
        visible_tool_names = {t["name"] for t in tools if isinstance(t, dict) and t.get("name")}
        visible_current = normalized_current if (normalized_current and normalized_current in visible_tool_names) else None

        available_count = sum(1 for t in tools if t.get("available", False))
        summary_lines = [
            f"共 **{len(tools)}** 个工具 · ✅ **{available_count}** 个可用 · 🔴 **{len(active_sessions)}** 个活跃会话"
        ]
        if project:
            compact_path = CoreBuilder._compact_path(getattr(project, "root_path", None), limit=42)
            summary_lines.append(f"📁 `{compact_path}`")
        elements.append({"tag": "markdown", "content": "\n".join(summary_lines)})
        elements.append({"tag": "hr"})

        avail_lines: list[str] = []
        unavail_lines: list[str] = []
        action_buttons: list[dict] = []

        for tool in tools:
            tool_name = tool["name"]
            emoji = tool.get("emoji", "🤖")
            is_available = bool(tool.get("available", False))
            last_used = tool.get("last_used", UI_TEXT["system_never_used"])
            label = SystemBuilder._display_mode_label(tool_name)
            is_current = bool(visible_current and tool_name == visible_current)

            if is_available:
                cur_tag = " · ✓ 当前" if is_current else ""
                active_tag = ""
                if tool_name in active_sessions:
                    session_info = active_sessions[tool_name]
                    msg_count = int(session_info.get("message_count", 0) or 0)
                    compact_cid = SystemBuilder._compact_chat_id(session_info.get("chat_id", "N/A"))
                    active_tag = UI_TEXT["system_tools_status_active_compact"].format(
                        count=msg_count,
                        chat_id=compact_cid,
                    )
                avail_lines.append(f"• {emoji} **{label}**{cur_tag} · {last_used}{active_tag}")

                _status_btn_val = {"action": f"enter_{tool_name}", "project_id": project_id}
                action_buttons.append(
                    build_callback_button(
                        UI_TEXT["system_tools_status_btn_enter"].format(name=label),
                        _status_btn_val,
                        button_type="primary" if is_current else "default",
                        compact=True,
                    )
                )
            else:
                unavail_lines.append(f"• {emoji} {label}（未检测到 CLI）")

        if avail_lines:
            elements.append(
                {
                    "tag": "markdown",
                    "content": "**✅ 可用工具**\n" + "\n".join(avail_lines),
                }
            )
        if unavail_lines:
            elements.append({"tag": "hr"})
            elements.append(
                {
                    "tag": "markdown",
                    "content": "**❌ 未就绪工具**\n" + "\n".join(unavail_lines),
                }
            )

        if action_buttons:
            elements.append({"tag": "hr"})
            elements.extend(
                build_responsive_layout(
                    action_buttons, layout="responsive", mobile_force_vertical=False
                )
            )

        tool_extra = {"tool_name": visible_current} if visible_current else {}
        elements.append({"tag": "hr"})
        elements.extend(
            build_responsive_layout(
                [
                    build_callback_button(
                        UI_TEXT["system_tool_usage_settings_btn"],
                        {"action": action_ids.OPEN_TOOL_SETTINGS, "project_id": project_id, **tool_extra},
                        compact=True,
                    ),
                    build_callback_button(
                        UI_TEXT["system_tool_usage_btn"],
                        {"action": action_ids.OPEN_TOOL_USAGE, "project_id": project_id, **tool_extra},
                        compact=True,
                    ),
                ],
                layout="responsive",
                mobile_force_vertical=False,
            )
        )

        card = CoreBuilder._wrap_card(
            UI_TEXT["system_tools_status_title"],
            "blue",
            elements,
            update_multi=True,
            summary=f"工具状态 · {available_count}/{len(tools)} 可用",
        )
        return "interactive", json.dumps(card, ensure_ascii=False)
