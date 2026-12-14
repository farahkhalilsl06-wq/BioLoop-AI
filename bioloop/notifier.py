"""SMTP notifications through a transactional outbox.

- Outbox rows are created inside the booking transaction (book_plan). Email is sent only after commit.
- process_outbox() claims rows with claim_notifications() (FOR UPDATE SKIP LOCKED), so concurrent
  workers never take the same row; failures are recorded and retried without touching bookings.
- Delivery is AT-LEAST-ONCE, not exactly-once: if the process dies after the SMTP server accepted a
  message but before the row is marked 'sent', the lease expires and the message is re-sent. Each
  message carries a stable Message-ID (bioloop-notification-<id>) so duplicates are recognisable.
- Only the configured project test inbox (TEST_INBOX) may receive messages.
"""
import smtplib
import ssl
from email.message import EmailMessage
from typing import Callable

import psycopg

from bioloop.config import Settings, redact
from bioloop.models import Plan

MAX_ATTEMPTS = 5
LEASE_SECONDS = 300


class NotificationError(RuntimeError):
    pass


def render(plan: Plan) -> tuple[str, str]:
    """Subject and plain-text body for a booked plan."""
    m = plan.metrics
    lines = [
        "BioLoop AI - collection plan booked (TEST ENVIRONMENT, synthetic data)",
        "",
        f"Plan ID: {plan.id} (version {plan.version}, {plan.alternative})",
        f"Collected weight (planned): {m.get('collected_kg', 0):.0f} kg in {m.get('requests_served', 0)} requests",
        f"Distance: {m.get('distance_km', 0):.2f} km | Cost: {m.get('total_cost_jod', 0):.2f} JOD | "
        f"Transport CO2: {m.get('transport_kgco2e', 0):.2f} kg",
        "",
    ]
    for r in plan.routes:
        lines.append(f"Vehicle {r.vehicle_id} -> facility {r.facility_id}: {r.load_kg:.0f} kg, {r.distance_km:.2f} km")
        for s in r.stops:
            lines.append(f"  {s.arrival_min // 60:02d}:{s.arrival_min % 60:02d}  {s.kind:<8} {s.node}")
    lines += ["", "Planned estimates only; recovered weight is counted after receipt."]
    return f"[BioLoop AI TEST] Plan {plan.id[:8]} booked: {m.get('collected_kg', 0):.0f} kg", "\n".join(lines)


def send_email(settings: Settings, to: str, subject: str, body: str, message_id: str,
               smtp_class=smtplib.SMTP, smtp_ssl_class=smtplib.SMTP_SSL) -> None:
    """Send one message over an authenticated, encrypted connection (STARTTLS on 587, TLS on 465)."""
    settings.require("smtp_host", "smtp_user", "smtp_password", "smtp_from", "test_inbox")
    if to != settings.test_inbox:
        raise NotificationError("refusing to send outside the configured test inbox")
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = settings.smtp_from, to, subject
    msg["Message-ID"] = f"<{message_id}@bioloop.test>"
    msg.set_content(body)
    ctx = ssl.create_default_context()
    if settings.smtp_port == 465:
        with smtp_ssl_class(settings.smtp_host, 465, timeout=30, context=ctx) as smtp:
            smtp.login(settings.smtp_user, settings.smtp_password)
            smtp.send_message(msg)
    else:
        with smtp_class(settings.smtp_host, settings.smtp_port, timeout=30) as smtp:
            smtp.starttls(context=ctx)   # raises if the server cannot encrypt -> nothing is sent in clear
            smtp.login(settings.smtp_user, settings.smtp_password)
            smtp.send_message(msg)


def process_outbox(conn: psycopg.Connection, settings: Settings, *, execution_id: int | None = None,
                   limit: int = 10, sender: Callable = send_email) -> dict:
    """Claim and send pending/failed notifications. Never creates or changes bookings."""
    if conn.info.transaction_status != psycopg.pq.TransactionStatus.IDLE:
        raise NotificationError("process_outbox must run outside any open transaction (send only after commit)")
    with conn.transaction():
        claimed = conn.execute("select id, to_email, subject, body from claim_notifications(%s, %s, %s, %s)",
                               (limit, LEASE_SECONDS, MAX_ATTEMPTS, execution_id)).fetchall()
    result = {"claimed": len(claimed), "sent": 0, "failed": 0, "errors": []}
    for nid, to, subject, body in claimed:
        try:
            sender(settings, to, subject, body, f"bioloop-notification-{nid}")
        except Exception as e:  # noqa: BLE001 - any SMTP/network/config failure is recorded, not raised
            err = redact(f"{type(e).__name__}: {e}", settings)[:500]
            with conn.transaction():
                conn.execute("update notifications set status = 'failed', last_error = %s where id = %s",
                             (err, nid))
            result["failed"] += 1
            result["errors"].append({"notification_id": nid, "error": err})
        else:
            with conn.transaction():
                conn.execute("update notifications set status = 'sent', sent_at = now(), last_error = null "
                             "where id = %s", (nid,))
            result["sent"] += 1
    return result
