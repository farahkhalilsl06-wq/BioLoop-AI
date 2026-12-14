-- Phase 5: persisted native SDK approval interruptions.
-- pending_approval: exact plan id, version, plan_hash, ops_version and tool arguments of the paused call.
-- approval_nonce_hash: sha256 of a one-time code shown only to the human operator (never to the agent).
alter table agent_runs add column pending_approval jsonb;
alter table agent_runs add column approval_nonce_hash text;
alter table agent_runs add column final_output text;
alter table agent_runs add column error text;
alter table agent_runs drop constraint agent_runs_status_check;
alter table agent_runs add constraint agent_runs_status_check
    check (status in ('running', 'awaiting_approval', 'completed', 'failed'));
alter table agent_logs drop constraint agent_logs_kind_check;
alter table agent_logs add constraint agent_logs_kind_check
    check (kind in ('tool_call', 'decision', 'message', 'approval', 'error'));
