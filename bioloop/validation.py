"""Deterministic request and plan validation. Nothing is corrected silently: every problem is
returned as a ValidationIssue with an explicit code and reason.

Plan time model (minutes after midnight), per trip:
  leave depot at shift start -> for each pickup: travel, wait for window/opening, service
  -> travel to the facility, wait for receiving hours, unload -> travel back to depot <= shift end.
Distance = every leg including the return to depot, recomputed from the matrix.
"""
from collections import Counter
from dataclasses import dataclass
from datetime import date, time

from bioloop.data import Dataset
from bioloop.models import (CollectionRequest, Facility, Plan, RequestStatus, ValidationIssue,
                            Vehicle, VehicleStatus, WasteType)
from bioloop.osrm import Matrix

DISTANCE_TOLERANCE_KM = 0.05


def to_min(t: time) -> int:
    return t.hour * 60 + t.minute


@dataclass(frozen=True)
class RequestValidation:
    eligible: tuple[str, ...]
    needs_info: tuple[str, ...]
    rejected: tuple[str, ...]
    issues: tuple[ValidationIssue, ...]

    def issues_for(self, request_id: str) -> list[ValidationIssue]:
        return [i for i in self.issues if i.request_id == request_id]


@dataclass(frozen=True)
class PlanValidation:
    ok: bool
    violations: tuple[ValidationIssue, ...]
    routes: tuple[dict, ...]   # independently recomputed distance / time / load per trip


def validate_requests(requests: list[CollectionRequest], facilities: list[Facility], vehicles: list[Vehicle],
                      active_booked_ids: frozenset[str] = frozenset(),
                      service_date: date | None = None) -> RequestValidation:
    accepted = {t for f in facilities for t in f.accepted_types}
    shifts = [(to_min(v.shift_start), to_min(v.shift_end)) for v in vehicles if v.status == VehicleStatus.available]
    seen: Counter = Counter(r.id for r in requests)
    issues: list[ValidationIssue] = []

    for r in requests:
        def add(code: str, msg: str, severity: str = "reject") -> None:
            issues.append(ValidationIssue(code=code, message=msg, severity=severity, request_id=r.id))

        if seen[r.id] > 1:
            add("duplicate_request", f"request id {r.id} appears {seen[r.id]} times")
        if r.status in (RequestStatus.booked, RequestStatus.received) or r.id in active_booked_ids:
            add("already_booked", "request already has an active booking")
        if r.status == RequestStatus.rejected:
            add("previously_rejected", "request was rejected earlier")
        if service_date and r.service_date != service_date:
            add("wrong_service_date", f"request is for {r.service_date}, plan is for {service_date}")

        if r.waste_type == WasteType.hazardous:
            add("hazardous_material", "hazardous material is never accepted")
        elif r.waste_type == WasteType.unknown:
            add("unknown_waste_type", "material type unknown; cannot verify eligibility")
        elif r.waste_type not in accepted:
            add("unsupported_waste_type", f"no facility accepts {r.waste_type}")

        if r.weight_kg is None:
            add("missing_weight", "weight not provided; ask the source", "needs_info")
        elif r.weight_kg <= 0:
            add("invalid_weight", f"weight must be positive, got {r.weight_kg}")

        if r.sorted is None:
            add("missing_sorting_info", "sorting status not provided; ask the source", "needs_info")
        elif r.sorted is False:
            add("unsorted", "waste is not sorted at source")
        if r.contaminated is None:
            add("missing_contamination_info", "contamination status not provided", "needs_info")
        elif r.contaminated:
            add("contaminated", "waste reported as contaminated")

        ws, we = to_min(r.window_start), to_min(r.window_end)
        if ws >= we:
            add("invalid_time_window", f"window start {r.window_start} is not before end {r.window_end}")
        elif not any(ws < se and we > ss for ss, se in shifts):
            add("window_outside_vehicle_hours", "collection window does not overlap any available vehicle shift")
        else:
            latest_receiving = max((to_min(f.receive_to) for f in facilities if r.waste_type in f.accepted_types),
                                   default=None)
            if latest_receiving is not None and ws >= latest_receiving:
                add("window_after_facility_hours", "collection starts after every compatible facility closes")

    by_id: dict[str, set[str]] = {}
    for i in issues:
        by_id.setdefault(i.request_id, set()).add(i.severity)
    unique_ids = list(dict.fromkeys(r.id for r in requests))
    rejected = tuple(i for i in unique_ids if "reject" in by_id.get(i, ()))
    needs_info = tuple(i for i in unique_ids if by_id.get(i) == {"needs_info"})
    eligible = tuple(i for i in unique_ids if i not in by_id)
    return RequestValidation(eligible, needs_info, rejected, tuple(issues))


def validate_plan(plan: Plan, ds: Dataset, matrix: Matrix, *,
                  booked_kg_by_facility: dict[str, float] | None = None,
                  active_booked_ids: frozenset[str] = frozenset(),
                  current_inputs_hash: str | None = None,
                  allow_approximate: bool = False) -> PlanValidation:
    """Independent check of a plan against current operational data. Never trusts the plan's own
    timings, distances or loads; recomputes them."""
    v: list[ValidationIssue] = []

    def add(code: str, msg: str, **ids) -> None:
        v.append(ValidationIssue(code=code, message=msg, **ids))

    if current_inputs_hash is not None and plan.inputs_hash != current_inputs_hash:
        add("stale_plan", "operational data changed since this plan was computed")
    if matrix.approximate and not allow_approximate:
        add("approximate_distances", "plan must be validated on real road-network distances")

    vehicles = {x.id: x for x in ds.vehicles}
    facilities = {x.id: x for x in ds.facilities}
    requests = {x.id: x for x in ds.requests}
    sources = {x.id: x for x in ds.sources}
    req_check = validate_requests(ds.requests, ds.facilities, ds.vehicles, active_booked_ids, plan_date(plan, ds))

    vehicle_count = Counter(r.vehicle_id for r in plan.routes)
    for vid, n in vehicle_count.items():
        if n > 1:
            add("multiple_trips_same_vehicle", f"{n} trips for one vehicle (MVP allows one per day)", vehicle_id=vid)
    pickup_count = Counter(s.node for r in plan.routes for s in r.stops if s.kind == "pickup")
    for rid, n in pickup_count.items():
        if n > 1:
            add("duplicate_request", f"request appears in {n} stops", request_id=rid)

    facility_load: Counter = Counter()
    recomputed = []
    for route in plan.routes:
        veh, fac = vehicles.get(route.vehicle_id), facilities.get(route.facility_id)
        if veh is None:
            add("unknown_vehicle", "vehicle not found", vehicle_id=route.vehicle_id)
        elif veh.status != VehicleStatus.available:
            add("vehicle_unavailable", f"vehicle status is {veh.status}", vehicle_id=veh.id)
        if fac is None:
            add("unknown_facility", "facility not found", facility_id=route.facility_id)

        kinds = [s.kind for s in route.stops]
        if (len(kinds) < 4 or kinds[0] != "depot" or kinds[-1] != "depot" or kinds[-2] != "facility"
                or set(kinds[1:-2]) != {"pickup"} or route.stops[0].node != ds.depot.id
                or route.stops[-1].node != ds.depot.id or route.stops[-2].node != route.facility_id):
            add("invalid_route_structure",
                "trip must be depot -> pickup(s) -> its facility -> depot", vehicle_id=route.vehicle_id)
            continue
        if veh is None or fac is None:
            continue

        pickups = [s.node for s in route.stops[1:-2]]
        unknown = [p for p in pickups if p not in requests]
        for p in unknown:
            add("unknown_request", "request not found", request_id=p)
        if unknown:
            continue

        load = 0.0
        for p in pickups:
            r = requests[p]
            for issue in req_check.issues_for(p):
                add("ineligible_request", f"{issue.code}: {issue.message}", request_id=p)
            if r.waste_type not in fac.accepted_types:
                add("facility_type_incompatible", f"{fac.id} does not accept {r.waste_type}",
                    request_id=p, facility_id=fac.id)
            load += r.weight_kg or 0.0
        if load > veh.capacity_kg:
            add("vehicle_capacity_exceeded", f"load {load:.1f} kg > capacity {veh.capacity_kg:.1f} kg",
                vehicle_id=veh.id)
        if abs(load - route.load_kg) > 0.01:
            add("load_mismatch", f"route states {route.load_kg} kg, requests sum to {load} kg", vehicle_id=veh.id)
        facility_load[fac.id] += load

        # --- independent time and distance simulation over all legs ---
        t, km, here = to_min(veh.shift_start), 0.0, ds.depot.id
        for p in pickups:
            r = requests[p]
            loc = r.source_id
            t += matrix.minutes(here, loc)
            km += matrix.km(here, loc)
            here = loc
            if t > to_min(r.window_end):
                add("time_window_violation", f"arrival {t:.0f} min after window end {r.window_end}", request_id=p)
            t = max(t, to_min(r.window_start))
            src = sources[loc]
            if not (to_min(src.open_from) <= t <= to_min(src.open_to)):
                add("source_closed", f"source {loc} closed at service time", request_id=p)
            t += r.service_min
        t += matrix.minutes(here, fac.id)
        km += matrix.km(here, fac.id)
        if t > to_min(fac.receive_to):
            add("facility_hours_violation", f"arrival at {fac.id} after receiving hours", facility_id=fac.id,
                vehicle_id=veh.id)
        t = max(t, to_min(fac.receive_from)) + fac.unload_min
        t += matrix.minutes(fac.id, ds.depot.id)
        km += matrix.km(fac.id, ds.depot.id)   # return to depot is always included
        if t > to_min(veh.shift_end):
            add("shift_exceeded", f"returns to depot at {t:.0f} min, shift ends {veh.shift_end}", vehicle_id=veh.id)
        if abs(km - route.distance_km) > DISTANCE_TOLERANCE_KM:
            add("distance_mismatch", f"route states {route.distance_km} km, recomputed {km:.3f} km",
                vehicle_id=veh.id)
        recomputed.append({"vehicle_id": veh.id, "facility_id": fac.id, "distance_km": round(km, 3),
                           "return_min": round(t, 1), "duration_min": round(t - to_min(veh.shift_start), 1),
                           "load_kg": load})

    booked = booked_kg_by_facility or {}
    for fid, kg in facility_load.items():
        cap = facilities[fid].capacity_kg_day
        if kg + booked.get(fid, 0.0) > cap:
            add("facility_capacity_exceeded",
                f"{kg:.1f} kg planned + {booked.get(fid, 0.0):.1f} kg booked > {cap:.1f} kg", facility_id=fid)

    return PlanValidation(ok=not v, violations=tuple(v), routes=tuple(recomputed))


def plan_date(plan: Plan, ds: Dataset) -> date | None:
    """Service date of the requests in the plan (all must match; mismatches are flagged per request)."""
    reqs = {r.id: r for r in ds.requests}
    dates = [reqs[s.node].service_date for r in plan.routes for s in r.stops if s.kind == "pickup" and s.node in reqs]
    return Counter(dates).most_common(1)[0][0] if dates else None
