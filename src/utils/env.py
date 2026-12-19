"""Environment variable utilities for subprocess spawning."""

from __future__ import annotations

import getpass
import os
import shutil
import sys
import tempfile
from collections.abc import Callable
from typing import Optional

# Keys that must be removed to avoid nested-session guard crashes
# when spawning ACP / CLI subprocesses from within a wrapper environment.
_GUARD_KEYS = (
    "CLAUDECODE",
    "ANTIGRAVITY_AGENT",
    "ANTIGRAVITY_LS_ADDRESS",
    "ANTIGRAVITY_CSRF_TOKEN",
    "ANTIGRAVITY_CONVERSATION_ID",
    "ANTIGRAVITY_TRAJECTORY_ID",
    "ANTIGRAVITY_SOURCE_METADATA",
)


def is_test_environment() -> bool:
    """Check if we're running in a test environment."""
    # Check for pytest-specific environment variables
    if os.getenv("PYTEST_CURRENT_TEST") is not None:
        return True

    # Check if pytest module is loaded
    if "pytest" in sys.modules:
        return True

    # Check for common test environment markers
    test_markers = ("TESTING", "TEST", "CI")
    for marker in test_markers:
        value = os.getenv(marker)
        if value is not None:
            lower_value = value.strip().lower()
            if lower_value not in ("", "0", "false", "no", "off"):
                return True

    return False


def _ensure_npm_global_in_path(
    env: dict[str, str],
    *,
    explicit_home: str | None = None,
) -> dict[str, str]:
    """Ensure common npm-global bin directories are in PATH.

    GUI-launched or launchd-spawned Python processes often inherit a minimal
    PATH that excludes user-level npm global installs (e.g. ~/.npm-global/bin).
    """
    home = os.path.expanduser("~") if explicit_home is None else explicit_home
    extra_dirs = []
    if home:
        extra_dirs.extend(
            (
                os.path.join(home, ".npm-global", "bin"),
                os.path.join(home, ".local", "bin"),
            )
        )
    extra_dirs.extend(("/opt/homebrew/bin", "/usr/local/bin"))
    current_path = env.get("PATH", "")
    path_parts = current_path.split(os.pathsep) if current_path else []
    path_set = set(path_parts)
    for d in extra_dirs:
        if d not in path_set and os.path.isdir(d):
            path_parts.append(d)
            path_set.add(d)
    env["PATH"] = os.pathsep.join(path_parts)
    return env


def apply_anthropic_betas(env: dict[str, str], model_name: Optional[str]) -> dict[str, str]:
    """Merge ``ANTHROPIC_BETAS`` flags implied by *model_name* into *env*.

    Currently this is the 1M-context beta: when *model_name* carries the
    ``[1m]`` suffix that Claude Code CLI uses, ensure
    ``context-1m-2025-08-07`` is present in ``env['ANTHROPIC_BETAS']``
    (existing values are preserved and de-duplicated).

    Mutates *env* in place and returns it, mirroring
    :func:`_ensure_npm_global_in_path`.
    """
    name = (model_name or "").strip()
    if not name:
        return env

    # Late import keeps this leaf module free of intra-package cycles.
    from src.acp.claude_capabilities import CONTEXT_1M_BETA, is_1m_variant

    if not is_1m_variant(name):
        return env

    existing = (env.get("ANTHROPIC_BETAS") or "").strip()
    if not existing:
        env["ANTHROPIC_BETAS"] = CONTEXT_1M_BETA
        return env

    # De-dup while preserving original ordering.
    parts: list[str] = []
    seen: set[str] = set()
    for raw in existing.split(","):
        token = raw.strip()
        if not token or token in seen:
            continue
        seen.add(token)
        parts.append(token)
    if CONTEXT_1M_BETA not in seen:
        parts.append(CONTEXT_1M_BETA)
    env["ANTHROPIC_BETAS"] = ",".join(parts)
    return env


def build_clean_env(base: Optional[dict[str, str]] = None) -> dict[str, str]:
    """Return a copy of *base* (default: ``os.environ``) with guard keys removed.

    This centralises the ``os.environ.copy(); env.pop("CLAUDECODE", None)``
    pattern used across ACP, agent-session, and provider modules.
    """
    env = dict(base) if base is not None else os.environ.copy()
    for key in _GUARD_KEYS:
        env.pop(key, None)
    get_uid = getattr(os, "getuid", None)
    user_scope = str(get_uid()) if callable(get_uid) else getpass.getuser()
    env.setdefault(
        "UV_CACHE_DIR",
        os.path.join(
            tempfile.gettempdir(),
            f"ghostap-uv-cache-{user_scope}",
        ),
    )
    env = _ensure_npm_global_in_path(
        env,
        explicit_home=None if base is None else env.get("HOME", ""),
    )
    return env


def resolve_executable(
    command: str,
    *,
    which_fn: Callable[..., Optional[str]] | None = None,
    base_env: Optional[dict[str, str]] = None,
) -> Optional[str]:
    """Resolve *command* via ``PATH``, falling back to ``build_clean_env()['PATH']``.

    Minimal service environments (e.g. macOS ``launchd`` or headless cron/systemd
    units) often omit user/Homebrew binary directories such as
    ``/opt/homebrew/bin``, ``~/.local/bin``, ``~/.npm-global/bin``, and
    ``/usr/local/bin``.  When *which_fn* is a single-argument callable (such as
    a test mock patching ``shutil.which`` with ``lambda name: ...``), the
    ``path=`` fallback is skipped cleanly instead of raising ``TypeError``.
    """
    cmd = str(command or "").strip()
    if not cmd:
        return None
    finder = which_fn if which_fn is not None else shutil.which
    if base_env is not None:
        search_path = str(build_clean_env(base_env).get("PATH") or "")
        if not search_path:
            return None
        try:
            return finder(cmd, path=search_path)
        except TypeError:
            return None
    found = finder(cmd)
    if found:
        return found
    current_path = os.environ.get("PATH", "")
    fallback_path = str(build_clean_env().get("PATH") or "")
    if not fallback_path or fallback_path == current_path:
        return None
    try:
        return finder(cmd, path=fallback_path)
    except TypeError:
        return None
