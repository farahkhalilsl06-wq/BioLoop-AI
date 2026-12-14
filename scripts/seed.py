"""Load the SYNTHETIC dataset from data/ into Supabase Postgres.

Usage:
  .venv\\Scripts\\python scripts/seed.py            # upsert master data
  .venv\\Scripts\\python scripts/seed.py --reset    # also DELETE all plans/bookings/events/logs first
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bioloop.config import load_settings  # noqa: E402
from bioloop.data import load_dataset  # noqa: E402
from bioloop.db import connect, reset_runtime, seed  # noqa: E402

if __name__ == "__main__":
    ds = load_dataset()  # validates before touching the DB
    with connect(load_settings()) as conn:
        if "--reset" in sys.argv:
            reset_runtime(conn)
            print("runtime tables cleared")
        print("row counts:", seed(conn, ds))
