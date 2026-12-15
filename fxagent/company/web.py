"""회사 웹 서버: 대표 콘솔(/admin) + 고객사 포털(/).

  fxcompany web [--host 127.0.0.1] [--port 8800] [--scheduler]

접근 제어 (모두 토큰 방식, X-FX-Token 헤더)
- 대표 토큰: FXCOMPANY_OWNER_TOKEN 환경변수. 없으면 처음 실행할 때 만들어 <root>/.owner_token 에 저장(권한 600).
  /admin/api/* 는 대표 토큰만 통과한다.
- 고객사 토큰: `fxcompany client add` 때 발급. 그 고객사의 대시보드 API(/api/*)만 쓸 수 있다.
  다른 고객사 데이터에는 접근할 수 없다 (토큰 → 고객사 → 데이터 폴더 고정).
- 고객 포털의 'AI에게 묻기'는 고객지원 매니저(조회 전용 도구 + 대표 이관)가 답한다.
- 외부에 공개할 때는 반드시 HTTPS 리버스 프록시 뒤에 두세요. 토큰이 평문으로 오갑니다.
"""

from __future__ import annotations

import hmac
import os
import re
import secrets
import sys
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from ..notify import SlackError
from ..rates import RateProvider
from ..web import LOOPBACK_HOSTS, ApiError, Dashboard, make_handler
from . import scheduler
from .office import Office
from .store import INBOX_KINDS, CompanyStore

STATIC_DIR = Path(__file__).parent / "static"
ID = r"[0-9a-f]{6,32}"
CID = r"[a-z0-9][a-z0-9-]{1,30}"


class ClientPortal(Dashboard):
    """고객사 한 곳의 대시보드. 기존 대시보드 API 에 포털 정보(리포트·답변)를 더한다."""

    def __init__(self, office: Office, client_id: str):
        self.office = office
        self.client_id = client_id
        super().__init__(str(office.store.client_dir(client_id)), provider=office.provider,
                         agent_factory=lambda svc: office.make_support_agent(client_id, svc))

    @property
    def client(self) -> dict:
        return self.office.store.client(self.client_id)

    def agent_available(self) -> bool:
        return self.office.ai

    def dashboard(self) -> dict:
        d = super().dashboard()
        store, c = self.office.store, self.client
        plan = store.company["plans"].get(c["plan"], {})
        d["slack_available"] = self.office._slack_for(c) is not None
        d["portal"] = {
            "provider": store.company["name"],
            "client": c["name"],
            "plan": plan.get("label", c["plan"]),
            "advisory": bool(plan.get("advisory")),
            "reports": store.delivered_reports(self.client_id),
            "messages": store.client_messages(self.client_id)[:20],
        }
        return d

    def slack_report(self) -> dict:
        slack = self.office._slack_for(self.client)
        if not slack:
            raise ApiError(400, "Slack 연동이 설정되지 않았습니다. 담당자에게 문의하세요.")
        with self.lock:
            self.svc.reload()
            summary = self.svc.report_summary()
        try:
            slack.report(self.client["name"], summary)
        except SlackError as e:
            raise ApiError(502, str(e)) from e
        return {"sent": True}

    def extra_route(self, method: str, path: str, q: dict, body):
        m = re.fullmatch(rf"/api/reports/({ID})", path)
        if method == "GET" and m:
            for r in self.office.store.delivered_reports(self.client_id, with_body=True):
                if r["id"] == m[1]:
                    return r
            raise ApiError(404, "리포트가 없습니다.")
        raise ApiError(404, "없는 경로입니다.")


class AdminApi:
    """대표 콘솔 API. 모든 메서드는 대표 토큰 확인 후에만 호출된다."""

    def __init__(self, office: Office, portals: dict):
        self.office = office
        self.store = office.store
        self.portals = portals

    def overview(self) -> dict:
        ov = self.office.overview()
        ov["inbox"] = [self._item_brief(i) for i in self.store.inbox("pending")]
        ov["recent_decisions"] = [self._item_brief(i) for i in self.store.inbox(None, 40) if i["status"] != "pending"][:15]
        ov["schedule"] = scheduler.schedule_view(self.store)
        ov["tasks_recent"] = [self._task_brief(t) for t in self.store.tasks(20)]
        ov["activity"] = self.store.activity(40)
        ov["inbox_kinds"] = INBOX_KINDS
        return ov

    def _client_name(self, cid):
        if not cid:
            return ""
        try:
            return self.store.client(cid)["name"]
        except KeyError:
            return cid

    def _item_brief(self, i: dict) -> dict:
        return {k: i[k] for k in ("id", "kind", "title", "client_id", "priority", "status", "created_at", "decided_at",
                                  "prepared_by")} | {
            "client_name": self._client_name(i["client_id"]), "needs_attention": i["meta"].get("needs_attention", False),
            "mode": i["meta"].get("mode")}

    def _task_brief(self, t: dict) -> dict:
        return {k: t.get(k) for k in ("id", "kind", "title", "status", "client_id", "created_at", "finished_at", "error")} | {
            "last_step": t["steps"][-1]["text"] if t.get("steps") else ""}

    def item(self, item_id: str) -> dict:
        i = self.store.inbox_item(item_id)
        return {**i, "client_name": self._client_name(i["client_id"])}

    def approve(self, item_id: str, body: dict) -> dict:
        return self.office.approve(item_id, body=body.get("body"), note=body.get("note", ""))

    def reject(self, item_id: str, body: dict) -> dict:
        out = self.office.reject(item_id, feedback=body.get("feedback", ""), redraft=bool(body.get("redraft", True)))
        if out["redraft_task"]:
            self.office.run_async(out["redraft_task"]["id"])
        return out

    def add_client(self, body: dict) -> dict:
        rec, token = self.store.add_client(body["id"], body.get("name", ""), plan=body.get("plan", "basic"),
                                           contact=body.get("contact", ""),
                                           slack_webhook_env=body.get("slack_webhook_env", ""))
        from ..service import FXService

        d = self.store.client_dir(rec["id"])
        if body.get("demo"):
            from ..cli import main as fx_main

            fx_main(["--data-dir", str(d), "demo"])
        FXService(d).update_config({"company": rec["name"]})
        return {"client": {k: v for k, v in rec.items() if k != "token_hash"}, "token": token}

    def update_client(self, cid: str, body: dict) -> dict:
        allowed = {k: body[k] for k in ("name", "plan", "contact", "slack_webhook_env", "active") if k in body}
        rec = self.store.update_client(cid, **allowed)
        if allowed.get("active") is False:
            self.portals.pop(cid, None)
        return {k: v for k, v in rec.items() if k != "token_hash"}

    def rotate(self, cid: str) -> dict:
        token = self.store.rotate_token(cid)
        self.portals.pop(cid, None)
        return {"token": token}

    def order_report(self, cid: str, body: dict) -> dict:
        client = self.store.client(cid)
        if not body.get("force") and self.office._has_open_report(cid):
            raise ApiError(409, f"{client['name']}: 이미 작성 중이거나 승인 대기 중인 리포트가 있습니다.")
        t = self.office.queue("report", cid, reason=body.get("reason") or "대표 지시")
        self.office.run_async(t["id"])
        return t

    def task(self, task_id: str) -> dict:
        return self.store.task(task_id)

    def update_job(self, job_id: str, body: dict) -> dict:
        scheduler.ensure_schedule(self.store)
        changes = {}
        if "enabled" in body:
            changes["enabled"] = bool(body["enabled"])
        if "spec" in body:
            changes["spec"] = scheduler.validate_spec(body["spec"])
        return self.store.update_job(job_id, **changes)

    def run_job(self, job_id: str) -> dict:
        return scheduler.run_now(self.office, job_id, background=True)

    def update_company(self, body: dict) -> dict:
        allowed = {k: body[k] for k in ("name", "owner", "auto_slack_alerts", "usd_krw") if k in body}
        return self.store.update_company(allowed)

    def route(self, method: str, path: str, q: dict, body):
        p = path[len("/admin/api"):]
        if method == "GET" and p == "/overview":
            return self.overview()
        if method == "POST" and p == "/company":
            return self.update_company(body())
        if method == "POST" and p == "/clients":
            return self.add_client(body())
        if m := re.fullmatch(rf"/inbox/({ID})", p):
            if method == "GET":
                return self.item(m[1])
        if method == "POST":
            if m := re.fullmatch(rf"/inbox/({ID})/(approve|reject)", p):
                return self.approve(m[1], body()) if m[2] == "approve" else self.reject(m[1], body())
            if m := re.fullmatch(rf"/clients/({CID})", p):
                return self.update_client(m[1], body())
            if m := re.fullmatch(rf"/clients/({CID})/(token|report)", p):
                return self.rotate(m[1]) if m[2] == "token" else self.order_report(m[1], body())
            if m := re.fullmatch(r"/schedule/([a-z_]{2,40})", p):
                return self.update_job(m[1], body())
            if m := re.fullmatch(r"/schedule/([a-z_]{2,40})/run", p):
                body()
                return self.run_job(m[1])
            if p == "/briefing":
                body()
                t = self.office.queue("briefing")
                self.office.run_async(t["id"])
                return t
        if method == "GET" and (m := re.fullmatch(rf"/tasks/({ID})", p)):
            return self.task(m[1])
        raise ApiError(404, "없는 경로입니다.")


def owner_token(root: str | Path) -> str:
    tok = os.environ.get("FXCOMPANY_OWNER_TOKEN")
    if tok:
        return tok
    p = Path(root) / ".owner_token"
    if p.exists():
        return p.read_text(encoding="utf-8").strip()
    tok = secrets.token_urlsafe(24)
    p.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(tok)
    return tok


def make_company_handler(office: Office, owner_tok: str):
    portals: dict[str, ClientPortal] = {}
    plock = threading.Lock()
    admin = AdminApi(office, portals)

    def resolve(handler):
        c = office.store.client_by_token(handler.headers.get("X-FX-Token", ""))
        if c is None:
            return None
        with plock:
            if c["id"] not in portals:
                portals[c["id"]] = ClientPortal(office, c["id"])
            return portals[c["id"]]

    Base = make_handler(None, None, resolve=resolve)

    class Handler(Base):
        server_version = "fxcompany"

        def _dispatch(self, method: str) -> None:
            url = urlparse(self.path)
            if not url.path.startswith("/admin"):
                return super()._dispatch(method)
            if method in ("GET", "HEAD") and url.path in ("/admin", "/admin/"):
                return self._send(200, (STATIC_DIR / "admin.html").read_bytes(), "text/html; charset=utf-8")
            if not url.path.startswith("/admin/api/"):
                return self._json(404, {"error": "not found"})
            if not hmac.compare_digest(self.headers.get("X-FX-Token", ""), owner_tok):
                return self._json(403, {"error": "대표 토큰이 필요합니다."})
            try:
                result = admin.route(method, url.path, parse_qs(url.query), self._body)
            except ApiError as e:
                return self._json(e.status, {"error": str(e)})
            except KeyError as e:
                return self._json(404 if "없음" in str(e) else 400, {"error": str(e).strip("'\"")})
            except (TypeError, ValueError) as e:
                return self._json(400, {"error": str(e)})
            except Exception as e:  # noqa: BLE001
                print(f"[admin] 처리 중 오류: {e!r}", file=sys.stderr)
                return self._json(500, {"error": "서버 내부 오류가 발생했습니다."})
            self._json(200, result)

    Handler.portals = portals
    return Handler


def serve(root: str, host: str = "127.0.0.1", port: int = 8800, with_scheduler: bool = False) -> int:
    store = CompanyStore(root)
    office = Office(store, provider=RateProvider(spot_ttl=300))
    store.fail_stale_tasks(older_than_minutes=30)
    scheduler.ensure_schedule(store)
    tok = owner_token(root)
    httpd = ThreadingHTTPServer((host, port), make_company_handler(office, tok))
    shown = "localhost" if host in LOOPBACK_HOSTS else host
    base = f"http://{shown}:{httpd.server_port}"
    print(f"대표 콘솔: {base}/admin?token={tok}")
    print(f"고객 포털: {base}/?token=<고객사 토큰>")
    if host not in LOOPBACK_HOSTS:
        print("주의: 외부 주소로 열었습니다. HTTPS 리버스 프록시 뒤에서만 운영하세요.")
    if not office.ai:
        print("참고: ANTHROPIC_API_KEY 가 없어 AI 직원 없이 정형 모드로 동작합니다.")
    stop = threading.Event()
    if with_scheduler:
        threading.Thread(target=scheduler.loop, args=(office, 60, stop), daemon=True, name="scheduler").start()
        print("업무 일정 스케줄러: 켜짐 (1분 간격)")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print()
    finally:
        stop.set()
        httpd.server_close()
    return 0
