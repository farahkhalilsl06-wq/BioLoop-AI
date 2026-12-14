"""Baselines for comparison, on the same data, matrix, constraints and target semantics.

- nearest_compatible_facility: every request goes to its nearest compatible facility (road km);
  each vehicle serves one facility group; stops are added by cheapest feasible insertion in
  earliest-deadline order until the target is met. Every insertion is accepted only if the whole
  partial plan passes validation.validate_plan, so the baseline is always a valid plan.
- plain_ortools: the optimizer's cheapest plan with no agent involved (for the Phase 8 comparison).
- Static event automation is evaluated with the event worker (Phase 7).
"""
import math
import time as _time
import uuid

from bioloop.carbon_engine import Factors, TripInput, load_factors
from bioloop.data import Dataset, dataset_hash
from bioloop.models import CollectionRequest, Facility, Goal, Plan, Route, Stop, ValidationIssue, Vehicle, \
    VehicleStatus
from bioloop.optimizer import optimize, plan_metrics, plan_signature
from bioloop.osrm import Matrix
from bioloop.validation import to_min, validate_plan, validate_requests


def schedule_route(vehicle: Vehicle, facility: Facility, requests: list[CollectionRequest], ds: Dataset,
                   matrix: Matrix) -> Route:
    """Earliest-time schedule: leave at shift start, wait for windows/hours, include the return leg."""
    depot = ds.depot.id
    t = to_min(vehicle.shift_start)
    stops = [Stop(node=depot, kind="depot", arrival_min=t, departure_min=t, load_kg=0.0)]
    here, km, kg = depot, 0.0, 0.0
    for r in requests:
        arrive = t + matrix.minutes(here, r.source_id)
        km += matrix.km(here, r.source_id)
        kg += r.weight_kg
        t = max(arrive, to_min(r.window_start)) + r.service_min
        here = r.source_id
        stops.append(Stop(node=r.id, kind="pickup", arrival_min=math.ceil(arrive), departure_min=math.ceil(t),
                          load_kg=kg))
    arrive = t + matrix.minutes(here, facility.id)
    t = max(arrive, to_min(facility.receive_from)) + facility.unload_min
    back = t + matrix.minutes(facility.id, depot)
    km += matrix.km(here, facility.id) + matrix.km(facility.id, depot)
    stops += [Stop(node=facility.id, kind="facility", arrival_min=math.ceil(arrive), departure_min=math.ceil(t),
                   load_kg=0.0),
              Stop(node=depot, kind="depot", arrival_min=math.ceil(back), departure_min=math.ceil(back), load_kg=0.0)]
    return Route(vehicle_id=vehicle.id, facility_id=facility.id, stops=tuple(stops), distance_km=round(km, 3),
                 duration_min=round(back - to_min(vehicle.shift_start), 1), load_kg=round(kg, 2))


def nearest_compatible_facility(ds: Dataset, matrix: Matrix, goal: Goal, *, goal_id: str = "goal",
                                booked_kg_by_facility: dict[str, float] | None = None,
                                active_booked_ids: frozenset[str] = frozenset(),
                                factors: Factors | None = None, allow_approximate: bool = False) -> Plan | None:
    t0 = _time.perf_counter()
    factors = factors or load_factors()
    booked = booked_kg_by_facility or {}
    inputs_hash = dataset_hash(ds)
    rv = validate_requests(ds.requests, ds.facilities, ds.vehicles, active_booked_ids, goal.service_date)
    eligible = [r for r in ds.requests if r.id in rv.eligible and r.source_id in matrix.ids]
    open_fac = [f for f in ds.facilities if f.capacity_kg_day - booked.get(f.id, 0.0) > 0]

    groups: dict[str, list[CollectionRequest]] = {f.id: [] for f in open_fac}
    for r in eligible:
        compatible = [f for f in open_fac if r.waste_type in f.accepted_types]
        if compatible:
            groups[min(compatible, key=lambda f: (matrix.km(r.source_id, f.id), f.id)).id].append(r)
    fac_by_id = {f.id: f for f in open_fac}
    cap = goal.max_kg or math.inf
    # same quantity semantics as the optimizer: collect as much as possible unless target mode
    target = goal.target_kg if goal.mode == "target" else math.inf

    def collected(routes):
        return sum(x.load_kg for x in routes)

    def valid(routes):
        p = _plan(routes, "probe")
        return validate_plan(p, ds, matrix, booked_kg_by_facility=booked, active_booked_ids=active_booked_ids,
                             current_inputs_hash=inputs_hash, allow_approximate=allow_approximate).ok

    def _plan(routes, label):
        trips = [TripInput(next(v for v in ds.vehicles if v.id == x.vehicle_id), x.distance_km, x.load_kg)
                 for x in routes]
        served = {s.node for x in routes for s in x.stops if s.kind == "pickup"}
        unserved = [*rv.issues, *[ValidationIssue(code="not_selected_baseline", request_id=r.id,
                                                  message="not added by the nearest-facility heuristic")
                                  for r in eligible if r.id not in served]]
        return Plan(id=str(uuid.uuid4()), goal_id=goal_id, version=1, alternative=label, routes=tuple(routes),
                    unserved=tuple(unserved), metrics=plan_metrics(routes, trips, goal, factors, matrix, inputs_hash),
                    inputs_hash=inputs_hash, plan_hash=plan_signature(tuple(routes)))

    routes: list[Route] = []
    for v in sorted((v for v in ds.vehicles if v.status == VehicleStatus.available),
                    key=lambda v: (-v.capacity_kg, v.id)):
        if collected(routes) >= target or not any(groups.values()):
            break
        fid = max((f for f in groups if groups[f]), key=lambda f: (sum(r.weight_kg for r in groups[f]), f))
        fac, seq = fac_by_id[fid], []
        for r in sorted(groups[fid], key=lambda r: (to_min(r.window_end), r.id)):
            if collected(routes) + sum(x.weight_kg for x in seq) >= target:
                break
            if collected(routes) + sum(x.weight_kg for x in seq) + r.weight_kg > cap:
                continue
            best = None
            for pos in range(len(seq) + 1):
                cand = schedule_route(v, fac, seq[:pos] + [r] + seq[pos:], ds, matrix)
                if (best is None or cand.distance_km < best[0].distance_km) and valid([*routes, cand]):
                    best = (cand, seq[:pos] + [r] + seq[pos:])
            if best:
                seq = best[1]
        if seq:
            routes.append(schedule_route(v, fac, seq, ds, matrix))
            groups[fid] = [r for r in groups[fid] if r not in seq]

    if not routes:
        return None
    plan = _plan(routes, "nearest_compatible_facility")
    plan.metrics["runtime_s"] = round(_time.perf_counter() - t0, 3)
    plan.metrics["solver_status"] = "heuristic (greedy)"
    return plan


def plain_ortools(ds: Dataset, matrix: Matrix, goal: Goal, **kw) -> Plan | None:
    """OR-Tools cheapest plan for the goal's mode, without any agent reasoning (agent-vs-optimizer baseline)."""
    res = optimize(ds, matrix, goal, **kw)
    return res.plans[0] if res.plans else None
