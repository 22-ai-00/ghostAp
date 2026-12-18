"""Third-party gateway model discovery for Claude and Codex local configurations.

Reads local Claude (``~/.claude/settings.json``, ``settings.local.json``, and
project ``.claude/`` overrides) and Codex (``~/.codex/config.toml`` and project
``.codex/config.toml``) configurations using Python stdlib only, then queries
the configured third-party ``/v1/models`` endpoint with bounded timeouts and
loopback proxy bypass.

Credentials and auth headers are used strictly in-memory for the HTTP GET
request and are never logged, persisted, or returned in model metadata.
"""

from __future__ import annotations

import json
import logging
import os
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .claude_selection import (
    CLAUDE_DEFAULT_EFFORT_TOKEN,
    CLAUDE_DEFAULT_MODEL_TOKEN,
    CLAUDE_REASONING_EFFORTS,
    compose_claude_model_selection,
    split_claude_model_selection,
)
from .model_selection import (
    CODEX_DEFAULT_EFFORT_TOKEN,
    CODEX_REASONING_EFFORT_ORDER,
    CODEX_REASONING_EFFORTS,
    compose_codex_model_selection,
)
from .options import ACPModelOption, ACPModelSelectionVariant

logger = logging.getLogger(__name__)

_DEFAULT_GATEWAY_TIMEOUT_S = 3.0
_MAX_GATEWAY_TIMEOUT_S = 5.0
_MAX_RESPONSE_BYTES = 2 * 1024 * 1024
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "0.0.0.0"})
_OFFICIAL_ANTHROPIC_HOSTS = frozenset({"api.anthropic.com"})
_OFFICIAL_OPENAI_HOSTS = frozenset({"api.openai.com", "chatgpt.com"})
_TRUTHY_FLAGS = frozenset({"1", "true", "yes", "on"})

_CLAUDE_FALLBACK_ENV_MODEL_KEYS: tuple[str, ...] = (
    "ANTHROPIC_MODEL",
    "ANTHROPIC_DEFAULT_OPUS_MODEL",
    "ANTHROPIC_DEFAULT_SONNET_MODEL",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL",
    "ANTHROPIC_DEFAULT_FABLE_MODEL",
)


@dataclass(frozen=True)
class GatewayModelEntry:
    """One model entry returned by a third-party gateway ``/v1/models`` endpoint."""

    model_id: str
    display_name: str = ""
    description: str = ""


def _allow_host_gateway_probe(*, explicit_home_or_dir: bool) -> bool:
    """Avoid hitting the developer's host ~/.claude or ~/.codex proxy in unit tests."""
    if explicit_home_or_dir:
        return True
    return os.getenv("PYTEST_CURRENT_TEST") is None


def _is_http_url(raw: str) -> bool:
    parsed = urllib.parse.urlparse(raw)
    return parsed.scheme in {"http", "https"} and bool(parsed.hostname)


def _url_hostname(raw: str) -> str:
    return (urllib.parse.urlparse(raw).hostname or "").strip().lower()


def _is_loopback_url(raw: str) -> bool:
    return _url_hostname(raw) in _LOOPBACK_HOSTS


def _append_query_params(url: str, query_params: Mapping[str, Any] | None) -> str:
    if not query_params:
        return url
    pairs = [
        (str(k), str(v))
        for k, v in query_params.items()
        if str(k or "").strip() and v is not None
    ]
    if not pairs:
        return url
    parsed = urllib.parse.urlsplit(url)
    existing = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    merged = existing + pairs
    return urllib.parse.urlunsplit(
        (
            parsed.scheme,
            parsed.netloc,
            parsed.path,
            urllib.parse.urlencode(merged),
            parsed.fragment,
        )
    )


def _parse_models_payload(payload: Any) -> list[GatewayModelEntry]:
    """Parse OpenAI/Anthropic/custom JSON responses into deduplicated entries."""
    raw_items: Any = None
    if isinstance(payload, dict):
        if isinstance(payload.get("data"), list):
            raw_items = payload.get("data")
        elif isinstance(payload.get("models"), list):
            raw_items = payload.get("models")
    elif isinstance(payload, list):
        raw_items = payload

    if not isinstance(raw_items, list):
        return []

    entries: list[GatewayModelEntry] = []
    seen: set[str] = set()
    for item in raw_items:
        model_id = ""
        display_name = ""
        description = ""
        if isinstance(item, str):
            model_id = item.strip()
        elif isinstance(item, Mapping):
            model_id = str(
                item.get("id") or item.get("model_id") or item.get("name") or ""
            ).strip()
            display_name = str(item.get("display_name") or "").strip()
            description = str(
                item.get("description")
                or display_name
                or item.get("owned_by")
                or ""
            ).strip()
        if not model_id or model_id in seen:
            continue
        seen.add(model_id)
        entries.append(
            GatewayModelEntry(
                model_id=model_id,
                display_name=display_name,
                description=description,
            )
        )
    return entries


def _urlopen_json(
    url: str,
    headers: Mapping[str, str],
    *,
    timeout: float,
) -> Any:
    req = urllib.request.Request(url, headers=dict(headers), method="GET")
    if _is_loopback_url(url):
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        cm = opener.open(req, timeout=timeout)
    else:
        cm = urllib.request.urlopen(req, timeout=timeout)
    with cm as resp:
        raw = resp.read(_MAX_RESPONSE_BYTES + 1)
        if len(raw) > _MAX_RESPONSE_BYTES:
            logger.warning("[ACP] gateway models response exceeded size cap url=%s", url)
            return None
        return json.loads(raw.decode("utf-8", errors="replace"))


def _fetch_gateway_models_http(
    urls: Sequence[str],
    headers: Mapping[str, str],
    *,
    timeout: float = _DEFAULT_GATEWAY_TIMEOUT_S,
    fallback_headers: Mapping[str, str] | None = None,
) -> list[GatewayModelEntry]:
    """Query candidate ``/v1/models`` URLs with bounded timeout and safe error handling."""
    bounded_timeout = min(max(0.5, float(timeout)), _MAX_GATEWAY_TIMEOUT_S)
    for url in urls:
        if not _is_http_url(url):
            continue
        try:
            payload = _urlopen_json(url, headers, timeout=bounded_timeout)
            entries = _parse_models_payload(payload)
            if entries:
                return entries
        except urllib.error.HTTPError as exc:
            if exc.code in {401, 403} and fallback_headers:
                try:
                    payload = _urlopen_json(
                        url,
                        fallback_headers,
                        timeout=bounded_timeout,
                    )
                    entries = _parse_models_payload(payload)
                    if entries:
                        return entries
                except Exception:
                    logger.debug(
                        "[ACP] gateway models fallback auth failed url=%s",
                        url,
                    )
            else:
                logger.debug(
                    "[ACP] gateway models HTTP error status=%s url=%s",
                    exc.code,
                    url,
                )
        except Exception:
            logger.debug("[ACP] gateway models probe failed url=%s", url)
    return []


# ---------------------------------------------------------------------------
# Claude third-party gateway discovery
# ---------------------------------------------------------------------------


def claude_config_dir() -> Path:
    """Return Claude Code's config directory (honoring ``CLAUDE_CONFIG_DIR``)."""
    override = str(os.environ.get("CLAUDE_CONFIG_DIR") or "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".claude"


def _read_json_dict(path: Path) -> dict[str, Any]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _same_path(left: Path, right: Path) -> bool:
    try:
        return left.resolve() == right.resolve()
    except OSError:
        return left == right


def load_claude_effective_config(
    cwd: str | None = None,
    *,
    config_dir: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[dict[str, str], str | None]:
    """Resolve effective Claude env & default model matching Claude Code layering.

    Claude Code overlays ``settings.json["env"]`` onto the process environment
    in ascending precedence: user ``settings.json`` -> user ``settings.local.json``
    -> project ``.claude/settings.json`` -> project ``.claude/settings.local.json``.
    """
    effective_env: dict[str, str] = dict(env if env is not None else os.environ)
    configured_model: str | None = None

    root_dir = config_dir if config_dir is not None else claude_config_dir()
    candidate_dirs: list[Path] = [root_dir]
    if cwd:
        project_claude = Path(cwd).expanduser() / ".claude"
        if not _same_path(project_claude, root_dir):
            candidate_dirs.append(project_claude)

    for directory in candidate_dirs:
        for filename in ("settings.json", "settings.local.json"):
            data = _read_json_dict(directory / filename)
            if not data:
                continue
            raw_env = data.get("env")
            if isinstance(raw_env, Mapping):
                for key, val in raw_env.items():
                    k = str(key or "").strip()
                    if not k or val is None:
                        continue
                    if isinstance(val, (str, int, float, bool)):
                        effective_env[k] = str(val)
            raw_model = data.get("model")
            if isinstance(raw_model, str) and raw_model.strip():
                configured_model = raw_model.strip()

    return effective_env, configured_model


def is_claude_third_party_configured(
    cwd: str | None = None,
    *,
    config_dir: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> bool:
    """Return True when Claude Code is configured against a third-party gateway."""
    explicit = (
        config_dir is not None
        or env is not None
        or bool(str(os.environ.get("CLAUDE_CONFIG_DIR") or "").strip())
    )
    if not _allow_host_gateway_probe(explicit_home_or_dir=explicit):
        return False

    effective_env, _configured_model = load_claude_effective_config(
        cwd,
        config_dir=config_dir,
        env=env,
    )
    base_url = str(effective_env.get("ANTHROPIC_BASE_URL") or "").strip()
    if not base_url or not _is_http_url(base_url):
        return False

    host = _url_hostname(base_url)
    if host not in _OFFICIAL_ANTHROPIC_HOSTS:
        return True
    discovery_flag = (
        str(effective_env.get("CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY") or "")
        .strip()
        .lower()
    )
    return discovery_flag in _TRUTHY_FLAGS


def _build_claude_option_for_base(
    base: str,
    *,
    display_name: str,
    description: str,
    saved_base: str | None,
    saved_effort: str | None,
) -> ACPModelOption:
    is_default_model = (base == saved_base) or (
        base == CLAUDE_DEFAULT_MODEL_TOKEN and saved_base is None
    )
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
                is_default=(base == saved_base and level == saved_effort),
            )
        )
    return ACPModelOption(
        name=base,
        description=description or base,
        is_default=is_default_model,
        selection_variants=tuple(variants),
        reasoning_efforts=CLAUDE_REASONING_EFFORTS,
        display_name=display_name,
    )


def discover_claude_gateway_model_options(
    cwd: str | None = None,
    *,
    current_model: str | None = None,
    timeout: float = _DEFAULT_GATEWAY_TIMEOUT_S,
    config_dir: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> list[ACPModelOption]:
    """Discover Claude models from a configured third-party Anthropic gateway."""
    explicit = (
        config_dir is not None
        or env is not None
        or bool(str(os.environ.get("CLAUDE_CONFIG_DIR") or "").strip())
    )
    if not _allow_host_gateway_probe(explicit_home_or_dir=explicit):
        return []

    effective_env, configured_model = load_claude_effective_config(
        cwd,
        config_dir=config_dir,
        env=env,
    )
    base_url = str(effective_env.get("ANTHROPIC_BASE_URL") or "").strip()
    if not base_url or not _is_http_url(base_url):
        return []
    host = _url_hostname(base_url)
    discovery_flag = (
        str(effective_env.get("CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY") or "")
        .strip()
        .lower()
    )
    if host in _OFFICIAL_ANTHROPIC_HOSTS and discovery_flag not in _TRUTHY_FLAGS:
        return []

    trimmed_base = base_url.rstrip("/")
    if trimmed_base.endswith("/v1"):
        urls = [f"{trimmed_base}/models"]
    else:
        urls = [f"{trimmed_base}/v1/models", f"{trimmed_base}/models"]

    auth_token = str(effective_env.get("ANTHROPIC_AUTH_TOKEN") or "").strip()
    api_key = str(effective_env.get("ANTHROPIC_API_KEY") or "").strip()

    headers: dict[str, str] = {
        "anthropic-version": "2023-06-01",
        "Accept": "application/json",
    }
    if auth_token:
        headers["Authorization"] = f"Bearer {auth_token}"
    if api_key:
        headers["x-api-key"] = api_key

    fallback_headers: dict[str, str] | None = None
    if auth_token and not api_key:
        fallback_headers = {
            "anthropic-version": "2023-06-01",
            "Accept": "application/json",
            "x-api-key": auth_token,
        }
    elif api_key and not auth_token:
        fallback_headers = {
            "anthropic-version": "2023-06-01",
            "Accept": "application/json",
            "Authorization": f"Bearer {api_key}",
        }

    entries = _fetch_gateway_models_http(
        urls,
        headers,
        timeout=timeout,
        fallback_headers=fallback_headers,
    )

    if not entries:
        fallback_ids: list[str] = []
        seen_ids: set[str] = set()
        candidates = [configured_model] + [
            str(effective_env.get(k) or "").strip()
            for k in _CLAUDE_FALLBACK_ENV_MODEL_KEYS
        ]
        for candidate in candidates:
            if candidate and candidate != CLAUDE_DEFAULT_MODEL_TOKEN and candidate not in seen_ids:
                seen_ids.add(candidate)
                fallback_ids.append(candidate)
        entries = [GatewayModelEntry(model_id=mid) for mid in fallback_ids]

    if not entries:
        return []

    saved_base, saved_effort = split_claude_model_selection(current_model)
    default_display = ""
    if configured_model:
        matched_entry = next(
            (item for item in entries if item.model_id == configured_model),
            None,
        )
        default_label = (
            matched_entry.display_name
            if (matched_entry is not None and matched_entry.display_name)
            else configured_model
        )
        default_display = f"default（当前: {default_label}）"

    options: list[ACPModelOption] = [
        _build_claude_option_for_base(
            CLAUDE_DEFAULT_MODEL_TOKEN,
            display_name=default_display,
            description=default_display or CLAUDE_DEFAULT_MODEL_TOKEN,
            saved_base=saved_base,
            saved_effort=saved_effort,
        )
    ]
    seen_names: set[str] = {CLAUDE_DEFAULT_MODEL_TOKEN}
    for entry in entries:
        if entry.model_id in seen_names:
            continue
        seen_names.add(entry.model_id)
        display_name = (
            entry.display_name
            if (entry.display_name and entry.display_name != entry.model_id)
            else ""
        )
        options.append(
            _build_claude_option_for_base(
                entry.model_id,
                display_name=display_name,
                description=entry.description or entry.display_name or entry.model_id,
                saved_base=saved_base,
                saved_effort=saved_effort,
            )
        )

    if saved_base and saved_base not in seen_names:
        options.append(
            _build_claude_option_for_base(
                saved_base,
                display_name="",
                description=saved_base,
                saved_base=saved_base,
                saved_effort=saved_effort,
            )
        )

    return options


# ---------------------------------------------------------------------------
# Codex third-party gateway discovery
# ---------------------------------------------------------------------------


def codex_home_dir() -> Path:
    """Return Codex's config directory (honoring ``CODEX_HOME``)."""
    override = str(os.environ.get("CODEX_HOME") or "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".codex"


def _read_toml_dict(path: Path) -> dict[str, Any]:
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}
    return raw if isinstance(raw, dict) else {}


def load_codex_effective_config(
    cwd: str | None = None,
    *,
    codex_home: Path | None = None,
) -> dict[str, Any]:
    """Load and merge ``~/.codex/config.toml`` with optional ``<cwd>/.codex/config.toml``."""
    home = codex_home if codex_home is not None else codex_home_dir()
    merged: dict[str, Any] = _read_toml_dict(home / "config.toml")

    if cwd:
        project_codex = Path(cwd).expanduser() / ".codex"
        if not _same_path(project_codex, home):
            project_cfg = _read_toml_dict(project_codex / "config.toml")
            if project_cfg:
                for key, value in project_cfg.items():
                    if key in {"model_providers", "profiles"} and isinstance(value, Mapping):
                        existing = merged.get(key)
                        base_table = dict(existing) if isinstance(existing, Mapping) else {}
                        for sub_k, sub_v in value.items():
                            if isinstance(sub_v, Mapping) and isinstance(
                                base_table.get(sub_k), Mapping
                            ):
                                combined = dict(base_table[sub_k])
                                combined.update(sub_v)
                                base_table[sub_k] = combined
                            else:
                                base_table[sub_k] = sub_v
                        merged[key] = base_table
                    else:
                        merged[key] = value

    active_profile = str(merged.get("profile") or "").strip()
    profiles = merged.get("profiles")
    if active_profile and isinstance(profiles, Mapping):
        profile_cfg = profiles.get(active_profile)
        if isinstance(profile_cfg, Mapping):
            for key in ("model", "model_provider", "model_reasoning_effort"):
                val = profile_cfg.get(key)
                if isinstance(val, str) and val.strip():
                    merged[key] = val.strip()

    return merged


def _read_codex_auth_openai_key(home: Path) -> str:
    auth = _read_json_dict(home / "auth.json")
    for key in ("OPENAI_API_KEY", "api_key"):
        val = auth.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _resolve_codex_third_party_provider(
    cfg: Mapping[str, Any],
    env: Mapping[str, str],
    home: Path,
) -> tuple[str, dict[str, str], Mapping[str, Any] | None, str | None, str | None] | None:
    """Return ``(base_url, headers, query_params, configured_model, configured_effort)``."""
    configured_model = str(cfg.get("model") or "").strip() or None
    raw_effort = str(cfg.get("model_reasoning_effort") or "").strip().lower()
    configured_effort = raw_effort if raw_effort in CODEX_REASONING_EFFORTS else None

    provider_name = str(cfg.get("model_provider") or "").strip()
    providers = cfg.get("model_providers")
    if provider_name and isinstance(providers, Mapping):
        provider = providers.get(provider_name)
        if isinstance(provider, Mapping):
            base_url = str(provider.get("base_url") or "").strip()
            if (
                base_url
                and _is_http_url(base_url)
                and _url_hostname(base_url) not in _OFFICIAL_OPENAI_HOSTS
            ):
                headers: dict[str, str] = {"Accept": "application/json"}
                static_headers = provider.get("http_headers")
                if isinstance(static_headers, Mapping):
                    for hk, hv in static_headers.items():
                        k = str(hk or "").strip()
                        v = str(hv or "").strip()
                        if k and v:
                            headers[k] = v
                env_headers = provider.get("env_http_headers")
                if isinstance(env_headers, Mapping):
                    for hk, env_var in env_headers.items():
                        k = str(hk or "").strip()
                        ev = str(env_var or "").strip()
                        if k and ev:
                            resolved = str(env.get(ev) or "").strip()
                            if resolved:
                                headers[k] = resolved
                bearer = str(provider.get("experimental_bearer_token") or "").strip()
                env_key = str(provider.get("env_key") or "").strip()
                api_key = str(env.get(env_key) or "").strip() if env_key else ""
                token = bearer or api_key
                if not token and bool(provider.get("requires_openai_auth")):
                    token = (
                        str(env.get("CODEX_API_KEY") or "").strip()
                        or str(env.get("OPENAI_API_KEY") or "").strip()
                        or _read_codex_auth_openai_key(home)
                    )
                if token and not any(k.lower() == "authorization" for k in headers):
                    headers["Authorization"] = f"Bearer {token}"
                raw_qp = provider.get("query_params")
                query_params = raw_qp if isinstance(raw_qp, Mapping) else None
                return (
                    base_url,
                    headers,
                    query_params,
                    configured_model,
                    configured_effort,
                )

    if not provider_name or provider_name == "openai":
        env_base = str(env.get("OPENAI_BASE_URL") or "").strip()
        if (
            env_base
            and _is_http_url(env_base)
            and _url_hostname(env_base) not in _OFFICIAL_OPENAI_HOSTS
        ):
            headers = {"Accept": "application/json"}
            token = (
                str(env.get("CODEX_API_KEY") or "").strip()
                or str(env.get("OPENAI_API_KEY") or "").strip()
            )
            if token:
                headers["Authorization"] = f"Bearer {token}"
            return (env_base, headers, None, configured_model, configured_effort)

    return None


def discover_codex_gateway_models(
    cwd: str | None = None,
    *,
    timeout: float = _DEFAULT_GATEWAY_TIMEOUT_S,
    codex_home: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> list[ACPModelOption]:
    """Discover Codex models from a configured third-party ``model_provider``."""
    explicit = (
        codex_home is not None
        or env is not None
        or bool(str(os.environ.get("CODEX_HOME") or "").strip())
    )
    if not _allow_host_gateway_probe(explicit_home_or_dir=explicit):
        return []

    home = codex_home if codex_home is not None else codex_home_dir()
    effective_env = env if env is not None else os.environ
    cfg = load_codex_effective_config(cwd, codex_home=home)
    resolved = _resolve_codex_third_party_provider(cfg, effective_env, home)
    if resolved is None:
        return []

    base_url, headers, query_params, configured_model, configured_effort = resolved
    trimmed_base = base_url.rstrip("/")
    if trimmed_base.endswith("/models"):
        raw_urls = [trimmed_base]
    elif trimmed_base.endswith(("/v1", "/v1beta")):
        raw_urls = [f"{trimmed_base}/models"]
    else:
        raw_urls = [f"{trimmed_base}/v1/models", f"{trimmed_base}/models"]
    urls = [_append_query_params(u, query_params) for u in raw_urls]

    entries = _fetch_gateway_models_http(urls, headers, timeout=timeout)
    if not entries:
        return []

    ordered: list[GatewayModelEntry] = []
    by_id = {entry.model_id: entry for entry in entries}
    seen: set[str] = set()
    if configured_model:
        ordered.append(
            by_id.get(
                configured_model,
                GatewayModelEntry(model_id=configured_model),
            )
        )
        seen.add(configured_model)
    for entry in sorted(entries, key=lambda item: item.model_id.casefold()):
        if entry.model_id not in seen:
            ordered.append(entry)
            seen.add(entry.model_id)

    options: list[ACPModelOption] = []
    for index, entry in enumerate(ordered):
        is_default_model = (
            entry.model_id == configured_model if configured_model else index == 0
        )
        variants: list[ACPModelSelectionVariant] = [
            ACPModelSelectionVariant(
                name=entry.model_id,
                model=entry.model_id,
                effort=CODEX_DEFAULT_EFFORT_TOKEN,
                is_default=(configured_effort is None),
            )
        ]
        for level in CODEX_REASONING_EFFORT_ORDER:
            variants.append(
                ACPModelSelectionVariant(
                    name=compose_codex_model_selection(entry.model_id, level),
                    model=entry.model_id,
                    effort=level,
                    is_default=(level == configured_effort),
                )
            )
        display_name = (
            entry.display_name
            if (entry.display_name and entry.display_name != entry.model_id)
            else ""
        )
        options.append(
            ACPModelOption(
                name=entry.model_id,
                description=entry.description or entry.display_name or entry.model_id,
                is_default=is_default_model,
                selection_variants=tuple(variants),
                reasoning_efforts=CODEX_REASONING_EFFORT_ORDER,
                default_reasoning_effort=configured_effort,
                display_name=display_name,
            )
        )
    return options
