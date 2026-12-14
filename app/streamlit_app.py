"""BioLoop AI operator dashboard (local only).

Launch:  .venv\\Scripts\\python -m streamlit run app/streamlit_app.py
Data:    sandbox schema BIOLOOP_DASHBOARD_SCHEMA (default bioloop_dashboard); public is never written.
Agent:   AgentService (OpenAI Agents SDK, configured provider; default GPT-OSS on Groq) - live model calls happen ONLY when the user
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
# internal keys stay English (tests, agent instructions); labels shown to the operator are Arabic
SECTIONS = {"AI Agent": "🤖 المساعد الذكي", "Collection Plans": "🗺️ خطط الجمع",
            "Approvals & Execution": "✅ الموافقات والتنفيذ", "Events & Replanning": "⚡ الأحداث وإعادة التخطيط",
            "Impact Reports": "🌱 تقارير الأثر"}
ADVANCED = {"Overview": "📊 نظرة عامة (متقدم)", "Operations Data": "🗃️ بيانات التشغيل (متقدم)"}
ERRORS = {"rate_limited": "تم بلوغ حد الاستخدام لدى مزوّد النموذج. انتظر دقيقة تقريباً ثم أعد المحاولة.",
          "insufficient_quota": "لا يوجد رصيد في حساب مزوّد النموذج. أضف رصيداً أو اضبط LLM_PROVIDER=groq ثم أعد التشغيل.",
          "invalid_credentials": "رفض مزوّد النموذج مفتاح الـAPI (راجع OPENAI_API_KEY أو GROQ_API_KEY في ملف .env).",
          "timeout": "انتهت مهلة الاتصال بمزوّد النموذج. أعد المحاولة.",
          "provider_unreachable": "تعذّر الوصول إلى مزوّد النموذج. تحقّق من الاتصال بالإنترنت.",
          "max_turns_exceeded": "احتاج الوكيل إلى خطوات كثيرة. اكتب هدفاً أكثر تحديداً."}
DECISION_ERRORS = {
    "invalid_approval_code": "رمز الموافقة غير صحيح.",
    "invalid_operator_id": "معرّف المشغّل غير صالح (أحرف وأرقام فقط، من 2 إلى 64 حرفاً).",
    "not_awaiting_approval": "هذا الطلب لم يعد بانتظار الموافقة (ربما اتُّخذ القرار مسبقاً).",
    "stale_plan": "تغيّرت البيانات التشغيلية بعد إعداد الخطة؛ يلزم إعداد خطة جديدة.",
    "plan_changed": "الخطة تختلف عن الخطة المعروضة للموافقة.",
    "plan_not_proposed": "الخطة لم تعد مقترحة (قد تكون متقادمة أو نُفّذت أو رُفضت).",
    "plan_invalid": "فشلت الخطة في التحقق المستقل من القيود.",
    "plan_not_found": "الخطة غير موجودة.", "run_not_found": "طلب الوكيل غير موجود.",
    "interruption_mismatch": "طلب التنفيذ المتوقف لا يطابق الخطة المعروضة.",
    "invalid_decision": "قرار غير صالح."}
STATUS_AR = {"proposed": "مقترحة (تخطيط فقط، غير معتمدة)", "approved": "معتمدة من الإنسان", "rejected": "مرفوضة",
             "stale": "متقادمة (تغيّرت البيانات)", "executed": "منفّذة (محجوزة)"}
EVENT_AR = {"vehicle_breakdown": "تعطّل مركبة", "vehicle_available": "عودة مركبة للخدمة",
            "facility_capacity_drop": "انخفاض سعة منشأة", "goal_change": "تغيير هدف الجمع"}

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
    st.caption("تخطيط جمع النفايات العضوية في عمّان · بيانات اصطناعية على طرق حقيقية")
    # fixed options: a radio whose option list changes between reruns loses its selected value
    section = st.radio("القسم", list(SECTIONS), key="section", format_func=SECTIONS.get, label_visibility="collapsed",
                       on_change=lambda: st.session_state.update(advanced_view="none"))
    st.caption(f"يوم التخطيط التجريبي: {SERVICE_DATE} (ثابت، بيانات اصطناعية) · اليوم: {date.today()}")
    if st.button("🔄 تحديث البيانات", width="stretch"):
        st.rerun()
    with st.expander("⚙️ متقدم"):
        advanced = st.radio("عرض متقدم", ["none", *ADVANCED], key="advanced_view",
                            format_func={"none": "بدون (الأقسام الرئيسية)", **ADVANCED}.get)
        st.caption(f"مخطط البيانات: `{SCHEMA}` (بيئة معزولة)")
        st.caption(f"النموذج: `{settings.llm_model}` عبر {settings.llm_provider} (OpenAI Agents SDK)")
        st.caption("البريد: " + ("SMTP مُعدّ" if smtp_configured(settings)
                                 else "SMTP **غير مُعدّ** - تبقى الإشعارات في صندوق الصادر"))
        st.caption("حدود الثقة: نسخة محلية دون تسجيل دخول؛ من يستخدم هذه اللوحة ويرى رمز الموافقة لمرة واحدة هو "
                   "المشغّل. الوكيل لا يستطيع الموافقة؛ تُسجَّل الموافقات في PostgreSQL ويُعاد التحقق منها داخل "
                   "معاملة الحجز.")
        if SCHEMA == dd.DASHBOARD_SCHEMA:
            text = st.text_input(f"اكتب RESET {dd.DASHBOARD_SCHEMA} لمسح الخطط والحجوزات في هذه البيئة",
                                 key="reset_text")
            if st.button("إعادة تعيين البيئة المعزولة", type="secondary",
                         disabled=text != f"RESET {dd.DASHBOARD_SCHEMA}"):
                dd.reset_dashboard(conn(), SCHEMA, text)
                st.session_state.update(chat=[], codes={})
                add_flash("success", "تمت إعادة تعيين البيئة (مُسحت الجداول التشغيلية وأُعيد تحميل البيانات الاصطناعية).")
                st.rerun()

st.session_state.setdefault("chat", [])
st.session_state.setdefault("codes", {})
flash()
c = conn()


# ---- sections ----------------------------------------------------------------------------------
def _hm(m: int) -> str:
    return f"{m // 60:02d}:{m % 60:02d}"


def overview():
    st.header("نظرة عامة على العمليات")
    ops = dd.operations(c, SERVICE_DATE)
    k = dd.kpis(c, ops)
    a, b, d, e = st.columns(4)
    a.metric("طلبات الجمع", k["requests"], help="جميع طلبات يوم التخطيط")
    b.metric("مؤهلة", k["eligible"], f"{k['eligible_kg']:.0f} كغ مؤهلة", delta_color="off")
    d.metric("تحتاج معلومات", k["needs_info"])
    e.metric("مرفوضة", k["rejected"])
    a, b, d, e = st.columns(4)
    a.metric("المركبات المتاحة", f"{k['vehicles_available']} / {k['vehicles']}")
    b.metric("السعة المتبقية في المنشآت", f"{k['facility_remaining_kg']:.0f} كغ")
    d.metric("بانتظار الموافقة", k["runs"].get("awaiting_approval", 0))
    e.metric("عمليات التنفيذ", k["executions"])
    a, b, d, e = st.columns(4)
    a.metric("الوزن المخطط (خطط منفّذة)", f"{k['planned_kg']:.0f} كغ")
    b.metric("الوزن المحجوز", f"{k['booked_kg']:.0f} كغ")
    d.metric("الوزن المستلم", f"{k['received_kg']:.0f} كغ", help="الوزن المستلم فقط يُحتسب كمُستعاد")
    e.metric("رسائل بانتظار الإرسال", k["notifications"].get("pending", 0) + k["notifications"].get("failed", 0))
    left, right = st.columns([3, 2])
    with left:
        st.subheader("المواقع")
        show_map(operations_map(ops["dataset"]), "ops_map")
    with right:
        st.subheader("الخطط حسب الحالة")
        st.dataframe(pd.DataFrame([k["plans"]]) if k["plans"] else pd.DataFrame({"plans": ["لا توجد خطط بعد"]}),
                     hide_index=True, width="stretch")
        st.subheader("آخر طلبات الوكيل")
        st.dataframe(dd.runs(c, 8), hide_index=True, width="stretch")


def agent_chat():
    st.header("المساعد الذكي")
    st.caption("اكتب هدفك بالعربية أو الإنجليزية، مثل: «خطط لأقصى كمية جمع ووضح المحطات لكل مركبة» ثم في رسالة "
               "ثانية: «احجز الخطة <رقم الخطة>». كل رسالة استدعاء مباشر للنموذج "
               f"({settings.llm_provider}: `{settings.llm_model}`)، والحجز يتوقف دائماً لموافقة بشرية في قسم "
               "«الموافقات والتنفيذ».")
    for msg in st.session_state["chat"]:
        with st.chat_message(msg["role"]):
            st.markdown(msg["content"])
            if msg.get("tools"):
                st.markdown("الأدوات المستخدمة: " + tags(msg["tools"]), unsafe_allow_html=True)
            if msg.get("status") == "awaiting_approval":
                st.info(f"متوقف بانتظار موافقة بشرية على الخطة `{msg['plan_id']}` - افتح قسم **الموافقات والتنفيذ**.")
    prompt = st.chat_input("اكتب هدف الجمع…", disabled=st.session_state.get("busy", False))
    if prompt and not st.session_state.get("busy"):
        st.session_state["busy"] = True
        st.session_state["chat"].append({"role": "user", "content": prompt})
        try:
            with st.spinner("الوكيل يعمل (يختار الأدوات ويحسّن المسارات)…"):
                out = service().start(prompt)
        finally:
            st.session_state["busy"] = False
        record_outcome(out)
        st.rerun()
    runs = dd.runs(c, 15)
    if not runs.empty:
        with st.expander("سجل استدعاءات الأدوات لطلب معيّن (منقّح، من agent_logs)"):
            run_id = st.selectbox("الطلب", runs["run_id"], format_func=lambda r: f"{r[:8]} - "
                                  f"{runs.set_index('run_id').loc[r, 'status']}")
            st.dataframe(dd.run_logs(c, run_id), hide_index=True, width="stretch")


def record_outcome(out):
    msg = {"role": "assistant", "run_id": out.run_id, "status": out.status, "tools": out.tools}
    if out.status == "completed":
        msg["content"] = out.final_output
    elif out.status == "awaiting_approval":
        st.session_state["codes"][out.run_id] = out.approval_code      # stays in the app, never in the model
        msg["plan_id"] = out.pending.get("plan_id")
        s = out.pending.get("summary") or {}
        lines = ["أعددتُ خطة وطلبتُ تنفيذها. **لم يُحجز شيء بعد**: يجب أن يوافق مشغّل بشري أو يرفض."]
        if s:   # deterministic numbers from the stored plan, not model text
            lines.append(f"الوزن {s['collected_kg']:.0f} كغ · التكلفة {s['total_cost_jod']:.2f} دينار · "
                         f"CO2 النقل {s['transport_kgco2e']:.2f} كغ")
            lines += [f"- {t['vehicle_id']} → {t['facility_id']} ({t['load_kg']:.0f} كغ): {' ← '.join(t['stops'])}"
                      for t in s.get("trips", [])]
        msg["content"] = "\n\n".join(lines[:2]) + ("\n" + "\n".join(lines[2:]) if len(lines) > 2 else "")
    else:
        msg["content"] = f"⚠️ {ERRORS.get(out.error, 'تعذّر إكمال طلب الوكيل.')} (الرمز: `{out.error}`)"
    st.session_state["chat"].append(msg)


def plan_details(plan_id: str, key: str):
    try:
        plan, meta = get_plan(c, plan_id)
    except PlanError:
        st.warning("الخطة غير موجودة.")
        return
    m = plan.metrics
    a, b, d, e, f = st.columns(5)
    a.metric("الوزن", f"{m.get('collected_kg', 0):.0f} كغ")
    b.metric("التكلفة", f"{m.get('total_cost_jod', 0):.2f} دينار")
    d.metric("CO2 النقل", f"{m.get('transport_kgco2e', 0):.2f} كغ")
    e.metric("صافي CO2e (تقدير)", f"{m.get('net_avoided_kgco2e', 0):.1f} كغ")
    f.metric("المسافة", f"{m.get('distance_km', 0):.1f} كم")
    st.markdown(tags([f"الحالة: {STATUS_AR.get(meta['status'], meta['status'])}", f"mode: {m.get('mode')}",
                      f"basis: {m.get('comparison_basis')}", f"weight optimality: {m.get('weight_optimality')}",
                      f"snapshot: {meta['ops_version']}"]), unsafe_allow_html=True)
    stops = [{"المركبة": r.vehicle_id, "المنشأة": r.facility_id, "#": i, "المحطة": s.node, "النوع": s.kind,
              "الوصول": _hm(s.arrival_min), "المغادرة": _hm(s.departure_min), "الحمولة بعد المحطة (كغ)": s.load_kg}
             for r in plan.routes for i, s in enumerate(r.stops)]
    tab_map, tab_stops, tab_unserved = st.tabs(["الخريطة", "المحطات بالترتيب", "طلبات غير مخدومة"])
    with tab_map:
        ds, _ = dd.load_snapshot(c)
        fmap, status = plan_map(plan, ds, settings.osrm_url)
        show_map(fmap, f"map_{key}")
        st.dataframe(pd.DataFrame(status), hide_index=True, width="stretch")
        if any(s["geometry"].startswith("UNAVAILABLE") for s in status):
            st.markdown('<div class="bl-warn">مسار الطريق غير متاح لبعض الرحلات: لا يُرسم خط بدلاً من خط مستقيم '
                        'مضلِّل.</div>', unsafe_allow_html=True)
    with tab_stops:
        st.dataframe(pd.DataFrame(stops), hide_index=True, width="stretch")
    with tab_unserved:
        st.dataframe(pd.DataFrame([{"الطلب": u.request_id, "الرمز": u.code, "السبب": u.message}
                                   for u in plan.unserved]), hide_index=True, width="stretch")


def collection_plans():
    st.header("خطط الجمع")
    df = dd.plans(c)
    if df.empty:
        st.info("لا توجد خطط بعد. اطلب من المساعد الذكي تخطيط عملية جمع.")
        return
    goals = ["all"] + list(dict.fromkeys(df["goal_id"]))
    goal = st.selectbox("جلسة التخطيط (الهدف)", goals, format_func=lambda g: "الكل" if g == "all" else g)
    view = df if goal == "all" else df[df["goal_id"] == goal]
    st.dataframe(view.drop(columns=["created_at"]), hide_index=True, width="stretch")
    st.caption("equal_weight: قابلة للمقارنة مباشرة في التكلفة والانبعاثات؛ different_weight: تجمع كمية مختلفة. "
               "التكلفة والانبعاثات من بحث محدود زمنياً (heuristic).")
    pid = st.selectbox("الخطة", view["plan_id"], format_func=lambda p: f"{p[:8]} · "
                       f"{view.set_index('plan_id').loc[p, 'alternative']} · "
                       f"{STATUS_AR.get(view.set_index('plan_id').loc[p, 'status'], '')}")
    plan_details(pid, "plans")
    with st.expander("توصيات تحسين (محاكاة حتمية دون نموذج لغوي)"):
        st.caption("يعيد تشغيل OR-Tools لنفس الطلبات والوزن وبنفس القيود. لا يُحفظ أو يُنفّذ أي شيء.")
        if st.button("احسب التوصيات لهذه الخطة", key=f"rec_{pid}"):
            from bioloop.recommendations import recommend
            plan, _ = get_plan(c, pid)
            ds, _ = dd.load_snapshot(c)
            with st.spinner("جارٍ محاكاة البدائل…"):
                st.session_state["recs"] = recommend(plan, ds, road_matrix())
        rec = st.session_state.get("recs")
        if rec and rec["plan_id"] == pid:
            if rec["message"]:
                st.info(rec["message"])
            for r in rec["recommendations"]:
                st.success(f"{r['recommendation']}: توفير {r['cost_saving_jod']:.3f} دينار و{r['co2_saving_kg']:.3f} "
                           f"كغ CO2 لنفس الوزن {r['same_weight_kg']:.0f} كغ - {r['status']}")
                st.json({"current": r["current"], "simulated": r["simulated"]}, expanded=False)
            st.dataframe(pd.DataFrame(rec["checked"]), hide_index=True, width="stretch")


def operations_data():
    st.header("بيانات التشغيل (اصطناعية)")
    ops = dd.operations(c, SERVICE_DATE)
    st.caption(f"نسخة البيانات {ops['ops_version']} · الأهلية محسوبة بمحرك التحقق الحتمي")
    t1, t2, t3, t4 = st.tabs(["الطلبات", "المصادر", "المركبات", "المنشآت"])
    t1.dataframe(ops["requests"], hide_index=True, width="stretch")
    t2.dataframe(ops["sources"], hide_index=True, width="stretch")
    t3.dataframe(ops["vehicles"], hide_index=True, width="stretch")
    t4.dataframe(ops["facilities"], hide_index=True, width="stretch")


def approvals_execution():
    st.header("الموافقات والتنفيذ")
    st.caption("المراحل: تخطيط (مقترحة) ← موافقة بشرية ← تنفيذ (حجز + إشعار بريدي) ← استلام فعلي. يتوقف الوكيل "
               "قبل execute_plan، والموافقة تُسجَّل في PostgreSQL ويُعاد التحقق من الخطة داخل معاملة الحجز.")
    t_pending, t_exec, t_history = st.tabs(["⏳ بانتظار الموافقة", "📦 التنفيذ والحجوزات والإشعارات",
                                            "🗂️ سجل القرارات والخطط"])
    with t_pending:
        pending_approvals()
    with t_exec:
        executions_view()
    with t_history:
        st.dataframe(dd.approvals(c), hide_index=True, width="stretch")
        df = dd.plans(c)
        if not df.empty:
            status = st.segmented_control("حالة الخطة", list(STATUS_AR), default="proposed", format_func=STATUS_AR.get)
            st.dataframe(df[df["status"] == status].drop(columns=["created_at"]), hide_index=True, width="stretch")


def pending_approvals():
    pending = dd.pending_runs(c)
    if not pending:
        st.info("لا توجد خطة بانتظار الموافقة.")
    for item in pending:
        run_id, p = item["run_id"], item["pending"] or {}
        with st.container(border=True):
            st.subheader(f"طلب {run_id[:8]} · خطة {str(p.get('plan_id'))[:8]}")
            st.caption((f"خطة بديلة ناتجة عن الحدث #{item['event_id']} · " if item.get("event_id") else "")
                       + f"الهدف: {item['goal'][:300]}")
            st.markdown(f"**رقم الخطة** `{p.get('plan_id')}` · **الإصدار** {p.get('version')} · **نسخة البيانات** "
                        f"{p.get('ops_version')} · **الحالة** {STATUS_AR.get(p.get('plan_status'), p.get('plan_status'))}"
                        f"  \n**بصمة الخطة (hash)** `{p.get('plan_hash')}`")
            if p.get("error"):
                st.error(f"{DECISION_ERRORS.get(p['error'], p['error'])} لا يمكن إلا رفض هذا الطلب.")
            elif p.get("plan_id"):
                with st.expander("تفاصيل الخطة والخريطة", expanded=True):
                    plan_details(p["plan_id"], f"appr_{run_id}")
            code = st.session_state["codes"].get(run_id)
            if code:
                st.markdown(f"رمز الموافقة لمرة واحدة (للمشغّل فقط، لا يراه الوكيل): **`{code}`**")
            elif st.button("إصدار رمز موافقة جديد", key=f"reissue_{run_id}"):
                st.session_state["codes"][run_id] = service().reissue_code(run_id)
                st.rerun()
            with st.form(f"decide_{run_id}"):
                operator = st.text_input("معرّف المشغّل", key=f"op_{run_id}", placeholder="مثال: farah")
                entered = st.text_input("اكتب رمز الموافقة للتأكيد", key=f"code_{run_id}")
                col1, col2 = st.columns(2)
                approve = col1.form_submit_button("موافقة وتنفيذ", type="primary", width="stretch")
                reject = col2.form_submit_button("رفض", width="stretch")
            if approve or reject:
                decide(run_id, "approved" if approve else "rejected", operator, entered)


def decide(run_id: str, decision: str, operator: str, code: str):
    if st.session_state.get("deciding"):
        return                                                        # repeated click during a decision
    st.session_state["deciding"] = True
    try:
        with st.spinner("جارٍ تسجيل القرار واستئناف الوكيل…"):
            out = service().decide(run_id, code.strip().upper(), decision, operator.strip())
        st.session_state["codes"].pop(run_id, None)
        record_outcome(out)
        add_flash("success", f"تم تسجيل القرار ({'موافقة' if decision == 'approved' else 'رفض'}). "
                             f"حالة طلب الوكيل: {out.status}.")
    except AgentError as e:
        add_flash("error", f"لم يُقبل القرار: {DECISION_ERRORS.get(e.code, 'رفضت قاعدة البيانات القرار.')} "
                           f"(الرمز: {e.code})")
    finally:
        st.session_state["deciding"] = False
    st.rerun()


def executions_view():
    ex = dd.executions(c)
    if not smtp_configured(settings):
        st.markdown('<div class="bl-warn">البريد (SMTP) غير مُعدّ: تبقى إشعارات الحجز في صندوق الصادر '
                    '(الحالة <b>pending</b>). لم يُرسل أي بريد.</div>', unsafe_allow_html=True)
    t1, t2, t3, t4 = st.tabs(["عمليات التنفيذ", "الرحلات", "الحجوزات", "صندوق الإشعارات"])
    t1.dataframe(ex["executions"], hide_index=True, width="stretch")
    t2.dataframe(ex["trips"], hide_index=True, width="stretch")
    t3.dataframe(ex["bookings"], hide_index=True, width="stretch")
    t4.dataframe(ex["notifications"], hide_index=True, width="stretch")
    if not ex["executions"].empty:
        with st.expander("تسجيل استلام مُحاكى (خطوة عرض تجريبية)"):
            st.caption("يسجّل طلبات تنفيذ واحد كمستلمة بوزنها المحجوز. هذه محاكاة للعرض، وليست قياساً ميدانياً.")
            exe = st.selectbox("عملية التنفيذ", ex["executions"]["id"])
            ok = st.checkbox("أفهم أن هذا يسجّل وزناً مستلماً مُحاكى", key="sim_ok")
            if st.button("تسجيل استلام مُحاكى", disabled=not ok):
                n = dd.simulate_receipt(c, int(exe))
                add_flash("success", f"تم تسجيل استلام مُحاكى لـ {n} حجز.")
                st.rerun()


def events_view():
    from bioloop.worker import DuplicateEvent, EventError, submit_event
    st.header("الأحداث وإعادة التخطيط")
    st.caption("الأحداث هنا مُحاكاة (SIMULATED). الإرسال يضعها في الطابور فقط؛ العامل (worker) المستقل يطبّقها "
               "ويُبطل الخطط المتأثرة ويبدأ إعادة تخطيط بالوكيل. الخطط البديلة تنتظر دائماً موافقة بشرية جديدة.")
    hb = dd.heartbeats(c)
    if hb.empty:
        st.markdown('<div class="bl-warn">لم يتصل أي عامل (worker) بهذه البيئة بعد. شغّله في نافذة ثانية: '
                    f'<code>.venv\\Scripts\\python scripts\\run_worker.py --schema {SCHEMA}</code></div>',
                    unsafe_allow_html=True)
    else:
        latest = hb.iloc[0]
        alive = latest["seconds_since_beat"] is not None and latest["seconds_since_beat"] < 60
        (st.success if alive else st.warning)(
            f"العامل {latest['worker_id']}: {latest['status']} · آخر نبضة قبل {latest['seconds_since_beat']} ث · "
            f"عالج {latest['events_processed']} حدثاً" + ("" if alive else " · يبدو متوقفاً"))
        with st.expander("كل العمّال"):
            st.dataframe(hb, hide_index=True, width="stretch")

    ops = dd.operations(c, SERVICE_DATE)
    vehicles, facilities = list(ops["vehicles"]["id"]), ops["facilities"]
    st.subheader("محاكاة حدث")
    col1, col2, col3 = st.columns(3)
    forms = {"vehicle": (col1, "تعطّل / عودة مركبة"), "facility": (col2, "انخفاض سعة منشأة"),
             "goal": (col3, "تغيير هدف الجمع")}
    submitted = None
    for name, (col, title) in forms.items():
        with col, st.form(f"event_{name}"):
            st.markdown(f"**{title}** (محاكاة)")
            if name == "vehicle":
                vid = st.selectbox("المركبة", vehicles)
                kind = st.radio("التغيير", ["vehicle_breakdown", "vehicle_available"], format_func=EVENT_AR.get)
                payload = {"vehicle_id": vid}
            elif name == "facility":
                fid = st.selectbox("المنشأة", list(facilities["id"]))
                cur = float(facilities.set_index("id").loc[fid, "capacity_kg_day"])
                cap = st.number_input(f"السعة الجديدة (كغ/يوم، الحالية {cur:.0f})", min_value=0.0,
                                      value=max(cur - 300, 0.0), step=50.0)
                kind, payload = "facility_capacity_drop", {"facility_id": fid, "new_capacity_kg": cap}
            else:
                mode = st.selectbox("النمط", ["max_recovery", "target"],
                                    format_func={"max_recovery": "أقصى استرداد", "target": "كمية مستهدفة"}.get)
                target = st.number_input("الكمية المستهدفة (كغ)", min_value=0.0, value=600.0, step=50.0)
                kind, payload = "goal_change", {"mode": mode, "target_kg": target or None}
            if st.form_submit_button("إرسال الحدث", width="stretch"):
                submitted = (name, kind, payload)
    if submitted:
        name, kind, payload = submitted
        # same event with the same values within the same minute = duplicate click/resubmission
        token = f"{kind}:{json.dumps(payload, sort_keys=True)}:{int(time.time() // 60)}"
        try:
            eid = submit_event(c, kind, payload, dedupe_key=token)
            add_flash("success", f"أُضيف الحدث #{eid} إلى الطابور؛ سيعالجه العامل.")
        except DuplicateEvent as e:
            add_flash("warning", f"أُرسل مسبقاً كحدث #{e.event_id} (تم تجاهل النقر المكرر - duplicate).")
        except EventError as e:
            add_flash("error", f"رُفض الحدث: {e}")
        st.rerun()

    st.subheader("طابور الأحداث")
    df = dd.events(c)
    if df.empty:
        st.info("لا توجد أحداث بعد.")
        return
    st.dataframe(df.drop(columns=["payload"]), hide_index=True, width="stretch")
    eid = st.selectbox("تفاصيل الحدث", df["id"], format_func=lambda i: f"#{i} · "
                       f"{EVENT_AR.get(df.set_index('id').loc[i, 'type'], df.set_index('id').loc[i, 'type'])} · "
                       f"{df.set_index('id').loc[i, 'status']} · {df.set_index('id').loc[i, 'outcome'] or ''}")
    ev = dd.event_detail(c, int(eid))
    st.markdown(tags([f"status: {ev['status']}", f"attempts: {ev['attempts']}", f"payload: {json.dumps(ev['payload'])}"]),
                unsafe_allow_html=True)
    if ev["last_error"]:
        st.error(ev["last_error"])
    aff, res = ev["affected"] or {}, ev["result"] or {}
    if aff:
        a, b, d = st.columns(3)
        a.metric("خطط أُبطلت", len(aff.get("invalidated_plans", [])))
        b.metric("طلبات متأثرة", len(aff.get("affected_requests", [])))
        d.metric("رحلات ملتزمة تحتاج مراجعة", len(aff.get("committed_review", [])))
        if aff.get("committed_review"):
            st.warning("حجوزات ملتزمة متأثرة. لم تُعدَّل تلقائياً - تلزم مراجعة بشرية.")
            st.dataframe(pd.DataFrame(aff["committed_review"]), hide_index=True, width="stretch")
        if aff.get("superseded_runs"):
            st.caption(f"أُغلقت طلبات الوكيل التي كانت تنتظر الخطة المتقادمة: "
                       f"{', '.join(r[:8] for r in aff['superseded_runs'])}")
    if res:
        st.markdown(f"**النتيجة:** `{res.get('outcome')}` · زمن المعالجة {res.get('runtime_s')} ث")
    for rp in res.get("replans", []):
        with st.container(border=True):
            st.markdown(f"**إعادة التخطيط** · النتيجة `{rp['outcome']}` · طلب الوكيل `{rp['run_id'][:8]}` "
                        f"({rp['run_status']}) · {rp['replan_runtime_s']} ث")
            keys = ("plan_id", "kg", "cost_jod", "transport_kgco2e", "net_avoided_kgco2e")
            cmp = pd.DataFrame([{"plan": "السابقة", **{k: rp["old_plan"].get(k) for k in keys}}]
                               + ([{"plan": "البديلة", **{k: rp["new_plan"].get(k) for k in keys}},
                                   {"plan": "الفرق", **(rp["difference"] or {})}] if rp["new_plan"] else []))
            st.dataframe(cmp, hide_index=True, width="stretch")
            if rp["outcome"] == "infeasible":
                st.error(f"لا توجد خطة بديلة ممكنة: {json.dumps(rp.get('infeasibility'), default=str)[:600]}")
            if rp["outcome"] == "replanned_awaiting_approval":
                st.info("الخطة البديلة تنتظر موافقة بشرية جديدة: افتح **الموافقات والتنفيذ** "
                        "(استخدم «إصدار رمز موافقة جديد»).")
            if rp.get("agent_summary"):
                with st.expander("شرح الوكيل"):
                    st.markdown(rp["agent_summary"])
            with st.expander("سجل أدوات الوكيل (منقّح)"):
                st.dataframe(dd.run_logs(c, rp["run_id"]), hide_index=True, width="stretch")


def impact():
    st.header("تقارير الأثر")
    w = dd.weights(c)
    a, b, d = st.columns(3)
    a.metric("الوزن المخطط (خطط منفّذة)", f"{w['planned_kg']:.0f} كغ")
    b.metric("الوزن المحجوز", f"{w['booked_kg']:.0f} كغ")
    d.metric("الوزن المستلم (المُستعاد فعلياً)", f"{w['received_kg']:.0f} كغ")
    diesel = dd.diesel_price()
    st.markdown(f'<div class="bl-warn">سعر الديزل {diesel["value"]:.3f} دينار/لتر - <b>{html.escape(diesel["status"])}'
                f'</b>. {html.escape(diesel["note"])}</div>', unsafe_allow_html=True)
    cols = st.columns(2)
    for col, basis, title in ((cols[0], "planned_estimate", "تقدير مخطط (خطط منفّذة)"),
                              (cols[1], "received_actual", "الوزن المستلم فقط (فعلي)")):
        rep = generate_report(c, SERVICE_DATE, SERVICE_DATE, basis=basis, store=False)
        with col:
            st.subheader(title)
            st.metric("الوزن المحتسب", f"{rep['counted_kg']:.0f} كغ")
            net = rep.get("net_avoided_kgco2e")
            st.metric("صافي CO2e المتجنَّب", "معلّق (بيانات ناقصة)" if net is None else f"{net:.1f} كغ")
            rows = {k: rep.get(k) for k in ("trips", "distance_km", "fuel_l", "total_cost_jod", "cost_per_kg_jod",
                                            "transport_kgco2e", "avoided_landfill_kgco2e", "composting_total_kgco2e",
                                            "net_kgco2e_per_tonne", "booked_not_received_kg", "status")}
            st.dataframe(pd.DataFrame({"metric": list(rows), "value": [str(round(v, 3)) if isinstance(v, float)
                                                                       else str(v) for v in rows.values()]}),
                         hide_index=True, width="stretch")
            st.caption(rep["note"])
    st.caption("المعاملات: قيم مرجعية من EPA WARM v16 / GHG Hub (ليست قياسات أردنية)؛ النتائج تقديرات وليست "
               "أرصدة كربون.")
    st.subheader("تقرير حسب المصدر")
    from bioloop.reports import period_bounds, source_report
    srcs = dd.frame(c, "select id, name, kind from sources order by id")
    sc1, sc2 = st.columns(2)
    sid = sc1.selectbox("المصدر", srcs["id"], format_func=lambda i: f"{i} · {srcs.set_index('id').loc[i, 'name']}",
                        key="source_report_id")
    per_kind = sc2.radio("الفترة", ["day", "weekly", "monthly"], horizontal=True, key="source_report_period",
                         format_func={"day": "يوم الخدمة", "weekly": "الأسبوع", "monthly": "الشهر"}.get)
    srep = source_report(c, sid, *period_bounds(per_kind, SERVICE_DATE))
    m1, m2, m3, m4 = st.columns(4)
    m1.metric("المسجّل", f"{srep['registered_kg']:.0f} كغ")
    m2.metric("المؤهّل / المرفوض", f"{srep['eligible_kg']:.0f} / {srep['rejected_kg']:.0f} كغ")
    m3.metric("المحجوز (مخطط)", f"{srep['planned_booked_kg']:.0f} كغ")
    m4.metric("المستلم فعلي / مُحاكى", f"{srep['received_actual_kg']:.0f} / {srep['received_simulated_kg']:.0f} كغ")
    net = srep["received_estimate"].get("net_avoided_kgco2e")
    st.metric("صافي CO2e المتجنَّب (تقدير، على الوزن المستلم)", "—" if net is None else f"{net:.1f} كغ")
    for r in srep["recommendations"]:
        st.info(f"{r['request_id']}: {r['action']} ({r['evidence']})")
    st.caption(f"{srep['period_start']} → {srep['period_end']} · {srep['compost_note']} · " + " ".join(srep["notes"]))
    with st.expander("تفاصيل تقرير المصدر"):
        st.json(srep, expanded=False)
    if st.button("حفظ التقريرين في قاعدة البيانات"):
        for basis in ("planned_estimate", "received_actual"):
            generate_report(c, SERVICE_DATE, SERVICE_DATE, basis=basis)
        add_flash("success", "حُفظ التقريران في جدول reports.")
        st.rerun()
    saved = dd.frame(c, "select id, kind, basis, period_start, period_end, factors_version, created_at from reports "
                        "order by id desc limit 20")
    if not saved.empty:
        st.dataframe(saved, hide_index=True, width="stretch")
    st.subheader("التقارير الدورية (يُنشئها العامل تلقائياً، بتوقيت عمّان)")
    per = dd.periodic(c)
    if per.empty:
        st.info("لا يوجد تقرير أسبوعي أو شهري بعد. ينشئها العامل لآخر أسبوع/شهر مكتمل.")
        return
    st.dataframe(per.drop(columns=["metrics"]), hide_index=True, width="stretch")
    rid = st.selectbox("التقرير", per["id"], format_func=lambda i: " · ".join(
        str(per.set_index("id").loc[i, k]) for k in ("kind", "period_key", "basis")))
    from bioloop.reports import to_csv
    metrics = per.set_index("id").loc[rid, "metrics"]
    for w_ in metrics.get("warnings", []):
        st.warning(w_)
    st.json(metrics, expanded=False)
    st.download_button("تنزيل CSV", to_csv(metrics), file_name=f"bioloop_{metrics['kind']}_{metrics['period_key']}_"
                       f"{metrics['basis']}.csv", mime="text/csv")


if advanced != "none":
    st.caption("عرض متقدم - للعودة اختر «بدون» في «⚙️ متقدم» أو قسماً رئيسياً آخر.")
{"AI Agent": agent_chat, "Collection Plans": collection_plans, "Approvals & Execution": approvals_execution,
 "Events & Replanning": events_view, "Impact Reports": impact, "Overview": overview,
 "Operations Data": operations_data}[section if advanced == "none" else advanced]()
