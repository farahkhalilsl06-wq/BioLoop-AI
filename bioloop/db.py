"""Postgres (Supabase) access via psycopg: connection, migrations, seeding."""
from pathlib import Path

from decimal import Decimal

import re

import psycopg
from psycopg import sql

from bioloop.config import MIGRATIONS_DIR, Settings, redact
from bioloop.data import Dataset
from bioloop.models import CollectionRequest, Depot, Facility, Source, Vehicle

# Tables holding runtime state (cleared by reset_runtime); master data is upserted by seed.
RUNTIME_TABLES = ["agent_logs", "agent_runs", "notifications", "bookings", "trips",
                  "executions", "approvals", "plans", "events", "reports"]


SCHEMA_RE = re.compile(r"[a-z][a-z0-9_]{0,62}")


def check_schema(name: str) -> str:
    """Only plain lower-case identifiers are accepted as schema names (quoted with sql.Identifier)."""
    if not isinstance(name, str) or not SCHEMA_RE.fullmatch(name):
        raise ValueError("invalid schema name")
    return name


def connect(settings: Settings, schema: str | None = None) -> psycopg.Connection:
    """Encrypted connection. `schema` pins search_path (used for the isolated integration-test schema)."""
    settings.require("database_url")
    try:
        # prepare_threshold=None: Supabase poolers do not support server-side prepared statements.
        # sslmode=require: refuse any unencrypted connection (overrides the URL's sslmode).
        # autocommit=True: every `with conn.transaction()` is a real top-level transaction that is
        # committed when the block exits (never a savepoint inside a caller's implicit transaction).
        conn = psycopg.connect(settings.database_url, prepare_threshold=None, connect_timeout=15, sslmode="require",
                               autocommit=True)
    except psycopg.Error as e:
        raise RuntimeError(f"database connection failed: {redact(str(e), settings)}") from None
    if schema:
        conn.execute(sql.SQL("set search_path to {}").format(sql.Identifier(check_schema(schema))))
    return conn


def load_snapshot(conn: psycopg.Connection) -> tuple[Dataset, int]:
    """Operational data + ops_version read from ONE consistent snapshot (repeatable read).
    Inside a caller's open transaction it reads within that transaction instead."""
    own = conn.info.transaction_status == psycopg.pq.TransactionStatus.IDLE
    with conn.transaction():
        if own:
            conn.execute("set transaction isolation level repeatable read, read only")
        ops = conn.execute("select version from ops_state where id = 1").fetchone()[0]

        def rows(sql):
            cur = conn.execute(sql)
            cols = [c.name for c in cur.description]
            return [{k: (float(v) if isinstance(v, Decimal) else v) for k, v in zip(cols, r)} for r in cur]
        depot = rows("select id, name, lat, lon from depots order by id")[0]
        ds = Dataset(
            depot=Depot(**depot),
            sources=[Source(**r) for r in rows("select id, name, kind, area, lat, lon, open_from, open_to "
                                               "from sources order by id")],
            facilities=[Facility(**{**r, "accepted_types": tuple(r["accepted_types"])}) for r in rows(
                "select id, name, lat, lon, capacity_kg_day, accepted_types, receive_from, receive_to, unload_min "
                "from facilities order by id")],
            vehicles=[Vehicle(**r) for r in rows(
                "select id, name, depot_id, capacity_kg, fuel_l_per_100km, fixed_cost_jod_per_trip, "
                "variable_cost_jod_per_km, shift_start, shift_end, status from vehicles order by id")],
            requests=[CollectionRequest(**r) for r in rows(
                "select id, source_id, service_date, waste_type, weight_kg, sorted, contaminated, window_start, "
                "window_end, service_min, status, note from requests order by id")],
        )
    return ds, ops


def booked_state(conn: psycopg.Connection, service_date) -> tuple[dict[str, float], frozenset[str]]:
    """Facility kg already booked for the day and request ids with an active booking."""
    kg = {r[0]: float(r[1]) for r in conn.execute(
        "select facility_id, sum(load_kg) from trips where service_date = %s and status <> 'cancelled' "
        "group by facility_id", (service_date,))}
    ids = frozenset(r[0] for r in conn.execute("select request_id from bookings where status <> 'cancelled'"))
    return kg, ids


def pending_migrations(conn: psycopg.Connection, migrations_dir: Path = MIGRATIONS_DIR) -> list[Path]:
    conn.execute("create table if not exists schema_migrations "
                 "(name text primary key, applied_at timestamptz not null default now())")
    applied = {r[0] for r in conn.execute("select name from schema_migrations")}
    return [p for p in sorted(migrations_dir.glob("*.sql")) if p.name not in applied]


def migrate(conn: psycopg.Connection, migrations_dir: Path = MIGRATIONS_DIR) -> list[str]:
    """Apply each pending migration in its own transaction. Returns applied names."""
    done = []
    for path in pending_migrations(conn, migrations_dir):
        with conn.transaction():
            conn.execute(path.read_text(encoding="utf-8"))
            conn.execute("insert into schema_migrations (name) values (%s)", (path.name,))
        done.append(path.name)
    return done


def _upsert(conn: psycopg.Connection, table: str, rows: list[dict]) -> None:
    if not rows:
        return
    cols = list(rows[0])
    updates = ", ".join(f"{c} = excluded.{c}" for c in cols if c != "id")
    sql = (f"insert into {table} ({', '.join(cols)}) values ({', '.join(['%s'] * len(cols))}) "
           f"on conflict (id) do update set {updates}")
    with conn.cursor() as cur:
        cur.executemany(sql, [tuple(r[c] for c in cols) for r in rows])


def reset_runtime(conn: psycopg.Connection) -> None:
    """Destructive: deletes plans, approvals, bookings, events, logs, reports."""
    conn.execute(f"truncate {', '.join(RUNTIME_TABLES)} restart identity cascade")


def seed(conn: psycopg.Connection, ds: Dataset) -> dict[str, int]:
    """Upsert the synthetic master data in one transaction. Returns row counts."""
    with conn.transaction():
        _upsert(conn, "depots", [ds.depot.model_dump()])
        _upsert(conn, "sources", [s.model_dump() for s in ds.sources])
        _upsert(conn, "facilities", [{**f.model_dump(), "accepted_types": [str(t) for t in f.accepted_types]}
                                     for f in ds.facilities])
        _upsert(conn, "vehicles", [{**v.model_dump(), "status": str(v.status)} for v in ds.vehicles])
        _upsert(conn, "requests", [{**r.model_dump(), "waste_type": str(r.waste_type), "status": str(r.status)}
                                   for r in ds.requests])
    return {t: conn.execute(f"select count(*) from {t}").fetchone()[0]
            for t in ("depots", "sources", "facilities", "vehicles", "requests")}
