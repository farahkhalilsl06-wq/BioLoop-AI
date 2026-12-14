"""REAL SMTP delivery to the project test inbox (no booking involved). Run: pytest -m integration
Delivery must also be confirmed manually by opening the test inbox."""
from datetime import datetime, UTC

import pytest

from bioloop.config import load_settings
from bioloop.notifier import send_email

pytestmark = pytest.mark.integration
S = load_settings()
NEEDED = ("smtp_host", "smtp_user", "smtp_password", "smtp_from", "test_inbox")


@pytest.mark.skipif(not all(getattr(S, n) for n in NEEDED),
                    reason="SMTP not configured in .env (SMTP_HOST/USER/PASSWORD/FROM, TEST_INBOX)")
def test_real_smtp_send_to_test_inbox():
    stamp = datetime.now(UTC).isoformat(timespec="seconds")
    send_email(S, S.test_inbox, f"[BioLoop AI TEST] SMTP check {stamp}",
               "Real SMTP connectivity test from the BioLoop AI test suite. No booking was made.",
               f"bioloop-smtp-check-{stamp.replace(':', '')}")
