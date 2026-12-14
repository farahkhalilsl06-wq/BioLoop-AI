"""Deterministic impact reports built only from database records (never from LLM text).

Two separate bases:
- received_actual : only bookings with status 'received' and a received_kg value count as recovered.
- planned_estimate: executed plans' planned loads (estimates, clearly labeled).
Booked-but-unreceived weight is reported separately and never counted as recovered.

Periodic reports (weekly = ISO week Mon-Sun, monthly = calendar month) use Asia/Amman local dates. The
worker generates the last COMPLETE period once; a unique index on (kind, basis, period_key) prevents
duplicates after restarts. Pass `now` explicitly (deterministic test clock).
"""
import csv
import io
import json
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import psycopg

from bioloop.carbon_engine import Factors, TripInput, impact, load_factors, net_co2e, received_kg
from bioloop.db import load_snapshot

TZ = ZoneInfo("Asia/Amman")
COMPARE_KEYS = ("received_kg", "counted_kg", "distance_km", "fuel_l", "total_cost_jod", "cost_per_kg_jod",
                "transport_kgco2e", "net_avoided_kgco2e", "net_kgco2e_per_tonne", "fulfillment_rate")


COMPOST_NOTE = ("REFERENCE ESTIMATE of compost output = weight x compost_yield_kg_per_kg (0.19 +/- 0.07, 20 Sri Lankan "
                "facilities, doi:10.3389/fsufs.2021.748391); not actual production, not a Jordanian measurement.")


def compost_estimate(kg: float | None, factors: Factors) -> float | None:
    """Reference compost estimate; None (never 0) when the weight or the yield factor is missing."""
    y = factors.values.get("compost_yield_kg_per_kg")
    return None if y is None or kg is None else kg * y


def generate_report(conn: psycopg.Connection, period_start: date, period_end: date,
                    basis: str = "received_actual", kind: str = "on_demand", factors: Factors | None = None,
                    store: bool = True, period_key: str | None = None) -> dict:
    if basis not in ("received_actual", "planned_estimate"):
        raise ValueError("basis must be received_actual or planned_estimate")
    factors = factors or load_factors()
    ds, _ = load_snapshot(conn)
    vehicles = {v.id: v for v in ds.vehicles}
    trips = conn.execute(
        "select id, vehicle_id, distance_km, load_kg from trips where service_date between %s and %s "
        "and status <> 'cancelled'", (period_start, period_end)).fetchall()
    bookings = [{"status": s, "received_kg": r, "weight_kg": float(w), "simulated": sim} for s, r, w, sim in conn.execute(
        "select b.status, b.received_kg, b.weight_kg, b.receipt_simulated from bookings b join trips t "
        "on t.id = b.trip_id where t.service_date between %s and %s and b.status <> 'cancelled'",
        (period_start, period_end))]
    trip_inputs = [TripInput(vehicles[v], float(km), float(kg)) for _, v, km, kg in trips if v in vehicles]
    requests = [r for r in ds.requests if period_start <= r.service_date <= period_end]

    recovered = received_kg(bookings)
    booked_total = sum(b["weight_kg"] for b in bookings)
    composted = recovered if basis == "received_actual" else sum(t.load_kg for t in trip_inputs)
    result = impact(trip_inputs, composted, factors, basis)
    received_requests = sum(1 for r in requests if str(r.status) == "received")
    simulated = sum(1 for b in bookings if b["status"] == "received" and b["simulated"])
    simulated_kg = sum(float(b["received_kg"] or 0) for b in bookings if b["status"] == "received" and b["simulated"])
    warnings = []
    if result.get("missing"):
        warnings.append(f"missing emission/cost factors: {', '.join(result['missing'])}; affected values suspended")
    missing_weight = sum(1 for r in requests if r.weight_kg is None)
    if missing_weight:
        warnings.append(f"{missing_weight} request(s) in the period have no weight")
    if basis == "received_actual" and not recovered:
        warnings.append("no received weight in the period")
    if simulated:
        warnings.append(f"{simulated} receipt(s) are SIMULATED demo data, not field measurements")
    report = {
        "basis": basis, "kind": kind, "period_key": period_key, "timezone": str(TZ),
        "period_start": str(period_start), "period_end": str(period_end),
        "trips": len(trip_inputs), "bookings": len(bookings),
        "received_kg": recovered, "booked_not_received_kg": booked_total - recovered, "counted_kg": composted,
        "requests_total": len(requests), "requests_booked_or_received": sum(1 for r in requests if str(r.status) in
                                                                            ("booked", "received")),
        "requests_received": received_requests,
        "fulfillment_rate": received_requests / len(requests) if requests else None,
        **{k: result.get(k) for k in ("distance_km", "fuel_l", "total_cost_jod", "cost_per_kg_jod",
                                      "transport_kgco2e", "avoided_landfill_kgco2e", "composting_total_kgco2e",
                                      "net_avoided_kgco2e", "net_kgco2e_per_tonne", "status", "missing")},
        "simulated_receipts": simulated, "warnings": warnings,
        "estimated_compost_kg": compost_estimate(composted, factors),
        **({"estimated_compost_from_simulated_kg": compost_estimate(simulated_kg, factors)}
           if basis == "received_actual" else {}),
        "compost_note": COMPOST_NOTE,
        "factors_version": factors.version, "factor_assumptions": [a.split(":")[0] for a in factors.assumptions],
        "note": ("Only received weight counts as recovered." if basis == "received_actual"
                 else "PLANNED ESTIMATE from executed plans; not recovered weight."),
    }
    if store:
        report["report_id"] = _store(conn, report, kind, basis, period_start, period_end, factors, period_key)
    return report


def _store(conn, report, kind, basis, start, end, factors, period_key) -> int | None:
    with conn.transaction():
        row = conn.execute(
            "insert into reports (kind, basis, period_start, period_end, metrics, factors_version, period_key, "
            "timezone) values (%s, %s, %s, %s, %s, %s, %s, %s) on conflict do nothing returning id",
            (kind, basis, start, end, json.dumps(report, default=str), factors.version, period_key, str(TZ))).fetchone()
    return row[0] if row else None


# ---- periods --------------------------------------------------------------------------------------

def last_complete_period(kind: str, now: datetime) -> tuple[str, date, date]:
    """(period_key, start, end) of the last fully elapsed week/month in Asia/Amman local time."""
    today = now.astimezone(TZ).date()
    if kind == "weekly":
        this_monday = today - timedelta(days=today.weekday())
        start = this_monday - timedelta(days=7)
        y, w, _ = start.isocalendar()
        return f"{y}-W{w:02d}", start, start + timedelta(days=6)
    if kind == "monthly":
        end = today.replace(day=1) - timedelta(days=1)
        return f"{end.year}-{end.month:02d}", end.replace(day=1), end
    raise ValueError("kind must be weekly or monthly")


def previous_period(kind: str, start: date) -> tuple[str, date, date]:
    """The period immediately before the one starting at `start`."""
    return last_complete_period(kind, datetime(start.year, start.month, start.day, 12, tzinfo=TZ))


def comparison(current: dict, previous: dict) -> dict | None:
    """Change vs the previous equivalent period, or None when the previous period has no data."""
    if not previous.get("trips") and not previous.get("received_kg"):
        return None
    out = {}
    for k in COMPARE_KEYS:
        a, b = current.get(k), previous.get(k)
        out[k] = None if a is None or b is None else {"previous": b, "change": a - b,
                                                       "change_pct": (a - b) / b * 100 if b else None}
    return out


def periodic_reports(conn: psycopg.Connection, now: datetime, factors: Factors | None = None,
                     store: bool = True) -> list[dict]:
    """Weekly + monthly reports (both bases) for the last complete periods; skips periods already stored."""
    factors = factors or load_factors()
    made = []
    for kind in ("weekly", "monthly"):
        key, start, end = last_complete_period(kind, now)
        if conn.execute("select 1 from reports where kind = %s and period_key = %s and basis = 'received_actual'",
                        (kind, key)).fetchone():
            continue
        _, pstart, pend = previous_period(kind, start)
        for basis in ("received_actual", "planned_estimate"):
            rep = generate_report(conn, start, end, basis=basis, kind=kind, factors=factors, store=False,
                                  period_key=key)
            prev = generate_report(conn, pstart, pend, basis=basis, factors=factors, store=False)
            rep["previous_period"] = {"start": str(pstart), "end": str(pend)}
            rep["comparison"] = comparison(rep, prev)
            if rep["comparison"] is None:
                rep["warnings"].append("no data in the previous equivalent period; no comparison made")
            if store:
                rep["report_id"] = _store(conn, rep, kind, basis, start, end, factors, key)
            made.append(rep)
    return made


def to_csv(report: dict) -> str:
    """Flat metric,value CSV of one report (nested values JSON-encoded)."""
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["metric", "value"])
    for k, v in report.items():
        w.writerow([k, json.dumps(v, default=str) if isinstance(v, (dict, list)) else v])
    return buf.getvalue()


# ---- source-specific reports ------------------------------------------------------------------------

ACTIONS = {"missing_weight": "register the weight before collection",
           "invalid_weight": "correct the registered weight",
           "missing_sorting_info": "confirm source separation (sorted organic waste only)",
           "unsorted": "sort organic waste at source before collection",
           "contaminated": "remove contaminants (plastic, metal, glass) before collection",
           "missing_contamination_info": "report the contamination status",
           "hazardous_material": "hazardous material cannot be collected; use a licensed handler",
           "unknown_waste_type": "declare an accepted waste type",
           "unsupported_waste_type": "declare an accepted waste type",
           "window_outside_vehicle_hours": "offer a pickup window within vehicle hours",
           "window_after_facility_hours": "offer an earlier pickup window",
           "invalid_time_window": "correct the pickup window"}


def period_bounds(kind: str, day: date) -> tuple[date, date]:
    """day / ISO week (Mon-Sun) / calendar month containing `day`."""
    if kind == "weekly":
        start = day - timedelta(days=day.weekday())
        return start, start + timedelta(days=6)
    if kind == "monthly":
        nxt = (day.replace(day=28) + timedelta(days=4)).replace(day=1)
        return day.replace(day=1), nxt - timedelta(days=1)
    return day, day


def source_report(conn: psycopg.Connection, source_id: str, period_start: date, period_end: date,
                  factors: Factors | None = None) -> dict:
    """One waste source's contribution, from database records. Shared trip transport/cost is allocated by the
    source's share of each trip's booked weight (allocations over all sources sum to the trip totals; no double
    counting). Composting and avoided landfill are linear in the source's own kg. Values are ESTIMATES."""
    from bioloop.validation import validate_requests
    factors = factors or load_factors()
    ds, _ = load_snapshot(conn)
    src = next((s for s in ds.sources if s.id == source_id), None)
    if src is None:
        raise ValueError(f"unknown source {source_id}")
    reqs = [r for r in ds.requests if r.source_id == source_id and period_start <= r.service_date <= period_end]
    # classify the request data as registered (booking status is reported separately below)
    val = validate_requests([r.model_copy(update={"status": "pending"}) for r in reqs], ds.facilities, ds.vehicles)
    kg = {r.id: r.weight_kg or 0.0 for r in reqs}
    vehicles = {v.id: v for v in ds.vehicles}
    rows = conn.execute(
        "select t.id, t.vehicle_id, t.distance_km, t.load_kg, b.weight_kg, b.status, b.received_kg, b.receipt_simulated "
        "from bookings b join trips t on t.id = b.trip_id where b.request_id = any(%s) and b.status <> 'cancelled' "
        "and t.status <> 'cancelled'", ([r.id for r in reqs],)).fetchall()
    booked = sum(float(r[4]) for r in rows)
    recv_actual = sum(float(r[6] or 0) for r in rows if r[5] == "received" and not r[7])
    recv_sim = sum(float(r[6] or 0) for r in rows if r[5] == "received" and r[7])
    share: dict = {}
    for tid, v, km, load, w, *_ in rows:
        t = share.setdefault(tid, {"trip": TripInput(vehicles[v], float(km), float(load)), "kg": 0.0})
        t["kg"] += float(w)
    alloc = {"distance_km": 0.0, "fuel_l": 0.0, "total_cost_jod": 0.0, "transport_kgco2e": 0.0}
    for t in share.values():
        whole = impact([t["trip"]], 0.0, factors, "planned_estimate")
        frac = t["kg"] / t["trip"].load_kg if t["trip"].load_kg else 0.0
        for k in alloc:
            alloc[k] = None if alloc[k] is None or whole.get(k) is None else alloc[k] + whole[k] * frac

    def estimate(composted: float) -> dict:
        if alloc["transport_kgco2e"] is None:
            return {"status": "suspended_missing_factors"}
        n = net_co2e(composted, alloc["transport_kgco2e"], factors)
        return {"counted_kg": composted, "landfill_diversion_kg": composted,
                "estimated_compost_kg": compost_estimate(composted, factors),
                **{k: n[k] for k in ("avoided_landfill_kgco2e", "composting_total_kgco2e", "net_avoided_kgco2e")}}

    issues = [{"request_id": i.request_id, "issue": i.code, "evidence": i.message,
               "action": ACTIONS.get(i.code, "review and resubmit the request")} for i in val.issues]
    return {
        "source": {"id": src.id, "name": src.name, "kind": src.kind}, "period_start": str(period_start),
        "period_end": str(period_end), "requests": len(reqs),
        "registered_kg": sum(kg.values()), "requests_missing_weight": sum(1 for r in reqs if r.weight_kg is None),
        "eligible_kg": sum(kg[i] for i in val.eligible), "needs_info_kg": sum(kg[i] for i in val.needs_info),
        "rejected_kg": sum(kg[i] for i in val.rejected),
        "planned_booked_kg": booked, "received_actual_kg": recv_actual, "received_simulated_kg": recv_sim,
        "booked_not_received_kg": booked - recv_actual - recv_sim,
        "allocated": {"trips": len(share), **alloc,
                      "method": "per trip, by the source's share of the trip's booked weight"},
        "received_estimate": estimate(recv_actual + recv_sim),
        "planned_estimate": estimate(booked),
        "compost_production_kg": None,   # actual production is not recorded
        "estimated_compost_actual_kg": compost_estimate(recv_actual, factors),
        "estimated_compost_simulated_kg": compost_estimate(recv_sim, factors),
        "compost_note": "actual production not recorded; " + COMPOST_NOTE,
        "recommendations": issues,
        "notes": ["All data synthetic.",
                  "received_estimate includes SIMULATED receipts when received_simulated_kg > 0; actual = field records.",
                  "CO2e values are estimates with US EPA reference factors (not Jordanian measurements)."],
    }
