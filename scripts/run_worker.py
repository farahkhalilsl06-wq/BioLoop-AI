r"""Run the BioLoop AI event worker (see bioloop/worker.py).

Usage: .venv\Scripts\python scripts/run_worker.py --schema bioloop_events_demo [--poll 10] [--once]
       [--clock 2026-12-14T08:00+03:00] [--no-reports]
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bioloop.worker import main  # noqa: E402

if __name__ == "__main__":
    main()
