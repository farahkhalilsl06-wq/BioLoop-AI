"""Data access for the Streamlit dashboard. Fixed, parameterized queries only (no user SQL).

The dashboard runs in its own sandbox schema (default `bioloop_dashboard`). `public`, `bioloop_sandbox`
and `bioloop_demo_user` are never reset by the dashboard; reset is allowed only for DASHBOARD_SCHEMA.
"""
import json
from datetime import date

import pandas as pd
import psycopg
from psycopg import sql

from bioloop.config import DATA_DIR, Settings
from bioloop.data import load_dataset
from bioloop.db import RUNTIME_TABLES, check_schema, connect, load_snapshot, migrate, seed
from bioloop.validation import validate_requests

DASHBOARD_SCHEMA = "bioloop_dashboard"
PROTECTED = {"public", "bioloop_sandbox", "bioloop_demo_user"}


def dashboard_schema(name: str | None) -> str:
    name = check_schema(name or DASHBOARD_SCHEMA)
    if name in PROTECTED or not name.startswith("bioloop_"):
        raise ValueError(f"the dashboard may not write to schema {name!r}; use a bioloop_* sandbox schema")
    return name


def open_dashboard(settings: Settings, schema: str) -> psycopg.Connection:
    """Create (if needed), migrate and, when empty, seed the sandbox schema. Never resets existing data."""
    schema = dashboard_schema(schema)
    with connect(settings) as c:
        c.execute(sql.SQL("create schema if not exists {}").format(sql.Identifier(schema)))
    conn = connect(settings, schema)
    migrate(conn)
    if conn.execute("select count(*) from depots").fetchone()[0] == 0:
        seed(conn, load_dataset())
    return conn


def reset_dashboard(conn: psycopg.Connection, schema: str, confirmation: str) -> None:
    """Destructive: clears runtime tables and re-seeds master data in the dashboard sandbox only."""
    if schema != DASHBOARD_SCHEMA or confirmation != f"RESET {DASHBOARD_SCHEMA}":
        raise PermissionError("reset is allowed only for the dashboard sandbox with the exact confirmation text")
    current = conn.execute("select current_schema()").fetchone()[0]
    if current != DASHBOARD_SCHEMA:
        raise PermissionError("connection is not on the dashboard sandbox schema")
    with conn.transaction():
        conn.execute(sql.SQL("truncate {} restart identity cascade").format(
            sql.SQL(", ").join(sql.Identifier(t) for t in RUNTIME_TABLES)))
        seed(conn, load_dataset())


def frame(conn: psycopg.Connection, query: str, params: tuple = ()) -> pd.DataFrame:
    cur = conn.execute(query, params)
    return pd.DataFrame(cur.fetchall(), columns=[c.name for c in cur.description])


# ---- operations ---------------------------------------------------------------------------------

def operations(conn: psycopg.Connection, service_date: date) -> dict[str, pd.DataFrame]:
    ds, ops = load_snapshot(conn)
    active = {r[0] for r in conn.execute("select request_id from bookings where status <> 'cancelled'")}
    check = validate_requests(ds.requests, ds.facilities, ds.vehicles, frozenset(active), service_date)
    reasons = {}
    for i in check.issues:
        reasons.setdefault(i.request_id, []).append(i.code)
    decision = {**{i: "eligible" for i in check.eligible}, **{i: "needs_info" for i in check.needs_info},
                **{i: "rejected" for i in check.rejected}}
    booked = dict(conn.execute("select facility_id, sum(load_kg) from trips where service_date = %s "
                               "and status <> 'cancelled' group by facility_id", (service_date,)).fetchall())
    return {
        "requests": pd.DataFrame([{"id": r.id, "source": r.source_id, "type": str(r.waste_type), "weight_kg": r.weight_kg,
                                   "sorted": r.sorted, "contaminated": r.contaminated,
                                   "window": f"{r.window_start:%H:%M}-{r.window_end:%H:%M}", "status": str(r.status),
                                   "check": decision.get(r.id, "-"), "reasons": ", ".join(reasons.get(r.id, []))}
                                  for r in ds.requests]),
        "sources": pd.DataFrame([{"id": s.id, "name": s.name, "kind": s.kind, "area": s.area, "lat": s.lat,
                                  "lon": s.lon, "open": f"{s.open_from:%H:%M}-{s.open_to:%H:%M}"} for s in ds.sources]),
        "vehicles": pd.DataFrame([{"id": v.id, "name": v.name, "capacity_kg": v.capacity_kg,
                                   "fuel_l_per_100km": v.fuel_l_per_100km, "fixed_jod_per_trip": v.fixed_cost_jod_per_trip,
                                   "variable_jod_per_km": v.variable_cost_jod_per_km,
                                   "shift": f"{v.shift_start:%H:%M}-{v.shift_end:%H:%M}", "status": str(v.status)}
                                  for v in ds.vehicles]),
        "facilities": pd.DataFrame([{"id": f.id, "name": f.name, "capacity_kg_day": f.capacity_kg_day,
                                     "booked_kg": float(booked.get(f.id, 0)),
                                     "remaining_kg": f.capacity_kg_day - float(booked.get(f.id, 0)),
                                     "accepts": ", ".join(f.accepted_types),
                                     "receiving": f"{f.receive_from:%H:%M}-{f.receive_to:%H:%M}"} for f in ds.facilities]),
        "ops_version": ops, "dataset": ds,
    }


# ---- plans / approvals / executions ----------------------------------------------------------------

def plans(conn: psycopg.Connection) -> pd.DataFrame:
    return frame(conn, """
        select id::text as plan_id, goal_id, version, alternative, status, ops_version,
               metrics->>'mode' as mode, metrics->>'comparison_basis' as comparison_basis,
               (metrics->>'collected_kg')::float as kg, (metrics->>'requests_served')::int as requests,
               (metrics->>'total_cost_jod')::float as cost_jod, (metrics->>'transport_kgco2e')::float as transport_co2_kg,
               (metrics->>'net_avoided_kgco2e')::float as net_co2e_kg_est, metrics->>'weight_optimality' as weight_optimality,
               left(plan_hash, 12) as hash, created_at
          from plans order by created_at desc""")


def pending_runs(conn: psycopg.Connection) -> list[dict]:
    rows = conn.execute("select id::text, goal_text, pending_approval, updated_at, event_id from agent_runs "
                        "where status = 'awaiting_approval' order by updated_at desc").fetchall()
    return [{"run_id": r[0], "goal": r[1], "pending": r[2], "updated_at": r[3], "event_id": r[4]} for r in rows]


def approvals(conn: psycopg.Connection) -> pd.DataFrame:
    return frame(conn, """
        select a.id, a.plan_id::text as plan_id, p.alternative, a.plan_version, left(a.plan_hash, 12) as hash,
               a.ops_version, a.decision, a.decided_by, a.valid, p.status as plan_status, a.decided_at
          from approvals a join plans p on p.id = a.plan_id order by a.decided_at desc""")


def executions(conn: psycopg.Connection) -> dict[str, pd.DataFrame]:
    return {
        "executions": frame(conn, """select e.id, e.plan_id::text as plan_id, p.alternative, e.idempotency_key,
                                     e.status, e.created_at from executions e join plans p on p.id = e.plan_id
                                     order by e.id desc"""),
        "trips": frame(conn, "select id, execution_id, vehicle_id, facility_id, service_date, load_kg, distance_km, "
                             "status from trips order by id"),
        "bookings": frame(conn, "select b.id, t.execution_id, b.request_id, t.vehicle_id, t.facility_id, b.weight_kg, "
                                "b.status, b.received_kg, b.received_at from bookings b join trips t on t.id = b.trip_id "
                                "order by b.id"),
        "notifications": frame(conn, "select id, execution_id, status, attempts, last_error, sent_at, created_at "
                                     "from notifications order by id"),
    }


def simulate_receipt(conn: psycopg.Connection, execution_id: int) -> int:
    """SIMULATION (synthetic demo): mark an execution's booked requests as received at their booked weight."""
    with conn.transaction():
        n = conn.execute("""update bookings set status = 'received', received_kg = weight_kg, received_at = now(), receipt_simulated = true
                            where status = 'booked' and trip_id in (select id from trips where execution_id = %s)""",
                         (execution_id,)).rowcount
        conn.execute("update trips set status = 'completed' where execution_id = %s and status = 'booked'",
                     (execution_id,))
        conn.execute("""update requests set status = 'received', updated_at = now() where id in (
                            select b.request_id from bookings b join trips t on t.id = b.trip_id
                            where t.execution_id = %s and b.status = 'received')""", (execution_id,))
    return n


def events(conn: psycopg.Connection) -> pd.DataFrame:
    return frame(conn, """select id, type, payload, status, attempts, simulated, result->>'outcome' as outcome,
                          (result->>'needs_review')::bool as needs_review, (result->>'runtime_s')::float as runtime_s,
                          worker_id, last_error, created_at, processed_at from events order by id desc""")


def event_detail(conn: psycopg.Connection, event_id: int) -> dict | None:
    row = conn.execute("select id, type, payload, status, attempts, affected, result, last_error, created_at, "
                       "processed_at from events where id = %s", (event_id,)).fetchone()
    if row is None:
        return None
    keys = ["id", "type", "payload", "status", "attempts", "affected", "result", "last_error", "created_at",
            "processed_at"]
    return dict(zip(keys, row))


def heartbeats(conn: psycopg.Connection) -> pd.DataFrame:
    return frame(conn, "select worker_id, schema_name, status, last_beat, extract(epoch from now() - last_beat)::int "
                       "as seconds_since_beat, events_processed, last_error, started_at from worker_heartbeats "
                       "order by last_beat desc")


def periodic(conn: psycopg.Connection) -> pd.DataFrame:
    return frame(conn, "select id, kind, basis, period_key, period_start, period_end, timezone, created_at, metrics "
                       "from reports where period_key is not null order by period_start desc, kind, basis")


def runs(conn: psycopg.Connection, limit: int = 30) -> pd.DataFrame:
    return frame(conn, "select id::text as run_id, trigger, status, left(goal_text, 120) as goal, error, created_at, "
                       "updated_at from agent_runs order by created_at desc limit %s", (limit,))


def run_logs(conn: psycopg.Connection, run_id: str) -> pd.DataFrame:
    return frame(conn, "select id, kind, tool, args, result, created_at from agent_logs where run_id = %s order by id",
                 (run_id,))


# ---- KPIs / weights / factors ---------------------------------------------------------------------

def weights(conn: psycopg.Connection) -> dict:
    """Planned (executed plans), booked (active bookings) and received (received_kg) are kept separate."""
    planned = conn.execute("select coalesce(sum((metrics->>'collected_kg')::float), 0) from plans "
                           "where status = 'executed'").fetchone()[0]
    booked, received = conn.execute(
        "select coalesce(sum(weight_kg) filter (where status <> 'cancelled'), 0), "
        "coalesce(sum(received_kg) filter (where status = 'received'), 0) from bookings").fetchone()
    return {"planned_kg": float(planned), "booked_kg": float(booked), "received_kg": float(received)}


def kpis(conn: psycopg.Connection, ops: dict) -> dict:
    req = ops["requests"]
    plan_status = dict(conn.execute("select status, count(*) from plans group by status").fetchall())
    notif = dict(conn.execute("select status, count(*) from notifications group by status").fetchall())
    run_status = dict(conn.execute("select status, count(*) from agent_runs group by status").fetchall())
    return {
        "requests": len(req), "eligible": int((req["check"] == "eligible").sum()),
        "needs_info": int((req["check"] == "needs_info").sum()), "rejected": int((req["check"] == "rejected").sum()),
        "eligible_kg": float(req.loc[req["check"] == "eligible", "weight_kg"].fillna(0).sum()),
        "vehicles_available": int((ops["vehicles"]["status"] == "available").sum()),
        "vehicles": len(ops["vehicles"]), "facility_remaining_kg": float(ops["facilities"]["remaining_kg"].sum()),
        "plans": plan_status, "notifications": notif, "runs": run_status,
        "executions": conn.execute("select count(*) from executions").fetchone()[0],
        **weights(conn),
    }


def diesel_price() -> dict:
    e = json.loads((DATA_DIR / "emission_factors.json").read_text(encoding="utf-8"))["economics"]["diesel_price_jod_per_l"]
    return {"value": e["value"], "status": e.get("status", ""), "note": e.get("verification_note", e.get("source", ""))}
