"""Run the replanning scenarios for the non-agentic approaches and save structured results for Phase 8.

Approaches (same data, event, goal, constraints and independent validation):
  plain_ortools     - re-optimize from scratch on the changed data (no agent)
  static_automation - fixed-rule repair of the old plan (bioloop/static_policy.py)
  nearest_facility  - nearest compatible facility heuristic on the changed data
The agentic workflow is evaluated in Phase 8 with the same scenario file (LLM quota).
"feasible_alternative" = plain OR-Tools found a valid plan with weight > 0 after the event.

Usage: .venv\\Scripts\\python scripts/replan_scenarios.py [time_limit_s]
"""
import json
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bioloop.baselines import nearest_compatible_facility  # noqa: E402
from bioloop.config import DATA_DIR, ROOT  # noqa: E402
from bioloop.data import load_dataset  # noqa: E402
from bioloop.events import apply_to_dataset, goal_after, validate_event  # noqa: E402
from bioloop.models import Goal  # noqa: E402
from bioloop.optimizer import optimize  # noqa: E402
from bioloop.osrm import load_cache, locations  # noqa: E402
from bioloop.static_policy import static_response  # noqa: E402
from bioloop.validation import validate_plan  # noqa: E402

DAY = date(2026, 12, 10)


def summary(plan, ds, m) -> dict | None:
    if plan is None:
        return None
    x = plan.metrics
    return {"kg": round(x["collected_kg"], 1), "requests": x["requests_served"], "cost_jod": round(x["total_cost_jod"], 3),
            "transport_kgco2e": round(x["transport_kgco2e"], 3), "net_avoided_kgco2e": round(x["net_avoided_kgco2e"], 2),
            "valid": validate_plan(plan, ds, m).ok}


def run(time_limit: float = 1.0) -> dict:
    base, m = load_dataset(), load_cache(locations(load_dataset()))
    spec = json.loads((DATA_DIR / "replanning_scenarios.json").read_text(encoding="utf-8"))["scenarios"]
    results = []
    for sc in spec:
        ds = base
        for pre in sc["pre"]:
            ds = apply_to_dataset(ds, pre["type"], validate_event(pre["type"], pre["payload"], ds))
        g0 = sc["goal"]
        goal0 = Goal(service_date=DAY, **g0)
        initial = optimize(ds, m, goal0, time_limit_s=time_limit).plans[0]
        ev = sc["event"]
        payload = validate_event(ev["type"], ev["payload"], ds)
        after = apply_to_dataset(ds, ev["type"], payload)
        g1 = goal_after(ev["type"], payload, {"mode": g0["mode"], "target_kg": g0.get("target_kg"), "max_kg": None})
        goal1 = Goal(service_date=DAY, **g1)
        plain = optimize(after, m, goal1, time_limit_s=time_limit)
        plain_plan = plain.plans[0] if plain.plans else None
        static = static_response(ev["type"], payload, initial, after, m, goal1)
        nearest = nearest_compatible_facility(after, m, goal1)
        results.append({
            "scenario": sc["id"], "event": ev, "goal_after": g1, "initial": summary(initial, ds, m),
            "plain_ortools": summary(plain_plan, after, m), "static_automation": {
                **(summary(static["plan"], after, m) or {"kg": 0, "valid": False}), "actions": static["actions"]},
            "nearest_facility": summary(nearest, after, m),
            "feasible_alternative": bool(plain_plan and validate_plan(plain_plan, after, m).ok
                                         and plain_plan.metrics["collected_kg"] > 0),
            "agentic": None})
    return {"time_limit_s": time_limit, "results": results}


if __name__ == "__main__":
    out = run(float(sys.argv[1]) if len(sys.argv) > 1 else 1.0)
    path = ROOT / "reports" / "output" / "replanning_scenarios_results.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(out, indent=1), encoding="utf-8")
    print(f"{'id':4} {'feasible':8} {'plain kg/JOD':>16} {'static kg/JOD':>16} {'nearest kg/JOD':>16}")
    for r in out["results"]:
        f = lambda s: f"{s['kg']:.0f}/{s['cost_jod']:.2f}{'' if s['valid'] else ' !'}" if s and s.get("cost_jod") is not None else "none"  # noqa: E731
        print(f"{r['scenario']:4} {str(r['feasible_alternative']):8} {f(r['plain_ortools']):>16} "
              f"{f(r['static_automation']):>16} {f(r['nearest_facility']):>16}")
    print(f"feasible alternatives: {sum(r['feasible_alternative'] for r in out['results'])}/{len(out['results'])}"
          f" -> {path}")
