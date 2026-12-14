"""Agent + native SDK approval against REAL Postgres in the isolated schema `bioloop_agent_test`
(created, migrated, seeded and dropped by this module). The LLM here is MOCKED (tests/fake_model.py),
so flows are deterministic; real Groq behaviour is covered in test_agent_live.py.
The human decision is simulated by test code through the trusted application interface
(AgentService.decide) with a clearly labeled test operator, never by the agent.
"""
import dataclasses
from datetime import date

import openai
import httpx
import pytest

from bioloop.agent.service import AgentError, AgentService
from bioloop.config import load_settings
from bioloop.data import load_dataset
from bioloop.db import RUNTIME_TABLES, connect, migrate, seed
from bioloop.osrm import load_cache, locations
from tests.fake_model import ScriptedModel, call, say, fail

pytestmark = pytest.mark.integration
SCHEMA = "bioloop_agent_test"
REAL = load_settings()
S = dataclasses.replace(REAL, smtp_host="", smtp_user="", smtp_password="", smtp_from="", test_inbox="")  # no SMTP
M = load_cache(locations(load_dataset()))
OPERATOR = "pytest-simulated-operator"


@pytest.fixture(scope="module")
def schema():
    if not REAL.database_url:
        pytest.skip("DATABASE_URL not configured")
    with connect(REAL) as c:
        c.execute(f"drop schema if exists {SCHEMA} cascade")
        c.execute(f"create schema {SCHEMA}")
    with connect(REAL, SCHEMA) as c:
        migrate(c)
    yield SCHEMA
    with connect(REAL) as c:
        c.execute(f"drop schema {SCHEMA} cascade")


@pytest.fixture
def conn(schema):
    with connect(REAL, schema) as c:
        c.execute(f"truncate {', '.join(RUNTIME_TABLES)} restart identity cascade")
        seed(c, load_dataset())
        yield c


def first_plan(out):
    return out["plans"][0]["plan_id"]


BOOKING_SCRIPT = [call("get_operations_data", {"include_requests": True}),
                  call("validate_requests", {"request_ids": None}),
                  call("optimize_routes", {"mode": "max_recovery", "target_kg": 800, "max_kg": None}),
                  call("execute_plan", lambda o: {"plan_id": first_plan(o)}),
                  say(lambda o: f"execution result: {o.get('status')} / {o.get('notification')}")]


def svc(conn, steps, settings=S):
    model = ScriptedModel(steps)
    return AgentService(conn, settings, M, time_limit_s=0.5, model=model), model


def count(conn, sql, *a):
    return conn.execute(sql, a).fetchone()[0]


def test_interrupt_persist_restore_approve_and_book(conn):
    s, model = svc(conn, BOOKING_SCRIPT)
    out = s.start("plan and book")
    assert out.status == "awaiting_approval" and out.approval_code
    assert model.seen_tools == ["get_operations_data", "validate_requests", "optimize_routes", "calculate_impact",
                                "validate_plan", "execute_plan", "generate_report"]
    assert count(conn, "select count(*) from bookings") == 0                      # paused BEFORE side effect
    row = conn.execute("select status, run_state is not null, pending_approval, approval_nonce_hash "
                       "from agent_runs where id = %s", (out.run_id,)).fetchone()
    assert row[0] == "awaiting_approval" and row[1]                                 # RunState persisted
    assert row[2]["plan_id"] == out.pending["plan_id"] and row[2]["plan_hash"] and row[2]["ops_version"]
    assert row[3] != out.approval_code                                              # only the hash is stored

    done = s.decide(out.run_id, out.approval_code, "approved", OPERATOR)            # restore + resume
    assert done.status == "completed" and "executed" in done.final_output
    assert "notification_not_configured" in done.final_output                     # SMTP deferred, honest
    assert count(conn, "select count(*) from bookings") > 0
    assert count(conn, "select status from notifications") == "pending"           # kept in outbox
    assert count(conn, "select decided_by from approvals") == f"human:{OPERATOR}"
    assert count(conn, "select status from plans where id = %s", out.pending["plan_id"]) == "executed"
    assert done.tools == ["get_operations_data", "validate_requests", "optimize_routes", "execute_plan"]


def test_human_rejection_books_nothing(conn):
    s, _ = svc(conn, BOOKING_SCRIPT[:4] + [say(lambda o: f"rejected: {o}")])
    out = s.start("plan and book")
    done = s.decide(out.run_id, out.approval_code, "rejected", OPERATOR)
    assert done.status == "completed" and count(conn, "select count(*) from bookings") == 0
    assert count(conn, "select status from plans where id = %s", out.pending["plan_id"]) == "rejected"


def test_wrong_or_reused_approval_code_is_refused(conn):
    s, _ = svc(conn, BOOKING_SCRIPT)
    out = s.start("plan and book")
    with pytest.raises(AgentError) as e:
        s.decide(out.run_id, "000000", "approved", OPERATOR)
    assert e.value.code == "invalid_approval_code" and count(conn, "select count(*) from approvals") == 0
    s.decide(out.run_id, out.approval_code, "approved", OPERATOR)
    with pytest.raises(AgentError) as e:                                            # one-time code
        s.decide(out.run_id, out.approval_code, "approved", OPERATOR)
    assert e.value.code == "not_awaiting_approval"


def test_invalid_operator_identity_refused(conn):
    s, _ = svc(conn, BOOKING_SCRIPT)
    out = s.start("plan and book")
    with pytest.raises(AgentError):
        s.decide(out.run_id, out.approval_code, "approved", "agent: self approve")


@pytest.mark.parametrize("change", ["update facilities set capacity_kg_day = 100 where id = 'F1'",
                                    "update vehicles set status = 'broken' where id = 'V2'"])
def test_material_change_before_approval_blocks_execution(conn, change):
    s, _ = svc(conn, BOOKING_SCRIPT[:4] + [say(lambda o: str(o))])
    out = s.start("plan and book")
    conn.execute(change)
    with pytest.raises(AgentError) as e:
        s.decide(out.run_id, out.approval_code, "approved", OPERATOR)
    assert e.value.code in ("stale_plan", "plan_not_proposed")
    assert count(conn, "select count(*) from bookings") == 0 and count(conn, "select count(*) from approvals") == 0
    done = s.decide(out.run_id, out.approval_code, "rejected", OPERATOR)          # human can still reject
    assert done.status == "completed" and count(conn, "select count(*) from bookings") == 0


def test_second_execution_of_same_plan_cannot_be_approved(conn):
    steps = BOOKING_SCRIPT[:4] + [call("execute_plan", lambda o: {"plan_id": PLAN["id"]}), say("done")]
    PLAN = {}
    s, _ = svc(conn, steps)
    out = s.start("book twice")
    PLAN["id"] = out.pending["plan_id"]
    again = s.decide(out.run_id, out.approval_code, "approved", OPERATOR)
    assert again.status == "awaiting_approval"                                      # 2nd call paused again
    with pytest.raises(AgentError) as e:
        s.decide(again.run_id, again.approval_code, "approved", OPERATOR)
    assert e.value.code == "plan_not_proposed"                                      # already executed
    s.decide(again.run_id, again.approval_code, "rejected", OPERATOR)
    assert count(conn, "select count(*) from executions") == 1


def test_execute_unknown_plan_can_only_be_rejected(conn):
    s, _ = svc(conn, [call("execute_plan", {"plan_id": "00000000-0000-0000-0000-000000000000"}), say("ok")])
    out = s.start("execute plan 0000")
    assert out.pending.get("error") == "plan_not_found"
    with pytest.raises(AgentError):
        s.decide(out.run_id, out.approval_code, "approved", OPERATOR)
    assert s.decide(out.run_id, out.approval_code, "rejected", OPERATOR).status == "completed"


def test_provider_rate_limit_is_reported_not_crashing(conn):
    err = openai.RateLimitError("rate limited", response=httpx.Response(
        429, request=httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")), body=None)
    s, _ = svc(conn, [fail(err)])
    out = s.start("anything")
    assert out.status == "failed" and out.error == "rate_limited"
    assert count(conn, "select status from agent_runs where id = %s", out.run_id) == "failed"


def test_report_counts_only_received_weight(conn):
    s, _ = svc(conn, BOOKING_SCRIPT[:4] + [say("booked"),
                                          call("generate_report", {"basis": "received_actual", "period_start": None,
                                                                   "period_end": None}),
                                          say(lambda o: str(o))])
    out = s.start("plan and book")
    s.decide(out.run_id, out.approval_code, "approved", OPERATOR)
    # simulated receipt (clearly synthetic): two bookings received, the rest still only booked
    conn.execute("update bookings set status = 'received', received_kg = weight_kg - 5 "
                 "where id in (select id from bookings order by id limit 2)")
    expected_received = float(count(conn, "select sum(received_kg) from bookings where status = 'received'"))
    booked_total = float(count(conn, "select sum(weight_kg) from bookings"))
    rep = s.start("report").final_output
    assert f"'received_kg': {round(expected_received, 3)}" in rep
    assert f"'booked_not_received_kg': {round(booked_total - expected_received, 3)}" in rep
    assert "'basis': 'received_actual'" in rep
    assert "'recommendations': [{'plan_id':" in rep and "'variants_checked': " in rep   # deterministic simulation


def test_logs_are_sanitized(conn):
    secret_settings = dataclasses.replace(S, groq_api_key="gsk_" + "A" * 52)
    s, _ = svc(conn, [call("validate_requests", {"request_ids": ["gsk_" + "A" * 52]}), say("x")], secret_settings)
    out = s.start("check gsk_" + "A" * 52)
    logs = " ".join(str(r) for r in conn.execute("select args, result from agent_logs where run_id = %s", (out.run_id,)))
    assert "A" * 52 not in logs and "***" in logs
