"""Optimizer vs nearest-compatible-facility baseline on the synthetic dataset and the cached real
OSRM road matrix. No bookings are created.

Usage: .venv\\Scripts\\python scripts/optimize_demo.py [target_kg] [time_limit_s]
"""
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bioloop.baselines import nearest_compatible_facility  # noqa: E402
from bioloop.data import load_dataset  # noqa: E402
from bioloop.models import Goal  # noqa: E402
from bioloop.optimizer import optimize  # noqa: E402
from bioloop.osrm import load_cache, locations  # noqa: E402
from bioloop.validation import validate_plan  # noqa: E402

if __name__ == "__main__":
    target = float(sys.argv[1]) if len(sys.argv) > 1 else 800.0
    limit = float(sys.argv[2]) if len(sys.argv) > 2 else 2.0
    mode = sys.argv[3] if len(sys.argv) > 3 else "max_recovery"
    ds = load_dataset()
    m = load_cache(locations(ds))
    if m is None:
        sys.exit("No valid cached OSRM matrix: run scripts/fetch_osrm.py first.")
    goal = Goal(service_date=date(2026, 12, 10), target_kg=target, mode=mode)
    res = optimize(ds, m, goal, time_limit_s=limit)
    base = nearest_compatible_facility(ds, m, goal)

    print(f"Matrix: {m.provenance['provider']} fetched {m.provenance['fetched_at']} (synthetic locations, real roads)")
    print(f"Mode {mode} | results are time-limited heuristic searches ({limit} s per solve)")
    print(f"Target {target:.0f} kg | max eligible weight found {res.max_weight_kg:.0f} kg "
          f"(upper bound {res.weight_upper_bound_kg:.0f}, {res.weight_optimality}) | required {res.required_kg:.0f} kg")
    print(f"Optimizer status {res.status}, total runtime {res.runtime_s:.1f} s, rejected candidates: {len(res.rejected_plans)}")
    for s in res.stages:
        print(f"  stage {s['stage']}: {s['solver_status']} {s['runtime_s']} s {s.get('note', '')}")

    head = ("plan", "basis", "kg", "req", "veh", "km", "fuel L", "cost JOD", "CO2 kg", "net CO2e", "time s", "valid")
    print("\n" + " | ".join(f"{h:>10}" for h in head))
    rows = [(p.alternative, p, res.runtime_s) for p in res.plans]
    if base:
        rows.append(("nearest_compatible_fac", base, base.metrics["runtime_s"]))
    for name, p, rt in rows:
        x = p.metrics
        ok = validate_plan(p, ds, m, current_inputs_hash=p.inputs_hash).ok
        vals = (name[:24], x.get("comparison_basis", "-")[:10], f"{x['collected_kg']:.0f}", x["requests_served"], x["vehicles_used"], f"{x['distance_km']:.2f}",
                f"{x['fuel_l']:.2f}", f"{x['total_cost_jod']:.2f}", f"{x['transport_kgco2e']:.2f}",
                f"{x['net_avoided_kgco2e']:.1f}", f"{rt:.2f}", "yes" if ok else "NO")
        print(" | ".join(f"{v:>24}" if i == 0 else f"{v:>10}" for i, v in enumerate(vals)))
    for name, p, _ in rows:
        print(f"\n{name}:")
        for r in p.routes:
            path = " -> ".join(f"{s.node}@{s.arrival_min // 60:02d}:{s.arrival_min % 60:02d}" for s in r.stops)
            print(f"  {r.vehicle_id} -> {r.facility_id}: {r.load_kg:.0f} kg, {r.distance_km:.2f} km | {path}")
        unserved = {}
        for u in p.unserved:
            unserved.setdefault(u.code, []).append(u.request_id)
        print("  unserved:", unserved)
