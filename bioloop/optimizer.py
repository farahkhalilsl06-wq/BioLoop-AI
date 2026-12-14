"""Constraint-aware route optimization with Google OR-Tools (routing solver).

Model
- Node 0 = depot; one node per eligible request (located at its source); one end node per
  virtual vehicle. A virtual vehicle = (available physical vehicle, facility): its route is
  depot -> pickups -> that facility, and the facility -> depot return leg is added to every arc
  entering its end node. At most one virtual vehicle per physical vehicle is active
  (MVP: one trip per vehicle per day), so the solver chooses each vehicle's facility.
- Constraints: vehicle capacity, combined remaining facility capacity (all vehicles delivering
  to it, minus existing bookings), optional max_kg, waste-type compatibility, request windows
  intersected with source opening hours, vehicle shift, facility receiving hours, service and
  unloading times, waiting, and return to depot within the shift.
- Integer scaling: weight 0.01 kg, distance m, time s (rounded UP so solver times are never
  shorter than the validator's), cost 1e-5 JOD, emissions g CO2.

Lexicographic objective (Goal docstring has the quantity semantics)
1. Stage 1 maximizes eligible collected weight: every dropped 0.01 kg costs M, with
   M = (#vehicles x (#nodes + 2) x longest arc in m) + 1 > any possible total route distance,
   so no routing saving can outweigh collecting more weight.
2. Stage 2 re-solves per profile (min_cost, min_emissions, and max_recovery when more than the
   target can be collected) with the side constraint sum(load) >= required and no drop penalty,
   warm-started from the stage-1 routes.
Solutions are local-search results within a time limit: weight is reported "proven" only when it
equals a simple upper bound; cost/emission optimality is never claimed.
Every candidate plan is checked by validation.validate_plan; invalid output is never returned.
"""
import hashlib
import itertools
import json
import math
import time as _time
import uuid
from dataclasses import dataclass

from ortools.constraint_solver import pywrapcp, routing_enums_pb2

from bioloop.carbon_engine import Factors, TripInput, load_factors, planned_impact
from bioloop.data import Dataset, dataset_hash
from bioloop.models import Goal, Plan, Route, Stop, ValidationIssue, VehicleStatus
from bioloop.osrm import Matrix
from bioloop.validation import to_min, validate_plan, validate_requests

W_SCALE = 100          # 0.01 kg
COST_SCALE = 100_000   # 1e-5 JOD
EMIS_SCALE = 1000      # g CO2
DAY_S = 24 * 3600
STATUS = {v: k for k, v in routing_enums_pb2.RoutingSearchStatus.Value.items()}


@dataclass(frozen=True)
class OptimizationResult:
    status: str                         # ok | no_feasible_plan | no_eligible_requests
    plans: tuple[Plan, ...]
    rejected_plans: tuple[dict, ...]    # solver output that failed independent validation
    excluded: tuple[ValidationIssue, ...]   # requests excluded before optimization, with reasons
    max_weight_kg: float
    weight_upper_bound_kg: float
    weight_optimality: str              # proven | heuristic
    required_kg: float
    stages: tuple[dict, ...]
    runtime_s: float


def optimize(ds: Dataset, matrix: Matrix, goal: Goal, *, goal_id: str = "goal", version: int = 1,
             booked_kg_by_facility: dict[str, float] | None = None,
             active_booked_ids: frozenset[str] = frozenset(), time_limit_s: float = 2.0,
             allow_approximate: bool = False, factors: Factors | None = None) -> OptimizationResult:
    t0 = _time.perf_counter()
    if matrix.approximate and not allow_approximate:
        raise ValueError("refusing to optimize on approximate distances; use the real OSRM matrix")
    factors = factors or load_factors()
    booked = booked_kg_by_facility or {}

    # ---- eligible requests (never silently fixed) ----
    rv = validate_requests(ds.requests, ds.facilities, ds.vehicles, active_booked_ids, goal.service_date)
    excluded = [i for i in rv.issues]
    sources = {s.id: s for s in ds.sources}
    reqs = []
    for r in ds.requests:
        if r.id not in rv.eligible:
            continue
        if r.source_id not in matrix.ids:
            excluded.append(ValidationIssue(code="location_not_in_matrix", request_id=r.id,
                                            message=f"source {r.source_id} has no road-network distances"))
            continue
        src = sources[r.source_id]
        lo, hi = max(to_min(r.window_start), to_min(src.open_from)), min(to_min(r.window_end), to_min(src.open_to))
        if lo > hi:
            excluded.append(ValidationIssue(code="window_outside_source_hours", request_id=r.id,
                                            message="collection window does not overlap source opening hours"))
            continue
        reqs.append((r, lo * 60, hi * 60))

    vehicles = [v for v in ds.vehicles if v.status == VehicleStatus.available]
    remaining = {f.id: f.capacity_kg_day - booked.get(f.id, 0.0) for f in ds.facilities}
    depot = ds.depot.id

    def sec(a: str, b: str) -> int:
        return math.ceil(matrix.minutes(a, b) * 60)

    virtual = []   # (vehicle, facility, end_lo_s, end_hi_s)
    for v in vehicles:
        for f in ds.facilities:
            if remaining[f.id] <= 0:
                continue
            lo = max(to_min(f.receive_from), to_min(v.shift_start)) * 60
            hi = min(to_min(f.receive_to) * 60, to_min(v.shift_end) * 60 - f.unload_min * 60 - sec(f.id, depot))
            if lo <= hi:
                virtual.append((v, f, lo, hi))

    ub = min(sum(r.weight_kg for r, _, _ in reqs), sum(v.capacity_kg for v in vehicles),
             sum(max(x, 0.0) for x in remaining.values()), goal.max_kg if goal.max_kg else math.inf)
    if not reqs or not virtual:
        return OptimizationResult("no_eligible_requests" if not reqs else "no_feasible_plan", (), (),
                                  tuple(excluded), 0.0, max(ub, 0.0), "proven", 0.0, (),
                                  _time.perf_counter() - t0)

    # ---- node data ----
    n, k = len(reqs), len(virtual)
    loc = [depot, *[r.source_id for r, _, _ in reqs], *[f.id for _, f, _, _ in virtual]]
    end_nodes = range(n + 1, n + 1 + k)
    is_end = [False] * (n + 1) + [True] * k
    ret_of = {n + 1 + i: f.id for i, (_, f, _, _) in enumerate(virtual)}
    service_s = [0, *[r.service_min * 60 for r, _, _ in reqs], *[0] * k]
    demand = [0, *[round(r.weight_kg * W_SCALE) for r, _, _ in reqs], *[0] * k]

    def km(i: int, j: int) -> float:
        if is_end[i] or (i == 0 and is_end[j]):
            return 0.0                                   # from end / empty route
        d = matrix.km(loc[i], loc[j])
        return d + matrix.km(loc[j], depot) if is_end[j] else d   # include return leg

    N = n + 1 + k
    dist_m = [[round(km(i, j) * 1000) for j in range(N)] for i in range(N)]
    time_s = [[0 if (is_end[i] or (i == 0 and is_end[j])) else sec(loc[i], loc[j]) + service_s[i]
               for j in range(N)] for i in range(N)]
    price = factors.get("diesel_price_jod_per_l")
    co2 = factors.get("diesel_co2_kg_per_l")
    big_m = k * (N + 2) * max(max(row) for row in dist_m) + 1

    manager = pywrapcp.RoutingIndexManager(N, k, [0] * k, list(end_nodes))

    def build(profile: str, drop_penalty_per_unit: int, required_units: int, only: set | None = None):
        routing = pywrapcp.RoutingModel(manager)
        node = manager.IndexToNode

        def cb(matrix_):
            return routing.RegisterTransitCallback(lambda a, b: matrix_[node(a)][node(b)])
        dist_cb = cb(dist_m)
        time_cb = cb(time_s)
        dem_cb = routing.RegisterUnaryTransitCallback(lambda a: demand[node(a)])

        if profile == "distance":
            routing.SetArcCostEvaluatorOfAllVehicles(dist_cb)
        for vi, (v, f, _, _) in enumerate(virtual):
            if profile == "cost":
                per_m = (price * v.fuel_l_per_100km / 100 + v.variable_cost_jod_per_km) / 1000 * COST_SCALE
                routing.SetArcCostEvaluatorOfVehicle(
                    cb([[round(d * per_m) for d in row] for row in dist_m]), vi)
                routing.SetFixedCostOfVehicle(round(v.fixed_cost_jod_per_trip * COST_SCALE), vi)
            elif profile == "emissions":
                per_m = v.fuel_l_per_100km / 100 * co2 / 1000 * EMIS_SCALE
                routing.SetArcCostEvaluatorOfVehicle(
                    cb([[round(d * per_m) for d in row] for row in dist_m]), vi)

        routing.AddDimensionWithVehicleCapacity(
            dem_cb, 0, [round(v.capacity_kg * W_SCALE) for v, _, _, _ in virtual], True, "load")
        routing.AddDimension(time_cb, DAY_S, DAY_S, False, "time")
        load, tdim = routing.GetDimensionOrDie("load"), routing.GetDimensionOrDie("time")

        for i, (r, lo, hi) in enumerate(reqs, start=1):
            idx = manager.NodeToIndex(i)
            tdim.CumulVar(idx).SetRange(lo, hi)
            # Same as SetAllowedVehiclesForIndex (whose 9.15 SWIG binding rejects lists); -1 = not served.
            routing.VehicleVar(idx).SetValues(
                [-1, *[vi for vi, (_, f, _, _) in enumerate(virtual) if r.waste_type in f.accepted_types]])
            routing.AddDisjunction([idx], drop_penalty_per_unit * demand[i])
        for vi, (v, _, lo, hi) in enumerate(virtual):
            tdim.CumulVar(routing.Start(vi)).SetRange(to_min(v.shift_start) * 60, to_min(v.shift_end) * 60)
            tdim.CumulVar(routing.End(vi)).SetRange(lo, hi)
            routing.AddVariableMinimizedByFinalizer(tdim.CumulVar(routing.End(vi)))

        s = routing.solver()
        ends = [load.CumulVar(routing.End(vi)) for vi in range(k)]
        for v in vehicles:   # one trip per physical vehicle
            group = [vi for vi, (x, _, _, _) in enumerate(virtual) if x.id == v.id]
            if len(group) > 1:
                s.Add(s.Sum([routing.ActiveVehicleVar(vi) for vi in group]) <= 1)
        for f in ds.facilities:   # combined facility capacity
            group = [ends[vi] for vi, (_, x, _, _) in enumerate(virtual) if x.id == f.id]
            if group:
                s.Add(s.Sum(group) <= math.floor(remaining[f.id] * W_SCALE))
        if goal.max_kg:
            s.Add(s.Sum(ends) <= math.floor(goal.max_kg * W_SCALE))
        if required_units:
            s.Add(s.Sum(ends) >= required_units)
        for vi in range(k):          # facility-assignment enumeration: other virtual vehicles disabled
            if only is not None and vi not in only:
                s.Add(routing.ActiveVehicleVar(vi) == 0)
        return routing, tdim, load

    def routes_of(routing, sol) -> list[list[int]]:
        out = []
        for vi in range(k):
            idx, nodes = routing.Start(vi), []
            idx = sol.Value(routing.NextVar(idx))
            while not routing.IsEnd(idx):
                nodes.append(manager.IndexToNode(idx))
                idx = sol.Value(routing.NextVar(idx))
            out.append(nodes)
        return out

    stages = []
    # ---- stage 1: maximize eligible weight ----
    # Two first-solution strategies: cheapest insertion finds a good solution instantly but can stall;
    # path-cheapest-arc + GLS often reaches more weight given time. Keep the heavier result.
    # Local search cannot swap a whole vehicle->facility assignment (it would pass through infeasible
    # states), so every assignment of facilities to available vehicles is also solved with that assignment
    # fixed (MVP: at most (#facilities)^(#vehicles) small solves). The heaviest result wins.
    phys = list(dict.fromkeys(v.id for v, _, _, _ in virtual))
    options = [[vi for vi, (v, _, _, _) in enumerate(virtual) if v.id == pid] for pid in phys]
    combos = [None] + ([set(c) for c in itertools.product(*options)] if all(options) and len(virtual) > len(phys)
                       else [])
    best = None
    for strategy, only in [("PARALLEL_CHEAPEST_INSERTION", None), ("PATH_CHEAPEST_ARC", None),
                           *[("PARALLEL_CHEAPEST_INSERTION", c) for c in combos[1:]]]:
        p1 = _params(strategy, time_limit_s if only is None else min(time_limit_s, 1.0))
        routing1, tdim1, load1 = build("distance", big_m, 0, only)
        ts = _time.perf_counter()
        sol1 = routing1.SolveWithParameters(p1)
        label = strategy if only is None else "assignment " + ",".join(
            f"{virtual[vi][0].id}->{virtual[vi][1].id}" for vi in sorted(only))
        stage = {"stage": f"max_weight[{label}]",
                 "solver_status": STATUS.get(routing1.status(), str(routing1.status())),
                 "objective": sol1.ObjectiveValue() if sol1 else None,
                 "objective_unit": "m + M x dropped 0.01 kg", "runtime_s": round(_time.perf_counter() - ts, 3)}
        stages.append(stage)
        if sol1 is not None:
            r1 = routes_of(routing1, sol1)
            w = sum(demand[i] for r in r1 for i in r)
            if best is None or (w, -sol1.ObjectiveValue()) > (best[0], -best[1]):
                best = (w, sol1.ObjectiveValue(), r1, (routing1, sol1, tdim1, load1, stage))
    if best is None or best[0] == 0:
        return OptimizationResult("no_feasible_plan", (), (), tuple(excluded), 0.0, ub,
                                  "proven" if ub <= 0 else "heuristic", 0.0, tuple(stages),
                                  _time.perf_counter() - t0)
    w1, _, base_routes, stage1 = best
    w_star = w1 / W_SCALE
    # max_recovery (proposal default): compare cost/emissions only among plans at the maximum weight.
    # target (explicit request): cheapest/cleanest plans that reach min(W*, target).
    required = min(w1, round(goal.target_kg * W_SCALE)) if goal.mode == "target" else w1
    optimality = "proven" if w_star >= ub - 1e-6 else "heuristic"
    inputs_hash = dataset_hash(ds)

    # ---- stage 2: cost / emissions among plans collecting >= required (warm-started) ----
    found = [stage1]
    profiles = [("min_cost", "cost", required), ("min_emissions", "emissions", required)]
    if goal.mode == "target" and w1 > required:
        profiles.append(("max_recovery", "cost", w1))
    for label, profile, req_units in profiles:
        routing, tdim, load = build(profile, 0, req_units)
        ts = _time.perf_counter()
        init = routing.ReadAssignmentFromRoutes(base_routes, True)
        p2 = _params("PATH_CHEAPEST_ARC", time_limit_s)
        sol = (routing.SolveFromAssignmentWithParameters(init, p2) if init is not None
               else routing.SolveWithParameters(p2))
        stage = {"stage": label, "solver_status": STATUS.get(routing.status(), str(routing.status())),
                 "warm_start": init is not None, "objective": sol.ObjectiveValue() if sol else None,
                 "objective_unit": "1e-5 JOD" if profile == "cost" else "g CO2",
                 "runtime_s": round(_time.perf_counter() - ts, 3)}
        stages.append(stage)
        if sol is not None:
            found.append((routing, sol, tdim, load, stage))

    # ---- validate every candidate, then label alternatives by their ACTUAL metrics ----
    candidates, rejected, seen = [], [], set()
    for routing, sol, tdim, load, stage in found:
        plan = _to_plan(routing, sol, tdim, load, manager, reqs, virtual, ds, matrix, goal, goal_id, version,
                        stage["stage"], stage, inputs_hash, factors, w_star, optimality, rv, excluded)
        if plan.plan_hash in seen:
            continue
        seen.add(plan.plan_hash)
        check = validate_plan(plan, ds, matrix, booked_kg_by_facility=booked, active_booked_ids=active_booked_ids,
                              current_inputs_hash=inputs_hash, allow_approximate=allow_approximate)
        if check.ok:
            candidates.append(plan)
        else:
            rejected.append({"found_by": stage["stage"], "violations": [x.model_dump() for x in check.violations]})

    req_kg = required / W_SCALE
    w_final = max((p.metrics["collected_kg"] for p in candidates), default=w_star)
    floor_kg = w_final if goal.mode == "max_recovery" else req_kg
    ok = [p for p in candidates if p.metrics["collected_kg"] >= floor_kg - 1e-6]
    prefix = "max_recovery" if goal.mode == "max_recovery" else "target"
    plans = []
    if ok:
        cheapest = min(ok, key=lambda p: (p.metrics["total_cost_jod"], p.metrics["transport_kgco2e"]))
        cleanest = min(ok, key=lambda p: (p.metrics["transport_kgco2e"], p.metrics["total_cost_jod"]))
        plans.append(_relabel(cheapest, f"{prefix}_min_cost", goal.mode, cheapest))
        if cleanest.metrics["transport_kgco2e"] < cheapest.metrics["transport_kgco2e"] - 0.01:
            plans.append(_relabel(cleanest, f"{prefix}_min_emissions", goal.mode, cheapest))
        heaviest = [p for p in candidates if p.metrics["collected_kg"] >= w_final - 1e-6]
        if goal.mode == "target" and w_final > req_kg + 1e-6 and heaviest:
            mr = min(heaviest, key=lambda p: p.metrics["total_cost_jod"])
            if mr.plan_hash not in {p.plan_hash for p in plans}:
                plans.append(_relabel(mr, "max_recovery_reference", goal.mode, cheapest))
    w_star = w_final
    optimality = "proven" if w_star >= ub - 1e-6 else "heuristic"

    return OptimizationResult("ok" if plans else "no_feasible_plan", tuple(plans), tuple(rejected),
                              tuple(excluded), w_star, ub, optimality, req_kg, tuple(stages),
                              _time.perf_counter() - t0)


def _params(strategy: str, time_limit_s: float):
    p = pywrapcp.DefaultRoutingSearchParameters()
    p.first_solution_strategy = getattr(routing_enums_pb2.FirstSolutionStrategy, strategy)
    p.local_search_metaheuristic = routing_enums_pb2.LocalSearchMetaheuristic.GUIDED_LOCAL_SEARCH
    p.time_limit.FromMilliseconds(int(time_limit_s * 1000))
    return p


def _relabel(plan: Plan, label: str, mode: str, primary: Plan) -> Plan:
    m = dict(plan.metrics)
    m["found_by"] = plan.alternative
    m["mode"] = mode
    # equal_weight: directly comparable on cost/emissions with the primary (cheapest) plan
    m["comparison_basis"] = ("equal_weight" if abs(m["collected_kg"] - primary.metrics["collected_kg"]) < 1e-6
                             else "different_weight")
    m["objective"] = {"profile": label,
                      "total_cost_jod": m["total_cost_jod"], "transport_kgco2e": m["transport_kgco2e"],
                      "collected_kg": m["collected_kg"], "solver_objective": m["objective"]}
    return plan.model_copy(update={"alternative": label, "metrics": m})


def plan_signature(routes: tuple[Route, ...]) -> str:
    sig = sorted((r.vehicle_id, r.facility_id, [s.node for s in r.stops if s.kind == "pickup"]) for r in routes)
    return hashlib.sha256(json.dumps(sig).encode()).hexdigest()


def _to_plan(routing, sol, tdim, load, manager, reqs, virtual, ds, matrix, goal, goal_id, version, label, stage,
             inputs_hash, factors, w_star, optimality, rv, excluded) -> Plan:
    depot = ds.depot.id
    routes, trips, served = [], [], set()
    for vi, (v, f, _, _) in enumerate(virtual):
        if not routing.IsVehicleUsed(sol, vi):
            continue
        idx = routing.Start(vi)
        depart = sol.Min(tdim.CumulVar(idx))
        stops = [Stop(node=depot, kind="depot", arrival_min=round(depart / 60), departure_min=round(depart / 60),
                      load_kg=0.0)]
        here, t, kg, km = depot, depart, 0.0, 0.0
        idx = sol.Value(routing.NextVar(idx))
        while not routing.IsEnd(idx):
            r = reqs[manager.IndexToNode(idx) - 1][0]
            arrive = t + math.ceil(matrix.minutes(here, r.source_id) * 60)
            start = sol.Min(tdim.CumulVar(idx))
            km += matrix.km(here, r.source_id)
            kg += r.weight_kg
            t, here = start + r.service_min * 60, r.source_id
            stops.append(Stop(node=r.id, kind="pickup", arrival_min=round(arrive / 60),
                              departure_min=round(t / 60), load_kg=kg))
            served.add(r.id)
            idx = sol.Value(routing.NextVar(idx))
        arrive = t + math.ceil(matrix.minutes(here, f.id) * 60)
        unload_start = sol.Min(tdim.CumulVar(idx))
        leave = unload_start + f.unload_min * 60
        back = leave + math.ceil(matrix.minutes(f.id, depot) * 60)
        km += matrix.km(here, f.id) + matrix.km(f.id, depot)
        stops += [Stop(node=f.id, kind="facility", arrival_min=round(arrive / 60), departure_min=round(leave / 60),
                       load_kg=0.0),
                  Stop(node=depot, kind="depot", arrival_min=round(back / 60), departure_min=round(back / 60),
                       load_kg=0.0)]
        routes.append(Route(vehicle_id=v.id, facility_id=f.id, stops=tuple(stops), distance_km=round(km, 3),
                            duration_min=round((back - depart) / 60, 1), load_kg=round(kg, 2)))
        trips.append(TripInput(v, km, kg))

    collected = sum(r.load_kg for r in routes)
    # A plan already at the maximum weight found could not take more: that is capacity/time, not the target.
    target_met = goal.target_kg is not None and collected >= goal.target_kg and collected < w_star - 1e-6
    unserved = [*excluded,
                *[ValidationIssue(code="not_selected_target_met" if target_met else "not_selected_capacity_or_time",
                                  request_id=r.id,
                                  message=("target already met by cheaper selection" if target_met else
                                           "no feasible vehicle/facility/time slot left in this plan"))
                  for r, _, _ in reqs if r.id not in served]]
    metrics = {**plan_metrics(routes, trips, goal, factors, matrix, inputs_hash),
               "max_weight_found_kg": w_star, "weight_optimality": optimality,
               "cost_emissions_optimality": "not proven (time-limited local search)",
               "objective": {"profile": label, "value": stage["objective"], "unit": stage["objective_unit"]},
               "solver_status": stage["solver_status"]}
    routes_t = tuple(routes)
    return Plan(id=str(uuid.uuid4()), goal_id=goal_id, version=version, alternative=label, routes=routes_t,
                unserved=tuple(unserved), metrics=metrics, inputs_hash=inputs_hash,
                plan_hash=plan_signature(routes_t))


def plan_metrics(routes: list[Route], trips: list[TripInput], goal: Goal, factors: Factors, matrix: Matrix,
                 inputs_hash: str) -> dict:
    """Common plan KPIs (planned estimate), shared by optimizer and baselines for a fair comparison."""
    impact = planned_impact(trips, factors)
    collected = sum(r.load_kg for r in routes)
    return {
        **{k: impact[k] for k in ("distance_km", "fuel_l", "fuel_cost_jod", "variable_cost_jod", "fixed_cost_jod",
                                  "total_cost_jod", "cost_per_kg_jod", "transport_kgco2e", "avoided_landfill_kgco2e",
                                  "composting_total_kgco2e", "net_avoided_kgco2e", "net_kgco2e_per_tonne",
                                  "status", "missing", "assumptions")},
        "basis": "planned_estimate",
        "collected_kg": collected,
        "requests_served": sum(1 for r in routes for s in r.stops if s.kind == "pickup"),
        "vehicles_used": len(routes), "duration_min": sum(r.duration_min for r in routes),
        "target_kg": goal.target_kg, "max_kg": goal.max_kg,
        "excess_kg": max(collected - goal.target_kg, 0.0) if goal.target_kg else None,
        "shortfall_kg": max(goal.target_kg - collected, 0.0) if goal.target_kg else None,
        "validation": "valid",
        "provenance": {"matrix_provider": matrix.provenance.get("provider"),
                       "matrix_fetched_at": matrix.provenance.get("fetched_at"),
                       "matrix_coords_hash": matrix.provenance.get("coords_hash"),
                       "matrix_approximate": matrix.approximate, "factors_version": factors.version,
                       "inputs_hash": inputs_hash, "service_date": str(goal.service_date)},
    }
