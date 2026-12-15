"""로컬 스텁 서버로 에이전트 루프를 검증 (실제 API 호출 없음)."""

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import anthropic
import pytest

from fxagent import rates
from fxagent.agent import FXAgent
from fxagent.service import FXService


def _msg(content, stop_reason):
    return {
        "id": "msg_test", "type": "message", "role": "assistant", "model": "claude-opus-5-5",
        "content": content, "stop_reason": stop_reason, "stop_sequence": None,
        "usage": {"input_tokens": 10, "output_tokens": 10},
    }


class Stub:
    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []
        stub = self

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["content-length"])))
                stub.requests.append({"body": body, "beta": self.headers.get("anthropic-beta")})
                resp = stub.responses.pop(0)
                status, payload = (resp if isinstance(resp, tuple) else (200, resp))
                data = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *a):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server.server_port}"


@pytest.fixture
def svc(tmp_path):
    s = FXService(tmp_path, provider=rates.RateProvider(offline=True))
    s.portfolio.add_exposure(type="receivable", currency="USD", amount=100_000, due_date="2026-12-01")
    return s


def _client(stub, monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    return anthropic.Anthropic(api_key="test", base_url=stub.url, max_retries=0)


def test_tool_loop_and_request_shape(svc, monkeypatch):
    stub = Stub([
        _msg([{"type": "tool_use", "id": "tu_1", "name": "get_exposure_report", "input": {}}], "tool_use"),
        _msg([{"type": "text", "text": "USD 순노출은 100,000달러입니다."}], "end_turn"),
        _msg([{"type": "text", "text": "두 번째 답변"}], "end_turn"),
    ])
    agent = FXAgent(svc, client=_client(stub, monkeypatch), verbose=False)
    assert agent.ask("노출 알려줘") == "USD 순노출은 100,000달러입니다."

    first, second = stub.requests[0], stub.requests[1]
    assert first["body"]["model"] == "claude-opus-5-5"
    assert first["body"]["thinking"] == {"type": "adaptive"}
    assert first["body"]["fallbacks"] == "default"
    assert "server-side-fallback-2026-07-01" in first["beta"]
    assert len(first["body"]["tools"]) == 15
    # 두 번째 요청에는 도구 결과가 포함되어야 함
    tool_result = second["body"]["messages"][-1]["content"][0]
    assert tool_result["type"] == "tool_result" and tool_result["tool_use_id"] == "tu_1"
    assert json.loads(tool_result["content"][0]["text"] if isinstance(tool_result["content"], list)
                      else tool_result["content"])["by_currency"]["USD"]["net_after_hedge"] == 100_000

    # 다음 턴은 이전 이력(user, assistant, tool_result, assistant) 위에 이어진다
    assert agent.ask("고마워") == "두 번째 답변"
    roles = [m["role"] for m in stub.requests[2]["body"]["messages"]]
    assert roles == ["user", "assistant", "user", "assistant", "user"]


def test_tool_error_is_reported_to_model(svc, monkeypatch):
    stub = Stub([
        _msg([{"type": "tool_use", "id": "tu_1", "name": "add_exposure",
               "input": {"type": "bogus", "currency": "USD", "amount": 1}}], "tool_use"),
        _msg([{"type": "text", "text": "유형을 확인해 주세요."}], "end_turn"),
    ])
    agent = FXAgent(svc, client=_client(stub, monkeypatch), verbose=False)
    assert agent.ask("등록해줘") == "유형을 확인해 주세요."
    result = stub.requests[1]["body"]["messages"][-1]["content"][0]
    assert result["is_error"] is True


def test_history_rolled_back_on_api_error(svc, monkeypatch):
    stub = Stub([(500, {"type": "error", "error": {"type": "api_error", "message": "boom"}})])
    agent = FXAgent(svc, client=_client(stub, monkeypatch), verbose=False)
    with pytest.raises(anthropic.InternalServerError):
        agent.ask("안녕")
    assert agent.messages == []
