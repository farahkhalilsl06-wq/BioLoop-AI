"""Load and validate the SYNTHETIC operational dataset from data/ (shared by seed script and tests)."""
import csv
import hashlib
import json
from dataclasses import dataclass
from pathlib import Path

from bioloop.config import DATA_DIR
from bioloop.models import CollectionRequest, Depot, Facility, Source, Vehicle


@dataclass(frozen=True)
class Dataset:
    depot: Depot
    sources: list[Source]
    facilities: list[Facility]
    vehicles: list[Vehicle]
    requests: list[CollectionRequest]


def _csv_rows(path: Path) -> list[dict]:
    with path.open(encoding="utf-8", newline="") as f:
        # Empty CSV cells mean "missing" -> None, so pydantic keeps them as nulls.
        return [{k: (v if v != "" else None) for k, v in row.items()} for row in csv.DictReader(f)]


def load_dataset(data_dir: Path = DATA_DIR) -> Dataset:
    depot_raw = json.loads((data_dir / "depot.json").read_text(encoding="utf-8"))
    depot_raw.pop("synthetic", None)
    facilities_raw = json.loads((data_dir / "facilities.json").read_text(encoding="utf-8"))["facilities"]
    requests = []
    for row in _csv_rows(data_dir / "requests.csv"):
        row["note"] = row["note"] or ""
        requests.append(CollectionRequest(**row))
    ds = Dataset(
        depot=Depot(**depot_raw),
        sources=[Source(**r) for r in _csv_rows(data_dir / "sources.csv")],
        facilities=[Facility(**f) for f in facilities_raw],
        vehicles=[Vehicle(**r) for r in _csv_rows(data_dir / "vehicles.csv")],
        requests=requests,
    )
    check_consistency(ds)
    return ds


def dataset_hash(ds: Dataset) -> str:
    """Stable hash of all operational inputs; a plan computed from other inputs is stale."""
    payload = [ds.depot.model_dump(mode="json"),
               *[x.model_dump(mode="json") for x in (*ds.sources, *ds.facilities, *ds.vehicles, *ds.requests)]]
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def check_consistency(ds: Dataset) -> None:
    """Referential and uniqueness checks; raises ValueError on the first problem."""
    for name, items in (("source", ds.sources), ("facility", ds.facilities),
                        ("vehicle", ds.vehicles), ("request", ds.requests)):
        ids = [i.id for i in items]
        if len(ids) != len(set(ids)):
            raise ValueError(f"duplicate {name} ids")
    source_ids = {s.id for s in ds.sources}
    for r in ds.requests:
        if r.source_id not in source_ids:
            raise ValueError(f"request {r.id} references unknown source {r.source_id}")
    for v in ds.vehicles:
        if v.depot_id != ds.depot.id:
            raise ValueError(f"vehicle {v.id} references unknown depot {v.depot_id}")
