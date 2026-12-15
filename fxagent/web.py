"""로컬 웹 대시보드 서버 (표준 라이브러리만 사용).

  fxagent web [--host 127.0.0.1] [--port 8765]

보안
- 기본은 127.0.0.1 에만 바인딩한다. 다른 주소로 열려면 FXAGENT_WEB_TOKEN 이 필요하다.
- 토큰이 설정되면 모든 /api 요청에 X-FX-Token 헤더가 있어야 한다. (첫 접속: http://host:port/?token=...)
- 토큰이 없으면 Host 헤더가 localhost 계열일 때만 응답한다(DNS 리바인딩 방지).
- 변경 요청은 Content-Type: application/json 만 받는다. 교차 출처 페이지가 이런 요청을 보내려면
  사전 요청(preflight)이 필요한데 이 서버는 CORS 를 허용하지 않으므로 CSRF 가 차단된다.
"""

from __future__ import annotations

import hmac
import json
import os
import re
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import hedging
from .rates import RateProvider
from .service import FXService

STATIC_DIR = Path(__file__).parent / "static"
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1", "[::1]"}
MAX_BODY = 64 * 1024


class ApiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


class Dashboard:
    """요청 처리에 쓰는 상태: 서비스, (선택) 에이전트, 잠금."""

    def __init__(self, data_dir: str, provider: RateProvider | None = None, agent_factory=None):
        self.provider = provider or RateProvider(spot_ttl=300)
        self.svc = FXService(data_dir, provider=self.provider)
        self.lock = threading.RLock()
        self._agent_factory = agent_factory
        self._agent = None
        self._agent_lock = threading.Lock()

    # ---------- 조회 ----------
    def dashboard(self) -> dict:
        with self.lock:
            self.svc.reload()
            cfg = self.svc.config
            summary = self.svc.report_summary()
            pf = self.svc.portfolio
            return {
                "config": cfg,
                "summary": summary,
                "positions": {
                    "exposures": [{**e.__dict__, "type_label": self.svc.type_labels()[e.type]} for e in pf.exposures],
                    "hedges": [h.__dict__ for h in pf.hedges],
                },
                "alerts": self.svc.list_alerts(),
                "policies": hedging.POLICY_LABELS,
                "exposure_types": self.svc.type_labels(),
                "agent_available": self.agent_available(),
                "slack_available": bool(os.environ.get("SLACK_WEBHOOK_URL")),
            }

    def history(self, currency: str, days: int) -> dict:
        currency = currency.upper()
        if not re.fullmatch(r"[A-Z]{3}", currency):
            raise ApiError(400, "통화코드가 올바르지 않습니다.")
        days = max(30, min(days, 1095))
        series, source = self.svc.history(currency, days)
        return {"currency": currency, "source": source, "series": series}

    def recommend(self, policy: str) -> dict:
        with self.lock:
            self.svc.reload()
            return self.svc.recommend(policy)

    def compare(self, body: dict) -> dict:
        return self.svc.compare_hedges(body["currency"], float(body["amount"]), body["direction"],
                                       int(body["days"]), body.get("strike") or None)

    # ---------- 변경 ----------
    def add_exposure(self, body: dict) -> dict:
        with self.lock:
            self.svc.reload()
            e = self.svc.portfolio.add_exposure(
                type=body["type"], currency=body["currency"], amount=float(body["amount"]),
                due_date=body.get("due_date") or None, counterparty=body.get("counterparty", ""),
                note=body.get("note", ""))
            return e.__dict__

    def add_hedge(self, body: dict) -> dict:
        with self.lock:
            self.svc.reload()
            h = self.svc.portfolio.add_hedge(
                instrument=body["instrument"], direction=body["direction"], currency=body["currency"],
                amount=float(body["amount"]), rate=float(body["rate"]), maturity=body["maturity"],
                note=body.get("note", ""))
            return h.__dict__

    def remove_position(self, item_id: str) -> dict:
        with self.lock:
            self.svc.reload()
            if not self.svc.portfolio.remove(item_id):
                raise ApiError(404, "해당 항목이 없습니다.")
            return {"removed": item_id}

    def add_alert(self, body: dict) -> dict:
        with self.lock:
            return self.svc.add_alert(body["currency"], body["condition"], float(body["rate"]), body.get("note", ""))

    def remove_alert(self, alert_id: str) -> dict:
        with self.lock:
            if not self.svc.remove_alert(alert_id):
                raise ApiError(404, "해당 알림이 없습니다.")
            return {"removed": alert_id}

    def check_alerts(self) -> dict:
        with self.lock:
            return {"triggered": self.svc.check_alerts()}

    def update_settings(self, body: dict) -> dict:
        with self.lock:
            return self.svc.update_config(body, replace_dicts=True)

    def slack_report(self) -> dict:
        from .notify import SlackError, SlackNotifier

        slack = SlackNotifier()
        if not slack.enabled:
            raise ApiError(400, "SLACK_WEBHOOK_URL 이 설정되지 않았습니다.")
        with self.lock:
            self.svc.reload()
            summary = self.svc.report_summary()
            company = self.svc.config["company"]
        try:
            slack.report(company, summary)
        except SlackError as e:
            raise ApiError(502, str(e)) from e
        return {"sent": True}

    # ---------- 에이전트 ----------
    def agent_available(self) -> bool:
        return self._agent_factory is not None or bool(
            os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN"))

    def _get_agent(self):
        if self._agent is None:
            # 에이전트는 자체 FXService 를 쓰고(파일로 동기화), 환율 캐시는 공유한다.
            agent_svc = FXService(self.svc.dir, provider=self.provider)
            if self._agent_factory:
                self._agent = self._agent_factory(agent_svc)
            else:
                from .agent import FXAgent

                self._agent = FXAgent(agent_svc, verbose=False)
        return self._agent

    def chat(self, message: str) -> dict:
        import anthropic

        message = (message or "").strip()
        if not message:
            raise ApiError(400, "메시지를 입력하세요.")
        if not self.agent_available():
            raise ApiError(503, "ANTHROPIC_API_KEY 가 설정되지 않아 에이전트를 쓸 수 없습니다.")
        if not self._agent_lock.acquire(blocking=False):
            raise ApiError(409, "이전 질문을 처리하는 중입니다. 잠시 후 다시 시도하세요.")
        try:
            agent = self._get_agent()
            agent.svc.reload()
            start = len(agent.messages)
            try:
                answer = agent.ask(message)
            except anthropic.RateLimitError as e:
                raise ApiError(429, "Claude API 요청 한도를 초과했습니다. 잠시 후 다시 시도하세요.") from e
            except anthropic.APIConnectionError as e:
                raise ApiError(502, "Claude API 에 연결할 수 없습니다.") from e
            except anthropic.APIStatusError as e:
                raise ApiError(502, f"Claude API 오류 ({e.status_code}): {e.message}") from e
            tools = []
            for m in agent.messages[start:]:
                if m["role"] == "assistant" and not isinstance(m["content"], str):
                    tools += [b.name for b in m["content"] if getattr(b, "type", None) == "tool_use"]
            return {"answer": answer, "tools": tools}
        finally:
            self._agent_lock.release()

    def chat_reset(self) -> dict:
        with self._agent_lock:
            if self._agent is not None:
                self._agent.reset()
        return {"reset": True}


def make_handler(app: Dashboard | None, token: str | None, resolve=None):
    """app: 단일 대시보드. resolve(handler) 를 주면 요청마다 대상 대시보드를 고른다(None 이면 403).
    resolve 는 인증까지 책임진다 (멀티 테넌트 서버용)."""

    class Handler(BaseHTTPRequestHandler):
        server_version = "fxagent"

        def log_message(self, fmt, *args):
            if os.environ.get("FXAGENT_WEB_LOG"):
                super().log_message(fmt, *args)

        # ---------- 공통 ----------
        def _send(self, status: int, body: bytes, ctype: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            if ctype.startswith("text/html"):
                self.send_header("Content-Security-Policy",
                                 "default-src 'self'; style-src 'self' 'unsafe-inline'; "
                                 "script-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _json(self, status: int, obj) -> None:
            self._send(status, json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8"),
                       "application/json; charset=utf-8")

        def _authorized(self) -> bool:
            if token:
                return hmac.compare_digest(self.headers.get("X-FX-Token", ""), token)
            host = self.headers.get("Host") or ""
            host = host.split("]")[0] + "]" if host.startswith("[") else host.split(":")[0]
            return host in LOOPBACK_HOSTS

        def _body(self) -> dict:
            if not (self.headers.get("Content-Type") or "").startswith("application/json"):
                raise ApiError(415, "Content-Type 은 application/json 이어야 합니다.")
            n = int(self.headers.get("Content-Length") or 0)
            if n > MAX_BODY:
                raise ApiError(413, "요청이 너무 큽니다.")
            try:
                data = json.loads(self.rfile.read(n) or b"{}")
            except json.JSONDecodeError as e:
                raise ApiError(400, "JSON 형식이 올바르지 않습니다.") from e
            if not isinstance(data, dict):
                raise ApiError(400, "JSON 객체가 필요합니다.")
            return data

        def _dispatch(self, method: str) -> None:
            url = urlparse(self.path)
            path = url.path
            if method in ("GET", "HEAD") and not path.startswith("/api/"):
                return self._static(path)
            target = resolve(self) if resolve else (app if self._authorized() else None)
            if target is None:
                return self._json(403, {"error": "접근이 허용되지 않습니다. 토큰 또는 접속 주소를 확인하세요."})
            try:
                result = self._route(target, method, path, parse_qs(url.query))
            except ApiError as e:
                return self._json(e.status, {"error": str(e)})
            except (KeyError, TypeError) as e:
                return self._json(400, {"error": f"필수 항목이 없거나 형식이 잘못되었습니다: {e}"})
            except ValueError as e:
                return self._json(400, {"error": str(e)})
            except Exception as e:  # noqa: BLE001
                print(f"[web] 처리 중 오류: {e!r}", file=sys.stderr)
                return self._json(500, {"error": "서버 내부 오류가 발생했습니다."})
            self._json(200, result)

        def _route(self, app, method: str, path: str, q: dict):
            m = re.fullmatch(r"/api/(positions|alerts)/([0-9a-f]{1,32})", path)
            if method == "DELETE" and m:
                return app.remove_position(m[2]) if m[1] == "positions" else app.remove_alert(m[2])
            routes = {
                ("GET", "/api/dashboard"): lambda: app.dashboard(),
                ("GET", "/api/history"): lambda: app.history(q.get("currency", ["USD"])[0],
                                                            int(q.get("days", ["365"])[0])),
                ("GET", "/api/recommend"): lambda: app.recommend(q.get("policy", ["moderate"])[0]),
                ("POST", "/api/compare"): lambda: app.compare(self._body()),
                ("POST", "/api/exposures"): lambda: app.add_exposure(self._body()),
                ("POST", "/api/hedges"): lambda: app.add_hedge(self._body()),
                ("POST", "/api/alerts"): lambda: app.add_alert(self._body()),
                ("POST", "/api/alerts/check"): lambda: (self._body(), app.check_alerts())[1],
                ("POST", "/api/settings"): lambda: app.update_settings(self._body()),
                ("POST", "/api/slack/report"): lambda: (self._body(), app.slack_report())[1],
                ("POST", "/api/chat"): lambda: app.chat(self._body().get("message", "")),
                ("POST", "/api/chat/reset"): lambda: (self._body(), app.chat_reset())[1],
            }
            fn = routes.get((method, path))
            if fn is None:
                extra = getattr(app, "extra_route", None)
                if extra is not None:
                    return extra(method, path, q, self._body)
                raise ApiError(404, "없는 경로입니다.")
            return fn()

        def _static(self, path: str) -> None:
            if path in ("/", "/index.html"):
                return self._send(200, (STATIC_DIR / "index.html").read_bytes(), "text/html; charset=utf-8")
            self._json(404, {"error": "not found"})

        def do_GET(self):
            self._dispatch("GET")

        def do_HEAD(self):
            self._dispatch("HEAD")

        def do_POST(self):
            self._dispatch("POST")

        def do_DELETE(self):
            self._dispatch("DELETE")

    return Handler


def serve(data_dir: str, host: str = "127.0.0.1", port: int = 8765) -> int:
    token = os.environ.get("FXAGENT_WEB_TOKEN") or None
    if host not in LOOPBACK_HOSTS and not token:
        print("외부 주소로 열려면 FXAGENT_WEB_TOKEN 환경변수를 설정하세요.", file=sys.stderr)
        return 1
    app = Dashboard(data_dir)
    httpd = ThreadingHTTPServer((host, port), make_handler(app, token))
    shown = "localhost" if host in LOOPBACK_HOSTS else host
    url = f"http://{shown}:{httpd.server_port}/" + ("?token=<FXAGENT_WEB_TOKEN>" if token else "")
    print(f"대시보드: {url}  (종료: Ctrl+C)")
    if not app.agent_available():
        print("참고: ANTHROPIC_API_KEY 가 없어 AI 대화 패널은 비활성화됩니다.")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print()
    finally:
        httpd.server_close()
    return 0
