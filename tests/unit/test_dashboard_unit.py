"""Offline tests for dashboard helpers: maps, cached road geometry, schema guards (no DB, no network)."""
from datetime import date

import folium
import pytest

from bioloop import dashboard_data as dd
from bioloop.data import load_dataset
from bioloop.db import check_schema
from bioloop.maps import plan_map, route_points
from bioloop.models import Goal
from bioloop.optimizer import optimize
from bioloop.osrm import Location, OSRMError, cached_route_geometry, load_cache, locations

DS = load_dataset()
M = load_cache(locations(DS))


@pytest.fixture(scope="module")
def plan():
    return optimize(DS, M, Goal(service_date=date(2026, 12, 10)), time_limit_s=0.3).plans[0]


def polylines(m: folium.Map) -> list:
    return [ch for ch in m._children.values() if isinstance(ch, folium.PolyLine)]


def test_route_points_include_depot_ordered_sources_facility_and_return(plan):
    for vid, pts in route_points(plan, DS).items():
        route = next(r for r in plan.routes if r.vehicle_id == vid)
        ids = [p.id for p in pts]
        assert ids[0] == ids[-1] == "D1" and ids[-2] == route.facility_id
        assert all(a != b for a, b in zip(ids, ids[1:]))          # consecutive same-source stops collapsed


def test_plan_map_draws_one_colored_road_line_per_vehicle(plan):
    fake = lambda pts, url: {"available": True, "latlon": [(p.lat, p.lon) for p in pts], "distance_km": 10.0,
                             "fetched_at": "t", "cached": True}
    m, status = plan_map(plan, DS, "http://osrm", geometry=fake)
    assert len(polylines(m)) == len(plan.routes)
    assert len({s["color"] for s in status}) == len(plan.routes)
    assert all(s["geometry"] == "OSRM road geometry" for s in status)


def test_unavailable_geometry_draws_no_straight_line(plan):
    m, status = plan_map(plan, DS, "http://osrm", geometry=lambda pts, url: {"available": False, "reason": "down"})
    assert polylines(m) == [] and all(s["geometry"].startswith("UNAVAILABLE") for s in status)


def test_geometry_cache_reuses_and_records_provenance(tmp_path):
    calls = []
    pts = [Location("A", 31.95, 35.93), Location("B", 31.97, 35.90)]

    def fetch(points, url):
        calls.append(1)
        return {"latlon": [(31.95, 35.93), (31.97, 35.90)], "distance_km": 4.2, "duration_min": 7.0}
    p = tmp_path / "geo.json"
    first = cached_route_geometry(pts, "http://osrm", path=p, fetch=fetch)
    second = cached_route_geometry(pts, "http://osrm", path=p, fetch=fetch)
    assert first["available"] and not first["cached"] and second["cached"] and len(calls) == 1
    assert second["provider"] == "OSRM" and second["fetched_at"] and second["approximate"] is False


def test_geometry_failure_is_reported_not_cached(tmp_path):
    def boom(points, url):
        raise OSRMError("OSRM HTTP 503")
    p = tmp_path / "geo.json"
    g = cached_route_geometry([Location("A", 31.9, 35.9), Location("B", 31.91, 35.91)], "http://x", path=p, fetch=boom)
    assert g == {"available": False, "reason": "OSRM HTTP 503"} and not p.exists()


@pytest.mark.parametrize("name", ["public", "bioloop_sandbox", "bioloop_demo_user", "other_schema",
                                  "Bioloop_X", "bioloop_x; drop table plans", 'bioloop_"x"'])
def test_dashboard_refuses_protected_or_invalid_schemas(name):
    with pytest.raises(ValueError):
        dd.dashboard_schema(name)


def test_dashboard_schema_default_and_identifier_check():
    assert dd.dashboard_schema(None) == "bioloop_dashboard"
    assert check_schema("bioloop_dashboard_test") == "bioloop_dashboard_test"
    with pytest.raises(ValueError):
        check_schema("x y")


def test_reset_requires_exact_confirmation_and_default_schema():
    with pytest.raises(PermissionError):
        dd.reset_dashboard(None, "bioloop_dashboard", "reset")
    with pytest.raises(PermissionError):
        dd.reset_dashboard(None, "bioloop_dashboard_test", "RESET bioloop_dashboard")


def test_diesel_price_is_labeled_official_verified():
    d = dd.diesel_price()
    assert d["value"] == 0.9 and d["status"] == "official_verified" and "Petra" in d["note"]
