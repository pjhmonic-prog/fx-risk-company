"""명령행 진입점.

  fxagent chat                 대화형 에이전트 (기본)
  fxagent report [-o FILE]     정형 리포트 (LLM 불필요). --ai 로 Claude 해설 추가
  fxagent check-alerts         환율 알림·한도 점검. 발동 시 종료코드 2 (cron 연동용)
  fxagent slack-test           Slack 웹훅 연결 확인
  fxagent web [--port 8765]    웹 대시보드 (http://localhost:8765)
  (report, check-alerts 에 --slack 을 붙이면 SLACK_WEBHOOK_URL 로 전송)
  fxagent import FILE.csv      포지션 일괄 등록
  fxagent demo                 예시 포지션·설정 불러오기
"""

from __future__ import annotations

import argparse
import os
import sys
from datetime import date, timedelta
from pathlib import Path

from .notify import SlackError, SlackNotifier
from .service import FXService


def _svc(args) -> FXService:
    return FXService(args.data_dir)


def cmd_chat(args) -> int:
    import anthropic

    from .agent import FXAgent

    svc = _svc(args)
    try:
        agent = FXAgent(svc)
    except anthropic.AnthropicError as e:
        print(f"Claude 클라이언트 초기화 실패: {e}\nANTHROPIC_API_KEY 를 설정하세요.", file=sys.stderr)
        return 1
    print("외환 리스크 에이전트입니다. 종료: exit, 대화 초기화: /reset\n")
    while True:
        try:
            text = input("나> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return 0
        if not text:
            continue
        if text in ("exit", "quit", "종료"):
            return 0
        if text == "/reset":
            agent.reset()
            print("대화를 초기화했습니다.\n")
            continue
        try:
            answer = agent.ask(text)
        except anthropic.AuthenticationError:
            print("API 키가 유효하지 않습니다.", file=sys.stderr)
            return 1
        except anthropic.RateLimitError:
            print("요청 한도를 초과했습니다. 잠시 후 다시 시도하세요.\n")
            continue
        except anthropic.APIConnectionError:
            print("Claude API 에 연결할 수 없습니다. 네트워크를 확인하세요.\n")
            continue
        except anthropic.APIStatusError as e:
            print(f"API 오류 ({e.status_code}): {e.message}\n")
            continue
        print(f"\n에이전트> {answer}\n")


def _slack(args) -> SlackNotifier | None:
    if not getattr(args, "slack", False):
        return None
    slack = SlackNotifier()
    if not slack.enabled:
        raise ValueError("--slack 을 쓰려면 SLACK_WEBHOOK_URL 환경변수를 설정하세요.")
    return slack


def cmd_report(args) -> int:
    svc = _svc(args)
    slack = _slack(args)
    summary = svc.report_summary()
    report = svc.build_report(summary)
    commentary = None
    if args.ai:
        from .agent import FXAgent

        agent = FXAgent(svc, verbose=False)
        commentary = agent.ask(
            "아래 정형 리포트를 바탕으로 경영진용 요약(5줄 이내)과 이번 주 권장 조치(최대 3개)를 작성해 주세요. "
            "필요하면 도구로 추가 확인하세요.\n\n" + report
        )
        report += "\n\n## 요약 및 권장 조치 (AI)\n\n" + commentary
    if args.output:
        Path(args.output).write_text(report, encoding="utf-8")
        print(f"저장: {args.output}")
    elif not slack:
        print(report)
    if slack:
        try:
            slack.report(svc.config["company"], summary, commentary)
        except SlackError as e:
            print(e, file=sys.stderr)
            return 1
        print("Slack 으로 리포트 요약을 보냈습니다.")
    return 0


def cmd_check_alerts(args) -> int:
    svc = _svc(args)
    slack = _slack(args)
    fired = svc.check_alerts()
    breach = svc.limit_breach()
    for a in fired:
        op = "이상" if a["condition"] == "above" else "이하"
        print(f"[알림] {a['currency']} {a['current_rate']:,.2f} ({a['rate']:,} {op}) {a['note']} (출처: {a['source']})")
    if breach:
        print(f"[한도 경고] VaR {breach['historical_var_krw']:,}원 = 손실한도의 {breach['var_to_limit_pct']}%")
    if not fired and not breach:
        print("발동된 알림 없음")
        return 0
    if slack:
        company = svc.config["company"]
        try:
            if fired:
                slack.alerts(company, fired)
            if breach:
                slack.limit_warning(company, breach, svc.config["var_warn_pct"])
        except SlackError as e:
            # 전송 실패한 알림은 다음 점검 때 다시 발동되도록 되돌린다
            svc.reactivate_alerts([a["id"] for a in fired])
            print(f"{e}\n발동된 알림을 다시 활성화했습니다.", file=sys.stderr)
            return 1
        print("Slack 으로 전송했습니다.")
    return 2


def cmd_slack_test(args) -> int:
    slack = SlackNotifier()
    if not slack.enabled:
        print("SLACK_WEBHOOK_URL 환경변수를 설정하세요.", file=sys.stderr)
        return 1
    try:
        slack.message(f"✅ fxagent Slack 연결 테스트 ({_svc(args).config['company']})")
    except SlackError as e:
        print(e, file=sys.stderr)
        return 1
    print("전송 성공")
    return 0


def cmd_import(args) -> int:
    n = _svc(args).portfolio.import_csv(args.file)
    print(f"{n}건 등록")
    return 0


def cmd_demo(args) -> int:
    svc = _svc(args)
    if svc.portfolio.exposures and not args.force:
        print("이미 포지션이 있습니다. 덮어쓰려면 --force")
        return 1
    svc.portfolio.exposures, svc.portfolio.hedges = [], []
    d = lambda n: (date.today() + timedelta(days=n)).isoformat()  # noqa: E731
    pf = svc.portfolio
    pf.add_exposure(type="receivable", currency="USD", amount=850_000, due_date=d(25), counterparty="Acme Corp")
    pf.add_exposure(type="receivable", currency="USD", amount=620_000, due_date=d(70), counterparty="Globex")
    pf.add_exposure(type="forecast_sales", currency="USD", amount=1_200_000, due_date=d(150), note="하반기 수출 계획")
    pf.add_exposure(type="payable", currency="USD", amount=400_000, due_date=d(40), counterparty="원자재 공급사")
    pf.add_exposure(type="payable", currency="JPY", amount=45_000_000, due_date=d(55), counterparty="부품 공급사(일본)")
    pf.add_exposure(type="forecast_purchase", currency="CNY", amount=2_500_000, due_date=d(100), note="중국 OEM 대금")
    pf.add_exposure(type="deposit", currency="USD", amount=150_000, note="외화예금")
    pf.add_exposure(type="receivable", currency="EUR", amount=300_000, due_date=d(45), counterparty="EuroParts GmbH")
    pf.add_hedge(instrument="forward", direction="sell", currency="USD", amount=300_000, rate=1372.5, maturity=d(25))
    svc.update_config({"company": "예시전자(주)", "budget_rates": {"USD": 1350, "JPY": 9.2, "CNY": 190, "EUR": 1480},
                       "loss_limit_krw": 100_000_000})
    for a in svc.list_alerts():
        svc.remove_alert(a["id"])
    svc.add_alert("USD", "above", 1420, "선물환 매도 비중 확대 검토")
    svc.add_alert("JPY", "below", 9.0, "엔화 결제대금 조기 매입 검토")
    print(f"예시 포지션 {len(pf.exposures)}건, 헤지 {len(pf.hedges)}건, 알림 2건을 {args.data_dir}/ 에 등록했습니다.")
    return 0


def cmd_web(args) -> int:
    from .web import serve

    return serve(args.data_dir, args.host, args.port)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="fxagent", description="중소기업 외환 리스크 관리 에이전트")
    parser.add_argument("--data-dir", default=os.environ.get("FXAGENT_DATA_DIR", "data"))
    sub = parser.add_subparsers(dest="cmd")
    sub.add_parser("chat")
    p = sub.add_parser("report")
    p.add_argument("-o", "--output")
    p.add_argument("--ai", action="store_true", help="Claude 요약·권장조치 추가")
    p.add_argument("--slack", action="store_true", help="요약을 Slack 으로 전송")
    p = sub.add_parser("check-alerts")
    p.add_argument("--slack", action="store_true", help="발동 알림·한도 경고를 Slack 으로 전송")
    sub.add_parser("slack-test")
    p = sub.add_parser("web")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8765)
    p = sub.add_parser("import")
    p.add_argument("file")
    p = sub.add_parser("demo")
    p.add_argument("--force", action="store_true")
    args = parser.parse_args(argv)
    handlers = {None: cmd_chat, "chat": cmd_chat, "report": cmd_report, "check-alerts": cmd_check_alerts,
                "slack-test": cmd_slack_test, "web": cmd_web,
                "import": cmd_import, "demo": cmd_demo}
    try:
        return handlers[args.cmd](args)
    except (ValueError, FileNotFoundError, KeyError) as e:
        print(f"오류: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
