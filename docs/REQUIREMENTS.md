# Requirements Traceability

Derived from `docs/proposal.docx` (sections 1–6). Status: ✅ done & tested · 🟡 partial (foundation only) · ⬜ not started.

| ID | Requirement (proposal) | Component | Verification | Status |
|---|---|---|---|---|
| R1 | Hybrid Single-Agent, Python + OpenAI Agents SDK/API; picks from 7 tools by state/results, no fixed sequence (§3) | agent/ | eval: different goals → different tool sequences in `agent_logs` | ✅ Agents SDK + 7 tools, model-selected (GPT-OSS on Groq) |
| R2 | `get_operations_data`: requests, capacities, windows, vehicle/facility availability from Supabase (§3) | agent/tools, db.py | integration | ✅ |
| R3 | `validate_requests`: type, weight, sorting; suspend incomplete/contaminated, ask for completion (§3) | validation.py | unit | ✅ engine + tool |
| R4 | `optimize_routes`: OSRM distances/times + OR-Tools alternatives; each trip ends at one facility then returns (§3) | osrm.py, optimizer.py | unit | ✅ OSRM real matrix + OR-Tools optimizer + tool |
| R5 | Constraints: vehicle capacity, facility capacity, time windows, eligibility; never bypassed (§3) | optimizer.py, validation.py, SQL | unit + integration | ✅ optimizer + independent validator + DB constraints; booking re-check Phase 4 |
| R6 | Maximize eligible weight first; then cheapest / lowest-emission among equal quantity; explain trade-off; show unserved; no global-optimality claim (§3) | optimizer.py, agent | unit | ✅ two-stage lexicographic optimizer, unserved reasons; agent explanation Phase 5 |
| R7 | `calculate_impact`: cost & emissions (§3, §6 methodology) | carbon_engine.py | golden tests | ✅ engine + tool |
| R8 | `validate_plan`: constraint check (§3) | validation.py | unit | ✅ engine + tool |
| R9 | Streamlit shows plans & maps; agent pauses via SDK Approval until a specific version is approved (§3) | agent/, app/ | integration + AppTest | ✅ native SDK HITL + DB binding; approvals in CLI and Streamlit (plans + road maps) |
| R10 | `execute_plan` after re-validation: Supabase booking + capacity reservation (§3) | execution.py, 003 SQL | integration | ✅ `book_plan()` + execution.py + tool |
| R11 | Real SMTP email to project test inbox (§3) | notifier.py | integration (manual inbox check) | ✅ Gmail SMTP (port 465) verified: live test + end-to-end booking email received 2026-12-14 |
| R12 | `generate_report`: reports & recommendations (§3, §6) | reports.py | unit | ✅ DB-based reports + deterministic recommendations (`recommendations.py`) |
| R13 | Event worker polls Supabase events; facility capacity drop, vehicle breakdown, goal change → identify affected requests, replan or explain, new approval (§3) | worker.py | integration (mocked + live Groq) | ✅ `worker.py`: claim/lease/retry, apply, stale+invalidate, agentic replanning, fresh approval |
| R14 | Log tool calls, decisions, plan versions (§3) | agent_logs, plans | integration | ✅ agent_logs, agent_runs, plan versions |
| R15 | Worker produces periodic reports automatically without approval (§3) | worker.py | integration | ✅ weekly/monthly (Asia/Amman), once per period, CSV |
| R16 | Tested vs plain optimization and static automation (§3, §6) | baselines.py | eval | 🟡 13 scenarios prepared; plain OR-Tools + static + nearest results produced; agentic comparison Phase 8 |
| R17 | No unknown/hazardous materials, no invented data, no payments/contracts (§3) | validation.py, tool design | failure tests | 🟡 data + types |
| R18 | Atomic DB transaction re-checks constraints and plan version; unique id prevents duplicate bookings; rejection prevents booking; material change voids approval; email failure → resend without re-booking; digital test environment only (§3) | 003 SQL, notifier | integration + failure | ✅ (real email retry pending SMTP config) |
| R19 | One Amman area on real road network; 5 sources (CSV), 2 facilities (CSV/JSON), 2 different vehicles, 20 requests; all synthetic and declared (§4) | data/ | unit | ✅ |
| R20 | Roads/distances/times via OSM + OSRM API; EPA WARM v16 & GHG Hub factors; official Jordanian fuel price for the month; assumed operating costs (§4) | osrm.py, emission_factors.json | unit + integration | ✅ OSRM real matrix cached w/ provenance; 🟡 Dec 2026 diesel 0.900 JOD/L from secondary sources, official MEMR PDF not machine-read |
| R21 | Store data, decision logs, bookings, events, reports in Supabase/PostgreSQL; check completeness, consistency, duplicates (§4) | db, data.py | unit + integration | 🟡 |
| R22 | Test missing info, contamination, window conflicts, capacity changes, vehicle breakdown (§4) | tests | failure tests | 🟡 data scenarios |
| R23 | `carbon_engine.py`: cost and net CO2e vs landfill (§6) | carbon_engine.py | golden tests | ✅ |
| R24 | Weekly & monthly reports via Streamlit/CSV: recovered weight, avoided landfill, transport, composting, net and per-ton intensity, comparison to previous period (§6) | reports.py | unit + integration | ✅ incl. previous-period comparison, fulfillment, warnings, CSV, dashboard |
| R25 | OR-Tools simulated recommendations (trip merging, route, vehicle, facility) ranked by cost/impact/constraints, never executed without approval (§6) | reports.py | unit | ✅ `recommendations.py` (same weight, identical constraints, simulation only) |
| R26 | Count received quantities only; label simulation; show assumptions/sensitivity or suspend net when data missing; US factors are reference, results are estimates (§6) | carbon_engine.py, reports.py | unit | ✅ engine: planned vs received bases, net suspended on missing factors; report UI Phase 6–7 |
| R27 | Methodology: fuel, cost = fuel + operating, CO2 (+CH4/N2O if available), avoided landfill, composting = fugitive + energy, net; unified units; collection + delivery + return without double counting (§6) | carbon_engine.py | golden: A 9.72 JOD/25.92 kg; B 12.20 JOD/16.20 kg; net 119.1 kg | ✅ |
| R28 | KPIs: recovered weight, % served, JOD/kg, kg CO2e/t, vehicle utilization, planning & recovery time, manual interventions (§6) | evaluation | eval | ⬜ |
| R29 | Targets: 100% executed plans feasible; 0 duplicate bookings / 0 execution without approval; ≥90% replanning success in ≥10 cases with a valid alternative; reports match independent calculation (§6) | evaluation | eval | ⬜ |
| R30 | Baselines: nearest compatible facility, OR-Tools without agent, static event automation — same data/constraints/goals (§6) | baselines.py | eval | ✅ nearest-facility, plain OR-Tools, static event automation (`static_policy.py`); agentic comparison Phase 8 |
| R31 | Demo: 800 kg goal, incomplete request, two plans, capacity drop before approval, replanning, approval + booking + real email, simulated receipt, report (§6) | scripts/demo.py | E2E | ⬜ |
| R32 | Also test: broken vehicle, rejection, email failure, missing data, duplicates, factor changes, negative net (§6) | tests | failure | ⬜ |
| R33 | Stack: Python, Agents SDK, Supabase, OR-Tools + OSRM, Streamlit + Folium, Pandas/NumPy, event worker, SMTP, GitHub (§5) | requirements.txt | dependency smoke test | ✅ installed & imported |

## Explicit MVP simplifications
- One trip per vehicle per day (depot → pickups → one facility → depot). Not claimed as multi-trip optimization.
- Single service day, single operator, single area (as in proposal).
