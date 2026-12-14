"""Road-network distance/duration matrices and route geometry from OSRM (OpenStreetMap data).

Rules:
- Real road matrices come only from OSRM. They are cached with provenance and are reused only
  while the coordinates are identical (coords_hash).
- Failures raise OSRMError. There is NO silent fallback to straight-line distances.
- haversine_matrix() exists for explicitly labeled offline tests / degraded simulation only;
  its result carries approximate=True and is never written to the road-network cache.
"""
import hashlib
import json
import math
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import httpx

from bioloop.config import DATA_DIR
from bioloop.data import Dataset

CACHE_PATH = DATA_DIR / "osrm_matrix.json"
MAX_SNAP_M = 300.0   # a point farther than this from any road is treated as unreachable
RETRIES = 2


class OSRMError(RuntimeError):
    pass


@dataclass(frozen=True)
class Location:
    id: str
    lat: float
    lon: float


@dataclass(frozen=True)
class Matrix:
    ids: tuple[str, ...]
    distance_km: tuple[tuple[float, ...], ...]
    duration_min: tuple[tuple[float, ...], ...]
    provenance: dict

    @property
    def approximate(self) -> bool:
        return bool(self.provenance.get("approximate"))

    def _ix(self, a: str, b: str) -> tuple[int, int]:
        try:
            return self.ids.index(a), self.ids.index(b)
        except ValueError as e:
            raise KeyError(f"location not in matrix: {e}") from None

    def km(self, a: str, b: str) -> float:
        i, j = self._ix(a, b)
        return self.distance_km[i][j]

    def minutes(self, a: str, b: str) -> float:
        i, j = self._ix(a, b)
        return self.duration_min[i][j]


def locations(ds: Dataset) -> list[Location]:
    """Matrix nodes in fixed order: depot, sources, facilities (requests use their source location)."""
    return [Location(ds.depot.id, ds.depot.lat, ds.depot.lon),
            *[Location(s.id, s.lat, s.lon) for s in ds.sources],
            *[Location(f.id, f.lat, f.lon) for f in ds.facilities]]


def coords_hash(locs: list[Location]) -> str:
    raw = json.dumps([[l.id, round(l.lat, 6), round(l.lon, 6)] for l in locs])
    return hashlib.sha256(raw.encode()).hexdigest()


def _coord_path(locs: list[Location]) -> str:
    return ";".join(f"{l.lon:.6f},{l.lat:.6f}" for l in locs)  # OSRM expects lon,lat


def _get(url: str, params: dict, timeout: float, client: httpx.Client | None) -> dict:
    last = None
    for attempt in range(RETRIES + 1):
        try:
            r = (client or httpx).get(url, params=params, timeout=timeout)
            if r.status_code in (429, 500, 502, 503, 504):
                last = OSRMError(f"OSRM HTTP {r.status_code}")
            else:
                body = r.json()
                if r.status_code != 200 or body.get("code") != "Ok":
                    raise OSRMError(f"OSRM error: HTTP {r.status_code}, code={body.get('code')}, "
                                    f"message={body.get('message')}")
                return body
        except (httpx.TimeoutException, httpx.TransportError) as e:
            last = OSRMError(f"OSRM request failed: {type(e).__name__}")
        except ValueError:
            raise OSRMError("OSRM returned a non-JSON response") from None
        if attempt < RETRIES:
            time.sleep(1.5 * (attempt + 1))
    raise last


def parse_table(locs: list[Location], body: dict, base_url: str) -> Matrix:
    """Turn an OSRM /table response into a Matrix; reject nulls and far-off snaps."""
    dist, dur = body.get("distances"), body.get("durations")
    n = len(locs)
    if not dist or not dur or len(dist) != n or any(len(row) != n for row in (*dist, *dur)):
        raise OSRMError("OSRM table response is missing distances/durations or has wrong shape")
    nulls = [(locs[i].id, locs[j].id) for i in range(n) for j in range(n)
             if dist[i][j] is None or dur[i][j] is None]
    if nulls:
        raise OSRMError(f"unreachable pairs (null in matrix): {nulls}")
    snapped = []
    for loc, wp in zip(locs, body["sources"]):
        snap_m = float(wp.get("distance") or 0.0)
        if snap_m > MAX_SNAP_M:
            raise OSRMError(f"location {loc.id} is {snap_m:.0f} m from the nearest road (max {MAX_SNAP_M:.0f} m)")
        snapped.append({"id": loc.id, "lat": loc.lat, "lon": loc.lon, "snapped_lon": wp["location"][0],
                        "snapped_lat": wp["location"][1], "snap_m": round(snap_m, 1)})
    return Matrix(
        ids=tuple(l.id for l in locs),
        distance_km=tuple(tuple(round(v / 1000.0, 3) for v in row) for row in dist),
        duration_min=tuple(tuple(round(v / 60.0, 2) for v in row) for row in dur),
        provenance={"provider": "OSRM", "data": "OpenStreetMap road network", "base_url": base_url,
                    "profile": "driving", "fetched_at": datetime.now(UTC).isoformat(timespec="seconds"),
                    "approximate": False, "coords_hash": coords_hash(locs), "locations": snapped,
                    "notes": "Durations are OSRM free-flow estimates (no live traffic)."},
    )


def fetch_matrix(locs: list[Location], base_url: str, timeout: float = 20.0,
                 client: httpx.Client | None = None) -> Matrix:
    url = f"{base_url.rstrip('/')}/table/v1/driving/{_coord_path(locs)}"
    return parse_table(locs, _get(url, {"annotations": "distance,duration"}, timeout, client), base_url)


def save_cache(m: Matrix, path: Path = CACHE_PATH) -> None:
    if m.approximate:
        raise OSRMError("refusing to cache an approximate matrix as road-network data")
    path.write_text(json.dumps({"ids": m.ids, "distance_km": m.distance_km, "duration_min": m.duration_min,
                                "provenance": m.provenance}, indent=1), encoding="utf-8")


def load_cache(locs: list[Location], path: Path = CACHE_PATH) -> Matrix | None:
    """Cached road matrix if it exists and matches the current coordinates exactly, else None."""
    if not path.exists():
        return None
    raw = json.loads(path.read_text(encoding="utf-8"))
    prov = raw["provenance"]
    if prov.get("approximate") or prov.get("coords_hash") != coords_hash(locs) \
            or tuple(raw["ids"]) != tuple(l.id for l in locs):
        return None
    return Matrix(tuple(raw["ids"]), tuple(map(tuple, raw["distance_km"])),
                  tuple(map(tuple, raw["duration_min"])), prov)


def get_matrix(locs: list[Location], base_url: str, refresh: bool = False, path: Path = CACHE_PATH) -> Matrix:
    """Valid cached road matrix, or a fresh OSRM fetch (then cached). Raises OSRMError on failure."""
    if not refresh and (cached := load_cache(locs, path)):
        return cached
    m = fetch_matrix(locs, base_url)
    save_cache(m, path)
    return m


def haversine_matrix(locs: list[Location], detour: float = 1.3, speed_kmh: float = 30.0) -> Matrix:
    """APPROXIMATE straight-line x detour matrix. Offline tests / degraded simulation ONLY."""
    def hav(a: Location, b: Location) -> float:
        p1, p2 = math.radians(a.lat), math.radians(b.lat)
        h = (math.sin((p2 - p1) / 2) ** 2
             + math.cos(p1) * math.cos(p2) * math.sin(math.radians(b.lon - a.lon) / 2) ** 2)
        return 2 * 6371.0088 * math.asin(math.sqrt(h))
    km = [[round(hav(a, b) * detour, 3) for b in locs] for a in locs]
    return Matrix(
        ids=tuple(l.id for l in locs),
        distance_km=tuple(map(tuple, km)),
        duration_min=tuple(tuple(round(d / speed_kmh * 60, 2) for d in row) for row in km),
        provenance={"provider": "haversine-approximation", "approximate": True,
                    "label": "APPROXIMATE - NOT road-network distances", "detour_factor": detour,
                    "speed_kmh": speed_kmh, "coords_hash": coords_hash(locs)},
    )


def route_geometry(points: list[Location], base_url: str, timeout: float = 20.0,
                   client: httpx.Client | None = None) -> dict:
    """Road polyline for an ordered stop list (for Folium): [(lat, lon), ...], km, minutes."""
    url = f"{base_url.rstrip('/')}/route/v1/driving/{_coord_path(points)}"
    body = _get(url, {"overview": "full", "geometries": "geojson"}, timeout, client)
    route = body["routes"][0]
    return {"latlon": [(lat, lon) for lon, lat in route["geometry"]["coordinates"]],
            "distance_km": round(route["distance"] / 1000.0, 3),
            "duration_min": round(route["duration"] / 60.0, 2), "provider": "OSRM", "approximate": False}


GEOMETRY_CACHE = DATA_DIR / "route_geometry_cache.json"


def cached_route_geometry(points: list[Location], base_url: str, path: Path = GEOMETRY_CACHE,
                          fetch=route_geometry) -> dict:
    """Road polyline for an ordered stop list, cached per exact coordinate sequence with provenance.
    Returns {"available": False, "reason": ...} when OSRM is unreachable: callers must then NOT draw
    a line (a straight line is never presented as a road route)."""
    key = hashlib.sha256(json.dumps([[round(p.lat, 6), round(p.lon, 6)] for p in points]).encode()).hexdigest()
    cache = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    if key in cache:
        return {**cache[key], "available": True, "cached": True}
    try:
        g = fetch(points, base_url)
    except OSRMError as e:
        return {"available": False, "reason": str(e)}
    entry = {"latlon": g["latlon"], "distance_km": g["distance_km"], "duration_min": g["duration_min"],
             "provider": "OSRM", "base_url": base_url, "approximate": False,
             "fetched_at": datetime.now(UTC).isoformat(timespec="seconds"), "stops": [p.id for p in points]}
    cache[key] = entry
    path.write_text(json.dumps(cache), encoding="utf-8")
    return {**entry, "available": True, "cached": False}
