import httpx
import pytest

from bioloop import osrm
from bioloop.data import load_dataset
from bioloop.osrm import (Location, OSRMError, coords_hash, fetch_matrix, get_matrix, haversine_matrix, load_cache,
                          locations, parse_table, route_geometry, save_cache)

LOCS = [Location("A", 31.95, 35.93), Location("B", 31.97, 35.90), Location("C", 31.99, 35.99)]


def body(dist=None, dur=None, snaps=(5.0, 5.0, 5.0)):
    return {"code": "Ok",
            "distances": dist or [[0, 1500, 3000], [1600, 0, 2000], [3100, 2100, 0]],
            "durations": dur or [[0, 120, 240], [130, 0, 150], [250, 160, 0]],
            "sources": [{"location": [l.lon, l.lat], "distance": s} for l, s in zip(LOCS, snaps)]}


def test_units_and_index_mapping_asymmetric():
    m = parse_table(LOCS, body(), "http://x")
    assert m.km("A", "B") == 1.5 and m.km("B", "A") == 1.6
    assert m.minutes("A", "C") == 4.0 and m.minutes("C", "B") == pytest.approx(2.67, abs=0.01)
    assert not m.approximate and m.provenance["provider"] == "OSRM"
    with pytest.raises(KeyError):
        m.km("A", "Z")


def test_coordinates_sent_as_lon_lat():
    assert osrm._coord_path(LOCS[:1]) == "35.930000,31.950000"


def test_null_entry_is_unreachable_error():
    d = [[0, None, 3000], [1600, 0, 2000], [3100, 2100, 0]]
    with pytest.raises(OSRMError, match="unreachable"):
        parse_table(LOCS, body(dist=d), "http://x")


def test_far_snap_is_rejected():
    with pytest.raises(OSRMError, match="nearest road"):
        parse_table(LOCS, body(snaps=(5.0, 5000.0, 5.0)), "http://x")


def test_wrong_shape_rejected():
    with pytest.raises(OSRMError, match="shape"):
        parse_table(LOCS, body(dist=[[0, 1], [1, 0]]), "http://x")


def _client(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_fetch_retries_then_fails_on_503(monkeypatch):
    monkeypatch.setattr(osrm.time, "sleep", lambda s: None)
    calls = []

    def handler(req):
        calls.append(req)
        return httpx.Response(503)
    with pytest.raises(OSRMError, match="503"):
        fetch_matrix(LOCS, "http://x", client=_client(handler))
    assert len(calls) == osrm.RETRIES + 1


def test_fetch_timeout_becomes_osrm_error(monkeypatch):
    monkeypatch.setattr(osrm.time, "sleep", lambda s: None)

    def handler(req):
        raise httpx.ReadTimeout("slow", request=req)
    with pytest.raises(OSRMError, match="ReadTimeout"):
        fetch_matrix(LOCS, "http://x", client=_client(handler))


def test_fetch_non_ok_code_is_error():
    def handler(req):
        return httpx.Response(400, json={"code": "InvalidQuery", "message": "bad"})
    with pytest.raises(OSRMError, match="InvalidQuery"):
        fetch_matrix(LOCS, "http://x", client=_client(handler))


def test_fetch_success_requests_both_annotations():
    seen = {}

    def handler(req):
        seen["url"] = str(req.url)
        return httpx.Response(200, json=body())
    m = fetch_matrix(LOCS, "http://x", client=_client(handler))
    assert "annotations=distance%2Cduration" in seen["url"] and m.km("C", "A") == 3.1


def test_cache_roundtrip_and_invalidation(tmp_path):
    p = tmp_path / "m.json"
    save_cache(parse_table(LOCS, body(), "http://x"), p)
    assert load_cache(LOCS, p).km("A", "B") == 1.5
    moved = [LOCS[0], Location("B", 31.971, 35.90), LOCS[2]]
    assert load_cache(moved, p) is None            # coordinates changed -> invalid
    assert coords_hash(moved) != coords_hash(LOCS)


def test_get_matrix_uses_valid_cache_without_network(tmp_path, monkeypatch):
    p = tmp_path / "m.json"
    save_cache(parse_table(LOCS, body(), "http://x"), p)
    monkeypatch.setattr(osrm, "fetch_matrix", lambda *a, **k: pytest.fail("network used"))
    assert get_matrix(LOCS, "http://x", path=p).km("A", "B") == 1.5


def test_haversine_is_labeled_and_never_cached(tmp_path):
    m = haversine_matrix(LOCS)
    assert m.approximate and "NOT road-network" in m.provenance["label"]
    with pytest.raises(OSRMError):
        save_cache(m, tmp_path / "m.json")


def test_route_geometry_returns_lat_lon():
    def handler(req):
        return httpx.Response(200, json={"code": "Ok", "routes": [
            {"distance": 2500, "duration": 300, "geometry": {"coordinates": [[35.9, 31.9], [35.91, 31.95]]}}]})
    g = route_geometry(LOCS[:2], "http://x", client=_client(handler))
    assert g["latlon"][0] == (31.9, 35.9) and g["distance_km"] == 2.5 and g["duration_min"] == 5.0


def test_committed_cache_is_real_and_matches_dataset():
    m = load_cache(locations(load_dataset()))
    assert m is not None, "data/osrm_matrix.json missing or stale: run scripts/fetch_osrm.py"
    assert not m.approximate and m.provenance["provider"] == "OSRM"
    assert m.ids == ("D1", "S1", "S2", "S3", "S4", "S5", "F1", "F2")
    assert all(m.distance_km[i][i] == 0 for i in range(len(m.ids)))
    assert all(x["snap_m"] <= osrm.MAX_SNAP_M for x in m.provenance["locations"])
