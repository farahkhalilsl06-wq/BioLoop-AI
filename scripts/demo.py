"""Reproducible end-to-end demo in ONE new isolated schema (synthetic data; real Groq, Supabase, OSRM cache, Gmail).

  1. plan   - the agent plans >= 800 kg and requests execution -> paused at the native human-approval gate;
              then event "F1 capacity 600 -> 300 kg": the worker stales the plan and the agent replans -> a NEW plan
              waits for a fresh human approval. Nothing is approved by this script.
  2. (human) approve the replacement in the dashboard, section 'Approvals & Execution' (issue a new one-time code),
              which books atomically and sends the notification email to TEST_INBOX.
  3. report - simulated receipt (labelled simulated) + environmental report (planned vs received) + recommendations
              + source-specific reports (transport allocated by load share, no double counting).

Usage:
  .venv\\Scripts\\python scripts/demo.py plan   --schema bioloop_demo_final
  $env:BIOLOOP_DASHBOARD_SCHEMA="bioloop_demo_final"; .venv\\Scripts\\python -m streamlit run app\\streamlit_app.py
  .venv\\Scripts\\python scripts/demo.py report --schema bioloop_demo_final
"""
import argparse
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bioloop.config import load_settings  # noqa: E402
from bioloop.dashboard_data import dashboard_schema, open_dashboard, simulate_receipt  # noqa: E402
from bioloop.data import load_dataset  # noqa: E402
from bioloop.db import load_snapshot  # noqa: E402
from bioloop.osrm import load_cache, locations  # noqa: E402
from bioloop.plans import get_plan  # noqa: E402
from bioloop.recommendations import recommend  # noqa: E402
from bioloop.reports import generate_report, source_report  # noqa: E402
from bioloop.worker import Worker, WorkerConfig, submit_event  # noqa: E402

DAY = date(2026, 12, 10)   # planning day of the synthetic dataset
GOAL = ("Plan the collection of at least 800 kg of sorted organic waste for the service day, explain eligible and "
        "excluded requests and the routes, and request execution of the recommended plan.")


def plan(conn, s, m, schema: str) -> None:
    if conn.execute("select count(*) from plans").fetchone()[0]:
        raise SystemExit("schema already has plans; use a new --schema (existing evidence is never reset)")
    from bioloop.agent.service import AgentService
    svc = AgentService(conn, s, m)
    try:
        out = svc.start(GOAL)
    finally:
        svc.close()
    print(f"[1] planning run {out.run_id[:8]}: {out.status} tools={out.tools}")
    if out.status != "awaiting_approval":
        raise SystemExit(f"stopped: expected a pending approval, got {out.status} {out.error or ''}")
    old = out.pending["plan_id"]
    print(f"    plan {old[:8]} awaiting human approval (not approved)")
    w = Worker(conn, s, m, WorkerConfig(schema=schema, reports=False))
    eid = submit_event(conn, "facility_capacity_drop", {"facility_id": "F1", "new_capacity_kg": 300}, source="demo")
    info = w.tick()["event"]
    rp = (info.get("replans") or [{}])[0]
    status = conn.execute("select status from plans where id = %s", (old,)).fetchone()[0]
    print(f"[2] event #{eid} F1 600 -> 300 kg: {info['status']} {info.get('outcome')} in {info.get('runtime_s')} s; "
          f"old plan {old[:8]} is {status}")
    if rp.get("new_plan"):
        n = rp["new_plan"]
        print(f"    replacement {n['plan_id'][:8]}: {n['kg']} kg, {n['cost_jod']:.2f} JOD, {n['transport_kgco2e']:.2f} kg "
              f"CO2; run {rp['run_id'][:8]} {rp['run_status']} (needs a FRESH human approval)")
    run = (rp.get("run_id") or "?")[:8]
    print("[3] HUMAN STEP (this script never approves):")
    print(f'    $env:BIOLOOP_DASHBOARD_SCHEMA="{schema}"; .venv\\Scripts\\python -m streamlit run app\\streamlit_app.py')
    print(f"    -> 'Approvals & Execution' -> pending run {run} -> issue a new one-time code -> enter your operator id "
          "and the code -> approve (books atomically + emails TEST_INBOX)")
    print(f"    then: .venv\\Scripts\\python scripts\\demo.py report --schema {schema}")


def report(conn, s, m, schema: str) -> None:
    row = conn.execute("select e.id, e.plan_id::text from executions e order by e.id desc limit 1").fetchone()
    if not row:
        raise SystemExit("no execution yet: a human must approve the plan in the dashboard first")
    eid, pid = row
    n = conn.execute("select status, attempts, sent_at from notifications where execution_id = %s", (eid,)).fetchone()
    b = conn.execute("select count(*), sum(weight_kg) from bookings b join trips t on t.id = b.trip_id "
                     "where t.execution_id = %s", (eid,)).fetchone()
    print(f"[4] execution {eid} of plan {pid[:8]}: {b[0]} bookings, {float(b[1] or 0):.0f} kg; notification {n}")
    got = simulate_receipt(conn, eid)
    print(f"[5] SIMULATED receipt: {got} bookings marked received (receipt_simulated = true)")
    for basis in ("planned_estimate", "received_actual"):
        r = generate_report(conn, DAY, DAY, basis=basis, store=False)
        print(f"[6] {basis}: counted {r['counted_kg']:.0f} kg, landfill avoided {r['avoided_landfill_kgco2e']:.2f}, "
              f"transport {r['transport_kgco2e']:.2f}, composting {r['composting_total_kgco2e']:.2f}, "
              f"net {r['net_avoided_kgco2e']:.2f} kg CO2e (estimate), cost {r['total_cost_jod']:.2f} JOD")
    rec = recommend(get_plan(conn, pid)[0], load_snapshot(conn)[0], m)
    print("[7] recommendations:", [(x["recommendation"], x["cost_saving_jod"], x["co2_saving_kg"])
                                   for x in rec["recommendations"]] or rec["message"])
    for (sid,) in conn.execute("select id from sources order by id").fetchall():
        r = source_report(conn, sid, DAY, DAY)
        e = r["received_estimate"]
        print(f"[8] source {sid} {r['source']['name']}: registered {r['registered_kg']:.0f} kg, eligible "
              f"{r['eligible_kg']:.0f}, rejected {r['rejected_kg']:.0f}, booked {r['planned_booked_kg']:.0f}, received "
              f"actual {r['received_actual_kg']:.0f} / simulated {r['received_simulated_kg']:.0f}; allocated transport "
              f"{r['allocated']['transport_kgco2e']:.2f}, net {e.get('net_avoided_kgco2e', 0):.2f} kg CO2e (estimate); "
              f"actions: {[x['request_id'] + ': ' + x['action'] for x in r['recommendations']]}")


def main(argv=None) -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("step", choices=["plan", "report"])
    ap.add_argument("--schema", required=True)
    a = ap.parse_args(argv)
    s = load_settings()
    schema = dashboard_schema(a.schema)
    conn = open_dashboard(s, schema)   # creates + seeds only if new; never resets
    m = load_cache(locations(load_dataset()))
    (plan if a.step == "plan" else report)(conn, s, m, schema)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
