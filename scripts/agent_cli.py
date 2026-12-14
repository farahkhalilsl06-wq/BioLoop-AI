"""Interactive BioLoop AI agent demo (real LLM via the configured provider, default Groq).

Runs in an ISOLATED sandbox schema (default `bioloop_sandbox`, created/migrated/seeded on first use) so
bookings never touch the operational demo data in `public`.

Usage:
  .venv\\Scripts\\python scripts/agent_cli.py                    # interactive
  .venv\\Scripts\\python scripts/agent_cli.py --goal "..."       # one goal, then interactive approval
  options: --reset (re-seed the sandbox and clear its runtime tables), --schema NAME, --time-limit S
"""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bioloop.agent.service import AgentError, AgentService  # noqa: E402
from bioloop.config import load_settings, redact  # noqa: E402
from bioloop.data import load_dataset  # noqa: E402
from bioloop.db import RUNTIME_TABLES, connect, migrate, seed  # noqa: E402
from bioloop.osrm import load_cache, locations  # noqa: E402


def prepare(settings, schema: str, reset: bool):
    if schema == "public":
        sys.exit("Refusing to run the demo against public; use a sandbox schema.")
    with connect(settings) as c:
        c.execute(f"create schema if not exists {schema}")
    conn = connect(settings, schema)
    migrate(conn)
    fresh = conn.execute("select count(*) from depots").fetchone()[0] == 0
    if reset or fresh:
        conn.execute(f"truncate {', '.join(RUNTIME_TABLES)} restart identity cascade")
        seed(conn, load_dataset())
    return conn


def show(out):
    print(f"\n[run {out.run_id[:8]} | status {out.status}] tools called: {', '.join(out.tools) or '-'}")
    if out.final_output:
        print("\nAgent:\n" + out.final_output)
    if out.error:
        print(f"Error: {out.error}")
    if out.status == "awaiting_approval":
        p = out.pending
        print("\n=== HUMAN APPROVAL REQUIRED (native SDK interruption: execute_plan) ===")
        print(f"plan {p.get('plan_id')} version {p.get('version')} hash {str(p.get('plan_hash'))[:12]}... "
              f"snapshot {p.get('ops_version')} status {p.get('plan_status')}")
        s = p.get("summary") or {}
        if s:
            print(f"collected {s['collected_kg']:.0f} kg | cost {s['total_cost_jod']:.2f} JOD | transport CO2 "
                  f"{s['transport_kgco2e']:.2f} kg | net CO2e (estimate) {s['net_avoided_kgco2e']:.1f} kg")
            for t in s["trips"]:
                print(f"  {t['vehicle_id']} -> {t['facility_id']} {t['load_kg']:.0f} kg: {' > '.join(t['stops'])}")
        if p.get("error"):
            print(f"WARNING: {p['error']} - this request can only be rejected")
        print(f"One-time approval code (operator only): {out.approval_code}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--goal")
    ap.add_argument("--schema", default="bioloop_sandbox")
    ap.add_argument("--reset", action="store_true")
    ap.add_argument("--time-limit", type=float, default=2.0)
    a = ap.parse_args()
    settings = load_settings()
    print(f"Provider {settings.llm_provider} | model {settings.llm_model} | schema {a.schema} (isolated sandbox)")
    try:
        conn = prepare(settings, a.schema, a.reset)
    except Exception as e:  # noqa: BLE001
        sys.exit(f"database error: {redact(str(e), settings)}")
    matrix = load_cache(locations(load_dataset()))
    svc = AgentService(conn, settings, matrix, time_limit_s=a.time_limit)
    try:
        goal = a.goal or input("\nGoal> ").strip()
        while goal:
            out = svc.start(goal)
            show(out)
            while out.status == "awaiting_approval":
                ans = input("\nDecision [approve/reject]> ").strip().lower()
                if ans not in ("approve", "reject"):
                    continue
                operator = input("Operator id> ").strip()
                code = input("One-time approval code> ").strip()
                try:
                    out = svc.decide(out.run_id, code, "approved" if ans == "approve" else "rejected", operator)
                except AgentError as e:
                    print(f"Decision refused: {e.code}")
                    continue
                show(out)
            goal = input("\nGoal (empty to quit)> ").strip()
    finally:
        svc.close()


if __name__ == "__main__":
    try:
        main()
    except (EOFError, KeyboardInterrupt):
        print("No input: exiting. Any paused run stays 'awaiting_approval'; nothing was booked without a decision.")
