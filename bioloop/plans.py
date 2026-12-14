"""Plan persistence and human approval decisions.

Approval rules are enforced in the database (migration 003):
- record_decision() binds a decision to the exact plan id, version and canonical plan_hash, and
  refuses stale, rejected, executed or already-decided plans;
- approvals.decided_by must be a human identity ("human:<id>"): agents/workers/services cannot approve;
- any material operational change marks unexecuted plans stale and invalidates their approvals.

Phase 5 integration point: the OpenAI Agents SDK will pause execute_plan with needs_approval=True;
the dashboard shows approval_request(plan) to the operator and calls record_decision() with the
operator's identity. NOTE: native SDK human-in-the-loop is NOT wired yet (Phase 5).
"""
import json

import psycopg

from bioloop.models import Plan

HUMAN_PREFIX = "human:"


class PlanError(RuntimeError):
    def __init__(self, code: str, detail: str = ""):
        super().__init__(f"{code}{': ' + detail if detail else ''}")
        self.code = code


def _db_error(e: psycopg.Error) -> PlanError:
    """'APPROVAL:<code>[:detail]' / 'PLAN:<code>' raised in SQL -> PlanError(code)."""
    msg = getattr(e.diag, "message_primary", None) or str(e)
    prefix, _, rest = msg.partition(":")
    if prefix in ("APPROVAL", "PLAN") and rest:
        code, _, detail = rest.partition(":")
        return PlanError(code.split(" ")[0], detail)
    return PlanError("db_error", type(e).__name__)


def save_plan(conn: psycopg.Connection, plan: Plan, service_date, ops_version: int) -> None:
    """Persist a validated, proposed plan computed from the snapshot with `ops_version`."""
    with conn.transaction():
        current = conn.execute("select version from ops_state where id = 1 for share").fetchone()[0]
        if current != ops_version:
            raise PlanError("stale_plan", f"computed on snapshot {ops_version}, current is {current}")
        conn.execute(
            "insert into plans (id, goal_id, version, alternative, service_date, status, routes, unserved, "
            "metrics, inputs_hash, plan_hash, ops_version) values (%s,%s,%s,%s,%s,'proposed',%s,%s,%s,%s,%s,%s)",
            (plan.id, plan.goal_id, plan.version, plan.alternative, service_date,
             json.dumps([r.model_dump(mode="json") for r in plan.routes]),
             json.dumps([u.model_dump(mode="json") for u in plan.unserved]),
             json.dumps(plan.metrics, default=str), plan.inputs_hash, plan.plan_hash, ops_version))


def get_plan(conn: psycopg.Connection, plan_id: str) -> tuple[Plan, dict]:
    row = conn.execute("select id, goal_id, version, alternative, routes, unserved, metrics, inputs_hash, "
                       "plan_hash, status, service_date, ops_version from plans where id = %s",
                       (plan_id,)).fetchone()
    if row is None:
        raise PlanError("plan_not_found", str(plan_id))
    plan = Plan(id=str(row[0]), goal_id=row[1], version=row[2], alternative=row[3], routes=tuple(row[4]),
                unserved=tuple(row[5]), metrics=row[6], inputs_hash=row[7], plan_hash=row[8])
    return plan, {"status": row[9], "service_date": row[10], "ops_version": row[11]}


def approval_request(plan: Plan) -> dict:
    """What a human must see and confirm (also the payload for the Phase 5 SDK approval UI)."""
    m = plan.metrics
    return {"plan_id": plan.id, "version": plan.version, "plan_hash": plan.plan_hash,
            "alternative": plan.alternative, "collected_kg": m.get("collected_kg"),
            "total_cost_jod": m.get("total_cost_jod"), "transport_kgco2e": m.get("transport_kgco2e"),
            "net_avoided_kgco2e": m.get("net_avoided_kgco2e"),
            "trips": [{"vehicle_id": r.vehicle_id, "facility_id": r.facility_id, "load_kg": r.load_kg,
                       "stops": [s.node for s in r.stops]} for r in plan.routes]}


def record_decision(conn: psycopg.Connection, plan_id: str, version: int, plan_hash: str, decision: str,
                    decided_by: str) -> int:
    """Record a HUMAN decision ('approved' | 'rejected'). Only UI code acting for a person calls this."""
    if decision not in ("approved", "rejected"):
        raise PlanError("invalid_decision", decision)
    if not decided_by.startswith(HUMAN_PREFIX):
        raise PlanError("not_human", "decisions require a human identity 'human:<id>'")
    try:
        with conn.transaction():
            return conn.execute("select record_decision(%s, %s, %s, %s, %s)",
                                (plan_id, version, plan_hash, decision, decided_by)).fetchone()[0]
    except psycopg.Error as e:
        raise _db_error(e) from None
