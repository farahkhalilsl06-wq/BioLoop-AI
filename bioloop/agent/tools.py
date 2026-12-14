"""The seven business tools of the BioLoop AI agent.

Every tool is a thin wrapper over deterministic services; it takes IDs or explicit options (never
LLM-supplied quantities such as distances, weights or costs) and returns short JSON so token use
stays low. Every call is logged (redacted, truncated) to agent_logs.
execute_plan is registered with needs_approval=True: the SDK pauses BEFORE it runs.
"""
import json
from dataclasses import dataclass
from datetime import date
from typing import Literal

import psycopg
from agents import RunContextWrapper, function_tool

from bioloop.carbon_engine import TripInput, load_factors, planned_impact
from bioloop.config import Settings, redact
from bioloop.db import booked_state, load_snapshot
from bioloop.execution import BookingError, execute_plan as _execute
from bioloop.models import Goal
from bioloop.optimizer import optimize
from bioloop.osrm import Matrix
from bioloop.plans import PlanError, get_plan, save_plan
from bioloop.recommendations import recommend as _recommend
from bioloop.reports import generate_report as _report, source_report as _source_report
from bioloop.validation import validate_plan as _validate_plan, validate_requests as _validate_requests


@dataclass
class AgentContext:
    conn: psycopg.Connection
    settings: Settings
    matrix: Matrix
    run_id: str
    service_date: date
    time_limit_s: float = 2.0
    plan_version: int = 0


def smtp_configured(s: Settings) -> bool:
    return all([s.smtp_host, s.smtp_user, s.smtp_password, s.smtp_from, s.test_inbox])


def _clean(x, settings: Settings):
    if x is None:
        return None
    text = redact(json.dumps(x, default=str), settings)
    return json.loads(text) if len(text) <= 4000 else {"truncated": text[:3500]}


def log(ctx: AgentContext, kind: str, tool: str | None, args: dict | None, result: dict | None) -> None:
    """Sanitized local log (secrets redacted, large payloads truncated)."""
    with ctx.conn.transaction():
        ctx.conn.execute("insert into agent_logs (run_id, kind, tool, args, result) values (%s, %s, %s, %s, %s)",
                         (ctx.run_id, kind, tool, json.dumps(_clean(args, ctx.settings)),
                          json.dumps(_clean(result, ctx.settings))))


def _out(ctx: AgentContext, tool: str, args: dict, payload: dict) -> str:
    log(ctx, "tool_call", tool, args, payload)
    return json.dumps(payload, default=str, separators=(",", ":"))


def _hhmm(t) -> str:
    return f"{t.hour:02d}:{t.minute:02d}"


def _plan_summary(p) -> dict:
    m = p.metrics
    return {"plan_id": p.id, "version": p.version, "label": p.alternative, "basis": m.get("comparison_basis"),
            "kg": round(m["collected_kg"], 1), "requests": m["requests_served"],
            "km": round(m["distance_km"], 1), "cost_jod": round(m["total_cost_jod"], 2),
            "transport_co2_kg": round(m["transport_kgco2e"], 2),
            "net_avoided_co2e_kg_est": round(m["net_avoided_kgco2e"], 1),
            "trips": [f"{r.vehicle_id}->{r.facility_id} {r.load_kg:.0f}kg {r.distance_km:.1f}km "
                      f"{sum(1 for s in r.stops if s.kind == 'pickup')} stops" for r in p.routes]}


def _clock(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _route_details(p, ds) -> dict:
    """Stop-by-stop routes taken verbatim from the stored, validated plan. Pickup kg = load increase at the
    stop (as recorded by the optimizer). Names come from the dataset; anything missing is marked 'unavailable'."""
    req = {r.id: r for r in ds.requests}
    names = {ds.depot.id: ds.depot.name, **{s.id: f"{s.name}, {s.area}" for s in ds.sources},
             **{f.id: f.name for f in ds.facilities}}
    routes = []
    for r in p.routes:
        stops, prev = [], 0.0
        for s in r.stops:
            if s.kind == "pickup":   # names inline: the model reliably copies them, a separate lookup it skips
                src = req[s.node].source_id if s.node in req else None
                stops.append(f"{s.node} @ {src or 'unavailable'} {names.get(src, 'unavailable')} "
                             f"+{s.load_kg - prev:g}kg arr {_clock(s.arrival_min)} dep {_clock(s.departure_min)}")
            elif s.kind == "facility":
                stops.append(f"{s.node} {names.get(s.node, 'unavailable')} unload {prev:g}kg "
                             f"arr {_clock(s.arrival_min)} dep {_clock(s.departure_min)}")
            else:   # depot: first = departure, last = return
                stops.append(f"{s.node} depot depart {_clock(s.departure_min)}" if not stops
                             else f"{s.node} depot return arr {_clock(s.arrival_min)}")
            prev = s.load_kg
        routes.append({"vehicle": r.vehicle_id, "facility": r.facility_id, "kg": round(r.load_kg, 1),
                       "km": round(r.distance_km, 1), "min": round(r.duration_min), "stops": stops})
    return {"routes": routes,
            "stop_format": "request @ source_id source_name +pickup_kg arr HH:MM dep HH:MM (dep includes waiting for "
                           "the window and service); times are free-flow road times, no traffic"}


@function_tool(strict_mode=False)   # optional args may be omitted (Groq validates calls)
def get_operations_data(ctx: RunContextWrapper[AgentContext], include_requests: bool = True) -> str:
    """Read the current operational data for the planning day from the database: vehicles, composting
    facilities (capacity, booked kg, accepted waste types, receiving hours) and, if include_requests, the
    collection requests. All data is synthetic test data. Use these facts; never invent data."""
    c = ctx.context
    ds, ops = load_snapshot(c.conn)
    booked, _ = booked_state(c.conn, c.service_date)
    def f(v):
        return "?" if v is None else v
    payload = {
        "service_date": str(c.service_date), "ops_version": ops, "data": "SYNTHETIC",
        "service_date_note": "planning day of the synthetic demo dataset, not today's date",
        "vehicles": [f"{v.id} cap {v.capacity_kg:.0f}kg {v.fuel_l_per_100km:g}L/100km "
                     f"fixed {v.fixed_cost_jod_per_trip:g}JOD/trip {v.status} "
                     f"{_hhmm(v.shift_start)}-{_hhmm(v.shift_end)}" for v in ds.vehicles],
        "facilities": [f"{x.id} {x.name} cap {x.capacity_kg_day:.0f}kg booked {booked.get(x.id, 0):.0f}kg "
                       f"accepts {','.join(x.accepted_types)} {_hhmm(x.receive_from)}-{_hhmm(x.receive_to)}"
                       for x in ds.facilities],
        "requests": [f"{r.id} {r.source_id} {r.waste_type} {f(r.weight_kg)}kg sorted={f(r.sorted)} "
                     f"contaminated={f(r.contaminated)} {_hhmm(r.window_start)}-{_hhmm(r.window_end)} {r.status}"
                     for r in ds.requests if r.service_date == c.service_date] if include_requests else "omitted",
    }
    return _out(c, "get_operations_data", {"include_requests": include_requests}, payload)


@function_tool(strict_mode=False)   # optional args may be omitted (Groq validates calls)
def validate_requests(ctx: RunContextWrapper[AgentContext], request_ids: list[str] | None = None) -> str:
    """Check collection requests for eligibility (weight, sorting, contamination, waste type, time window,
    duplicates, existing bookings). Returns eligible ids, requests needing more information, and rejected
    requests with reason codes. request_ids: optional subset; omit to check all requests of the day."""
    c = ctx.context
    ds, _ = load_snapshot(c.conn)
    _, active = booked_state(c.conn, c.service_date)
    reqs = [r for r in ds.requests if request_ids is None or r.id in set(request_ids)]
    res = _validate_requests(reqs, ds.facilities, ds.vehicles, active, c.service_date)
    by = {}
    for i in res.issues:
        by.setdefault(i.request_id, []).append(i.code)
    weights = {r.id: r.weight_kg or 0 for r in reqs}
    payload = {"eligible_count": len(res.eligible), "needs_info_count": len(res.needs_info),
               "rejected_count": len(res.rejected), "eligible": list(res.eligible), "eligible_kg": round(sum(weights[i] for i in res.eligible), 1),
               "needs_info": {i: by[i] for i in res.needs_info}, "rejected": {i: by[i] for i in res.rejected},
               "unknown_ids": sorted(set(request_ids or []) - {r.id for r in ds.requests})}
    return _out(c, "validate_requests", {"request_ids": request_ids}, payload)


@function_tool(strict_mode=False)   # optional args may be omitted (Groq validates calls)
def optimize_routes(ctx: RunContextWrapper[AgentContext], mode: Literal["max_recovery", "target"] = "max_recovery",
                    target_kg: float | None = None, max_kg: float | None = None) -> str:
    """Compute feasible collection plans with OR-Tools on real road distances and save them as proposed
    plans. mode='max_recovery' (default): collect the maximum eligible weight, then compare cost/emissions at
    equal weight. mode='target': only when the user explicitly wants just the target quantity at minimum
    cost; requires target_kg. target_kg: requested quantity (reported as excess/shortfall). max_kg: hard cap
    only if the user states a maximum. Returns plan ids with weight, distance, cost and CO2, unserved reasons,
    and the stop-by-stop routes of the recommended plan (the first plan: maximum weight, then lowest cost)."""
    c = ctx.context
    args = {"mode": mode, "target_kg": target_kg, "max_kg": max_kg}
    try:
        goal = Goal(service_date=c.service_date, target_kg=target_kg, max_kg=max_kg, mode=mode)
    except ValueError as e:
        return _out(c, "optimize_routes", args, {"error": "invalid_goal", "detail": str(e).splitlines()[-1][:200]})
    ds, ops = load_snapshot(c.conn)
    booked, active = booked_state(c.conn, c.service_date)
    c.plan_version += 1
    res = optimize(ds, c.matrix, goal, goal_id=f"run:{c.run_id}", version=c.plan_version,
                   booked_kg_by_facility=booked, active_booked_ids=active, time_limit_s=c.time_limit_s)
    saved = []
    for p in res.plans:
        try:
            save_plan(c.conn, p, c.service_date, ops)
            saved.append(p)
        except PlanError as e:
            return _out(c, "optimize_routes", args, {"error": e.code, "detail": "data changed during planning; retry"})
    unserved = {}
    for u in (res.plans[0].unserved if res.plans else res.excluded):
        unserved.setdefault(u.code, []).append(u.request_id)
    payload = {"status": res.status, "mode": mode, "target_kg": target_kg,
               "max_eligible_kg_found": res.max_weight_kg, "weight_optimality": res.weight_optimality,
               "required_kg": res.required_kg, "plans": [_plan_summary(p) for p in saved],
               "plan_status": "proposed (saved; NOT approved, NOT booked)" if saved else "no plan saved",
               "recommended": {"plan_id": saved[0].id, "rule": "maximum weight first, then lowest cost",
                               **_route_details(saved[0], ds)} if saved else None,
               "unserved": unserved, "rejected_candidates": len(res.rejected_plans),
               "note": "Costs/emissions from a time-limited heuristic search; weight 'proven' only if it equals "
                       "the upper bound. Impact values are planned estimates."}
    return _out(c, "optimize_routes", args, payload)


@function_tool
def calculate_impact(ctx: RunContextWrapper[AgentContext], plan_id: str) -> str:
    """Deterministically compute fuel, cost (fuel, per-km, fixed per trip), transport CO2, avoided landfill,
    composting emissions and net avoided CO2e for a saved plan. These are PLANNED ESTIMATES, not recovered
    weight."""
    c = ctx.context
    try:
        plan, meta = get_plan(c.conn, plan_id)
    except PlanError as e:
        return _out(c, "calculate_impact", {"plan_id": plan_id}, {"error": e.code})
    ds, _ = load_snapshot(c.conn)
    veh = {v.id: v for v in ds.vehicles}
    factors = load_factors()
    imp = planned_impact([TripInput(veh[r.vehicle_id], r.distance_km, r.load_kg) for r in plan.routes], factors)
    keys = ("composted_kg", "distance_km", "fuel_l", "fuel_cost_jod", "variable_cost_jod", "fixed_cost_jod",
            "total_cost_jod", "cost_per_kg_jod", "transport_kgco2e", "avoided_landfill_kgco2e",
            "composting_total_kgco2e", "net_avoided_kgco2e", "net_kgco2e_per_tonne")
    payload = {"plan_id": plan_id, "basis": "planned_estimate", "status": imp["status"],
               **{k: (round(imp[k], 3) if isinstance(imp.get(k), float) else imp.get(k)) for k in keys},
               "missing_factors": imp["missing"],
               "assumptions": [a.split(":")[0] for a in imp["assumptions"]], "factors_version": factors.version}
    return _out(c, "calculate_impact", {"plan_id": plan_id}, payload)


@function_tool
def validate_plan(ctx: RunContextWrapper[AgentContext], plan_id: str) -> str:
    """Independently re-check a saved plan against current data and real road times: capacities, combined
    facility capacity, compatibility, windows, shifts, receiving hours, return to depot, duplicates, and
    whether the plan is still current (not stale). Also returns the plan's stop-by-stop routes, so use it to
    get route details of any plan alternative."""
    c = ctx.context
    try:
        plan, meta = get_plan(c.conn, plan_id)
    except PlanError as e:
        return _out(c, "validate_plan", {"plan_id": plan_id}, {"error": e.code})
    ds, ops = load_snapshot(c.conn)
    booked, active = booked_state(c.conn, c.service_date)
    chk = _validate_plan(plan, ds, c.matrix, booked_kg_by_facility=booked, active_booked_ids=active)
    payload = {"plan_id": plan_id, "valid": chk.ok and meta["ops_version"] == ops and meta["status"] in
               ("proposed", "approved"), "plan_status": meta["status"], "snapshot_current": meta["ops_version"] == ops,
               "violations": [f"{v.code}:{v.request_id or v.vehicle_id or v.facility_id or ''}" for v in chk.violations],
               **_route_details(plan, ds)}
    return _out(c, "validate_plan", {"plan_id": plan_id}, payload)


@function_tool(needs_approval=True)
def execute_plan(ctx: RunContextWrapper[AgentContext], plan_id: str) -> str:
    """Book a saved plan in the database (trips, bookings, capacity) and queue the notification email.
    A human operator must approve this exact plan outside the conversation; the system pauses for that
    automatically. Only call when the user asks to book/execute a specific plan."""
    c = ctx.context
    send = smtp_configured(c.settings)
    try:
        res = _execute(c.conn, plan_id, c.settings, matrix=c.matrix, send=send)   # mandatory route pre-check
    except BookingError as e:
        return _out(c, "execute_plan", {"plan_id": plan_id}, {"status": "not_executed", "error": e.code,
                                                              "detail": redact(e.detail, c.settings)[:200]})
    except PlanError as e:
        return _out(c, "execute_plan", {"plan_id": plan_id}, {"status": "not_executed", "error": e.code})
    if not send:
        note = "notification_not_configured (SMTP not set up; email queued in outbox, NOT sent)"
    elif res.notification.get("sent"):
        note = "notification_sent (accepted by SMTP server)"
    else:
        note = "notification_pending (send failed; will be retried; email NOT delivered yet)"
    payload = {"status": res.status, "execution_id": res.execution_id, "trips": res.trips,
               "bookings": res.bookings, "notification": note}
    return _out(c, "execute_plan", {"plan_id": plan_id}, payload)


@function_tool(strict_mode=False)   # optional args may be omitted (Groq validates calls)
def generate_report(ctx: RunContextWrapper[AgentContext], basis: Literal["received_actual", "planned_estimate"]
                    = "received_actual", period_start: str | None = None, period_end: str | None = None,
                    source_id: str | None = None) -> str:
    """Build an impact report from database records for a period (YYYY-MM-DD; default: the planning day).
    basis='received_actual' counts only received weight as recovered; 'planned_estimate' uses executed plans'
    planned loads. Booked but not received weight is shown separately. 'recommendations' lists, per executed plan
    in the period, OR-Tools simulations at the same weight (simulation only; savings exist only if listed).
    source_id (e.g. 'S3'): report for ONE waste source instead (registered/eligible/rejected/booked/received kg,
    allocated transport, estimated net CO2e, request-level recommendations); basis is then ignored."""
    c = ctx.context
    args = {"basis": basis, "period_start": period_start, "period_end": period_end, "source_id": source_id}
    try:
        start = date.fromisoformat(period_start) if period_start else c.service_date
        end = date.fromisoformat(period_end) if period_end else start
    except ValueError:
        return _out(c, "generate_report", args, {"error": "invalid_date", "detail": "use YYYY-MM-DD"})
    if source_id:
        try:
            return _out(c, "generate_report", args, _round(_source_report(c.conn, source_id, start, end)))
        except ValueError as e:
            return _out(c, "generate_report", args, {"error": "unknown_source", "detail": str(e)})
    rep = _report(c.conn, start, end, basis=basis)
    payload = {k: (round(v, 3) if isinstance(v, float) else v) for k, v in rep.items()}
    ds = None
    payload["recommendations"] = []
    for (pid,) in c.conn.execute("select id::text from plans where status = 'executed' and service_date between %s "
                                 "and %s order by created_at limit 2", (start, end)).fetchall():
        ds = ds or load_snapshot(c.conn)[0]
        r = _recommend(get_plan(c.conn, pid)[0], ds, c.matrix)
        payload["recommendations"].append({
            "plan_id": pid, "variants_checked": len(r["checked"]), "message": r["message"],
            "found": [{k: x[k] for k in ("recommendation", "same_weight_kg", "cost_saving_jod", "co2_saving_kg", "status")}
                      for x in r["recommendations"]]})
    return _out(c, "generate_report", args, payload)


def _round(x):
    if isinstance(x, float):
        return round(x, 3)
    if isinstance(x, dict):
        return {k: _round(v) for k, v in x.items()}
    return [_round(v) for v in x] if isinstance(x, list) else x


TOOLS = [get_operations_data, validate_requests, optimize_routes, calculate_impact, validate_plan, execute_plan,
         generate_report]
