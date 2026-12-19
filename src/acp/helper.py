"""Small ACP discovery helpers used by explicit configuration surfaces."""

from __future__ import annotations

import dataclasses
import logging
import shutil
import sys
import threading
import time
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path

from ..config import get_settings
from ..mode.backends import ALL_BACKEND_METAS
from ..utils.async_helpers import safe_wait_for
from ..utils.env import resolve_executable
from ..utils.text import get_acp_result_header_text
from .agy_selection import (
    AGY_EFFORT_CONFIG_IDS,
    AGY_MODEL_CONFIG_ID,
    AGY_ORCHESTRATOR_DEFAULT_PROFILE,
    AGY_REASONING_EFFORTS,
    compose_agy_model_selection,
    compose_agy_orchestrator_selection,
    get_agy_orchestrator_spec,
    register_agy_model_display_labels,
)
from .claude_selection import (
    CLAUDE_DEFAULT_EFFORT_TOKEN,
    CLAUDE_DEFAULT_MODEL_TOKEN,
    CLAUDE_REASONING_EFFORTS,
    compose_claude_model_selection,
    split_claude_model_selection,
)
from .dsh_selection import (
    DSH_MODEL_CONFIG_ID,
    DSH_REASONING_CONFIG_ID,
    compose_dsh_model_selection,
    decode_dsh_model_value,
    decode_dsh_reasoning_value,
)
from .model_selection import (
    CODEX_DEFAULT_EFFORT_TOKEN,
    CODEX_DEFAULT_MODEL_TOKEN,
    CODEX_REASONING_EFFORT_ORDER,
    CODEX_REASONING_EFFORTS,
    compose_codex_model_selection,
    split_codex_model_selection,
)
from .options import ACPModelOption, ACPModelSelectionVariant, ACPToolOption
from .providers import get_providers, tool_registry
from .traex_selection import (
    TraexModelMetadata,
    compose_traex_model_selection,
    load_traex_model_metadata,
    split_traex_model_selection,
)

logger = logging.getLogger(__name__)


def __getattr__(name: str):
    if name == "RequestError":
        from acp.exceptions import RequestError

        globals()["RequestError"] = RequestError
        return RequestError
    if name == "spawn_agent_process":
        from acp.stdio import spawn_agent_process

        globals()["spawn_agent_process"] = spawn_agent_process
        return spawn_agent_process
    if name == "GhostAPClient":
        from .client import GhostAPClient

        globals()["GhostAPClient"] = GhostAPClient
        return GhostAPClient
    if name in ("LateFrameTolerantMessageQueue", "build_acp_process_env"):
        from .transport import LateFrameTolerantMessageQueue, build_acp_process_env

        globals()["LateFrameTolerantMessageQueue"] = LateFrameTolerantMessageQueue
        globals()["build_acp_process_env"] = build_acp_process_env
        return globals()[name]
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

_TOOLS = tuple(spec.mode_key for spec in ALL_BACKEND_METAS)
# Tools hidden from auto-discovered listings (e.g. /tools panel) but still
# fully routable when invoked explicitly — see the hidden /claude-w and
# /codex-w bridge commands.
_HIDDEN_TOOLS = frozenset(spec.mode_key for spec in ALL_BACKEND_METAS if not spec.visible_in_tools_list)
_PROBE_TTL = 1800.0
_CODEX_PROBE_TTL = 1800.0
_NEGATIVE_TTL = 300.0

_probe_cache: dict[tuple[str, str], tuple[float, list[ACPModelOption]]] = {}
_negative_cache: dict[tuple[str, str], float] = {}
_cache_generation: dict[tuple[str, str], int] = {}
_cache_version: int = 0
_inflight: dict[tuple[tuple[str, str], int], threading.Event] = {}
_cache_lock = threading.Lock()  # leaf lock: never held while acquiring a LockLevel lock


def _key(tool_name: str, cwd: str | None) -> tuple[str, str]:
    return str(tool_name or "").strip().lower(), str(cwd or "")


def _copy(models: list[ACPModelOption]) -> list[ACPModelOption]:
    return [dataclasses.replace(model) for model in models]


def _mark_default(
    models: list[ACPModelOption], current_model: str | None
) -> list[ACPModelOption]:
    copied = _copy(models)
    selected = str(current_model or "").strip()
    if not selected:
        return copied
    matched_model = next(
        (
            model.name
            for model in copied
            if any(variant.name == selected for variant in model.selection_variants)
            or (not model.selection_variants and model.name == selected)
        ),
        None,
    )
    if matched_model is None:
        return copied
    return [
        dataclasses.replace(
            model,
            is_default=model.name == matched_model,
            selection_variants=tuple(
                dataclasses.replace(variant, is_default=variant.name == selected)
                for variant in model.selection_variants
            ),
        )
        for model in copied
    ]


def _cached(
    key: tuple[str, str], tool_name: str
) -> tuple[list[ACPModelOption] | None, bool]:
    now = time.time()
    ttl = _CODEX_PROBE_TTL if tool_name == "codex" else _PROBE_TTL
    with _cache_lock:
        entry = _probe_cache.get(key)
        if entry and now - entry[0] <= ttl:
            return _copy(entry[1]), False
        if entry:
            _probe_cache.pop(key, None)

        failed_at = _negative_cache.get(key)
        if failed_at and now - failed_at <= _NEGATIVE_TTL:
            return None, True
        if failed_at:
            _negative_cache.pop(key, None)
    return None, False


def _store(
    key: tuple[str, str],
    models: list[ACPModelOption],
    *,
    generation: int,
) -> bool:
    global _cache_version
    with _cache_lock:
        if _cache_generation.get(key, 0) != generation:
            return False
        if models:
            _probe_cache[key] = (time.time(), _copy(models))
            _negative_cache.pop(key, None)
        else:
            _negative_cache[key] = time.time()
        _cache_version += 1
        return True


def get_acp_model_cache_version() -> int:
    """Return a monotonic counter bumped whenever ACP model caches change."""
    with _cache_lock:
        return _cache_version


def is_acp_model_cache_settled(tool_name: str, cwd: str | None = None) -> bool:
    """Return True if ``(tool_name, cwd)`` has a warm positive or negative cache entry.

    CLI backends use static option matrices and are always settled immediately.
    """
    tool = str(tool_name or "").strip().lower()
    if not tool:
        return True

    from ..agent_session.backend_resolver import is_cli_backend

    if is_cli_backend(tool):
        if tool != "claude":
            return True
        from .gateway_models import is_claude_third_party_configured

        if not is_claude_third_party_configured(cwd):
            return True

    models, failed = _cached(_key(tool, cwd), tool)
    if models is not None or failed:
        return True
    if cwd:
        global_models, global_failed = _cached(_key(tool, None), tool)
        if global_models is not None or global_failed:
            return True
    return False


def invalidate_acp_model_cache(
    tool_name: str, cwd: str | None = None
) -> None:
    global _cache_version
    key = _key(tool_name, cwd)
    with _cache_lock:
        _probe_cache.pop(key, None)
        _negative_cache.pop(key, None)
        _cache_generation[key] = _cache_generation.get(key, 0) + 1
        _cache_version += 1


def is_programming_tool_available(
    name: str,
    *,
    allow_sync_probe: bool = False,
    trigger_async_probe: bool = True,
) -> bool:
    """Return runtime availability without confusing CLI and ACP transports."""
    tool = str(name or "").strip().lower()
    if tool not in _TOOLS:
        return False

    try:
        if get_providers().get(tool) is None:
            return False

        # Keep this import local: agent_session imports ACP modules while it is
        # initialized, so a module-level dependency would create an import cycle.
        from ..agent_session.backend_resolver import is_cli_backend

        if is_cli_backend(tool):
            from ..agent_session.backend_resolver import cli_command_for_agent

            command = cli_command_for_agent(tool)
            return bool(command and resolve_executable(command, which_fn=shutil.which))

        return bool(
            tool_registry.get_availability(
                tool,
                allow_sync_probe=allow_sync_probe,
                trigger_async_probe=trigger_async_probe,
            )
        )
    except Exception:
        logger.debug(
            "[ACP] programming tool availability check failed for %s",
            tool,
            exc_info=True,
        )
        return False


def list_acp_tools() -> list[ACPToolOption]:
    """Return the available members of the supported ACP backends."""
    providers = get_providers()
    descriptions = get_acp_result_header_text()
    tools: list[ACPToolOption] = []
    for name in _TOOLS:
        if name in _HIDDEN_TOOLS:
            continue
        provider = providers.get(name)
        if provider is None:
            continue
        available = is_programming_tool_available(
            name,
            allow_sync_probe=True,
            trigger_async_probe=False,
        )
        if available:
            tools.append(
                ACPToolOption(
                    name=name,
                    description=descriptions.get(f"tool_desc_{name}") or name,
                    is_default=name == "coco",
                )
            )
    return tools


def _probe_timeout(explicit: float | None) -> float:
    if explicit is not None:
        return max(0.1, float(explicit))
    try:
        return max(0.1, float(get_settings().acp_model_probe_timeout))
    except Exception:
        return 15.0


def _fallback(tool_name: str, current_model: str | None) -> list[ACPModelOption]:
    selected = str(current_model or "").strip()
    if not selected or tool_name == "codex":
        return []
    return [ACPModelOption(name=selected, description=selected, is_default=True)]


def _claude_cli_fallback(current_model: str | None) -> list[ACPModelOption]:
    """Synthetic effort dimension for the local ``claude``/``claude-w`` CLIs.

    CLI backends expose no model catalog over ACP, so the card would render
    plain buttons and reasoning effort could never be picked.  The Claude
    Code CLI accepts a static ``--effort`` set (low/medium/high/xhigh/max),
    hence we synthesise the matrix ourselves:

    - one pseudo-model :data:`CLAUDE_DEFAULT_MODEL_TOKEN` meaning "let the
      CLI/gateway pick the model" (the bridge then omits ``--model``);
    - plus the saved explicit base (if any), so a previously stored
      ``base[1m]/effort`` selection round-trips;
    - every base gets a "default effort" variant (``--effort`` omitted) plus
      one variant per supported level.

    The matrix is intentionally static: it never depends on probing.
    """
    saved_base, saved_effort = split_claude_model_selection(current_model)
    bases: list[str] = [CLAUDE_DEFAULT_MODEL_TOKEN]
    if saved_base and saved_base != CLAUDE_DEFAULT_MODEL_TOKEN:
        bases.append(saved_base)

    options: list[ACPModelOption] = []
    for base in bases:
        variants: list[ACPModelSelectionVariant] = [
            ACPModelSelectionVariant(
                name=base,
                model=base,
                effort=CLAUDE_DEFAULT_EFFORT_TOKEN,
                is_default=(base == saved_base and saved_effort is None)
                or (base == CLAUDE_DEFAULT_MODEL_TOKEN and saved_base is None),
            )
        ]
        for level in CLAUDE_REASONING_EFFORTS:
            variants.append(
                ACPModelSelectionVariant(
                    name=compose_claude_model_selection(base, level),
                    model=base,
                    effort=level,
                    is_default=base == saved_base and level == saved_effort,
                )
            )
        options.append(
            ACPModelOption(
                name=base,
                description=base,
                is_default=base == saved_base
                or (base == CLAUDE_DEFAULT_MODEL_TOKEN and saved_base is None),
                selection_variants=tuple(variants),
                reasoning_efforts=CLAUDE_REASONING_EFFORTS,
            )
        )
    return options


def _ensure_claude_current_model(
    models: list[ACPModelOption],
    current_model: str | None,
) -> list[ACPModelOption]:
    """Ensure a saved Claude base/effort selection round-trips against a gateway catalog."""
    copied = _copy(models)
    saved_base, _saved_effort = split_claude_model_selection(current_model)
    if saved_base and not any(opt.name == saved_base for opt in copied):
        variants: list[ACPModelSelectionVariant] = [
            ACPModelSelectionVariant(
                name=saved_base,
                model=saved_base,
                effort=CLAUDE_DEFAULT_EFFORT_TOKEN,
                is_default=False,
            ),
            *[
                ACPModelSelectionVariant(
                    name=compose_claude_model_selection(saved_base, level),
                    model=saved_base,
                    effort=level,
                    is_default=False,
                )
                for level in CLAUDE_REASONING_EFFORTS
            ],
        ]
        copied.append(
            ACPModelOption(
                name=saved_base,
                description=saved_base,
                is_default=False,
                selection_variants=tuple(variants),
                reasoning_efforts=CLAUDE_REASONING_EFFORTS,
            )
        )
    return _mark_default(copied, current_model)


def _fetch_claude_gateway_models_cached(
    cwd: str | None,
    current_model: str | None,
    probe_timeout: float | None,
) -> list[ACPModelOption]:
    """Single-flight cached discovery for Claude third-party gateway models."""
    from .gateway_models import discover_claude_gateway_model_options

    tool = "claude"
    key = _key(tool, cwd)
    timeout = _probe_timeout(probe_timeout)
    while True:
        models, failed = _cached(key, tool)
        if models is not None:
            return _ensure_claude_current_model(models, current_model)
        if failed:
            return _claude_cli_fallback(current_model)

        leader = False
        with _cache_lock:
            generation = _cache_generation.get(key, 0)
            flight_key = (key, generation)
            event = _inflight.get(flight_key)
            if event is None:
                event = threading.Event()
                _inflight[flight_key] = event
                leader = True

        if leader:
            models, failed = _cached(key, tool)
            if models is not None or failed:
                with _cache_lock:
                    _inflight.pop(flight_key, None)
                event.set()
                return (
                    _ensure_claude_current_model(models, current_model)
                    if models is not None
                    else _claude_cli_fallback(current_model)
                )
            break

        event.wait(timeout=timeout + 5.0)
        with _cache_lock:
            invalidated = _cache_generation.get(key, 0) != generation
        if invalidated:
            continue
        models, _failed = _cached(key, tool)
        return (
            _ensure_claude_current_model(models, current_model)
            if models is not None
            else _claude_cli_fallback(current_model)
        )

    try:
        discovered = discover_claude_gateway_model_options(
            cwd,
            current_model=None,
            timeout=timeout,
        )
        _store(key, discovered, generation=generation)
    except Exception:
        logger.debug("[ACP] Claude gateway model discovery failed", exc_info=True)
        discovered = []
        _store(key, [], generation=generation)
    finally:
        with _cache_lock:
            _inflight.pop(flight_key, None)
        event.set()

    return (
        _ensure_claude_current_model(discovered, current_model)
        if discovered
        else _claude_cli_fallback(current_model)
    )


def _codex_cli_fallback(current_model: str | None) -> list[ACPModelOption]:
    """Synthetic effort dimension for the local ``codex-w`` CLI.

    Mirrors :func:`_claude_cli_fallback`: the codex-w bridge speaks no ACP
    catalog, so the model card would render plain buttons and reasoning effort
    could never be chosen.  The Codex CLI accepts a static effort ladder (see
    :data:`CODEX_REASONING_EFFORT_ORDER`), hence we synthesise:

    - one pseudo-model :data:`CODEX_DEFAULT_MODEL_TOKEN` meaning "let the
      codex-w gateway wrapper pick the model" (the bridge then omits the model
      override);
    - plus the saved explicit base (if any), so a stored ``model/effort``
      selection round-trips;
    - every base gets a "default effort" variant (override omitted) plus one
      variant per supported level.

    The matrix is static and never depends on probing.
    """
    saved_base, saved_effort = split_codex_model_selection(current_model)
    bases: list[str] = [CODEX_DEFAULT_MODEL_TOKEN]
    if saved_base and saved_base != CODEX_DEFAULT_MODEL_TOKEN:
        bases.append(saved_base)

    options: list[ACPModelOption] = []
    for base in bases:
        variants: list[ACPModelSelectionVariant] = [
            ACPModelSelectionVariant(
                name=base,
                model=base,
                effort=CODEX_DEFAULT_EFFORT_TOKEN,
                is_default=(base == saved_base and saved_effort is None)
                or (base == CODEX_DEFAULT_MODEL_TOKEN and saved_base is None),
            )
        ]
        for level in CODEX_REASONING_EFFORT_ORDER:
            variants.append(
                ACPModelSelectionVariant(
                    name=compose_codex_model_selection(base, level),
                    model=base,
                    effort=level,
                    is_default=base == saved_base and level == saved_effort,
                )
            )
        options.append(
            ACPModelOption(
                name=base,
                description=base,
                is_default=base == saved_base
                or (base == CODEX_DEFAULT_MODEL_TOKEN and saved_base is None),
                selection_variants=tuple(variants),
                reasoning_efforts=CODEX_REASONING_EFFORT_ORDER,
            )
        )
    return options


def _config_models(response: object, selected: str) -> list[ACPModelOption]:
    """Read the standard model select option from a new-session response."""
    root = _config_option(response, "model")
    if root is None:
        return []
    default = selected or str(getattr(root, "current_value", "") or "").strip()
    return _options(_flatten_config_options(root), default, value_field="value")


def _options(
    values: list[object], selected: str, *, value_field: str = "model_id"
) -> list[ACPModelOption]:
    models: list[ACPModelOption] = []
    seen: set[str] = set()
    for value in values:
        name = str(getattr(value, value_field, "") or "").strip()
        if not name or name in seen:
            continue
        seen.add(name)
        models.append(
            ACPModelOption(
                name=name,
                description=str(
                    getattr(value, "description", "")
                    or getattr(value, "name", "")
                    or name
                ).strip(),
                is_default=name == selected,
            )
        )
    return models


def _iter_option_items(raw: object) -> Iterable[object]:
    if (
        raw is None
        or isinstance(raw, (str, bytes, bytearray, Mapping))
        or not isinstance(raw, Iterable)
    ):
        return ()
    return raw


def _config_option(response: object, *identifiers: str) -> object | None:
    expected = {
        stripped
        for value in identifiers
        if value and (stripped := str(value).strip())
    }
    if not expected:
        return None
    for wrapped in _iter_option_items(getattr(response, "config_options", None)):
        root = getattr(wrapped, "root", wrapped)
        if getattr(root, "type", None) == "boolean":
            continue
        category = getattr(root, "category", None)
        keys = {str(getattr(root, "id", "") or "").strip()}
        if isinstance(category, str):
            keys.add(category.strip())
        keys.discard("")
        if keys & expected:
            return root
    return None


def _reasoning_effort_capability(response: object) -> tuple[tuple[str, ...], str | None]:
    root = _config_option(response, "reasoning_effort", "thought_level")
    if root is None:
        return (), None
    values: list[str] = []
    for option in _flatten_config_options(root):
        effort = str(getattr(option, "value", "") or "").strip().lower()
        if effort in CODEX_REASONING_EFFORTS and effort not in values:
            values.append(effort)
    current = str(getattr(root, "current_value", "") or "").strip().lower()
    return tuple(values), current if current in values else None


def _flatten_config_options(root: object) -> list[object]:
    flattened: list[object] = []
    for option in _iter_option_items(getattr(root, "options", None)):
        if option is None:
            continue
        nested = getattr(option, "options", None)
        if nested is not None:
            flattened.extend(
                item for item in _iter_option_items(nested) if item is not None
            )
        else:
            flattened.append(option)
    return flattened


async def _discover_effort_matrix_options(
    connection: object,
    response: object,
    *,
    config_id: str,
    label: str,
    current_value: str,
    items: list[tuple[ACPModelOption, str]],
    capability_fn,
    compose_fn,
    fallback_name_fn=lambda v: v,
) -> list[ACPModelOption]:
    session_id = str(getattr(response, "session_id", "") or "").strip()
    discovered: list[ACPModelOption] = []
    for live, probe_value in items:
        authority = response if probe_value == current_value else None
        if authority is None and session_id:
            try:
                authority = await connection.set_config_option(
                    config_id=config_id,
                    session_id=session_id,
                    value=probe_value,
                )
            except Exception as exc:
                from ..utils.errors import get_error_detail

                logger.warning(
                    "[ACP] %s model capability probe failed model=%s err=%s",
                    label,
                    probe_value,
                    get_error_detail(exc),
                )
        efforts, default_effort = capability_fn(authority)
        variants = tuple(
            ACPModelSelectionVariant(
                name=compose_fn(probe_value, effort),
                model=live.name,
                effort=effort,
                is_default=effort == default_effort,
            )
            for effort in efforts
        ) or (
            ACPModelSelectionVariant(
                name=fallback_name_fn(probe_value),
                model=live.name,
                is_default=True,
            ),
        )
        discovered.append(
            dataclasses.replace(
                live,
                is_default=probe_value == current_value,
                selection_variants=variants,
                reasoning_efforts=efforts,
                default_reasoning_effort=default_effort,
            )
        )
    return discovered


async def discover_codex_model_options(
    connection: object,
    response: object,
) -> list[ACPModelOption]:
    """Build a per-model Codex matrix from authoritative ACP update responses."""
    model_root = _config_option(response, "model")
    if model_root is None:
        return []
    current_model = str(getattr(model_root, "current_value", "") or "").strip()
    live_models = _options(
        _flatten_config_options(model_root),
        current_model,
        value_field="value",
    )
    return await _discover_effort_matrix_options(
        connection,
        response,
        config_id="model",
        label="Codex",
        current_value=current_model,
        items=[(live, live.name) for live in live_models],
        capability_fn=_reasoning_effort_capability,
        compose_fn=compose_codex_model_selection,
    )


def build_traex_model_options(
    live_models: Sequence[ACPModelOption],
    metadata: Sequence[TraexModelMetadata],
) -> list[ACPModelOption]:
    """Intersect live Traex models with exact profile/Effort metadata."""
    by_name = {
        name: model
        for model in metadata
        for name in (model.config_name, model.slug)
        if name
    }
    result: list[ACPModelOption] = []
    for live in live_models:
        model_metadata = by_name.get(live.name)
        variants: list[ACPModelSelectionVariant] = []
        default_effort: str | None = None
        if model_metadata is not None:
            for profile in model_metadata.profiles:
                if profile.profile == "standard":
                    default_effort = profile.default_effort
                if profile.reasoning_efforts:
                    variants.extend(
                        ACPModelSelectionVariant(
                            name=compose_traex_model_selection(
                                live.name,
                                profile.profile,
                                effort,
                            ),
                            model=live.name,
                            profile=profile.profile,
                            effort=effort,
                            is_default=effort == profile.default_effort,
                        )
                        for effort in profile.reasoning_efforts
                    )
                else:
                    variants.append(
                        ACPModelSelectionVariant(
                            name=compose_traex_model_selection(
                                live.name,
                                profile.profile,
                                None,
                            ),
                            model=live.name,
                            profile=profile.profile,
                            is_default=True,
                        )
                    )
        if not variants:
            variants.append(
                ACPModelSelectionVariant(
                    name=live.name,
                    model=live.name,
                    profile="standard",
                    is_default=True,
                )
            )
        result.append(
            dataclasses.replace(
                live,
                selection_variants=tuple(variants),
                default_reasoning_effort=default_effort,
            )
        )
    return result


def _response_models(
    response: object, current_model: str | None
) -> list[ACPModelOption]:
    state = getattr(response, "models", None)
    selected = str(
        current_model or getattr(state, "current_model_id", "") or ""
    ).strip()
    models = _options(list(getattr(state, "available_models", None) or ()), selected)
    return models or _config_models(response, selected)


def _dsh_reasoning_capability(response: object) -> tuple[tuple[str, ...], str | None]:
    root = _config_option(response, DSH_REASONING_CONFIG_ID, "thought_level")
    if root is None:
        return (), None
    efforts: list[str] = []
    for option in _flatten_config_options(root):
        effort = decode_dsh_reasoning_value(
            str(getattr(option, "value", "") or "")
        )
        if effort and effort not in efforts:
            efforts.append(effort)
    current = decode_dsh_reasoning_value(
        str(getattr(root, "current_value", "") or "")
    )
    return tuple(efforts), current if current in efforts else None


async def discover_dsh_model_options(
    connection: object,
    response: object,
) -> list[ACPModelOption]:
    """Build exact DSH provider/model/Effort variants from ACP config options."""
    model_root = _config_option(response, DSH_MODEL_CONFIG_ID, "model")
    if model_root is None:
        return []
    current_value = str(getattr(model_root, "current_value", "") or "").strip()
    items: list[tuple[ACPModelOption, str]] = []
    for option in _flatten_config_options(model_root):
        raw_value = str(getattr(option, "value", "") or "").strip()
        if not raw_value:
            continue
        try:
            provider, model = decode_dsh_model_value(raw_value)
        except ValueError:
            continue
        display_name = f"{provider}/{model}"
        live = ACPModelOption(
            name=display_name,
            description=str(
                getattr(option, "description", "")
                or getattr(option, "name", "")
                or display_name
            ).strip(),
        )
        items.append((live, raw_value))
    return await _discover_effort_matrix_options(
        connection,
        response,
        config_id=DSH_MODEL_CONFIG_ID,
        label="DSH",
        current_value=current_value,
        items=items,
        capability_fn=_dsh_reasoning_capability,
        compose_fn=compose_dsh_model_selection,
        fallback_name_fn=compose_dsh_model_selection,
    )


def _agy_thought_level_capability(response: object) -> tuple[tuple[str, ...], str | None]:
    root = _config_option(response, *AGY_EFFORT_CONFIG_IDS)
    if root is None:
        return (), None
    values: list[str] = []
    for option in _flatten_config_options(root):
        effort = str(getattr(option, "value", "") or "").strip().lower()
        if effort in AGY_REASONING_EFFORTS and effort not in values:
            values.append(effort)
    current = str(getattr(root, "current_value", "") or "").strip().lower()
    return tuple(values), current if current in values else None


def _is_agy_enterprise_tier(response: object) -> bool:
    for attr in ("field_meta", "_meta"):
        meta = getattr(response, attr, None)
        if not isinstance(meta, Mapping):
            continue
        agy_meta = meta.get("antigravity")
        if not isinstance(agy_meta, Mapping):
            continue
        tier = agy_meta.get("tier")
        if not isinstance(tier, Mapping):
            continue
        tier_id = str(tier.get("id") or "").strip().casefold()
        tier_name = str(tier.get("name") or "").strip().casefold()
        if "enterprise" in tier_id or "enterprise" in tier_name:
            return True
    return False


def _register_agy_available_model_labels(
    response: object,
    discovered: Sequence[ACPModelOption],
) -> None:
    model_root = _config_option(response, AGY_MODEL_CONFIG_ID)
    base_names: dict[str, str] = {}
    if model_root is not None:
        for opt in _flatten_config_options(model_root):
            val = str(getattr(opt, "value", "") or "").strip()
            name = str(getattr(opt, "name", "") or "").strip()
            if val and name:
                base_names[val] = name

    base_ids = sorted({opt.name for opt in discovered if opt.name}, key=len, reverse=True)
    state = getattr(response, "models", None)
    available = getattr(state, "available_models", None) or ()
    labels: dict[tuple[str, str], str] = {}
    for item in available:
        model_id = str(getattr(item, "model_id", "") or "").strip()
        display_name = str(getattr(item, "name", "") or "").strip()
        if not model_id or not display_name:
            continue
        for base_id in base_ids:
            prefix = f"{base_id}-"
            if model_id.startswith(prefix):
                effort = model_id[len(prefix) :].strip().lower()
                if effort in AGY_REASONING_EFFORTS:
                    labels[(base_id, effort)] = display_name
                break
    register_agy_model_display_labels(labels, base_names=base_names)


def _enrich_agy_orchestrator_options(
    discovered: list[ACPModelOption],
) -> list[ACPModelOption]:
    by_name = {option.name: option for option in discovered}
    enriched: list[ACPModelOption] = []
    for option in discovered:
        spec = get_agy_orchestrator_spec(option.name)
        if spec is None or option.reasoning_efforts:
            enriched.append(option)
            continue
        planner_opt = by_name.get(spec.planner_model_id)
        executor_opt = by_name.get(spec.executor_model_id)
        if (
            planner_opt is None
            or executor_opt is None
            or not planner_opt.reasoning_efforts
            or not executor_opt.reasoning_efforts
        ):
            enriched.append(option)
            continue
        default_executor = (
            executor_opt.default_reasoning_effort
            if executor_opt.default_reasoning_effort in executor_opt.reasoning_efforts
            else executor_opt.reasoning_efforts[0]
        )
        variants: list[ACPModelSelectionVariant] = [
            ACPModelSelectionVariant(
                name=option.name,
                model=option.name,
                profile=AGY_ORCHESTRATOR_DEFAULT_PROFILE,
                effort=None,
                is_default=True,
            )
        ]
        for planner_effort in planner_opt.reasoning_efforts:
            for executor_effort in executor_opt.reasoning_efforts:
                variants.append(
                    ACPModelSelectionVariant(
                        name=compose_agy_orchestrator_selection(
                            option.name,
                            planner_effort,
                            executor_effort,
                        ),
                        model=option.name,
                        profile=planner_effort,
                        effort=executor_effort,
                        is_default=(executor_effort == default_executor),
                    )
                )
        enriched.append(
            dataclasses.replace(
                option,
                selection_variants=tuple(variants),
                reasoning_efforts=planner_opt.reasoning_efforts,
                default_reasoning_effort=executor_opt.default_reasoning_effort,
            )
        )
    return enriched


async def discover_agy_model_options(
    connection: object,
    response: object,
) -> list[ACPModelOption]:
    """Build a per-model AGY matrix from live ACP model and thought_level options."""
    model_root = _config_option(response, AGY_MODEL_CONFIG_ID)
    if model_root is None:
        return _response_models(response, None)
    current_model = str(getattr(model_root, "current_value", "") or "").strip()
    live_models = _options(
        _flatten_config_options(model_root),
        current_model,
        value_field="value",
    )
    discovered = await _discover_effort_matrix_options(
        connection,
        response,
        config_id=AGY_MODEL_CONFIG_ID,
        label="AGY",
        current_value=current_model,
        items=[(live, live.name) for live in live_models],
        capability_fn=_agy_thought_level_capability,
        compose_fn=compose_agy_model_selection,
    )
    _register_agy_available_model_labels(response, discovered)
    if not _is_agy_enterprise_tier(response):
        discovered = _enrich_agy_orchestrator_options(discovered)
    from .agy_selection import AGY_DEFAULT_MODEL_ID

    if any(opt.name == AGY_DEFAULT_MODEL_ID for opt in discovered):
        discovered = [
            dataclasses.replace(opt, is_default=(opt.name == AGY_DEFAULT_MODEL_ID))
            for opt in discovered
        ]
    return discovered


async def _probe_acp_models(
    tool_name: str, cwd: str | None, current_model: str | None = None
) -> list[ACPModelOption]:
    if tool_name == "freehand":
        import asyncio

        from .freehand_selection import discover_freehand_model_options

        return await asyncio.to_thread(discover_freehand_model_options)
    if tool_name == "codex":
        import asyncio

        from .gateway_models import discover_codex_gateway_models

        gateway_models = await asyncio.to_thread(discover_codex_gateway_models, cwd)
        if gateway_models:
            return gateway_models
    request_error_cls = getattr(sys.modules[__name__], "RequestError")
    try:
        return await _probe_acp_models_once(tool_name, cwd)
    except request_error_cls as exc:
        # A retired model in traecli.toml can prevent session/new from exposing
        # any capabilities. Bootstrap only this disposable discovery session;
        # the returned catalog must still come from the live ACP connection.
        if tool_name != "traex" or "metadata could not be resolved" not in str(exc.data):
            raise
        metadata = load_traex_model_metadata()
        if not metadata:
            raise
        selected, _, _ = split_traex_model_selection(current_model)
        candidate = next(
            (model for model in metadata if selected in {model.config_name, model.slug}),
            metadata[0],
        )
        logger.info("[ACP] retry Traex discovery with available bootstrap model=%s", candidate.config_name)
        return await _probe_acp_models_once(tool_name, cwd, candidate.config_name)


async def _probe_acp_models_once(
    tool_name: str, cwd: str | None, bootstrap_model: str | None = None
) -> list[ACPModelOption]:
    """Start one provider-neutral ACP session and read its declared models."""
    provider = get_providers().get(tool_name)
    if provider is None:
        return []
    command, args = provider.get_serve_command(bootstrap_model)

    mod = sys.modules[__name__]
    client_cls = getattr(mod, "GhostAPClient")
    spawn_fn = getattr(mod, "spawn_agent_process")
    build_env_fn = getattr(mod, "build_acp_process_env")
    queue_cls = getattr(mod, "LateFrameTolerantMessageQueue")

    client = client_cls(on_event=lambda _event: None)
    async with spawn_fn(
        client,
        command,
        *args,
        env=build_env_fn(command, args),
        cwd=cwd or str(Path.cwd()),
        queue=queue_cls(),
    ) as (connection, _process):
        await connection.initialize(protocol_version=1)
        response = await connection.new_session(cwd=cwd or str(Path.cwd()))
        if tool_name == "codex":
            return await discover_codex_model_options(connection, response)
        if tool_name == "dsh":
            return await discover_dsh_model_options(connection, response)
        if tool_name in {"agy", "agy_b"}:
            return await discover_agy_model_options(connection, response)
        if tool_name == "traex":
            # Traex applies model changes through ``session/set_config_option``.
            # Some adapter versions also expose the older ``models`` state but
            # populate it with only a synthetic "TraeX active model" entry.
            # Prefer the catalog attached to the authoritative config option so
            # that this compatibility sentinel cannot hide the real choices.
            models = _config_models(response, "") or _response_models(response, None)
            return build_traex_model_options(
                models,
                load_traex_model_metadata(),
            )
        return _response_models(response, None)


def _probe_blocking(
    tool_name: str,
    cwd: str | None,
    current_model: str | None,
    timeout: float,
) -> list[ACPModelOption]:
    from ..utils.async_helpers import run_async
    from ..utils.errors import get_error_detail

    try:
        return run_async(
            safe_wait_for(
                _probe_acp_models(tool_name, cwd, current_model),
                timeout=timeout,
                action=f"ACP {tool_name} 模型探测",
            )
        ) or []
    except Exception as exc:
        logger.warning(
            "[ACP] model probe failed tool=%s err=%s",
            tool_name,
            get_error_detail(exc),
        )
        return []


def get_cached_acp_models(
    tool_name: str,
    cwd: str | None = None,
    current_model: str | None = None,
) -> list[ACPModelOption]:
    """Return cached or static backend models without blocking on ACP probes.

    CLI backends return their static option matrix immediately. ACP backends
    return copies of warm cache entries only, returning ``[]`` on a cache miss
    so capability discovery never spawns synchronous ACP subprocesses.
    """
    tool = str(tool_name or "").strip().lower()
    if not tool:
        return []

    from ..agent_session.backend_resolver import is_cli_backend, is_codex_cli_backend

    if is_cli_backend(tool):
        if is_codex_cli_backend(tool):
            return _codex_cli_fallback(current_model)
        if tool == "claude":
            models, _failed = _cached(_key(tool, cwd), tool)
            if models:
                return _ensure_claude_current_model(models, current_model)
            if cwd:
                global_models, _global_failed = _cached(_key(tool, None), tool)
                if global_models:
                    return _ensure_claude_current_model(global_models, current_model)
            else:
                now = time.time()
                with _cache_lock:
                    for (cached_tool, _cached_cwd), (
                        cached_at,
                        cached_models,
                    ) in list(_probe_cache.items()):
                        if (
                            cached_tool == tool
                            and now - cached_at <= _PROBE_TTL
                            and cached_models
                        ):
                            return _ensure_claude_current_model(
                                _copy(cached_models), current_model
                            )
        return _claude_cli_fallback(current_model)

    key = _key(tool, cwd)
    models, failed = _cached(key, tool)
    if models is not None:
        return _mark_default(models, current_model)
    if failed:
        return []

    if cwd:
        global_models, global_failed = _cached(_key(tool, None), tool)
        if global_models is not None:
            return _mark_default(global_models, current_model)
        if global_failed:
            return []
    else:
        now = time.time()
        ttl = _CODEX_PROBE_TTL if tool == "codex" else _PROBE_TTL
        with _cache_lock:
            for (cached_tool, _cached_cwd), (cached_at, cached_models) in list(_probe_cache.items()):
                if cached_tool != tool:
                    continue
                if now - cached_at <= ttl and cached_models:
                    return _mark_default(_copy(cached_models), current_model)
    return []


def fetch_acp_models(
    tool_name: str,
    cwd: str | None,
    current_model: str | None = None,
    probe_timeout: float | None = None,
) -> list[ACPModelOption]:
    """Read backend-declared models with bounded, single-flight caching."""
    tool = str(tool_name or "").strip().lower()

    # CLI backends do not expose an ACP session model catalog.  The Claude
    # Code CLI (and the claude-w sibling) accepts a static --effort set, so
    # synthesise a base[1m]/effort dimension rather than a bare saved value;
    # the codex-w bridge accepts a model + model_reasoning_effort pair and gets
    # its own matrix.  Other CLI tools preserve just the saved explicit model.
    # An empty result represents the backend default without spawning an
    # unsupported ACP server process.
    from ..agent_session.backend_resolver import is_cli_backend, is_codex_cli_backend

    if is_cli_backend(tool):
        if is_codex_cli_backend(tool):
            return _codex_cli_fallback(current_model)
        if tool == "claude":
            from .gateway_models import is_claude_third_party_configured

            if is_claude_third_party_configured(cwd):
                return _fetch_claude_gateway_models_cached(
                    cwd, current_model, probe_timeout
                )
        return _claude_cli_fallback(current_model)

    key = _key(tool, cwd)
    timeout = _probe_timeout(probe_timeout)
    while True:
        models, failed = _cached(key, tool)
        if models is not None:
            return _mark_default(models, current_model)
        if failed:
            return _fallback(tool, current_model)

        leader = False
        with _cache_lock:
            generation = _cache_generation.get(key, 0)
            flight_key = (key, generation)
            event = _inflight.get(flight_key)
            if event is None:
                event = threading.Event()
                _inflight[flight_key] = event
                leader = True

        if leader:
            # A previous leader may have filled the cache after our first
            # miss but before this flight was registered.  Recheck while our
            # reservation prevents another probe for the same generation.
            models, failed = _cached(key, tool)
            if models is not None or failed:
                with _cache_lock:
                    _inflight.pop(flight_key, None)
                event.set()
                return (
                    _mark_default(models, current_model)
                    if models is not None
                    else _fallback(tool, current_model)
                )
            break
        event.wait(timeout=timeout + 5.0)
        with _cache_lock:
            invalidated = _cache_generation.get(key, 0) != generation
        if invalidated:
            continue
        models, _failed = _cached(key, tool)
        return (
            _mark_default(models, current_model)
            if models is not None
            else _fallback(tool, current_model)
        )

    try:
        models = _probe_blocking(tool, cwd, current_model, timeout)
        _store(key, models, generation=generation)
    finally:
        with _cache_lock:
            _inflight.pop(flight_key, None)
        event.set()

    return _mark_default(models, current_model) if models else _fallback(tool, current_model)


def kickoff_acp_model_preheat(
    tool_names: list[str], cwd: str
) -> threading.Thread | None:
    """Populate model caches in one best-effort background thread."""
    tools = list(
        dict.fromkeys(
            name
            for raw in tool_names
            if (name := str(raw or "").strip().lower()) in _TOOLS
        )
    )
    if not tools:
        return None

    def preheat() -> None:
        def preheat_one(tool: str) -> None:
            started = time.monotonic()
            try:
                models = fetch_acp_models(tool, cwd)
                logger.info(
                    "[ACP] model preheat tool=%s count=%d duration_ms=%.1f",
                    tool,
                    len(models),
                    (time.monotonic() - started) * 1000,
                )
            except Exception as exc:
                from ..utils.errors import get_error_detail

                logger.info(
                    "[ACP] model preheat tool=%s failed=%s duration_ms=%.1f",
                    tool,
                    get_error_detail(exc),
                    (time.monotonic() - started) * 1000,
                )

        workers = [
            threading.Thread(
                target=preheat_one,
                args=(tool,),
                name=f"acp-model-preheat-{tool}",
                daemon=True,
            )
            for tool in tools
        ]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join()

    thread = threading.Thread(target=preheat, name="acp-model-preheat", daemon=True)
    thread.start()
    return thread


from .session_keys import SessionKeyCodec  # noqa: E402,F401 — compatibility re-export
