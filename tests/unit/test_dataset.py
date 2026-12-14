import json
import shutil

import pytest

from bioloop.config import DATA_DIR, MIGRATIONS_DIR
from bioloop.data import load_dataset
from bioloop.db import RUNTIME_TABLES
from bioloop.models import INELIGIBLE_TYPES

# Rough bounding box of Amman city.
AMMAN = dict(lat=(31.85, 32.05), lon=(35.80, 36.05))


@pytest.fixture(scope="module")
def ds():
    return load_dataset()


def test_proposal_sizes(ds):
    assert (len(ds.sources), len(ds.facilities), len(ds.vehicles), len(ds.requests)) == (5, 2, 2, 20)


def test_vehicles_differ(ds):
    v1, v2 = ds.vehicles
    assert v1.capacity_kg != v2.capacity_kg and v1.fuel_l_per_100km != v2.fuel_l_per_100km


def test_all_locations_inside_amman(ds):
    for p in [ds.depot, *ds.sources, *ds.facilities]:
        assert AMMAN["lat"][0] < p.lat < AMMAN["lat"][1] and AMMAN["lon"][0] < p.lon < AMMAN["lon"][1], p.id


def test_everything_labeled_synthetic(ds):
    assert all(x.name.startswith("Synthetic") for x in [ds.depot, *ds.sources, *ds.facilities, *ds.vehicles])


def test_failure_scenarios_present(ds):
    assert any(r.weight_kg is None for r in ds.requests)
    assert any(r.sorted is None for r in ds.requests)
    assert any(r.contaminated for r in ds.requests)
    assert any(r.waste_type in INELIGIBLE_TYPES for r in ds.requests)
    latest_shift_end = max(v.shift_end for v in ds.vehicles)
    assert any(r.window_start >= latest_shift_end for r in ds.requests)


def test_clean_requests_make_800kg_goal_feasible_but_not_trivial(ds):
    clean = [r for r in ds.requests if r.weight_kg and r.sorted and not r.contaminated
             and r.waste_type not in INELIGIBLE_TYPES]
    accepted = {t for f in ds.facilities for t in f.accepted_types}
    assert all(r.waste_type in accepted for r in clean)
    total = sum(r.weight_kg for r in clean)
    capacity = sum(v.capacity_kg for v in ds.vehicles)
    assert total >= 800 and capacity >= 800
    assert total > capacity  # optimizer must choose; not everything fits


def test_bad_reference_is_rejected(tmp_path):
    shutil.copytree(DATA_DIR, tmp_path, dirs_exist_ok=True)
    p = tmp_path / "requests.csv"
    p.write_text(p.read_text(encoding="utf-8").replace("R01,S1,", "R01,S9,"), encoding="utf-8")
    with pytest.raises(ValueError, match="unknown source"):
        load_dataset(tmp_path)


def test_emission_factors_documented():
    ef = json.loads((DATA_DIR / "emission_factors.json").read_text(encoding="utf-8"))
    for f in [*ef["factors"].values(), *ef["economics"].values()]:
        assert {"value", "unit", "source", "status"} <= f.keys()
    assert ef["units"]["kg_per_short_ton"] == 907.185


def test_migration_defines_all_tables_and_safety_constraints():
    sql = (MIGRATIONS_DIR / "001_schema.sql").read_text(encoding="utf-8")
    for t in [*RUNTIME_TABLES, "depots", "sources", "facilities", "vehicles", "requests"]:
        assert f"create table {t} (" in sql, t
    for name in ["bookings_one_active_per_request", "trips_one_active_per_vehicle_day",
                 "approvals_one_valid_per_plan", "idempotency_key text not null unique"]:
        assert name in sql


def test_every_table_has_rls_enabled():
    import re
    tables = re.findall(r"create table (\w+) \(", (MIGRATIONS_DIR / "001_schema.sql").read_text(encoding="utf-8"))
    rls = (MIGRATIONS_DIR / "002_enable_rls.sql").read_text(encoding="utf-8")
    for t in [*tables, "schema_migrations"]:
        assert re.search(rf"alter table {t}\s+enable row level security", rls), t
