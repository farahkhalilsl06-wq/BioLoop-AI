# Architecture

## Overview
```
Streamlit dashboard ─┐                          ┌─ OSRM /table (cached matrix + provenance)
                     ├─► Agent (OpenAI Agents SDK)┤─ optimizer.py (OR-Tools routing)
Event worker ────────┘   7 function tools        ├─ carbon_engine.py (pure calculations)
                              │                   └─ notifier.py (SMTP, outbox)
                              ▼
            Supabase Postgres (psycopg) — data, plans, approvals, bookings, events, logs, reports
```
One Hybrid Single-Agent. It chooses tools dynamically (no fixed sequence); OR-Tools and deterministic Python/SQL do all math and constraint checks.

## Modules (`bioloop/`)
| Module | Responsibility | Phase |
|---|---|---|
| config.py | `.env` settings, secrets masked in repr | 1 ✅ |
| models.py | Shared Pydantic contracts | 1 ✅ |
| data.py | Load + validate synthetic dataset | 1 ✅ |
| db.py | Connection, migrations, seeding | 1 ✅ |
| osrm.py | Road distance/time matrix, cache with provenance, route geometry | 2 ✅ |
| validation.py | `validate_requests`, `validate_plan` logic | 2 ✅ |
| carbon_engine.py | Fuel, cost, emissions, net CO2e | 2 ✅ |
| optimizer.py | OR-Tools alternatives | 3 ✅ |
| baselines.py | Nearest compatible facility, plain OR-Tools (static event automation: 7) | 3 ✅ |
| execution.py + `003_book_plan.sql` | Atomic booking transaction | 4 ✅ |
| notifier.py, plans.py | SMTP outbox with retry; plan persistence + human decisions | 4 ✅ (real SMTP pending config) |
| agent/ | Agent + 7 tools + native HITL (OpenAI gpt-4.1-mini; GPT-OSS on Groq fallback; Agents SDK) | 5 ✅ |
| app/ | Streamlit + Folium | 6 |
| reports.py | DB-based impact reports | 5 ✅ |
| worker.py | Events, replanning, periodic reports | 7 |

## Agent tools (contracts)
Tools accept IDs only; quantities always come from the DB/optimizer, never from the LLM.
| Tool | Input | Output |
|---|---|---|
| get_operations_data | optional scope | requests, capacities, windows, vehicle/facility availability |
| validate_requests | request_ids | eligible ids + issues (missing_weight, missing_sorting, unsorted, contaminated, ineligible_type, ...) |
| optimize_routes | request_ids, target_kg?, excluded vehicles | stored alternative plans (ids) + unserved requests with reasons |
| calculate_impact | plan_id | fuel, cost, transport/landfill/composting/net CO2e, assumptions |
| validate_plan | plan_id | ok / violations against live data |
| execute_plan (`needs_approval=True`) | plan_id | execution id, bookings, email status |
| generate_report | period, basis | KPIs + ranked recommendations (simulation only, never executed) |

## Approval & execution safety (two layers)
1. **Native SDK HITL:** `execute_plan` is a `function_tool(needs_approval=True)`. The run pauses with `result.interruptions`; `RunState.to_json()` is stored in `agent_runs.run_state`; the dashboard shows the exact plan version and the operator approves/rejects; the run resumes with `RunState.from_json(...)` + `state.approve()/reject()`. Verified available in openai-agents 0.26.2.
2. **Database enforcement (Phase 4, `book_plan()` in `003_book_plan.sql`, in one transaction):** lock plan → plan status `approved` and a `valid` approval whose `plan_hash` equals the plan's → existing `idempotency_key` returns the previous execution (no new booking) → lock facility/vehicle/request rows (`FOR UPDATE`) → re-check remaining facility capacity, vehicle availability, request status/eligibility, windows → insert execution, trips, bookings, notifications → plan `executed`. Any failure rolls back everything.

DB constraints backing this: unique active booking per request; unique active trip per vehicle per day; unique execution per plan and per idempotency key; one valid approval per plan. A material event marks unexecuted plans `stale` and sets their approvals `valid=false`; rejection prevents booking; email failure is retried from `notifications` without re-booking.

## Route model
- Trip = depot departure → pickups (service time each) → exactly one composting facility (unload time, receiving hours) → return to depot. Distance, time, cost and emissions include all legs, including the return.
- **MVP simplification:** one trip per vehicle per day. Multi-trip optimization is not claimed.
- Constraints: vehicle capacity, facility remaining daily capacity (across vehicles), request time windows, vehicle shifts, facility receiving hours, waste-type eligibility, broken vehicles excluded.
- **Target semantics:** W* = maximum eligible weight found; required = min(W*, target_kg) (W* if no target). Every plan collects ≥ required; plans meeting it are compared on cost / emissions (extra weight earns no priority); excess and shortfall are reported; `max_kg` is a hard cap. No global-optimality claim; weight is marked `proven` only when W* equals a simple upper bound.
- **Optimizer (`optimizer.py`, OR-Tools routing):** virtual vehicles = (vehicle × facility) with at most one active per vehicle; return leg added to arcs into each facility end node; combined facility capacity and `max_kg` as side constraints on end-node loads; windows ∩ source hours; end-node window = [receive_from, min(receive_to, shift_end − unload − return)]. Stage 1 maximizes weight with drop penalty M per 0.01 kg (M > any total route distance), run with two first-solution strategies, keeping the heavier. Stage 2 re-solves for cost, emissions and (if W* > required) max recovery with Σload ≥ required, warm-started. All candidates are validated by `validation.validate_plan`; alternatives are labeled by actual metrics, and `min_emissions` is shown only if it truly emits less than `min_cost`.
- **Baselines (`baselines.py`):** nearest compatible facility (greedy, every insertion validated) and plain OR-Tools (min_cost without agent). Static event automation: Phase 7.
- Cost = fuel (L × price) + variable cost per km + **fixed cost once per used trip** (not per arc).

## Distances
Final demo uses real OSRM road-network matrices, cached in `data/` with provenance (server URL, timestamp, coordinates, OSRM response code). Haversine estimates are allowed only in explicitly labeled offline tests / degraded mode and are never shown as road distances.

## Impact
- Fuel (L) = km × L/100km ÷ 100; transport CO2 = fuel × 2.7 kg/L (CH4/N2O only if documented).
- Avoided landfill = kg × 0.24 tCO2e/short ton; composting = fugitive (0.08 tCO2e/short ton) + processing energy (assumption); net = avoided − transport − composting (may be negative and is shown as such).
- Factors, units, sources, uncertainty: `data/emission_factors.json` (versioned).
- **Planned estimates** (from plans) and **received impact** (only `bookings.received_kg`) are separate report bases; booked, rejected or unreceived quantities never count as recovered.

## Event-driven replanning (Phase 7)
`python -m bioloop.worker` polls `events` (claim with `FOR UPDATE SKIP LOCKED`), applies the change, marks affected plans stale and approvals invalid, and runs the agent to replan or explain infeasibility; a new human approval is always required. The worker also generates weekly/monthly reports automatically (no approval needed for reports).

## Approval → booking → notification lifecycle (Phase 4)
1. Optimizer runs on `db.load_snapshot()` (repeatable read; returns data + `ops_version`). `plans.save_plan()` stores the validated plan as `proposed` only if `ops_version` is still current. Plans are immutable except `status`.
2. A human decides via `plans.record_decision(plan_id, version, plan_hash, decision, "human:<id>")` → SQL `record_decision()` checks status `proposed`, version, hash and snapshot; `approvals.decided_by` must match `^human:`. Agents/workers/services cannot approve.
3. Any material change (facility capacity/types/hours, vehicle status/capacity/shift, request data, source location/hours) bumps `ops_state.version`, marks unexecuted plans `stale` and sets their approvals `valid=false`. New plan + new approval required.
4. `execution.execute_plan()` → optional Python pre-check with the road matrix → SQL `book_plan()` in ONE transaction: lock plan; idempotency (same key+plan+payload → `already_executed`; key reused for another plan/payload → error); status `approved`; snapshot current; valid approval matching hash/version/snapshot; lock vehicles, facilities, requests (ordered); per trip re-check vehicle availability, one trip/vehicle/day, request pending/eligible/unbooked/date, facility compatibility, windows/shift/receiving hours (plan times vs current DB), capacity, combined facility capacity incl. committed and same-transaction trips; insert execution, trips, bookings, set requests `booked`, plan `executed`, outbox row. Any failure → full rollback.
5. After commit, `notifier.process_outbox()` claims rows (`SKIP LOCKED`), sends via STARTTLS/TLS + login to `TEST_INBOX` only, marks `sent` or `failed` (redacted error); retries never touch bookings. Delivery is at-least-once (stable Message-ID per notification), not exactly-once.
- Connections use `autocommit=True` so each `conn.transaction()` is a real transaction; the outbox refuses to run inside an open transaction.
- Python-side `validate_plan` re-verifies travel times with the road matrix (the matrix is not stored in the DB); the DB re-checks everything it can know transactionally.

## Agent and native approval (Phase 5)
- Model: OpenAI `gpt-4.1-mini` (`LLM_PROVIDER=openai`, active) or GPT-OSS `openai/gpt-oss-120b` on Groq's OpenAI-compatible API (`LLM_PROVIDER=groq`, fallback), both driven by the OpenAI Agents SDK (`OpenAIChatCompletionsModel`). Event-triggered runs get one completion check (same conversation) if they end with a feasible plan but no approval request. Reports: `reports.generate_report` (period) and `reports.source_report` (one source, load-share allocation of shared trips). `parallel_tool_calls=False`, low reasoning effort, bounded retries (retry-after honoured), `AGENT_MAX_TURNS`.
- `execute_plan` (`needs_approval=True`) pauses the run; `AgentService` stores `RunState.to_json()` + exact plan id/version/hash/ops_version/tool args + sha256 of a one-time operator code in `agent_runs`.
- `AgentService.decide()` (application side only): verifies the code, that the plan is unchanged/proposed/current and independently valid, records the human decision in Postgres, restores the RunState, approves/rejects and resumes. Booking needs SDK approval AND a valid DB approval.
- Trust boundary: no authentication in the local MVP; see `docs/DEVELOPMENT_HISTORY.md` §5.
- SMTP deferred: with no SMTP settings, bookings keep their outbox row `pending` and the tool reports `notification_not_configured`.

## Dashboard (Phase 6)
- `app/streamlit_app.py`: thin UI with sidebar navigation (only the active section queries the DB): Overview,
  AI Agent, Route Plans, Operations Data, Approvals, Executions, Events (Phase 7 placeholder), Impact Reports.
- `bioloop/dashboard_data.py`: fixed parameterized queries; sandbox schema guard (`bioloop_*`, never `public`,
  `bioloop_sandbox`, `bioloop_demo_user`); confirmed reset limited to `bioloop_dashboard`; labeled simulated receipt.
- `bioloop/maps.py` + `osrm.cached_route_geometry`: one colored OSRM road polyline per vehicle
  (depot -> sources in stop order -> facility -> depot), cached in `data/route_geometry_cache.json` with
  provenance; when geometry is unavailable no line is drawn.
- Per browser session: one DB connection and one `AgentService` (own event loop) in `st.session_state`. The model
  runs only when a chat message is submitted; a busy flag plus Streamlit's one-shot chat input prevent duplicate
  calls on reruns. The one-time approval code stays in the session (never in the model context); Approve/Reject
  call `AgentService.decide`; after a reload the operator issues a new code (`AgentService.reissue_code`).

## Events, replanning, periodic reports (Phase 7)
```
Dashboard "Events" (simulated) --submit_event()--> events (pending)          [UI never replans]
Worker loop (scripts/run_worker.py --schema S):
  heartbeat -> claim_event() [SKIP LOCKED, lease, attempts] -> process:
    1 apply (once; applied_at): detect touched unexecuted plans + committed trips (needs_review),
      UPDATE vehicles/facilities (material trigger -> plans stale, approvals invalid) or, for goal_change,
      stale the touched plans explicitly; close agent runs waiting on a stale plan (superseded_by_event)
    2 replan (only if an unexecuted plan was touched; <= max_goals runs): AgentService.start(prompt with DB facts,
      original or changed goal) -> the model picks tools -> new plan(s) -> execute_plan pauses for a FRESH approval
    3 lineage plans.replaces_plan_id/event_id, deterministic old-vs-new comparison, outcome
       (replanned_awaiting_approval | replanned | infeasible | no_affected_plans | no_change | agent_failed)
  retryable provider errors -> pending + backoff; after max_attempts -> failed; crashed lease -> reclaimed
  periodic_reports(now) -> weekly (ISO week) + monthly, Asia/Amman, unique per (kind, basis, period_key), CSV
```
- Static event automation baseline: `bioloop/static_policy.py` (fixed repair rules, same validation).
- Recommendations: `bioloop/recommendations.py` (OR-Tools re-runs for the same requests and weight; simulation only).
- Optimizer stage 1 now also solves each facility-per-vehicle assignment separately (local search cannot swap
  whole assignments; found in scenario S05).
