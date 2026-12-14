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

from bioloop.carbon_engine import Factors, TripInput, impact, load_factors, received_kg
from bioloop.db import load_snapshot

TZ = ZoneInfo("Asia/Amman")
COMPARE_KEYS = ("received_kg", "counted_kg", "distance_km", "fuel_l", "total_cost_jod", "cost_per_kg_jod",
                "transport_kgco2e", "net_avoided_kgco2e", "net_kgco2e_per_tonne", "fulfillment_rate")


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
