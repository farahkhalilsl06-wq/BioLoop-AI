-- Phase 4: approval binding, material-change invalidation, atomic booking, notification outbox.
-- All functions pin search_path to the schema they are created in (SET search_path FROM CURRENT).

-- ---------------------------------------------------------------- operational snapshot version
create table ops_state (
    id         integer primary key check (id = 1),
    version    bigint not null default 1,
    updated_at timestamptz not null default now()
);
insert into ops_state (id) values (1);
alter table ops_state enable row level security;

-- Any MATERIAL change to operational data bumps the version, marks unexecuted plans stale and
-- invalidates their approvals. Request status changes (e.g. booking) are not material here; the
-- booking transaction re-checks request status itself.
create function on_material_change() returns trigger
language plpgsql set search_path from current as $$
begin
    update ops_state set version = version + 1, updated_at = now() where id = 1;
    update approvals set valid = false
     where valid and plan_id in (select id from plans where status in ('proposed', 'approved'));
    update plans set status = 'stale' where status in ('proposed', 'approved');
    return null;
end $$;

create trigger facilities_material after update on facilities for each row
    when ((old.capacity_kg_day, old.accepted_types, old.receive_from, old.receive_to, old.unload_min, old.lat, old.lon)
          is distinct from
          (new.capacity_kg_day, new.accepted_types, new.receive_from, new.receive_to, new.unload_min, new.lat, new.lon))
    execute function on_material_change();
create trigger vehicles_material after update on vehicles for each row
    when ((old.status, old.capacity_kg, old.shift_start, old.shift_end, old.fuel_l_per_100km,
           old.fixed_cost_jod_per_trip, old.variable_cost_jod_per_km, old.depot_id)
          is distinct from
          (new.status, new.capacity_kg, new.shift_start, new.shift_end, new.fuel_l_per_100km,
           new.fixed_cost_jod_per_trip, new.variable_cost_jod_per_km, new.depot_id))
    execute function on_material_change();
create trigger requests_material after update on requests for each row
    when ((old.source_id, old.service_date, old.waste_type, old.weight_kg, old.sorted, old.contaminated,
           old.window_start, old.window_end, old.service_min)
          is distinct from
          (new.source_id, new.service_date, new.waste_type, new.weight_kg, new.sorted, new.contaminated,
           new.window_start, new.window_end, new.service_min))
    execute function on_material_change();
create trigger sources_material after update on sources for each row
    when ((old.lat, old.lon, old.open_from, old.open_to) is distinct from (new.lat, new.lon, new.open_from, new.open_to))
    execute function on_material_change();
create trigger facilities_material_ins_del after insert or delete on facilities for each row execute function on_material_change();
create trigger vehicles_material_ins_del after insert or delete on vehicles for each row execute function on_material_change();
create trigger requests_material_ins_del after insert or delete on requests for each row execute function on_material_change();

-- ---------------------------------------------------------------- plans are immutable except status
alter table plans add column ops_version bigint not null default 0;

create function plans_immutable() returns trigger
language plpgsql set search_path from current as $$
begin
    if (old.goal_id, old.version, old.alternative, old.service_date, old.routes, old.unserved, old.metrics,
        old.inputs_hash, old.plan_hash, old.ops_version)
       is distinct from
       (new.goal_id, new.version, new.alternative, new.service_date, new.routes, new.unserved, new.metrics,
        new.inputs_hash, new.plan_hash, new.ops_version) then
        raise exception 'PLAN:immutable (only status may change)';
    end if;
    return new;
end $$;
create trigger plans_immutable before update on plans for each row execute function plans_immutable();

-- ---------------------------------------------------------------- approvals bound to exact plan
alter table approvals add column plan_version integer not null;
alter table approvals add column ops_version bigint not null;
-- Only a human identity may decide; agents, workers and services can never approve.
alter table approvals add constraint approvals_human_only check (decided_by ~ '^human:[^ ]+');

create function record_decision(p_plan_id uuid, p_version integer, p_plan_hash text, p_decision text,
                                p_decided_by text) returns bigint
language plpgsql set search_path from current as $$
declare
    v_plan plans%rowtype;
    v_ops  bigint;
    v_id   bigint;
begin
    select * into v_plan from plans where id = p_plan_id for update;
    if not found then raise exception 'APPROVAL:plan_not_found'; end if;
    if v_plan.status <> 'proposed' then raise exception 'APPROVAL:plan_not_proposed:%', v_plan.status; end if;
    if v_plan.version <> p_version then raise exception 'APPROVAL:version_mismatch'; end if;
    if v_plan.plan_hash <> p_plan_hash then raise exception 'APPROVAL:hash_mismatch'; end if;
    select version into v_ops from ops_state where id = 1 for share;
    if v_plan.ops_version <> v_ops then raise exception 'APPROVAL:stale_plan'; end if;
    insert into approvals (plan_id, plan_hash, plan_version, ops_version, decision, decided_by, valid)
    values (p_plan_id, p_plan_hash, p_version, v_ops, p_decision, p_decided_by, p_decision = 'approved')
    returning id into v_id;
    update plans set status = case when p_decision = 'approved' then 'approved' else 'rejected' end
     where id = p_plan_id;
    return v_id;
end $$;

-- ---------------------------------------------------------------- executions / outbox
alter table executions add column request_hash text not null;
alter table notifications add column claimed_at timestamptz;
alter table notifications drop constraint notifications_status_check;
alter table notifications add constraint notifications_status_check
    check (status in ('pending', 'sending', 'sent', 'failed'));

-- Single atomic booking transaction. Raises 'BOOKING:<code>' on any violation -> full rollback.
create function book_plan(p_plan_id uuid, p_idempotency_key text, p_request_hash text,
                          p_notify_to text, p_subject text, p_body text) returns jsonb
language plpgsql set search_path from current as $$
declare
    v_plan    plans%rowtype;
    v_exec    executions%rowtype;
    v_appr    approvals%rowtype;
    v_veh     vehicles%rowtype;
    v_fac     facilities%rowtype;
    v_req     requests%rowtype;
    v_ops     bigint;
    v_route   jsonb;
    v_stop    jsonb;
    v_stops   jsonb;
    v_ids     text[];
    v_exec_id bigint;
    v_trip_id bigint;
    v_notif   bigint;
    v_load    numeric;
    v_booked  numeric;
    v_start   numeric;
    v_trips   integer := 0;
    v_books   integer := 0;
begin
    if p_idempotency_key is null or length(p_idempotency_key) < 8 then
        raise exception 'BOOKING:invalid_idempotency_key';
    end if;
    -- 1. lock the plan: serializes every booking attempt for it
    select * into v_plan from plans where id = p_plan_id for update;
    if not found then raise exception 'BOOKING:plan_not_found'; end if;

    -- 2. idempotency (checked after the lock, so a concurrent retry sees the committed execution)
    select * into v_exec from executions where idempotency_key = p_idempotency_key;
    if found then
        if v_exec.plan_id <> p_plan_id or v_exec.request_hash <> p_request_hash then
            raise exception 'BOOKING:idempotency_key_reused';
        end if;
        return jsonb_build_object('status', 'already_executed', 'execution_id', v_exec.id,
            'trips', (select count(*) from trips where execution_id = v_exec.id),
            'bookings', (select count(*) from bookings b join trips t on t.id = b.trip_id where t.execution_id = v_exec.id),
            'notification_id', (select min(id) from notifications where execution_id = v_exec.id));
    end if;

    -- 3. plan state, snapshot and approval binding
    if v_plan.status = 'executed' then raise exception 'BOOKING:plan_already_executed'; end if;
    if v_plan.status <> 'approved' then raise exception 'BOOKING:plan_not_approved:%', v_plan.status; end if;
    select version into v_ops from ops_state where id = 1 for share;   -- blocks concurrent material changes
    if v_plan.ops_version <> v_ops then raise exception 'BOOKING:stale_plan'; end if;
    select * into v_appr from approvals where plan_id = p_plan_id and valid and decision = 'approved';
    if not found then raise exception 'BOOKING:no_valid_approval'; end if;
    if v_appr.plan_hash <> v_plan.plan_hash or v_appr.plan_version <> v_plan.version
       or v_appr.ops_version <> v_plan.ops_version or v_appr.decided_by !~ '^human:' then
        raise exception 'BOOKING:approval_mismatch';
    end if;

    -- 4. structural checks and deterministic row locking (vehicles, facilities, requests)
    if (select count(distinct r->>'vehicle_id') from jsonb_array_elements(v_plan.routes) r)
       <> jsonb_array_length(v_plan.routes) then
        raise exception 'BOOKING:multiple_trips_same_vehicle';
    end if;
    v_ids := array(select s->>'node' from jsonb_array_elements(v_plan.routes) r,
                   jsonb_array_elements(r->'stops') s where s->>'kind' = 'pickup' order by 1);
    if cardinality(v_ids) = 0 then raise exception 'BOOKING:empty_plan'; end if;
    if cardinality(v_ids) <> (select count(distinct x) from unnest(v_ids) x) then
        raise exception 'BOOKING:duplicate_request_in_plan';
    end if;
    perform 1 from vehicles where id in (select r->>'vehicle_id' from jsonb_array_elements(v_plan.routes) r)
        order by id for update;
    perform 1 from facilities where id in (select r->>'facility_id' from jsonb_array_elements(v_plan.routes) r)
        order by id for update;
    perform 1 from requests where id = any(v_ids) order by id for update;

    insert into executions (plan_id, idempotency_key, approval_id, request_hash)
    values (p_plan_id, p_idempotency_key, v_appr.id, p_request_hash) returning id into v_exec_id;

    -- 5. per trip: live re-check of every constraint, then insert
    for v_route in select value from jsonb_array_elements(v_plan.routes) loop
        v_stops := v_route->'stops';
        select * into v_veh from vehicles where id = v_route->>'vehicle_id';
        if not found then raise exception 'BOOKING:unknown_vehicle:%', v_route->>'vehicle_id'; end if;
        if v_veh.status <> 'available' then raise exception 'BOOKING:vehicle_unavailable:%', v_veh.id; end if;
        if exists (select 1 from trips where vehicle_id = v_veh.id and service_date = v_plan.service_date
                   and status <> 'cancelled') then
            raise exception 'BOOKING:vehicle_already_assigned:%', v_veh.id;
        end if;
        select * into v_fac from facilities where id = v_route->>'facility_id';
        if not found then raise exception 'BOOKING:unknown_facility:%', v_route->>'facility_id'; end if;

        -- route shape and shift / receiving hours (minutes after midnight, 1 min rounding tolerance)
        if v_stops->0->>'kind' <> 'depot' or v_stops->-1->>'kind' <> 'depot'
           or v_stops->-2->>'kind' <> 'facility' or v_stops->-2->>'node' <> v_fac.id then
            raise exception 'BOOKING:invalid_route_structure:%', v_veh.id;
        end if;
        if (v_stops->0->>'departure_min')::numeric < extract(epoch from v_veh.shift_start) / 60 - 1
           or (v_stops->-1->>'arrival_min')::numeric > extract(epoch from v_veh.shift_end) / 60 + 1 then
            raise exception 'BOOKING:shift_violation:%', v_veh.id;
        end if;
        if (v_stops->-2->>'arrival_min')::numeric > extract(epoch from v_fac.receive_to) / 60 + 1
           or (v_stops->-2->>'departure_min')::numeric - v_fac.unload_min
              < extract(epoch from v_fac.receive_from) / 60 - 1 then
            raise exception 'BOOKING:facility_hours_violation:%', v_fac.id;
        end if;

        v_load := 0;
        for v_stop in select value from jsonb_array_elements(v_stops) loop
            continue when v_stop->>'kind' <> 'pickup';
            select * into v_req from requests where id = v_stop->>'node';
            if not found then raise exception 'BOOKING:unknown_request:%', v_stop->>'node'; end if;
            if v_req.status <> 'pending' then
                raise exception 'BOOKING:request_not_pending:%:%', v_req.id, v_req.status;
            end if;
            if exists (select 1 from bookings where request_id = v_req.id and status <> 'cancelled') then
                raise exception 'BOOKING:request_already_booked:%', v_req.id;
            end if;
            if v_req.service_date <> v_plan.service_date then
                raise exception 'BOOKING:wrong_service_date:%', v_req.id;
            end if;
            if v_req.weight_kg is null or v_req.sorted is not true or v_req.contaminated is not false
               or v_req.waste_type in ('unknown', 'hazardous') then
                raise exception 'BOOKING:request_ineligible:%', v_req.id;
            end if;
            if not (v_req.waste_type = any(v_fac.accepted_types)) then
                raise exception 'BOOKING:facility_incompatible:%:%', v_req.id, v_fac.id;
            end if;
            v_start := (v_stop->>'departure_min')::numeric - v_req.service_min;
            if v_start < extract(epoch from v_req.window_start) / 60 - 1
               or v_start > extract(epoch from v_req.window_end) / 60 + 1 then
                raise exception 'BOOKING:time_window_violation:%', v_req.id;
            end if;
            v_load := v_load + v_req.weight_kg;
        end loop;

        if v_load > v_veh.capacity_kg then raise exception 'BOOKING:vehicle_capacity_exceeded:%', v_veh.id; end if;
        if abs(v_load - (v_route->>'load_kg')::numeric) > 0.01 then
            raise exception 'BOOKING:load_mismatch:%', v_veh.id;
        end if;
        -- includes trips inserted earlier in this same transaction and by committed concurrent bookings
        select coalesce(sum(load_kg), 0) into v_booked from trips
         where facility_id = v_fac.id and service_date = v_plan.service_date and status <> 'cancelled';
        if v_booked + v_load > v_fac.capacity_kg_day then
            raise exception 'BOOKING:facility_capacity_exceeded:%', v_fac.id;
        end if;

        insert into trips (execution_id, vehicle_id, facility_id, service_date, load_kg, distance_km)
        values (v_exec_id, v_veh.id, v_fac.id, v_plan.service_date, v_load, (v_route->>'distance_km')::numeric)
        returning id into v_trip_id;
        v_trips := v_trips + 1;
        insert into bookings (trip_id, request_id, weight_kg)
        select v_trip_id, r.id, r.weight_kg from requests r
         where r.id in (select s->>'node' from jsonb_array_elements(v_stops) s where s->>'kind' = 'pickup');
        v_books := v_books + (select count(*) from jsonb_array_elements(v_stops) s where s->>'kind' = 'pickup');
        update requests set status = 'booked', updated_at = now()
         where id in (select s->>'node' from jsonb_array_elements(v_stops) s where s->>'kind' = 'pickup');
    end loop;

    update plans set status = 'executed' where id = p_plan_id;
    insert into notifications (execution_id, to_email, subject, body)
    values (v_exec_id, coalesce(p_notify_to, ''), p_subject, p_body) returning id into v_notif;

    return jsonb_build_object('status', 'executed', 'execution_id', v_exec_id, 'trips', v_trips,
                              'bookings', v_books, 'notification_id', v_notif);
end $$;

-- Outbox claim: concurrent workers never receive the same row (SKIP LOCKED). A row stuck in
-- 'sending' longer than the lease is reclaimable -> delivery is at-least-once, not exactly-once.
create function claim_notifications(p_limit integer, p_lease_seconds integer, p_max_attempts integer,
                                    p_execution_id bigint default null) returns setof notifications
language sql set search_path from current as $$
    -- MATERIALIZED: the locked selection is evaluated exactly once (an IN-subquery can lock rows
    -- it then does not update under concurrency).
    with picked as materialized (
        select id from notifications
         where (status in ('pending', 'failed')
                or (status = 'sending' and claimed_at < now() - make_interval(secs => p_lease_seconds)))
           and attempts < p_max_attempts
           and (p_execution_id is null or execution_id = p_execution_id)
         order by id
         for update skip locked
         limit p_limit)
    update notifications n
       set status = 'sending', attempts = n.attempts + 1, claimed_at = now()
      from picked
     where n.id = picked.id
    returning n.*;
$$;

-- Supabase Data API roles must never call these functions.
revoke all on function record_decision(uuid, integer, text, text, text) from public, anon, authenticated;
revoke all on function book_plan(uuid, text, text, text, text, text) from public, anon, authenticated;
revoke all on function claim_notifications(integer, integer, integer, bigint) from public, anon, authenticated;
revoke all on function on_material_change() from public, anon, authenticated;
revoke all on function plans_immutable() from public, anon, authenticated;
