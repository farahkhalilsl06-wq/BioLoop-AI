# BioLoop AI

A carbon-aware agent that plans the collection of sorted organic waste from markets, restaurants and hotels in Amman and routes it to composting facilities instead of landfill. Built for RoboCraft — Green Economy & Energy track (team Agentic Mind).

> **Data notice:** all sources, facilities, vehicles and requests in `data/` are **synthetic** and do not represent real businesses. Road distances come from OpenStreetMap via OSRM (cached real road matrix, free-flow times, no traffic). See *Assumptions and limitations* below.

## Stack
Python 3.13 · OpenAI Agents SDK (active: OpenAI gpt-4.1-mini, `LLM_PROVIDER=openai`; fallback: GPT-OSS 120B hosted by Groq, `LLM_PROVIDER=groq`) · Supabase (PostgreSQL) · Google OR-Tools · OSRM/OpenStreetMap · Streamlit + Folium · Pandas/NumPy · SMTP · Python event worker.

## Setup (Windows)
```powershell
py -3.13 -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
copy .env.example .env      # then fill in your own values (never commit .env)
.venv\Scripts\python -m pytest              # offline unit tests
.venv\Scripts\python scripts\migrate.py     # needs DATABASE_URL
.venv\Scripts\python scripts\seed.py
.venv\Scripts\python scripts\fetch_osrm.py   # reuses the cached real road matrix unless --refresh
.venv\Scripts\python -m pytest -m integration
.venv\Scripts\python scripts\agent_cli.py --reset   # real agent, isolated sandbox schema, human approval
```

## Dashboard (local only)
```powershell
cd C:\Users\Syndictech\BioLoop-AI
.venv\Scripts\python -m streamlit run app\streamlit_app.py
```
Opens http://localhost:8501 on the AI Agent page. Five sections (Arabic labels): AI Agent, Collection Plans,
Approvals & Execution, Events & Replanning, Impact Reports; Overview, Operations Data and technical details are
under the sidebar's "⚙️ متقدم" (Advanced) expander. Data lives in the sandbox schema `bioloop_dashboard` (created and
seeded on first start); `public`, `bioloop_sandbox` and `bioloop_demo_user` are never written. Optional:
`$env:BIOLOOP_DASHBOARD_SCHEMA="bioloop_dashboard_2"` (must start with `bioloop_`). Do not deploy publicly.

## Event workflow demo (two PowerShell terminals, same isolated schema)
Terminal 1 - dashboard:
```powershell
cd C:\Users\Syndictech\BioLoop-AI
$env:BIOLOOP_DASHBOARD_SCHEMA="bioloop_events_demo"
.venv\Scripts\python -m streamlit run app\streamlit_app.py --server.port 8502
```
Terminal 2 - worker:
```powershell
cd C:\Users\Syndictech\BioLoop-AI
.venv\Scripts\python scripts\run_worker.py --schema bioloop_events_demo --poll 10
```
Optional deterministic report clock (one tick): `.venv\Scripts\python scripts\run_worker.py --schema bioloop_events_demo --once --clock 2026-12-14T09:00+03:00`.
Replanning scenarios for Phase 8 (no LLM): `.venv\Scripts\python scripts\replan_scenarios.py 2`.

## End-to-end demo (one new isolated schema)
```powershell
.venv\Scripts\python scripts\demo.py plan --schema bioloop_demo_final      # plan -> approval gate -> F1 capacity drop -> replanning
$env:BIOLOOP_DASHBOARD_SCHEMA="bioloop_demo_final"; .venv\Scripts\python -m streamlit run app\streamlit_app.py
#   human: 'Approvals & Execution' -> issue a new one-time code -> approve -> atomic booking + email to TEST_INBOX
.venv\Scripts\python scripts\demo.py report --schema bioloop_demo_final    # simulated receipt + impact report + recommendations + per-source reports
```
Evaluation (live agent vs baselines, new schemas per tag): `.venv\Scripts\python scripts\evaluate.py --tag <new-tag>`; results in [docs/EVALUATION.md](docs/EVALUATION.md).

## Source-specific reports
Impact Reports → "تقرير حسب المصدر" (source + day/week/month), and the agent's `generate_report` tool with `source_id`:
registered, eligible, needs-info, rejected, booked (planned) and received kg (actual vs SIMULATED kept apart), allocated
transport/cost (per trip by the source's share of booked weight, so allocations sum to the trip totals), estimated
avoided landfill, composting and net CO2e, and request-level actions from validation evidence, and an estimated compost output (reference
yield, see below; actual and simulated receipts separate). Within the existing dashboard; no separate portal or login.

## Assumptions and limitations
- **Synthetic data:** all sources, facilities, vehicles, requests and receipts are synthetic; receipts in demos are simulated and labelled `receipt_simulated`.
- **Economics:** diesel 0.900 JOD/L for December 2026 — official Fuel Pricing Committee decision reported by Petra on 2026-11-30 (verified by the owner); operating costs are assumptions in `data/`.
- **Compost estimate:** reference yield 0.19 ± 0.07 kg compost per kg received waste (20 Sri Lankan facilities, https://doi.org/10.3389/fsufs.2021.748391), configurable in `data/emission_factors.json`; a reference estimate, not actual production or a Jordanian measurement; shown separately for actual and simulated receipts.
- **Emission factors:** US EPA WARM v16 / GHG Emission Factors Hub reference values, not Jordanian measurements; all CO2e results are estimates. Only received weight counts as recovered; planned values are labelled estimates.
- **Routing:** OSRM free-flow travel times (no traffic); one trip per vehicle per day; cost/CO2 optimality is heuristic (time-limited OR-Tools), weight optimality proven only when it equals the upper bound.

## Docs
- [Architecture](docs/ARCHITECTURE.md)
- [Requirements traceability](docs/REQUIREMENTS.md)
- [Implementation plan & roadmap](docs/IMPLEMENTATION_PLAN.md)
- [Progress log](docs/PROGRESS.md)
- [Evaluation](docs/EVALUATION.md)
- [Development history & handover](docs/DEVELOPMENT_HISTORY.md)
- Original proposal: `docs/proposal.docx` (unchanged)
