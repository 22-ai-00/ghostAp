"""Unit and integration tests for Claude & Codex third-party gateway model discovery."""

from __future__ import annotations

import asyncio
import json
import urllib.error
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.acp import gateway_models, helper
from src.acp.claude_selection import CLAUDE_DEFAULT_MODEL_TOKEN, CLAUDE_REASONING_EFFORTS
from src.acp.model_selection import CODEX_REASONING_EFFORT_ORDER
from src.acp.options import ACPModelOption, ACPModelSelectionVariant
from src.acp.sync_adapter import SyncACPSession
from src.card.actions import dispatch as action_ids
from src.card.builders.system import SystemBuilder
from src.card.builders.tool_cockpit import ToolCockpitBuilder
from src.card.shared.truncation import count_tagged_nodes
from src.feishu.handlers.system import SystemHandler
from src.mode.manager import InteractionMode
from src.project.context import ProjectContext


@pytest.fixture(autouse=True)
def _isolated_model_cache():
    with helper._cache_lock:
        helper._probe_cache.clear()
        helper._negative_cache.clear()
        helper._inflight.clear()
        helper._cache_generation.clear()
    yield
    with helper._cache_lock:
        helper._probe_cache.clear()
        helper._negative_cache.clear()
        helper._inflight.clear()
        helper._cache_generation.clear()


def _walk(value):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from _walk(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk(child)


def _nodes(card: dict, tag: str) -> list[dict]:
    return [node for node in _walk(card) if node.get("tag") == tag]


# ── Claude gateway discovery ────────────────────────────────────────────────


def test_claude_settings_layering_overrides_stale_process_env(tmp_path: Path) -> None:
    user_dir = tmp_path / "user-claude"
    user_dir.mkdir()
    (user_dir / "settings.json").write_text(
        json.dumps(
            {
                "model": "claude-fable-5-dd-4121-hsalf-1.4v-keespeed",
                "env": {
                    "ANTHROPIC_BASE_URL": "http://127.0.0.1:8317",
                    "ANTHROPIC_AUTH_TOKEN": "tok-user",
                },
            }
        ),
        encoding="utf-8",
    )
    project_dir = tmp_path / "repo"
    (project_dir / ".claude").mkdir(parents=True)
    (project_dir / ".claude" / "settings.local.json").write_text(
        json.dumps(
            {
                "model": "claude-fable-5-dd-1.5-mlg",
                "env": {"ANTHROPIC_AUTH_TOKEN": "tok-project-local"},
            }
        ),
        encoding="utf-8",
    )

    stale_env = {
        "ANTHROPIC_BASE_URL": "http://127.0.0.1:3456",
        "ANTHROPIC_AUTH_TOKEN": "stale-token",
    }
    eff_env, configured_model = gateway_models.load_claude_effective_config(
        str(project_dir),
        config_dir=user_dir,
        env=stale_env,
    )
    assert eff_env["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:8317"
    assert eff_env["ANTHROPIC_AUTH_TOKEN"] == "tok-project-local"
    assert configured_model == "claude-fable-5-dd-1.5-mlg"


def test_claude_official_api_skipped_without_gateway_discovery_flag(tmp_path: Path) -> None:
    user_dir = tmp_path / "claude"
    user_dir.mkdir()
    (user_dir / "settings.json").write_text(
        json.dumps({"env": {"ANTHROPIC_BASE_URL": "https://api.anthropic.com"}}),
        encoding="utf-8",
    )
    assert (
        gateway_models.is_claude_third_party_configured(
            config_dir=user_dir, env={}
        )
        is False
    )
    assert (
        gateway_models.discover_claude_gateway_model_options(
            config_dir=user_dir, env={}
        )
        == []
    )


def test_claude_gateway_http_parses_display_names_and_auth_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_dir = tmp_path / "claude"
    user_dir.mkdir()
    (user_dir / "settings.json").write_text(
        json.dumps(
            {
                "model": "claude-fable-5-dd-4121-hsalf-1.4v-keespeed",
                "env": {
                    "ANTHROPIC_BASE_URL": "http://127.0.0.1:8317",
                    "ANTHROPIC_AUTH_TOKEN": "secret-tok",
                },
            }
        ),
        encoding="utf-8",
    )

    calls: list[tuple[str, dict[str, str]]] = []

    def fake_urlopen(url: str, headers: dict[str, str], *, timeout: float):
        calls.append((url, dict(headers)))
        if "Authorization" in headers and "x-api-key" not in headers:
            raise urllib.error.HTTPError(url, 401, "Unauthorized", {}, None)
        return {
            "data": [
                {
                    "id": "claude-fable-5-dd-4121-hsalf-1.4v-keespeed",
                    "display_name": "DeepSeek V4.1 Flash 1214 (ARK)",
                },
                {
                    "id": "claude-fable-5-dd-1.5-mlg",
                    "display_name": "GLM-5.1",
                },
            ]
        }

    monkeypatch.setattr(gateway_models, "_urlopen_json", fake_urlopen)

    options = gateway_models.discover_claude_gateway_model_options(
        config_dir=user_dir,
        current_model="custom-saved-model/high",
        env={},
    )
    assert len(calls) == 2
    assert calls[0][0] == "http://127.0.0.1:8317/v1/models"
    assert calls[0][1]["anthropic-version"] == "2023-06-01"
    assert calls[1][1]["x-api-key"] == "secret-tok"

    assert [o.name for o in options] == [
        CLAUDE_DEFAULT_MODEL_TOKEN,
        "claude-fable-5-dd-4121-hsalf-1.4v-keespeed",
        "claude-fable-5-dd-1.5-mlg",
        "custom-saved-model",
    ]
    assert "DeepSeek V4.1 Flash 1214 (ARK)" in options[0].display_name
    assert options[1].display_name == "DeepSeek V4.1 Flash 1214 (ARK)"
    assert options[2].display_name == "GLM-5.1"
    assert options[1].reasoning_efforts == CLAUDE_REASONING_EFFORTS
    assert options[3].is_default is True
    high_v = next(v for v in options[3].selection_variants if v.name == "custom-saved-model/high")
    assert high_v.is_default is True


def test_claude_gateway_falls_back_to_configured_models_when_http_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_dir = tmp_path / "claude"
    user_dir.mkdir()
    (user_dir / "settings.json").write_text(
        json.dumps(
            {
                "model": "deepseek-v4.1-flash",
                "env": {
                    "ANTHROPIC_BASE_URL": "http://127.0.0.1:8317",
                    "ANTHROPIC_DEFAULT_OPUS_MODEL": "deepseek-v4-pro",
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(gateway_models, "_fetch_gateway_models_http", lambda *_a, **_kw: [])

    options = gateway_models.discover_claude_gateway_model_options(
        config_dir=user_dir,
        env={},
    )
    assert [o.name for o in options] == [
        "default",
        "deepseek-v4.1-flash",
        "deepseek-v4-pro",
    ]


def test_loopback_urlopen_bypasses_system_http_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    built_handlers: list[object] = []

    class FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def read(self, _limit: int = -1) -> bytes:
            return b'{"data": [{"id": "glm-5.1"}]}'

    class FakeOpener:
        def open(self, req, timeout=None):
            assert req.full_url == "http://127.0.0.1:8317/v1/models"
            return FakeResp()

    def fake_build_opener(*handlers):
        built_handlers.extend(handlers)
        return FakeOpener()

    monkeypatch.setattr(gateway_models.urllib.request, "build_opener", fake_build_opener)
    payload = gateway_models._urlopen_json(
        "http://127.0.0.1:8317/v1/models",
        {"Accept": "application/json"},
        timeout=2.0,
    )
    assert payload == {"data": [{"id": "glm-5.1"}]}
    assert any(
        isinstance(h, gateway_models.urllib.request.ProxyHandler) and h.proxies == {}
        for h in built_handlers
    )


# ── Codex gateway discovery ─────────────────────────────────────────────────


def test_codex_gateway_discovery_reads_config_toml_profile_headers_and_sorts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    codex_home = tmp_path / "codex-home"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text(
        """
profile = "work"
model = "fallback-model"
model_provider = "cli-proxy"
model_reasoning_effort = "high"

[profiles.work]
model = "auto-all"
model_provider = "cli-proxy"
model_reasoning_effort = "xhigh"

[model_providers.cli-proxy]
name = "CLIProxyAPI (local)"
base_url = "http://127.0.0.1:8317/v1"
env_key = "CLI_PROXY_API_KEY"
query_params = { tenant = "local" }

[model_providers.cli-proxy.env_http_headers]
X-Custom-Header = "CUSTOM_HDR_ENV"
""".strip(),
        encoding="utf-8",
    )

    captured: dict[str, object] = {}

    def fake_fetch(urls, headers, *, timeout=3.0, fallback_headers=None):
        captured["urls"] = list(urls)
        captured["headers"] = dict(headers)
        return [
            gateway_models.GatewayModelEntry(model_id="glm-5.1"),
            gateway_models.GatewayModelEntry(model_id="auto-all"),
            gateway_models.GatewayModelEntry(model_id="deepseek-v4.1-flash-1214"),
        ]

    monkeypatch.setattr(gateway_models, "_fetch_gateway_models_http", fake_fetch)

    options = gateway_models.discover_codex_gateway_models(
        codex_home=codex_home,
        env={"CLI_PROXY_API_KEY": "proxy-key", "CUSTOM_HDR_ENV": "hdr-val"},
    )
    assert captured["urls"] == ["http://127.0.0.1:8317/v1/models?tenant=local"]
    assert captured["headers"]["Authorization"] == "Bearer proxy-key"
    assert captured["headers"]["X-Custom-Header"] == "hdr-val"

    assert [o.name for o in options] == [
        "auto-all",
        "deepseek-v4.1-flash-1214",
        "glm-5.1",
    ]
    assert options[0].is_default is True
    assert options[0].reasoning_efforts == CODEX_REASONING_EFFORT_ORDER
    assert options[0].default_reasoning_effort == "xhigh"
    xhigh_v = next(v for v in options[0].selection_variants if v.name == "auto-all/xhigh")
    assert xhigh_v.is_default is True


def test_codex_official_provider_skipped(tmp_path: Path) -> None:
    codex_home = tmp_path / "codex-home"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text(
        """
model = "gpt-5.6-sol"
model_provider = "openai"

[model_providers.openai]
base_url = "https://api.openai.com/v1"
""".strip(),
        encoding="utf-8",
    )
    assert gateway_models.discover_codex_gateway_models(codex_home=codex_home, env={}) == []


# ── helper.py caching & fallback wiring ─────────────────────────────────────


def test_helper_claude_gateway_caches_invalidates_and_never_probes_acp(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    claude_dir = tmp_path / "claude"
    claude_dir.mkdir()
    (claude_dir / "settings.json").write_text(
        json.dumps(
            {
                "model": "claude-fable-5-dd-1.5-mlg",
                "env": {
                    "ANTHROPIC_BASE_URL": "http://127.0.0.1:8317",
                    "ANTHROPIC_AUTH_TOKEN": "tok",
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_dir))

    call_count = 0

    def fake_discover(*_a, **_kw):
        nonlocal call_count
        call_count += 1
        return [
            ACPModelOption(
                name="default",
                is_default=True,
                selection_variants=(
                    ACPModelSelectionVariant(name="default", model="default", effort="default", is_default=True),
                    ACPModelSelectionVariant(name="default/high", model="default", effort="high"),
                ),
                reasoning_efforts=CLAUDE_REASONING_EFFORTS,
            ),
            ACPModelOption(
                name=f"claude-fable-5-dd-v{call_count}",
                display_name=f"Gateway Model v{call_count}",
                selection_variants=(
                    ACPModelSelectionVariant(
                        name=f"claude-fable-5-dd-v{call_count}",
                        model=f"claude-fable-5-dd-v{call_count}",
                        effort="default",
                    ),
                    ACPModelSelectionVariant(
                        name=f"claude-fable-5-dd-v{call_count}/high",
                        model=f"claude-fable-5-dd-v{call_count}",
                        effort="high",
                    ),
                ),
                reasoning_efforts=CLAUDE_REASONING_EFFORTS,
            ),
        ]

    monkeypatch.setattr(gateway_models, "discover_claude_gateway_model_options", fake_discover)
    monkeypatch.setattr(
        helper,
        "_probe_acp_models",
        AsyncMock(side_effect=AssertionError("must never spawn ACP for claude")),
    )

    assert helper.is_acp_model_cache_settled("claude", str(tmp_path)) is False
    first = helper.fetch_acp_models("claude", str(tmp_path))
    assert call_count == 1
    assert [m.name for m in first] == ["default", "claude-fable-5-dd-v1"]
    assert helper.is_acp_model_cache_settled("claude", str(tmp_path)) is True

    # Cached hit preserves warm catalog and round-trips a saved model
    second = helper.get_cached_acp_models("claude", str(tmp_path), current_model="saved-x/high")
    assert call_count == 1
    assert "saved-x" in [m.name for m in second]

    # Explicit invalidation triggers fresh gateway fetch
    helper.invalidate_acp_model_cache("claude", str(tmp_path))
    third = helper.fetch_acp_models("claude", str(tmp_path))
    assert call_count == 2
    assert [m.name for m in third] == ["default", "claude-fable-5-dd-v2"]


def test_helper_codex_prefers_gateway_and_falls_back_to_acp(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gateway_opt = [ACPModelOption(name="glm-5.1", is_default=True)]
    acp_probe_once = AsyncMock(return_value=[ACPModelOption(name="gpt-6.2-sol", is_default=True)])
    monkeypatch.setattr(helper, "_probe_acp_models_once", acp_probe_once)

    monkeypatch.setattr(gateway_models, "discover_codex_gateway_models", lambda _cwd: gateway_opt)
    got_gateway = asyncio.run(helper._probe_acp_models("codex", str(tmp_path)))
    assert [m.name for m in got_gateway] == ["glm-5.1"]
    acp_probe_once.assert_not_awaited()

    monkeypatch.setattr(gateway_models, "discover_codex_gateway_models", lambda _cwd: [])
    got_acp = asyncio.run(helper._probe_acp_models("codex", str(tmp_path)))
    assert [m.name for m in got_acp] == ["gpt-6.2-sol"]
    acp_probe_once.assert_awaited_once()


# ── Codex ACP CODEX_CONFIG & session restart behavior ───────────────────────


def test_sync_acp_session_codex_config_merge_and_startup_acceptance() -> None:
    env = {"CODEX_CONFIG": json.dumps({"web_search": "disabled"}), "HOME": "/tmp"}
    assert SyncACPSession._merge_codex_config_env(env, "glm-5.1/xhigh") is True
    parsed = json.loads(env["CODEX_CONFIG"])
    assert parsed == {
        "web_search": "disabled",
        "model": "glm-5.1",
        "model_reasoning_effort": "xhigh",
    }

    # Third-party model startup: reasoning_effort option is absent in codex-acp
    model_opt = SimpleNamespace(
        id="model",
        category="model",
        type="select",
        current_value="glm-5.1",
        options=(
            SimpleNamespace(value="glm-5.1", name="glm-5.1"),
            SimpleNamespace(value="gpt-6.2-astra", name="GPT-6.2-Astra"),
        ),
    )
    fake_acp = SimpleNamespace(
        get_config_options=lambda: (SimpleNamespace(root=model_opt),),
        set_model=AsyncMock(side_effect=AssertionError("should not re-call set_model")),
        set_config_option=AsyncMock(
            side_effect=AssertionError("should not call set_config_option on absent effort")
        ),
    )
    sess = object.__new__(SyncACPSession)
    sess._agent_type = "codex"
    sess._agent_args = ["--yes", "@agentclientprotocol/codex-acp@1.2.0"]
    sess._acp_session = fake_acp

    assert asyncio.run(sess._apply_official_codex_selection("glm-5.1/xhigh", startup_configured=True)) is True
    # Switching to another third-party model requires session restart
    assert sess.requires_model_session_restart("deepseek-v4.1-flash-1214/high") is True
    # Changing effort on current third-party model (no reasoning_effort option) requires restart
    assert sess.requires_model_session_restart("glm-5.1/low") is True
    # Switching to a native preset model in model_values can hot-switch
    assert sess.requires_model_session_restart("gpt-6.2-astra/high") is False


def test_enter_mode_with_acp_model_replaces_session_when_restart_required() -> None:
    project = ProjectContext(project_id="p1", project_name="demo", root_path="/tmp/demo")
    old_session = SimpleNamespace(
        session_id="sess-old",
        _model_name="auto-all",
        set_model=MagicMock(side_effect=AssertionError("must not hot-switch")),
        requires_model_session_restart=lambda _m: True,
    )
    new_session = SimpleNamespace(session_id="sess-new", _model_name="glm-5.1/high")
    manager = MagicMock()
    manager.get_session.return_value = old_session
    manager.replace_session.return_value = SimpleNamespace(session=new_session, created=True)

    handler = MagicMock()
    handler._get_session_manager.return_value = manager
    handler.switch_model = MagicMock(side_effect=AssertionError("must not call switch_model"))

    system = SystemHandler.__new__(SystemHandler)
    system.ctx = SimpleNamespace(
        project_manager=MagicMock(),
        settings=SimpleNamespace(acp_startup_timeout=20),
    )
    system.get_handler = MagicMock(return_value=handler)

    effect = system._enter_mode_with_acp_model(
        "msg-1",
        "chat-1",
        "codex",
        "glm-5.1/high",
        project,
    )
    manager.replace_session.assert_called_once()
    assert effect is not None
    assert effect.session is new_session
    assert effect.changed is True


# ── Card UI & /model command UX ─────────────────────────────────────────────


def test_model_cascade_card_renders_display_names_and_caps_large_catalog() -> None:
    models = [
        ACPModelOption(
            name="default",
            display_name="default（当前: DeepSeek V4.1 Flash 1214 (ARK)）",
            is_default=False,
            selection_variants=(
                ACPModelSelectionVariant(name="default", model="default", effort="default"),
                ACPModelSelectionVariant(name="default/high", model="default", effort="high"),
            ),
            reasoning_efforts=CLAUDE_REASONING_EFFORTS,
        ),
        *[
            ACPModelOption(
                name=f"claude-fable-5-dd-m{i}",
                display_name=f"Gateway Model #{i}",
                is_default=(i == 110),
                selection_variants=(
                    ACPModelSelectionVariant(
                        name=f"claude-fable-5-dd-m{i}",
                        model=f"claude-fable-5-dd-m{i}",
                        effort="default",
                    ),
                    ACPModelSelectionVariant(
                        name=f"claude-fable-5-dd-m{i}/high",
                        model=f"claude-fable-5-dd-m{i}",
                        effort="high",
                        is_default=(i == 110),
                    ),
                ),
                reasoning_efforts=CLAUDE_REASONING_EFFORTS,
            )
            for i in range(120)
        ],
    ]

    msg_type, raw = SystemBuilder.build_acp_model_cascade_card(
        models,
        "claude",
        project_id="proj-1",
        current_model="claude-fable-5-dd-m110/high",
    )
    assert msg_type == "interactive"
    card = json.loads(raw)
    assert count_tagged_nodes(card) <= 180
    assert len(raw.encode("utf-8")) <= 27 * 1024

    selects = {n["name"]: n for n in _nodes(card, "select_static")}
    model_opts = selects["model_group"]["options"]
    assert len(model_opts) == 80
    by_val = {o["value"]: o["text"]["content"] for o in model_opts}
    assert by_val["claude-fable-5-dd-m110"] == "Gateway Model #110"
    assert "DeepSeek V4.1 Flash 1214 (ARK)" in by_val["default"]

    buttons = _nodes(card, "button")
    confirm = next(
        b for b in buttons if b["value"].get("action") == action_ids.SELECT_ACP_MODEL and b["value"].get("use_default_model") is False
    )
    assert "Gateway Model #110 / high" in confirm["text"]["content"]
    assert confirm["value"]["model_name"] == "claude-fable-5-dd-m110/high"

    # Settings cockpit also stays within budgets and shows display_name
    _mt2, settings_raw = ToolCockpitBuilder.build_tool_settings_card(
        "claude",
        models=models,
        current_model="claude-fable-5-dd-m110/high",
        available_tools=["claude", "codex"],
    )
    settings_card = json.loads(settings_raw)
    assert count_tagged_nodes(settings_card) <= 180
    assert len(settings_raw.encode("utf-8")) <= 27 * 1024
    settings_selects = {n["name"]: n for n in _nodes(settings_card, "select_static")}
    settings_by_val = {
        o["value"]: o["text"]["content"]
        for o in settings_selects["model_group"]["options"]
    }
    assert settings_by_val["claude-fable-5-dd-m110"] == "Gateway Model #110"


def test_handle_model_command_lists_concise_bases_and_resolves_display_name() -> None:
    project = ProjectContext(project_id="p1", project_name="demo", root_path="/tmp/demo")
    project.acp_tool_name = "claude"

    models = [
        ACPModelOption(
            name="default",
            display_name="default（当前: GLM-5.1）",
            is_default=True,
            selection_variants=(
                ACPModelSelectionVariant(name="default", model="default", effort="default", is_default=True),
                ACPModelSelectionVariant(name="default/high", model="default", effort="high"),
            ),
            reasoning_efforts=CLAUDE_REASONING_EFFORTS,
        ),
        ACPModelOption(
            name="claude-fable-5-dd-1.5-mlg",
            display_name="GLM-5.1",
            selection_variants=(
                ACPModelSelectionVariant(
                    name="claude-fable-5-dd-1.5-mlg",
                    model="claude-fable-5-dd-1.5-mlg",
                    effort="default",
                ),
                ACPModelSelectionVariant(
                    name="claude-fable-5-dd-1.5-mlg/high",
                    model="claude-fable-5-dd-1.5-mlg",
                    effort="high",
                ),
            ),
            reasoning_efforts=CLAUDE_REASONING_EFFORTS,
        ),
    ]

    proj_mgr = MagicMock()
    proj_mgr.commit_acp_configuration.return_value = True
    mode_manager = MagicMock()
    mode_manager.get_mode.return_value = InteractionMode.CLAUDE

    system = object.__new__(SystemHandler)
    system.ctx = SimpleNamespace(
        project_manager=proj_mgr,
        mode_manager=mode_manager,
        handlers={},
    )
    system.reply_text = MagicMock()
    system.reply_error = MagicMock()
    system._fetch_acp_models = MagicMock(return_value=models)
    system._sync_live_acp_model = MagicMock(return_value="")

    # /model list prints concise base entries, not expanded /high variants
    system.handle_model_command("m0", "chat-1", "/model list", project)
    list_text = system.reply_text.call_args[0][1]
    assert "`GLM-5.1` (`claude-fable-5-dd-1.5-mlg`)" in list_text
    assert "claude-fable-5-dd-1.5-mlg/high" not in list_text

    # /model GLM-5.1/high resolves via display_name to canonical ID
    system.handle_model_command("m1", "chat-1", "/model GLM-5.1/high", project)
    system.reply_error.assert_not_called()
    proj_mgr.commit_acp_configuration.assert_called_once()
    assert (
        proj_mgr.commit_acp_configuration.call_args.kwargs["model_name"]
        == "claude-fable-5-dd-1.5-mlg/high"
    )
