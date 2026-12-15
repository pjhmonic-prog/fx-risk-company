"""Slack 웹훅 전송 테스트 (로컬 스텁 서버)."""

import json
import threading
from datetime import date, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from fxagent import cli, rates
from fxagent.notify import SlackError, SlackNotifier, _won, to_mrkdwn
from fxagent.service import FXService


class Hook:
    def __init__(self, status=200, body="ok"):
        self.posts, self.status, self.body = [], status, body
        hook = self

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                hook.posts.append(json.loads(self.rfile.read(int(self.headers["content-length"]))))
                data = hook.body.encode()
                self.send_response(hook.status)
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *a):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}/services/T/B/X"


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    monkeypatch.setenv("FXAGENT_OFFLINE", "1")
    hook = Hook()
    monkeypatch.setenv("SLACK_WEBHOOK_URL", hook.url)
    monkeypatch.setenv("SLACK_MENTION", "<!channel>")
    svc = FXService(tmp_path, provider=rates.RateProvider(offline=True))
    due = (date.today() + timedelta(days=30)).isoformat()
    svc.portfolio.add_exposure(type="receivable", currency="USD", amount=2_000_000, due_date=due)
    svc.portfolio.add_exposure(type="payable", currency="JPY", amount=30_000_000, due_date=due)
    return hook, svc, tmp_path


def _all_text(payload):
    return json.dumps(payload, ensure_ascii=False)


def test_won_format():
    assert _won(123_456_789) == "1.23억 원"
    assert _won(-45_600_000) == "-4,560만 원"
    assert _won(999) == "999원"


def test_to_mrkdwn():
    assert to_mrkdwn("## 제목\n**굵게** 본문") == "*제목*\n*굵게* 본문"


def test_check_alerts_posts_to_slack(env):
    hook, svc, d = env
    svc.add_alert("USD", "above", 1000, "선물환 매도 검토")
    assert cli.main(["--data-dir", str(d), "check-alerts", "--slack"]) == 2
    assert len(hook.posts) == 1
    text = _all_text(hook.posts[0])
    assert "<!channel>" in text and "USD" in text and "선물환 매도 검토" in text and "샘플 데이터" in text
    # 발동된 알림은 비활성화 → 재실행 시 전송 없음
    assert cli.main(["--data-dir", str(d), "check-alerts", "--slack"]) == 0
    assert len(hook.posts) == 1


def test_failed_send_reactivates_alert(env):
    hook, svc, d = env
    hook.status, hook.body = 404, "no_service"
    svc.add_alert("USD", "above", 1000)
    assert cli.main(["--data-dir", str(d), "check-alerts", "--slack"]) == 1
    assert svc.list_alerts()[0]["active"] is True
    hook.status, hook.body = 200, "ok"
    assert cli.main(["--data-dir", str(d), "check-alerts", "--slack"]) == 2
    assert svc.list_alerts()[0]["active"] is False


def test_limit_warning(env):
    hook, svc, d = env
    svc.update_config({"loss_limit_krw": 1_000_000, "var_warn_pct": 80})  # VaR 가 한도를 크게 초과
    assert cli.main(["--data-dir", str(d), "check-alerts", "--slack"]) == 2
    assert "한도 경고" in _all_text(hook.posts[0])
    svc.update_config({"loss_limit_krw": 1e15})
    assert cli.main(["--data-dir", str(d), "check-alerts", "--slack"]) == 0


def test_report_summary_blocks(env):
    hook, svc, d = env
    assert cli.main(["--data-dir", str(d), "report", "--slack"]) == 0
    p = hook.posts[0]
    assert p["blocks"][0]["type"] == "header"
    text = _all_text(p)
    for key in ("통화별 순노출", "VaR", "최악 시나리오", "헤지 조치 필요", "샘플 환율"):
        assert key in text
    assert all(len(b.get("text", {}).get("text", "")) <= 3000 for b in p["blocks"])


def test_slack_required_when_flag_given(env, monkeypatch):
    _, _, d = env
    monkeypatch.delenv("SLACK_WEBHOOK_URL")
    assert cli.main(["--data-dir", str(d), "check-alerts", "--slack"]) == 1


def test_notifier_errors():
    with pytest.raises(SlackError):
        SlackNotifier(webhook_url="").post("x")
    with pytest.raises(SlackError, match="연결할 수 없습니다"):
        SlackNotifier(webhook_url="http://127.0.0.1:9/nope").post("x")


def test_agent_tool_sends(env):
    from fxagent.tools import make_tools

    hook, svc, _ = env
    tool = {t.name: t for t in make_tools(svc)}["send_slack_message"]
    assert json.loads(tool.call({"text": "## 요약\n**VaR** 1억"}))["sent"] is True
    assert "*요약*" in _all_text(hook.posts[0])
