-- Supabase exposes the public schema through its Data API (anon/authenticated keys).
-- Enabling RLS with no policies denies those API roles entirely. The app connects
-- directly as the table owner (postgres), which bypasses RLS, so app behavior is unchanged.
alter table depots            enable row level security;
alter table sources           enable row level security;
alter table facilities        enable row level security;
alter table vehicles          enable row level security;
alter table requests          enable row level security;
alter table plans             enable row level security;
alter table approvals         enable row level security;
alter table executions        enable row level security;
alter table trips             enable row level security;
alter table bookings          enable row level security;
alter table notifications     enable row level security;
alter table events            enable row level security;
alter table agent_runs        enable row level security;
alter table agent_logs        enable row level security;
alter table reports           enable row level security;
alter table schema_migrations enable row level security;
