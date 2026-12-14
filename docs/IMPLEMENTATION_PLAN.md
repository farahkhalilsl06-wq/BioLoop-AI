# Implementation Plan (Dec 6–15, 2026)

Target: integrated MVP by **Dec 10**; team improvements, evaluation and demo prep through Dec 15.

| Phase | Dates | Scope | Acceptance criteria |
|---|---|---|---|
| P0 Docs & repo | Dec 6 | CLAUDE.md, README, docs, git init, .gitignore, .env.example | proposal hash unchanged; no secrets tracked |
| P1 Foundation | Dec 6 | venv 3.13, pinned deps, config, models, synthetic data, schema migration, migrate/seed scripts | unit tests pass; imports OK; with Supabase: migrate + seed give 1/5/2/2/20 rows and unique constraints reject duplicates (integration test) |
| P2 Distances, impact, validation | Dec 7 | `osrm.py` (real `/table` call, cache + provenance, labeled haversine fallback), `carbon_engine.py`, `validation.py` | golden tests reproduce proposal examples (A: 9.6 L / 9.72 JOD / 25.92 kg; B: 6 L / 12.20 JOD / 16.20 kg, −37.5%; net 800 kg = 119.1 kg CO2e); negative net shown; missing factor → net suspended with assumptions; real OSRM matrix cached |
| P3 Optimizer & baselines | Dec 7–8 | `optimizer.py` (OR-Tools, facility per vehicle combos × cost/emission profiles, disjunction penalties by weight, cross-vehicle facility capacity), `baselines.py` | independent validator finds 0 violations; depot→stops→facility→depot incl. service/unload times; fixed cost once per trip; ≥2 alternatives; effective-weight ranking per target semantics |
| P4 Execution | Dec 8 | `003_book_plan.sql`, `execution.py`, `notifier.py` | same key twice → one booking; no/invalid/old-hash approval → refused; stale plan → refused; capacity drop after approval → rollback; concurrent bookings cannot overbook; SMTP failure keeps booking, retry sends once; real email received (manual check) |
| P5 Agent | Dec 9 | 7 tools, instructions, native HITL with RunState persisted in `agent_runs` | early spike: pause → serialize → resume approve/reject works with real API; different goals produce different tool sequences; missing data → asks for completion; no execution before approval |
| P6 Dashboard | Dec 9–10 | Streamlit tabs: Agent, Map & Plans, Operations Data, Approvals & Events, Impact Reports | all tabs on live DB data; simulated items labeled |
| P7 Worker & replanning | Dec 10 | `worker.py`, `reports.py` | injected breakdown/capacity drop → stale + invalid approval + new version or explained infeasibility + new approval; weekly/monthly reports auto-generated (received basis) |
| **MVP integrated** | **Dec 10** | demo scenario runs end-to-end | |
| P8 Evaluation (team) | Dec 11–12 | `scripts/evaluate.py`, failure tests, 3 baselines, ≥10 replanning cases | KPIs table; targets of proposal §6 measured, not assumed |
| P9 Polish & demo | Dec 13–15 | bug fixes, docs, rehearsal | `scripts/demo.py` + dashboard walkthrough |

## Team split after MVP (matches proposal roles)
1. Agent, tools, decisions, replanning (`agent/`, `worker.py`)
2. Database, routing engine, constraints (`db/`, `optimizer.py`, `execution.py`)
3. Data quality, carbon engine, reports, KPIs (`data/`, `carbon_engine.py`, `reports.py`, evaluation)
4. UI, maps, approvals, notifications, integration (`app/`, `notifier.py`)
