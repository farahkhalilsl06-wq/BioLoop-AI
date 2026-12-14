"""Shared data contracts used by data loading, DB, optimizer, tools and UI.

All operational records (sources, facilities, vehicles, requests) are SYNTHETIC.
"""
from datetime import date, time
from enum import StrEnum
from typing import ClassVar, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class WasteType(StrEnum):
    vegetable = "vegetable"
    fruit = "fruit"
    green = "green"            # garden / plant trimmings
    food_prep = "food_prep"    # sorted raw kitchen prep scraps
    unknown = "unknown"        # never eligible
    hazardous = "hazardous"    # never eligible


INELIGIBLE_TYPES = {WasteType.unknown, WasteType.hazardous}


class RequestStatus(StrEnum):
    pending = "pending"
    needs_info = "needs_info"
    rejected = "rejected"
    booked = "booked"
    received = "received"


class VehicleStatus(StrEnum):
    available = "available"
    broken = "broken"


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class _Windowed(_Model):
    """Subclasses name their (start, end) time fields in WINDOW."""
    WINDOW: ClassVar[tuple[str, str]]

    @model_validator(mode="after")
    def _window_order(self):
        start, end = (getattr(self, f) for f in self.WINDOW)
        if start >= end:
            raise ValueError(f"time window start {start} must be before end {end}")
        return self


class Depot(_Model):
    id: str
    name: str
    lat: float
    lon: float


class Source(_Windowed):
    WINDOW = ("open_from", "open_to")
    id: str
    name: str
    kind: str                     # market | restaurant | hotel
    area: str
    lat: float
    lon: float
    open_from: time
    open_to: time


class Facility(_Windowed):
    WINDOW = ("receive_from", "receive_to")
    id: str
    name: str
    lat: float
    lon: float
    capacity_kg_day: float = Field(ge=0)
    accepted_types: tuple[WasteType, ...]
    receive_from: time
    receive_to: time
    unload_min: int = Field(ge=0)


class Vehicle(_Windowed):
    WINDOW = ("shift_start", "shift_end")
    id: str
    name: str
    depot_id: str
    capacity_kg: float = Field(gt=0)
    fuel_l_per_100km: float = Field(gt=0)
    fixed_cost_jod_per_trip: float = Field(ge=0)   # charged once per used trip
    variable_cost_jod_per_km: float = Field(ge=0)  # charged per driven km (excl. fuel)
    shift_start: time
    shift_end: time
    status: VehicleStatus = VehicleStatus.available


class CollectionRequest(_Model):
    """Incoming request data, kept as received: missing weight/sorting, nonpositive weight and
    inverted windows are NOT rejected here so validation.validate_requests can report them
    with explicit reasons (the DB check constraints remain a second barrier)."""
    id: str
    source_id: str
    service_date: date
    waste_type: WasteType
    weight_kg: float | None = None
    sorted: bool | None = None
    contaminated: bool | None = None
    window_start: time
    window_end: time
    service_min: int = Field(ge=0)
    status: RequestStatus = RequestStatus.pending
    note: str = ""


class Goal(_Model):
    """Planning goal.

    Quantity semantics (optimizer.py); W* = maximum eligible weight found under all constraints and max_kg.
    - mode="max_recovery" (default, proposal §3 priority): every plan collects W*; cost and emissions
      are compared only among plans with that same weight. target_kg is reported against
      (excess/shortfall) but does not lower the collected quantity.
    - mode="target" (only when explicitly requested): plans collect >= min(W*, target_kg) at minimum
      cost or emissions; weight beyond the target earns no priority. Alternatives may then differ in
      weight and are flagged comparison_basis="different_weight".
    - max_kg is a hard cap that is never exceeded. Excess and shortfall are always reported.
    """
    service_date: date
    target_kg: float | None = Field(default=None, gt=0)
    max_kg: float | None = Field(default=None, gt=0)
    mode: Literal["max_recovery", "target"] = "max_recovery"
    text: str = ""

    @model_validator(mode="after")
    def _cap_not_below_target(self):
        if self.target_kg and self.max_kg and self.max_kg < self.target_kg:
            raise ValueError("max_kg must be >= target_kg")
        if self.mode == "target" and not self.target_kg:
            raise ValueError("mode='target' requires target_kg")
        return self


class ValidationIssue(_Model):
    code: str        # e.g. missing_weight, contaminated, vehicle_capacity_exceeded (see validation.py)
    message: str
    severity: str = "reject"   # reject | needs_info
    request_id: str | None = None
    vehicle_id: str | None = None
    facility_id: str | None = None


class Stop(_Model):
    node: str        # depot / request / facility id
    kind: str        # depot | pickup | facility
    arrival_min: int    # minutes after midnight, on reaching the stop
    load_kg: float      # vehicle load after this stop
    departure_min: int = 0  # after waiting + service/unload


class Route(_Model):
    """One trip: depot -> pickups -> exactly one facility -> depot (MVP: one trip per vehicle/day)."""
    vehicle_id: str
    facility_id: str
    stops: tuple[Stop, ...]
    distance_km: float
    duration_min: float
    load_kg: float


class Plan(_Model):
    id: str
    goal_id: str
    version: int
    alternative: str
    routes: tuple[Route, ...]
    unserved: tuple[ValidationIssue, ...] = ()
    metrics: dict = {}
    inputs_hash: str
    plan_hash: str
