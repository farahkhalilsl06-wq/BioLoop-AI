"""Event worker against REAL Postgres in the throwaway schema `bioloop_worker_test` (dropped at the end).
The LLM is MOCKED (tests/fake_model.py); a real Groq replanning run is in test_worker_live.py.
"""
import dataclasses
import threading
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx
import openai
import pytest

from bioloop.agent.service import AgentError, AgentService
from bioloop.config import load_settings
from bioloop.dashboard_data import simulate_receipt
from bioloop.data import load_dataset
from bioloop.db import RUNTIME_TABLES, connect, migrate, seed
from bioloop.execution import BookingError, execute_plan
from bioloop.osrm import load_cache, locations
from bioloop.plans import record_decision
from bioloop.worker import DuplicateEvent, EventError, Worker, WorkerConfig, submit_event
from tests.fake_model import ScriptedModel, call, fail, say

pytestmark = pytest.mark.integration
SCHEMA = "bioloop_worker_test"
REAL = load_settings()
S = dataclasses.replace(REAL, smtp_host="", smtp_user="", smtp_password="", smtp_from="", test_inbox="")
M = load_cache(locations(load_dataset()))
OP = "pytest-simulated-operator"
INITIAL = [call("get_operations_data", {}), call("optimize_routes", {"mode": "max_recovery", "target_kg": 800}),
           call("execute_plan", lambda o: {"plan_id": o["plans"][0]["plan_id"]}), say("booked")]
REPLAN = [call("get_operations_data", {}), call("optimize_routes", {}),
          call("execute_plan", lambda o: {"plan_id": o["plans"][0]["plan_id"]}), say("replacement booked")]
INFEASIBLE = [call("optimize_routes", {}), say(lambda o: f"No feasible plan: {o.get('status')}")]
TABLES = RUNTIME_TABLES + ["worker_heartbeats"]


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
def db(schema):
    with connect(REAL, schema) as c:
        c.execute(f"truncate {', '.join(TABLES)} restart identity cascade")
        seed(c, load_dataset())
        c.execute("update vehicles set status = 'available'")
        yield c


def count(c, q, *a):
    return c.execute(q, a).fetchone()[0]


def service(conn, steps):
    return AgentService(conn, S, M, time_limit_s=0.5, model=ScriptedModel(steps))


def worker(conn, steps, **cfg):
    w = Worker(conn, S, M, WorkerConfig(schema=SCHEMA, reports=False, time_limit_s=0.5, **cfg),
               agent_factory=lambda c: service(c, steps))
    return w


def initial_plan(conn):
    out = service(conn, INITIAL).start("Plan 800 kg tomorrow and book it")
    assert out.status == "awaiting_approval"
    return out


def event(conn, w, etype, payload, **kw):
    eid = submit_event(conn, etype, payload, **kw)
    info = w.tick()["event"]
    assert info and info["event_id"] == eid
    return eid, info


def test_capacity_drop_before_approval_replans_and_needs_fresh_approval(db):
    first = initial_plan(db)
    old = first.pending["plan_id"]
    w = worker(db, REPLAN)
    eid, info = event(db, w, "facility_capacity_drop", {"facility_id": "F1", "new_capacity_kg": 300})
    assert info["status"] == "done" and info["outcome"] == "replanned_awaiting_approval"
    rp = info["replans"][0]
    assert rp["old_plan"]["plan_id"] == old and rp["new_plan"]["plan_id"] != old and rp["difference"]
    assert count(db, "select status from plans where id = %s", old) == "stale"
    assert count(db, "select status, error from agent_runs where id = %s", first.run_id) == "failed"
    assert count(db, "select error from agent_runs where id = %s", first.run_id) == f"superseded_by_event:{eid}"
    new = rp["new_plan"]["plan_id"]
    assert count(db, "select replaces_plan_id::text from plans where id = %s", new) == old
    assert count(db, "select event_id from plans where id = %s", new) == eid
    assert count(db, "select count(*) from approvals") == 0 and count(db, "select count(*) from bookings") == 0
    assert count(db, "select status from agent_runs where id = %s", rp["run_id"]) == "awaiting_approval"
    loads = db.execute("select routes from plans where id = %s", (new,)).fetchone()[0]
    assert sum(r["load_kg"] for r in loads if r["facility_id"] == "F1") <= 300
    with pytest.raises(AgentError):                          # old run cannot be approved any more
        service(db, []).decide(first.run_id, first.approval_code, "approved", OP)


def test_vehicle_breakdown_replans_without_that_vehicle(db):
    initial_plan(db)
    eid, info = event(db, worker(db, REPLAN), "vehicle_breakdown", {"vehicle_id": "V1"})
    rp = info["replans"][0]
    assert info["outcome"] == "replanned_awaiting_approval" and all(not t.startswith("V1") for t in rp["new_plan"]["trips"])
    assert rp["difference"]["kg"] < 0                           # less capacity -> less weight, explained


def test_goal_change_keeps_lineage_and_passes_new_goal(db):
    initial_plan(db)
    eid, info = event(db, worker(db, REPLAN), "goal_change", {"mode": "target", "target_kg": 600})
    rp = info["replans"][0]
    assert rp["goal"] == {"mode": "target", "target_kg": 600.0, "max_kg": None}
    prompt = count(db, "select goal_text from agent_runs where id = %s", rp["run_id"])
    assert "mode=target, target_kg=600.0" in prompt and "(changed by this event)" in prompt


def test_approved_plan_becomes_stale_and_its_approval_invalid(db):
    first = initial_plan(db)
    p = first.pending
    record_decision(db, p["plan_id"], p["version"], p["plan_hash"], "approved", "human:" + OP)   # approved, not run
    event(db, worker(db, REPLAN), "vehicle_breakdown", {"vehicle_id": "V2"})
    assert count(db, "select valid from approvals") is False
    with pytest.raises(BookingError):
        execute_plan(db, p["plan_id"], S, send=False)
    assert count(db, "select count(*) from bookings") == 0


def test_infeasible_event_creates_no_invalid_plan(db):
    initial_plan(db)
    db.execute("update vehicles set status = 'broken' where id = 'V2'")   # only V1 left, then it breaks
    out = service(db, INITIAL).start("Plan again")                         # fresh plan on V1 only
    assert out.status == "awaiting_approval"
    eid, info = event(db, worker(db, INFEASIBLE), "vehicle_breakdown", {"vehicle_id": "V1"})
    rp = info["replans"][0]
    assert info["outcome"] == "infeasible" and rp["new_plan"] is None and rp["infeasibility"]
    assert count(db, "select count(*) from plans where event_id = %s", eid) == 0


def test_duplicate_submission_and_no_double_processing(db):
    initial_plan(db)
    eid = submit_event(db, "vehicle_breakdown", {"vehicle_id": "V1"}, dedupe_key="form-token-1")
    with pytest.raises(DuplicateEvent) as e:
        submit_event(db, "vehicle_breakdown", {"vehicle_id": "V1"}, dedupe_key="form-token-1")
    assert e.value.event_id == eid
    w = worker(db, REPLAN)
    assert w.tick()["event"]["event_id"] == eid and w.tick()["event"] is None
    assert count(db, "select count(*) from agent_runs where event_id = %s", eid) == 1
    with pytest.raises(EventError):
        submit_event(db, "vehicle_breakdown", {"vehicle_id": "V7"})


def test_repeated_identical_change_triggers_no_llm_call(db):
    initial_plan(db)
    w = worker(db, REPLAN)
    event(db, w, "vehicle_breakdown", {"vehicle_id": "V1"})
    w._svc = None
    eid, info = event(db, worker(db, [fail(AssertionError("LLM must not be called"))]),
                      "vehicle_breakdown", {"vehicle_id": "V1"})
    assert info["outcome"] == "no_change" and count(db, "select count(*) from agent_runs where event_id = %s", eid) == 0


def test_concurrent_workers_never_share_an_event(db, schema):
    for v in ("V1", "V2"):
        submit_event(db, "vehicle_breakdown" if v == "V1" else "vehicle_available", {"vehicle_id": v})
    got, barrier = [], threading.Barrier(2)

    def run():
        with connect(REAL, schema) as c:
            w = Worker(c, S, M, WorkerConfig(schema=SCHEMA, reports=False))
            barrier.wait()
            with c.transaction():
                row = c.execute("select id from claim_event(%s, 600, 3)", (w.cfg.worker_id,)).fetchone()
            got.append(row[0] if row else None)
    ts = [threading.Thread(target=run) for _ in range(2)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert sorted(got) == [1, 2]


def test_crashed_worker_event_is_recovered_once(db):
    initial_plan(db)
    eid = submit_event(db, "facility_capacity_drop", {"facility_id": "F2", "new_capacity_kg": 200})
    crashed = worker(db, REPLAN)
    with db.transaction():
        db.execute("select * from claim_event('crashed-worker', 600, 3)")
    crashed.apply(eid, "facility_capacity_drop", {"facility_id": "F2", "new_capacity_kg": 200.0})   # then "crash"
    ops_after_apply = count(db, "select version from ops_state")
    assert worker(db, REPLAN).tick()["event"] is None                       # lease still valid
    db.execute("update events set claimed_at = now() - interval '1 hour' where id = %s", (eid,))
    info = worker(db, REPLAN).tick()["event"]
    assert info["event_id"] == eid and info["outcome"] == "replanned_awaiting_approval"
    assert count(db, "select version from ops_state") == ops_after_apply     # change applied exactly once
    assert count(db, "select attempts from events where id = %s", eid) == 2


def test_rate_limit_retries_with_backoff_then_succeeds(db):
    initial_plan(db)
    err = openai.RateLimitError("rate limited", response=httpx.Response(
        429, request=httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")), body=None)
    eid, info = event(db, worker(db, [fail(err)]), "vehicle_breakdown", {"vehicle_id": "V1"})
    row = db.execute("select status, attempts, available_at > now(), last_error from events where id = %s",
                     (eid,)).fetchone()
    assert row[0] == "pending" and row[1] == 1 and row[2] and "rate_limited" in row[3]
    db.execute("update events set available_at = now() where id = %s", (eid,))
    info = worker(db, REPLAN).tick()["event"]
    assert info["status"] == "done" and info["outcome"] == "replanned_awaiting_approval"


def test_provider_failure_after_max_attempts_fails_event(db):
    initial_plan(db)
    err = openai.APIConnectionError(request=httpx.Request("POST", "https://api.groq.com"))
    w = worker(db, [fail(err)] * 5, max_attempts=2, backoff_s=0)
    eid = submit_event(db, "vehicle_breakdown", {"vehicle_id": "V1"})
    w.tick()
    w._svc = None
    info = w.tick()["event"]
    assert info["status"] == "failed" and count(db, "select status from events where id = %s", eid) == "failed"


def test_committed_bookings_are_flagged_not_changed(db):
    first = initial_plan(db)
    service(db, INITIAL).decide(first.run_id, first.approval_code, "approved", OP)
    booked = count(db, "select count(*) from bookings")
    eid, info = event(db, worker(db, [fail(AssertionError("no unexecuted plan -> no LLM"))]),
                      "vehicle_breakdown", {"vehicle_id": "V1"})
    assert info["needs_review"] and info["outcome"] == "no_affected_plans"
    review = count(db, "select affected->'committed_review' from events where id = %s", eid)
    assert review and review[0]["reason"] == "vehicle broke down"
    assert count(db, "select count(*) from bookings where status = 'booked'") == booked   # untouched


def test_periodic_reports_with_test_clock_no_duplicates_and_accurate(db):
    first = initial_plan(db)
    service(db, INITIAL).decide(first.run_id, first.approval_code, "approved", OP)
    simulate_receipt(db, count(db, "select id from executions"))
    received = float(count(db, "select sum(received_kg) from bookings where status = 'received'"))
    clock = datetime(2026, 12, 14, 9, tzinfo=ZoneInfo("Asia/Amman"))
    w = Worker(db, S, M, WorkerConfig(schema=SCHEMA, reports=True), clock=lambda: clock)
    made = w.tick()["reports"]
    assert {(r["kind"], r["period_key"], r["basis"]) for r in made} == {
        ("weekly", "2026-W50", "received_actual"), ("weekly", "2026-W50", "planned_estimate"),
        ("monthly", "2026-11", "received_actual"), ("monthly", "2026-11", "planned_estimate")}
    weekly = count(db, "select metrics from reports where kind = 'weekly' and basis = 'received_actual'")
    assert weekly["received_kg"] == pytest.approx(received) and weekly["simulated_receipts"] > 0
    assert weekly["comparison"] is None and any("previous" in x for x in weekly["warnings"])
    assert weekly["fulfillment_rate"] == pytest.approx(weekly["requests_received"] / 20)
    restarted = Worker(db, S, M, WorkerConfig(schema=SCHEMA, reports=True), clock=lambda: clock)
    assert restarted.tick()["reports"] == [] and count(db, "select count(*) from reports") == 4
    assert (w.reports.__self__ is w)                                         # CSV export path exercised below
    from bioloop.worker import REPORT_DIR
    assert (REPORT_DIR / SCHEMA / "weekly_2026-W50_received_actual.csv").exists()


def test_failure_messages_are_redacted(db):
    initial_plan(db)
    secret = S.groq_api_key or "gsk_" + "Q" * 52
    s2 = dataclasses.replace(S, groq_api_key=secret)
    w = Worker(db, s2, M, WorkerConfig(schema=SCHEMA, reports=False, max_attempts=1),
               agent_factory=lambda c: (_ for _ in ()).throw(RuntimeError(f"boom with key {secret}")))
    eid = submit_event(db, "vehicle_breakdown", {"vehicle_id": "V1"})
    w.tick()
    err = count(db, "select last_error from events where id = %s", eid)
    assert secret not in err and "***" in err


# ---- regressions from the live evaluation (docs/EVALUATION.md: S13, S07, S11) -------------------------------------
PROMISE_ONLY = [call("get_operations_data", {}), call("optimize_routes", {}), say("I will now request execution."),
                call("execute_plan", lambda o: {"plan_id": o["plans"][0]["plan_id"]}), say("requested")]
DECLINES = [call("optimize_routes", {}), say("I will now request execution."), say("Not requesting: reason X.")]


def test_stale_plan_not_using_changed_resource_is_replanned(db):   # S13
    initial_plan(db)
    db.execute("update vehicles set status = 'broken' where id = 'V1'")           # stales the first plan (not active)
    out = service(db, INITIAL).start("Plan again")                                # V2-only plan, one facility
    old = out.pending["plan_id"]
    used = count(db, "select routes->0->>'facility_id' from plans where id = %s", old)
    other = "F2" if used == "F1" else "F1"
    eid, info = event(db, worker(db, REPLAN), "facility_capacity_drop", {"facility_id": other, "new_capacity_kg": 150})
    goals = count(db, "select affected->'replan_goals' from events where id = %s", eid)
    assert [g["touched"] for g in goals] == [False]
    assert info["outcome"] == "replanned_awaiting_approval" and info["replans"][0]["old_plan"]["plan_id"] == old
    assert count(db, "select status from plans where id = %s", old) == "stale"
    assert count(db, "select count(*) from approvals") == 0 and count(db, "select count(*) from bookings") == 0


def test_only_one_goal_replanned_per_event_others_explained(db):
    initial_plan(db)
    newest = initial_plan(db)
    eid, info = event(db, worker(db, REPLAN), "vehicle_breakdown", {"vehicle_id": "V2"})
    assert len(info["replans"]) == 1 and info["replans"][0]["goal_id"] == f"run:{newest.run_id}"
    assert len(info["not_replanned"]) == 1 and "request a new plan" in info["not_replanned"][0]["reason"]
    assert count(db, "select count(*) from agent_runs where event_id = %s", eid) == 1


def test_promised_but_missing_execution_request_reaches_approval_gate(db):   # S07, S11
    initial_plan(db)
    eid, info = event(db, worker(db, PROMISE_ONLY), "goal_change", {"mode": "target", "target_kg": 600})
    rp = info["replans"][0]
    assert info["outcome"] == "replanned_awaiting_approval"
    assert count(db, "select status from agent_runs where id = %s", rp["run_id"]) == "awaiting_approval"
    assert count(db, "select count(*) from agent_logs where run_id = %s and kind = 'message' and "
                     "args->>'user' like 'You ended without requesting execution%%'", rp["run_id"]) == 1
    assert count(db, "select count(*) from approvals") == 0 and count(db, "select count(*) from bookings") == 0


def test_completion_check_runs_once_and_model_may_decline(db):
    initial_plan(db)
    eid, info = event(db, worker(db, DECLINES), "goal_change", {"mode": "target", "target_kg": 600})
    assert info["outcome"] == "replanned"                    # one follow-up only; the model's reason is kept
    assert "reason X" in info["replans"][0]["agent_summary"]


def test_user_runs_get_no_completion_check(db):
    out = service(db, [call("optimize_routes", {}), say("Here are the plans.")]).start("Show me plans")
    assert out.status == "completed" and out.final_output == "Here are the plans."


def test_source_reports_allocate_shared_trips_without_double_counting(db):
    from datetime import date
    from bioloop.reports import generate_report, period_bounds, source_report
    first = initial_plan(db)
    service(db, INITIAL).decide(first.run_id, first.approval_code, "approved", OP)
    simulate_receipt(db, count(db, "select id from executions"))
    day = date(2026, 12, 10)
    total = generate_report(db, day, day, basis="received_actual", store=False)
    reps = [source_report(db, s, day, day) for (s,) in db.execute("select id from sources")]
    assert sum(r["allocated"]["transport_kgco2e"] for r in reps) == pytest.approx(total["transport_kgco2e"])
    assert sum(r["allocated"]["total_cost_jod"] for r in reps) == pytest.approx(total["total_cost_jod"])
    assert sum(r["received_estimate"]["net_avoided_kgco2e"] for r in reps) == pytest.approx(total["net_avoided_kgco2e"])
    assert sum(r["received_simulated_kg"] for r in reps) == pytest.approx(total["received_kg"])
    assert all(r["received_actual_kg"] == 0 and r["compost_production_kg"] is None for r in reps)  # simulated only
    assert all(r["estimated_compost_actual_kg"] == 0 and r["estimated_compost_simulated_kg"] ==
               pytest.approx(0.19 * r["received_simulated_kg"]) for r in reps)
    assert total["estimated_compost_kg"] == pytest.approx(0.19 * total["received_kg"])
    assert total["estimated_compost_from_simulated_kg"] == pytest.approx(total["estimated_compost_kg"])
    assert sum(r["estimated_compost_simulated_kg"] for r in reps) == pytest.approx(total["estimated_compost_kg"])
    assert sum(r["registered_kg"] for r in reps) == pytest.approx(float(count(db, "select sum(weight_kg) from requests")))
    rej = next(r for r in reps if r["rejected_kg"] > 0)
    assert rej["recommendations"] and all(x["evidence"] and x["action"] for x in rej["recommendations"])
    assert period_bounds("weekly", day) == (date(2026, 12, 7), date(2026, 12, 13))
    assert period_bounds("monthly", day) == (date(2026, 12, 1), date(2026, 12, 31))
    with pytest.raises(ValueError):
        source_report(db, "S99", day, day)
