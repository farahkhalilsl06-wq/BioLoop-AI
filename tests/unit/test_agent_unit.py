"""Offline unit tests for agent configuration (no network, no DB, no LLM)."""
from datetime import date

import httpx
import openai
import pytest
from agents import MaxTurnsExceeded

from bioloop.agent import llm
from bioloop.agent.service import INSTRUCTIONS, AgentError, AgentService, build_agent
from bioloop.agent.tools import TOOLS, _clean, smtp_configured
from bioloop.config import Settings
from bioloop.data import load_dataset
from bioloop.osrm import haversine_matrix, load_cache, locations

KEY = "gsk_" + "Z" * 52
S = Settings(groq_api_key=KEY)
M = load_cache(locations(load_dataset()))
EXPECTED = ["get_operations_data", "validate_requests", "optimize_routes", "calculate_impact", "validate_plan",
            "execute_plan", "generate_report"]


def test_exactly_seven_tools_and_only_execute_needs_approval():
    agent = build_agent(S)
    assert [t.name for t in agent.tools] == EXPECTED and len(TOOLS) == 7
    assert {t.name for t in agent.tools if t.needs_approval} == {"execute_plan"}


def test_tool_schemas_are_typed_and_groq_compatible():
    for t in build_agent(S).tools:
        schema = t.params_json_schema
        assert schema["type"] == "object" and schema.get("properties"), t.name   # Groq rejects empty properties
    opt_schema = next(t for t in TOOLS if t.name == "optimize_routes").params_json_schema
    assert "target_kg" not in opt_schema.get("required", [])          # optional args may be omitted
    assert next(t for t in TOOLS if t.name == "execute_plan").params_json_schema["required"] == ["plan_id"]
    opt = next(t for t in TOOLS if t.name == "optimize_routes").params_json_schema["properties"]
    assert opt["mode"]["enum"] == ["max_recovery", "target"] and opt["mode"]["default"] == "max_recovery"


def test_model_settings_disable_parallel_tool_calls():
    ms = build_agent(S).model_settings
    assert ms.parallel_tool_calls is False and ms.reasoning.effort == "low"


def test_groq_provider_uses_groq_base_url_and_disables_tracing(monkeypatch):
    calls = []
    monkeypatch.setattr(llm, "set_tracing_disabled", lambda v: calls.append(v))
    model = llm.build_model(S)
    assert str(model._client.base_url).startswith(llm.GROQ_BASE_URL)
    assert model.model == "openai/gpt-oss-120b" and calls == [True]


def test_openai_provider_optional_and_keys_required():
    m = llm.build_model(Settings(llm_provider="openai", openai_api_key="sk-test-123456789", llm_model="gpt-4.1-mini"))
    assert "openai.com" in str(m._client.base_url)
    with pytest.raises(RuntimeError, match="GROQ_API_KEY") as e:
        llm.build_model(Settings())
    assert KEY not in str(e.value)
    with pytest.raises(RuntimeError, match="OPENAI_API_KEY"):
        llm.build_model(Settings(llm_provider="openai"))
    with pytest.raises(llm.ProviderConfigError):
        llm.build_model(Settings(llm_provider="other", groq_api_key=KEY))


def _resp(code):
    return httpx.Response(code, request=httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions"))


@pytest.mark.parametrize("exc, code", [
    (openai.RateLimitError("x", response=_resp(429), body=None), "rate_limited"),
    (openai.AuthenticationError("x", response=_resp(401), body=None), "invalid_credentials"),
    (openai.APITimeoutError(request=httpx.Request("POST", "https://x")), "timeout"),
    (openai.APIConnectionError(request=httpx.Request("POST", "https://x")), "provider_unreachable"),
    (openai.InternalServerError("x", response=_resp(503), body=None), "provider_error_503"),
    (MaxTurnsExceeded("too many"), "max_turns_exceeded"),
    (ValueError("other"), "agent_error"),
])
def test_provider_errors_map_to_stable_codes(exc, code):
    assert llm.error_code(exc) == code


def test_log_payloads_are_redacted():
    assert KEY not in str(_clean({"note": f"key {KEY}", "other": "gsk_abcdefghijklmnop"}, S))


def test_smtp_deferred_detection():
    assert not smtp_configured(S)
    assert smtp_configured(Settings(smtp_host="h", smtp_user="u", smtp_password="p", smtp_from="f", test_inbox="i"))


def test_instructions_forbid_self_approval_and_invented_data():
    text = INSTRUCTIONS.lower()
    assert "never invent" in text and "never claim approval" in text and "max_recovery" in text


def test_service_requires_real_road_matrix():
    with pytest.raises(AgentError) as e:
        AgentService(None, S, haversine_matrix(locations(load_dataset())), model="test-model")
    assert e.value.code == "road_matrix_required"


@pytest.mark.parametrize("decision, operator", [("maybe", "alice"), ("approved", "agent: self"), ("approved", "")])
def test_decide_rejects_invalid_input_before_touching_db(decision, operator):
    svc = AgentService(None, S, M, service_date=date(2026, 12, 10), model="test-model")
    with pytest.raises(AgentError):
        svc.decide("run", "CODE", decision, operator)
    svc.close()
