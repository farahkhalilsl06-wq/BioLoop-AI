"""Deterministic cost and carbon calculations (proposal §6 methodology).

fuel_L      = km x L/100km / 100
cost        = fuel_L x price + variable_JOD/km x km + fixed_JOD (once per used trip)
transport   = fuel_L x CO2 factor (+ CH4/N2O only if documented factors exist)
avoided     = composted kg x landfill factor        (WARM, per US short ton -> converted)
composting  = composted kg x fugitive factor + composted kg x processing-energy factor
net         = avoided - transport - composting      (may be negative; never clipped)

Distances passed in must already include every leg of a trip: depot -> pickups -> facility -> depot.
Transport is counted once per trip; landfill/composting once per kg. Missing factors are never
invented: the affected result is None and the factor is listed in `missing`.
"""
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Literal

from bioloop.config import DATA_DIR
from bioloop.models import Vehicle

FACTORS_PATH = DATA_DIR / "emission_factors.json"
Basis = Literal["planned_estimate", "received_actual"]

REQUIRED_FOR_NET = ("diesel_co2_kg_per_l", "landfill_mtco2e_per_short_ton",
                    "composting_fugitive_mtco2e_per_short_ton", "composting_energy_kgco2e_per_kg",
                    "kg_per_short_ton")
OPTIONAL_GASES = ("diesel_ch4_kgco2e_per_l", "diesel_n2o_kgco2e_per_l")


class MissingFactor(KeyError):
    pass


@dataclass(frozen=True)
class Factors:
    values: dict[str, float | None]
    version: str
    assumptions: tuple[str, ...] = ()
    boundaries: dict = field(default_factory=dict)

    def get(self, name: str) -> float:
        v = self.values.get(name)
        if v is None:
            raise MissingFactor(name)
        return v


def load_factors(path: Path = FACTORS_PATH) -> Factors:
    raw = json.loads(path.read_text(encoding="utf-8"))
    entries = {**raw.get("factors", {}), **raw.get("economics", {})}
    values = {k: e.get("value") for k, e in entries.items()}
    values["kg_per_short_ton"] = raw.get("units", {}).get("kg_per_short_ton")
    assumptions = tuple(f"{k}: {e.get('source', '')}" for k, e in entries.items()
                        if e.get("status", "").startswith("assumption"))
    return Factors(values, raw["version"], assumptions, raw.get("boundaries", {}))


# ---- primitive calculations -------------------------------------------------

def fuel_liters(distance_km: float, l_per_100km: float) -> float:
    return distance_km * l_per_100km / 100.0


def per_short_ton_to_kg_co2e(weight_kg: float, mt_co2e_per_short_ton: float, kg_per_short_ton: float) -> float:
    """metric t CO2e per US short ton -> kg CO2e for weight_kg."""
    return weight_kg / kg_per_short_ton * mt_co2e_per_short_ton * 1000.0


def trip_cost(distance_km: float, vehicle: Vehicle, fuel_price_jod_per_l: float) -> dict:
    fuel = fuel_liters(distance_km, vehicle.fuel_l_per_100km)
    fuel_cost = fuel * fuel_price_jod_per_l
    variable = vehicle.variable_cost_jod_per_km * distance_km
    fixed = vehicle.fixed_cost_jod_per_trip if distance_km > 0 else 0.0  # unused vehicle: no trip
    return {"fuel_l": fuel, "fuel_cost_jod": fuel_cost, "variable_cost_jod": variable,
            "fixed_cost_jod": fixed, "total_cost_jod": fuel_cost + variable + fixed}


def transport_emissions(fuel_l: float, f: Factors) -> dict:
    co2 = fuel_l * f.get("diesel_co2_kg_per_l")
    extra = {g: fuel_l * f.values[g] for g in OPTIONAL_GASES if f.values.get(g) is not None}
    return {"co2_kg": co2, **extra, "total_kgco2e": co2 + sum(extra.values()),
            "gases_included": ["CO2", *[g.split("_")[1].upper() for g in extra]]}


def net_co2e(composted_kg: float, transport_kgco2e: float, f: Factors) -> dict:
    kst = f.get("kg_per_short_ton")
    avoided = per_short_ton_to_kg_co2e(composted_kg, f.get("landfill_mtco2e_per_short_ton"), kst)
    fugitive = per_short_ton_to_kg_co2e(composted_kg, f.get("composting_fugitive_mtco2e_per_short_ton"), kst)
    energy = composted_kg * f.get("composting_energy_kgco2e_per_kg")
    return {"avoided_landfill_kgco2e": avoided, "composting_fugitive_kgco2e": fugitive,
            "processing_energy_kgco2e": energy, "composting_total_kgco2e": fugitive + energy,
            "transport_kgco2e": transport_kgco2e,
            "net_avoided_kgco2e": avoided - transport_kgco2e - (fugitive + energy)}


# ---- trip / plan level ------------------------------------------------------

@dataclass(frozen=True)
class TripInput:
    vehicle: Vehicle
    distance_km: float   # total of ALL legs incl. return to depot
    load_kg: float       # planned load (used only for planned_estimate basis)


def received_kg(bookings: Iterable[dict]) -> float:
    """Recovered weight = received bookings only. Booked/cancelled/unreceived never count."""
    return sum(float(b["received_kg"]) for b in bookings
               if b.get("status") == "received" and b.get("received_kg") is not None)


def impact(trips: list[TripInput], composted_kg: float, f: Factors, basis: Basis,
           fuel_price_jod_per_l: float | None = None) -> dict:
    """Totals for a set of trips. composted_kg must match the basis (planned load or received)."""
    if basis not in ("planned_estimate", "received_actual"):
        raise ValueError(f"unknown basis {basis}")
    out: dict = {"basis": basis, "factors_version": f.version, "composted_kg": composted_kg,
                 "distance_km": sum(t.distance_km for t in trips), "trips": len(trips),
                 "assumptions": list(f.assumptions), "missing": [], "status": "complete"}
    out["fuel_l"] = sum(fuel_liters(t.distance_km, t.vehicle.fuel_l_per_100km) for t in trips)

    try:
        price = fuel_price_jod_per_l if fuel_price_jod_per_l is not None else f.get("diesel_price_jod_per_l")
        costs = [trip_cost(t.distance_km, t.vehicle, price) for t in trips]
        for k in ("fuel_cost_jod", "variable_cost_jod", "fixed_cost_jod", "total_cost_jod"):
            out[k] = sum(c[k] for c in costs)
        out["cost_per_kg_jod"] = out["total_cost_jod"] / composted_kg if composted_kg > 0 else None
    except MissingFactor as e:
        out["missing"].append(e.args[0])
        out["total_cost_jod"] = out["cost_per_kg_jod"] = None

    try:
        te = transport_emissions(out["fuel_l"], f)
        out["transport_kgco2e"] = te["total_kgco2e"]
        out["gases_included"] = te["gases_included"]
        out.update(net_co2e(composted_kg, te["total_kgco2e"], f))
        tonnes = composted_kg / 1000.0
        out["net_kgco2e_per_tonne"] = out["net_avoided_kgco2e"] / tonnes if tonnes > 0 else None
        out["transport_kgco2e_per_tonne"] = te["total_kgco2e"] / tonnes if tonnes > 0 else None
    except MissingFactor as e:
        out["missing"].append(e.args[0])
        out["net_avoided_kgco2e"] = None   # suspended, not guessed

    if out["missing"]:
        out["status"] = "suspended_missing_factors"
    return out


def planned_impact(trips: list[TripInput], f: Factors, fuel_price_jod_per_l: float | None = None) -> dict:
    return impact(trips, sum(t.load_kg for t in trips), f, "planned_estimate", fuel_price_jod_per_l)


def received_impact(trips: list[TripInput], bookings: Iterable[dict], f: Factors,
                    fuel_price_jod_per_l: float | None = None) -> dict:
    return impact(trips, received_kg(bookings), f, "received_actual", fuel_price_jod_per_l)
