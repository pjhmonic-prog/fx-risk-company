"""1인 외환 리스크 자문사 운영 CLI.

  fxcompany setup --name 상호 --owner 이름  회사 설정
  fxcompany status                         회사 현황 (고객사, 승인 대기, 매출, AI 비용)
  fxcompany client add ID 이름 [--plan pro] [--csv 파일 | --demo] [--slack-env 환경변수명]
  fxcompany client list | token ID | set ID --plan basic
  fxcompany report ID [--reason 사유]      AI 직원에게 자문 리포트 작성 지시 → 승인함
  fxcompany inbox [--all]                  대표 승인함
  fxcompany show 항목ID                    항목 내용 (리포트 본문, 검토 의견, 점검 결과)
  fxcompany approve 항목ID [--edit 파일] [--note 메모]
  fxcompany reject 항목ID --feedback "..."  반려 (피드백이 있으면 작성자가 다시 씀)
  fxcompany reply 항목ID "답변"            고객 문의에 대표 답변
  fxcompany briefing | sweep               아침 브리핑 / 환율 알림·한도 점검 지금 실행
  fxcompany schedule [enable|disable|set|run] ...
  fxcompany run-due                        예정 시각이 지난 일정 실행 (cron 용)
  fxcompany scheduler                      상주 스케줄러 (1분 간격)
  fxcompany web [--port 8800] [--scheduler] 대표 콘솔 + 고객사 포털
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from ..rates import RateProvider
from . import scheduler
from .office import Office
from .store import INBOX_KINDS, CompanyStore

PRIORITY = {"urgent": "긴급", "high": "높음", "normal": "보통", "low": "낮음"}
STATUS = {"pending": "대기", "approved": "승인", "rejected": "반려"}


def _won(v) -> str:
    if v is None:
        return "-"
    v = float(v)
    return f"{v / 1e8:,.1f}억" if abs(v) >= 1e8 else f"{v / 1e4:,.0f}만"


def _office(args) -> Office:
    store = CompanyStore(args.root)
    return Office(store, provider=RateProvider(spot_ttl=300))


def cmd_status(args) -> int:
    off = _office(args)
    ov = off.overview()
    owner = ov['company']['owner']
    print(f"■ {ov['company']['name']}" + (f"  (대표 {owner})" if owner != "대표" else "") + f"  AI 직원: {'가동' if ov['ai_enabled'] else '정형 모드(API 키 없음)'}")
    print(f"  고객사 {len(ov['clients'])}곳 · 월 구독 매출 {ov['mrr_krw']:,}원 · 이번 달 AI 비용 약 {round(ov['ai_cost']['total_krw']):,}원")
    p = ov["pending"]
    print(f"  승인 대기 {p['total']}건: " + ", ".join(f"{INBOX_KINDS[k]} {n}" for k, n in p["by_kind"].items()))
    if ov["clients"]:
        print("\n  고객사          요금제    순노출(원화)  VaR       한도대비  최근 리포트")
        for c in ov["clients"]:
            lim = f"{c['var_to_limit_pct']}%" if c.get("var_to_limit_pct") is not None else "-"
            print(f"  {c['name'][:12]:<14}{c['plan']:<9} {_won(c.get('net_krw')):>10}  {_won(c.get('var_krw')):>8}  {lim:>7}  "
                  f"{(c.get('last_report') or '-')[:10]}")
    if ov["tasks"]["running"]:
        print("\n  진행 중: " + ", ".join(t["title"] for t in ov["tasks"]["running"]))
    if ov["tasks"]["failed_recent"]:
        print("  최근 실패: " + "; ".join(f"{t['title']} ({t['error']})" for t in ov["tasks"]["failed_recent"][:3]))
    return 0


def cmd_setup(args) -> int:
    store = CompanyStore(args.root)
    changes = {k: v for k, v in {"name": args.name, "owner": args.owner}.items() if v}
    if args.pro_fee is not None:
        plans = store.company["plans"]
        plans["pro"]["monthly_fee"] = args.pro_fee
        changes["plans"] = plans
    co = store.update_company(changes) if changes else store.company
    scheduler.ensure_schedule(store)
    print(f"회사: {co['name']} · 대표: {co['owner']} · 요금제: "
          + ", ".join(f"{p['label']} {p['monthly_fee']:,}원" for p in co["plans"].values()))
    return 0


def cmd_client(args) -> int:
    store = CompanyStore(args.root)
    if args.action == "add":
        rec, token = store.add_client(args.id, args.name or args.id, plan=args.plan, contact=args.contact or "",
                                      slack_webhook_env=args.slack_env or "")
        d = store.client_dir(rec["id"])
        if args.csv:
            from ..service import FXService

            n = FXService(d).portfolio.import_csv(args.csv)
            print(f"포지션 {n}건을 가져왔습니다.")
        elif args.demo:
            from ..cli import main as fx_main

            fx_main(["--data-dir", str(d), "demo"])
        from ..service import FXService

        FXService(d).update_config({"company": rec["name"]})
        print(f"고객사 등록: {rec['name']} ({rec['id']}, {rec['plan']})")
        print(f"포털 접속 토큰 (지금 한 번만 표시됩니다): {token}")
        return 0
    if args.action == "list":
        for c in store.clients(include_inactive=True):
            print(f"{c['id']:<20}{c['name']:<16}{c['plan']:<8}{'' if c.get('active', True) else '(비활성)'} {c.get('contact', '')}")
        return 0
    if args.action == "token":
        print(f"새 포털 토큰 (이전 토큰은 더 이상 쓸 수 없습니다): {store.rotate_token(args.id)}")
        return 0
    if args.action == "set":
        changes = {k: v for k, v in {"plan": args.plan_set, "name": args.name, "contact": args.contact,
                                     "slack_webhook_env": args.slack_env}.items() if v is not None}
        if args.deactivate:
            changes["active"] = False
        print(json.dumps({k: v for k, v in store.update_client(args.id, **changes).items() if k != "token_hash"},
                         ensure_ascii=False, indent=2))
        return 0
    return 1


def _progress(off: Office, task: dict) -> None:
    for s in task.get("steps", []):
        print(f"  · {s['text']}")


def cmd_report(args) -> int:
    off = _office(args)
    if not off.ai:
        print("참고: ANTHROPIC_API_KEY 가 없어 정형 모드(계산 결과 표)로 작성합니다.")
    t = off.queue("report", args.id, reason=args.reason)
    print(f"업무 시작: {t['title']}")
    try:
        t = off.run_task(t["id"])
    except Exception as e:  # noqa: BLE001
        _progress(off, off.store.task(t["id"]))
        print(f"실패: {e}", file=sys.stderr)
        return 1
    _progress(off, t)
    r = t["result"]
    print(f"승인함에 올렸습니다: {r['inbox_id']}" + ("  (검토 미통과 — 꼭 확인하세요)" if r.get("needs_attention") else ""))
    return 0


def cmd_inbox(args) -> int:
    store = CompanyStore(args.root)
    items = store.inbox(None if args.all else "pending", limit=50)
    if not items:
        print("승인함이 비어 있습니다.")
        return 0
    for i in items:
        warn = " ⚠" if i["meta"].get("needs_attention") else ""
        print(f"{i['id']}  [{INBOX_KINDS[i['kind']]}] {PRIORITY[i['priority']]:<3} {STATUS[i['status']]}  "
              f"{i['title']}{warn}  ({i['created_at'][5:16]})")
    return 0


def cmd_show(args) -> int:
    store = CompanyStore(args.root)
    i = store.inbox_item(args.item)
    print(f"# {i['title']}\n종류: {INBOX_KINDS[i['kind']]} · 상태: {STATUS[i['status']]} · 긴급도: {PRIORITY[i['priority']]}"
          f" · 작성: {', '.join(i['prepared_by'])}")
    m = i["meta"]
    if m.get("question"):
        print(f"\n[고객 질문]\n{m['question']}")
    print(f"\n{i['body']}\n")
    if m.get("review"):
        rv = m["review"]
        print(f"[검토 의견] {rv.get('verdict')}: {rv.get('summary', '')}")
        for x in rv.get("issues", []):
            print(f"  - {x}")
    if m.get("checks"):
        print("[규칙 점검]")
        for c in m["checks"]:
            print(f"  - ({c['level']}) {c['text']}")
    if m.get("owner_feedback"):
        print(f"[이전 반려 피드백] {m['owner_feedback']}")
    return 0


def cmd_approve(args) -> int:
    off = _office(args)
    body = Path(args.edit).read_text(encoding="utf-8") if args.edit else None
    d = off.approve(args.item, body=body, note=args.note or "")
    extra = d["meta"].get("delivered", {}).get("file", "")
    print(f"승인했습니다: {d['title']}" + (f" → 고객 포털 게시 ({extra})" if extra else "")
          + (f", Slack {d['meta']['slack']}" if d["meta"].get("slack") else ""))
    return 0


def cmd_reject(args) -> int:
    off = _office(args)
    out = off.reject(args.item, feedback=args.feedback or "")
    print(f"반려했습니다: {out['item']['title']}")
    if out["redraft_task"]:
        print("리포트 작성자가 피드백을 반영해 다시 씁니다...")
        t = off.run_task(out["redraft_task"]["id"])
        _progress(off, t)
        print(f"수정본을 승인함에 올렸습니다: {t['result']['inbox_id']}")
    return 0


def cmd_reply(args) -> int:
    off = _office(args)
    off.approve(args.item, body=args.text)
    print("답변을 고객 포털에 등록했습니다.")
    return 0


def cmd_run(kind: str):
    def run(args) -> int:
        off = _office(args)
        t = off.queue(kind)
        t = off.run_task(t["id"])
        _progress(off, t)
        print(json.dumps(t["result"], ensure_ascii=False))
        return 0
    return run


def cmd_schedule(args) -> int:
    off = _office(args)
    store = off.store
    if args.action in (None, "list"):
        for j in scheduler.schedule_view(store):
            print(f"{j['id']:<16}{'켜짐' if j.get('enabled', True) else '꺼짐':<4} {j['when']:<22} 다음: {j['next_run'] or '-'}  "
                  f"마지막: {(j.get('last_run') or '-')[:16]}  · {j['label']}")
        return 0
    scheduler.ensure_schedule(store)
    if args.action in ("enable", "disable"):
        store.update_job(args.job, enabled=args.action == "enable")
    elif args.action == "set":
        spec = json.loads(args.spec)
        store.update_job(args.job, spec=scheduler.validate_spec(spec))
    elif args.action == "run":
        t = scheduler.run_now(off, args.job, background=False)
        _progress(off, t)
        print(json.dumps(t.get("result"), ensure_ascii=False))
        return 0
    return cmd_schedule(argparse.Namespace(root=args.root, action="list"))


def cmd_run_due(args) -> int:
    off = _office(args)
    off.store.fail_stale_tasks()
    ran = scheduler.run_due(off)
    for r in ran:
        t = off.store.task(r["task_id"])
        print(f"{r['job']}: {t['status']}" + (f" ({t['error']})" if t.get("error") else ""))
    return 0


def cmd_scheduler(args) -> int:
    off = _office(args)
    print("스케줄러 실행 중 (1분 간격, 종료: Ctrl+C)")
    try:
        scheduler.loop(off)
    except KeyboardInterrupt:
        print()
    return 0


def cmd_web(args) -> int:
    from .web import serve

    return serve(args.root, host=args.host, port=args.port, with_scheduler=args.scheduler)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="fxcompany", description="AI 직원으로 운영하는 1인 외환 리스크 자문사",
                                formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    p.add_argument("--root", default=os.environ.get("FXCOMPANY_ROOT", "company"), help="회사 데이터 폴더 (기본 company)")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status").set_defaults(fn=cmd_status)
    su = sub.add_parser("setup", help="회사 이름·대표·요금 설정")
    su.add_argument("--name")
    su.add_argument("--owner")
    su.add_argument("--pro-fee", type=int, help="프로 요금제 월 요금(원)")
    su.set_defaults(fn=cmd_setup)

    c = sub.add_parser("client")
    csub = c.add_subparsers(dest="action", required=True)
    a = csub.add_parser("add")
    a.add_argument("id")
    a.add_argument("name", nargs="?")
    a.add_argument("--plan", default="basic")
    a.add_argument("--contact")
    a.add_argument("--slack-env", help="고객사 Slack 웹훅 주소가 든 환경변수 이름 (예: SLACK_WEBHOOK_ACME)")
    g = a.add_mutually_exclusive_group()
    g.add_argument("--csv", help="포지션 CSV 가져오기")
    g.add_argument("--demo", action="store_true", help="예시 포지션 등록")
    csub.add_parser("list")
    t = csub.add_parser("token")
    t.add_argument("id")
    s = csub.add_parser("set")
    s.add_argument("id")
    s.add_argument("--plan", dest="plan_set")
    s.add_argument("--name")
    s.add_argument("--contact")
    s.add_argument("--slack-env")
    s.add_argument("--deactivate", action="store_true")
    c.set_defaults(fn=cmd_client)

    r = sub.add_parser("report")
    r.add_argument("id")
    r.add_argument("--reason", default="대표 지시")
    r.set_defaults(fn=cmd_report)

    i = sub.add_parser("inbox")
    i.add_argument("--all", action="store_true")
    i.set_defaults(fn=cmd_inbox)
    sh = sub.add_parser("show")
    sh.add_argument("item")
    sh.set_defaults(fn=cmd_show)
    ap = sub.add_parser("approve")
    ap.add_argument("item")
    ap.add_argument("--edit", help="수정한 본문 파일 (마크다운)")
    ap.add_argument("--note")
    ap.set_defaults(fn=cmd_approve)
    rj = sub.add_parser("reject")
    rj.add_argument("item")
    rj.add_argument("--feedback", default="")
    rj.set_defaults(fn=cmd_reject)
    rp = sub.add_parser("reply")
    rp.add_argument("item")
    rp.add_argument("text")
    rp.set_defaults(fn=cmd_reply)

    sub.add_parser("briefing").set_defaults(fn=cmd_run("briefing"))
    sub.add_parser("sweep").set_defaults(fn=cmd_run("alert_sweep"))

    sc = sub.add_parser("schedule")
    sc.add_argument("action", nargs="?", choices=["list", "enable", "disable", "set", "run"])
    sc.add_argument("job", nargs="?")
    sc.add_argument("spec", nargs="?", help='set 용 JSON. 예: \'{"every":"day","at":"08:00","weekdays_only":true}\'')
    sc.set_defaults(fn=cmd_schedule)
    sub.add_parser("run-due").set_defaults(fn=cmd_run_due)
    sub.add_parser("scheduler").set_defaults(fn=cmd_scheduler)

    w = sub.add_parser("web")
    w.add_argument("--host", default="127.0.0.1")
    w.add_argument("--port", type=int, default=8800)
    w.add_argument("--scheduler", action="store_true", help="웹 서버 안에서 업무 일정도 실행")
    w.set_defaults(fn=cmd_web)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if getattr(args, "action", None) in ("enable", "disable", "set", "run") and not getattr(args, "job", None):
        print("일정 ID 를 지정하세요. 예: fxcompany schedule disable weekly_reports", file=sys.stderr)
        return 1
    try:
        return args.fn(args)
    except (ValueError, KeyError, FileNotFoundError) as e:
        print(f"오류: {e}", file=sys.stderr)
        return 1
    except Exception as e:  # noqa: BLE001
        import anthropic

        if isinstance(e, anthropic.APIError):
            print(f"Claude API 오류: {e}", file=sys.stderr)
            return 1
        raise


if __name__ == "__main__":
    sys.exit(main())
