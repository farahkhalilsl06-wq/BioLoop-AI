# BioLoop AI — Claude Code project rules

Carbon-aware Hybrid Single-Agent for organic-waste collection and composting routing in Amman (RoboCraft, Green Economy & Energy track).

## Source of truth
- `docs/proposal.docx` — the submitted proposal. **Never modify it.** (sha256 `37e293f75d6bbcefafde25280d09ac454ff20287cad0ff00a3aefc94dee68ac0`)
- `docs/REQUIREMENTS.md` traces every proposal requirement; `docs/PROGRESS.md` records only real, observed results.

## Environment
- Python **3.13** only: `.venv` created with `py -3.13 -m venv .venv` (system default `python` is 3.14 — do not use it).
- Run things with `.venv\Scripts\python ...`. Pinned deps: `requirements.txt` (direct), `requirements-lock.txt` (full).
- Before adding a dependency: `pip install --dry-run --only-binary=:all: <pkg>` on 3.13, then pin it.
- No Docker, WSL, local LLMs, or extra infrastructure.

## Commands
- Unit tests (offline): `.venv\Scripts\python -m pytest`
- Integration tests (real Supabase/SMTP/OpenAI/OSRM from `.env`): `.venv\Scripts\python -m pytest -m integration`
  - Booking tests run in the throwaway schema `bioloop_test` (created and dropped by the test module); never write test bookings to `public`.
- Demo: `scripts/optimize_demo.py [target_kg] [time_limit_s] [max_recovery|target]`
- Agent CLI (real LLM, isolated `bioloop_sandbox` schema): `scripts/agent_cli.py [--reset] [--goal "..."]`
- Dashboard (local only): `.venv\Scripts\python -m streamlit run app\streamlit_app.py` — sandbox schema `bioloop_dashboard`; never writes `public`, `bioloop_sandbox`, `bioloop_demo_user`.
- Event worker: `scripts/run_worker.py --schema bioloop_events_demo [--once] [--clock ISO]` (never approves; replacement plans need a fresh human approval). Scenarios: `scripts/replan_scenarios.py`.
- Evaluation (real LLM, new schemas per tag): `scripts/evaluate.py --tag <new-tag>`. End-to-end demo: `scripts/demo.py plan|report --schema <new bioloop_ schema>`.
- DB: `scripts/migrate.py`, `scripts/seed.py [--reset]`

## Hard rules
- Secrets live only in `.env` (gitignored). Never print, log, commit, or echo them; `.env.example` holds placeholders.
- All operational data is SYNTHETIC; label it so. Never present Haversine/approximate distances as real road-network distances.
- Never fabricate test or integration results. Report failures with their output.
- Business logic and constraint checks are deterministic Python/SQL. The LLM selects tools and explains; tools take IDs, never LLM-supplied quantities.
- Human approval uses native Agents SDK `needs_approval` + serialized `RunState`; the DB (`approvals`, `executions`) is an additional enforcement layer, not a replacement. Claude must never approve agent executions itself; demos stop at the human decision.
- LLM: OpenAI Agents SDK. Active: GPT-OSS 120B on Groq (`LLM_PROVIDER=groq`, free tier). Supported: OpenAI `gpt-4.1-mini` (`LLM_PROVIDER=openai`, paid credits; tested for initial planning; do not use without the owner's request). Keep tool outputs short.
- Execution must re-validate plan version, plan hash, live constraints, approval validity and idempotency key inside one DB transaction (`book_plan()` in `003_book_plan.sql`). Only `human:<id>` identities may approve; never add an approval path for agents/workers.
- DB connections are autocommit; wrap units of work in `with conn.transaction()`. Send email only after the booking transaction commits.
- Recovered-waste impact counts only `received_kg`; planned estimates are reported separately.
- MVP limitation: one trip per vehicle per day (depot → pickups → one facility → depot). Do not claim multi-trip optimization.
- Code, identifiers and docs in English; explanations to the project owner in Arabic with English technical terms.
- Ask before destructive actions, paid services, or major architecture changes.

## Layout
`bioloop/` core modules (config, models, data, db, and later osrm, validation, optimizer, carbon_engine, execution, notifier, reports, baselines, agent/, worker) · `db/migrations/` SQL · `data/` synthetic dataset + emission factors · `scripts/` CLI entry points · `tests/unit`, `tests/integration` · `app/streamlit_app.py` dashboard (thin UI over `bioloop/dashboard_data.py` and `bioloop/maps.py`).
