# Development History & Handover Notes

Factual record of how the BioLoop AI MVP was built (Phases 0–5), for team members who will take over
individual subsystems. Results quoted here were observed in real runs; see `docs/PROGRESS.md` for the log.

## 0. Ground rules that shaped every decision
- Source of truth: `docs/proposal.docx` (never modified; sha256 `37e293f7…68ac0`).
- All operational data is **synthetic**; road distances are **real** (OSM via OSRM).
- Deterministic code does all math and constraint checks; the LLM selects tools and explains.
- Safety-critical invariants are enforced in PostgreSQL, not only in Python.
- Secrets only in `.env` (gitignored). Tests that write bookings use throwaway schemas, never `public`.

## 1. Environment and dependencies
- Python 3.13.9 in `.venv` (`py -3.13 -m venv .venv`); the machine default `python` is 3.14, which is not used.
- Every dependency was checked with `pip install --dry-run --only-binary=:all:` before installing; pins are
  in `requirements.txt` (direct) and `requirements-lock.txt` (full).
- Key packages: openai-agents 0.26.2, openai (client), ortools 9.15, psycopg 3.3 (binary), pydantic 2.14,
  pandas/numpy, streamlit/folium (Phase 6), httpx, python-dotenv, pytest.

## 2. Architecture and data flow
```
user goal (CLI now, Streamlit in Phase 6)
  -> AgentService.start()  [bioloop/agent/service.py]
     -> OpenAI Agents SDK Agent "BioLoop AI" (model: openai/gpt-oss-120b on Groq)
        -> 7 tools [bioloop/agent/tools.py] -> deterministic services:
           db.load_snapshot / validation / optimizer (OR-Tools + OSRM matrix) / carbon_engine /
           plans.save_plan / execution.execute_plan (SQL book_plan) / reports.generate_report
     -> execute_plan has needs_approval=True -> SDK interruption -> RunState.to_json() stored in agent_runs
  -> human operator: AgentService.decide(run_id, one-time code, approve|reject, operator id)
     -> checks + plans.record_decision (SQL) -> RunState.from_json -> approve/reject -> resume
  -> book_plan() atomic transaction -> outbox row -> notifier (after commit; SMTP when configured)
```

## 3. Modules (what each file owns)
| File | Responsibility | Main functions / classes |
|---|---|---|
| `bioloop/config.py` | settings from `.env`, secret masking | `Settings`, `load_settings`, `redact` |
| `bioloop/models.py` | shared Pydantic contracts | `Source`, `Facility`, `Vehicle`, `CollectionRequest`, `Goal` (mode, target_kg, max_kg), `Stop`, `Route`, `Plan`, `ValidationIssue` |
| `bioloop/data.py` | load/validate synthetic CSV/JSON | `load_dataset`, `dataset_hash`, `check_consistency` |
| `bioloop/db.py` | Postgres access | `connect` (SSL required, autocommit, optional schema), `migrate`, `seed`, `load_snapshot`, `booked_state` |
| `bioloop/osrm.py` | road matrix + geometry | `fetch_matrix`, `get_matrix`, `load_cache`, `route_geometry`, `haversine_matrix` (labeled approximate) |
| `bioloop/carbon_engine.py` | cost & carbon math | `trip_cost`, `transport_emissions`, `net_co2e`, `planned_impact`, `received_impact`, `received_kg` |
| `bioloop/validation.py` | request + plan checks | `validate_requests`, `validate_plan` |
| `bioloop/optimizer.py` | OR-Tools routing | `optimize`, `plan_metrics`, `plan_signature` |
| `bioloop/baselines.py` | comparison baselines | `nearest_compatible_facility`, `plain_ortools`, `schedule_route` |
| `bioloop/plans.py` | plan persistence + human decisions | `save_plan`, `get_plan`, `approval_request`, `record_decision` |
| `bioloop/execution.py` | approval-gated booking | `execute_plan`, `idempotency_key`, `BookingError` |
| `bioloop/notifier.py` | SMTP + outbox | `send_email`, `process_outbox`, `render` |
| `bioloop/reports.py` | DB-based impact reports | `generate_report` |
| `bioloop/agent/llm.py` | provider-agnostic model | `build_model`, `model_settings`, `error_code` |
| `bioloop/agent/tools.py` | the 7 SDK tools | `AgentContext`, tools, `log` |
| `bioloop/agent/service.py` | runs + native HITL | `AgentService.start/decide`, `Outcome`, `INSTRUCTIONS` |
| `db/migrations/001..004` | schema, RLS, booking functions, agent runs | `book_plan`, `record_decision`, `claim_notifications`, triggers |
| `scripts/` | CLI entry points | `migrate.py`, `seed.py`, `fetch_osrm.py`, `optimize_demo.py`, `agent_cli.py` |

## 4. Key decisions and why
1. **psycopg directly to Supabase Postgres** (not supabase-py): real transactions, row locks and SQL functions.
2. **Connections are autocommit**; every unit of work uses `with conn.transaction()`. Found in Phase 4: without it
   `book_plan` ran as a savepoint inside an implicit transaction and an email could be sent before commit.
3. **Safety in SQL**: unique indexes (one active booking per request, one trip per vehicle/day, one execution per
   plan and per idempotency key, one valid approval per plan); `book_plan()` re-checks everything under row
   locks; `ops_state.version` + triggers mark plans stale and invalidate approvals on material changes; plans
   are immutable except `status`; approvals must come from a `human:` identity; RLS on every table; EXECUTE
   on functions revoked from Supabase API roles.
4. **Real OSRM matrix cached with provenance** (`data/osrm_matrix.json`); approximate distances are refused
   unless explicitly allowed in tests.
5. **Optimizer**: virtual vehicle × facility with one active per vehicle (one trip/vehicle/day, documented MVP
   limit); return leg in arcs and in time windows; combined facility capacity as a side constraint;
   two-stage lexicographic objective (weight, then cost/emissions); two first-solution strategies because each
   one alone failed in practice (all-dropped or stuck at 900 kg); every candidate independently validated.
6. **Modes**: `max_recovery` (proposal default) vs `target` (explicit); `comparison_basis` marks equal-weight
   comparisons.
7. **Inference provider change (Phase 5)**: the owner has no OpenAI credits. The agent still uses the
   **OpenAI Agents SDK**, but the model is **OpenAI GPT-OSS (`openai/gpt-oss-120b`) hosted by Groq** through
   Groq's OpenAI-compatible endpoint (`AsyncOpenAI(base_url="https://api.groq.com/openai/v1")` +
   `OpenAIChatCompletionsModel`). Direct OpenAI remains optional via `LLM_PROVIDER=openai`. OpenAI tracing is
   disabled when no OpenAI key exists; sanitized logs go to `agent_logs`.
8. **Native HITL**: `execute_plan` uses `needs_approval=True`; the paused `RunState` is serialized with
   `to_json()` into `agent_runs.run_state`, restored with `await RunState.from_json(agent, json,
   context_override=ctx)`. A one-time code (sha256 stored) is shown only to the operator.
9. **One event loop per AgentService**: `asyncio.run` per call broke resumption ("Event loop is closed").
10. **Non-strict schemas for tools with optional args**: Groq validates tool calls server-side and returned
   400 when the model omitted an optional argument under strict schemas.

## 5. Human trust boundary (honest statement)
The local MVP has **no user authentication**. Whoever runs the CLI (later the dashboard) on this machine and
sees the one-time approval code acts as the operator. Protections that do exist: the agent has no tool to
approve; the code never enters the model context; decisions go through `AgentService.decide` only; the DB
requires a `human:` identity, matching plan id/version/hash/snapshot and a proposed status; `book_plan`
needs a valid DB approval in addition to the SDK approval. The `human:` prefix is not authentication.

## 6. Problems met and solutions (chronological)
| Phase | Problem | Solution |
|---|---|---|
| 0 | Windows console cp1252 broke Arabic output | `sys.stdout.reconfigure(encoding="utf-8")` / `PYTHONIOENCODING` |
| 1 | `.env` saved in `docs/` | moved to project root (rename only) |
| 1 | RLS disabled on all tables (Data API exposure) | `002_enable_rls.sql` |
| 2 | MEMR price PDF not machine-readable | diesel 0.900 JOD/L labeled as reviewer-reported, unverified |
| 3 | `SetAllowedVehiclesForIndex` binding rejects lists (OR-Tools 9.15) | `VehicleVar(i).SetValues([-1, ...])` |
| 3 | first-solution strategy instability | run two strategies, keep heavier |
| 3 | time-limited search noise between stages | pool all validated candidates; label by actual metrics |
| 4 | email could be sent before commit | autocommit connections; outbox refuses open transactions |
| 4 | `UPDATE ... IN (SELECT ... SKIP LOCKED)` lost rows under concurrency | MATERIALIZED CTE |
| 4 | DB username shown in a pytest traceback | `--tb=short` + output redaction |
| 5 | `GROQ_API_KEY` had 12 stray leading characters (401) | removed with the owner's permission, without displaying the key |
| 5 | Groq 400: tool without properties | `get_operations_data(include_requests=True)` |
| 5 | Groq 400: omitted optional arg under strict schema | `strict_mode=False` for tools with optional args |
| 5 | "Event loop is closed" on resume | persistent loop per service |
| 5 | model answered English question in Arabic | instruction: reply in the language of the latest message |
| 5 | the auto-mode safety system blocked Claude from approving a demo run by itself | the demo stops at the approval prompt; a human decides |

## 7. How to run and test
```powershell
.venv\Scripts\python -m pytest                       # offline unit tests (140)
.venv\Scripts\python -m pytest -m integration        # real Supabase + OSRM + Groq (~8 min; SMTP test skips if not configured)
.venv\Scripts\python scripts\optimize_demo.py 800 2 max_recovery
.venv\Scripts\python scripts\agent_cli.py --reset    # real agent in the isolated sandbox schema
```
Integration tests create/drop their own schemas: `bioloop_test` (booking), `bioloop_agent_test` (agent with
MOCKED LLM, `tests/fake_model.py`), `bioloop_agent_live` (REAL Groq). `public` is never written by tests except
the idempotent seed upsert in `test_db.py`.

## 8. How to modify safely
- New tool: add a function in `bioloop/agent/tools.py`, append to `TOOLS`, update the unit test that asserts
  exactly seven tools (the proposal specifies seven), keep outputs short (Groq free tier: 8k tokens/min).
- New booking rule: put it in `book_plan()` (new migration file, never edit applied ones) and mirror it in
  `validation.validate_plan`; add a test in `tests/integration/test_execution.py`.
- New constraint in routing: `optimizer.build()` plus the independent check in `validation.py`.
- Never add an approval path reachable from the agent or worker.

## 9. Limitations and pending work
- Real SMTP delivery untested (credentials pending); notifications stay `pending` in the outbox.
- Streamlit dashboard (Phase 6), event worker + replanning + periodic reports and recommendations (Phase 7),
  evaluation (Phase 8).
- Single service day, one trip per vehicle; OSRM free-flow durations; EPA factors are US references.
- Groq free tier rate limits (8k tokens/min, 1000 requests/day observed) slow down runs.
- Diesel price provenance not independently verified.

## 10. Phase 6 — Streamlit dashboard and maps (frontend handover)
**Files**
| File | Role |
|---|---|
| `app/streamlit_app.py` | UI only: sidebar navigation, 8 sections, chat, approval forms, maps, reports |
| `bioloop/dashboard_data.py` | all dashboard queries (fixed SQL), schema guard, confirmed sandbox reset, simulated receipt, KPIs, weights, diesel label |
| `bioloop/maps.py` | Folium maps: `operations_map`, `plan_map`, `route_points` |
| `bioloop/osrm.py` (`cached_route_geometry`) | OSRM road polylines cached in `data/route_geometry_cache.json` with provenance |
| `bioloop/db.py` (`check_schema`) | schema names validated and quoted with `psycopg.sql.Identifier` |
| `bioloop/agent/service.py` (`reissue_code`) | new one-time code for a run still awaiting approval (after a page reload) |
| `.streamlit/config.toml` | green/white theme, localhost only, no usage stats |
| `tests/unit/test_dashboard_unit.py`, `tests/integration/test_dashboard_app.py` | offline helpers; AppTest flows |

**Design decisions**
- Sidebar radio instead of tabs so only the visible section runs its queries (fewer DB round trips per rerun).
- One DB connection + one `AgentService` per browser session in `st.session_state` (psycopg connections are not
  shared between sessions; the service keeps its own event loop so resumed runs work).
- Live model calls only on chat submit; `busy` flag + one-shot `st.chat_input` stop duplicate calls on reruns.
- Approval form (`st.form`) needs operator id + the one-time code typed back; a `deciding` flag ignores repeated
  clicks, and the DB/`decide` refuse a second decision anyway (`not_awaiting_approval`).
- Maps never draw straight lines; unavailable road geometry is listed as UNAVAILABLE.
- Weights are shown separately: planned (executed plans), booked (active bookings), received (received_kg).
  The planned-estimate and received-actual reports are side by side; the diesel price shows its unverified status.
- "Record simulated receipt" exists only to demonstrate received-weight reporting; it is labeled as a simulation
  and needs a confirmation checkbox.
- Events section is a read-only placeholder; it states that autonomous event handling is Phase 7.

**How a frontend team member works on it**
1. Run: `.venv\Scripts\python -m streamlit run app\streamlit_app.py` (schema `bioloop_dashboard`, created and
   seeded automatically; never `public`).
2. Change UI in `app/streamlit_app.py`; put any new query in `bioloop/dashboard_data.py` (parameterized, no user SQL).
3. Test without spending Groq quota: `tests/integration/test_dashboard_app.py` uses AppTest with the scripted model
   (`st.session_state["agent_model"]`) in schema `bioloop_dashboard_test`.
4. Never add a control that approves without a human typing the code; never write to protected schemas.

**Problems met**
- Streamlit 1.68 deprecates `use_container_width` -> `width="stretch"` (kept only for `st_folium`, which has its own API).
- `AppTest.from_file` resolves relative paths from the test file -> absolute path in tests.
- Shell heredocs mangled backslashes in Windows paths while editing docs -> edited with the editor tool instead.

## 11. Phase 7 — events, autonomous replanning, periodic reports, recommendations, static baseline
**Files**
| File | Role |
|---|---|
| `db/migrations/005_events_worker.sql` | event queue columns (attempts, lease, applied_at, affected, dedupe_key, simulated), `worker_heartbeats`, `claim_event()`, plan lineage (`replaces_plan_id`, `event_id`), `bookings.receipt_simulated`, unique periodic reports |
| `bioloop/events.py` | event types, payload validation, pure `apply_to_dataset`, `plan_touched`, `goal_after` |
| `bioloop/worker.py` | `submit_event`, `Worker` (tick/process/apply/replan/reports), `build_prompt`, CLI `main` |
| `scripts/run_worker.py` | worker entry point |
| `bioloop/reports.py` | fulfillment, warnings, factor provenance, `last_complete_period`, `periodic_reports`, `comparison`, `to_csv` |
| `bioloop/recommendations.py` | `recommend(plan, ds, matrix)` |
| `bioloop/static_policy.py` | `static_response(...)` fixed-rule baseline |
| `data/replanning_scenarios.json`, `scripts/replan_scenarios.py` | 13 reproducible scenarios + non-agentic results for Phase 8 |
| `app/streamlit_app.py` | Events page (submit simulated events, worker health, queue, details, comparison, logs), periodic reports + CSV download, recommendations expander, event-origin label on approvals |
| `tests/unit/test_phase7_unit.py`, `tests/integration/test_worker.py`, `test_dashboard_app.py` (events test) | tests |

**Event state machine:** `pending` → (claim) `processing` → `done` | `failed`; retryable provider error → `pending`
with `available_at = now + backoff × attempts`; lease expiry → reclaimable; `attempts` capped by `max_attempts`.
Idempotency: `applied_at` (data change once), reuse of a finished agent run for the event, `dedupe_key` for
submissions (dashboard: type + values + minute), unique periodic report per period.

**Decisions**
- The UI only enqueues; the independent worker applies and replans.
- No LLM call when nothing unexecuted is affected (`no_affected_plans`, `no_change`) — Groq quota.
- Committed bookings are never changed automatically; they are listed in `affected.committed_review`.
- The agent prompt contains only database facts; the model selects tools; numbers in the comparison are computed
  deterministically by the worker.
- Weekly = ISO week (Mon–Sun) in Asia/Amman; monthly = calendar month; previous-period comparison only if the
  previous period has data.
- Static baseline rules are documented in the module docstring; they repair the old plan locally.

**Problems met**
- Scenario S05 (F2 capacity 200): OR-Tools stayed at 600 kg although 800 kg was possible, because local search cannot
  swap a vehicle's whole facility assignment → stage 1 also solves every facility assignment (now 795 kg, upper
  bound 800, still heuristic; the static repair found 800).
- A Supabase pooler connection dropped once mid-test ("server closed the connection unexpectedly"); the test
  passed on rerun. Long test sessions can hit this; the worker loop catches `OperationalError` and continues.
- Event-form duplicate protection initially used a per-render token (double click across reruns could duplicate);
  replaced by a deterministic per-minute key.

**How to run / test / extend**
- Two terminals (same schema): dashboard with `$env:BIOLOOP_DASHBOARD_SCHEMA="bioloop_events_demo"` and the worker
  with `--schema bioloop_events_demo` (see README).
- Deterministic report clock: `scripts/run_worker.py --schema S --once --clock 2026-12-14T09:00+03:00`.
- New event type: add it to `events.EVENT_TYPES`/`validate_event`/`apply_to_dataset`, to the SQL check constraint
  (new migration), to `Worker.apply` and `static_policy`, plus tests.
