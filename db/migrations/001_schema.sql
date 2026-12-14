-- BioLoop AI core schema. All operational rows are SYNTHETIC test data.
-- Safety-critical invariants are enforced here, not only in Python:
--   * one active booking per request            (bookings_one_active_per_request)
--   * one active trip per vehicle per day       (trips_one_active_per_vehicle_day; MVP = one trip/vehicle/day)
--   * one execution per plan and per idempotency key
--   * one valid approval per plan, bound to the exact plan_hash
-- Facility capacity overbooking is prevented in the booking transaction (migration 003, Phase 4)
-- by locking the facility row (SELECT ... FOR UPDATE) and re-checking remaining capacity.

create table depots (
    id   text primary key,
    name text not null,
    lat  double precision not null,
    lon  double precision not null
);

create table sources (
    id        text primary key,
    name      text not null,
    kind      text not null check (kind in ('market', 'restaurant', 'hotel')),
    area      text not null,
    lat       double precision not null,
    lon       double precision not null,
    open_from time not null,
    open_to   time not null check (open_from < open_to)
);

create table facilities (
    id              text primary key,
    name            text not null,
    lat             double precision not null,
    lon             double precision not null,
    capacity_kg_day numeric(10,2) not null check (capacity_kg_day >= 0),
    accepted_types  text[] not null,
    receive_from    time not null,
    receive_to      time not null check (receive_from < receive_to),
    unload_min      integer not null check (unload_min >= 0),
    updated_at      timestamptz not null default now()
);

create table vehicles (
    id                       text primary key,
    name                     text not null,
    depot_id                 text not null references depots(id),
    capacity_kg              numeric(10,2) not null check (capacity_kg > 0),
    fuel_l_per_100km         numeric(6,2) not null check (fuel_l_per_100km > 0),
    fixed_cost_jod_per_trip  numeric(8,3) not null check (fixed_cost_jod_per_trip >= 0),
    variable_cost_jod_per_km numeric(8,4) not null check (variable_cost_jod_per_km >= 0),
    shift_start              time not null,
    shift_end                time not null check (shift_start < shift_end),
    status                   text not null default 'available' check (status in ('available', 'broken')),
    updated_at               timestamptz not null default now()
);

create table requests (
    id           text primary key,
    source_id    text not null references sources(id),
    service_date date not null,
    waste_type   text not null check (waste_type in ('vegetable','fruit','green','food_prep','unknown','hazardous')),
    weight_kg    numeric(10,2) check (weight_kg > 0),   -- null = missing data scenario
    sorted       boolean,                               -- null = missing data scenario
    contaminated boolean,
    window_start time not null,
    window_end   time not null check (window_start < window_end),
    service_min  integer not null check (service_min >= 0),
    status       text not null default 'pending'
                 check (status in ('pending','needs_info','rejected','booked','received')),
    note         text not null default '',
    updated_at   timestamptz not null default now()
);

create table plans (
    id           uuid primary key default gen_random_uuid(),
    goal_id      text not null,
    version      integer not null check (version > 0),
    alternative  text not null,
    service_date date not null,
    status       text not null default 'proposed'
                 check (status in ('proposed','approved','rejected','stale','executed')),
    routes       jsonb not null,
    unserved     jsonb not null default '[]',
    metrics      jsonb not null default '{}',
    inputs_hash  text not null,   -- hash of operational data the plan was computed from
    plan_hash    text not null,   -- hash of routes/assignments; approvals bind to this
    created_at   timestamptz not null default now(),
    unique (goal_id, version, alternative)
);

create table approvals (
    id         bigint generated always as identity primary key,
    plan_id    uuid not null references plans(id),
    plan_hash  text not null,
    decision   text not null check (decision in ('approved', 'rejected')),
    decided_by text not null,
    valid      boolean not null default true,   -- set false when a material change invalidates it
    decided_at timestamptz not null default now()
);
create unique index approvals_one_valid_per_plan on approvals (plan_id) where valid;

create table executions (
    id              bigint generated always as identity primary key,
    plan_id         uuid not null unique references plans(id),
    idempotency_key text not null unique,
    approval_id     bigint not null references approvals(id),
    status          text not null default 'committed' check (status in ('committed')),
    created_at      timestamptz not null default now()
);

create table trips (
    id           bigint generated always as identity primary key,
    execution_id bigint not null references executions(id),
    vehicle_id   text not null references vehicles(id),
    facility_id  text not null references facilities(id),
    service_date date not null,
    load_kg      numeric(10,2) not null check (load_kg > 0),
    distance_km  numeric(10,3) not null check (distance_km >= 0),
    status       text not null default 'booked' check (status in ('booked','completed','cancelled'))
);
create unique index trips_one_active_per_vehicle_day on trips (vehicle_id, service_date) where status <> 'cancelled';

create table bookings (
    id          bigint generated always as identity primary key,
    trip_id     bigint not null references trips(id),
    request_id  text not null references requests(id),
    weight_kg   numeric(10,2) not null check (weight_kg > 0),
    status      text not null default 'booked' check (status in ('booked','received','cancelled')),
    received_kg numeric(10,2) check (received_kg >= 0),   -- only received weight counts as recovered
    received_at timestamptz
);
create unique index bookings_one_active_per_request on bookings (request_id) where status <> 'cancelled';

create table notifications (
    id           bigint generated always as identity primary key,
    execution_id bigint not null references executions(id),
    to_email     text not null,
    subject      text not null,
    body         text not null,
    status       text not null default 'pending' check (status in ('pending','sent','failed')),
    attempts     integer not null default 0,
    last_error   text,
    sent_at      timestamptz,
    created_at   timestamptz not null default now()
);

create table events (
    id           bigint generated always as identity primary key,
    type         text not null check (type in ('facility_capacity_drop','vehicle_breakdown','goal_change')),
    payload      jsonb not null,
    status       text not null default 'pending' check (status in ('pending','processing','done','failed')),
    result       jsonb,
    created_at   timestamptz not null default now(),
    processed_at timestamptz
);
create index events_pending on events (created_at) where status = 'pending';

-- Serialized OpenAI Agents SDK RunState while a run waits for human approval.
create table agent_runs (
    id         uuid primary key default gen_random_uuid(),
    trigger    text not null check (trigger in ('user','event')),
    event_id   bigint references events(id),
    goal_text  text not null,
    status     text not null default 'running'
               check (status in ('running','awaiting_approval','completed','failed')),
    run_state  jsonb,
    created_at timestamptz not null default now(),
    updated_at timestamptz not null default now()
);

create table agent_logs (
    id         bigint generated always as identity primary key,
    run_id     uuid references agent_runs(id),
    kind       text not null check (kind in ('tool_call','decision','message','approval')),
    tool       text,
    args       jsonb,
    result     jsonb,
    created_at timestamptz not null default now()
);

create table reports (
    id              bigint generated always as identity primary key,
    kind            text not null check (kind in ('on_demand','weekly','monthly')),
    basis           text not null check (basis in ('planned_estimate','received_actual')),
    period_start    date not null,
    period_end      date not null check (period_start <= period_end),
    metrics         jsonb not null,
    factors_version text not null,
    created_at      timestamptz not null default now()
);
