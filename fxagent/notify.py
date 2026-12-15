"""Slack 알림 (Incoming Webhook).

설정: 환경변수 SLACK_WEBHOOK_URL (비밀값이므로 config.json 에 저장하지 않는다)
      SLACK_MENTION (선택) 예: "<!channel>", "<@U012ABCDEF>" - 환율 알림·한도 경고에만 붙는다
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request

HTTP_TIMEOUT = 10
SECTION_LIMIT = 2900  # Slack section 블록 텍스트 한도 3000자


class SlackError(RuntimeError):
    pass


def _won(v: float) -> str:
    """원화 금액을 '1.23억 원' / '4,560만 원' 형태로."""
    a = abs(v)
    sign = "-" if v < 0 else ""
    if a >= 1e8:
        return f"{sign}{a / 1e8:,.2f}억 원"
    if a >= 1e4:
        return f"{sign}{a / 1e4:,.0f}만 원"
    return f"{sign}{a:,.0f}원"


def _rate(v: float) -> str:
    """환율 표기: 1420.0 → '1,420', 9.35 → '9.35'."""
    return f"{v:,.4f}".rstrip("0").rstrip(".")


def _section(text: str) -> dict:
    if len(text) > SECTION_LIMIT:
        text = text[: SECTION_LIMIT - 1] + "…"
    return {"type": "section", "text": {"type": "mrkdwn", "text": text}}


def _context(text: str) -> dict:
    return {"type": "context", "elements": [{"type": "mrkdwn", "text": text}]}


def to_mrkdwn(md: str) -> str:
    """Markdown 을 Slack mrkdwn 으로 가볍게 변환 (굵게, 제목)."""
    out = []
    for line in md.splitlines():
        s = line.lstrip()
        if s.startswith("#"):
            out.append(f"*{s.lstrip('#').strip()}*")
        else:
            out.append(line.replace("**", "*"))
    return "\n".join(out)


class SlackNotifier:
    def __init__(self, webhook_url: str | None = None, mention: str | None = None):
        self.url = webhook_url if webhook_url is not None else os.environ.get("SLACK_WEBHOOK_URL")
        self.mention = mention if mention is not None else os.environ.get("SLACK_MENTION", "")

    @property
    def enabled(self) -> bool:
        return bool(self.url)

    def post(self, text: str, blocks: list[dict] | None = None) -> None:
        if not self.url:
            raise SlackError("SLACK_WEBHOOK_URL 이 설정되지 않았습니다.")
        payload = {"text": text}
        if blocks:
            payload["blocks"] = blocks[:50]
        req = urllib.request.Request(
            self.url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json; charset=utf-8"}, method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
                body = resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            # 웹훅 오류는 400 invalid_payload, 403 action_prohibited, 404 no_service 등 본문에 사유가 온다
            raise SlackError(f"Slack 전송 실패 ({e.code}): {e.read().decode('utf-8', 'replace')}") from e
        except (urllib.error.URLError, TimeoutError) as e:
            raise SlackError(f"Slack 에 연결할 수 없습니다: {e}") from e
        if body.strip() not in ("ok", ""):
            raise SlackError(f"Slack 응답 오류: {body}")

    # ---------- 메시지 템플릿 ----------
    def alerts(self, company: str, fired: list[dict]) -> None:
        lines = []
        for a in fired:
            op = "이상" if a["condition"] == "above" else "이하"
            note = f" — {a['note']}" if a.get("note") else ""
            sample = " _(샘플 데이터)_" if a.get("source") == "offline-sample" else ""
            lines.append(f"• *{a['currency']}* {_rate(a['current_rate'])}원 (기준 {_rate(a['rate'])}원 {op}){note}{sample}")
        head = f"{self.mention} " if self.mention else ""
        title = f":rotating_light: {company} 환율 알림 {len(fired)}건"
        self.post(
            f"{title}: " + ", ".join(f"{a['currency']} {a['current_rate']:,.2f}" for a in fired),
            [_section(f"{head}*{title}*"), _section("\n".join(lines)),
             _context("발동된 알림은 비활성화되었습니다. 다시 받으려면 새로 등록하세요.")],
        )

    def limit_warning(self, company: str, var: dict, threshold_pct: float) -> None:
        head = f"{self.mention} " if self.mention else ""
        text = (f"{head}*:warning: {company} 환위험 한도 경고*\n"
                f"VaR({var['confidence']:.0%}, {var['horizon_days']}영업일) *{_won(var['historical_var_krw'])}* 은 "
                f"손실한도 {_won(var['loss_limit_krw'])} 의 *{var['var_to_limit_pct']}%* 로 경고 기준 {threshold_pct:g}% 를 넘었습니다.")
        self.post(f"{company} 환위험 한도 경고: VaR 한도 대비 {var['var_to_limit_pct']}%",
                  [_section(text), _context("추가 헤지 검토: `fxagent report` 또는 에이전트에 헤지 계획을 요청하세요.")])

    def report(self, company: str, summary: dict, commentary: str | None = None) -> None:
        """리포트 핵심 지표 요약. 전체 표는 Slack 에서 깨지므로 핵심만 보낸다."""
        blocks = [{"type": "header", "text": {"type": "plain_text", "text": f"{company} 외환 리스크 리포트"[:150]}}]
        exp = summary.get("exposure", {})
        if exp.get("by_currency"):
            rows = [f"• *{c}* 순노출 {d['net_after_hedge']:,.0f} ({_won(d['net_after_hedge_krw'] or 0)}), "
                    f"헤지비율 {d['hedge_ratio']:.0%}" for c, d in exp["by_currency"].items()]
            blocks.append(_section("*통화별 순노출 (헤지 후)*\n" + "\n".join(rows)))
        var = summary.get("var", {})
        if "historical_var_krw" in var:
            limit = f" · 한도 대비 *{var['var_to_limit_pct']}%*" if "var_to_limit_pct" in var else ""
            blocks.append(_section(
                f"*VaR* ({var['confidence']:.0%}, {var['horizon_days']}영업일) 역사적 *{_won(var['historical_var_krw'])}* · "
                f"모수적 {_won(var['parametric_var_krw'])}{limit}"))
        stress = summary.get("stress") or []
        if stress:
            worst = stress[0]
            blocks.append(_section(f"*최악 시나리오* {worst['scenario']}: *{_won(worst['pnl_krw'])}*"))
        actions = [a for a in summary.get("recommend", {}).get("actions", []) if a["status"] != "목표 충족"]
        if actions:
            rows = [f"• {a['currency']} {a['bucket']}: {a['action'] if a['action'] != '-' else a['status']} "
                    f"{abs(a['additional_fc']):,.0f}" for a in actions[:10]]
            blocks.append(_section(f"*헤지 조치 필요* ({summary['recommend']['policy_label']} 정책)\n" + "\n".join(rows)))
        if commentary:
            blocks.append({"type": "divider"})
            blocks.append(_section("*요약 및 권장 조치 (AI)*\n" + to_mrkdwn(commentary)))
        sources = set((exp.get("rate_sources") or {}).values())
        note = "추정치이며 투자 권유가 아닙니다. 체결 전 거래은행 호가를 확인하세요."
        if "offline-sample" in sources:
            note = ":exclamation: 샘플 환율 데이터 기준 · " + note
        blocks.append(_context(note))
        self.post(f"{company} 외환 리스크 리포트", blocks)

    def message(self, text: str) -> None:
        self.post(text, [_section(to_mrkdwn(text))])
