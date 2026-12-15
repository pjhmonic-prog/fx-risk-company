"""1인 회사 운영 데이터 저장소 (JSON 파일 + 파일 잠금).

company/
  company.json      회사 설정 (상호, 대표, 요금제)
  clients.json      고객사 목록 (포털 토큰은 해시만 저장)
  tasks.json        AI 직원 업무 기록
  inbox.json        대표 승인함
  schedule.json     업무 일정
  activity.jsonl    활동·비용 로그 (한 줄에 하나)
  clients/<id>/     고객사별 FXService 데이터 + reports/ + messages.json

웹 서버, 스케줄러 스레드, cron 으로 돈 CLI 가 동시에 쓸 수 있으므로 모든 읽기-수정-쓰기는
프로세스 간 파일 잠금(fcntl) 안에서 하고, 쓰기는 임시 파일 → os.replace 로 원자적으로 한다.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import secrets
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

try:  # pragma: no cover - 플랫폼 의존
    import fcntl
except ImportError:  # Windows
    fcntl = None

try:
    from zoneinfo import ZoneInfo

    KST = ZoneInfo("Asia/Seoul")
except Exception:  # pragma: no cover - tzdata 없음
    KST = timezone(timedelta(hours=9))

DEFAULT_COMPANY = {
    "name": "FX 리스크랩",
    "owner": "대표",
    "plans": {
        "basic": {"label": "베이직", "monthly_fee": 0, "advisory": False},
        "pro": {"label": "프로 (자문 리포트)", "monthly_fee": 300_000, "advisory": True},
    },
    # 비용 추정용 단가 (USD / 100만 토큰). 실제 청구액은 Anthropic 콘솔에서 확인.
    "ai_price_per_mtok": {"input": 4.0, "output": 20.0, "cache_read": 0.4, "cache_write": 5.0},
    "usd_krw": 1400,
    "auto_slack_alerts": True,  # 고객사가 설정한 환율 알림은 승인 없이 바로 발송 (사실 통보)
}

INBOX_KINDS = {
    "report": "자문 리포트",
    "escalation": "고객 문의",
    "briefing": "일일 브리핑",
}

CLIENT_ID_RE = re.compile(r"[a-z0-9][a-z0-9-]{1,30}")


def now() -> datetime:
    return datetime.now(KST)


def now_iso() -> str:
    return now().isoformat(timespec="seconds")


def new_id() -> str:
    return uuid.uuid4().hex[:10]


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class CompanyStore:
    def __init__(self, root: str | Path = "company"):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / "clients").mkdir(exist_ok=True)
        self._tlock = threading.RLock()
        self._depth = threading.local()

    # ---------- 저수준 ----------
    @contextlib.contextmanager
    def locked(self):
        """스레드 + 프로세스 간 배타 잠금. 같은 스레드에서 다시 들어와도 된다(재진입)."""
        with self._tlock:
            depth = getattr(self._depth, "n", 0)
            if depth:
                self._depth.n = depth + 1
                try:
                    yield
                finally:
                    self._depth.n = depth
                return
            with open(self.root / ".lock", "a+") as fh:
                if fcntl:
                    fcntl.flock(fh, fcntl.LOCK_EX)
                self._depth.n = 1
                try:
                    yield
                finally:
                    self._depth.n = 0
                    if fcntl:
                        fcntl.flock(fh, fcntl.LOCK_UN)

    def _read(self, name: str, default):
        p = self.root / name
        if not p.exists():
            return default
        return json.loads(p.read_text(encoding="utf-8"))

    def _write(self, name: str, data) -> None:
        p = self.root / name
        tmp = p.with_suffix(p.suffix + f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        os.replace(tmp, p)

    # ---------- 회사 ----------
    @property
    def company(self) -> dict:
        cfg = json.loads(json.dumps(DEFAULT_COMPANY))
        cfg.update(self._read("company.json", {}))
        return cfg

    def update_company(self, changes: dict) -> dict:
        unknown = set(changes) - set(DEFAULT_COMPANY)
        if unknown:
            raise ValueError(f"알 수 없는 회사 설정: {sorted(unknown)}")
        with self.locked():
            cur = self._read("company.json", {})
            cur.update(changes)
            self._write("company.json", cur)
        return self.company

    # ---------- 고객사 ----------
    def clients(self, include_inactive: bool = False) -> list[dict]:
        rows = self._read("clients.json", [])
        return [c for c in rows if include_inactive or c.get("active", True)]

    def client(self, client_id: str) -> dict:
        for c in self._read("clients.json", []):
            if c["id"] == client_id:
                return c
        raise KeyError(f"고객사 없음: {client_id}")

    def client_dir(self, client_id: str) -> Path:
        if not CLIENT_ID_RE.fullmatch(client_id):
            raise ValueError("고객사 ID 형식이 올바르지 않습니다.")
        return self.root / "clients" / client_id

    def add_client(self, client_id: str, name: str, plan: str = "basic", contact: str = "",
                   slack_webhook_env: str = "", note: str = "") -> tuple[dict, str]:
        """고객사를 등록하고 (레코드, 포털 토큰)을 반환. 토큰 원문은 이때 한 번만 알 수 있다."""
        client_id = client_id.strip().lower()
        if not CLIENT_ID_RE.fullmatch(client_id):
            raise ValueError("고객사 ID 는 영문 소문자·숫자·하이픈 2~31자입니다. 예: acme-trading")
        if plan not in self.company["plans"]:
            raise ValueError(f"요금제는 {list(self.company['plans'])} 중 하나입니다.")
        if slack_webhook_env and not re.fullmatch(r"[A-Z][A-Z0-9_]{2,63}", slack_webhook_env):
            raise ValueError("slack_webhook_env 는 환경변수 이름입니다. 예: SLACK_WEBHOOK_ACME (웹훅 주소 자체를 넣지 마세요)")
        token = secrets.token_urlsafe(24)
        rec = {
            "id": client_id, "name": name.strip() or client_id, "plan": plan, "contact": contact,
            "slack_webhook_env": slack_webhook_env, "note": note, "active": True,
            "token_hash": hash_token(token), "created_at": now_iso(),
        }
        with self.locked():
            rows = self._read("clients.json", [])
            if any(c["id"] == client_id for c in rows):
                raise ValueError(f"이미 있는 고객사 ID: {client_id}")
            rows.append(rec)
            self._write("clients.json", rows)
        self.client_dir(client_id).mkdir(parents=True, exist_ok=True)
        self.log("system", "client_added", f"고객사 등록: {rec['name']} ({plan})", client_id=client_id)
        return rec, token

    def update_client(self, client_id: str, **changes) -> dict:
        allowed = {"name", "plan", "contact", "slack_webhook_env", "note", "active"}
        unknown = set(changes) - allowed
        if unknown:
            raise ValueError(f"바꿀 수 없는 항목: {sorted(unknown)}")
        if "plan" in changes and changes["plan"] not in self.company["plans"]:
            raise ValueError("알 수 없는 요금제")
        with self.locked():
            rows = self._read("clients.json", [])
            for c in rows:
                if c["id"] == client_id:
                    c.update(changes)
                    self._write("clients.json", rows)
                    return c
        raise KeyError(f"고객사 없음: {client_id}")

    def rotate_token(self, client_id: str) -> str:
        token = secrets.token_urlsafe(24)
        with self.locked():
            rows = self._read("clients.json", [])
            for c in rows:
                if c["id"] == client_id:
                    c["token_hash"] = hash_token(token)
                    self._write("clients.json", rows)
                    return token
        raise KeyError(f"고객사 없음: {client_id}")

    def client_by_token(self, token: str) -> dict | None:
        if not token:
            return None
        h = hash_token(token)
        for c in self.clients():
            if secrets.compare_digest(c.get("token_hash", ""), h):
                return c
        return None

    def is_advisory(self, client: dict) -> bool:
        return bool(self.company["plans"].get(client.get("plan"), {}).get("advisory"))

    # ---------- 고객사에 전달된 리포트 / 메시지 ----------
    def save_delivered_report(self, client_id: str, title: str, body: str, item_id: str) -> dict:
        d = self.client_dir(client_id) / "reports"
        d.mkdir(parents=True, exist_ok=True)
        rid = new_id()
        stamp = now().strftime("%Y%m%d")
        (d / f"{stamp}-{rid}.md").write_text(f"# {title}\n\n{body}\n", encoding="utf-8")
        rec = {"id": rid, "title": title, "file": f"{stamp}-{rid}.md", "delivered_at": now_iso(), "inbox_id": item_id}
        with self.locked():
            idx = self._read(f"clients/{client_id}/reports.json", [])
            idx.append(rec)
            self._write(f"clients/{client_id}/reports.json", idx)
        return rec

    def delivered_reports(self, client_id: str, with_body: bool = False) -> list[dict]:
        idx = self._read(f"clients/{client_id}/reports.json", [])
        out = []
        for r in reversed(idx):
            r = dict(r)
            if with_body:
                p = self.client_dir(client_id) / "reports" / r["file"]
                r["body"] = p.read_text(encoding="utf-8") if p.exists() else ""
            out.append(r)
        return out

    def add_client_message(self, client_id: str, question: str, answer: str, by: str) -> dict:
        rec = {"id": new_id(), "question": question, "answer": answer, "by": by, "at": now_iso()}
        with self.locked():
            rows = self._read(f"clients/{client_id}/messages.json", [])
            rows.append(rec)
            self._write(f"clients/{client_id}/messages.json", rows)
        return rec

    def client_messages(self, client_id: str) -> list[dict]:
        return list(reversed(self._read(f"clients/{client_id}/messages.json", [])))

    # ---------- 업무 (tasks) ----------
    def create_task(self, kind: str, title: str, client_id: str | None = None, assignee: str = "",
                    params: dict | None = None) -> dict:
        t = {"id": new_id(), "kind": kind, "title": title, "client_id": client_id, "assignee": assignee,
             "params": params or {}, "status": "queued", "steps": [], "result": None, "error": None,
             "created_at": now_iso(), "started_at": None, "finished_at": None}
        with self.locked():
            rows = self._read("tasks.json", [])
            rows.append(t)
            self._write("tasks.json", rows[-500:])
        return t

    def update_task(self, task_id: str, step: str | None = None, **changes) -> dict:
        with self.locked():
            rows = self._read("tasks.json", [])
            for t in rows:
                if t["id"] == task_id:
                    if step:
                        t["steps"].append({"at": now_iso(), "text": step})
                    t.update(changes)
                    self._write("tasks.json", rows)
                    return t
        raise KeyError(f"업무 없음: {task_id}")

    def tasks(self, limit: int = 50, status: str | None = None) -> list[dict]:
        rows = self._read("tasks.json", [])
        if status:
            rows = [t for t in rows if t["status"] == status]
        return list(reversed(rows))[:limit]

    def task(self, task_id: str) -> dict:
        for t in self._read("tasks.json", []):
            if t["id"] == task_id:
                return t
        raise KeyError(f"업무 없음: {task_id}")

    def fail_stale_tasks(self, older_than_minutes: int = 60) -> int:
        """프로세스가 죽어 'running' 으로 남은 업무를 실패 처리."""
        cutoff = now() - timedelta(minutes=older_than_minutes)
        n = 0
        with self.locked():
            rows = self._read("tasks.json", [])
            for t in rows:
                if t["status"] in ("running", "queued") and datetime.fromisoformat(t["created_at"]) < cutoff:
                    t.update(status="failed", error="처리 중 중단됨 (서버 재시작 등)", finished_at=now_iso())
                    n += 1
            if n:
                self._write("tasks.json", rows)
        return n

    # ---------- 대표 승인함 ----------
    def add_inbox(self, kind: str, title: str, body: str, client_id: str | None = None, *,
                  priority: str = "normal", meta: dict | None = None, task_id: str | None = None,
                  prepared_by: list[str] | None = None) -> dict:
        if kind not in INBOX_KINDS:
            raise ValueError(f"알 수 없는 승인함 종류: {kind}")
        item = {"id": new_id(), "kind": kind, "title": title, "body": body, "client_id": client_id,
                "priority": priority, "status": "pending", "meta": meta or {}, "task_id": task_id,
                "prepared_by": prepared_by or [], "created_at": now_iso(), "decided_at": None,
                "decision_note": ""}
        with self.locked():
            rows = self._read("inbox.json", [])
            rows.append(item)
            self._write("inbox.json", rows[-1000:])
        return item

    def inbox(self, status: str | None = "pending", limit: int = 100) -> list[dict]:
        rows = self._read("inbox.json", [])
        if status:
            rows = [i for i in rows if i["status"] == status]
        order = {"urgent": 0, "high": 1, "normal": 2, "low": 3}
        rows = list(reversed(rows))
        if status == "pending":
            rows.sort(key=lambda i: order.get(i["priority"], 2))
        return rows[:limit]

    def inbox_item(self, item_id: str) -> dict:
        for i in self._read("inbox.json", []):
            if i["id"] == item_id:
                return i
        raise KeyError(f"승인함 항목 없음: {item_id}")

    def decide(self, item_id: str, status: str, note: str = "", body: str | None = None,
               meta: dict | None = None) -> dict:
        """pending 항목만 결정할 수 있다 (두 번 발송 방지)."""
        with self.locked():
            rows = self._read("inbox.json", [])
            for i in rows:
                if i["id"] == item_id:
                    if i["status"] != "pending":
                        raise ValueError(f"이미 처리된 항목입니다 ({i['status']}).")
                    i.update(status=status, decision_note=note, decided_at=now_iso())
                    if body is not None:
                        i["body"] = body
                    if meta:
                        i["meta"].update(meta)
                    self._write("inbox.json", rows)
                    return i
        raise KeyError(f"승인함 항목 없음: {item_id}")

    # ---------- 활동·비용 로그 ----------
    def log(self, actor: str, event: str, text: str, client_id: str | None = None,
            usage: dict | None = None, **extra) -> dict:
        rec = {"at": now_iso(), "actor": actor, "event": event, "text": text, "client_id": client_id}
        if usage:
            rec["usage"] = usage
            rec["cost_krw"] = round(self.estimate_cost_krw(usage))
        rec.update(extra)
        with self.locked():
            with open(self.root / "activity.jsonl", "a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
        return rec

    def activity(self, limit: int = 100) -> list[dict]:
        p = self.root / "activity.jsonl"
        if not p.exists():
            return []
        lines = p.read_text(encoding="utf-8").splitlines()
        return [json.loads(x) for x in reversed(lines[-limit:]) if x.strip()]

    def all_activity(self):
        p = self.root / "activity.jsonl"
        if not p.exists():
            return
        with open(p, encoding="utf-8") as fh:
            for line in fh:
                if line.strip():
                    yield json.loads(line)

    def estimate_cost_krw(self, usage: dict) -> float:
        pr = self.company["ai_price_per_mtok"]
        usd = (usage.get("input_tokens", 0) * pr["input"] + usage.get("output_tokens", 0) * pr["output"]
               + usage.get("cache_read_input_tokens", 0) * pr["cache_read"]
               + usage.get("cache_creation_input_tokens", 0) * pr["cache_write"]) / 1e6
        return usd * self.company["usd_krw"]

    # ---------- 업무 일정 ----------
    def schedule(self) -> list[dict]:
        return self._read("schedule.json", [])

    def save_schedule(self, jobs: list[dict]) -> None:
        with self.locked():
            self._write("schedule.json", jobs)

    def update_job(self, job_id: str, **changes) -> dict:
        with self.locked():
            jobs = self._read("schedule.json", [])
            for j in jobs:
                if j["id"] == job_id:
                    j.update(changes)
                    self._write("schedule.json", jobs)
                    return j
        raise KeyError(f"일정 없음: {job_id}")
