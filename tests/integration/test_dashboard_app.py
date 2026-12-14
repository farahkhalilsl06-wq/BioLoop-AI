"""Dashboard tests with Streamlit AppTest (headless; no browser rendering) against REAL Postgres in the
throwaway schema `bioloop_dashboard_test` (dropped at the end). The LLM is MOCKED (tests/fake_model.py)
so no Groq quota is used; human decisions are simulated through the app's own approval form.
"""
import os
from pathlib import Path

import httpx
import openai
import pytest
from streamlit.testing.v1 import AppTest

from bioloop import dashboard_data as dd
from bioloop.config import load_settings
from bioloop.data import load_dataset
from bioloop.db import RUNTIME_TABLES, connect, seed
from tests.fake_model import ScriptedModel, call, fail, say

pytestmark = pytest.mark.integration
SCHEMA = "bioloop_dashboard_test"
REAL = load_settings()
APP = str(Path(__file__).resolve().parents[2] / "app" / "streamlit_app.py")
SCRIPT = [call("get_operations_data", {"include_requests": True}),
          call("validate_requests", {}),
          call("optimize_routes", {"mode": "max_recovery", "target_kg": 800}),
          call("execute_plan", lambda o: {"plan_id": o["plans"][0]["plan_id"]}),
          say(lambda o: f"Booking result: {o.get('status')} - {o.get('notification')}")]


@pytest.fixture(scope="module")
def schema():
    if not REAL.database_url:
        pytest.skip("DATABASE_URL not configured")
    os.environ["BIOLOOP_DASHBOARD_SCHEMA"] = SCHEMA
    # the app reads .env itself: blank SMTP so these mocked tests never send real email (env wins over .env)
    smtp_keys = ("SMTP_HOST", "SMTP_USER", "SMTP_PASSWORD", "SMTP_FROM", "TEST_INBOX")
    saved = {k: os.environ.get(k) for k in smtp_keys}
    os.environ.update({k: "" for k in smtp_keys})
    with connect(REAL) as c:
        c.execute(f"drop schema if exists {SCHEMA} cascade")
    dd.open_dashboard(REAL, SCHEMA).close()
    yield SCHEMA
    os.environ.pop("BIOLOOP_DASHBOARD_SCHEMA", None)
    for k, v in saved.items():
        os.environ.pop(k) if v is None else os.environ.__setitem__(k, v)
    with connect(REAL) as c:
        c.execute(f"drop schema {SCHEMA} cascade")


@pytest.fixture
def db(schema):
    with connect(REAL, schema) as c:
        c.execute(f"truncate {', '.join(RUNTIME_TABLES)} restart identity cascade")
        seed(c, load_dataset())
        yield c


def count(c, q, *a):
    return c.execute(q, a).fetchone()[0]


def app(section="AI Agent", model=None) -> AppTest:
    at = AppTest.from_file(APP, default_timeout=240)
    if model is not None:
        at.session_state["agent_model"] = model
    _select(at, section)
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    return at


ADVANCED = ("Overview", "Operations Data")   # opened from the sidebar's advanced expander, not the main menu


def _select(at: AppTest, section: str) -> None:
    if section in ADVANCED:
        at.session_state["advanced_view"] = section
    else:
        at.session_state["section"], at.session_state["advanced_view"] = section, "none"


def go(at: AppTest, section: str) -> AppTest:
    _select(at, section)
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    return at


def ask(at: AppTest, text: str) -> AppTest:
    at.chat_input[0].set_value(text).run()
    assert not at.exception, [e.value for e in at.exception]
    return at


def decide(at: AppTest, run_id: str, button: str, operator="dashboard-test-operator", code=None) -> AppTest:
    go(at, "Approvals & Execution")
    at.text_input(key=f"op_{run_id}").set_value(operator)
    at.text_input(key=f"code_{run_id}").set_value(code if code is not None else at.session_state["codes"][run_id])
    next(b for b in at.button if b.label == button).click().run()
    assert not at.exception, [e.value for e in at.exception]
    return at


def test_every_section_renders_from_the_database(db):
    at = app("Overview")
    labels = {m.label: m.value for m in at.metric}
    assert labels["طلبات الجمع"] == "20" and labels["مؤهلة"] == "15" and labels["مرفوضة"] == "3"
    for section in ["AI Agent", "Collection Plans", "Operations Data", "Approvals & Execution", "Events & Replanning",
                    "Impact Reports"]:
        go(at, section)
    events = go(at, "Events & Replanning")
    assert any("SIMULATED" in c_.value for c_ in events.caption) and any("لا توجد أحداث بعد" in i.value for i in events.info)


def test_ai_agent_is_the_default_landing_page_with_five_sections(db):
    at = AppTest.from_file(APP, default_timeout=240)
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    assert at.session_state["section"] == "AI Agent" and len(at.sidebar.radio[0].options) == 5
    assert at.chat_input[0]                                                # chat is on the landing page


def test_chat_pauses_for_approval_and_reruns_do_not_call_the_agent_again(db):
    at = app(model=ScriptedModel(SCRIPT))
    ask(at, "خطط لجمع 800 كغم واحجز أفضل خطة")
    last = at.session_state["chat"][-1]
    assert last["status"] == "awaiting_approval" and last["tools"] == ["get_operations_data", "validate_requests",
                                                                        "optimize_routes"]
    assert at.session_state["codes"][last["run_id"]]                      # code kept in the app session
    at.run()
    at.run()                                                              # reruns
    assert count(db, "select count(*) from agent_runs") == 1 and count(db, "select count(*) from bookings") == 0


def test_approve_in_dashboard_books_once_and_reports_smtp_deferred(db):
    at = app(model=ScriptedModel(SCRIPT))
    ask(at, "plan and book")
    run_id = at.session_state["chat"][-1]["run_id"]
    decide(at, run_id, "موافقة وتنفيذ")
    assert any("تم تسجيل القرار (موافقة)" in s.value for s in at.success)
    assert at.session_state["chat"][-1]["status"] == "completed"
    assert "notification_not_configured" in at.session_state["chat"][-1]["content"]
    booked = count(db, "select count(*) from bookings")
    assert booked > 0 and count(db, "select count(*) from executions") == 1
    # repeated approval of the same run (e.g. double click / stale form) is refused, nothing booked twice
    with pytest.raises(Exception):
        at.session_state["svc"].decide(run_id, "ANY", "approved", "dashboard-test-operator")
    assert count(db, "select count(*) from bookings") == booked and count(db, "select count(*) from executions") == 1
    go(at, "Approvals & Execution")
    assert any("SMTP) غير مُعدّ" in m.value for m in at.markdown)
    assert count(db, "select status from notifications") == "pending"


def test_reject_in_dashboard_books_nothing(db):
    at = app(model=ScriptedModel(SCRIPT[:4] + [say("rejected")]))
    ask(at, "plan and book")
    decide(at, at.session_state["chat"][-1]["run_id"], "رفض")
    assert count(db, "select count(*) from bookings") == 0
    assert count(db, "select decision from approvals") == "rejected"


def test_wrong_code_is_refused(db):
    at = app(model=ScriptedModel(SCRIPT))
    ask(at, "plan and book")
    decide(at, at.session_state["chat"][-1]["run_id"], "موافقة وتنفيذ", code="000000")
    assert any("invalid_approval_code" in e.value for e in at.error)
    assert count(db, "select count(*) from approvals") == 0 and count(db, "select count(*) from bookings") == 0


def test_pending_run_restored_in_a_new_session(db):
    first = app(model=ScriptedModel(SCRIPT))
    ask(first, "plan and book")
    run_id = first.session_state["chat"][-1]["run_id"]
    model = first.session_state["agent_model"]           # same scripted model continues after the approval
    fresh = app("Approvals & Execution", model=model)                # new browser session: no code in memory
    assert run_id not in fresh.session_state["codes"]
    fresh.button(key=f"reissue_{run_id}").click().run()
    assert fresh.session_state["codes"][run_id]
    decide(fresh, run_id, "موافقة وتنفيذ")
    assert count(db, "select count(*) from executions") == 1


def test_stale_plan_cannot_be_approved_from_dashboard(db):
    at = app(model=ScriptedModel(SCRIPT[:4] + [say("stopped")]))
    ask(at, "plan and book")
    run_id = at.session_state["chat"][-1]["run_id"]
    db.execute("update facilities set capacity_kg_day = 100 where id = 'F1'")
    decide(at, run_id, "موافقة وتنفيذ")
    assert any("stale_plan" in e.value or "plan_not_proposed" in e.value for e in at.error)
    assert count(db, "select count(*) from bookings") == 0
    decide(at, run_id, "رفض")
    assert count(db, "select status from agent_runs") == "completed"


def test_provider_rate_limit_is_shown(db):
    err = openai.RateLimitError("rate limited", response=httpx.Response(
        429, request=httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")), body=None)
    at = ask(app(model=ScriptedModel([fail(err)])), "anything")
    assert "حد الاستخدام" in at.session_state["chat"][-1]["content"]


def test_plans_map_and_impact_report_match_database(db):
    at = app(model=ScriptedModel(SCRIPT))
    ask(at, "plan and book")
    decide(at, at.session_state["chat"][-1]["run_id"], "موافقة وتنفيذ")
    go(at, "Collection Plans")
    assert not at.exception
    execution_id = count(db, "select id from executions")
    go(at, "Approvals & Execution")
    at.checkbox(key="sim_ok").check().run()
    next(b for b in at.button if b.label == "تسجيل استلام مُحاكى").click().run()
    received = float(count(db, "select sum(received_kg) from bookings where status = 'received'"))
    booked = float(count(db, "select sum(weight_kg) from bookings"))
    assert received == booked > 0 and execution_id
    go(at, "Impact Reports")
    metrics = {m.label: m.value for m in at.metric}
    assert metrics["الوزن المستلم (المُستعاد فعلياً)"] == f"{received:.0f} كغ"
    assert metrics["الوزن المحجوز"] == f"{booked:.0f} كغ"
    assert any("unverified" in m.value for m in at.markdown)          # diesel assumption label visible
    assert any(h.value == "تقرير حسب المصدر" for h in at.subheader) and "المستلم فعلي / مُحاكى" in metrics


def test_events_page_queues_only_and_shows_worker_result(db):
    from bioloop.osrm import load_cache, locations
    from bioloop.worker import Worker, WorkerConfig
    from bioloop.agent.service import AgentService
    at = app(model=ScriptedModel(SCRIPT[:4] + [say("x")]))
    ask(at, "plan and book")                                             # proposed plan awaiting approval
    go(at, "Events & Replanning")
    assert any("لم يتصل أي عامل" in m.value for m in at.markdown)
    submit = [b for b in at.button if b.label == "إرسال الحدث"]
    submit[0].click().run()                                               # first form: vehicle breakdown V1
    assert count(db, "select count(*) from events") == 1
    assert count(db, "select status from events") == "pending"           # the UI did not process it
    assert count(db, "select count(*) from agent_runs") == 1             # and did not call the agent
    [b for b in at.button if b.label == "إرسال الحدث"][0].click().run()   # same values again
    assert any("duplicate" in w.value for w in at.warning) and count(db, "select count(*) from events") == 1
    m = load_cache(locations(load_dataset()))
    replan = [call("optimize_routes", {}), call("execute_plan", lambda o: {"plan_id": o["plans"][0]["plan_id"]}),
              say("replacement")]
    w = Worker(db, REAL, m, WorkerConfig(schema=SCHEMA, reports=False, time_limit_s=0.5),
               agent_factory=lambda c: AgentService(c, REAL, m, time_limit_s=0.5, model=ScriptedModel(replan)))
    assert w.tick()["event"]["outcome"] == "replanned_awaiting_approval"
    go(at, "Events & Replanning")
    assert any("العامل " in s.value for s in at.success)                   # heartbeat shown
    assert any("replanned_awaiting_approval" in m.value for m in at.markdown)
    go(at, "Approvals & Execution")
    assert any("خطة بديلة ناتجة عن الحدث #1" in c_.value for c_ in at.caption)
