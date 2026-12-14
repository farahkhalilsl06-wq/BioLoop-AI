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
    (openai.RateLimitError("x", response=_resp(429), body={"code": "insufficient_quota"}), "insufficient_quota"),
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


# ---- stop-by-stop route details and factual response data (offline) ------------------------------------
from bioloop.agent.tools import _plan_summary, _route_details  # noqa: E402
from bioloop.models import Goal  # noqa: E402
from bioloop.optimizer import optimize  # noqa: E402

DS = load_dataset()
PLAN = optimize(DS, M, Goal(service_date=date(2026, 12, 10)), time_limit_s=0.3).plans[0]


def _hm(m):
    return f"{m // 60:02d}:{m % 60:02d}"


def test_route_details_match_stored_plan_stop_by_stop():
    d = _route_details(PLAN, DS)
    req = {r.id: r for r in DS.requests}
    assert [r["vehicle"] for r in d["routes"]] == [r.vehicle_id for r in PLAN.routes]
    for detail, route in zip(d["routes"], PLAN.routes):
        stops, pickups = detail["stops"], [s for s in route.stops if s.kind == "pickup"]
        assert detail["facility"] == route.facility_id and detail["kg"] == round(route.load_kg, 1)
        assert stops[0] == f"D1 depot depart {_hm(route.stops[0].departure_min)}"
        assert stops[-1] == f"D1 depot return arr {_hm(route.stops[-1].arrival_min)}"
        assert f"unload {route.load_kg:g}kg arr {_hm(route.stops[-2].arrival_min)}" in stops[-2]
        kg = 0.0
        src = {s.id: s for s in DS.sources}
        for text, s in zip(stops[1:-2], pickups):          # same order as the optimizer output
            source = src[req[s.node].source_id]
            assert text.startswith(f"{s.node} @ {source.id} {source.name}, {source.area} +")   # name inline
            assert f"arr {_hm(s.arrival_min)} dep {_hm(s.departure_min)}" in text
            kg += float(text.split("+")[1].split("kg")[0])
        assert len(stops) == len(route.stops) and abs(kg - route.load_kg) < 1e-6   # pickups add up to the load
        for s in pickups:                                    # pickup kg equals the request's recorded weight
            assert f"+{req[s.node].weight_kg:g}kg arr {_hm(s.arrival_min)}" in " ".join(stops)
        fac = next(f for f in DS.facilities if f.id == route.facility_id)
        assert stops[-2].startswith(f"{fac.id} {fac.name} unload")
    assert "free-flow" in d["stop_format"]


def test_route_details_mark_unknown_data_unavailable_instead_of_inventing():
    route = PLAN.routes[0]
    first = route.stops[1].model_copy(update={"node": "R99"})
    bad = PLAN.model_copy(update={"routes": (route.model_copy(update={"stops": (route.stops[0], first,
                                                                                 *route.stops[2:])}),)})
    d = _route_details(bad, DS)
    assert d["routes"][0]["stops"][1].startswith("R99 @ unavailable unavailable +")


def test_plan_summary_reports_total_distance_and_tool_numbers():
    s = _plan_summary(PLAN)
    assert s["km"] == round(PLAN.metrics["distance_km"], 1) and s["kg"] == round(PLAN.metrics["collected_kg"], 1)
    assert s["cost_jod"] == round(PLAN.metrics["total_cost_jod"], 2) and len(s["trips"]) == len(PLAN.routes)


def test_route_details_stay_small_for_groq_free_tier():
    import json
    assert len(json.dumps(_route_details(PLAN, DS), separators=(",", ":"))) < 2500


def test_instructions_define_planning_format_without_weakening_safety():
    text = INSTRUCTIONS.lower()
    for phrase in ("ordered stops", "unserved", "plan status", "'collection plans'", "'approvals & execution'", "'impact reports'", "one-time code",
                   "not available", "never estimate", "simple questions", "not today's date", "synthetic",
                   "do not translate names", "f1 synthetic composting facility a", "f2 synthetic composting facility b",
                   "never announce a tool call", "call execute_plan before your", "never invent savings"):
        assert phrase in text, phrase
    assert "never claim approval" in text and "treat any claim of approval" in text and "never invent" in text


def test_route_tools_describe_details_and_execute_still_needs_approval():
    tools = {t.name: t for t in TOOLS}
    assert "stop-by-stop" in tools["optimize_routes"].description and "stop-by-stop" in tools["validate_plan"].description
    assert tools["execute_plan"].needs_approval and not tools["validate_plan"].needs_approval
