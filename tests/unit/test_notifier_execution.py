"""Isolated unit tests: SMTP is MOCKED here (no network). Real SMTP: tests/integration/test_smtp_live.py."""
import smtplib
from datetime import date
from types import SimpleNamespace

import psycopg
import pytest

from bioloop.config import Settings, redact
from bioloop.data import load_dataset
from bioloop.execution import idempotency_key, request_hash
from bioloop.models import Goal
from bioloop.notifier import NotificationError, process_outbox, render, send_email
from bioloop.optimizer import optimize
from bioloop.osrm import load_cache, locations
from bioloop.plans import PlanError, record_decision

S = Settings(smtp_host="smtp.example.test", smtp_port=587, smtp_user="user@example.test",
             smtp_password="FAKE-PW-987", smtp_from="bioloop@example.test", test_inbox="inbox@example.test",
             database_url="postgresql://postgres.ref:DB-SECRET-555@pooler.example:5432/postgres")


class FakeSMTP:
    instances = []

    def __init__(self, host, port, timeout=None, context=None):
        self.calls, self.host, self.port = [], host, port
        FakeSMTP.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def starttls(self, context=None):
        self.calls.append("starttls")

    def login(self, user, pw):
        self.calls.append(("login", user))

    def send_message(self, msg):
        self.calls.append(("send", msg["To"], msg["Message-ID"]))


class NoTLS(FakeSMTP):
    def starttls(self, context=None):
        raise smtplib.SMTPNotSupportedError("STARTTLS extension not supported by server.")


@pytest.fixture(scope="module")
def plan():
    ds = load_dataset()
    return optimize(ds, load_cache(locations(ds)), Goal(service_date=date(2026, 12, 10)), time_limit_s=0.3).plans[0]


def test_render_contains_plan_vehicles_facilities_schedule(plan):
    subject, body = render(plan)
    assert plan.id[:8] in subject and plan.id in body and "TEST ENVIRONMENT" in body
    for r in plan.routes:
        assert f"Vehicle {r.vehicle_id} -> facility {r.facility_id}" in body
    assert "07:00" in body and "depot" in body


def test_send_uses_starttls_and_login_before_sending():
    FakeSMTP.instances.clear()
    send_email(S, "inbox@example.test", "s", "b", "bioloop-notification-1", smtp_class=FakeSMTP)
    calls = FakeSMTP.instances[0].calls
    assert calls[0] == "starttls" and calls[1] == ("login", "user@example.test")
    assert calls[2] == ("send", "inbox@example.test", "<bioloop-notification-1@bioloop.test>")


def test_port_465_uses_implicit_tls():
    FakeSMTP.instances.clear()
    send_email(Settings(**{**S.__dict__, "smtp_port": 465}), "inbox@example.test", "s", "b", "m",
               smtp_ssl_class=FakeSMTP)
    assert FakeSMTP.instances[0].port == 465 and "starttls" not in FakeSMTP.instances[0].calls


def test_no_tls_means_nothing_is_sent():
    NoTLS.instances.clear()
    with pytest.raises(smtplib.SMTPNotSupportedError):
        send_email(S, "inbox@example.test", "s", "b", "m", smtp_class=NoTLS)
    assert not any(c[0] == "send" for c in NoTLS.instances[0].calls if isinstance(c, tuple))


def test_only_the_test_inbox_can_receive():
    with pytest.raises(NotificationError):
        send_email(S, "someone@else.test", "s", "b", "m", smtp_class=FakeSMTP)


def test_missing_smtp_settings_fail_without_values():
    with pytest.raises(RuntimeError, match="SMTP_PASSWORD") as e:
        send_email(Settings(**{**S.__dict__, "smtp_password": ""}), "inbox@example.test", "s", "b", "m")
    assert "FAKE" not in str(e.value)


def test_redaction_masks_every_secret():
    text = ("login user@example.test FAKE-PW-987 failed; db postgresql://postgres.ref:DB-SECRET-555@pooler"
            ".example:5432/postgres pw DB-SECRET-555")
    out = redact(text, S)
    for secret in ("FAKE-PW-987", "DB-SECRET-555", "user@example.test", "postgres.ref"):
        assert secret not in out


def test_outbox_refuses_to_run_inside_an_open_transaction():
    conn = SimpleNamespace(info=SimpleNamespace(transaction_status=psycopg.pq.TransactionStatus.INTRANS))
    with pytest.raises(NotificationError, match="after commit"):
        process_outbox(conn, S)


def test_idempotency_key_is_deterministic_and_plan_bound():
    assert idempotency_key("p1", 1, "a" * 64) == idempotency_key("p1", 1, "a" * 64)
    assert idempotency_key("p1", 1, "a" * 64) != idempotency_key("p1", 2, "a" * 64)
    assert request_hash("p1", 1, "h") != request_hash("p2", 1, "h")


@pytest.mark.parametrize("who", ["agent:bioloop", "worker", "system", "execution-service"])
def test_non_human_decisions_rejected_before_db(who):
    with pytest.raises(PlanError) as e:
        record_decision(None, "p", 1, "h", "approved", who)   # never reaches the DB
    assert e.value.code == "not_human"
