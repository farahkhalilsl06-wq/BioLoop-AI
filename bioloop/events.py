"""Operational event types: payload validation and pure (in-memory) application.

The worker applies events to the database (SQL, atomically); the static baseline and the replanning
scenarios use the same rules in memory through `apply_to_dataset`, so all approaches see identical changes.
"""
import dataclasses

from bioloop.data import Dataset
from bioloop.models import Plan, VehicleStatus

EVENT_TYPES = ("vehicle_breakdown", "vehicle_available", "facility_capacity_drop", "goal_change")
MODES = ("max_recovery", "target")


class EventError(ValueError):
    pass


def validate_event(event_type: str, payload: dict, ds: Dataset) -> dict:
    """Normalized payload, or EventError with an explicit reason. Never guesses missing values."""
    if event_type not in EVENT_TYPES:
        raise EventError(f"unknown event type {event_type!r}")
    p = dict(payload or {})
    if event_type in ("vehicle_breakdown", "vehicle_available"):
        if p.get("vehicle_id") not in {v.id for v in ds.vehicles}:
            raise EventError("vehicle_id is missing or unknown")
        return {"vehicle_id": p["vehicle_id"]}
    if event_type == "facility_capacity_drop":
        fac = {f.id: f for f in ds.facilities}
        if p.get("facility_id") not in fac:
            raise EventError("facility_id is missing or unknown")
        try:
            cap = float(p.get("new_capacity_kg"))
        except (TypeError, ValueError):
            raise EventError("new_capacity_kg must be a number") from None
        if cap < 0 or cap >= fac[p["facility_id"]].capacity_kg_day:
            raise EventError("new_capacity_kg must be >= 0 and below the current capacity")
        return {"facility_id": p["facility_id"], "new_capacity_kg": cap}
    out = {}
    if p.get("target_kg") is not None:
        out["target_kg"] = float(p["target_kg"])
        if out["target_kg"] <= 0:
            raise EventError("target_kg must be positive")
    if p.get("max_kg") is not None:
        out["max_kg"] = float(p["max_kg"])
    if p.get("mode") is not None:
        if p["mode"] not in MODES:
            raise EventError(f"mode must be one of {MODES}")
        out["mode"] = p["mode"]
    if out.get("mode") == "target" and "target_kg" not in out:
        raise EventError("mode 'target' needs target_kg")
    if not out:
        raise EventError("goal_change needs target_kg, max_kg or mode")
    if p.get("plan_id"):
        out["plan_id"] = str(p["plan_id"])
    return out


def apply_to_dataset(ds: Dataset, event_type: str, payload: dict) -> Dataset:
    if event_type in ("vehicle_breakdown", "vehicle_available"):
        status = VehicleStatus.broken if event_type == "vehicle_breakdown" else VehicleStatus.available
        return dataclasses.replace(ds, vehicles=[v.model_copy(update={"status": status})
                                                 if v.id == payload["vehicle_id"] else v for v in ds.vehicles])
    if event_type == "facility_capacity_drop":
        return dataclasses.replace(ds, facilities=[f.model_copy(update={"capacity_kg_day": payload["new_capacity_kg"]})
                                                   if f.id == payload["facility_id"] else f for f in ds.facilities])
    return ds   # goal_change does not change operational data


def plan_touched(plan: Plan, event_type: str, payload: dict) -> bool:
    """Does the event directly concern this plan?"""
    if event_type == "vehicle_breakdown":
        return any(r.vehicle_id == payload["vehicle_id"] for r in plan.routes)
    if event_type == "facility_capacity_drop":
        return any(r.facility_id == payload["facility_id"] for r in plan.routes)
    if event_type == "goal_change":
        return payload.get("plan_id") in (None, plan.id)
    return True   # a vehicle becoming available may improve any unexecuted plan


def goal_after(event_type: str, payload: dict, metrics: dict) -> dict:
    """Original goal parameters, overridden only by an explicit goal_change."""
    goal = {"mode": metrics.get("mode") or "max_recovery", "target_kg": metrics.get("target_kg"),
            "max_kg": metrics.get("max_kg")}
    if event_type == "goal_change":
        goal.update({k: payload[k] for k in ("mode", "target_kg", "max_kg") if k in payload})
    if goal["mode"] == "target" and not goal["target_kg"]:
        goal["mode"] = "max_recovery"
    return goal
