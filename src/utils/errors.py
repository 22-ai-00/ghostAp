import asyncio
import logging
import os
import re
from collections.abc import Iterator
from typing import Optional, Union

logger = logging.getLogger(__name__)

__all__ = [
    "GhostAPError",
    "sanitize_futures_msg",
    "classify_timeout",
    "fmt_error",
    "get_error_detail",
    "fmt_exception",
    "log_exception",
    "safe_error_message",
    "classify_startup_failure_reason",
    "redact_sensitive",
]

"""Unified error formatting and base exception for user-facing messages.

All user-facing error messages should use these helpers to ensure consistent
formatting (emoji prefix, Chinese language, action-based structure).

Convention:
    ❌  Hard failure (action failed, cannot proceed)
    ⚠️  Warning / partial failure (action completed with issues)
    ⏱️  Timeout (action took too long)
"""

# ---------------------------------------------------------------------------
# Feishu API Error Codes
# ---------------------------------------------------------------------------
LARK_CODE_MESSAGE_NOT_FOUND = 230001
LARK_CODE_MESSAGE_RECALLED = 230020


class GhostAPError(Exception):
    """Base exception for GhostAP domain errors.

    Carries a user-facing message (Chinese) and an optional machine-readable
    ``action`` tag for logging/metrics.

    Can also carry structured data for QuickAction buttons.
    """

    def __init__(self, message: str, *, action: str = "", quick_actions: list[str] = None, context: dict = None):
        super().__init__(message)
        self.action = action
        self.quick_actions = quick_actions or []
        self.context = context or {}


# ---------------------------------------------------------------------------
# User-facing message formatters
# ---------------------------------------------------------------------------

_CHAIN_MAX_DEPTH = 10

# stdlib concurrent.futures 在 TimeoutError 中注入的内部诊断格式，不应暴露给用户。
# 示例: "1 (of 5) futures unfinished", "3 (of 5) futures unfinished"
_FUTURES_UNFINISHED_RE = re.compile(r"\d+\s*\(of\s*\d+\)\s*futures?\s*unfinished")

# ---------------------------------------------------------------------------
# Safe message mapping — exception type name -> user-friendly message
# ---------------------------------------------------------------------------

_SAFE_MESSAGES: dict[str, str] = {
    "TimeoutError": "执行超时",
    "asyncio.TimeoutError": "执行超时",
    "ConnectionError": "连接失败",
    "ConnectionRefusedError": "连接失败",
    "ConnectionResetError": "连接失败",
    "OSError": "系统资源暂时不可用",
    "MemoryError": "系统资源不足，请稍后重试",
    "PermissionError": "权限不足",
    "FileNotFoundError": "所需资源未找到",
    "RuntimeError": "执行过程中出现异常，请重试",
    "ValueError": "内部错误，请联系管理员",
    "KeyError": "执行过程中出现异常，请重试",
    "TypeError": "执行过程中出现异常，请重试",
    "QueueFullError": "当前任务队列已满，请稍后重试",
    "TaskQueueFullError": "当前任务队列已满，请稍后重试",
    "ExecutorQueueFullError": "系统繁忙，请稍后重试",
}

_DEFAULT_SAFE_MESSAGE = "执行过程中出现异常，请稍后重试"

# Patterns that indicate sensitive runtime internals (paths, frames, addresses)
_SENSITIVE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"/[\w./]+\.py", re.IGNORECASE),  # File paths
    re.compile(r"line \d+", re.IGNORECASE),  # Line numbers
    re.compile(r"Traceback \(most recent", re.IGNORECASE),  # Stack traces
    re.compile(r"File \"[^\"]+\"", re.IGNORECASE),  # File references
    re.compile(r"\w+Error\(", re.IGNORECASE),  # Exception constructors
    re.compile(r"\w+Exception\(", re.IGNORECASE),  # Exception constructors
    re.compile(r"0x[0-9a-fA-F]+"),  # Memory addresses
    re.compile(r"(password|secret|token|key|credential)s?\s*[=:]", re.IGNORECASE),  # Bare credential labels
)

_SAFE_CMD_BASENAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,40}$")
_MISSING_EXEC_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"未找到\s*(?:.+?)\s*可执行文件(?:\s*[:：]\s*([^\s（()）]+))?"),
    re.compile(r"未检测到\s*([^\s]+)\s*CLI\s*可执行文件"),
    re.compile(r"`?([A-Za-z0-9._/-]+)`?\s+(?:was\s+)?not\s+found(?:\s+in\s+PATH)?", re.IGNORECASE),
)
_MISSING_EXEC_GENERIC_RE = re.compile(r"not found in PATH|No such file or directory", re.IGNORECASE)
_INVALID_MODEL_RE = re.compile(
    r"invalid\s+(?:agy|acp|codex|claude|freehand|model)|unsupported\s+model",
    re.IGNORECASE,
)


def _iter_exception_chain(
    exc: BaseException,
    *,
    max_depth: int = _CHAIN_MAX_DEPTH,
) -> Iterator[BaseException]:
    """Yield *exc* and chained ``__cause__`` / ``__context__`` errors without cycles."""
    seen: set[int] = set()
    stack: list[tuple[BaseException, int]] = [(exc, 0)]
    while stack:
        current, depth = stack.pop(0)
        obj_id = id(current)
        if obj_id in seen or depth > max_depth:
            continue
        seen.add(obj_id)
        yield current
        if depth >= max_depth:
            continue
        for attr in ("__cause__", "__context__"):
            chained = getattr(current, attr, None)
            if isinstance(chained, BaseException) and id(chained) not in seen:
                stack.append((chained, depth + 1))


def _safe_command_basename(raw_cmd: str | None) -> str:
    """Extract a safe command basename without exposing filesystem paths."""
    if not raw_cmd:
        return ""
    stripped = str(raw_cmd).strip().strip("`'\"")
    if not stripped:
        return ""
    basename = os.path.basename(stripped)
    return basename if _SAFE_CMD_BASENAME_RE.match(basename) else ""


def classify_startup_failure_reason(
    exc: BaseException,
    *,
    tool_name: str = "",
) -> Optional[str]:
    """Classify a backend startup exception into a safe, actionable Chinese hint.

    Returns ``None`` when the exception does not match a known category so
    callers keep their existing generic safe fallback message.
    """
    label = str(tool_name or "").strip()
    prefix = f"{label} " if label else "ACP "
    target = label or "ACP"

    chain = list(_iter_exception_chain(exc))

    # 1. Stale running process / module import mismatch
    if any(isinstance(err, ImportError) for err in chain):
        return "检测到本地代码或依赖已变更，运行中服务模块不一致，请执行 ./restart.sh 重启本地服务后重试"

    # 2. Startup timeout
    if classify_timeout(exc):
        return f"{prefix}会话启动超时，请重试"

    # 3. Missing CLI/ACP executable
    for err in chain:
        msg = str(err) if err is not None else ""
        if not msg:
            continue
        for pattern in _MISSING_EXEC_PATTERNS:
            match = pattern.search(msg)
            if match:
                raw_cmd = match.group(1) if match.lastindex and match.lastindex >= 1 else None
                cmd_basename = _safe_command_basename(raw_cmd)
                if cmd_basename:
                    return f"未找到 {target} 可执行文件（{cmd_basename}），请检查 CLI 安装与 PATH 环境后重试"
                return f"未找到 {target} 可执行文件，请检查 CLI 安装与 PATH 环境后重试"
        if _MISSING_EXEC_GENERIC_RE.search(msg):
            return f"未找到 {target} 可执行文件，请检查 CLI 安装与 PATH 环境后重试"
    if any(isinstance(err, FileNotFoundError) for err in chain):
        return f"未找到 {target} 可执行文件或工作目录不存在，请检查 CLI 安装与项目路径后重试"

    # 4. Permission error
    if any(isinstance(err, PermissionError) for err in chain):
        return f"{prefix}启动权限不足，请检查 CLI 可执行权限或项目目录权限后重试"

    # 5. Invalid model/configuration
    for err in chain:
        if isinstance(err, ValueError) and _INVALID_MODEL_RE.search(str(err) or ""):
            return f"{prefix}模型配置无效或不受支持，请返回模型选择重新选择"

    return None


def sanitize_futures_msg(msg: str) -> str:
    """清洗 stdlib 的 \"N (of M) futures unfinished\" 内部诊断信息。

    当 concurrent.futures.as_completed(timeout) 超时时，会抛出包含该格式信息的 TimeoutError，
    这对用户没有帮助，应该被替换成干净的中文提示或直接去掉。
    """
    cleaned = _FUTURES_UNFINISHED_RE.sub("", str(msg)).strip()
    return cleaned if cleaned else "操作超时，请稍后重试"


def classify_timeout(
    exc: BaseException,
    *,
    elapsed_s: float | None = None,
    timeout_s: float | None = None,
) -> bool:
    """Determine whether *exc* should be classified as a timeout error.

    Returns ``True`` if *exc* is itself a ``TimeoutError`` /
    ``asyncio.TimeoutError``, **or** if any exception in its
    ``__cause__`` / ``__context__`` chain is a timeout type (detected by
    :func:`_has_timeout_in_chain`).

    Heuristic detection (when *elapsed_s* and *timeout_s* are both provided):
    If the elapsed time is >= 80% of the timeout threshold **and** the
    exception message (or any message in the ``__cause__`` / ``__context__``
    chain) contains "Internal error" (case-insensitive), the exception is
    also classified as a timeout. This catches backends that surface
    JSON-RPC -32603 "Internal error" instead of raising a proper
    TimeoutError when a session start times out.

    This is the single source of truth for timeout classification — callers
    should prefer this over hand-rolling ``isinstance`` + chain-walk.
    """
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
        return True
    if _has_timeout_in_chain(exc):
        return True

    # Heuristic: "Internal error" + elapsed time close to timeout threshold
    if elapsed_s is not None and timeout_s is not None and timeout_s > 0:
        if elapsed_s >= timeout_s * 0.8:
            if _has_internal_error_in_chain(exc):
                return True

    return False


def _has_internal_error_in_chain(err: BaseException, *, _depth: int = 0) -> bool:
    """Walk __cause__ / __context__ looking for an "Internal error" message.

    The match is case-insensitive. Returns ``True`` as soon as one is found
    (max 10 levels deep).
    """
    if _depth >= _CHAIN_MAX_DEPTH:
        return False
    msg = str(err) if err is not None else ""
    if "internal error" in msg.lower():
        return True
    for attr in ("__cause__", "__context__"):
        chained = getattr(err, attr, None)
        if chained is None:
            continue
        if _has_internal_error_in_chain(chained, _depth=_depth + 1):
            return True
    return False


def _has_timeout_in_chain(err: BaseException, *, _depth: int = 0) -> bool:
    """Walk __cause__ / __context__ for a wrapped TimeoutError (max 10 levels).

    Detects:
    - ``TimeoutError`` / ``asyncio.TimeoutError`` via isinstance
    - Third-party timeout types (``TimeoutExpired``, ``ReadTimeout``,
      ``ConnectTimeout``) via class-name matching
    """
    if _depth >= _CHAIN_MAX_DEPTH:
        return False
    for attr in ("__cause__", "__context__"):
        chained = getattr(err, attr, None)
        if chained is None:
            continue
        if isinstance(chained, (TimeoutError, asyncio.TimeoutError)):
            return True
        try:
            tn = type(chained).__name__
        except Exception:
            tn = ""
        if tn in ("TimeoutExpired", "ReadTimeout", "ConnectTimeout"):
            return True
        if _has_timeout_in_chain(chained, _depth=_depth + 1):
            return True
    return False


def fmt_error(action: str, detail: Union[str, Exception] = "") -> str:
    """Format a hard-failure message."""
    if isinstance(detail, Exception):
        if isinstance(detail, (TimeoutError, asyncio.TimeoutError)):
            msg = _FUTURES_UNFINISHED_RE.sub("", str(detail)).strip()
            if not msg:
                detail = "操作超时，请稍后重试"
            else:
                detail = f"操作超时 ({msg})"
        elif _has_timeout_in_chain(detail):
            # Exception wraps a TimeoutError in its chain
            inner_msg = _FUTURES_UNFINISHED_RE.sub("", str(detail)).strip()
            if not inner_msg:
                detail = "操作超时，请稍后重试"
            else:
                detail = f"操作超时 ({inner_msg})"
        else:
            detail = str(detail)

    if detail:
        return f"❌ {action}失败: {detail}"
    return f"❌ {action}失败"


def get_error_detail(exc: Exception, *, default: str = "未知错误") -> str:
    """统一把异常转成可展示的 detail（不含 "❌ 失败" 前缀）。

    所有返回值都会经过敏感数据脱敏处理。
    """
    try:
        formatted = fmt_error("", exc)
    except Exception:
        formatted = ""
    s = str(formatted or "")

    # 典型输出："❌ 失败: xxx" / "❌ 失败"
    if s.startswith("❌ "):
        if "失败: " in s:
            tail = s.split("失败: ", 1)[1]
            tail = str(tail or "").strip()
            if tail:
                return redact_sensitive(tail)
        if s.endswith("失败"):
            msg = str(exc or "").strip()
            return redact_sensitive(msg or default)

    # 非标准格式：保持原样
    return redact_sensitive(s)


def fmt_exception(action: str, exc: BaseException) -> str:
    """Format an unexpected exception for the user."""
    if classify_timeout(exc):
        return f"❌ {action}超时: 操作耗时过长，请重试"
    return f"❌ {action}异常: {str(exc) or repr(exc)}"


def log_exception(logger: logging.Logger, msg: str, exc: Exception, level: int = logging.ERROR) -> None:
    """Log an exception with appropriate level.

    Downgrades known business logic exceptions (GhostAPError or any exception
    carrying ``is_ghostap_error = True``) to WARNING.
    """
    if isinstance(exc, GhostAPError) or getattr(exc, "is_ghostap_error", False):
        logger.warning(f"{msg}: {get_error_detail(exc)}")
    else:
        logger.log(level, msg, exc_info=exc)


def safe_error_message(exc: Union[BaseException, str, None]) -> str:
    """Convert an exception or error string to a safe user-facing message.

    Ensures that raw exception details (stack traces, file paths, class names)
    are never exposed to users. Maps exceptions to predefined safe messages.

    Args:
        exc: An exception instance, error string, or None.

    Returns:
        A safe, user-friendly error message string.
    """
    if exc is None:
        return _DEFAULT_SAFE_MESSAGE

    if isinstance(exc, str):
        # String errors: apply redact_sensitive first (consistent with exception handling)
        redacted = redact_sensitive(exc)
        # Check if redaction removed all meaningful content
        if not redacted.strip() or all(part.strip() in ("", "[redacted]") for part in redacted.split()):
            return _DEFAULT_SAFE_MESSAGE
        # Cap length for user display
        return redacted[:80] if len(redacted) <= 80 else _DEFAULT_SAFE_MESSAGE

    # Map by exception type name
    exc_type_name = type(exc).__name__
    exc_module = type(exc).__module__ or ""

    # Try full qualified name first, then just class name
    full_name = f"{exc_module}.{exc_type_name}" if exc_module != "builtins" else exc_type_name
    safe_msg = _SAFE_MESSAGES.get(full_name) or _SAFE_MESSAGES.get(exc_type_name)

    if safe_msg:
        # Log mapped exceptions with full stack trace for observability
        logger.warning(
            "Mapped exception %s -> user message: %s",
            full_name,
            safe_msg,
            exc_info=exc,
        )
        return safe_msg

    # Log unmapped exceptions with full stack trace for debugging
    logger.warning(
        "Unmapped exception type %s: %s",
        full_name,
        redact_sensitive(str(exc)[:200]),
        exc_info=exc,
    )
    return _DEFAULT_SAFE_MESSAGE


def redact_sensitive(text: str) -> str:
    """Remove sensitive information from a text string.

    Delegates credential redaction to :mod:`src.utils.redact` while masking
    file paths, line numbers, stack traces, and memory addresses with '[redacted]'.
    """
    if not text:
        return text

    from .redact import redact_sensitive as _redact_credentials

    result = _redact_credentials(text)
    result = re.sub(r"<redacted(?::[^>]*)?>", "[redacted]", result)
    for pattern in _SENSITIVE_PATTERNS:
        result = pattern.sub("[redacted]", result)

    return result
