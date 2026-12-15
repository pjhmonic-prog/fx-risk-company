"""웹 대시보드 API 테스트 (실제 HTTP 서버를 스레드로 띄움)."""

import http.client
import json
import threading
from datetime import date, timedelta
from http.server import ThreadingHTTPServer

import pytest

from fxagent import rates
from fxagent.web import Dashboard, make_handler


class FakeAgent:
    def __init__(self, svc):
        self.svc, self.messages, self.calls = svc, [], []

    def ask(self, text):
        self.calls.append(text)
        self.svc.portfolio.add_exposure(type="payable", currency="EUR", amount=1000)
        return f"**답변**: {text}"

    def reset(self):
        self.calls.clear()


@pytest.fixture
def server(tmp_path):
    def start(token=None, agent=True):
        app = Dashboard(str(tmp_path), provider=rates.RateProvider(offline=True),
                        agent_factory=FakeAgent if agent else None)
        due = (date.today() + timedelta(days=40)).isoformat()
        app.svc.portfolio.add_exposure(type="receivable", currency="USD", amount=500_000, due_date=due)
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(app, token))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        servers.append(httpd)
        return httpd.server_port, app

    servers = []
    yield start
    for s in servers:
        s.shutdown()
        s.server_close()


def req(port, method, path, body=None, headers=None, host="localhost"):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    h = {"Host": f"{host}:{port}"}
    if body is not None:
        h["Content-Type"] = "application/json"
    h.update(headers or {})
    c.request(method, path, body=json.dumps(body) if body is not None else None, headers=h)
    r = c.getresponse()
    raw = r.read()
    ctype = r.getheader("Content-Type", "")
    return r.status, (json.loads(raw) if ctype.startswith("application/json") else raw.decode()), r


def test_index_served_with_security_headers(server):
    port, _ = server()
    status, body, r = req(port, "GET", "/")
    assert status == 200 and "<title>" in body
    assert "default-src 'self'" in r.getheader("Content-Security-Policy")
    assert r.getheader("X-Frame-Options") == "DENY"


def test_dashboard_payload(server):
    port, _ = server()
    status, d, _ = req(port, "GET", "/api/dashboard")
    assert status == 200
    usd = d["summary"]["exposure"]["by_currency"]["USD"]
    assert usd["net_after_hedge"] == 500_000
    assert d["summary"]["var"]["historical_var_krw"] > 0
    assert d["summary"]["stress"] and d["summary"]["recommend"]["actions"]
    assert d["agent_available"] is True


def test_history_and_validation(server):
    port, _ = server()
    status, h, _ = req(port, "GET", "/api/history?currency=usd&days=90")
    assert status == 200 and h["currency"] == "USD" and h["source"] == "offline-sample" and len(h["series"]) > 40
    assert req(port, "GET", "/api/history?currency=../x")[0] == 400


def test_crud_positions_alerts_settings(server):
    port, app = server()
    s, e, _ = req(port, "POST", "/api/exposures", {"type": "payable", "currency": "jpy", "amount": "1000000",
                                                  "due_date": "", "counterparty": "A"})
    assert s == 200 and e["currency"] == "JPY" and e["due_date"] is None
    s, h, _ = req(port, "POST", "/api/hedges", {"instrument": "forward", "direction": "sell", "currency": "USD",
                                               "amount": "100000", "rate": "1380", "maturity": "2026-12-31"})
    assert s == 200
    d = req(port, "GET", "/api/dashboard")[1]
    assert len(d["positions"]["exposures"]) == 2 and len(d["positions"]["hedges"]) == 1
    assert req(port, "DELETE", f"/api/positions/{e['id']}")[0] == 200
    assert req(port, "DELETE", f"/api/positions/{e['id']}")[0] == 404
    # 잘못된 입력은 400
    assert req(port, "POST", "/api/exposures", {"type": "bogus", "currency": "USD", "amount": 1})[0] == 400
    assert req(port, "POST", "/api/exposures", {"currency": "USD"})[0] == 400

    s, a, _ = req(port, "POST", "/api/alerts", {"currency": "USD", "condition": "above", "rate": "1000"})
    assert s == 200
    s, r, _ = req(port, "POST", "/api/alerts/check", {})
    assert [x["id"] for x in r["triggered"]] == [a["id"]]
    assert req(port, "DELETE", f"/api/alerts/{a['id']}")[0] == 200

    req(port, "POST", "/api/settings", {"budget_rates": {"USD": 1350, "JPY": 9}})
    s, cfg, _ = req(port, "POST", "/api/settings", {"budget_rates": {"USD": 1360}, "risk_policy": "conservative"})
    assert s == 200 and cfg["budget_rates"] == {"USD": 1360}  # 웹 설정은 통째로 교체
    assert req(port, "GET", "/api/recommend?policy=conservative")[1]["policy"] == "conservative"
    assert req(port, "GET", "/api/recommend?policy=nope")[0] == 400


def test_compare(server):
    port, _ = server()
    s, r, _ = req(port, "POST", "/api/compare", {"currency": "USD", "amount": "100000", "direction": "receive", "days": "90"})
    assert s == 200 and r["forward"]["rate"] > 0 and len(r["scenario_payoff"]) == 5


def test_rejects_non_json_post(server):
    port, _ = server()
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    c.request("POST", "/api/alerts", body="currency=USD&condition=above&rate=1",
              headers={"Host": f"localhost:{port}", "Content-Type": "application/x-www-form-urlencoded"})
    assert c.getresponse().status == 415


def test_rejects_foreign_host_header(server):
    port, _ = server()
    assert req(port, "GET", "/api/dashboard", host="evil.example.com")[0] == 403


def test_token_required_when_configured(server):
    port, _ = server(token="s3cret")
    assert req(port, "GET", "/api/dashboard")[0] == 403
    assert req(port, "GET", "/api/dashboard", headers={"X-FX-Token": "wrong"})[0] == 403
    assert req(port, "GET", "/api/dashboard", headers={"X-FX-Token": "s3cret"}, host="10.0.0.5")[0] == 200


def test_chat_uses_agent_and_shares_files(server):
    port, app = server()
    s, r, _ = req(port, "POST", "/api/chat", {"message": "EUR 채무 등록"})
    assert s == 200 and r["answer"].startswith("**답변**")
    # 에이전트가 쓴 포지션이 대시보드에 반영된다
    d = req(port, "GET", "/api/dashboard")[1]
    assert "EUR" in d["summary"]["exposure"]["by_currency"]
    assert req(port, "POST", "/api/chat", {"message": "  "})[0] == 400
    assert req(port, "POST", "/api/chat/reset", {})[0] == 200


def test_chat_unavailable_without_key(server, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    port, _ = server(agent=False)
    assert req(port, "POST", "/api/chat", {"message": "hi"})[0] == 503


def test_slack_report_requires_webhook(server, monkeypatch):
    monkeypatch.delenv("SLACK_WEBHOOK_URL", raising=False)
    port, _ = server()
    assert req(port, "POST", "/api/slack/report", {})[0] == 400


def test_serve_refuses_public_host_without_token(monkeypatch, tmp_path):
    from fxagent.web import serve

    monkeypatch.delenv("FXAGENT_WEB_TOKEN", raising=False)
    assert serve(str(tmp_path), host="0.0.0.0", port=0) == 1
