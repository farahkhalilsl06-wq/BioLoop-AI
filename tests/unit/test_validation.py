import dataclasses
from datetime import date, time

import pytest

from bioloop.data import dataset_hash, load_dataset
from bioloop.models import CollectionRequest, Plan, Route, Stop, VehicleStatus
from bioloop.osrm import haversine_matrix, load_cache, locations
from bioloop.validation import validate_plan, validate_requests

DS = load_dataset()
M = load_cache(locations(DS))          # committed real OSRM matrix
DAY = date(2026, 12, 10)
EXPECTED_ELIGIBLE = {"R01", "R02", "R03", "R04", "R05", "R06", "R08", "R09", "R10", "R11", "R13", "R14", "R16",
                     "R17", "R19"}


# ---- request validation ------------------------------------------------------

def codes(res, rid):
    return {i.code for i in res.issues_for(rid)}


def test_dataset_scenarios():
    res = validate_requests(DS.requests, DS.facilities, DS.vehicles, service_date=DAY)
    assert set(res.eligible) == EXPECTED_ELIGIBLE
    assert set(res.needs_info) == {"R07", "R15"}
    assert set(res.rejected) == {"R12", "R18", "R20"}
    assert codes(res, "R07") == {"missing_weight"}
    assert codes(res, "R15") == {"missing_sorting_info"}
    assert codes(res, "R12") == {"contaminated"}
    assert codes(res, "R18") == {"unknown_waste_type"}
    assert codes(res, "R20") == {"window_outside_vehicle_hours"}


def req(**kw):
    base = dict(id="X1", source_id="S1", service_date=DAY, waste_type="vegetable", weight_kg=50, sorted=True,
                contaminated=False, window_start=time(9), window_end=time(11), service_min=10)
    return CollectionRequest(**{**base, **kw})


@pytest.mark.parametrize("kw, code, decision", [
    (dict(weight_kg=0), "invalid_weight", "rejected"),
    (dict(weight_kg=-5), "invalid_weight", "rejected"),
    (dict(waste_type="hazardous"), "hazardous_material", "rejected"),
    (dict(sorted=False), "unsorted", "rejected"),
    (dict(contaminated=None), "missing_contamination_info", "needs_info"),
    (dict(window_start=time(11), window_end=time(9)), "invalid_time_window", "rejected"),
    (dict(status="booked"), "already_booked", "rejected"),
    (dict(status="rejected"), "previously_rejected", "rejected"),
    (dict(service_date=date(2026, 12, 11)), "wrong_service_date", "rejected"),
    (dict(window_start=time(14, 30), window_end=time(14, 50), waste_type="food_prep"),
     "window_after_facility_hours", "rejected"),
])
def test_request_rules(kw, code, decision):
    res = validate_requests([req(**kw)], DS.facilities, DS.vehicles, service_date=DAY)
    assert code in codes(res, "X1")
    assert "X1" in getattr(res, decision)


def test_unsupported_type_when_no_facility_accepts_it():
    only_f2 = [f for f in DS.facilities if f.id == "F2"]   # F2 does not accept green waste
    res = validate_requests([req(waste_type="green")], only_f2, DS.vehicles)
    assert codes(res, "X1") == {"unsupported_waste_type"}


def test_duplicate_and_active_booking():
    res = validate_requests([req(), req()], DS.facilities, DS.vehicles)
    assert "duplicate_request" in codes(res, "X1")
    res = validate_requests([req()], DS.facilities, DS.vehicles, active_booked_ids=frozenset({"X1"}))
    assert codes(res, "X1") == {"already_booked"}


def test_broken_vehicles_do_not_count_for_hours():
    broken = [v.model_copy(update={"status": VehicleStatus.broken}) for v in DS.vehicles]
    assert "window_outside_vehicle_hours" in codes(validate_requests([req()], DS.facilities, broken), "X1")


def test_missing_data_is_not_corrected():
    r = next(x for x in DS.requests if x.id == "R07")
    validate_requests([r], DS.facilities, DS.vehicles)
    assert r.weight_kg is None


# ---- plan validation -----------------------------------------------------------

def route(vehicle_id, facility_id, rids, ds=DS, m=M, distance=None, load=None):
    reqs = {r.id: r for r in ds.requests}
    nodes = [ds.depot.id, *[reqs[r].source_id for r in rids], facility_id, ds.depot.id]
    km = sum(m.km(a, b) for a, b in zip(nodes, nodes[1:]))
    stops = (Stop(node=ds.depot.id, kind="depot", arrival_min=0, load_kg=0),
             *[Stop(node=r, kind="pickup", arrival_min=0, load_kg=0) for r in rids],
             Stop(node=facility_id, kind="facility", arrival_min=0, load_kg=0),
             Stop(node=ds.depot.id, kind="depot", arrival_min=0, load_kg=0))
    return Route(vehicle_id=vehicle_id, facility_id=facility_id, stops=stops,
                 distance_km=km if distance is None else distance, duration_min=0,
                 load_kg=sum(reqs[r].weight_kg or 0 for r in rids) if load is None else load)


def plan(*routes, inputs_hash=None):
    return Plan(id="p1", goal_id="g1", version=1, alternative="A", routes=routes,
                inputs_hash=inputs_hash or dataset_hash(DS), plan_hash="h")


def check(p, ds=DS, m=M, **kw):
    res = validate_plan(p, ds, m, current_inputs_hash=dataset_hash(ds), **kw)
    return res, {v.code for v in res.violations}


VALID = plan(route("V1", "F1", ["R01", "R02", "R03", "R04"]),       # 420 kg veg/fruit/green -> F1
             route("V2", "F2", ["R09", "R13", "R10"]))              # 180 kg incl. food_prep -> F2


def test_valid_plan_passes_with_real_road_matrix():
    assert M is not None and not M.approximate
    res, c = check(VALID)
    assert res.ok, res.violations
    r1 = res.routes[0]
    assert r1["load_kg"] == 420 and r1["return_min"] <= 15 * 60


def test_return_leg_is_counted():
    p = VALID.routes[0]
    without_return = p.distance_km - M.km("F1", "D1")
    _, c = check(plan(route("V1", "F1", ["R01", "R02", "R03", "R04"], distance=without_return)))
    assert c == {"distance_mismatch"}


@pytest.mark.parametrize("p, expected", [
    (plan(route("V2", "F1", ["R01", "R02", "R03", "R04"])), "vehicle_capacity_exceeded"),   # 420 > 400
    (plan(route("V1", "F1", ["R13"])), "facility_type_incompatible"),                       # food_prep -> F1
    (plan(route("V1", "F1", ["R16", "R17"])), "time_window_violation"),                     # R17 ends 10:30
    (plan(route("V1", "F1", ["R01"]), route("V2", "F1", ["R01"])), "duplicate_request"),
    (plan(route("V1", "F1", ["R01"]), route("V1", "F1", ["R02"])), "multiple_trips_same_vehicle"),
    (plan(route("V1", "F2", ["R12"])), "ineligible_request"),                               # contaminated
    (plan(route("V1", "F1", ["R07"])), "ineligible_request"),                               # missing weight
    (plan(route("V1", "F1", ["R01"], load=999)), "load_mismatch"),
    (plan(route("V1", "F1", ["R01"]), inputs_hash="old"), "stale_plan"),
])
def test_plan_violations(p, expected):
    res, c = check(p)
    assert not res.ok and expected in c


def test_unknown_references():
    bad = route("V1", "F1", ["R01"]).model_copy(update={"vehicle_id": "V9"})
    assert "unknown_vehicle" in check(plan(bad))[1]
    stops = list(route("V1", "F1", ["R01"]).stops)
    stops[1] = stops[1].model_copy(update={"node": "R99"})
    assert "unknown_request" in check(plan(route("V1", "F1", ["R01"]).model_copy(update={"stops": tuple(stops)})))[1]


def test_missing_return_to_depot_is_invalid_structure():
    r = route("V1", "F1", ["R01"])
    assert "invalid_route_structure" in check(plan(r.model_copy(update={"stops": r.stops[:-1]})))[1]


def test_facility_capacity_includes_existing_bookings():
    _, c = check(VALID, booked_kg_by_facility={"F1": 300})   # 420 + 300 > 600
    assert c == {"facility_capacity_exceeded"}


def test_broken_vehicle_and_short_shift():
    ds = dataclasses.replace(DS, vehicles=[
        DS.vehicles[0].model_copy(update={"status": VehicleStatus.broken}),
        DS.vehicles[1].model_copy(update={"shift_end": time(9, 0)})])
    _, c = check(VALID, ds=ds)
    assert {"vehicle_unavailable", "shift_exceeded"} <= c


def test_facility_receiving_hours():
    ds = dataclasses.replace(DS, facilities=[DS.facilities[0].model_copy(update={"receive_to": time(8, 30)}),
                                             DS.facilities[1]])
    _, c = check(plan(route("V1", "F1", ["R01", "R02", "R03", "R04"])), ds=ds)
    assert "facility_hours_violation" in c


def test_approximate_matrix_rejected_unless_explicitly_allowed():
    approx = haversine_matrix(locations(DS))
    p = plan(route("V1", "F1", ["R01"], m=approx))
    assert "approximate_distances" in check(p, m=approx)[1]
    assert check(p, m=approx, allow_approximate=True)[0].ok
