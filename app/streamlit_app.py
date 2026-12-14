"""BioLoop AI operator dashboard (local only).

Launch:  .venv\\Scripts\\python -m streamlit run app/streamlit_app.py
Data:    sandbox schema BIOLOOP_DASHBOARD_SCHEMA (default bioloop_dashboard); public is never written.
Agent:   AgentService (OpenAI Agents SDK, GPT-OSS on Groq) - live model calls happen ONLY when the user
         submits a chat message. Approvals go through AgentService.decide (trusted app side).
"""
import html
import json
import time
import uuid
import os
import sys
from datetime import date
from pathlib import Path

import pandas as pd
import streamlit as st

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bioloop import dashboard_data as dd  # noqa: E402
from bioloop.agent.service import AgentError, AgentService  # noqa: E402
from bioloop.agent.tools import smtp_configured  # noqa: E402
from bioloop.config import load_settings, redact  # noqa: E402
from bioloop.data import load_dataset  # noqa: E402
from bioloop.maps import operations_map, plan_map  # noqa: E402
from bioloop.osrm import load_cache, locations  # noqa: E402
from bioloop.plans import PlanError, get_plan  # noqa: E402
from bioloop.reports import generate_report  # noqa: E402

SERVICE_DATE = date(2026, 12, 10)   # fixed planning day of the synthetic demo dataset (data/requests.csv), not today
SECTIONS = ["Overview", "AI Agent", "Route Plans", "Operations Data", "Approvals", "Executions", "Events",
            "Impact Reports"]
ERRORS = {"rate_limited": "LLM provider rate limit reached. Wait about a minute and try again.",
          "insufficient_quota": "The LLM provider account has no credits left (billing). Add credits or set "
                                "LLM_PROVIDER=groq in .env and restart.",
          "invalid_credentials": "The LLM provider rejected the API key (check OPENAI_API_KEY or GROQ_API_KEY in .env).",
          "timeout": "The LLM provider timed out. Try again.", "provider_unreachable": "LLM provider unreachable.",
          "max_turns_exceeded": "The agent used too many steps; try a more specific goal."}

st.set_page_config(page_title="BioLoop AI", page_icon="♻️", layout="wide")
st.markdown("""<style>
  [data-testid="stChatMessageContent"] p, [data-testid="stChatMessageContent"] li,
  [data-testid="stMarkdownContainer"] p { unicode-bidi: plaintext; text-align: start; }
  [data-testid="stMetric"] { background: #f0fdf4; border: 1px solid #bbf7d0; border-radius: 10px; padding: 10px 14px; }
  .bl-tag { display:inline-block; padding:2px 8px; margin:2px; border-radius:999px; background:#dcfce7;
            color:#14532d; font-size:0.8rem; border:1px solid #86efac; }
  .bl-warn { background:#fffbeb; border:1px solid #fcd34d; border-radius:8px; padding:8px 12px; color:#78350f; }
</style>""", unsafe_allow_html=True)

settings = load_settings()
try:
    SCHEMA = dd.dashboard_schema(os.environ.get("BIOLOOP_DASHBOARD_SCHEMA"))
except ValueError as e:
    st.error(str(e))
    st.stop()


@st.cache_resource
def road_matrix():
    return load_cache(locations(load_dataset()))


def conn():
    c = st.session_state.get("conn")
    if c is None or c.closed:
        try:
            c = dd.open_dashboard(settings, SCHEMA)
        except Exception as e:  # noqa: BLE001
            st.error(f"Database unavailable: {redact(str(e), settings)}")
            st.stop()
        st.session_state["conn"] = c
    return c


def service() -> AgentService:
    svc = st.session_state.get("svc")
    if svc is None:
        try:
            svc = AgentService(conn(), settings, road_matrix(), service_date=SERVICE_DATE,
                               model=st.session_state.get("agent_model"))   # agent_model: test hook (mocked LLM)
        except Exception as e:  # noqa: BLE001
            st.error(f"Agent unavailable: {redact(str(e), settings)}")
            st.stop()
        st.session_state["svc"] = svc
    return svc


def tags(items) -> str:
    return "".join(f'<span class="bl-tag">{html.escape(str(i))}</span>' for i in items)


def flash():
    for kind, msg in st.session_state.pop("flash", []):
        getattr(st, kind)(msg)


def add_flash(kind: str, msg: str):
    st.session_state.setdefault("flash", []).append((kind, msg))


def show_map(m, key: str):
    from streamlit_folium import st_folium
    st_folium(m, height=460, use_container_width=True, returned_objects=[], key=key)


# ---- sidebar -----------------------------------------------------------------------------------
with st.sidebar:
    st.markdown("## ♻️ BioLoop AI")
    st.caption("Carbon-aware organic waste collection · Amman · synthetic data on real roads")
    section = st.radio("Section", SECTIONS, key="section", label_visibility="collapsed")
    st.divider()
    st.caption(f"Data schema: `{SCHEMA}` (sandbox) · demo dataset planning day {SERVICE_DATE} "
               f"(synthetic, fixed) · today {date.today()}")
    st.caption(f"Model: `{settings.llm_model}` via {settings.llm_provider} (OpenAI Agents SDK)")
    st.caption("Email: " + ("SMTP configured" if smtp_configured(settings)
                            else "SMTP **not configured** - notifications stay in the outbox"))
    with st.expander("Trust boundary"):
        st.write("Local MVP without user authentication: whoever uses this dashboard on this computer and sees the "
                 "one-time approval code acts as the operator. The agent cannot approve; approvals are recorded in "
                 "PostgreSQL and checked again inside the booking transaction.")
    if st.button("Refresh data", width="stretch"):
        st.rerun()
    with st.expander("Danger zone"):
        if SCHEMA != dd.DASHBOARD_SCHEMA:
            st.caption("Reset is only available for the default dashboard sandbox.")
        else:
            text = st.text_input(f"Type RESET {dd.DASHBOARD_SCHEMA} to clear runs, plans and bookings of this sandbox",
                                 key="reset_text")
            if st.button("Reset dashboard sandbox", type="secondary", disabled=text != f"RESET {dd.DASHBOARD_SCHEMA}"):
                dd.reset_dashboard(conn(), SCHEMA, text)
                st.session_state.update(chat=[], codes={})
                add_flash("success", "Dashboard sandbox reset (runtime tables cleared, synthetic data re-seeded).")
                st.rerun()

st.session_state.setdefault("chat", [])
st.session_state.setdefault("codes", {})
flash()
c = conn()


# ---- sections ----------------------------------------------------------------------------------
def overview():
    st.title("Operations overview")
    ops = dd.operations(c, SERVICE_DATE)
    k = dd.kpis(c, ops)
    a, b, d, e = st.columns(4)
    a.metric("Collection requests", k["requests"], help="All requests for the service day")
    b.metric("Eligible", k["eligible"], f"{k['eligible_kg']:.0f} kg eligible", delta_color="off")
    d.metric("Need information", k["needs_info"])
    e.metric("Rejected", k["rejected"])
    a, b, d, e = st.columns(4)
    a.metric("Vehicles available", f"{k['vehicles_available']} / {k['vehicles']}")
    b.metric("Facility capacity left", f"{k['facility_remaining_kg']:.0f} kg")
    d.metric("Pending approvals", k["runs"].get("awaiting_approval", 0))
    e.metric("Executions", k["executions"])
    a, b, d, e = st.columns(4)
    a.metric("Planned weight (executed plans)", f"{k['planned_kg']:.0f} kg")
    b.metric("Booked weight", f"{k['booked_kg']:.0f} kg")
    d.metric("Received weight", f"{k['received_kg']:.0f} kg", help="Only received weight counts as recovered")
    e.metric("Emails pending in outbox", k["notifications"].get("pending", 0) + k["notifications"].get("failed", 0))
    left, right = st.columns([3, 2])
    with left:
        st.subheader("Sites")
        show_map(operations_map(ops["dataset"]), "ops_map")
    with right:
        st.subheader("Plans by status")
        st.dataframe(pd.DataFrame([k["plans"]]) if k["plans"] else pd.DataFrame({"plans": ["none yet"]}),
                     hide_index=True, width="stretch")
        st.subheader("Recent agent runs")
        st.dataframe(dd.runs(c, 8), hide_index=True, width="stretch")


def agent_chat():
    st.title("AI agent")
    st.caption("Ask in Arabic or English, e.g. «خطط لجمع 800 كغم غداً ووضح الطلبات الناقصة» or "
               "\"Plan the maximum collection for tomorrow and book the best plan\". Each message is a live model "
               f"call ({settings.llm_provider}: `{settings.llm_model}`); booking always pauses for human approval in the Approvals section.")
    for msg in st.session_state["chat"]:
        with st.chat_message(msg["role"]):
            st.markdown(msg["content"])
            if msg.get("tools"):
                st.markdown("Tools used: " + tags(msg["tools"]), unsafe_allow_html=True)
            if msg.get("status") == "awaiting_approval":
                st.info(f"Paused for human approval of plan `{msg['plan_id']}` - open **Approvals**.")
    prompt = st.chat_input("Your goal…", disabled=st.session_state.get("busy", False))
    if prompt and not st.session_state.get("busy"):
        st.session_state["busy"] = True
        st.session_state["chat"].append({"role": "user", "content": prompt})
        try:
            with st.spinner("The agent is working (selecting tools, optimizing routes)…"):
                out = service().start(prompt)
        finally:
            st.session_state["busy"] = False
        record_outcome(out)
        st.rerun()
    runs = dd.runs(c, 15)
    if not runs.empty:
        with st.expander("Tool-call log of a run (sanitized, from agent_logs)"):
            run_id = st.selectbox("Run", runs["run_id"], format_func=lambda r: f"{r[:8]} - "
                                  f"{runs.set_index('run_id').loc[r, 'status']}")
            st.dataframe(dd.run_logs(c, run_id), hide_index=True, width="stretch")


def record_outcome(out):
    msg = {"role": "assistant", "run_id": out.run_id, "status": out.status, "tools": out.tools}
    if out.status == "completed":
        msg["content"] = out.final_output
    elif out.status == "awaiting_approval":
        st.session_state["codes"][out.run_id] = out.approval_code      # stays in the app, never in the model
        msg["plan_id"] = out.pending.get("plan_id")
        msg["content"] = "I prepared a plan and requested execution. A human operator must approve or reject it."
    else:
        msg["content"] = f"⚠️ {ERRORS.get(out.error, 'The agent run failed')} (`{out.error}`)"
    st.session_state["chat"].append(msg)


def plan_details(plan_id: str, key: str):
    try:
        plan, meta = get_plan(c, plan_id)
    except PlanError:
        st.warning("Plan not found.")
        return
    m = plan.metrics
    a, b, d, e, f = st.columns(5)
    a.metric("Weight", f"{m.get('collected_kg', 0):.0f} kg")
    b.metric("Cost", f"{m.get('total_cost_jod', 0):.2f} JOD")
    d.metric("Transport CO2", f"{m.get('transport_kgco2e', 0):.2f} kg")
    e.metric("Net CO2e (estimate)", f"{m.get('net_avoided_kgco2e', 0):.1f} kg")
    f.metric("Distance", f"{m.get('distance_km', 0):.1f} km")
    st.markdown(tags([f"status: {meta['status']}", f"mode: {m.get('mode')}", f"basis: {m.get('comparison_basis')}",
                      f"weight optimality: {m.get('weight_optimality')}", f"snapshot: {meta['ops_version']}"]),
                unsafe_allow_html=True)
    stops = [{"vehicle": r.vehicle_id, "facility": r.facility_id, "#": i, "stop": s.node, "kind": s.kind,
              "arrive": f"{s.arrival_min // 60:02d}:{s.arrival_min % 60:02d}",
              "depart": f"{s.departure_min // 60:02d}:{s.departure_min % 60:02d}", "load_kg": s.load_kg}
             for r in plan.routes for i, s in enumerate(r.stops)]
    tab_map, tab_stops, tab_unserved = st.tabs(["Map", "Ordered stops", "Unserved"])
    with tab_map:
        ds, _ = dd.load_snapshot(c)
        fmap, status = plan_map(plan, ds, settings.osrm_url)
        show_map(fmap, f"map_{key}")
        st.dataframe(pd.DataFrame(status), hide_index=True, width="stretch")
        if any(s["geometry"].startswith("UNAVAILABLE") for s in status):
            st.markdown('<div class="bl-warn">Road geometry unavailable for some routes: no line is drawn rather '
                        'than a misleading straight line.</div>', unsafe_allow_html=True)
    with tab_stops:
        st.dataframe(pd.DataFrame(stops), hide_index=True, width="stretch")
    with tab_unserved:
        st.dataframe(pd.DataFrame([{"request": u.request_id, "code": u.code, "reason": u.message}
                                   for u in plan.unserved]), hide_index=True, width="stretch")


def route_plans():
    st.title("Route plans")
    df = dd.plans(c)
    if df.empty:
        st.info("No plans yet. Ask the AI agent to plan a collection.")
        return
    goals = ["all"] + list(dict.fromkeys(df["goal_id"]))
    goal = st.selectbox("Planning run (goal)", goals)
    view = df if goal == "all" else df[df["goal_id"] == goal]
    st.dataframe(view.drop(columns=["created_at"]), hide_index=True, width="stretch")
    st.caption("comparison_basis = equal_weight: directly comparable on cost/emissions; different_weight: "
               "collects a different quantity. Costs/emissions come from a time-limited heuristic search.")
    pid = st.selectbox("Plan", view["plan_id"], format_func=lambda p: f"{p[:8]} · "
                       f"{view.set_index('plan_id').loc[p, 'alternative']} · {view.set_index('plan_id').loc[p, 'status']}")
    plan_details(pid, "plans")
    with st.expander("Optimization recommendations (deterministic simulation, no LLM)"):
        st.caption("Re-runs OR-Tools for the SAME requests and weight under identical constraints (route allocation, "
                   "combining requests, facility choice, single-vehicle use). Nothing is saved or executed.")
        if st.button("Compute recommendations for this plan", key=f"rec_{pid}"):
            from bioloop.recommendations import recommend
            plan, _ = get_plan(c, pid)
            ds, _ = dd.load_snapshot(c)
            with st.spinner("Simulating alternatives…"):
                st.session_state["recs"] = recommend(plan, ds, road_matrix())
        rec = st.session_state.get("recs")
        if rec and rec["plan_id"] == pid:
            if rec["message"]:
                st.info(rec["message"])
            for r in rec["recommendations"]:
                st.success(f"{r['recommendation']}: saves {r['cost_saving_jod']:.3f} JOD and {r['co2_saving_kg']:.3f} "
                           f"kg CO2 for the same {r['same_weight_kg']:.0f} kg - {r['status']}")
                st.json({"current": r["current"], "simulated": r["simulated"]}, expanded=False)
            st.dataframe(pd.DataFrame(rec["checked"]), hide_index=True, width="stretch")


def operations_data():
    st.title("Operations data (synthetic)")
    ops = dd.operations(c, SERVICE_DATE)
    st.caption(f"Snapshot version {ops['ops_version']} · eligibility computed by the deterministic validation engine")
    t1, t2, t3, t4 = st.tabs(["Requests", "Sources", "Vehicles", "Facilities"])
    t1.dataframe(ops["requests"], hide_index=True, width="stretch")
    t2.dataframe(ops["sources"], hide_index=True, width="stretch")
    t3.dataframe(ops["vehicles"], hide_index=True, width="stretch")
    t4.dataframe(ops["facilities"], hide_index=True, width="stretch")


def approvals():
    st.title("Human approvals")
    st.caption("Native OpenAI Agents SDK interruption: the run is paused before execute_plan. Approving records the "
               "decision in PostgreSQL, re-validates the plan and resumes the agent; booking is then checked again "
               "inside one database transaction.")
    pending = dd.pending_runs(c)
    if not pending:
        st.info("No plan is waiting for approval.")
    for item in pending:
        run_id, p = item["run_id"], item["pending"] or {}
        with st.container(border=True):
            st.subheader(f"Run {run_id[:8]} · plan {str(p.get('plan_id'))[:8]}")
            st.caption(("Replacement plan from event #" + str(item["event_id"]) + " · " if item.get("event_id") else "")
                       + f"Goal: {item['goal'][:300]}")
            st.markdown(f"**Plan ID** `{p.get('plan_id')}` · **version** {p.get('version')} · **snapshot** "
                        f"{p.get('ops_version')} · **status** {p.get('plan_status')}  \n**Plan hash** `{p.get('plan_hash')}`")
            if p.get("error"):
                st.error(f"{p['error']}: this request can only be rejected.")
            elif p.get("plan_id"):
                with st.expander("Plan details and map", expanded=True):
                    plan_details(p["plan_id"], f"appr_{run_id}")
            code = st.session_state["codes"].get(run_id)
            if code:
                st.markdown(f"One-time approval code (operator only, never shown to the agent): **`{code}`**")
            elif st.button("Issue a new one-time code", key=f"reissue_{run_id}"):
                st.session_state["codes"][run_id] = service().reissue_code(run_id)
                st.rerun()
            with st.form(f"decide_{run_id}"):
                operator = st.text_input("Operator id", key=f"op_{run_id}", placeholder="e.g. farah")
                entered = st.text_input("Type the one-time code to confirm", key=f"code_{run_id}")
                col1, col2 = st.columns(2)
                approve = col1.form_submit_button("Approve and execute", type="primary", width="stretch")
                reject = col2.form_submit_button("Reject", width="stretch")
            if approve or reject:
                decide(run_id, "approved" if approve else "rejected", operator, entered)
    st.subheader("Decision history")
    st.dataframe(dd.approvals(c), hide_index=True, width="stretch")
    df = dd.plans(c)
    if not df.empty:
        st.subheader("Plans by status")
        status = st.segmented_control("Status", ["proposed", "approved", "rejected", "stale", "executed"],
                                      default="proposed")
        st.dataframe(df[df["status"] == status].drop(columns=["created_at"]), hide_index=True, width="stretch")


def decide(run_id: str, decision: str, operator: str, code: str):
    if st.session_state.get("deciding"):
        return                                                        # repeated click during a decision
    st.session_state["deciding"] = True
    try:
        with st.spinner("Recording the decision and resuming the agent…"):
            out = service().decide(run_id, code.strip().upper(), decision, operator.strip())
        st.session_state["codes"].pop(run_id, None)
        record_outcome(out)
        add_flash("success", f"Decision recorded ({decision}). Agent run status: {out.status}.")
    except AgentError as e:
        add_flash("error", f"Decision refused: {e.code}" + (f" - {e}" if e.code in ("plan_invalid", "stale_plan") else ""))
    finally:
        st.session_state["deciding"] = False
    st.rerun()


def executions_view():
    st.title("Executions")
    ex = dd.executions(c)
    if not smtp_configured(settings):
        st.markdown('<div class="bl-warn">SMTP is not configured: booking notifications are kept in the outbox '
                    '(status <b>pending</b>). No email has been delivered.</div>', unsafe_allow_html=True)
    t1, t2, t3, t4 = st.tabs(["Executions", "Trips", "Bookings", "Notification outbox"])
    t1.dataframe(ex["executions"], hide_index=True, width="stretch")
    t2.dataframe(ex["trips"], hide_index=True, width="stretch")
    t3.dataframe(ex["bookings"], hide_index=True, width="stretch")
    t4.dataframe(ex["notifications"], hide_index=True, width="stretch")
    if not ex["executions"].empty:
        with st.expander("Record a SIMULATED receipt (synthetic demo step)"):
            st.caption("Marks the booked requests of one execution as received at their booked weight. This is a "
                       "simulation for the demo, not a field measurement.")
            exe = st.selectbox("Execution", ex["executions"]["id"])
            ok = st.checkbox("I understand this records simulated received weight", key="sim_ok")
            if st.button("Record simulated receipt", disabled=not ok):
                n = dd.simulate_receipt(c, int(exe))
                add_flash("success", f"Simulated receipt recorded for {n} booking(s).")
                st.rerun()


def events_view():
    from bioloop.worker import DuplicateEvent, EventError, submit_event
    st.title("Operational events")
    st.caption("Events submitted here are SIMULATED. Submitting only queues the event: the separately running worker "
               "(scripts/run_worker.py) applies it, invalidates affected plans and starts agentic replanning. "
               "Replacement plans always wait for a fresh human approval in the Approvals section.")
    hb = dd.heartbeats(c)
    if hb.empty:
        st.markdown('<div class="bl-warn">No worker has reported for this schema yet. Start it in a second '
                    f'terminal: <code>.venv\\Scripts\\python scripts\\run_worker.py --schema {SCHEMA}</code></div>',
                    unsafe_allow_html=True)
    else:
        latest = hb.iloc[0]
        alive = latest["seconds_since_beat"] is not None and latest["seconds_since_beat"] < 60
        (st.success if alive else st.warning)(
            f"Worker {latest['worker_id']}: {latest['status']} · last heartbeat {latest['seconds_since_beat']} s ago · "
            f"{latest['events_processed']} events processed" + ("" if alive else " · looks offline"))
        with st.expander("All workers"):
            st.dataframe(hb, hide_index=True, width="stretch")

    ops = dd.operations(c, SERVICE_DATE)
    vehicles, facilities = list(ops["vehicles"]["id"]), ops["facilities"]
    st.subheader("Simulate an event")
    col1, col2, col3 = st.columns(3)
    forms = {
        "vehicle": (col1, "Vehicle breakdown / availability"),
        "facility": (col2, "Facility capacity reduction"),
        "goal": (col3, "Collection goal change"),
    }
    submitted = None
    for name, (col, title) in forms.items():
        with col, st.form(f"event_{name}"):
            st.markdown(f"**{title}** (simulated)")
            if name == "vehicle":
                vid = st.selectbox("Vehicle", vehicles)
                kind = st.radio("Change", ["vehicle_breakdown", "vehicle_available"], horizontal=False)
                payload = {"vehicle_id": vid}
            elif name == "facility":
                fid = st.selectbox("Facility", list(facilities["id"]))
                cur = float(facilities.set_index("id").loc[fid, "capacity_kg_day"])
                cap = st.number_input(f"New capacity (kg/day, now {cur:.0f})", min_value=0.0, value=max(cur - 300, 0.0),
                                      step=50.0)
                kind, payload = "facility_capacity_drop", {"facility_id": fid, "new_capacity_kg": cap}
            else:
                mode = st.selectbox("Mode", ["max_recovery", "target"])
                target = st.number_input("Target kg", min_value=0.0, value=600.0, step=50.0)
                kind, payload = "goal_change", {"mode": mode, "target_kg": target or None}
            if st.form_submit_button("Submit event", width="stretch"):
                submitted = (name, kind, payload)
    if submitted:
        name, kind, payload = submitted
        # same event with the same values within the same minute = duplicate click/resubmission
        token = f"{kind}:{json.dumps(payload, sort_keys=True)}:{int(time.time() // 60)}"
        try:
            eid = submit_event(c, kind, payload, dedupe_key=token)
            add_flash("success", f"Event #{eid} queued; the worker will process it.")
        except DuplicateEvent as e:
            add_flash("warning", f"Already submitted as event #{e.event_id} (duplicate click ignored).")
        except EventError as e:
            add_flash("error", f"Event rejected: {e}")
        st.rerun()

    st.subheader("Event queue")
    df = dd.events(c)
    if df.empty:
        st.info("No events yet.")
        return
    st.dataframe(df.drop(columns=["payload"]), hide_index=True, width="stretch")
    eid = st.selectbox("Event details", df["id"], format_func=lambda i: f"#{i} · {df.set_index('id').loc[i, 'type']} "
                       f"· {df.set_index('id').loc[i, 'status']} · {df.set_index('id').loc[i, 'outcome'] or ''}")
    ev = dd.event_detail(c, int(eid))
    st.markdown(tags([f"status: {ev['status']}", f"attempts: {ev['attempts']}", f"payload: {json.dumps(ev['payload'])}"]),
                unsafe_allow_html=True)
    if ev["last_error"]:
        st.error(ev["last_error"])
    aff, res = ev["affected"] or {}, ev["result"] or {}
    if aff:
        a, b, d = st.columns(3)
        a.metric("Plans invalidated", len(aff.get("invalidated_plans", [])))
        b.metric("Affected requests", len(aff.get("affected_requests", [])))
        d.metric("Committed trips needing review", len(aff.get("committed_review", [])))
        if aff.get("committed_review"):
            st.warning("Committed bookings are affected. They were NOT changed automatically - human review needed.")
            st.dataframe(pd.DataFrame(aff["committed_review"]), hide_index=True, width="stretch")
        if aff.get("superseded_runs"):
            st.caption(f"Agent runs waiting on the stale plan were closed: {', '.join(r[:8] for r in aff['superseded_runs'])}")
    if res:
        st.markdown(f"**Outcome:** `{res.get('outcome')}` · total processing {res.get('runtime_s')} s")
    for rp in res.get("replans", []):
        with st.container(border=True):
            st.markdown(f"**Replanning** · outcome `{rp['outcome']}` · agent run `{rp['run_id'][:8]}` "
                        f"({rp['run_status']}) · {rp['replan_runtime_s']} s")
            cmp = pd.DataFrame([{"plan": "previous", **{k: rp["old_plan"].get(k) for k in
                                                        ("plan_id", "kg", "cost_jod", "transport_kgco2e",
                                                         "net_avoided_kgco2e")}}]
                               + ([{"plan": "replacement", **{k: rp["new_plan"].get(k) for k in
                                                               ("plan_id", "kg", "cost_jod", "transport_kgco2e",
                                                                "net_avoided_kgco2e")}},
                                   {"plan": "difference", **(rp["difference"] or {})}] if rp["new_plan"] else []))
            st.dataframe(cmp, hide_index=True, width="stretch")
            if rp["outcome"] == "infeasible":
                st.error(f"No feasible replacement plan: {json.dumps(rp.get('infeasibility'), default=str)[:600]}")
            if rp["outcome"] == "replanned_awaiting_approval":
                st.info("The replacement plan waits for a fresh human approval: open **Approvals** "
                        "(use 'Issue a new one-time code').")
            if rp.get("agent_summary"):
                with st.expander("Agent explanation"):
                    st.markdown(rp["agent_summary"])
            with st.expander("Agent tool-call log (sanitized)"):
                st.dataframe(dd.run_logs(c, rp["run_id"]), hide_index=True, width="stretch")


def impact():
    st.title("Impact reports")
    w = dd.weights(c)
    a, b, d = st.columns(3)
    a.metric("Planned weight (executed plans)", f"{w['planned_kg']:.0f} kg")
    b.metric("Booked weight", f"{w['booked_kg']:.0f} kg")
    d.metric("Received weight (recovered)", f"{w['received_kg']:.0f} kg")
    diesel = dd.diesel_price()
    st.markdown(f'<div class="bl-warn">Diesel price {diesel["value"]:.3f} JOD/L - <b>{html.escape(diesel["status"])}'
                f'</b>. {html.escape(diesel["note"])}</div>', unsafe_allow_html=True)
    cols = st.columns(2)
    for col, basis, title in ((cols[0], "planned_estimate", "Planned estimate (executed plans)"),
                              (cols[1], "received_actual", "Received weight only (recovered)")):
        rep = generate_report(c, SERVICE_DATE, SERVICE_DATE, basis=basis, store=False)
        with col:
            st.subheader(title)
            st.metric("Counted weight", f"{rep['counted_kg']:.0f} kg")
            net = rep.get("net_avoided_kgco2e")
            st.metric("Net avoided CO2e", "suspended" if net is None else f"{net:.1f} kg")
            rows = {k: rep.get(k) for k in ("trips", "distance_km", "fuel_l", "total_cost_jod", "cost_per_kg_jod",
                                            "transport_kgco2e", "avoided_landfill_kgco2e", "composting_total_kgco2e",
                                            "net_kgco2e_per_tonne", "booked_not_received_kg", "status")}
            st.dataframe(pd.DataFrame({"metric": list(rows), "value": [str(round(v, 3)) if isinstance(v, float)
                                                                       else str(v) for v in rows.values()]}),
                         hide_index=True, width="stretch")
            st.caption(rep["note"])
    st.caption("Factors: EPA WARM v16 / GHG Hub reference values (not Jordanian measurements); results are estimates, "
               "not carbon credits.")
    if st.button("Save both reports to the database"):
        for basis in ("planned_estimate", "received_actual"):
            generate_report(c, SERVICE_DATE, SERVICE_DATE, basis=basis)
        add_flash("success", "Reports stored in the reports table.")
        st.rerun()
    saved = dd.frame(c, "select id, kind, basis, period_start, period_end, factors_version, created_at from reports "
                        "order by id desc limit 20")
    if not saved.empty:
        st.dataframe(saved, hide_index=True, width="stretch")
    st.subheader("Periodic reports (generated automatically by the worker, Asia/Amman periods)")
    per = dd.periodic(c)
    if per.empty:
        st.info("No weekly or monthly report yet. The worker creates them for the last complete week/month.")
        return
    st.dataframe(per.drop(columns=["metrics"]), hide_index=True, width="stretch")
    rid = st.selectbox("Report", per["id"], format_func=lambda i: " · ".join(
        str(per.set_index("id").loc[i, k]) for k in ("kind", "period_key", "basis")))
    from bioloop.reports import to_csv
    metrics = per.set_index("id").loc[rid, "metrics"]
    for w_ in metrics.get("warnings", []):
        st.warning(w_)
    st.json(metrics, expanded=False)
    st.download_button("Download CSV", to_csv(metrics), file_name=f"bioloop_{metrics['kind']}_{metrics['period_key']}_"
                       f"{metrics['basis']}.csv", mime="text/csv")


{"Overview": overview, "AI Agent": agent_chat, "Route Plans": route_plans, "Operations Data": operations_data,
 "Approvals": approvals, "Executions": executions_view, "Events": events_view, "Impact Reports": impact}[section]()
