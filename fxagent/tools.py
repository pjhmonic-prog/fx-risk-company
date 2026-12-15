"""Claude 가 호출하는 도구 정의. 모든 계산은 결정적인 파이썬 코드가 수행하고,
모델은 해석과 설명, 의사결정 보조를 담당한다."""

from __future__ import annotations

import json
from typing import Optional

from anthropic import beta_tool

from .notify import SlackError, SlackNotifier
from .service import FXService


def _j(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, default=str)


def make_tools(svc: FXService) -> list:
    @beta_tool
    def get_fx_rates(currencies: list[str]) -> str:
        """현재 환율(외화 1단위당 원화)을 조회합니다. 결과의 source 가 offline-sample 이면 실데이터가 아닙니다.

        Args:
            currencies: ISO 통화코드 목록. 예: ["USD", "JPY"]
        """
        return _j({"quotes": svc.spot(currencies), "errors": svc.provider.errors[-5:]})

    @beta_tool
    def get_market_summary(currency: str, days: int = 90) -> str:
        """특정 통화의 최근 기간 고가/저가/변동률/20일 이동평균/연환산 변동성을 조회합니다.

        Args:
            currency: ISO 통화코드. 예: "USD"
            days: 조회 기간(달력일). 기본 90
        """
        return _j(svc.market_summary(currency.upper(), days))

    @beta_tool
    def list_positions() -> str:
        """등록된 외화 포지션(환노출)과 기존 헤지 계약 전체 목록을 반환합니다."""
        pf = svc.portfolio
        return _j({
            "exposures": [{**e.__dict__, "type_label": svc.type_labels()[e.type]} for e in pf.exposures],
            "hedges": [h.__dict__ for h in pf.hedges],
        })

    @beta_tool
    def add_exposure(type: str, currency: str, amount: float, due_date: Optional[str] = None,
                     counterparty: str = "", note: str = "") -> str:
        """외화 포지션을 등록합니다. 사용자가 알려준 거래만 등록하고 금액·통화·만기를 추측하지 마세요.

        Args:
            type: receivable(매출채권) | payable(매입채무) | deposit(외화예금) | loan(외화차입금) | forecast_sales(예정 수출대금) | forecast_purchase(예정 수입대금)
            currency: ISO 통화코드
            amount: 외화 금액(양수)
            due_date: 결제 예정일 YYYY-MM-DD. 예금 등 만기가 없으면 생략
            counterparty: 거래처명
            note: 메모
        """
        e = svc.portfolio.add_exposure(type=type, currency=currency, amount=amount, due_date=due_date,
                                       counterparty=counterparty, note=note)
        return _j({"added": e.__dict__})

    @beta_tool
    def add_hedge(instrument: str, direction: str, currency: str, amount: float, rate: float,
                  maturity: str, note: str = "") -> str:
        """이미 체결한 헤지 계약(선물환, 옵션, 환변동보험)을 등록합니다.

        Args:
            instrument: forward | option | fx_insurance
            direction: sell(외화 매도, 수출기업) | buy(외화 매입, 수입기업)
            currency: ISO 통화코드
            amount: 외화 금액
            rate: 계약환율 또는 행사가격
            maturity: 만기일 YYYY-MM-DD
            note: 메모
        """
        h = svc.portfolio.add_hedge(instrument=instrument, direction=direction, currency=currency,
                                    amount=amount, rate=rate, maturity=maturity, note=note)
        return _j({"added": h.__dict__})

    @beta_tool
    def remove_position(item_id: str) -> str:
        """포지션 또는 헤지 계약을 id 로 삭제합니다. 사용자가 명시적으로 요청한 경우에만 사용하세요.

        Args:
            item_id: list_positions 로 확인한 id
        """
        return _j({"removed": svc.portfolio.remove(item_id)})

    @beta_tool
    def get_exposure_report() -> str:
        """통화별 유입/유출/헤지/순노출, 만기 버킷별 순노출, 원화 환산액, 자연헤지 비율, 사업계획환율 대비 손익을 계산합니다."""
        return _j(svc.exposure_report())

    @beta_tool
    def calculate_var(confidence: Optional[float] = None, horizon_days: Optional[int] = None) -> str:
        """헤지 후 순노출 기준 VaR(모수적·역사적)와 Expected Shortfall, 통화별 단독 VaR, 분산효과, 상관계수를 계산합니다.

        Args:
            confidence: 신뢰수준 (예: 0.95, 0.99). 생략 시 설정값
            horizon_days: 보유기간 영업일 수. 생략 시 설정값
        """
        return _j(svc.var(confidence, horizon_days))

    @beta_tool
    def run_stress_test(custom_shocks: Optional[dict[str, float]] = None) -> str:
        """표준 스트레스 시나리오(원화 ±5/10%, 2008형, 2022형, 엔저, 위안화 절하)와 선택적 사용자 시나리오로 원화 손익을 계산합니다.

        Args:
            custom_shocks: 사용자 시나리오. 통화별 외화 가치 변동률, "*" 는 나머지 통화 기본값. 예: {"USD": 0.08, "*": 0.03}
        """
        return _j(svc.stress(custom_shocks))

    @beta_tool
    def compare_hedge_instruments(currency: str, amount: float, direction: str, days: int,
                                  strike: Optional[float] = None) -> str:
        """단일 노출에 대해 선물환 / 통화옵션 / 환변동보험의 추정 가격과 만기환율별 원화 결과를 비교합니다.

        Args:
            currency: ISO 통화코드
            amount: 외화 금액
            direction: receive(외화 수취 예정, 수출) | pay(외화 지급 예정, 수입)
            days: 만기까지 일수
            strike: 옵션 행사가격. 생략 시 선물환율(ATM forward)
        """
        return _j(svc.compare_hedges(currency, amount, direction, days, strike))

    @beta_tool
    def recommend_hedge_plan(policy: Optional[str] = None) -> str:
        """위험 정책별 만기 버킷 목표 헤지비율에 따라 통화·만기별 추가 헤지 필요량을 계산합니다.

        Args:
            policy: conservative | moderate | aggressive. 생략 시 설정값
        """
        return _j(svc.recommend(policy))

    @beta_tool
    def get_settings() -> str:
        """회사 설정(위험정책, VaR 파라미터, 손실한도, 사업계획환율, 금리 가정, 은행 스프레드)을 조회합니다."""
        return _j(svc.config)

    @beta_tool
    def update_settings(changes: dict) -> str:
        """회사 설정을 변경합니다. 키: company, risk_policy, var_confidence, var_horizon_days, loss_limit_krw, var_warn_pct(한도 경고 %),
        budget_rates({통화: 환율}), interest_rates({통화: 연이율 소수}), bank_spread, fx_insurance_fee.

        Args:
            changes: 변경할 키와 값. 예: {"budget_rates": {"USD": 1350}, "loss_limit_krw": 50000000}
        """
        return _j(svc.update_config(changes))

    @beta_tool
    def manage_alert(action: str, currency: Optional[str] = None, condition: Optional[str] = None,
                     rate: Optional[float] = None, note: str = "", alert_id: Optional[str] = None) -> str:
        """환율 알림을 관리합니다.

        Args:
            action: add | list | remove | check
            currency: add 시 통화코드
            condition: add 시 above(이상) | below(이하)
            rate: add 시 기준 환율
            note: add 시 메모 (예: "선물환 매도 검토")
            alert_id: remove 시 알림 id
        """
        if action == "add":
            if not (currency and condition and rate):
                return _j({"error": "add 에는 currency, condition, rate 가 필요합니다."})
            return _j(svc.add_alert(currency, condition, rate, note))
        if action == "list":
            return _j(svc.list_alerts())
        if action == "remove":
            return _j({"removed": svc.remove_alert(alert_id or "")})
        if action == "check":
            return _j({"triggered": svc.check_alerts()})
        return _j({"error": f"알 수 없는 action: {action}"})

    @beta_tool
    def send_slack_message(text: str) -> str:
        """회사 Slack 채널로 메시지를 보냅니다. 사용자가 Slack 공유를 명시적으로 요청했을 때만 사용하세요.
        보내기 전에 내용을 사용자에게 보여줄 필요는 없지만, 도구 결과로 확인한 수치만 담으세요.

        Args:
            text: 보낼 내용 (Markdown 가능, 3,000자 이내 권장)
        """
        slack = SlackNotifier()
        if not slack.enabled:
            return _j({"error": "Slack 이 설정되지 않았습니다. SLACK_WEBHOOK_URL 환경변수가 필요합니다."})
        try:
            slack.message(text)
        except SlackError as e:
            return _j({"error": str(e)})
        return _j({"sent": True})

    return [
        get_fx_rates, get_market_summary, list_positions, add_exposure, add_hedge, remove_position,
        get_exposure_report, calculate_var, run_stress_test, compare_hedge_instruments,
        recommend_hedge_plan, get_settings, update_settings, manage_alert, send_slack_message,
    ]
