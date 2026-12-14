import dataclasses
from datetime import date

import pytest

from bioloop.baselines import nearest_compatible_facility, plain_ortools
from bioloop.data import load_dataset
from bioloop.models import Goal, VehicleStatus
from bioloop.osrm import load_cache, locations
from bioloop.validation import validate_plan

DAY = date(2026, 12, 10)
DS = load_dataset()
M = load_cache(locations(DS))
GOAL = Goal(service_date=DAY, target_kg=800, mode="target")


@pytest.fixture(scope="module")
def base():
    return nearest_compatible_facility(DS, M, GOAL)


def test_baseline_is_a_valid_plan(base):
    assert validate_plan(base, DS, M, current_inputs_hash=base.inputs_hash).ok


def test_baseline_meets_or_reports_target(base):
    m = base.metrics
    assert m["collected_kg"] >= 800 or m["shortfall_kg"] > 0
    assert m["provenance"]["matrix_provider"] == "OSRM"


def test_baseline_uses_nearest_compatible_facility(base):
    reqs = {r.id: r for r in DS.requests}
    for route in base.routes:
        for s in route.stops:
            if s.kind == "pickup":
                r = reqs[s.node]
                compatible = [f for f in DS.facilities if r.waste_type in f.accepted_types]
                nearest = min(compatible, key=lambda f: (M.km(r.source_id, f.id), f.id))
                assert route.facility_id == nearest.id


def test_baseline_with_breakdown_is_still_valid():
    ds = dataclasses.replace(DS, vehicles=[DS.vehicles[0].model_copy(update={"status": VehicleStatus.broken}),
                                           DS.vehicles[1]])
    p = nearest_compatible_facility(ds, M, GOAL)
    assert all(r.vehicle_id == "V2" for r in p.routes)
    assert validate_plan(p, ds, M, current_inputs_hash=p.inputs_hash).ok


def test_plain_ortools_returns_cheapest_plan():
    p = plain_ortools(DS, M, GOAL, time_limit_s=0.5)
    assert p.alternative == "target_min_cost" and p.metrics["collected_kg"] >= 800


def test_baseline_max_recovery_mode_collects_beyond_target():
    p = nearest_compatible_facility(DS, M, Goal(service_date=DAY, target_kg=800))
    assert p.metrics["collected_kg"] > 800 and validate_plan(p, DS, M, current_inputs_hash=p.inputs_hash).ok
