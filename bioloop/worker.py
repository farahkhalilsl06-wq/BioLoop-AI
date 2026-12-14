"""Event worker: autonomous event handling, agentic replanning and periodic reports.

Lifecycle of an event (events.status):
  pending --claim_event()--> processing --> done | failed
              ^                    |  retryable failure (rate limit, timeout, provider down):
              +--------------------+  back to pending with backoff (available_at), max_attempts
  A crashed worker's event stays 'processing'; after the lease expires another worker reclaims it.
Processing steps:
  1. apply (once, guarded by applied_at, one transaction): detect affected unexecuted plans, committed trips
     needing human review, apply the data change (the material-change trigger stales unexecuted plans and
     invalidates approvals), close agent runs whose pending plan became stale.
  2. replan (only if an unexecuted plan was affected - no LLM call otherwise): start ONE genuine agent run
     with the original goal (or the changed goal) and the event facts; the model selects tools itself.
     Reused if a run for this event already finished (idempotent after restarts).
  3. record lineage (replaces_plan_id/event_id), deterministic old-vs-new comparison, outcome.
The worker never approves anything: replacement plans wait for a fresh human approval.
"""
import argparse
import json
import socket
import sys
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import psycopg

from bioloop.config import ROOT, Settings, load_settings, redact
from bioloop.db import load_snapshot
from bioloop.events import EventError, apply_to_dataset, goal_after, plan_touched, validate_event  # noqa: F401
from bioloop.models import Plan
from bioloop.reports import periodic_reports, to_csv

RETRYABLE = {"rate_limited", "timeout", "provider_unreachable", "provider_error_500", "provider_error_502",
             "provider_error_503", "provider_error_504"}
REPORT_DIR = ROOT / "reports" / "output"


class Retryable(RuntimeError):
    pass


class DuplicateEvent(RuntimeError):
    def __init__(self, event_id: int):
        super().__init__(f"duplicate submission of event {event_id}")
        self.event_id = event_id


@dataclass
class WorkerConfig:
    schema: str
    worker_id: str = ""
    poll_s: float = 10.0
    lease_s: int = 600
    max_attempts: int = 3
    backoff_s: int = 60
    max_goals: int = 1          # agent runs per event (Groq free tier)
    reports: bool = True
    report_every_s: float = 300.0
    time_limit_s: float = 2.0


def submit_event(conn: psycopg.Connection, event_type: str, payload: dict, *, dedupe_key: str | None = None,
                 simulated: bool = True, source: str = "dashboard") -> int:
    """Validate and enqueue an event. Raises EventError (bad payload) or DuplicateEvent (same dedupe_key)."""
    ds, _ = load_snapshot(conn)
    clean = validate_event(event_type, payload, ds)
    with conn.transaction():
        row = conn.execute("insert into events (type, payload, dedupe_key, simulated, source) values (%s, %s, %s, %s, %s) "
                           "on conflict (dedupe_key) do nothing returning id",
                           (event_type, json.dumps(clean), dedupe_key, simulated, source)).fetchone()
    if row is None:
        raise DuplicateEvent(conn.execute("select id from events where dedupe_key = %s", (dedupe_key,)).fetchone()[0])
    return row[0]


def _plan(row) -> Plan:
    return Plan(id=str(row[0]), goal_id=row[1], version=row[2], alternative=row[3], routes=tuple(row[4]),
                metrics=row[5], inputs_hash=row[6], plan_hash=row[7])


def _brief(p: Plan) -> dict:
    m = p.metrics
    return {"plan_id": p.id, "version": p.version, "label": p.alternative, "kg": m.get("collected_kg"),
            "cost_jod": m.get("total_cost_jod"), "transport_kgco2e": m.get("transport_kgco2e"),
            "net_avoided_kgco2e": m.get("net_avoided_kgco2e"),
            "trips": [f"{r.vehicle_id}->{r.facility_id} " + ",".join(s.node for s in r.stops if s.kind == "pickup")
                      for r in p.routes]}


def compare(old: dict, new: dict | None) -> dict | None:
    if not new:
        return None
    return {k: (None if old.get(k) is None or new.get(k) is None else round(new[k] - old[k], 3))
            for k in ("kg", "cost_jod", "transport_kgco2e", "net_avoided_kgco2e")}


class Worker:
    def __init__(self, conn: psycopg.Connection, settings: Settings, matrix, cfg: WorkerConfig,
                 agent_factory=None, clock=None):
        self.conn, self.settings, self.matrix, self.cfg = conn, settings, matrix, cfg
        self.cfg.worker_id = cfg.worker_id or f"{socket.gethostname()}-{uuid.uuid4().hex[:6]}"
        self.clock = clock or (lambda: datetime.now(UTC))
        self._agent_factory = agent_factory
        self._svc = None
        self.processed = 0
        self._last_reports = None

    # ---- loop ---------------------------------------------------------------------------------
    def beat(self, status: str, error: str | None = None) -> None:
        with self.conn.transaction():
            self.conn.execute(
                "insert into worker_heartbeats (worker_id, schema_name, status, events_processed, last_error) "
                "values (%s, %s, %s, %s, %s) on conflict (worker_id) do update set last_beat = now(), "
                "status = excluded.status, events_processed = excluded.events_processed, "
                "last_error = coalesce(excluded.last_error, worker_heartbeats.last_error)",
                (self.cfg.worker_id, self.cfg.schema, status, self.processed, error))

    def tick(self) -> dict:
        """One iteration: heartbeat, at most one event, periodic reports when due. No LLM call when idle."""
        self.beat("polling")
        info = {"event": None, "reports": []}
        with self.conn.transaction():
            ev = self.conn.execute("select id, type, payload, attempts, applied_at, affected from "
                                   "claim_event(%s, %s, %s)", (self.cfg.worker_id, self.cfg.lease_s,
                                                               self.cfg.max_attempts)).fetchone()
        if ev:
            self.beat(f"processing event {ev[0]}")
            info["event"] = self.process(ev)
            self.processed += 1
        now = self.clock()
        if self.cfg.reports and (self._last_reports is None or
                                 (now - self._last_reports).total_seconds() >= self.cfg.report_every_s):
            self._last_reports = now
            info["reports"] = self.reports(now)
        self.beat("idle")
        return info

    def run(self) -> None:
        print(f"worker {self.cfg.worker_id} on schema {self.cfg.schema}: polling every {self.cfg.poll_s}s "
              f"(Ctrl+C to stop)", flush=True)
        try:
            while True:
                try:
                    info = self.tick()
                    if info["event"]:
                        e = info["event"]
                        print(f"event {e['event_id']}: {e['status']} {e.get('outcome', '')} {e.get('error', '')}",
                              flush=True)
                    for r in info["reports"]:
                        print(f"report {r['kind']} {r['period_key']} {r['basis']} id={r.get('report_id')}", flush=True)
                except psycopg.OperationalError as e:
                    print(f"database error: {redact(str(e), self.settings)[:200]}", flush=True)
                time.sleep(self.cfg.poll_s)
        except KeyboardInterrupt:
            self.beat("stopped")
            print("worker stopped", flush=True)

    # ---- event processing ------------------------------------------------------------------------
    def process(self, ev) -> dict:
        event_id, etype, payload, attempts, applied_at, affected = ev
        t0 = time.perf_counter()
        try:
            if attempts > self.cfg.max_attempts:
                raise RuntimeError("max attempts exceeded")
            if applied_at is None:
                affected = self.apply(event_id, etype, payload)
            replans = [self.replan(event_id, etype, payload, g, affected)
                       for g in affected.get("replan_goals", [])[: self.cfg.max_goals]]
            if not affected.get("changed") and etype != "goal_change":
                outcome = "no_change"
            elif not affected.get("replan_goals"):
                outcome = "no_affected_plans"
            else:
                outcome = replans[0]["outcome"] if replans else "no_affected_plans"
            result = {"outcome": outcome, "needs_review": bool(affected.get("committed_review")),
                      "replans": replans, "runtime_s": round(time.perf_counter() - t0, 2),
                      "not_replanned": [{"goal_id": g["goal_id"], "old_plan_id": g["old_plan"]["plan_id"],
                                         "reason": f"limit of {self.cfg.max_goals} replanning run(s) per event; the plan "
                                                   "is stale - request a new plan from the AI Agent section"}
                                        for g in affected.get("replan_goals", [])[self.cfg.max_goals:]]}
            with self.conn.transaction():
                self.conn.execute("update events set status = 'done', result = %s, processed_at = now(), "
                                  "last_error = null where id = %s", (json.dumps(result, default=str), event_id))
            return {"event_id": event_id, "status": "done", **result}
        except Exception as e:  # noqa: BLE001 - every failure is recorded on the event
            err = redact(f"{type(e).__name__}: {e}", self.settings)[:500]
            retry = isinstance(e, Retryable) and attempts < self.cfg.max_attempts
            with self.conn.transaction():
                if retry:
                    self.conn.execute("update events set status = 'pending', available_at = now() + %s, "
                                      "last_error = %s, claimed_at = null where id = %s",
                                      (timedelta(seconds=self.cfg.backoff_s * attempts), err, event_id))
                else:
                    self.conn.execute("update events set status = 'failed', last_error = %s, processed_at = now(), "
                                      "result = %s where id = %s",
                                      (err, json.dumps({"outcome": "failed", "runtime_s":
                                                        round(time.perf_counter() - t0, 2)}), event_id))
            return {"event_id": event_id, "status": "pending (retry)" if retry else "failed", "error": err}

    def apply(self, event_id: int, etype: str, payload: dict) -> dict:
        """Detect what the event affects and apply the data change - exactly once, in one transaction."""
        c = self.conn
        with c.transaction():
            if c.execute("select applied_at from events where id = %s for update", (event_id,)).fetchone()[0]:
                return c.execute("select affected from events where id = %s", (event_id,)).fetchone()[0]
            rows = c.execute("select id, goal_id, version, alternative, routes, metrics, inputs_hash, plan_hash, "
                             "status from plans where status in ('proposed', 'approved') order by created_at").fetchall()
            active = [(_plan(r), r[8]) for r in rows]
            touched = [(p, s) for p, s in active if plan_touched(p, etype, payload)]
            review, changed = [], True
            if etype == "vehicle_breakdown":
                review = [{"trip_id": t, "execution_id": e, "service_date": str(d), "reason": "vehicle broke down"}
                          for t, e, d in c.execute("select id, execution_id, service_date from trips where vehicle_id "
                                                   "= %s and status = 'booked'", (payload["vehicle_id"],))]
                changed = c.execute("update vehicles set status = 'broken', updated_at = now() where id = %s and "
                                    "status <> 'broken'", (payload["vehicle_id"],)).rowcount == 1
            elif etype == "vehicle_available":
                changed = c.execute("update vehicles set status = 'available', updated_at = now() where id = %s "
                                    "and status <> 'available'", (payload["vehicle_id"],)).rowcount == 1
            elif etype == "facility_capacity_drop":
                f, cap = payload["facility_id"], payload["new_capacity_kg"]
                review = [{"service_date": str(d), "facility_id": f, "booked_kg": float(kg), "new_capacity_kg": cap,
                           "reason": "committed load exceeds the reduced capacity"}
                          for d, kg in c.execute("select service_date, sum(load_kg) from trips where facility_id = %s "
                                                 "and status = 'booked' group by service_date having sum(load_kg) > %s",
                                                 (f, cap))]
                changed = c.execute("update facilities set capacity_kg_day = %s, updated_at = now() where id = %s "
                                    "and capacity_kg_day <> %s", (cap, f, cap)).rowcount == 1
            else:   # goal_change: no operational data change; the touched plans become obsolete explicitly
                ids = [p.id for p, _ in touched]
                c.execute("update approvals set valid = false where valid and plan_id = any(%s::uuid[])", (ids,))
                c.execute("update plans set status = 'stale' where id = any(%s::uuid[]) and status in "
                          "('proposed', 'approved')", (ids,))
            stale_ids = [p.id for p, _ in active if
                         c.execute("select status from plans where id = %s", (p.id,)).fetchone()[0] == "stale"]
            superseded = [r[0] for r in c.execute(
                "update agent_runs set status = 'failed', error = %s, run_state = null, approval_nonce_hash = null, "
                "updated_at = now() where status = 'awaiting_approval' and (pending_approval->>'plan_id') = "
                "any(%s) returning id::text", (f"superseded_by_event:{event_id}", stale_ids))]
            # Every active plan the event made stale gets a replan goal (a material change stales ALL unexecuted
            # plans, also those not using the changed resource); directly touched goals first, then newest.
            touched_goals = {p.goal_id for p, _ in touched}
            goals = {}
            for i, (p, status) in enumerate(active if (changed or etype == "goal_change") else []):
                if p.id not in stale_ids:
                    continue
                g = goals.get(p.goal_id)
                rank = (status == "approved", "min_cost" in p.alternative)
                if g is None or rank > g["rank"]:
                    goals[p.goal_id] = {"rank": rank, "plan": _brief(p), "status_before": status, "order": i}
            replan_goals = []
            for goal_id, g in sorted(goals.items(), key=lambda x: (x[0] not in touched_goals, -x[1]["order"])):
                text = None
                if goal_id.startswith("run:"):
                    row = c.execute("select goal_text from agent_runs where id::text = %s", (goal_id[4:],)).fetchone()
                    text = row[0] if row else None
                metrics = next(p.metrics for p, _ in active if p.id == g["plan"]["plan_id"])
                replan_goals.append({"goal_id": goal_id, "goal_text": text, "old_plan": g["plan"],
                                     "status_before": g["status_before"], "touched": goal_id in touched_goals,
                                     "goal": goal_after(etype, payload, metrics)})
            affected = {"changed": changed, "touched_plans": [p.id for p, _ in touched], "invalidated_plans": stale_ids,
                        "superseded_runs": superseded, "committed_review": review, "replan_goals": replan_goals,
                        "affected_requests": sorted({s.node for p, _ in touched for r in p.routes for s in r.stops
                                                     if s.kind == "pickup" and _route_hit(r, etype, payload)})}
            c.execute("update events set applied_at = now(), affected = %s where id = %s",
                      (json.dumps(affected, default=str), event_id))
        return affected

    def agent(self):
        if self._svc is None:
            if self._agent_factory:
                self._svc = self._agent_factory(self.conn)
            else:
                from bioloop.agent.service import AgentService
                self._svc = AgentService(self.conn, self.settings, self.matrix, time_limit_s=self.cfg.time_limit_s)
        return self._svc

    def replan(self, event_id: int, etype: str, payload: dict, g: dict, affected: dict) -> dict:
        c = self.conn
        prior = c.execute("select id::text, status from agent_runs where event_id = %s order by created_at desc limit 1",
                          (event_id,)).fetchone()
        t0 = time.perf_counter()
        if prior and prior[1] in ("completed", "awaiting_approval"):
            run_id, status, error = prior[0], prior[1], None          # idempotent after a restart
        else:
            if prior and prior[1] == "running":
                with c.transaction():
                    c.execute("update agent_runs set status = 'failed', error = 'interrupted_worker_restart' "
                              "where id = %s", (prior[0],))
            out = self.agent().start(build_prompt(event_id, etype, payload, g, affected), trigger="event",
                                     event_id=event_id, expect_execution_request=True)
            if out.status == "failed" and out.error in RETRYABLE:
                raise Retryable(out.error)
            run_id, status, error = out.run_id, out.status, out.error
        rows = c.execute("select id, goal_id, version, alternative, routes, metrics, inputs_hash, plan_hash from plans "
                         "where goal_id = %s order by created_at", (f"run:{run_id}",)).fetchall()
        new = [_plan(r) for r in rows]
        with c.transaction():
            c.execute("update plans set replaces_plan_id = %s, event_id = %s where goal_id = %s",
                      (g["old_plan"]["plan_id"], event_id, f"run:{run_id}"))
        pending = c.execute("select pending_approval->>'plan_id' from agent_runs where id = %s", (run_id,)).fetchone()[0]
        chosen = next((p for p in new if p.id == pending), None) or \
            min(new, key=lambda p: p.metrics.get("total_cost_jod") or 0, default=None)
        feasible = [p for p in new if (p.metrics.get("collected_kg") or 0) > 0]
        if status == "failed":
            outcome = "agent_failed"
        elif not feasible:
            outcome = "infeasible"
        elif status == "awaiting_approval":
            outcome = "replanned_awaiting_approval"
        else:
            outcome = "replanned"
        reason = None
        if outcome == "infeasible":
            last = c.execute("select result from agent_logs where run_id = %s and tool = 'optimize_routes' "
                             "order by id desc limit 1", (run_id,)).fetchone()
            reason = (last[0] or {}) if last else {"detail": "the agent did not produce a plan"}
            reason = {k: reason.get(k) for k in ("status", "error", "detail", "max_eligible_kg_found", "unserved")
                      if k in reason} or reason
        final = c.execute("select final_output from agent_runs where id = %s", (run_id,)).fetchone()[0]
        new_brief = _brief(chosen) if chosen else None
        return {"goal_id": g["goal_id"], "old_plan": g["old_plan"], "new_plan": new_brief,
                "new_plan_ids": [p.id for p in new], "difference": compare(g["old_plan"], new_brief),
                "goal": g["goal"], "run_id": run_id, "run_status": status, "agent_error": error, "outcome": outcome,
                "infeasibility": reason, "agent_summary": (final or "")[:1500],
                "replan_runtime_s": round(time.perf_counter() - t0, 2)}

    # ---- periodic reports ------------------------------------------------------------------------
    def reports(self, now: datetime) -> list[dict]:
        made = periodic_reports(self.conn, now)
        out_dir = REPORT_DIR / self.cfg.schema
        for r in made:
            if r.get("report_id"):
                out_dir.mkdir(parents=True, exist_ok=True)
                (out_dir / f"{r['kind']}_{r['period_key']}_{r['basis']}.csv").write_text(to_csv(r), encoding="utf-8")
        return [{"kind": r["kind"], "period_key": r["period_key"], "basis": r["basis"], "report_id": r.get("report_id")}
                for r in made]


def _route_hit(route, etype: str, payload: dict) -> bool:
    if etype == "vehicle_breakdown":
        return route.vehicle_id == payload["vehicle_id"]
    if etype == "facility_capacity_drop":
        return route.facility_id == payload["facility_id"]
    return True


def describe(etype: str, payload: dict) -> str:
    if etype == "vehicle_breakdown":
        return f"vehicle {payload['vehicle_id']} broke down and is unavailable"
    if etype == "vehicle_available":
        return f"vehicle {payload['vehicle_id']} is available again"
    if etype == "facility_capacity_drop":
        return f"facility {payload['facility_id']} capacity reduced to {payload['new_capacity_kg']:.0f} kg/day"
    return "the collection goal changed: " + ", ".join(f"{k}={v}" for k, v in payload.items() if k != "plan_id")


def build_prompt(event_id: int, etype: str, payload: dict, g: dict, affected: dict) -> str:
    """Facts only (all numbers come from the database); the agent decides which tools to use."""
    old, goal = g["old_plan"], g["goal"]
    lines = [
        f"OPERATIONAL EVENT #{event_id} (simulated): {describe(etype, payload)}.",
        f"The previous plan {old['plan_id']} (version {old['version']}, was {g['status_before']}) is now stale and its "
        f"approval invalid. It collected {old['kg']} kg for {old['cost_jod']} JOD with {old['transport_kgco2e']} kg "
        f"transport CO2; trips: {'; '.join(old['trips'])}.",
        f"Directly affected requests: {', '.join(affected.get('affected_requests', [])) or 'none'}.",
        *([] if g.get("touched", True) else [
            "This plan does not use the changed resource, but it was invalidated because operational data changed; "
            "re-check the data and re-plan (the result may equal the previous plan)."]),
        f"Original goal: \"{g.get('goal_text') or 'not recorded'}\".",
        f"Planning parameters to use: mode={goal['mode']}, target_kg={goal['target_kg']}, max_kg={goal['max_kg']}"
        + (" (changed by this event)." if etype == "goal_change" else " (unchanged)."),
    ]
    if affected.get("committed_review"):
        lines.append("Committed bookings are affected and are flagged for human review; do not try to change them.")
    lines.append("Task: check the current data, re-plan under the new conditions, explain which requests and "
                 "resources are affected, and compare the new plan with the previous one (weight, cost, emissions, "
                 "any shortfall). If a feasible new plan exists, request its execution with execute_plan so the "
                 "human operator can approve it. If no feasible plan exists, explain why and do not request execution.")
    return "\n".join(lines)


def main(argv=None) -> None:
    from bioloop.dashboard_data import dashboard_schema, open_dashboard
    from bioloop.data import load_dataset
    from bioloop.osrm import load_cache, locations

    ap = argparse.ArgumentParser(description="BioLoop AI event worker")
    ap.add_argument("--schema", default="bioloop_events_demo")
    ap.add_argument("--poll", type=float, default=10.0)
    ap.add_argument("--once", action="store_true", help="run a single tick and exit")
    ap.add_argument("--clock", help="ISO datetime for a deterministic report clock (testing), e.g. 2026-12-14T08:00+03:00")
    ap.add_argument("--no-reports", action="store_true")
    ap.add_argument("--time-limit", type=float, default=2.0)
    a = ap.parse_args(argv)
    settings = load_settings()
    schema = dashboard_schema(a.schema)
    conn = open_dashboard(settings, schema)
    fixed = datetime.fromisoformat(a.clock) if a.clock else None
    w = Worker(conn, settings, load_cache(locations(load_dataset())),
               WorkerConfig(schema=schema, poll_s=a.poll, reports=not a.no_reports, time_limit_s=a.time_limit),
               clock=(lambda: fixed) if fixed else None)
    if a.once:
        print(json.dumps(w.tick(), default=str, indent=1))
    else:
        w.run()


if __name__ == "__main__":
    sys.exit(main())
