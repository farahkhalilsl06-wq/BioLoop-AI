"""Deterministic optimization recommendations for an existing plan (simulation only).

For the SAME served requests (identical quantity) and the same constraints, re-run the OR-Tools optimizer:
- route allocation / combining requests / facility choice: all vehicles and facilities available;
- vehicle selection: each single vehicle on its own (one trip per vehicle per day still applies).
A recommendation is reported only if the simulated plan is valid, carries exactly the same weight, and is
cheaper and/or lower-emission. Nothing is saved or executed: acting on one requires a new plan and a fresh
human approval.
"""
import dataclasses

from bioloop.data import Dataset
from bioloop.models import Goal, Plan, VehicleStatus
from bioloop.optimizer import optimize
from bioloop.osrm import Matrix

MIN_SAVING = 0.01


def _summary(p: Plan) -> dict:
    m = p.metrics
    return {"kg": round(m["collected_kg"], 2), "cost_jod": round(m["total_cost_jod"], 3),
            "transport_kgco2e": round(m["transport_kgco2e"], 3), "distance_km": round(m["distance_km"], 2),
            "trips": [f"{r.vehicle_id}->{r.facility_id} " + ",".join(s.node for s in r.stops if s.kind == "pickup")
                      for r in p.routes]}


def recommend(plan: Plan, ds: Dataset, matrix: Matrix, *, booked_kg_by_facility: dict | None = None,
              time_limit_s: float = 1.0, allow_approximate: bool = False) -> dict:
    served = {s.node for r in plan.routes for s in r.stops if s.kind == "pickup"}
    # The plan's own requests are evaluated as if still pending, against the same day's capacity.
    reqs = [r.model_copy(update={"status": "pending"}) for r in ds.requests if r.id in served]
    base = dataclasses.replace(ds, requests=reqs)
    weight = round(sum(r.weight_kg or 0 for r in reqs), 2)
    goal = Goal(service_date=reqs[0].service_date, mode="max_recovery") if reqs else None
    current = _summary(plan)
    variants = [("re-optimized allocation, routing and facility choice", base)]
    for v in ds.vehicles:
        if v.status == VehicleStatus.available:
            variants.append((f"single vehicle {v.id}", dataclasses.replace(base, vehicles=[
                x if x.id == v.id else x.model_copy(update={"status": VehicleStatus.broken}) for x in ds.vehicles])))
    found, checked = [], []
    for label, variant in variants if goal else []:
        res = optimize(variant, matrix, goal, booked_kg_by_facility=booked_kg_by_facility,
                       time_limit_s=time_limit_s, allow_approximate=allow_approximate)
        best = next((p for p in res.plans if abs(p.metrics["collected_kg"] - weight) < 1e-6), None)
        checked.append({"variant": label, "feasible_same_weight": best is not None})
        if best is None:
            continue
        alt = _summary(best)
        saving = current["cost_jod"] - alt["cost_jod"]
        co2 = current["transport_kgco2e"] - alt["transport_kgco2e"]
        if saving >= MIN_SAVING or co2 >= MIN_SAVING:
            found.append({"recommendation": label, "same_weight_kg": weight, "current": current, "simulated": alt,
                          "cost_saving_jod": round(saving, 3), "co2_saving_kg": round(co2, 3),
                          "valid": True, "status": "simulation only - needs a new plan and human approval"})
    found.sort(key=lambda r: (-r["cost_saving_jod"], -r["co2_saving_kg"]))
    return {"plan_id": plan.id, "weight_kg": weight, "current": current, "checked": checked,
            "recommendations": found,
            "message": None if found else "No cheaper or lower-emission alternative found for the same weight "
                                          "under identical constraints (time-limited heuristic search)."}
