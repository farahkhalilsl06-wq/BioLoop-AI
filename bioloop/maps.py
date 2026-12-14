"""Folium maps for the dashboard (synthetic locations on the real Amman road network).

Routes are drawn ONLY from OSRM road geometry (cached with provenance). If geometry is unavailable the
route is listed as unavailable and no line is drawn: straight lines are never shown as roads.
"""
import folium

from bioloop.data import Dataset
from bioloop.models import Plan
from bioloop.osrm import Location, cached_route_geometry

VEHICLE_COLORS = ["#1d4ed8", "#c2410c", "#7e22ce", "#0e7490", "#be123c"]
AMMAN_CENTER = (31.965, 35.93)


def _base_map() -> folium.Map:
    return folium.Map(location=AMMAN_CENTER, zoom_start=12, tiles="OpenStreetMap", control_scale=True)


def _locations(ds: Dataset) -> dict[str, Location]:
    return {ds.depot.id: Location(ds.depot.id, ds.depot.lat, ds.depot.lon),
            **{s.id: Location(s.id, s.lat, s.lon) for s in ds.sources},
            **{f.id: Location(f.id, f.lat, f.lon) for f in ds.facilities}}


def _site_markers(m: folium.Map, ds: Dataset, stop_labels: dict[str, list[str]] | None = None) -> None:
    stop_labels = stop_labels or {}
    folium.Marker((ds.depot.lat, ds.depot.lon), tooltip=f"Depot {ds.depot.id} (synthetic)",
                  icon=folium.Icon(color="blue", icon="home")).add_to(m)
    for s in ds.sources:
        extra = "<br>".join(stop_labels.get(s.id, []))
        folium.CircleMarker((s.lat, s.lon), radius=8, color="#15803d", fill=True, fill_opacity=0.85,
                            tooltip=f"Source {s.id}: {s.name} ({s.area}) - synthetic",
                            popup=folium.Popup(f"<b>{s.id}</b> {s.name}<br>{extra}", max_width=260)).add_to(m)
    for f in ds.facilities:
        folium.Marker((f.lat, f.lon), tooltip=f"Composting facility {f.id} (synthetic), {f.capacity_kg_day:.0f} kg/day",
                      icon=folium.Icon(color="darkgreen", icon="leaf")).add_to(m)


def operations_map(ds: Dataset) -> folium.Map:
    m = _base_map()
    _site_markers(m, ds)
    return m


def route_points(plan: Plan, ds: Dataset) -> dict[str, list[Location]]:
    """Ordered road waypoints per vehicle: depot -> sources in stop order -> facility -> depot."""
    locs = _locations(ds)
    src_of = {r.id: r.source_id for r in ds.requests}
    out = {}
    for r in plan.routes:
        seq = [ds.depot.id]
        for s in r.stops:
            if s.kind == "pickup":
                node = src_of.get(s.node)
                if node and node != seq[-1]:
                    seq.append(node)
        seq += [r.facility_id, ds.depot.id]
        out[r.vehicle_id] = [locs[x] for x in seq]
    return out


def plan_map(plan: Plan, ds: Dataset, osrm_url: str, geometry=cached_route_geometry) -> tuple[folium.Map, list[dict]]:
    """Map with one colored road route per vehicle. Returns the map and per-route geometry status."""
    m = _base_map()
    src_of = {r.id: r.source_id for r in ds.requests}
    labels: dict[str, list[str]] = {}
    status = []
    for i, (vid, pts) in enumerate(route_points(plan, ds).items()):
        color = VEHICLE_COLORS[i % len(VEHICLE_COLORS)]
        route = next(r for r in plan.routes if r.vehicle_id == vid)
        for n, s in enumerate([s for s in route.stops if s.kind == "pickup"], start=1):
            labels.setdefault(src_of.get(s.node, "?"), []).append(
                f"{vid} stop {n}: {s.node} at {s.arrival_min // 60:02d}:{s.arrival_min % 60:02d}")
        g = geometry(pts, osrm_url)
        if g.get("available"):
            folium.PolyLine(g["latlon"], color=color, weight=5, opacity=0.8,
                            tooltip=f"{vid} -> {route.facility_id} -> depot ({g['distance_km']:.1f} km road, OSRM)"
                            ).add_to(m)
        status.append({"vehicle": vid, "facility": route.facility_id, "color": color,
                       "waypoints": " > ".join(p.id for p in pts), "geometry": "OSRM road geometry"
                       if g.get("available") else "UNAVAILABLE (no line drawn)",
                       "road_km": g.get("distance_km"), "fetched_at": g.get("fetched_at"),
                       "cached": g.get("cached"), "reason": g.get("reason")})
    _site_markers(m, ds, labels)
    return m, status
