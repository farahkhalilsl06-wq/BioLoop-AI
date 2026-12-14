"""Runs against the REAL Supabase Postgres in .env. Run: pytest -m integration"""
import pytest

from bioloop.config import load_settings
from bioloop.data import load_dataset
from bioloop.db import connect, migrate, seed

pytestmark = pytest.mark.integration


@pytest.fixture(scope="module")
def conn():
    settings = load_settings()
    if not settings.database_url:
        pytest.skip("DATABASE_URL not configured")
    with connect(settings) as c:
        migrate(c)
        c.commit()
        yield c


def test_seed_counts(conn):
    counts = seed(conn, load_dataset())
    conn.commit()
    assert counts == {"depots": 1, "sources": 5, "facilities": 2, "vehicles": 2, "requests": 20}
# Duplicate booking / trip / approval constraints: see test_execution.py (isolated schema).
