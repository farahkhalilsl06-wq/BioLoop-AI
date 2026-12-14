import dataclasses
from datetime import date, time

import pytest

from bioloop.data import Dataset, load_dataset
from bioloop.models import CollectionRequest, Depot, Facility, Goal, Source, Vehicle, VehicleStatus
from bioloop.optimizer import optimize
from bioloop.osrm import Matrix, haversine_matrix, load_cache, locations
from bioloop.validation import validate_plan

DAY = date(2026, 12, 10)
DS = load_dataset()
M = load_cache(locations(DS))   # real OSRM matrix


def served(plan):
    return {s.node for r in plan.routes for s in r.stops if s.kind == "pickup"}


def assert_all_valid(res, ds, m, **kw):
    for p in res.plans:   # independent re-validation of every returned plan
        chk = validate_plan(p, ds, m, current_inputs_hash=p.inputs_hash, **kw)
        assert chk.ok, (p.alternative, chk.violations)
        assert p.metrics["validation"] == "valid"


# ---- small worlds with hand-computed optima (labeled test fixtures, not road data) ----

def world(km: dict, vehicles, facilities, requests, sources=("A", "B", "C")):
    ids = ("D", *sources, *[f.id for f in facilities])
    def d(a, b):
        return 0.0 if a == b else km.get((a, b), km.get((b, a), 50.0))
    dist = tuple(tuple(d(a, b) for b in ids) for a in ids)
    mins = tuple(tuple(v * 2 for v in row) for row in dist)   # 30 km/h
    m = Matrix(ids, dist, mins, {"provider": "test-fixture", "approximate": True,
                                 "label": "APPROXIMATE - NOT road-network distances"})
    ds = Dataset(depot=Depot(id="D", name="Synthetic test depot", lat=31.9, lon=35.9),
                 sources=[Source(id=s, name=f"Synthetic {s}", kind="market", area="test", lat=31.9, lon=35.9,
                                 open_from=time(6), open_to=time(20)) for s in sources],
                 facilities=facilities, vehicles=vehicles, requests=requests)
    return ds, m


def veh(id_, cap=1000, l100=10.0, fixed=0.0, var=0.0, start=time(7), end=time(15)):
    return Vehicle(id=id_, name=f"Synthetic {id_}", depot_id="D", capacity_kg=cap, fuel_l_per_100km=l100,
                   fixed_cost_jod_per_trip=fixed, variable_cost_jod_per_km=var, shift_start=start, shift_end=end)


def fac(id_="F", cap=10_000, types=("vegetable",), unload=0):
    return Facility(id=id_, name=f"Synthetic {id_}", lat=31.9, lon=35.9, capacity_kg_day=cap, accepted_types=types,
                    receive_from=time(7), receive_to=time(15), unload_min=unload)


def rq(id_, src, kg, ws=time(7), we=time(15), service=0, type_="vegetable"):
    return CollectionRequest(id=id_, source_id=src, service_date=DAY, waste_type=type_, weight_kg=kg, sorted=True,
                             contaminated=False, window_start=ws, window_end=we, service_min=service)


def run(ds, m, goal=None, **kw):
    res = optimize(ds, m, goal or Goal(service_date=DAY), allow_approximate=True, time_limit_s=0.3, **kw)
    assert_all_valid(res, ds, m, allow_approximate=True)
    return res


def test_weight_has_priority_over_cost():
    # cap 100: A(60, far) + C(40) = 100 kg beats the much cheaper B(50) + C(40) = 90 kg
    ds, m = world({("D", "A"): 20, ("A", "F"): 20, ("D", "B"): 1, ("D", "C"): 1, ("B", "C"): 1, ("B", "F"): 1,
                   ("C", "F"): 1, ("D", "F"): 1, ("A", "C"): 20, ("A", "B"): 20},
                  [veh("V", cap=100)], [fac()], [rq("rA", "A", 60), rq("rB", "B", 50), rq("rC", "C", 40)])
    res = run(ds, m)
    assert res.max_weight_kg == 100 and res.weight_optimality == "proven"
    assert all(served(p) == {"rA", "rC"} for p in res.plans)


def test_cost_and_emission_alternatives_differ_like_proposal():
    # proposal-like vehicles: cheap/dirty (16 L/100, fixed 3) vs clean/expensive (8 L/100, fixed 8)
    ds, m = world({("D", "A"): 10, ("A", "F"): 10, ("D", "F"): 10},
                  [veh("Vcheap", l100=16, fixed=3), veh("Vclean", l100=8, fixed=8)], [fac()], [rq("r1", "A", 100)])
    res = run(ds, m)
    plans = {p.alternative: p for p in res.plans}
    assert plans["max_recovery_min_cost"].routes[0].vehicle_id == "Vcheap"
    assert plans["max_recovery_min_emissions"].routes[0].vehicle_id == "Vclean"
    assert plans["max_recovery_min_cost"].metrics["total_cost_jod"] == pytest.approx(30 * 0.16 * 0.9 + 3)
    assert plans["max_recovery_min_emissions"].metrics["transport_kgco2e"] == pytest.approx(30 * 0.08 * 2.7)
    assert plans["max_recovery_min_emissions"].metrics["total_cost_jod"] > plans["max_recovery_min_cost"].metrics["total_cost_jod"]


def test_unused_vehicle_has_no_cost():
    ds, m = world({("D", "A"): 10, ("A", "F"): 10, ("D", "F"): 10},
                  [veh("V1", l100=10, fixed=3), veh("V2", l100=10, fixed=50)], [fac()], [rq("r1", "A", 100)])
    p = run(ds, m).plans[0]
    assert p.metrics["vehicles_used"] == 1 and p.metrics["fixed_cost_jod"] == 3
    assert p.metrics["distance_km"] == pytest.approx(30)   # includes F -> D return


def test_combined_facility_capacity_across_vehicles():
    ds, m = world({("D", "A"): 1, ("D", "B"): 1, ("A", "F"): 1, ("B", "F"): 1, ("D", "F"): 1, ("A", "B"): 1},
                  [veh("V1", cap=100), veh("V2", cap=100)], [fac(cap=120)],
                  [rq("r1", "A", 50), rq("r2", "A", 50), rq("r3", "B", 50), rq("r4", "B", 50)])
    res = run(ds, m)
    assert res.max_weight_kg == 100
    assert all(p.metrics["collected_kg"] == 100 for p in res.plans)


def test_booked_capacity_reduces_facility_room():
    ds, m = world({("D", "A"): 1, ("A", "F"): 1, ("D", "F"): 1}, [veh("V")], [fac(cap=100)],
                  [rq("r1", "A", 60), rq("r2", "A", 30)])
    assert run(ds, m, booked_kg_by_facility={"F": 50}).max_weight_kg == 30


def test_return_to_depot_limits_shift():
    km = {("D", "A"): 15, ("A", "F"): 1, ("D", "F"): 15, ("D", "B"): 2, ("B", "F"): 2, ("A", "B"): 15}
    reqs = [rq("rA", "A", 50, service=10), rq("rB", "B", 50, service=10)]
    short = run(*world(km, [veh("V", start=time(7), end=time(8))], [fac()], reqs))
    # rA: 30 + 10 + 2 + return 30 = 72 min > 60 min shift -> must stay unserved
    assert all(served(p) == {"rB"} for p in short.plans)
    longer = run(*world(km, [veh("V", start=time(7), end=time(8, 30))], [fac()], reqs))
    assert served(longer.plans[0]) == {"rA", "rB"}


def test_asymmetric_matrix_order():
    ids = ("D", "A", "B", "F")
    km = {("D", "A"): 1, ("A", "B"): 1, ("B", "F"): 1, ("F", "D"): 1, ("D", "B"): 1, ("B", "A"): 10,
          ("A", "F"): 10, ("A", "D"): 10, ("B", "D"): 10, ("D", "F"): 10, ("F", "A"): 10, ("F", "B"): 10}
    dist = tuple(tuple(0.0 if a == b else float(km[(a, b)]) for b in ids) for a in ids)
    m = Matrix(ids, dist, tuple(tuple(v * 2 for v in r) for r in dist), {"provider": "test-fixture", "approximate": True})
    ds, _ = world({}, [veh("V")], [fac()], [rq("rA", "A", 10), rq("rB", "B", 10)], sources=("A", "B"))
    p = run(ds, m).plans[0]
    assert [s.node for s in p.routes[0].stops] == ["D", "rA", "rB", "F", "D"]
    assert p.metrics["distance_km"] == pytest.approx(4)


def test_no_feasible_solution_reports_reasons():
    ds, m = world({("D", "A"): 15, ("A", "F"): 1, ("D", "F"): 1}, [veh("V")], [fac()],
                  [rq("r1", "A", 10, ws=time(7), we=time(7, 5))])   # 30 min away, window closes 07:05
    res = run(ds, m)
    assert res.status == "no_feasible_plan" and res.plans == ()


def test_no_eligible_requests():
    ds, m = world({("D", "A"): 1}, [veh("V")], [fac()], [rq("r1", "A", 10, type_="hazardous")])
    res = run(ds, m)
    assert res.status == "no_eligible_requests" and res.excluded[0].code == "hazardous_material"


def test_unreachable_location_excluded():
    ds, m = world({("D", "A"): 1, ("A", "F"): 1, ("D", "F"): 1}, [veh("V")], [fac()],
                  [rq("r1", "A", 10), rq("r2", "C", 10)])
    keep = [i for i, x in enumerate(m.ids) if x != "C"]
    sub = Matrix(tuple(m.ids[i] for i in keep), tuple(tuple(m.distance_km[i][j] for j in keep) for i in keep),
                 tuple(tuple(m.duration_min[i][j] for j in keep) for i in keep), m.provenance)
    res = run(ds, sub)
    assert {e.request_id: e.code for e in res.excluded}["r2"] == "location_not_in_matrix"
    assert served(res.plans[0]) == {"r1"}


# ---- real dataset + real cached OSRM matrix ----

def real(ds=DS, goal=None, time_limit_s=0.5, **kw):
    res = optimize(ds, M, goal or Goal(service_date=DAY, target_kg=800), time_limit_s=time_limit_s, **kw)
    assert_all_valid(res, ds, M, booked_kg_by_facility=kw.get("booked_kg_by_facility"),
                     active_booked_ids=kw.get("active_booked_ids", frozenset()))
    return res


@pytest.fixture(scope="module")
def standard():
    return real(time_limit_s=2.0)   # default demo setting


def test_standard_goal_default_mode_maximizes_recovery(standard):
    """Proposal priority: maximum eligible weight first, cost/emissions only among equal weight."""
    assert standard.status == "ok" and standard.max_weight_kg == 1000 and standard.weight_optimality == "proven"
    best = standard.plans[0]
    assert best.alternative == "max_recovery_min_cost" and best.metrics["mode"] == "max_recovery"
    assert all(p.metrics["collected_kg"] == 1000 and p.metrics["comparison_basis"] == "equal_weight"
               for p in standard.plans)
    assert best.metrics["excess_kg"] == pytest.approx(200) and best.metrics["shortfall_kg"] == 0
    assert best.metrics["provenance"]["matrix_provider"] == "OSRM" and not best.metrics["provenance"]["matrix_approximate"]
    codes = {e.request_id: e.code for e in standard.excluded}
    assert codes == {"R07": "missing_weight", "R12": "contaminated", "R15": "missing_sorting_info",
                     "R18": "unknown_waste_type", "R20": "window_outside_vehicle_hours"}


@pytest.fixture(scope="module")
def target_run():
    return real(goal=Goal(service_date=DAY, target_kg=800, mode="target"), time_limit_s=2.0)


def test_target_mode_fulfils_target_at_minimum_cost(target_run):
    first = target_run.plans[0]
    assert first.alternative == "target_min_cost" and first.metrics["mode"] == "target"
    assert first.metrics["collected_kg"] >= 800 and first.metrics["shortfall_kg"] == 0
    assert first.metrics["excess_kg"] == pytest.approx(first.metrics["collected_kg"] - 800)
    ref = next(p for p in target_run.plans if p.alternative == "max_recovery_reference")
    assert ref.metrics["collected_kg"] == target_run.max_weight_kg
    assert ref.metrics["comparison_basis"] == "different_weight"   # not an equal-weight comparison
    assert ref.metrics["total_cost_jod"] >= first.metrics["total_cost_jod"]


def test_target_mode_requires_target():
    with pytest.raises(ValueError):
        Goal(service_date=DAY, mode="target")


def test_insufficient_eligible_waste_reports_shortfall():
    res = real(goal=Goal(service_date=DAY, target_kg=2000))
    assert res.required_kg == res.max_weight_kg <= res.weight_upper_bound_kg == 1000
    for p in res.plans:   # every plan collects the most weight found and reports the gap
        assert p.metrics["collected_kg"] == res.max_weight_kg
        assert p.metrics["shortfall_kg"] == pytest.approx(2000 - p.metrics["collected_kg"])


def test_max_kg_is_never_exceeded():
    res = real(goal=Goal(service_date=DAY, target_kg=800, max_kg=820))
    assert res.max_weight_kg <= 820 and all(p.metrics["collected_kg"] <= 820 for p in res.plans)


def test_vehicle_breakdown():
    ds = dataclasses.replace(DS, vehicles=[DS.vehicles[0].model_copy(update={"status": VehicleStatus.broken}),
                                           DS.vehicles[1]])
    res = real(ds)
    assert res.max_weight_kg <= 400
    assert all(r.vehicle_id == "V2" for p in res.plans for r in p.routes)
    assert res.plans[0].metrics["shortfall_kg"] > 0


def test_facility_capacity_reduction():
    ds = dataclasses.replace(DS, facilities=[DS.facilities[0].model_copy(update={"capacity_kg_day": 100}),
                                             DS.facilities[1]])
    res = real(ds)
    for p in res.plans:
        assert sum(r.load_kg for r in p.routes if r.facility_id == "F1") <= 100


def test_existing_bookings_reduce_facility_capacity():
    res = real(booked_kg_by_facility={"F2": 450})
    for p in res.plans:
        assert sum(r.load_kg for r in p.routes if r.facility_id == "F2") <= 50


def test_incompatible_types_go_to_compatible_facility(standard):
    types = {r.id: r.waste_type for r in DS.requests}
    for p in standard.plans:
        for r in p.routes:
            accepted = next(f for f in DS.facilities if f.id == r.facility_id).accepted_types
            assert all(types[s.node] in accepted for s in r.stops if s.kind == "pickup")


def test_tight_window_unreachable_request_not_served():
    reqs = [r.model_copy(update={"window_start": time(7), "window_end": time(7, 5)}) if r.id == "R01" else r
            for r in DS.requests]   # D1 -> S1 takes 8.2 min: cannot start by 07:05
    res = real(dataclasses.replace(DS, requests=reqs))
    assert all("R01" not in served(p) for p in res.plans)


def test_duplicate_and_previously_booked_requests():
    dup = dataclasses.replace(DS, requests=[*DS.requests, DS.requests[0]])
    res = real(dup)
    assert {e.code for e in res.excluded if e.request_id == "R01"} == {"duplicate_request"}
    assert all("R01" not in served(p) for p in res.plans)
    res = real(active_booked_ids=frozenset({"R02", "R03"}))
    assert all(not ({"R02", "R03"} & served(p)) for p in res.plans)
    assert {e.code for e in res.excluded if e.request_id == "R02"} == {"already_booked"}


def test_approximate_matrix_refused_by_default():
    with pytest.raises(ValueError):
        optimize(DS, haversine_matrix(locations(DS)), Goal(service_date=DAY, target_kg=800))


def test_every_route_includes_return_and_one_trip_per_vehicle(standard):
    for p in standard.plans:
        assert len({r.vehicle_id for r in p.routes}) == len(p.routes)
        for r in p.routes:
            assert r.stops[0].node == r.stops[-1].node == "D1" and r.stops[-2].kind == "facility"
            assert r.stops[-1].arrival_min <= 15 * 60
