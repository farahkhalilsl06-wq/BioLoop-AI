# ♻️ BioLoop AI

### Carbon-Aware Organic Waste-to-Compost Agent

**Team:** Agentic Mind  
**Competition:** RoboCraft 2.0.0  
**Track:** Green Economy & Energy

## 1. Project Overview

BioLoop AI is an agentic AI system that coordinates the collection of sorted organic waste from markets, restaurants, and hotels in Amman and routes it to composting facilities.

The system combines autonomous planning, mathematical route optimization, environmental impact assessment, event-driven replanning, and human-approved execution.

### Target Users

- Waste management and collection companies.
- Restaurants, hotels, and produce markets.
- Composting facilities.
- Transportation and logistics operators.
- Environmental and sustainability officers.

The current MVP provides a centralized operations dashboard.

## 2. Main Features

- Natural-language interaction with an AI agent.
- Waste eligibility and operational constraint validation.
- Carbon-aware route optimization.
- Interactive route maps and ordered collection stops.
- Autonomous event-driven replanning.
- Human-in-the-loop approval before booking.
- Atomic database booking and real email notifications.
- Daily, weekly, and monthly environmental reporting.
- Source-specific sustainability reports and recommendations.
- Estimated compost production using a documented reference yield.

## 3. Technology Stack

| Component | Technology |
|---|---|
| Programming language | Python 3.13 |
| Agent framework | OpenAI Agents SDK |
| Active model | OpenAI GPT-4.1-mini |
| Alternative provider | GPT-OSS 120B via Groq |
| Database | Supabase / PostgreSQL |
| Optimization | Google OR-Tools |
| Road network | OpenStreetMap / OSRM |
| Dashboard | Streamlit |
| Maps | Folium |
| Data processing | Pandas / NumPy |
| Notifications | SMTP |
| Event monitoring | Python event worker |

## 4. Agent Tools

The agent dynamically selects from seven tools:

| Tool | Purpose |
|---|---|
| `get_operations_data` | Retrieve operational data |
| `validate_requests` | Validate collection eligibility |
| `optimize_routes` | Generate feasible collection plans |
| `calculate_impact` | Calculate economic and environmental impact |
| `validate_plan` | Check operational constraints |
| `execute_plan` | Request human approval and execute an approved plan |
| `generate_report` | Generate overall or source-specific reports |

The LLM interprets goals, selects tools, and explains decisions. Numerical calculations and constraint enforcement are performed by deterministic Python and SQL components.

## 5. Installation and Setup

### Prerequisites

- Python 3.13
- Git
- Internet connection for external services
- Supabase PostgreSQL database
- OpenAI API key, or a Groq API key
- SMTP credentials and a test inbox for email notifications

### Clone the Repository

```powershell
git clone https://github.com/farahkhalilsl06-wq/BioLoop-AI.git
cd BioLoop-AI
```

Access permission is required while the repository is private.

### Install Dependencies

```powershell
py -3.13 -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
```

### Configure Environment Variables

```powershell
copy .env.example .env
```

Open `.env` and enter your own configuration values using `.env.example` as the reference.

Configure:

- `DATABASE_URL`
- `LLM_PROVIDER=openai`
- `OPENAI_API_KEY`
- `GROQ_API_KEY` (optional alternative)
- `SMTP_HOST`
- `SMTP_PORT`
- `SMTP_USER`
- `SMTP_PASSWORD`
- `SMTP_FROM`
- `TEST_INBOX`

For the tested Gmail SMTP configuration, port 465 is used.

Never commit or share `.env` or real credentials.

## 6. Running the Dashboard

Run the following from the repository root:

```powershell
$env:BIOLOOP_DASHBOARD_SCHEMA="bioloop_review_demo"
.venv\Scripts\python -m streamlit run app\streamlit_app.py --server.port 8501
```

Open:

http://localhost:8501

The dashboard creates and seeds its isolated schema on first start.

Schema names must start with `bioloop_`. Use a new schema for a fresh demonstration to avoid previously booked resources.

### Dashboard Sections

1. AI Agent — المساعد الذكي
2. Collection Plans — خطط الجمع
3. Approvals & Execution — الموافقات والتنفيذ
4. Events & Replanning — الأحداث وإعادة التخطيط
5. Impact Reports — تقارير الأثر

Additional operational data and technical details are available under the Advanced section.

The MVP is intended for local operation, not unrestricted public deployment.

## 7. Example Agent Prompts

The following prompts can be used to demonstrate the agent.

### Planning

> Plan the maximum possible collection of eligible organic waste. Explain the quantities, exclusions, costs, emissions, and ordered stops for each vehicle.

> خطط لجمع 800 كغم على الأقل من المخلفات العضوية المؤهلة، ووضح المسارات والتكاليف والانبعاثات.

### Validation

> Explain which collection requests are rejected or need additional information and why.

### Booking

> Request execution of the recommended plan using its plan ID.

The agent must stop at the human approval gate before booking.

### Reporting

> Generate an environmental impact report for the service day.

> اعرض تقرير الأثر البيئي الخاص بالمطعم S4، ووضح الكميات والتوصيات والسماد المتوقع إنتاجه.

## 8. Autonomous Event Monitoring

Use two PowerShell terminals from the repository root.

Terminal 1 — Dashboard:

```powershell
$env:BIOLOOP_DASHBOARD_SCHEMA="bioloop_events_demo"
.venv\Scripts\python -m streamlit run app\streamlit_app.py --server.port 8502
```

Terminal 2 — Event Worker:

```powershell
.venv\Scripts\python scripts\run_worker.py --schema bioloop_events_demo --poll 10
```

Open http://localhost:8502.

Create a facility capacity-drop or vehicle-breakdown event through Events & Replanning.

The worker detects the event, invalidates outdated active plans, and initiates agentic replanning. Replacement plans require fresh human approval.

Optional deterministic report clock:

```powershell
.venv\Scripts\python scripts\run_worker.py --schema bioloop_events_demo --once --clock 2026-12-14T09:00+03:00
```

## 9. Reproducible End-to-End Demo

Choose a new, unused schema name.

### Step 1 — Planning and Replanning

```powershell
.venv\Scripts\python scripts\demo.py plan --schema bioloop_review_e2e
```

The demonstration creates an initial collection plan, reaches the approval gate, simulates a facility capacity drop, and generates a replacement plan.

### Step 2 — Human Approval

```powershell
$env:BIOLOOP_DASHBOARD_SCHEMA="bioloop_review_e2e"
.venv\Scripts\python -m streamlit run app\streamlit_app.py
```

Open Approvals & Execution:

1. Locate the pending replacement plan.
2. Generate a new one-time approval code.
3. Enter a valid operator ID and the approval code.
4. Approve and execute.
5. Verify the booking and notification.

Execution is performed atomically in PostgreSQL. The notification email is sent to the configured test inbox after a successful booking.

### Step 3 — Environmental Reporting

In another terminal:

```powershell
.venv\Scripts\python scripts\demo.py report --schema bioloop_review_e2e
```

This records a clearly labelled simulated receipt and produces environmental reports, recommendations, and source-specific reports.

The demo uses the synthetic dataset's fixed service date, 2026-12-10.

## 10. Environmental and Source-Specific Reports

Impact Reports supports overall and individual waste-source reporting by day, week, or month.

Reports include:

- Registered, eligible, rejected, and booked waste.
- Actual and simulated received quantities, reported separately.
- Allocated transportation costs and emissions.
- Estimated avoided landfill emissions.
- Estimated composting emissions.
- Estimated net avoided CO₂e.
- Estimated compost production.
- Evidence-based recommendations.

Shared transportation costs and emissions are allocated proportionally by booked weight within each trip to avoid double counting.

Source reports are also available through the existing `generate_report` agent tool using `source_id`.

## 11. Evaluation Results

### Live Agent Replanning

| Metric | Result |
|---|---|
| Successful OpenAI replanning scenarios | 13/13 |
| Measured success rate | 100% |
| Proposal target | ≥90% |
| Mean replanning latency | 24.5 seconds |
| Outdated plan executions blocked | 13/13 |
| Unauthorized bookings during evaluation | 0 |

These results apply to the tested synthetic scenarios and are not a guarantee of performance under all future conditions.

### Verified End-to-End Demo

| Metric | Result |
|---|---|
| Planned and booked waste | 800 kg |
| Collection requests | 9 |
| Planned distance | 62.388 km |
| Estimated transportation cost | 17.25 JOD |
| Estimated transport emissions | 22.87 kg CO₂e |
| Estimated net avoided emissions | 113.23 kg CO₂e |
| Reference estimated compost output | 152 kg |
| Actual field receipts | 0 kg |
| Simulated receipts | 800 kg |
| Email notification | Successfully delivered |

### Software Testing

- Latest full unit-test run before final reporting changes: 181 passed.
- Latest affected integration-test run before final reporting changes: 42 passed.
- Focused tests following the final compost estimate and reporting changes: 60 passed.
- Complete live workflow: planning, replanning, human approval, database booking, email delivery, and simulated receipt reporting verified.

Full suites were not rerun after the final focused changes.

The agent was compared with plain OR-Tools, static event automation, and nearest-compatible-facility methods. Its added value is goal interpretation, tool orchestration, event handling, explanation, and safe execution rather than guaranteed mathematical superiority.

See [Evaluation](docs/EVALUATION.md) for detailed results.

## 12. Developer Commands

Run tests:

```powershell
.venv\Scripts\python -m pytest
.venv\Scripts\python -m pytest -m integration
```

Integration tests require a configured database.

Database preparation:

```powershell
.venv\Scripts\python scripts\migrate.py
.venv\Scripts\python scripts\seed.py
```

Road matrix:

```powershell
.venv\Scripts\python scripts\fetch_osrm.py
```

The existing cached road matrix is reused unless refreshed.

Agent CLI:

```powershell
.venv\Scripts\python scripts\agent_cli.py
```

Deterministic baseline evaluation:

```powershell
.venv\Scripts\python scripts\replan_scenarios.py 2
```

Live evaluation:

```powershell
.venv\Scripts\python scripts\evaluate.py --tag review01
```

Use a new evaluation tag. Live evaluation requires API quota and creates isolated database schemas.

## 13. Data Sources, Assumptions and Limitations

- **Operational data:** All sources, facilities, vehicles, collection requests, and demonstration receipts are synthetic. They do not represent real participating businesses.
- **Road network:** Real OpenStreetMap road data through OSRM, using cached distances and free-flow travel times without live traffic.
- **Diesel:** 0.900 JOD/L for December 2026, documented in the project as the Fuel Pricing Committee decision reported by Petra on 30 November 2026. Other operating costs are assumptions.
- **Emission factors:** US EPA WARM v16 and GHG Emission Factors Hub reference values, not Jordanian field measurements.
- **Compost production:** Configurable reference yield of 0.19 ± 0.07 kg compost per kg received waste, based on a study of 20 Sri Lankan composting facilities. [Reference study](https://doi.org/10.3389/fsufs.2021.748391). This is an estimate, not measured production.
- **Optimization:** Time-limited heuristic optimization; mathematical optimality is not guaranteed for every objective.
- **Operational scope:** One trip per vehicle per day within the current MVP.
- **Execution:** Real digital bookings and notifications in a test environment, not physical waste collection.
- **Security:** Local demonstration dashboard; no independent multi-tenant authentication system.

## 14. Documentation

- [Architecture](docs/ARCHITECTURE.md)
- [Requirements Traceability](docs/REQUIREMENTS.md)
- [Implementation Plan](docs/IMPLEMENTATION_PLAN.md)
- [Progress Log](docs/PROGRESS.md)
- [Evaluation](docs/EVALUATION.md)
- [Development History and Handover](docs/DEVELOPMENT_HISTORY.md)
- [Original Phase 1 Proposal](docs/proposal.docx)

---

**BioLoop AI — Agentic Mind**

Turning organic waste into circular-economy opportunities through intelligent coordination and environmentally responsible planning.