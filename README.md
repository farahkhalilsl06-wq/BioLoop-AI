# BioLoop AI

A carbon-aware agent that plans the collection of sorted organic waste from markets, restaurants and hotels in Amman and routes it to composting facilities instead of landfill. Built for RoboCraft — Green Economy & Energy track (team Agentic Mind).

> **Data notice:** all sources, facilities, vehicles and requests in `data/` are **synthetic** and do not represent real businesses. Road distances will come from OpenStreetMap via OSRM. Emission factors are US EPA reference values, not Jordanian measurements.

## Stack
Python 3.13 · OpenAI Agents SDK (active model: OpenAI gpt-4.1-mini; fallback: OpenAI GPT-OSS 120B hosted by Groq via LLM_PROVIDER=groq) · Supabase (PostgreSQL) · Google OR-Tools · OSRM/OpenStreetMap · Streamlit + Folium · Pandas/NumPy · SMTP · Python event worker.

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

## Docs
- [Architecture](docs/ARCHITECTURE.md)
- [Requirements traceability](docs/REQUIREMENTS.md)
- [Implementation plan & roadmap](docs/IMPLEMENTATION_PLAN.md)
- [Progress log](docs/PROGRESS.md)
- [Development history & handover](docs/DEVELOPMENT_HISTORY.md)
- Original proposal: `docs/proposal.docx` (unchanged)
