"""Apply pending SQL migrations to the Supabase Postgres in DATABASE_URL.

Usage: .venv\\Scripts\\python scripts/migrate.py
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bioloop.config import load_settings  # noqa: E402
from bioloop.db import connect, migrate  # noqa: E402

if __name__ == "__main__":
    with connect(load_settings()) as conn:
        applied = migrate(conn)
    print("applied:", applied or "nothing (up to date)")
