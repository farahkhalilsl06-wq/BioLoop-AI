"""Offline Phase 7 tests: event rules, static baseline, recommendations, report periods (no DB, no LLM)."""
from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

import pytest

from bioloop.baselines import nearest_compatible_facility
from bioloop.data import load_dataset
from bioloop.events import EventError, apply_to_dataset, goal_after, plan_touched, validate_event
from bioloop.models import Goal, VehicleStatus
from bioloop.optimizer import optimize
from bioloop.osrm import load_cache, locations
from bioloop.recommendations import recommend
from bioloop.reports import comparison, last_complete_period, previous_period, to_csv
from bioloop.static_policy import static_response
from bioloop.validation import validate_plan
from bioloop.worker import build_prompt, compare, describe

DS = load_dataset()
M = load_cache(locations(DS))
DAY = date(2026, 12, 10)
AMMAN = ZoneInfo("Asia/Amman")


@pytest.fixture(scope="module")
def plan():
    return optimize(DS, M, Goal(service_date=DAY, target_kg=800), time_limit_s=0.5).plans[0]


# ---- events ---------------------------------------------------------------------------------------

@pytest.mark.parametrize("etype, payload", [
    ("vehicle_breakdown", {"vehicle_id": "V9"}), ("facility_capacity_drop", {"facility_id": "F1"}),
    ("facility_capacity_drop", {"facility_id": "F1", "new_capacity_kg": 900}),
    ("facility_capacity_drop", {"facility_id": "F1", "new_capacity_kg": -1}),
    ("goal_change", {}), ("goal_change", {"mode": "target"}), ("goal_change", {"target_kg": 0}),
    ("meteor_strike", {}),
])
def test_invalid_events_are_rejected_with_reasons(etype, payload):
    with pytest.raises(EventError):
        validate_event(etype, payload, DS)


def test_valid_events_are_normalized():
    assert validate_event("facility_capacity_drop", {"facility_id": "F1", "new_capacity_kg": "300"}, DS) == \
        {"facility_id": "F1", "new_capacity_kg": 300.0}
    assert validate_event("goal_change", {"mode": "target", "target_kg": 600, "junk": 1}, DS) == \
        {"mode": "target", "target_kg": 600.0}


def test_apply_to_dataset_and_touched(plan):
    ds = apply_to_dataset(DS, "vehicle_breakdown", {"vehicle_id": "V1"})
    assert next(v for v in ds.vehicles if v.id == "V1").status == VehicleStatus.broken
    assert next(v for v in DS.vehicles if v.id == "V1").status == VehicleStatus.available   # pure
    assert plan_touched(plan, "vehicle_breakdown", {"vehicle_id": plan.routes[0].vehicle_id})
    assert not plan_touched(plan, "goal_change", {"target_kg": 1.0, "plan_id": "other"})


def test_goal_is_preserved_unless_changed():
    m = {"mode": "max_recovery", "target_kg": 800, "max_kg": None}
    assert goal_after("vehicle_breakdown", {"vehicle_id": "V1"}, m) == {"mode": "max_recovery", "target_kg": 800,
                                                                        "max_kg": None}
    assert goal_after("goal_change", {"mode": "target", "target_kg": 600.0}, m)["target_kg"] == 600.0


def test_prompt_contains_only_database_facts(plan):
    old = {"plan_id": plan.id, "version": 1, "kg": 1000, "cost_jod": 18.8, "transport_kgco2e": 25.1, "trips": ["V1->F1 R01"]}
    text = build_prompt(7, "vehicle_breakdown", {"vehicle_id": "V1"},
                        {"old_plan": old, "status_before": "proposed", "goal_text": "collect 800 kg",
                         "goal": {"mode": "max_recovery", "target_kg": 800, "max_kg": None}},
                        {"affected_requests": ["R01"], "committed_review": []})
    assert "EVENT #7" in text and plan.id in text and "collect 800 kg" in text and "human operator" in text
    assert compare({"kg": 1000, "cost_jod": 18.8, "transport_kgco2e": 25, "net_avoided_kgco2e": 145},
                   {"kg": 400, "cost_jod": 9.0, "transport_kgco2e": 10, "net_avoided_kgco2e": 50})["kg"] == -600
    assert "broke down" in describe("vehicle_breakdown", {"vehicle_id": "V1"})


# ---- static baseline -------------------------------------------------------------------------------

def _ok(res, ds):
    assert res["valid"] and validate_plan(res["plan"], ds, M).ok
    return res["plan"]


def test_static_breakdown_moves_what_fits_to_the_other_vehicle(plan):
    broken = plan.routes[0].vehicle_id
    ds = apply_to_dataset(DS, "vehicle_breakdown", {"vehicle_id": broken})
    res = static_response("vehicle_breakdown", {"vehicle_id": broken}, plan, ds, M, Goal(service_date=DAY, target_kg=800))
    p = _ok(res, ds)
    assert all(r.vehicle_id != broken for r in p.routes) and res["actions"][0].startswith("removed trip")


def test_static_capacity_drop_respects_new_capacity(plan):
    f = plan.routes[0].facility_id
    ds = apply_to_dataset(DS, "facility_capacity_drop", {"facility_id": f, "new_capacity_kg": 150.0})
    res = static_response("facility_capacity_drop", {"facility_id": f, "new_capacity_kg": 150.0}, plan, ds, M,
                          Goal(service_date=DAY, target_kg=800))
    p = _ok(res, ds)
    assert sum(r.load_kg for r in p.routes if r.facility_id == f) <= 150.0


def test_static_goal_change_trims_in_target_mode(plan):
    goal = Goal(service_date=DAY, target_kg=500, mode="target")
    res = static_response("goal_change", {"target_kg": 500.0, "mode": "target"}, plan, DS, M, goal)
    p = _ok(res, DS)
    assert 500 <= p.metrics["collected_kg"] <= plan.metrics["collected_kg"]


def test_static_vehicle_available_adds_a_trip():
    ds_broken = apply_to_dataset(DS, "vehicle_breakdown", {"vehicle_id": "V2"})
    one = optimize(ds_broken, M, Goal(service_date=DAY), time_limit_s=0.5).plans[0]
    res = static_response("vehicle_available", {"vehicle_id": "V2"}, one, DS, M, Goal(service_date=DAY))
    p = _ok(res, DS)
    assert p.metrics["collected_kg"] > one.metrics["collected_kg"] and any(r.vehicle_id == "V2" for r in p.routes)


# ---- recommendations ---------------------------------------------------------------------------------

def test_recommendations_for_a_weaker_plan_are_valid_and_same_weight():
    base = nearest_compatible_facility(DS, M, Goal(service_date=DAY, target_kg=800, mode="target"))
    rec = recommend(base, DS, M, time_limit_s=0.5)
    assert rec["weight_kg"] == base.metrics["collected_kg"]
    for r in rec["recommendations"]:
        assert r["simulated"]["kg"] == rec["weight_kg"] and (r["cost_saving_jod"] > 0 or r["co2_saving_kg"] > 0)
        assert "human approval" in r["status"]
    assert rec["recommendations"] or rec["message"]           # never invented


# ---- periodic report boundaries (Asia/Amman) ------------------------------------------------------------

def test_weekly_and_monthly_periods_use_amman_local_time():
    assert last_complete_period("weekly", datetime(2026, 12, 14, 8, tzinfo=AMMAN)) == \
        ("2026-W50", date(2026, 12, 7), date(2026, 12, 13))
    # 21:30 UTC on Sunday is already Monday 00:30 in Amman -> the week Dec 7-13 is complete
    assert last_complete_period("weekly", datetime(2026, 12, 13, 21, 30, tzinfo=UTC))[0] == "2026-W50"
    assert last_complete_period("weekly", datetime(2026, 12, 13, 20, 30, tzinfo=UTC))[0] == "2026-W49"
    assert last_complete_period("monthly", datetime(2027, 1, 1, 9, tzinfo=AMMAN)) == \
        ("2026-12", date(2026, 12, 1), date(2026, 12, 31))
    assert previous_period("monthly", date(2026, 12, 1))[0] == "2026-11"
    assert previous_period("weekly", date(2026, 12, 7))[0] == "2026-W49"


def test_comparison_needs_prior_data_and_csv_export():
    assert comparison({"received_kg": 10, "trips": 1}, {"received_kg": 0, "trips": 0}) is None
    c = comparison({"received_kg": 300.0, "trips": 2}, {"received_kg": 200.0, "trips": 1})
    assert c["received_kg"] == {"previous": 200.0, "change": 100.0, "change_pct": 50.0}
    text = to_csv({"kind": "weekly", "warnings": ["x"], "received_kg": 1.5})
    assert text.splitlines()[0] == "metric,value" and "received_kg,1.5" in text
