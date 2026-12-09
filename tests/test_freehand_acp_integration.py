"""Integration tests for Freehand native ACP v1 backend support."""

from __future__ import annotations

import asyncio
import json
import shutil
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from src.acp import helper as acp_helper
from src.acp.freehand_selection import (
    FREEHAND_DEFAULT_EFFORT_TOKEN,
    FREEHAND_DEFAULT_MODEL_TOKEN,
    FREEHAND_REASONING_EFFORTS,
    _parse_freehand_models_output,
    compose_freehand_model_selection,
    discover_freehand_model_options,
    load_freehand_config_summary,
    split_freehand_model_selection,
)
from src.acp.providers import FreehandACPProvider, get_providers, tool_registry
from src.acp.sync_adapter import SyncACPSession
from src.acp.tool_telemetry import collect_tool_settings_snapshot
from src.agent.intent_recognizer import IntentRecognizer, IntentType
from src.agent_session.wrappers import ModelFailureAwareSession
from src.feishu.handlers import PROGRAMMING_HANDLER_TYPES, FreehandModeHandler
from src.feishu.product_catalog import (
    HIDDEN_SLASH_COMMANDS,
    get_slash_discoverable_actions,
    resolve_command,
)
from src.mode import InteractionMode, ModeManager
from src.mode.backends import get_backend_spec
from src.workflow_engine.agent_pool import resolve_effective_model_name
from src.workflow_engine.tool_registry import ToolCapability, validate_agent_binding_spec


class TestFreehandModelSelection:
    def test_split_and_compose_handles_model_effort_and_provider_slashes(self) -> None:
        assert split_freehand_model_selection(None) == (None, None)
        assert split_freehand_model_selection("") == (None, None)
        assert split_freehand_model_selection("gemini-neon") == ("gemini-neon", None)
        assert split_freehand_model_selection("gemini-neon/high") == ("gemini-neon", "high")
        assert split_freehand_model_selection("default/xhigh") == ("default", "xhigh")
        assert split_freehand_model_selection("anthropic/claude-sonnet-4-5") == (
            "anthropic/claude-sonnet-4-5",
            None,
        )
        assert split_freehand_model_selection("anthropic/claude-sonnet-4-5/max") == (
            "anthropic/claude-sonnet-4-5",
            "max",
        )
        assert split_freehand_model_selection("gpt-6.2-sol/none") == ("gpt-6.2-sol", "none")

        assert compose_freehand_model_selection("gemini-neon", None) == "gemini-neon"
        assert compose_freehand_model_selection("gemini-neon", "default") == "gemini-neon"
        assert compose_freehand_model_selection("gemini-neon", "high") == "gemini-neon/high"
        assert compose_freehand_model_selection("default", "low") == "default/low"

    def test_parse_freehand_models_output(self) -> None:
        raw = "\n".join(
            [
                "gemini-neon",
                "gpt-6.2-sol  (GPT 6.2 Sol)",
                "gemini-neon",
                "  ",
                "claude-sonnet-4-5  (Claude Sonnet 4.5)",
            ]
        )
        assert _parse_freehand_models_output(raw) == [
            ("gemini-neon", "gemini-neon"),
            ("gpt-6.2-sol", "GPT 6.2 Sol"),
            ("claude-sonnet-4-5", "Claude Sonnet 4.5"),
        ]

    def test_load_freehand_config_summary_excludes_secrets(self, tmp_path: Path) -> None:
        (tmp_path / "config.json").write_text(
            json.dumps(
                {
                    "provider": "openai-chat",
                    "model": "gemini-neon",
                    "reasoning_effort": "high",
                    "api_base": "http://127.0.0.1:8317/v1",
                    "api_key_env": "SECRET_KEY_ENV",
                    "auth": "api_key",
                }
            ),
            encoding="utf-8",
        )
        summary = load_freehand_config_summary(tmp_path)
        assert summary == {
            "provider": "openai-chat",
            "model": "gemini-neon",
            "reasoning_effort": "high",
        }
        assert "api_base" not in summary
        assert "api_key_env" not in summary
        assert "auth" not in summary

    def test_discover_prefers_live_cli_and_marks_config_defaults(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        (tmp_path / "config.json").write_text(
            json.dumps({"model": "gpt-6.2-sol", "reasoning_effort": "high"}),
            encoding="utf-8",
        )
        monkeypatch.setattr(
            "src.acp.freehand_selection._query_freehand_cli_models",
            lambda timeout=5.0: [
                ("gemini-neon", "gemini-neon"),
                ("gpt-6.2-sol", "GPT 6.2 Sol"),
            ],
        )

        options = discover_freehand_model_options(home=tmp_path)
        assert [o.name for o in options] == ["gpt-6.2-sol", "gemini-neon"]
        assert options[0].is_default is True
        assert options[0].description == "GPT 6.2 Sol"
        assert options[0].reasoning_efforts == FREEHAND_REASONING_EFFORTS
        assert options[0].default_reasoning_effort == "high"
        high_variant = next(v for v in options[0].selection_variants if v.effort == "high")
        assert high_variant.name == "gpt-6.2-sol/high"
        assert high_variant.is_default is True
        default_variant = next(
            v for v in options[0].selection_variants if v.effort == FREEHAND_DEFAULT_EFFORT_TOKEN
        )
        assert default_variant.name == "gpt-6.2-sol"
        assert default_variant.is_default is False

    def test_discover_falls_back_to_models_json_then_synthetic_default(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(
            "src.acp.freehand_selection._query_freehand_cli_models",
            lambda timeout=5.0: [],
        )
        (tmp_path / "models.json").write_text(
            json.dumps({"models": {"model-a": {}, "model-b": {"name": "Model B"}}}),
            encoding="utf-8",
        )
        options = discover_freehand_model_options(home=tmp_path)
        assert [(o.name, o.description) for o in options] == [
            ("model-a", "model-a"),
            ("model-b", "Model B"),
        ]

        empty_dir = tmp_path / "empty"
        empty_dir.mkdir()
        fallback = discover_freehand_model_options(home=empty_dir)
        assert [o.name for o in fallback] == [FREEHAND_DEFAULT_MODEL_TOKEN]
        assert fallback[0].reasoning_efforts == FREEHAND_REASONING_EFFORTS


class TestFreehandACPProviderAndAdapter:
    def test_provider_places_model_and_effort_before_acp_subcommand(self) -> None:
        provider = get_providers()["freehand"]
        assert isinstance(provider, FreehandACPProvider)
        assert tool_registry.get_provider("freehand") is provider

        assert provider.get_serve_command(None) == ("freehand", ["acp"])
        assert provider.get_serve_command("default") == ("freehand", ["acp"])
        assert provider.get_serve_command("gemini-neon") == (
            "freehand",
            ["--model", "gemini-neon", "acp"],
        )
        assert provider.get_serve_command("gemini-neon/high") == (
            "freehand",
            ["--model", "gemini-neon", "--effort", "high", "acp"],
        )
        assert provider.get_serve_command("default/xhigh") == (
            "freehand",
            ["--effort", "xhigh", "acp"],
        )
        assert provider.get_serve_command("anthropic/claude-sonnet/max") == (
            "freehand",
            ["--model", "anthropic/claude-sonnet", "--effort", "max", "acp"],
        )
        assert provider.get_serve_command("anthropic/claude-sonnet") == (
            "freehand",
            ["--model", "anthropic/claude-sonnet", "acp"],
        )

    def test_fetch_acp_models_uses_non_spawning_freehand_discovery(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        acp_helper.invalidate_acp_model_cache("freehand", str(tmp_path))
        monkeypatch.setattr(
            acp_helper,
            "_probe_acp_models_once",
            lambda *_a, **_kw: (_ for _ in ()).throw(
                AssertionError("must not spawn ACP session for freehand model discovery")
            ),
        )
        monkeypatch.setattr(
            "src.acp.freehand_selection._query_freehand_cli_models",
            lambda timeout=5.0: [("gemini-neon", "gemini-neon"), ("gpt-6.2-sol", "gpt-6.2-sol")],
        )
        monkeypatch.setenv("FREEHAND_HOME", str(tmp_path))

        models = acp_helper.fetch_acp_models(
            "freehand",
            str(tmp_path),
            current_model="gpt-6.2-sol/high",
        )
        assert [m.name for m in models] == ["gemini-neon", "gpt-6.2-sol"]
        selected = next(m for m in models if m.name == "gpt-6.2-sol")
        assert selected.is_default is True
        high_v = next(v for v in selected.selection_variants if v.name == "gpt-6.2-sol/high")
        assert high_v.is_default is True
        acp_helper.invalidate_acp_model_cache("freehand", str(tmp_path))

    def test_sync_acp_session_set_model_returns_false_cleanly_for_freehand(self) -> None:
        sess = object.__new__(SyncACPSession)
        sess._agent_type = "freehand"
        sess._acp_session = MagicMock()
        sess._loop = MagicMock()

        assert sess.set_model("gpt-6.2-sol/high") is False
        sess._acp_session.set_model.assert_not_called()

    def test_failover_rewrites_freehand_flags_before_acp(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        base = SimpleNamespace(
            _agent_type="freehand",
            _cwd="/tmp/repo",
            _agent_cmd="freehand",
            _agent_args=["--model", "old-model", "--effort", "low", "acp"],
            _model_name="old-model/low",
            session_id="sess-old",
            close=MagicMock(),
        )
        created: list[dict] = []

        def fake_build_candidate(**kwargs):
            created.append(kwargs)
            return SimpleNamespace(
                start=MagicMock(),
                close=MagicMock(),
                session_id="sess-new",
            )

        wrapper = object.__new__(ModelFailureAwareSession)
        wrapper._inner = base
        wrapper._build_sync_acp_candidate = fake_build_candidate
        wrapper._failover_startup_timeout = lambda: 15.0
        wrapper._replace_inner_strictly = lambda **kw: (
            kw["prepare_candidate"](kw["candidate_factory"]()),
            True,
        )[1]

        ok = wrapper._do_failover(from_model="old-model/low", to_model="gpt-6.2-sol/xhigh")
        assert ok is True
        assert len(created) == 1
        assert created[0]["agent_args"] == [
            "--model",
            "gpt-6.2-sol",
            "--effort",
            "xhigh",
            "acp",
        ]
        assert created[0]["model_name"] == "gpt-6.2-sol/xhigh"


class TestFreehandRoutingWorkflowAndTelemetry:
    def test_ssot_catalog_mode_intent_and_handler(self) -> None:
        spec = get_backend_spec("freehand")
        assert spec is not None
        assert spec.interaction_mode is InteractionMode.FREEHAND
        assert spec.slash_command == "/freehand"
        assert spec.visible_in_tools_list is True
        assert PROGRAMMING_HANDLER_TYPES["freehand"] is FreehandModeHandler

        resolved = resolve_command("/freehand")
        assert resolved is not None
        assert resolved.action.command == "/freehand"
        assert resolved.action.slash_discoverable is True
        assert "/freehand" not in HIDDEN_SLASH_COMMANDS
        assert "/freehand" in {a.command for a in get_slash_discoverable_actions()}
        assert resolve_command("/enter_freehand") is not None
        assert resolve_command("/freehand_info") is not None

        mm = ModeManager()
        mm.enter_freehand_mode("chat-fh")
        assert mm.is_freehand_mode("chat-fh") is True

        rec = IntentRecognizer.__new__(IntentRecognizer)
        assert IntentRecognizer.EXACT_COMMANDS["/freehand"][0] is IntentType.ENTER_FREEHAND
        assert IntentRecognizer.EXACT_COMMANDS["/enter_freehand"][0] is IntentType.ENTER_FREEHAND
        assert rec._get_fallback_intent("freehand") is IntentType.FREEHAND_MESSAGE

    def test_workflow_validation_and_model_resolution(self) -> None:
        cap = ToolCapability(
            tool_name="freehand",
            display_name="Freehand",
            available=True,
            supports_model=True,
            supports_effort=True,
            models=("gemini-neon", "gpt-6.2-sol"),
            efforts_by_model={
                "gemini-neon": FREEHAND_REASONING_EFFORTS,
                "gpt-6.2-sol": FREEHAND_REASONING_EFFORTS,
            },
            authoritative_models=True,
        )
        caps = {"freehand": cap}
        assert validate_agent_binding_spec("freehand", "gemini-neon/high", capabilities=caps) == (True, None)
        assert validate_agent_binding_spec("freehand", "gpt-6.2-sol", effort="xhigh", capabilities=caps) == (True, None)
        assert validate_agent_binding_spec("freehand", "gemini-neon", effort="none", capabilities=caps) == (True, None)
        ok_bad, err_bad = validate_agent_binding_spec("freehand", "gemini-neon", effort="ultra", capabilities=caps)
        assert ok_bad is False
        assert err_bad and "freehand" in err_bad

        assert resolve_effective_model_name("freehand", "gemini-neon", effort="high") == "gemini-neon/high"
        assert resolve_effective_model_name("freehand", "gemini-neon/high") == "gemini-neon/high"
        assert resolve_effective_model_name("freehand", None, effort="max") == "default/max"
        assert resolve_effective_model_name("freehand", "gemini-neon", effort="default") == "gemini-neon"

    def test_tool_telemetry_settings_snapshot_reads_safe_freehand_config(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        (tmp_path / "config.json").write_text(
            json.dumps(
                {
                    "provider": "openai-chat",
                    "model": "gemini-neon",
                    "reasoning_effort": "medium",
                    "api_base": "http://127.0.0.1:8317/v1",
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setenv("FREEHAND_HOME", str(tmp_path))

        snapshot = collect_tool_settings_snapshot("freehand", cwd=str(tmp_path))
        assert snapshot.tool_name == "freehand"
        assert snapshot.backend_config_summary == {
            "provider": "openai-chat",
            "model": "gemini-neon",
            "reasoning_effort": "medium",
        }
        assert "api_base" not in snapshot.backend_config_summary


@pytest.mark.skipif(shutil.which("freehand") is None, reason="freehand CLI not installed")
def test_live_freehand_acp_handshake_and_load_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Real smoke test against local `freehand acp` using an isolated FREEHAND_HOME."""
    provider = get_providers()["freehand"]
    assert provider.check_availability() is True

    # Copy only minimal config (if present) into an isolated FREEHAND_HOME so
    # the test leaves zero probe sessions in the real ~/.freehand/sessions/.
    fh_home = tmp_path / "freehand_home"
    fh_home.mkdir()
    monkeypatch.setenv("FREEHAND_HOME", str(fh_home))

    from src.acp.session import ACPSession

    async def _run() -> None:
        cmd, args = provider.get_serve_command("gemini-neon/high")
        sess = ACPSession(agent_cmd=cmd, agent_args=args, cwd=str(tmp_path))
        sid = await sess.start()
        assert sid
        assert (fh_home / "sessions" / sid / "config.json").is_file()
        saved_cfg = json.loads((fh_home / "sessions" / sid / "config.json").read_text(encoding="utf-8"))
        assert saved_cfg.get("model") == "gemini-neon"
        assert saved_cfg.get("reasoning_effort") == "high"
        await sess.close()

        sess2 = ACPSession(agent_cmd=cmd, agent_args=args, cwd=str(tmp_path))
        await sess2.start()
        await sess2.load_session(sid)
        await sess2.close()

    asyncio.run(_run())
