"""사무실: AI 직원들의 업무 흐름과 대표 승인 처리.

자문 리포트 흐름 (프로 요금제 고객사)
  애널리스트 분석 메모 → 리포트 작성자 초안 → 규칙 점검 + 컴플라이언스 검토자
  → (수정 요청이면 작성자가 고쳐서 다시 검토, 최대 2회) → 대표 승인함
  → 대표 승인 시 고객 포털에 게시 + 고객 Slack 통보 / 반려 + 피드백 시 작성자가 다시 씀

ANTHROPIC_API_KEY 가 없으면 '정형 모드'로 동작한다: 계산 결과 표로 만든 리포트가
규칙 점검만 거쳐 승인함에 올라간다. (AI 직원 없이도 회사가 굴러가도록)
"""

from __future__ import annotations

import json
import os
import threading
import traceback
from datetime import datetime

from ..notify import SlackError, SlackNotifier
from ..rates import RateProvider
from ..service import FXService
from . import compliance
from .staff import ROLES, Staff, WorkResult, support_tools
from .store import INBOX_KINDS, CompanyStore, now, now_iso

MAX_REVISIONS = 2


def _j(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, default=str)


def _compact_summary(summary: dict) -> dict:
    """프롬프트에 넣을 핵심 수치만 추린다."""
    exp = summary.get("exposure", {})
    out = {"exposure_by_currency": {c: {k: d.get(k) for k in ("net_after_hedge", "net_after_hedge_krw", "hedge_ratio", "spot")}
                                    for c, d in (exp.get("by_currency") or {}).items()},
           "rate_sources": exp.get("rate_sources")}
    v = summary.get("var") or {}
    out["var"] = {k: v.get(k) for k in ("confidence", "horizon_days", "historical_var_krw", "loss_limit_krw", "var_to_limit_pct")}
    out["stress_worst3"] = (summary.get("stress") or [])[:3]
    rec = summary.get("recommend") or {}
    out["hedge_actions"] = [a for a in rec.get("actions", []) if a.get("status") != "목표 충족"][:8]
    return out


class Office:
    def __init__(self, store: CompanyStore, staff: Staff | None = None, provider: RateProvider | None = None,
                 ai: bool | None = None):
        self.store = store
        self.provider = provider or RateProvider(spot_ttl=300)
        self.staff = staff or Staff()
        if ai is None:
            ai = staff is not None or bool(os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN"))
        self.ai = ai
        self._threads: list[threading.Thread] = []

    # ---------- 공통 ----------
    def svc(self, client_id: str) -> FXService:
        self.store.client(client_id)  # 존재 확인
        return FXService(self.store.client_dir(client_id), provider=self.provider)

    def _work(self, role: str, svc, task: str, task_id: str | None, client_id: str | None,
              extra_tools: list | None = None) -> WorkResult:
        title = ROLES[role]["title"]
        if task_id:
            self.store.update_task(task_id, step=f"{title} 작업 시작")
        res = self.staff.run(role, svc, task, extra_tools=extra_tools)
        self.store.log(role, "work", f"{title}: {(res.submission or {}).get('headline') or (res.submission or {}).get('title') or (res.submission or {}).get('verdict') or res.text[:60]}",
                       client_id=client_id, usage=res.usage, task_id=task_id)
        if task_id:
            self.store.update_task(task_id, step=f"{title} 완료 (도구 {len(res.tools_used)}회)")
        return res

    def _slack_for(self, client: dict) -> SlackNotifier | None:
        env = client.get("slack_webhook_env")
        url = os.environ.get(env) if env else None
        return SlackNotifier(webhook_url=url, mention="") if url else None

    def _owner_slack(self) -> SlackNotifier | None:
        s = SlackNotifier()
        return s if s.enabled else None

    # ---------- 업무 큐 ----------
    def queue(self, kind: str, client_id: str | None = None, **params) -> dict:
        titles = {"report": "자문 리포트 작성", "redraft": "자문 리포트 재작성", "briefing": "일일 브리핑",
                  "alert_sweep": "환율 알림·한도 점검", "weekly_reports": "주간 리포트 일괄 작성"}
        name = self.store.client(client_id)["name"] if client_id else ""
        return self.store.create_task(kind, f"{titles.get(kind, kind)}{' · ' + name if name else ''}",
                                      client_id=client_id, params=params,
                                      assignee={"report": "analyst", "redraft": "writer", "briefing": "chief"}.get(kind, "system"))

    def run_task(self, task_id: str) -> dict:
        t = self.store.update_task(task_id, status="running", started_at=now_iso())
        try:
            fn = {"report": self._run_report, "redraft": self._run_redraft, "briefing": self._run_briefing,
                  "alert_sweep": self._run_alert_sweep, "weekly_reports": self._run_weekly}[t["kind"]]
            result = fn(t)
            return self.store.update_task(task_id, status="done", result=result, finished_at=now_iso())
        except Exception as e:  # noqa: BLE001 - 업무 실패는 기록하고 계속
            self.store.log("system", "task_failed", f"업무 실패: {t['title']} — {e}", client_id=t.get("client_id"),
                           task_id=task_id)
            self.store.update_task(task_id, status="failed", error=f"{type(e).__name__}: {e}",
                                   finished_at=now_iso(), step=traceback.format_exc(limit=3)[-600:])
            raise

    def run_async(self, task_id: str) -> threading.Thread:
        def target():
            try:
                self.run_task(task_id)
            except Exception:  # noqa: BLE001 - 이미 기록됨
                pass
        th = threading.Thread(target=target, daemon=True, name=f"task-{task_id}")
        th.start()
        self._threads = [x for x in self._threads if x.is_alive()] + [th]
        return th

    def wait(self, timeout: float = 30) -> None:
        for th in list(self._threads):
            th.join(timeout)

    # ---------- 자문 리포트 ----------
    def prepare_report(self, client_id: str, reason: str = "정기 리포트") -> dict:
        t = self.queue("report", client_id, reason=reason)
        return self.run_task(t["id"])

    def _run_report(self, t: dict) -> dict:
        cid, reason = t["client_id"], t["params"].get("reason", "정기 리포트")
        client = self.store.client(cid)
        svc = self.svc(cid)
        summary = svc.report_summary()
        if "by_currency" not in summary["exposure"]:
            raise ValueError(f"{client['name']}: 등록된 포지션이 없어 리포트를 쓸 수 없습니다.")
        today = now().date().isoformat()
        if not self.ai:
            return self._template_report(t, client, svc, summary, reason)

        ctx = f"고객사: {client['name']} (ID {cid})\n작성 사유: {reason}\n오늘: {today}"
        analysis = self._work("analyst", svc, f"{ctx}\n\n이 고객사의 환리스크를 분석해 메모를 제출하세요.", t["id"], cid)
        memo = analysis.submission or {"headline": "", "memo": analysis.text, "priority": "normal"}

        writer_task = (f"{ctx}\n\n## 애널리스트 메모\n헤드라인: {memo['headline']}\n\n{memo['memo']}\n\n"
                       f"## 핵심 수치 (계산 엔진)\n{_j(_compact_summary(summary))}\n\n"
                       "위 내용으로 고객사에 보낼 자문 리포트를 작성해 제출하세요.")
        return self._draft_review_loop(t, client, svc, summary, writer_task, memo, prepared=["analyst"])

    def _draft_review_loop(self, t: dict, client: dict, svc, summary: dict, writer_task: str, memo: dict,
                           prepared: list[str], extra_meta: dict | None = None) -> dict:
        cid = client["id"]
        draft = self._work("writer", svc, writer_task, t["id"], cid)
        if not draft.submission:
            raise RuntimeError("리포트 작성자가 리포트를 제출하지 않았습니다.")
        report = draft.submission
        review: dict = {}
        checks: list = []
        for rnd in range(MAX_REVISIONS + 1):
            checks = compliance.check_report(report["body"], summary)
            rv = self._work("reviewer", svc,
                            f"고객사: {client['name']}\n\n## 리포트 초안: {report['title']}\n\n{report['body']}\n\n"
                            f"## 자동 규칙 점검 결과\n{_j(checks) if checks else '지적 없음'}\n\n"
                            "초안을 검토하고 판정을 제출하세요.", t["id"], cid)
            review = rv.submission or {"verdict": "revise", "summary": rv.text[:300], "issues": ["판정 미제출"]}
            if review["verdict"] == "approve" and not compliance.has_errors(checks):
                break
            if rnd == MAX_REVISIONS:
                break
            issues = review.get("issues", []) + [c["text"] for c in checks if c["level"] == "error"]
            self.store.update_task(t["id"], step=f"검토 결과 수정 요청 ({len(issues)}건) → 재작성 {rnd + 1}회차")
            fix = self._work("writer", svc,
                             f"검토자가 수정을 요청했습니다. 지적 사항을 모두 반영해 리포트 전체를 다시 제출하세요.\n\n"
                             f"## 현재 초안: {report['title']}\n\n{report['body']}\n\n## 지적 사항\n- " + "\n- ".join(issues),
                             t["id"], cid)
            if fix.submission:
                report = fix.submission

        blocked = compliance.has_errors(checks) or review.get("verdict") != "approve"
        priority = "high" if blocked else memo.get("priority", "normal")
        item = self.store.add_inbox(
            "report", report["title"], report["body"], cid, priority=priority, task_id=t["id"],
            prepared_by=prepared + ["writer", "reviewer"],
            meta={"mode": "ai", "reason": t["params"].get("reason"), "headline": memo.get("headline", ""),
                  "analyst_memo": memo.get("memo", ""), "review": review, "checks": checks,
                  "needs_attention": blocked, **(extra_meta or {})})
        self.store.log("system", "inbox", f"승인 요청: {client['name']} · {report['title']}"
                       + (" (검토 미통과 — 주의)" if blocked else ""), client_id=cid, inbox_id=item["id"])
        return {"inbox_id": item["id"], "needs_attention": blocked}

    def _template_report(self, t, client, svc, summary, reason) -> dict:
        body = svc.build_report(summary)
        body = body.split("\n", 2)[2] if body.startswith("# ") else body  # 제목 줄은 title 로
        checks = compliance.check_report(body, summary)
        title = f"{client['name']} 외환 리스크 리포트 ({now().date().isoformat()})"
        item = self.store.add_inbox("report", title, body, client["id"], priority="normal", task_id=t["id"],
                                    prepared_by=["system"],
                                    meta={"mode": "template", "reason": reason, "checks": checks,
                                          "review": {"verdict": "n/a", "summary": "정형 모드: AI 검토 없이 계산 결과 표로 작성"},
                                          "needs_attention": compliance.has_errors(checks)})
        self.store.update_task(t["id"], step="정형 리포트 작성 (AI 직원 비활성)")
        return {"inbox_id": item["id"], "needs_attention": compliance.has_errors(checks)}

    def _run_redraft(self, t: dict) -> dict:
        prev = self.store.inbox_item(t["params"]["from_item"])
        cid = prev["client_id"]
        client, svc = self.store.client(cid), self.svc(cid)
        summary = svc.report_summary()
        feedback = t["params"]["feedback"]
        if not self.ai:
            raise RuntimeError("AI 직원이 비활성(ANTHROPIC_API_KEY 없음)이라 재작성할 수 없습니다. 직접 수정 후 승인하세요.")
        task = (f"고객사: {client['name']}\n대표가 아래 피드백과 함께 리포트를 반려했습니다. 피드백을 모두 반영해 다시 써서 제출하세요.\n\n"
                f"## 대표 피드백\n{feedback}\n\n## 이전 초안: {prev['title']}\n\n{prev['body']}\n\n"
                f"## 핵심 수치 (계산 엔진)\n{_j(_compact_summary(summary))}")
        memo = {"headline": prev["meta"].get("headline", ""), "memo": prev["meta"].get("analyst_memo", ""),
                "priority": prev.get("priority", "normal")}
        return self._draft_review_loop(t, client, svc, summary, task, memo, prepared=[],
                                       extra_meta={"revision_of": prev["id"], "owner_feedback": feedback})

    # ---------- 대표 결정 ----------
    def approve(self, item_id: str, body: str | None = None, note: str = "") -> dict:
        item = self.store.inbox_item(item_id)
        if item["status"] != "pending":
            raise ValueError(f"이미 처리된 항목입니다 ({item['status']}).")
        kind = item["kind"]
        meta: dict = {}
        if kind == "report":
            final = compliance.with_disclaimer(body if body is not None else item["body"])
            client = self.store.client(item["client_id"])
            if compliance.has_errors([c for c in compliance.check_report(final) if c["rule"] != "sample_disclosure"]) \
                    and not note.startswith("!"):
                raise ValueError("규칙 점검 오류가 남아 있습니다. 본문을 고치거나, 그대로 보내려면 메모를 '!' 로 시작하세요.")
            rec = self.store.save_delivered_report(client["id"], item["title"], final, item_id)
            meta["delivered"] = rec
            slack = self._slack_for(client)
            if slack:
                try:
                    slack.message(f"*{item['title']}* 자문 리포트가 포털에 게시되었습니다.\n"
                                  + (item["meta"].get("headline") or ""))
                    meta["slack"] = "sent"
                except SlackError as e:
                    meta["slack"] = f"실패: {e}"
            body = final
            text = f"리포트 발송: {client['name']} · {item['title']}"
        elif kind == "escalation":
            reply = (body or "").strip()
            if not reply:
                raise ValueError("고객에게 보낼 답변을 입력하세요.")
            q = item["meta"].get("question", "")
            meta["message"] = self.store.add_client_message(item["client_id"], q, reply, by="대표")
            client = self.store.client(item["client_id"])
            slack = self._slack_for(client)
            if slack:
                try:
                    slack.message(f"문의하신 내용에 대표 답변이 등록되었습니다: “{q[:80]}”")
                except SlackError:
                    pass
            body = None
            text = f"문의 답변: {client['name']}"
        else:  # briefing
            body = None
            text = "브리핑 확인"
        decided = self.store.decide(item_id, "approved", note=note.lstrip("!").strip(), body=body, meta=meta)
        self.store.log("owner", "approved", text, client_id=item.get("client_id"), inbox_id=item_id)
        return decided

    def reject(self, item_id: str, feedback: str = "", redraft: bool = True) -> dict:
        item = self.store.inbox_item(item_id)
        if item["status"] != "pending":
            raise ValueError(f"이미 처리된 항목입니다 ({item['status']}).")
        decided = self.store.decide(item_id, "rejected", note=feedback)
        self.store.log("owner", "rejected", f"반려: {item['title']}" + (f" — {feedback}" if feedback else ""),
                       client_id=item.get("client_id"), inbox_id=item_id)
        out = {"item": decided, "redraft_task": None}
        if item["kind"] == "report" and feedback.strip() and redraft and self.ai:
            out["redraft_task"] = self.queue("redraft", item["client_id"], from_item=item_id, feedback=feedback.strip())
        return out

    # ---------- 고객지원 ----------
    def make_support_agent(self, client_id: str, svc: FXService | None = None):
        """고객 포털 대화창에 붙는 고객지원 매니저. FXAgent 와 같은 인터페이스(ask/reset/messages/svc)."""
        from ..agent import FXAgent
        from .staff import role_tools

        store, client = self.store, self.store.client(client_id)
        svc = svc or self.svc(client_id)
        last_q = {"text": ""}

        def escalate(d: dict) -> dict:
            item = store.add_inbox(
                "escalation", f"[문의] {client['name']}: {d['question'][:40]}", d["summary"], client_id,
                priority={"urgent": "urgent", "high": "high"}.get(d["urgency"], "normal"), prepared_by=["support"],
                meta={"question": d["question"], "original": last_q["text"]})
            store.log("support", "escalated", f"대표에게 문의 이관: {client['name']}", client_id=client_id,
                      inbox_id=item["id"])
            return item

        spec = ROLES["support"]
        office = self

        class SupportAgent(FXAgent):
            def ask(self, text: str) -> str:
                last_q["text"] = text
                before = dict(self.usage)
                try:
                    return super().ask(f"[고객사: {client['name']}]\n{text}")
                finally:
                    delta = {k: self.usage[k] - before.get(k, 0) for k in self.usage}
                    store.log("support", "chat", f"고객 문의 응대: {client['name']}", client_id=client_id, usage=delta)

        agent = SupportAgent(svc, client=office.staff.client, verbose=False, system_prompt=spec["prompt"],
                             tools=role_tools("support", svc, support_tools(escalate)), effort=spec["effort"])
        return agent

    # ---------- 정기 업무 ----------
    def _run_alert_sweep(self, t: dict) -> dict:
        out = {"fired": 0, "limit": [], "reports_queued": []}
        auto = self.store.company.get("auto_slack_alerts", True)
        for c in self.store.clients():
            svc = self.svc(c["id"])
            fired = svc.check_alerts()
            if fired:
                out["fired"] += len(fired)
                slack = self._slack_for(c) if auto else None
                sent = False
                if slack:
                    try:
                        slack.alerts(c["name"], fired)
                        sent = True
                    except SlackError:
                        svc.reactivate_alerts([a["id"] for a in fired])
                self.store.log("system", "alert", f"환율 알림 {len(fired)}건 발동: {c['name']}"
                               + (" (고객 Slack 통보)" if sent else ""), client_id=c["id"])
            breach = svc.limit_breach() if svc.portfolio.exposures else None
            if breach:
                out["limit"].append(c["id"])
                self.store.log("system", "limit", f"손실한도 경고: {c['name']} VaR 한도 대비 {breach['var_to_limit_pct']}%",
                               client_id=c["id"])
                if self.store.is_advisory(c) and not self._has_open_report(c["id"]):
                    nt = self.queue("report", c["id"], reason=f"손실한도 경고 (VaR 한도 대비 {breach['var_to_limit_pct']}%)")
                    out["reports_queued"].append(nt["id"])
        for tid in out["reports_queued"]:
            try:
                self.run_task(tid)
            except Exception:  # noqa: BLE001 - 기록됨, 다음 고객사 진행
                pass
        return out

    def _has_open_report(self, client_id: str) -> bool:
        if any(i["client_id"] == client_id and i["kind"] == "report" for i in self.store.inbox("pending")):
            return True
        return any(t["client_id"] == client_id and t["kind"] in ("report", "redraft")
                   for t in self.store.tasks(200) if t["status"] in ("queued", "running"))

    def _run_weekly(self, t: dict) -> dict:
        done, skipped, failed = [], [], []
        for c in self.store.clients():
            if not self.store.is_advisory(c):
                continue
            if self._has_open_report(c["id"]):
                skipped.append(c["id"])
                continue
            nt = self.queue("report", c["id"], reason="주간 정기 리포트")
            try:
                self.run_task(nt["id"])
                done.append(c["id"])
            except Exception:  # noqa: BLE001
                failed.append(c["id"])
        return {"done": done, "skipped_open": skipped, "failed": failed}

    # ---------- 비서실장 브리핑 ----------
    def overview(self) -> dict:
        """대표 콘솔·브리핑용 회사 현황."""
        co = self.store.company
        month = now().strftime("%Y-%m")
        clients = []
        mrr = 0
        for c in self.store.clients():
            plan = co["plans"].get(c["plan"], {})
            mrr += plan.get("monthly_fee", 0)
            row = {k: c.get(k) for k in ("id", "name", "plan", "contact", "created_at", "slack_webhook_env")}
            row["plan_label"] = plan.get("label", c["plan"])
            row["advisory"] = bool(plan.get("advisory"))
            try:
                svc = self.svc(c["id"])
                if svc.portfolio.exposures:
                    exp = svc.exposure_report()
                    row["net_krw"] = round(sum((d.get("net_after_hedge_krw") or 0) for d in exp["by_currency"].values()))
                    row["gross_krw"] = round(sum(abs(d.get("net_after_hedge_krw") or 0) for d in exp["by_currency"].values()))
                    v = svc.var()
                    row["var_krw"] = v.get("historical_var_krw")
                    row["var_to_limit_pct"] = v.get("var_to_limit_pct")
                    row["sample_data"] = "offline-sample" in _j(exp.get("rate_sources"))
                row["positions"] = len(svc.portfolio.exposures)
                row["alerts_active"] = sum(1 for a in svc.list_alerts() if a["active"])
            except Exception as e:  # noqa: BLE001 - 한 고객사 오류가 콘솔 전체를 막지 않게
                row["error"] = str(e)
            reps = self.store.delivered_reports(c["id"])
            row["last_report"] = reps[0]["delivered_at"] if reps else None
            clients.append(row)
        cost = {"month": month, "total_krw": 0, "by_role": {}}
        runs: dict[str, int] = {}
        for a in self.store.all_activity():
            if not a["at"].startswith(month):
                continue
            if a.get("event") in ("work", "chat"):
                runs[a["actor"]] = runs.get(a["actor"], 0) + 1
            if a.get("cost_krw"):
                cost["total_krw"] += a["cost_krw"]
                cost["by_role"][a["actor"]] = cost["by_role"].get(a["actor"], 0) + a["cost_krw"]
        pending = self.store.inbox("pending")
        tasks = self.store.tasks(100)
        return {
            "company": {"name": co["name"], "owner": co["owner"], "plans": co["plans"]},
            "ai_enabled": self.ai,
            "clients": clients,
            "mrr_krw": mrr,
            "ai_cost": cost,
            "pending": {"total": len(pending), "by_kind": {k: sum(1 for i in pending if i["kind"] == k) for k in INBOX_KINDS}},
            "tasks": {"running": [x for x in tasks if x["status"] in ("queued", "running")],
                      "failed_recent": [x for x in tasks if x["status"] == "failed"][:5]},
            "staff": [{"id": k, "title": v["title"], "summary": v["summary"],
                       "runs_month": runs.get(k, 0), "cost_krw": round(cost["by_role"].get(k, 0))} for k, v in ROLES.items()],
        }

    def _chief_tools(self) -> list:
        from anthropic import beta_tool

        office = self

        @beta_tool
        def get_company_overview() -> str:
            """고객사별 위험 현황(순노출·VaR·한도 대비), 월 구독 매출, 이번 달 AI 비용, 진행 중·실패 업무를 조회합니다."""
            ov = office.overview()
            ov["tasks"]["running"] = [{k: t[k] for k in ("title", "status", "created_at")} for t in ov["tasks"]["running"]]
            ov["tasks"]["failed_recent"] = [{k: t[k] for k in ("title", "error", "created_at")} for t in ov["tasks"]["failed_recent"]]
            return _j(ov)

        @beta_tool
        def list_pending_approvals() -> str:
            """대표 승인함에서 처리 대기 중인 항목(종류, 고객사, 제목, 긴급도, 대기 시간)을 조회합니다."""
            rows = []
            for i in office.store.inbox("pending"):
                age_h = (now() - datetime.fromisoformat(i["created_at"])).total_seconds() / 3600
                rows.append({"kind": INBOX_KINDS[i["kind"]], "client_id": i["client_id"], "title": i["title"],
                             "priority": i["priority"], "waiting_hours": round(age_h, 1),
                             "needs_attention": i["meta"].get("needs_attention", False)})
            return _j(rows)

        @beta_tool
        def get_recent_activity(limit: int = 40) -> str:
            """최근 활동 로그(AI 직원 업무, 알림 발동, 승인·반려)를 조회합니다.

            Args:
                limit: 최대 건수 (기본 40)
            """
            return _j([{k: a.get(k) for k in ("at", "actor", "event", "text", "client_id")}
                       for a in office.store.activity(min(limit, 100))])

        return [get_company_overview, list_pending_approvals, get_recent_activity]

    def daily_briefing(self) -> dict:
        t = self.queue("briefing")
        return self.run_task(t["id"])

    def _run_briefing(self, t: dict) -> dict:
        today = now().date().isoformat()
        if self.ai:
            res = self._work("chief", None, f"오늘은 {today} 입니다. 대표에게 드릴 아침 브리핑을 작성하세요.", t["id"], None,
                             extra_tools=self._chief_tools())
            body = res.text.strip() or self._template_briefing()
            by = ["chief"]
        else:
            body = self._template_briefing()
            by = ["system"]
        item = self.store.add_inbox("briefing", f"{today} 아침 브리핑", body, None, priority="low",
                                    task_id=t["id"], prepared_by=by)
        slack = self._owner_slack()
        if slack:
            try:
                slack.message(f"*{today} 아침 브리핑*\n\n{body[:2500]}")
            except SlackError:
                pass
        return {"inbox_id": item["id"]}

    def _template_briefing(self) -> str:
        ov = self.overview()
        lines = [f"**승인 대기 {ov['pending']['total']}건**"
                 + (" — " + ", ".join(f"{INBOX_KINDS[k]} {n}" for k, n in ov["pending"]["by_kind"].items() if n) if ov["pending"]["total"] else ""), ""]
        watch = [c for c in ov["clients"] if (c.get("var_to_limit_pct") or 0) >= 80]
        lines.append("**주의 고객사**: " + (", ".join(f"{c['name']}(한도 대비 {c['var_to_limit_pct']}%)" for c in watch) or "없음"))
        if ov["tasks"]["failed_recent"]:
            lines.append("**실패한 업무**: " + ", ".join(t["title"] for t in ov["tasks"]["failed_recent"]))
        lines += ["", f"고객사 {len(ov['clients'])}곳 · 월 구독 매출 {ov['mrr_krw']:,}원 · 이번 달 AI 비용 약 {round(ov['ai_cost']['total_krw']):,}원"]
        return "\n".join(lines)
