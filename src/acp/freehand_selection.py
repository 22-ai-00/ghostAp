"""Freehand model and reasoning effort selection helpers.

Freehand exposes ACP v1 over stdio via ``freehand [--model MODEL] [--effort EFFORT] acp``.
Note that ``--model`` and ``--effort`` are top-level CLI flags and must precede the
``acp`` subcommand.

Persisted GhostAP selections use a single composite value shaped ``model/effort``:

- ``model`` is a Freehand model slug (or the :data:`FREEHAND_DEFAULT_MODEL_TOKEN`
  sentinel meaning "omit ``--model`` and inherit ``~/.freehand/config.json``");
- ``effort`` is one of :data:`FREEHAND_REASONING_EFFORTS`, mapped to
  ``freehand --effort <level>``.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any, Optional

from ..utils.env import build_clean_env, resolve_executable
from .model_selection import compose_slash_model_effort, split_slash_model_effort
from .options import ACPModelOption, ACPModelSelectionVariant

logger = logging.getLogger(__name__)

#: Effort levels accepted by ``freehand --effort`` (verified via ``freehand --help``).
FREEHAND_REASONING_EFFORTS: tuple[str, ...] = (
    "none",
    "low",
    "medium",
    "high",
    "xhigh",
    "max",
)
_FREEHAND_REASONING_EFFORT_SET = frozenset(FREEHAND_REASONING_EFFORTS)

#: Pseudo-model meaning "Freehand default model" (omit ``--model``).
FREEHAND_DEFAULT_MODEL_TOKEN = "default"

#: Sentinel effort shown in the card dropdown for "omit ``--effort``".
FREEHAND_DEFAULT_EFFORT_TOKEN = "default"


def freehand_home_dir() -> Path:
    """Return the Freehand home directory (honoring ``FREEHAND_HOME``)."""
    override = str(os.environ.get("FREEHAND_HOME") or "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".freehand"


def split_freehand_model_selection(
    value: Optional[str],
) -> tuple[Optional[str], Optional[str]]:
    """Split a persisted ``model/effort`` Freehand selection.

    Only a recognized trailing effort token is removed, so provider-qualified
    model identifiers containing ``/`` remain intact.
    """
    return split_slash_model_effort(
        value,
        allowed_efforts=_FREEHAND_REASONING_EFFORT_SET,
    )


def compose_freehand_model_selection(
    base: str,
    effort: Optional[str],
) -> str:
    """Compose the stable UI/persistence value for a Freehand selection."""
    return compose_slash_model_effort(
        base,
        effort,
        allowed_efforts=_FREEHAND_REASONING_EFFORT_SET,
    )


def load_freehand_config_summary(home: Path | None = None) -> dict[str, Any]:
    """Read safe, non-secret settings from ``$FREEHAND_HOME/config.json``.

    Never returns credentials, API keys, or gateway endpoints.
    """
    root = home or freehand_home_dir()
    cfg_path = root / "config.json"
    try:
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    summary: dict[str, Any] = {}
    for key in ("provider", "model", "reasoning_effort"):
        val = raw.get(key)
        if isinstance(val, str) and val.strip():
            summary[key] = val.strip()
    return summary


def _parse_freehand_models_output(stdout: str) -> list[tuple[str, str]]:
    """Parse ``freehand models`` output lines into ``(slug, description)`` pairs.

    ``freehand models`` prints either ``<slug>`` or ``<slug>  (<display name>)``.
    """
    parsed: list[tuple[str, str]] = []
    seen: set[str] = set()
    for raw_line in (stdout or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        slug = line
        desc = line
        if "  (" in line and line.endswith(")"):
            left, _, right = line.partition("  (")
            candidate_slug = left.strip()
            candidate_name = right[:-1].strip()
            if candidate_slug:
                slug = candidate_slug
                desc = candidate_name or candidate_slug
        if slug in seen:
            continue
        seen.add(slug)
        parsed.append((slug, desc))
    return parsed


def _load_freehand_cached_models(home: Path) -> list[tuple[str, str]]:
    models_path = home / "models.json"
    try:
        raw = json.loads(models_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(raw, dict):
        return []
    models_obj = raw.get("models")
    if not isinstance(models_obj, dict):
        return []
    items: list[tuple[str, str]] = []
    for slug, meta in models_obj.items():
        clean_slug = str(slug or "").strip()
        if not clean_slug:
            continue
        desc = clean_slug
        if isinstance(meta, dict):
            name = str(meta.get("name") or meta.get("display_name") or "").strip()
            if name:
                desc = name
        items.append((clean_slug, desc))
    return items


def _query_freehand_cli_models(timeout: float = 5.0) -> list[tuple[str, str]]:
    binary = resolve_executable("freehand", which_fn=shutil.which)
    if not binary:
        return []
    try:
        proc = subprocess.run(
            [binary, "models"],
            capture_output=True,
            text=True,
            timeout=max(0.5, float(timeout)),
            env=build_clean_env(),
        )
    except Exception:
        logger.debug("[ACP] `freehand models` probe failed", exc_info=True)
        return []
    if proc.returncode != 0:
        return []
    return _parse_freehand_models_output(proc.stdout or "")


def discover_freehand_model_options(
    *,
    timeout: float = 5.0,
    home: Path | None = None,
) -> list[ACPModelOption]:
    """Discover Freehand models & effort variants without spawning an ACP session.

    Spawning ``freehand acp`` + ``session/new`` creates a session directory on disk
    and does not return a model catalog in ``session/new``. Instead, query
    ``freehand models`` with fallback to ``$FREEHAND_HOME/models.json`` and
    ``$FREEHAND_HOME/config.json``.
    """
    root = home or freehand_home_dir()
    cfg = load_freehand_config_summary(root)
    default_model = str(cfg.get("model") or "").strip() or None
    raw_default_effort = str(cfg.get("reasoning_effort") or "").strip().lower()
    default_effort = (
        raw_default_effort
        if raw_default_effort in _FREEHAND_REASONING_EFFORT_SET
        else None
    )

    discovered = _query_freehand_cli_models(timeout=timeout)
    if not discovered:
        discovered = _load_freehand_cached_models(root)

    entries: list[tuple[str, str]] = []
    seen: set[str] = set()
    if default_model:
        matched_desc = next(
            (desc for slug, desc in discovered if slug == default_model),
            default_model,
        )
        entries.append((default_model, matched_desc))
        seen.add(default_model)
    for slug, desc in discovered:
        if slug not in seen:
            entries.append((slug, desc))
            seen.add(slug)

    if not entries:
        entries.append((FREEHAND_DEFAULT_MODEL_TOKEN, FREEHAND_DEFAULT_MODEL_TOKEN))

    options: list[ACPModelOption] = []
    for index, (slug, desc) in enumerate(entries):
        is_default_model = (slug == default_model) if default_model else (index == 0)
        variants: list[ACPModelSelectionVariant] = [
            ACPModelSelectionVariant(
                name=slug,
                model=slug,
                effort=FREEHAND_DEFAULT_EFFORT_TOKEN,
                is_default=(default_effort is None),
            )
        ]
        for level in FREEHAND_REASONING_EFFORTS:
            variants.append(
                ACPModelSelectionVariant(
                    name=compose_freehand_model_selection(slug, level),
                    model=slug,
                    effort=level,
                    is_default=(level == default_effort),
                )
            )
        options.append(
            ACPModelOption(
                name=slug,
                description=desc,
                is_default=is_default_model,
                selection_variants=tuple(variants),
                reasoning_efforts=FREEHAND_REASONING_EFFORTS,
                default_reasoning_effort=default_effort,
            )
        )
    return options
