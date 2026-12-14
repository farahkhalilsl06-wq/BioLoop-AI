"""Approval-gated execution of a persisted plan.

Flow: (optional Python pre-check with the road matrix) -> book_plan() in ONE database transaction
(approval binding, snapshot version, row locks, live constraint re-checks, executions/trips/bookings/
request status/outbox row) -> commit -> send the notification from the outbox (best effort).
The transactional guarantees live in SQL (migration 003); Python never books rows itself.
"""
import hashlib
from dataclasses import dataclass, field

import psycopg

from bioloop.config import Settings, redact
from bioloop.db import booked_state, load_snapshot
from bioloop.notifier import process_outbox, render, send_email
from bioloop.osrm import Matrix
from bioloop.plans import get_plan
from bioloop.validation import validate_plan


class BookingError(RuntimeError):
    def __init__(self, code: str, detail: str = "", violations: list | None = None):
        super().__init__(f"{code}{': ' + detail if detail else ''}")
        self.code, self.detail, self.violations = code, detail, violations or []


@dataclass
class ExecutionResult:
    status: str                 # executed | already_executed
    execution_id: int
    trips: int
    bookings: int
    notification_id: int | None
    notification: dict = field(default_factory=dict)


def idempotency_key(plan_id: str, version: int, plan_hash: str) -> str:
    """Deterministic: retrying the same execution reuses the same key."""
    return f"exec:{plan_id}:v{version}:{plan_hash[:16]}"


def request_hash(plan_id: str, version: int, plan_hash: str) -> str:
    return hashlib.sha256(f"{plan_id}|{version}|{plan_hash}".encode()).hexdigest()


def execute_plan(conn: psycopg.Connection, plan_id: str, settings: Settings, *, key: str | None = None,
                 matrix: Matrix | None = None, send: bool = True, sender=send_email) -> ExecutionResult:
    plan, meta = get_plan(conn, plan_id)
    if matrix is not None:   # defense in depth: re-verify travel times / windows with the road matrix
        ds, _ = load_snapshot(conn)
        kg, active = booked_state(conn, meta["service_date"])
        chk = validate_plan(plan, ds, matrix, booked_kg_by_facility=kg, active_booked_ids=active)
        if not chk.ok and meta["status"] != "executed":
            raise BookingError("precheck_failed", ", ".join(v.code for v in chk.violations),
                               [v.model_dump() for v in chk.violations])
    key = key or idempotency_key(plan.id, plan.version, plan.plan_hash)
    subject, body = render(plan)
    try:
        with conn.transaction():
            res = conn.execute("select book_plan(%s, %s, %s, %s, %s, %s)",
                               (plan.id, key, request_hash(plan.id, plan.version, plan.plan_hash),
                                settings.test_inbox, subject, body)).fetchone()[0]
    except psycopg.errors.UniqueViolation as e:
        constraint = e.diag.constraint_name or ""
        code = "idempotency_key_reused" if "idempotency" in constraint else f"conflict:{constraint}"
        raise BookingError(code) from None
    except psycopg.Error as e:
        msg = redact(e.diag.message_primary or str(e), settings)
        if msg.startswith("BOOKING:"):
            code, _, detail = msg[len("BOOKING:"):].partition(":")
            raise BookingError(code, detail) from None
        raise BookingError("db_error", msg) from None

    result = ExecutionResult(res["status"], res["execution_id"], res["trips"], res["bookings"],
                             res.get("notification_id"))
    if send and result.notification_id:
        result.notification = process_outbox(conn, settings, execution_id=result.execution_id, sender=sender)
    return result
