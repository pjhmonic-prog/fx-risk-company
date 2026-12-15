"""1인 회사 계층 테스트: 저장소, 업무 흐름(가짜 AI 직원), 규칙 점검, 일정, 웹 접근 제어."""

import http.client
import json
import threading
from datetime import datetime
from http.server import ThreadingHTTPServer

import pytest

from fxagent import rates
from fxagent.cli import main as fx_main
from fxagent.company import compliance, scheduler
from fxagent.company.office import Office
from fxagent.company.staff import Staff, WorkResult
from fxagent.company.store import KST, CompanyStore, hash_token
from fxagent.company.web import make_company_handler

GOOD_BODY = ("## 핵심 요약\nUSD 매출채권의 헤지 비율이 정책 목표보다 낮습니다. 이번 주에 부족분의 절반을 선물환으로 나눠 체결하는 것을 권합니다.\n\n"
             "## 환노출 현황\n- USD 순노출 2,120,000달러 (약 29.4억 원)\n- JPY 순유출 45,000,000엔\n\n"
             "## 위험 크기\nVaR(95%, 20영업일)는 약 8,953만 원으로 손실한도의 89.5% 입니다. 이번 수치는 샘플 환율로 계산했습니다.\n\n"
             "## 헤지 권고\n선물환 매도로 USD 부족분을 2~3회에 나눠 헤지하고, 엔화 결제대금은 환변동보험을 검토하세요. 가격은 추정치이므로 거래은행 호가를 확인하세요.")


class FakeStaff:
    """역할별로 정해 둔 결과를 순서대로 돌려준다."""

    def __init__(self, script: dict):
        self.script = {k: list(v) for k, v in script.items()}
        self.calls = []
        self.client = None

    def run(self, role, svc, task, extra_tools=None):
        self.calls.append((role, task))
        sub = self.script[role].pop(0)
        return WorkResult(role=role, text="완료", submission=sub,
                          usage={"input_tokens": 1000, "output_tokens": 500, "requests": 1})


@pytest.fixture
def provider():
    return rates.RateProvider(offline=True)


@pytest.fixture
def store(tmp_path):
    s = CompanyStore(tmp_path / "co")
    return s


def add_demo_client(store, cid="acme", plan="pro", **kw):
    rec, token = store.add_client(cid, f"{cid} 무역", plan=plan, **kw)
    fx_main(["--data-dir", str(store.client_dir(cid)), "demo"])
    return rec, token


# ---------- 저장소 ----------
def test_client_tokens_are_hashed_and_scoped(store):
    rec, token = store.add_client("acme", "에이스", plan="pro")
    raw = (store.root / "clients.json").read_text(encoding="utf-8")
    assert token not in raw and hash_token(token) in raw
    assert store.client_by_token(token)["id"] == "acme"
    assert store.client_by_token("wrong") is None and store.client_by_token("") is None
    with pytest.raises(ValueError):
        store.add_client("acme", "중복")
    with pytest.raises(ValueError):
        store.add_client("../evil", "x")
    with pytest.raises(ValueError):
        store.add_client("beta", "x", slack_webhook_env="https://hooks.slack.com/x")
    new = store.rotate_token("acme")
    assert store.client_by_token(token) is None and store.client_by_token(new)["id"] == "acme"
    store.update_client("acme", active=False)
    assert store.client_by_token(new) is None


# ---------- 규칙 점검 ----------
def test_compliance_rules():
    assert compliance.check_report(GOOD_BODY) == []
    bad = GOOD_BODY + "\n다음 달 원달러 환율은 오를 것입니다."
    assert any(i["rule"] == "환율 방향 예측 표현" for i in compliance.check_report(bad))
    assert compliance.has_errors(compliance.check_report(GOOD_BODY + "\nKIKO 상품 가입을 추천합니다."))
    assert not compliance.has_errors(compliance.check_report(GOOD_BODY + "\nKIKO 같은 구조는 손실이 커질 수 있어 권하지 않습니다."))
    summary = {"exposure": {"rate_sources": {"USD": "offline-sample"}}}
    no_disclosure = GOOD_BODY.replace("이번 수치는 샘플 환율로 계산했습니다.", "")
    assert any(i["rule"] == "sample_disclosure" for i in compliance.check_report(no_disclosure, summary))
    assert compliance.check_report("짧음")[0]["rule"] == "length"
    out = compliance.with_disclaimer(GOOD_BODY)
    assert "투자 권유가 아닙니다" in out and compliance.with_disclaimer(out) == out


# ---------- 정형 모드 (AI 없음) ----------
def test_template_report_approve_deliver(store, provider):
    _, token = add_demo_client(store)
    off = Office(store, provider=provider, ai=False)
    t = off.prepare_report("acme", "테스트")
    assert t["status"] == "done"
    item = store.inbox_item(t["result"]["inbox_id"])
    assert item["status"] == "pending" and item["meta"]["mode"] == "template"
    assert "{'" not in item["body"]  # 출처가 사전 그대로 찍히지 않음
    d = off.approve(item["id"])
    assert d["status"] == "approved"
    reps = store.delivered_reports("acme", with_body=True)
    assert len(reps) == 1 and "투자 권유가 아닙니다" in reps[0]["body"]
    with pytest.raises(ValueError):
        off.approve(item["id"])  # 두 번 발송 금지


def test_report_without_positions_fails_and_is_recorded(store, provider):
    store.add_client("empty", "빈회사", plan="pro")
    off = Office(store, provider=provider, ai=False)
    with pytest.raises(ValueError):
        off.prepare_report("empty")
    t = store.tasks(1)[0]
    assert t["status"] == "failed" and "포지션" in t["error"]


# ---------- AI 직원 흐름 ----------
def test_ai_report_pipeline_with_revision(store, provider):
    add_demo_client(store)
    staff = FakeStaff({
        "analyst": [{"headline": "USD 헤지 부족", "memo": "- USD 부족분 큼", "priority": "high"}],
        "writer": [{"title": "12월 자문 리포트", "body": GOOD_BODY + "\n환율은 오를 것입니다."},
                   {"title": "12월 자문 리포트", "body": GOOD_BODY}],
        "reviewer": [{"verdict": "revise", "summary": "예측 표현", "issues": ["예측 문장 삭제"]},
                     {"verdict": "approve", "summary": "수치 일치", "issues": []}],
    })
    off = Office(store, staff=staff, provider=provider)
    t = off.prepare_report("acme", "주간")
    assert [r for r, _ in staff.calls] == ["analyst", "writer", "reviewer", "writer", "reviewer"]
    assert "예측 문장 삭제" in staff.calls[3][1] and "환율 방향 예측" in staff.calls[3][1]
    item = store.inbox_item(t["result"]["inbox_id"])
    assert item["body"] == GOOD_BODY and item["priority"] == "high"
    assert item["meta"]["review"]["verdict"] == "approve" and not item["meta"]["needs_attention"]
    assert item["prepared_by"] == ["analyst", "writer", "reviewer"]
    ov = off.overview()
    assert ov["ai_cost"]["total_krw"] > 0 and {s["id"]: s["runs_month"] for s in ov["staff"]}["writer"] == 2


def test_blocked_report_needs_override_and_reject_redraft(store, provider):
    add_demo_client(store)
    bad = GOOD_BODY + "\n수익 보장 상품입니다."
    staff = FakeStaff({
        "analyst": [{"headline": "h", "memo": "m", "priority": "normal"}],
        "writer": [{"title": "R", "body": bad}] * 3 + [{"title": "R2", "body": GOOD_BODY}],
        "reviewer": [{"verdict": "revise", "summary": "보장 표현", "issues": []}] * 3
                    + [{"verdict": "approve", "summary": "ok", "issues": []}],
    })
    off = Office(store, staff=staff, provider=provider)
    item = store.inbox_item(off.prepare_report("acme")["result"]["inbox_id"])
    assert item["meta"]["needs_attention"] and item["priority"] == "high"
    with pytest.raises(ValueError, match="규칙 점검"):
        off.approve(item["id"])
    out = off.reject(item["id"], feedback="보장 표현 빼고 다시")
    assert out["redraft_task"] is not None
    t = off.run_task(out["redraft_task"]["id"])
    new = store.inbox_item(t["result"]["inbox_id"])
    assert new["meta"]["revision_of"] == item["id"] and new["meta"]["owner_feedback"] == "보장 표현 빼고 다시"
    assert "보장 표현 빼고 다시" in staff.calls[-2][1]
    assert off.approve(new["id"])["status"] == "approved"


def test_escalation_reply_reaches_client(store, provider):
    add_demo_client(store)
    off = Office(store, provider=provider, ai=False)
    item = store.add_inbox("escalation", "[문의]", "요약", "acme", meta={"question": "선물환 해도 되나요?"})
    with pytest.raises(ValueError):
        off.approve(item["id"], body="  ")
    off.approve(item["id"], body="나눠서 체결하세요.")
    msgs = store.client_messages("acme")
    assert msgs[0]["question"] == "선물환 해도 되나요?" and msgs[0]["answer"] == "나눠서 체결하세요."


def test_alert_sweep_queues_report_only_for_advisory_clients(store, provider, monkeypatch):
    add_demo_client(store, "pro-co", plan="pro")
    add_demo_client(store, "basic-co", plan="basic")
    off = Office(store, provider=provider, ai=False)
    t = off.run_task(off.queue("alert_sweep")["id"])
    assert set(t["result"]["limit"]) == {"pro-co", "basic-co"}  # 데모는 한도 대비 89.5%
    pending = store.inbox("pending")
    assert [i["client_id"] for i in pending] == ["pro-co"]
    # 이미 승인 대기 리포트가 있으면 또 만들지 않는다
    off.run_task(off.queue("alert_sweep")["id"])
    assert len(store.inbox("pending")) == 1


def test_support_escalation_tool_creates_inbox_item(store, provider):
    add_demo_client(store)
    off = Office(store, staff=FakeStaff({}), provider=provider)
    off.staff.client = object()  # API 호출은 하지 않음
    agent = off.make_support_agent("acme")
    names = [t.name for t in agent.tools]
    assert "escalate_to_owner" in names and "add_exposure" not in names and "update_settings" not in names
    esc = next(t for t in agent.tools if t.name == "escalate_to_owner")
    esc.call({"question": "해지하고 싶어요", "summary": "계약 해지 문의", "urgency": "high"})
    item = store.inbox("pending")[0]
    assert item["kind"] == "escalation" and item["priority"] == "high" and item["client_id"] == "acme"


# ---------- 일정 ----------
def test_schedule_slots_and_run_due(store, provider):
    spec = {"every": "hour", "minute": 5, "hours": [9, 18], "weekdays_only": True}
    mon_10 = datetime(2026, 12, 14, 10, 0, tzinfo=KST)
    assert scheduler.last_slot(spec, mon_10) == datetime(2026, 12, 14, 9, 5, tzinfo=KST)
    sat = datetime(2026, 12, 19, 12, 0, tzinfo=KST)
    assert scheduler.last_slot(spec, sat) == datetime(2026, 12, 18, 18, 5, tzinfo=KST)
    assert scheduler.next_slot({"every": "week", "weekday": 0, "at": "07:00"}, sat) == datetime(2026, 12, 21, 7, 0, tzinfo=KST)
    assert scheduler.describe({"every": "day", "at": "08:30", "weekdays_only": True}) == "평일 08:30"
    with pytest.raises(ValueError):
        scheduler.validate_spec({"every": "day", "at": "25:00"})

    add_demo_client(store)
    off = Office(store, provider=provider, ai=False)
    jobs = scheduler.ensure_schedule(store)
    for j in jobs:  # 과거 시점을 마지막 실행으로
        store.update_job(j["id"], last_run="2026-12-13T00:00:00+09:00")
    ran = scheduler.run_due(off, at=mon_10)
    assert {r["job"] for r in ran} == {"alert_sweep", "daily_briefing", "weekly_reports"}
    assert scheduler.run_due(off, at=mon_10) == []  # 같은 회차는 한 번만
    store.update_job("alert_sweep", enabled=False)
    assert [r["job"] for r in scheduler.run_due(off, at=datetime(2026, 12, 14, 11, 30, tzinfo=KST))] == []
    kinds = {i["kind"] for i in store.inbox("pending")}
    assert kinds == {"report", "briefing"}


# ---------- 웹 ----------
@pytest.fixture
def server(store, provider):
    _, tok_a = add_demo_client(store, "aaa", plan="pro")
    _, tok_b = add_demo_client(store, "bbb", plan="basic")
    off = Office(store, provider=provider, ai=False)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_company_handler(off, "OWNER"))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield httpd.server_port, tok_a, tok_b, off
    httpd.shutdown()


def call(port, method, path, token=None, body=None):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
    h = {"Content-Type": "application/json"}
    if token:
        h["X-FX-Token"] = token
    c.request(method, path, body=json.dumps(body) if body is not None else ("{}" if method == "POST" else None), headers=h)
    r = c.getresponse()
    data = r.read()
    try:
        return r.status, json.loads(data)
    except json.JSONDecodeError:
        return r.status, data.decode()


def test_web_access_control_and_portal(server):
    port, tok_a, tok_b, off = server
    assert call(port, "GET", "/admin/api/overview")[0] == 403
    assert call(port, "GET", "/admin/api/overview", tok_a)[0] == 403
    assert call(port, "GET", "/api/dashboard", "OWNER")[0] == 403
    assert call(port, "GET", "/api/dashboard")[0] == 403
    s, d = call(port, "GET", "/api/dashboard", tok_a)
    assert s == 200 and d["portal"]["client"] == "aaa 무역" and d["portal"]["advisory"] is True
    s, d = call(port, "GET", "/api/dashboard", tok_b)
    assert d["portal"]["advisory"] is False
    # 고객사 A 가 포지션을 지워도 B 는 그대로
    pid = call(port, "GET", "/api/dashboard", tok_a)[1]["positions"]["exposures"][0]["id"]
    assert call(port, "DELETE", f"/api/positions/{pid}", tok_a)[0] == 200
    assert len(call(port, "GET", "/api/dashboard", tok_b)[1]["positions"]["exposures"]) == 8
    assert call(port, "POST", "/api/slack/report", tok_a)[0] == 400  # 고객 웹훅 미설정 → 대표 웹훅으로 새지 않음
    s, html = call(port, "GET", "/admin")
    assert s == 200 and "대표 콘솔" in html


def test_web_admin_flow(server):
    port, tok_a, _, off = server
    s, ov = call(port, "GET", "/admin/api/overview", "OWNER")
    assert s == 200 and len(ov["clients"]) == 2 and ov["mrr_krw"] == 300_000
    s, t = call(port, "POST", "/admin/api/clients/aaa/report", "OWNER", {"reason": "테스트"})
    assert s == 200
    off.wait()
    assert call(port, "POST", "/admin/api/clients/aaa/report", "OWNER", {})[0] == 409  # 승인 대기 중
    item = call(port, "GET", "/admin/api/overview", "OWNER")[1]["inbox"][0]
    s, d = call(port, "POST", f"/admin/api/inbox/{item['id']}/approve", "OWNER", {"body": GOOD_BODY})
    assert s == 200 and d["status"] == "approved"
    assert call(port, "POST", f"/admin/api/inbox/{item['id']}/approve", "OWNER", {})[0] == 400
    reps = call(port, "GET", "/api/dashboard", tok_a)[1]["portal"]["reports"]
    s, r = call(port, "GET", f"/api/reports/{reps[0]['id']}", tok_a)
    assert s == 200 and GOOD_BODY[:20] in r["body"]
    s, new = call(port, "POST", "/admin/api/clients", "OWNER", {"id": "ccc", "name": "씨씨", "plan": "pro", "demo": True})
    assert s == 200 and call(port, "GET", "/api/dashboard", new["token"])[1]["portal"]["client"] == "씨씨"
    assert call(port, "POST", "/admin/api/schedule/weekly_reports", "OWNER", {"enabled": False})[1]["enabled"] is False
    assert call(port, "POST", "/admin/api/schedule/nope", "OWNER", {"enabled": False})[0] == 404


# ---------- 실제 실행기 (로컬 스텁 API) ----------
def test_staff_runner_captures_submission(store, provider, monkeypatch):
    from tests.test_agent import Stub, _msg

    stub = Stub([
        _msg([{"type": "tool_use", "id": "tu1", "name": "get_exposure_report", "input": {}}], "tool_use"),
        _msg([{"type": "tool_use", "id": "tu2", "name": "submit_analysis",
               "input": {"headline": "USD 부족", "memo_markdown": "- 메모", "priority": "high"}}], "tool_use"),
        _msg([{"type": "text", "text": "제출했습니다."}], "end_turn"),
    ])
    import anthropic

    client = anthropic.Anthropic(api_key="test", base_url=stub.url, max_retries=0)
    add_demo_client(store)
    off = Office(store, provider=provider)
    res = Staff(client).run("analyst", off.svc("acme"), "분석하세요")
    assert res.submission == {"headline": "USD 부족", "memo": "- 메모", "priority": "high"}
    assert res.usage["requests"] == 3 and res.usage["input_tokens"] == 30
    tools = {t["name"] for t in stub.requests[0]["body"]["tools"]}
    assert "submit_analysis" in tools and "add_exposure" not in tools and "send_slack_message" not in tools
    assert stub.requests[0]["body"]["model"] == "claude-opus-5-5"
    assert "리스크 애널리스트" in json.dumps(stub.requests[0]["body"]["system"], ensure_ascii=False)
