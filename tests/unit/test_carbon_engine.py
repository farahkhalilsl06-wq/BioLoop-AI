import dataclasses
from datetime import time

import pytest

from bioloop.carbon_engine import (MissingFactor, TripInput, fuel_liters, impact, load_factors, net_co2e,
                                   per_short_ton_to_kg_co2e, planned_impact, received_impact, received_kg,
                                   transport_emissions, trip_cost)
from bioloop.models import Vehicle

F = load_factors()
PROPOSAL_PRICE = 0.70  # proposal §6 example assumption


def vehicle(l100, fixed, var=0.0, cap=1000):
    return Vehicle(id="V", name="Synthetic test vehicle", depot_id="D1", capacity_kg=cap, fuel_l_per_100km=l100,
                   fixed_cost_jod_per_trip=fixed, variable_cost_jod_per_km=var,
                   shift_start=time(7), shift_end=time(15))


def with_values(**changes):
    return dataclasses.replace(F, values={**F.values, **changes})


# ---- golden tests: proposal §6 examples ------------------------------------

def test_plan_a_golden():
    c = trip_cost(60, vehicle(16, fixed=3), PROPOSAL_PRICE)
    assert c["fuel_l"] == pytest.approx(9.6)
    assert c["total_cost_jod"] == pytest.approx(9.72)
    assert transport_emissions(c["fuel_l"], F)["co2_kg"] == pytest.approx(25.92)


def test_plan_b_golden():
    c = trip_cost(75, vehicle(8, fixed=8), PROPOSAL_PRICE)
    assert c["fuel_l"] == pytest.approx(6.0)
    assert c["total_cost_jod"] == pytest.approx(12.20)
    assert transport_emissions(c["fuel_l"], F)["co2_kg"] == pytest.approx(16.20)


def test_plan_b_emits_37_5_percent_less_for_2_48_jod_more():
    a = trip_cost(60, vehicle(16, 3), PROPOSAL_PRICE)
    b = trip_cost(75, vehicle(8, 8), PROPOSAL_PRICE)
    ea, eb = (transport_emissions(x["fuel_l"], F)["co2_kg"] for x in (a, b))
    assert (ea - eb) / ea == pytest.approx(0.375)
    assert b["total_cost_jod"] - a["total_cost_jod"] == pytest.approx(2.48)


def test_net_avoided_800kg_golden():
    n = net_co2e(800, transport_kgco2e=17, f=F)   # proposal: assumed transport 17 kg
    assert n["avoided_landfill_kgco2e"] == pytest.approx(211.6, abs=0.05)
    assert n["composting_fugitive_kgco2e"] == pytest.approx(70.5, abs=0.05)
    assert n["processing_energy_kgco2e"] == pytest.approx(5.0)
    assert n["net_avoided_kgco2e"] == pytest.approx(119.1, abs=0.05)


def test_short_ton_conversion():
    assert per_short_ton_to_kg_co2e(907.185, 1.0, 907.185) == pytest.approx(1000.0)


# ---- cost structure ---------------------------------------------------------

def test_fixed_cost_once_per_trip_variable_per_km():
    v = vehicle(10, fixed=5, var=0.1)
    c10, c20 = trip_cost(10, v, 1.0), trip_cost(20, v, 1.0)
    assert c10["fixed_cost_jod"] == c20["fixed_cost_jod"] == 5
    assert c20["variable_cost_jod"] == pytest.approx(2 * c10["variable_cost_jod"])
    assert trip_cost(0, v, 1.0)["total_cost_jod"] == 0  # unused vehicle has no trip cost


def test_plan_totals_sum_trips_once():
    trips = [TripInput(vehicle(16, 3), 30, 400), TripInput(vehicle(8, 8), 40, 400)]
    r = planned_impact(trips, F, PROPOSAL_PRICE)
    assert r["fixed_cost_jod"] == 11 and r["distance_km"] == 70
    assert r["fuel_l"] == pytest.approx(fuel_liters(30, 16) + fuel_liters(40, 8))
    assert r["cost_per_kg_jod"] == pytest.approx(r["total_cost_jod"] / 800)
    assert r["net_kgco2e_per_tonne"] == pytest.approx(r["net_avoided_kgco2e"] / 0.8)


# ---- safety: negative net, missing factors, received vs planned --------------

def test_negative_net_preserved():
    r = planned_impact([TripInput(vehicle(30, 0), 200, 20)], F, 1.0)
    assert r["net_avoided_kgco2e"] < 0 and r["status"] == "complete"


def test_missing_emission_factor_suspends_net_not_cost():
    r = planned_impact([TripInput(vehicle(16, 3), 60, 800)], with_values(landfill_mtco2e_per_short_ton=None),
                       PROPOSAL_PRICE)
    assert r["net_avoided_kgco2e"] is None and r["status"] == "suspended_missing_factors"
    assert "landfill_mtco2e_per_short_ton" in r["missing"]
    assert r["total_cost_jod"] == pytest.approx(9.72)


def test_missing_fuel_price_suspends_cost():
    r = planned_impact([TripInput(vehicle(16, 3), 60, 800)], with_values(diesel_price_jod_per_l=None))
    assert r["total_cost_jod"] is None and "diesel_price_jod_per_l" in r["missing"]
    assert r["net_avoided_kgco2e"] is not None


def test_factor_get_raises_on_missing():
    with pytest.raises(MissingFactor):
        with_values(diesel_co2_kg_per_l=None).get("diesel_co2_kg_per_l")


def test_optional_gases_only_when_documented():
    assert transport_emissions(10, F)["gases_included"] == ["CO2"]
    te = transport_emissions(10, with_values(diesel_ch4_kgco2e_per_l=0.01, diesel_n2o_kgco2e_per_l=0.02))
    assert te["gases_included"] == ["CO2", "CH4", "N2O"]
    assert te["total_kgco2e"] == pytest.approx(27.3)


def test_received_counts_only_received_bookings():
    bookings = [{"status": "received", "received_kg": 100}, {"status": "booked", "received_kg": None},
                {"status": "cancelled", "received_kg": 50}, {"status": "received", "received_kg": None},
                {"status": "received", "received_kg": 30.5}]
    assert received_kg(bookings) == pytest.approx(130.5)


def test_planned_and_received_bases_are_separate():
    trips = [TripInput(vehicle(16, 3), 60, 800)]
    planned = planned_impact(trips, F, PROPOSAL_PRICE)
    received = received_impact(trips, [{"status": "received", "received_kg": 500},
                                       {"status": "booked", "received_kg": None}], F, PROPOSAL_PRICE)
    assert planned["basis"] == "planned_estimate" and planned["composted_kg"] == 800
    assert received["basis"] == "received_actual" and received["composted_kg"] == 500
    assert received["transport_kgco2e"] == planned["transport_kgco2e"]  # trips still driven
    assert received["net_avoided_kgco2e"] < planned["net_avoided_kgco2e"]
    with pytest.raises(ValueError):
        impact(trips, 1, F, "booked")


def test_zero_received_gives_no_intensity_division():
    r = received_impact([TripInput(vehicle(16, 3), 60, 800)], [], F, PROPOSAL_PRICE)
    assert r["composted_kg"] == 0 and r["cost_per_kg_jod"] is None and r["net_kgco2e_per_tonne"] is None
    assert r["net_avoided_kgco2e"] < 0  # transport happened, nothing recovered


def test_factor_file_documents_assumptions_and_version():
    assert F.version and F.values["kg_per_short_ton"] == 907.185
    joined = " ".join(F.assumptions)
    assert "composting_energy_kgco2e_per_kg" in joined and "diesel_price_jod_per_l" not in joined  # diesel verified


def test_compost_estimate_is_reference_and_never_invents_zero():
    import dataclasses
    from bioloop.reports import COMPOST_NOTE, compost_estimate
    assert F.values["compost_yield_kg_per_kg"] == 0.19
    assert compost_estimate(1000.0, F) == pytest.approx(190.0) and compost_estimate(0.0, F) == 0.0
    assert compost_estimate(None, F) is None                                  # missing weight stays missing
    no_factor = dataclasses.replace(F, values={k: v for k, v in F.values.items() if k != "compost_yield_kg_per_kg"})
    assert compost_estimate(1000.0, no_factor) is None                        # missing factor stays missing
    assert "REFERENCE ESTIMATE" in COMPOST_NOTE and "not actual production" in COMPOST_NOTE
    assert {"transport", "landfill_avoided", "composting"} <= F.boundaries.keys()
