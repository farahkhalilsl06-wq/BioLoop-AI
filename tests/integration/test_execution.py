"""Phase 4 against REAL Supabase Postgres, inside an isolated schema `bioloop_test` that this module
creates, migrates, seeds and finally drops. The operational demo data in `public` is never touched.
Email sending here is MOCKED (no SMTP traffic); real SMTP is tested in test_smtp_live.py.
"""
import dataclasses
import smtplib
import threading
import uuid
from datetime import date

import psycopg
import pytest

from bioloop.baselines import schedule_route
from bioloop.config import load_settings
from bioloop.data import dataset_hash, load_dataset
from bioloop.db import RUNTIME_TABLES, connect, load_snapshot, migrate, seed
from bioloop.execution import BookingError, execute_plan
from bioloop.models import Goal, Plan
from bioloop.notifier import process_outbox
from bioloop.optimizer import optimize, plan_metrics, plan_signature
from bioloop.osrm import load_cache, locations
from bioloop.plans import PlanError, record_decision, save_plan
from bioloop.validation import validate_plan

pytestmark = pytest.mark.integration
SCHEMA = "bioloop_test"
DAY = date(2026, 12, 10)
M = load_cache(locations(load_dataset()))
REAL = load_settings()
# Fake SMTP identity: these tests never contact a mail server.
S = dataclasses.replace(REAL, smtp_host="smtp.invalid", smtp_user="fake-user@example.test",
                        smtp_password="FAKE-SMTP-SECRET-123", smtp_from="bioloop@example.test",
                        test_inbox="inbox@example.test")
HUMAN = "human:test-operator"


class Outbox:
    """Mock sender that records messages instead of sending them."""
    def __init__(self, fail: Exception | None = None):
        self.sent, self.fail = [], fail

    def __call__(self, settings, to, subject, body, message_id):
        if self.fail:
            raise self.fail
        self.sent.append((to, subject, body, message_id))


@pytest.fixture(scope="module")
def schema():
    if not REAL.database_url:
        pytest.skip("DATABASE_URL not configured")
    with connect(REAL) as c:
        c.execute(f"drop schema if exists {SCHEMA} cascade")   # only our own test schema
        c.execute(f"create schema {SCHEMA}")
        c.commit()
    with connect(REAL, SCHEMA) as c:
        migrate(c)
        c.commit()
    yield SCHEMA
    with connect(REAL) as c:
        c.execute(f"drop schema {SCHEMA} cascade")
        c.commit()


@pytest.fixture
def conn(schema):
    with connect(REAL, schema) as c:
        c.execute(f"truncate {', '.join(RUNTIME_TABLES)} restart identity cascade")
        seed(c, load_dataset())   # restores master data (and request statuses) for every test
        c.commit()
        yield c


def make_plan(conn, trips, version=1, goal_id="t") -> Plan:
    ds, ops = load_snapshot(conn)
    veh = {v.id: v for v in ds.vehicles}
    fac = {f.id: f for f in ds.facilities}
    req = {r.id: r for r in ds.requests}
    routes = tuple(schedule_route(veh[v], fac[f], [req[x] for x in rids], ds, M) for v, f, rids in trips)
    from bioloop.carbon_engine import TripInput, load_factors
    tr = [TripInput(veh[r.vehicle_id], r.distance_km, r.load_kg) for r in routes]
    plan = Plan(id=str(uuid.uuid4()), goal_id=goal_id, version=version, alternative="test", routes=routes,
                metrics=plan_metrics(list(routes), tr, Goal(service_date=DAY), load_factors(), M, dataset_hash(ds)),
                inputs_hash=dataset_hash(ds), plan_hash=plan_signature(routes))
    assert validate_plan(plan, ds, M).ok
    save_plan(conn, plan, DAY, ops)
    return plan


def approve(conn, plan):
    return record_decision(conn, plan.id, plan.version, plan.plan_hash, "approved", HUMAN)


def count(conn, sql, *args):
    return conn.execute(sql, args).fetchone()[0]


def status(conn, plan):
    return count(conn, "select status from plans where id = %s", plan.id)


# ---- lifecycle -------------------------------------------------------------------------------

def test_successful_booking_from_optimizer_plan(conn):
    ds, ops = load_snapshot(conn)
    res = optimize(ds, M, Goal(service_date=DAY, target_kg=800), time_limit_s=1.0)
    plan = res.plans[0]
    save_plan(conn, plan, DAY, ops)
    approve(conn, plan)
    box = Outbox()
    out = execute_plan(conn, plan.id, S, matrix=M, sender=box)
    served = {s.node for r in plan.routes for s in r.stops if s.kind == "pickup"}
    assert out.status == "executed" and out.trips == len(plan.routes) and out.bookings == len(served)
    assert count(conn, "select count(*) from bookings") == len(served)
    assert count(conn, "select count(*) from requests where status = 'booked'") == len(served)
    assert status(conn, plan) == "executed"
    assert out.notification == {"claimed": 1, "sent": 1, "failed": 0, "errors": []}   # MOCKED delivery
    to, subject, body, mid = box.sent[0]
    assert to == "inbox@example.test" and plan.id in body and "V1" in body and mid.startswith("bioloop-notification-")


def test_execution_without_approval_is_refused(conn):
    plan = make_plan(conn, [("V1", "F1", ["R01"])])
    with pytest.raises(BookingError) as e:
        execute_plan(conn, plan.id, S, sender=Outbox())
    assert e.value.code == "plan_not_approved"
    assert count(conn, "select count(*) from executions") == 0


def test_rejected_plan_cannot_be_executed_or_approved(conn):
    plan = make_plan(conn, [("V1", "F1", ["R01"])])
    record_decision(conn, plan.id, plan.version, plan.plan_hash, "rejected", HUMAN)
    with pytest.raises(PlanError) as e:
        approve(conn, plan)
    assert e.value.code == "plan_not_proposed"
    with pytest.raises(BookingError) as e:
        execute_plan(conn, plan.id, S, sender=Outbox())
    assert e.value.code == "plan_not_approved" and count(conn, "select count(*) from bookings") == 0


def test_wrong_hash_or_version_cannot_be_approved(conn):
    plan = make_plan(conn, [("V1", "F1", ["R01"])])
    with pytest.raises(PlanError) as e:
        record_decision(conn, plan.id, plan.version, "0" * 64, "approved", HUMAN)
    assert e.value.code == "hash_mismatch"
    with pytest.raises(PlanError) as e:
        record_decision(conn, plan.id, plan.version + 1, plan.plan_hash, "approved", HUMAN)
    assert e.value.code == "version_mismatch"


def test_only_humans_can_approve(conn):
    plan = make_plan(conn, [("V1", "F1", ["R01"])])
    with pytest.raises(PlanError):
        record_decision(conn, plan.id, plan.version, plan.plan_hash, "approved", "agent:bioloop")
    with pytest.raises(psycopg.errors.CheckViolation):   # even direct SQL cannot bypass it
        with conn.transaction():
            conn.execute("select record_decision(%s, %s, %s, 'approved', 'agent:bioloop')",
                         (plan.id, plan.version, plan.plan_hash))


def test_plans_are_immutable_after_saving(conn):
    plan = make_plan(conn, [("V1", "F1", ["R01"])])
    with pytest.raises(psycopg.errors.RaiseException, match="immutable"):
        with conn.transaction():
            conn.execute("update plans set routes = '[]' where id = %s", (plan.id,))


def test_capacity_reduction_after_approval_makes_plan_stale(conn):
    plan = make_plan(conn, [("V1", "F1", ["R01", "R02"])])
    approve(conn, plan)
    with conn.transaction():
        conn.execute("update facilities set capacity_kg_day = 100 where id = 'F1'")   # material change
    assert status(conn, plan) == "stale"
    assert count(conn, "select count(*) from approvals where plan_id = %s and valid", plan.id) == 0
    with pytest.raises(BookingError) as e:
        execute_plan(conn, plan.id, S, sender=Outbox())
    assert e.value.code == "plan_not_approved"   # stale + invalidated approval
    with pytest.raises(PlanError) as e:
        approve(conn, plan)
    assert e.value.code == "plan_not_proposed"


def test_vehicle_breakdown_after_approval(conn):
    plan = make_plan(conn, [("V1", "F1", ["R01"])])
    approve(conn, plan)
    with conn.transaction():
        conn.execute("update vehicles set status = 'broken' where id = 'V1'")
    with pytest.raises(BookingError):
        execute_plan(conn, plan.id, S, sender=Outbox())
    assert count(conn, "select count(*) from trips") == 0


def test_stale_snapshot_cannot_be_saved(conn):
    ds, ops = load_snapshot(conn)
    with conn.transaction():
        conn.execute("update vehicles set capacity_kg = 590 where id = 'V1'")
    routes = (schedule_route(ds.vehicles[0], ds.facilities[0], [ds.requests[0]], ds, M),)
    plan = Plan(id=str(uuid.uuid4()), goal_id="t", version=1, alternative="x", routes=routes,
                inputs_hash=dataset_hash(ds), plan_hash=plan_signature(routes))
    with pytest.raises(PlanError) as e:
        save_plan(conn, plan, DAY, ops)
    assert e.value.code == "stale_plan"


# ---- idempotency and duplicates ----------------------------------------------------------------

def test_duplicate_execution_is_idempotent(conn):
    plan = make_plan(conn, [("V1", "F1", ["R01", "R02"])])
    approve(conn, plan)
    first = execute_plan(conn, plan.id, S, sender=Outbox())
    again = execute_plan(conn, plan.id, S, sender=Outbox())
    assert first.status == "executed" and again.status == "already_executed"
    assert again.execution_id == first.execution_id and again.bookings == 2
    assert count(conn, "select count(*) from bookings") == 2 and count(conn, "select count(*) from executions") == 1


def test_idempotency_key_cannot_be_reused_for_another_plan(conn):
    a = make_plan(conn, [("V1", "F1", ["R01"])])
    b = make_plan(conn, [("V2", "F2", ["R09"])], goal_id="other")
    approve(conn, a)
    approve(conn, b)
    execute_plan(conn, a.id, S, key="shared-key-123", sender=Outbox())
    with pytest.raises(BookingError) as e:
        execute_plan(conn, b.id, S, key="shared-key-123", sender=Outbox())
    assert e.value.code == "idempotency_key_reused"
    assert count(conn, "select status from plans where id = %s", b.id) == "approved"


def test_same_request_cannot_be_booked_twice(conn):
    a = make_plan(conn, [("V1", "F1", ["R01", "R02"])])
    b = make_plan(conn, [("V2", "F2", ["R02", "R09"])], goal_id="other")
    approve(conn, a)
    approve(conn, b)
    execute_plan(conn, a.id, S, sender=Outbox())
    with pytest.raises(BookingError) as e:
        execute_plan(conn, b.id, S, sender=Outbox())
    assert e.value.code == "request_not_pending"
    assert count(conn, "select count(*) from bookings where request_id = 'R02'") == 1


def test_db_constraints_block_duplicates_directly(conn):
    plan = make_plan(conn, [("V1", "F1", ["R01"])])
    approve(conn, plan)
    execute_plan(conn, plan.id, S, sender=Outbox())
    trip = count(conn, "select id from trips")
    exe = count(conn, "select id from executions")
    with pytest.raises(psycopg.errors.UniqueViolation):
        with conn.transaction():
            conn.execute("insert into bookings (trip_id, request_id, weight_kg) values (%s, 'R01', 120)", (trip,))
    with pytest.raises(psycopg.errors.UniqueViolation):
        with conn.transaction():
            conn.execute("insert into trips (execution_id, vehicle_id, facility_id, service_date, load_kg, "
                         "distance_km) values (%s, 'V1', 'F2', %s, 10, 1)", (exe, DAY))


def test_conflicting_vehicle_assignment(conn):
    a = make_plan(conn, [("V1", "F1", ["R01"])])
    b = make_plan(conn, [("V1", "F2", ["R09"])], goal_id="other")
    approve(conn, a)
    approve(conn, b)
    execute_plan(conn, a.id, S, sender=Outbox())
    with pytest.raises(BookingError) as e:
        execute_plan(conn, b.id, S, sender=Outbox())
    assert e.value.code == "vehicle_already_assigned"


def test_failure_mid_plan_rolls_back_everything(conn):
    y = make_plan(conn, [("V2", "F2", ["R09"])], goal_id="y")
    x = make_plan(conn, [("V1", "F1", ["R04"]), ("V2", "F2", ["R13"])], goal_id="x")   # 2nd trip will conflict
    approve(conn, y)
    approve(conn, x)
    execute_plan(conn, y.id, S, sender=Outbox())
    with pytest.raises(BookingError) as e:
        execute_plan(conn, x.id, S, sender=Outbox())
    assert e.value.code == "vehicle_already_assigned"
    assert count(conn, "select count(*) from trips") == 1          # only plan y's trip
    assert count(conn, "select status from requests where id = 'R04'") == "pending"
    assert count(conn, "select count(*) from executions") == 1
    assert status(conn, x) == "approved"


# ---- concurrency (separate connections, started together) ---------------------------------------

def race(schema, fns):
    barrier, results = threading.Barrier(len(fns)), [None] * len(fns)

    def run(i, fn):
        with connect(REAL, schema) as c:
            barrier.wait()
            try:
                results[i] = fn(c)
            except Exception as e:  # noqa: BLE001
                results[i] = e
    threads = [threading.Thread(target=run, args=(i, f)) for i, f in enumerate(fns)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    return results


def test_concurrent_execution_of_same_plan(conn, schema):
    plan = make_plan(conn, [("V1", "F1", ["R01", "R02"])])
    approve(conn, plan)
    res = race(schema, [lambda c, k=k: execute_plan(c, plan.id, S, key=k, sender=Outbox())
                        for k in ("concurrent-key-A", "concurrent-key-B")])
    ok = [r for r in res if not isinstance(r, Exception)]
    errs = [r for r in res if isinstance(r, BookingError)]
    assert len(ok) == 1 and ok[0].status == "executed"
    assert len(errs) == 1 and errs[0].code == "plan_already_executed"
    assert count(conn, "select count(*) from bookings") == 2


def test_concurrent_retry_with_same_key(conn, schema):
    plan = make_plan(conn, [("V1", "F1", ["R01"])])
    approve(conn, plan)
    res = race(schema, [lambda c: execute_plan(c, plan.id, S, key="same-key-xyz", sender=Outbox())] * 2)
    assert sorted(r.status for r in res) == ["already_executed", "executed"]
    assert count(conn, "select count(*) from bookings") == 1


def test_concurrent_facility_overbooking_is_prevented(conn, schema):
    with conn.transaction():
        conn.execute("update facilities set capacity_kg_day = 300 where id = 'F2'")
    a = make_plan(conn, [("V1", "F2", ["R09", "R13", "R14"])], goal_id="a")   # 200 kg
    b = make_plan(conn, [("V2", "F2", ["R01", "R02"])], goal_id="b")          # 210 kg
    approve(conn, a)
    approve(conn, b)
    res = race(schema, [lambda c: execute_plan(c, a.id, S, sender=Outbox()),
                        lambda c: execute_plan(c, b.id, S, sender=Outbox())])
    ok = [r for r in res if not isinstance(r, Exception)]
    errs = [r for r in res if isinstance(r, BookingError)]
    assert len(ok) == 1 and len(errs) == 1 and errs[0].code == "facility_capacity_exceeded"
    assert count(conn, "select sum(load_kg) from trips where facility_id = 'F2'") <= 300


# ---- notifications --------------------------------------------------------------------------------

def test_smtp_failure_keeps_booking_and_retry_does_not_rebook(conn):
    plan = make_plan(conn, [("V1", "F1", ["R01"])])
    approve(conn, plan)
    boom = smtplib.SMTPAuthenticationError(535, f"auth failed for {S.smtp_user} pw {S.smtp_password}".encode())
    out = execute_plan(conn, plan.id, S, sender=Outbox(fail=boom))
    assert out.status == "executed" and out.notification["failed"] == 1
    row = conn.execute("select status, attempts, last_error from notifications").fetchone()
    assert row[0] == "failed" and row[1] == 1
    assert S.smtp_password not in row[2] and S.smtp_user not in row[2] and "***" in row[2]   # redacted
    assert count(conn, "select count(*) from bookings") == 1

    box = Outbox()
    retry = process_outbox(conn, S, sender=box)
    assert retry["sent"] == 1 and len(box.sent) == 1
    assert count(conn, "select status from notifications") == "sent"
    assert count(conn, "select count(*) from bookings") == 1 and count(conn, "select count(*) from executions") == 1
    assert process_outbox(conn, S, sender=box)["claimed"] == 0     # nothing left to resend


def test_concurrent_outbox_workers_never_share_a_row(conn, schema):
    for goal, trip in (("a", ("V1", "F1", ["R01"])), ("b", ("V2", "F2", ["R09"]))):
        p = make_plan(conn, [trip], goal_id=goal)
        approve(conn, p)
        execute_plan(conn, p.id, S, send=False)
    claims = race(schema, [lambda c: [r[0] for r in c.execute(
        "select id from claim_notifications(10, 300, 5)").fetchall()]] * 2)
    conn.commit()
    flat = [i for ids in claims for i in ids]
    assert sorted(flat) == sorted(set(flat)) and len(flat) == 2
