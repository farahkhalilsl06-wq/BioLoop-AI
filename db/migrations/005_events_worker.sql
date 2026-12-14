-- Phase 7: event worker, replanning lineage, periodic reports. Additive only.

-- ---------------------------------------------------------------- events: queue + processing state
alter table events drop constraint events_type_check;
alter table events add constraint events_type_check
    check (type in ('facility_capacity_drop', 'vehicle_breakdown', 'vehicle_available', 'goal_change'));
alter table events add column attempts integer not null default 0;
alter table events add column available_at timestamptz not null default now();   -- retry backoff
alter table events add column claimed_at timestamptz;                            -- lease start
alter table events add column worker_id text;
alter table events add column applied_at timestamptz;                            -- data change applied once
alter table events add column affected jsonb;
alter table events add column last_error text;
alter table events add column dedupe_key text unique;                            -- duplicate submissions
alter table events add column simulated boolean not null default true;
alter table events add column source text not null default 'dashboard';

create table worker_heartbeats (
    worker_id        text primary key,
    schema_name      text not null,
    started_at       timestamptz not null default now(),
    last_beat        timestamptz not null default now(),
    status           text not null,
    events_processed integer not null default 0,
    last_error       text
);
alter table worker_heartbeats enable row level security;

-- Atomic claim: one event per call, SKIP LOCKED so concurrent workers never share an event; an event
-- left in 'processing' longer than the lease (crashed worker) becomes claimable again.
create function claim_event(p_worker_id text, p_lease_seconds integer, p_max_attempts integer)
returns setof events
language sql set search_path from current as $$
    with picked as materialized (
        select id from events
         where attempts < p_max_attempts
           and ((status = 'pending' and available_at <= now())
                or (status = 'processing' and claimed_at < now() - make_interval(secs => p_lease_seconds)))
         order by id
         for update skip locked
         limit 1)
    update events e
       set status = 'processing', claimed_at = now(), worker_id = p_worker_id, attempts = e.attempts + 1
      from picked
     where e.id = picked.id
    returning e.*;
$$;
revoke all on function claim_event(text, integer, integer) from public, anon, authenticated;

-- ---------------------------------------------------------------- plan lineage
alter table plans add column replaces_plan_id uuid references plans(id);
alter table plans add column event_id bigint references events(id);

-- ---------------------------------------------------------------- receipts are labeled
-- Every receipt recorded so far came from the dashboard's simulated-receipt action (the only path).
alter table bookings add column receipt_simulated boolean not null default false;
update bookings set receipt_simulated = true where status = 'received';

-- ---------------------------------------------------------------- periodic reports: one per period
alter table reports add column period_key text;
alter table reports add column timezone text;
create unique index reports_one_per_period on reports (kind, basis, period_key) where period_key is not null;
