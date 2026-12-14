"""Calls the REAL OSRM server in OSRM_URL. Run: pytest -m integration"""
import pytest

from bioloop.config import load_settings
from bioloop.data import load_dataset
from bioloop.osrm import MAX_SNAP_M, fetch_matrix, load_cache, locations, route_geometry

pytestmark = pytest.mark.integration
URL = load_settings().osrm_url
LOCS = locations(load_dataset())


@pytest.fixture(scope="module")
def live():
    return fetch_matrix(LOCS, URL)   # not written to cache


def test_live_matrix_complete_and_on_roads(live):
    n = len(LOCS)
    assert live.ids == tuple(l.id for l in LOCS) and not live.approximate
    assert all(live.distance_km[i][i] == 0 for i in range(n))
    assert all(0 < live.distance_km[i][j] < 40 and 0 < live.duration_min[i][j] < 60
               for i in range(n) for j in range(n) if i != j)
    assert all(x["snap_m"] <= MAX_SNAP_M for x in live.provenance["locations"])


def test_live_matches_cached_matrix(live):
    cached = load_cache(LOCS)
    assert cached is not None
    for i in range(len(LOCS)):
        for j in range(len(LOCS)):
            assert live.distance_km[i][j] == pytest.approx(cached.distance_km[i][j], rel=0.05, abs=0.2)


def test_live_route_geometry_for_full_trip(live):
    by_id = {l.id: l for l in LOCS}
    trip = [by_id[x] for x in ("D1", "S1", "F1", "D1")]   # depot -> source -> facility -> depot
    g = route_geometry(trip, URL)
    legs = live.km("D1", "S1") + live.km("S1", "F1") + live.km("F1", "D1")
    assert len(g["latlon"]) > 10 and g["distance_km"] == pytest.approx(legs, rel=0.02)
    lat, lon = g["latlon"][0]
    assert 31.8 < lat < 32.1 and 35.8 < lon < 36.1   # (lat, lon) order for Folium
