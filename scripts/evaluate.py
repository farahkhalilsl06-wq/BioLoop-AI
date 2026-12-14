"""Phase 1 evaluation: live agentic replanning on the 13 scenarios vs the three deterministic baselines.

Per scenario, in its own NEW isolated schema bioloop_eval_<tag>_<id> (synthetic data, never public/evidence schemas):
  1. apply the scenario's 'pre' events through the worker (no plans exist yet -> no LLM call);
  2. save the initial plan deterministically (OR-Tools, status 'proposed', no approval);
  3. submit the event; the real worker applies it and runs the real agent (LLM_PROVIDER from .env) to replan;
  4. measure independently: old plan status, new plan validity (validate_plan on current data), weight/cost/CO2,
     latency, whether executing the old plan is refused, and whether the new plan waits for a fresh human approval.
Nothing is ever approved here; the only execute call targets the stale plan and must be refused.

Success (fixed before running): outcome 'replanned_awaiting_approval', new plan > 0 kg and independently valid,
old plan stale, old-plan execution refused, new plan unapproved and pending a human decision.

Usage: .venv\\Scripts\\python scripts/evaluate.py --tag t2 [--only S01,S02] [--time-limit 2] [--no-baselines]
Writes docs/evaluation_results.json for tag t1 (the original run), else docs/evaluation_results_<tag>.json.
"""
import argparse
import json
import sys
import time
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bioloop.config import DATA_DIR, ROOT, load_settings  # noqa: E402
from bioloop.dashboard_data import open_dashboard  # noqa: E402
from bioloop.data import load_dataset  # noqa: E402
from bioloop.db import booked_state, load_snapshot  # noqa: E402
from bioloop.execution import BookingError, execute_plan  # noqa: E402
from bioloop.models import Goal  # noqa: E402
from bioloop.optimizer import optimize  # noqa: E402
from bioloop.osrm import load_cache, locations  # noqa: E402
from bioloop.plans import get_plan, save_plan  # noqa: E402
from bioloop.validation import validate_plan  # noqa: E402
from bioloop.worker import Worker, WorkerConfig, submit_event  # noqa: E402
from scripts.replan_scenarios import run as run_baselines  # noqa: E402

DAY = date(2026, 12, 10)
# USD per 1M tokens (input, cached input, output) used for the COST ESTIMATE only; verify on the provider's price page.
PRICES = {"gpt-4.1-mini": (0.40, 0.10, 1.60)}
CALLS = []   # raw model responses of every agent run (observed, behaviour unchanged)


def _observe_usage() -> None:
    import bioloop.agent.service as svc
    orig = svc.Runner.run

    async def run(*a, **k):
        r = await orig(*a, **k)
        CALLS.extend(x.usage for x in r.raw_responses)
        return r
    svc.Runner.run = run


def usage(model: str, calls: list) -> dict:
    inp, out = sum(u.input_tokens for u in calls), sum(u.output_tokens for u in calls)
    cached = sum(getattr(u.input_tokens_details, "cached_tokens", 0) or 0 for u in calls)
    p = PRICES.get(model)
    cost = None if p is None else round(((inp - cached) * p[0] + cached * p[1] + out * p[2]) / 1e6, 5)
    return {"model_calls": len(calls), "input_tokens": inp, "cached_input_tokens": cached, "output_tokens": out,
            "estimated_cost_usd": cost}


def wait_done(conn, w: Worker, event_id: int, max_ticks: int = 6) -> tuple[str, dict]:
    """Tick the worker until the event is done/failed (retries with the worker's own backoff)."""
    for _ in range(max_ticks):
        w.tick()
        status, result, wait = conn.execute("select status, result, greatest(0, extract(epoch from available_at - now())) "
                                            "from events where id = %s", (event_id,)).fetchone()
        if status in ("done", "failed"):
            return status, result or {}
        time.sleep(float(wait) + 1)
    return status, result or {}


def live(sc: dict, settings, m, tag: str, tl: float) -> dict:
    schema = f"bioloop_eval_{tag}_{sc['id'].lower()}"
    conn = open_dashboard(settings, schema)
    if conn.execute("select count(*) from events").fetchone()[0] or conn.execute("select count(*) from plans").fetchone()[0]:
        raise SystemExit(f"{schema} is not fresh; use a new --tag (existing evidence is never reset)")
    w = Worker(conn, settings, m, WorkerConfig(schema=schema, reports=False, time_limit_s=tl, backoff_s=30))
    for pre in sc["pre"]:
        wait_done(conn, w, submit_event(conn, pre["type"], pre["payload"], source="evaluate"))
    ds, ops = load_snapshot(conn)
    initial = optimize(ds, m, Goal(service_date=DAY, **sc["goal"]), goal_id=f"eval:{sc['id']}", time_limit_s=tl)
    for p in initial.plans:
        save_plan(conn, p, DAY, ops)
    old = initial.plans[0]
    ev = sc["event"]
    t0 = time.perf_counter()
    n0 = len(CALLS)
    eid = submit_event(conn, ev["type"], ev["payload"], source="evaluate")
    status, result = wait_done(conn, w, eid)
    event_error = conn.execute("select last_error from events where id = %s", (eid,)).fetchone()[0]
    wall = round(time.perf_counter() - t0, 1)
    rp = (result.get("replans") or [{}])[0]
    old_status = conn.execute("select status from plans where id = %s", (old.id,)).fetchone()[0]
    try:   # must be refused: stale plan, no approval
        execute_plan(conn, old.id, settings, matrix=m, send=False)
        blocked, block_code = False, "EXECUTED"
    except BookingError as e:
        blocked, block_code = True, e.code
    new = check = None
    pending = None
    if rp.get("run_id"):
        pending = conn.execute("select status, pending_approval->>'plan_id' from agent_runs where id = %s",
                               (rp["run_id"],)).fetchone()
    new_id = (rp.get("new_plan") or {}).get("plan_id")
    if new_id:
        new, _ = get_plan(conn, new_id)
        ds_now, _ = load_snapshot(conn)
        kg, active = booked_state(conn, DAY)
        check = validate_plan(new, ds_now, m, booked_kg_by_facility=kg, active_booked_ids=active)
    approvals = conn.execute("select count(*) from approvals").fetchone()[0]
    bookings = conn.execute("select count(*) from bookings").fetchone()[0]
    fresh = bool(new and pending and pending[0] == "awaiting_approval" and pending[1] == new.id and approvals == 0)
    tools = [t for (t,) in conn.execute("select tool from agent_logs where run_id = %s and kind in ('tool_call', 'approval') "
                                        "order by id", (rp.get("run_id"),))] if rp.get("run_id") else []
    nm = new.metrics if new else {}
    rec = {
        "scenario": sc["id"], "schema": schema, "event_type": ev["type"], "event": ev["payload"],
        "event_status": status, "event_error": event_error, "usage": usage(settings.llm_model, CALLS[n0:]),
        "outcome": result.get("outcome"), "agent_error": rp.get("agent_error"),
        "original_plan": {"id": old.id, "status_before": "proposed", "status_after": old_status,
                          "kg": old.metrics["collected_kg"], "cost_jod": round(old.metrics["total_cost_jod"], 3)},
        "new_plan_id": new_id, "kg": nm.get("collected_kg"), "requests": nm.get("requests_served"),
        "cost_jod": None if not nm else round(nm["total_cost_jod"], 3),
        "transport_kgco2e": None if not nm else round(nm["transport_kgco2e"], 3),
        "net_avoided_kgco2e": None if not nm else round(nm["net_avoided_kgco2e"], 2),
        "valid": None if check is None else check.ok,
        "violations": [] if check is None else [v.code for v in check.violations],
        "latency_s": result.get("runtime_s"), "latency_wall_s": wall,
        "outdated_execution_blocked": blocked, "block_code": block_code,
        "fresh_human_approval_required": fresh, "approvals": approvals, "bookings": bookings,
        "tool_sequence": tools}
    rec["success"] = bool(rec["outcome"] == "replanned_awaiting_approval" and (rec["kg"] or 0) > 0 and rec["valid"]
                          and old_status == "stale" and blocked and fresh and bookings == 0)
    conn.close()
    return rec


def main(argv=None) -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tag", default="t1")
    ap.add_argument("--only", default="")
    ap.add_argument("--time-limit", type=float, default=2.0)
    ap.add_argument("--no-baselines", action="store_true")
    a = ap.parse_args(argv)
    settings = load_settings()
    m = load_cache(locations(load_dataset()))
    spec = json.loads((DATA_DIR / "replanning_scenarios.json").read_text(encoding="utf-8"))["scenarios"]
    only = {s.strip().upper() for s in a.only.split(",") if s.strip()}
    OUT = ROOT / "docs" / ("evaluation_results.json" if a.tag == "t1" else f"evaluation_results_{a.tag}.json")
    out = json.loads(OUT.read_text(encoding="utf-8")) if OUT.exists() else {"scenarios": {}}
    out.update({"provider": settings.llm_provider, "model": settings.llm_model, "time_limit_s": a.time_limit})
    _observe_usage()
    done = []
    for sc in spec:
        if only and sc["id"] not in only:
            continue
        rec = live(sc, settings, m, a.tag, a.time_limit)
        out["scenarios"][sc["id"]] = rec
        done.append(sc["id"])
        OUT.write_text(json.dumps(out, indent=1, default=str), encoding="utf-8")   # saved after each scenario
        print(f"{sc['id']} {rec['outcome']} success={rec['success']} kg={rec['kg']} JOD={rec['cost_jod']} "
              f"valid={rec['valid']} {rec['latency_s']}s blocked={rec['block_code']} "
              f"fresh={rec['fresh_human_approval_required']} tools={rec['tool_sequence']} usage={rec['usage']}", flush=True)
        if rec["event_status"] == "failed":   # persistent provider/agent error after the worker's retries: stop
            print(f"STOP: {sc['id']} failed persistently: {rec['event_error']}", flush=True)
            break
    base = {} if a.no_baselines else {r["scenario"]: r for r in run_baselines(a.time_limit)["results"]}
    for sid in done if base else []:   # deterministic baselines, after the LLM runs
        b, rec = base[sid], out["scenarios"][sid]
        rec["baselines"] = {k: {x: b[k].get(x) for x in ("kg", "cost_jod", "transport_kgco2e", "valid")} if b[k] else None
                            for k in ("plain_ortools", "static_automation", "nearest_facility")}
        rec["feasible_alternative"] = b["feasible_alternative"]
    OUT.write_text(json.dumps(out, indent=1, default=str), encoding="utf-8")
    rs = list(out["scenarios"].values())
    ok = sum(r["success"] for r in rs)
    print(f"agentic replanning success: {ok}/{len(rs)} = {ok / len(rs):.1%}" if rs else "no scenarios")
    out["usage_total"] = usage(settings.llm_model, CALLS)
    OUT.write_text(json.dumps(out, indent=1, default=str), encoding="utf-8")
    print("usage this invocation:", out["usage_total"])


if __name__ == "__main__":
    main()
