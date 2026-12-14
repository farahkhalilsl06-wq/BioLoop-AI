"""Fetch (or reuse a valid cached) real OSRM road matrix for the synthetic Amman locations.

Usage: .venv\\Scripts\\python scripts/fetch_osrm.py [--refresh]
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bioloop.config import load_settings  # noqa: E402
from bioloop.data import load_dataset  # noqa: E402
from bioloop.osrm import CACHE_PATH, get_matrix, locations  # noqa: E402

if __name__ == "__main__":
    m = get_matrix(locations(load_dataset()), load_settings().osrm_url, refresh="--refresh" in sys.argv)
    p = m.provenance
    print(f"provider={p['provider']} fetched_at={p['fetched_at']} approximate={p['approximate']} cache={CACHE_PATH.name}")
    print("snap distances (m):", {l["id"]: l["snap_m"] for l in p["locations"]})
    print("km matrix:")
    print("      " + " ".join(f"{i:>7}" for i in m.ids))
    for i, row in zip(m.ids, m.distance_km):
        print(f"{i:>5} " + " ".join(f"{v:7.2f}" for v in row))
    print("minutes matrix:")
    for i, row in zip(m.ids, m.duration_min):
        print(f"{i:>5} " + " ".join(f"{v:7.1f}" for v in row))
