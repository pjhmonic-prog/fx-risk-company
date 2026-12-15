"""헤지 수단 가격 추정과 헤지 전략 제안.

- 선물환: 금리평형 F = S × (1 + r_krw·t) / (1 + r_fc·t)  (+ 은행 스프레드)
- 통화옵션: Garman-Kohlhagen (수출기업=풋 매입, 수입기업=콜 매입)
- 환변동보험(한국무역보험공사): 선물환과 유사한 확정환율 구조, 소액 보험료. 실제 가입조건은 공사 확인 필요.
여기 나오는 가격은 모두 '추정치'이며 실제 거래 전 은행 호가를 받아야 한다.
"""

from __future__ import annotations

import math
from datetime import date

from .portfolio import BUCKETS, LAST_BUCKET, Portfolio, bucket_for

POLICY_TARGETS = {
    # 만기 버킷별 목표 헤지비율
    "conservative": {"1개월 이내": 0.8, "1~3개월": 0.8, "3~6개월": 0.6, "6~12개월": 0.4, LAST_BUCKET: 0.2},
    "moderate": {"1개월 이내": 0.6, "1~3개월": 0.6, "3~6개월": 0.4, "6~12개월": 0.2, LAST_BUCKET: 0.0},
    "aggressive": {"1개월 이내": 0.4, "1~3개월": 0.4, "3~6개월": 0.2, "6~12개월": 0.0, LAST_BUCKET: 0.0},
}
POLICY_LABELS = {"conservative": "보수적", "moderate": "중립", "aggressive": "적극적(헤지 최소화)"}


def _ncdf(x: float) -> float:
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def forward_rate(spot: float, r_krw: float, r_fc: float, days: int) -> float:
    t = days / 365
    return spot * (1 + r_krw * t) / (1 + r_fc * t)


def gk_option(spot: float, strike: float, r_krw: float, r_fc: float, vol: float, days: int, kind: str) -> float:
    """Garman-Kohlhagen 옵션 프리미엄 (외화 1단위당 원화)."""
    t = max(days, 1) / 365
    d1 = (math.log(spot / strike) + (r_krw - r_fc + vol ** 2 / 2) * t) / (vol * math.sqrt(t))
    d2 = d1 - vol * math.sqrt(t)
    if kind == "call":
        return spot * math.exp(-r_fc * t) * _ncdf(d1) - strike * math.exp(-r_krw * t) * _ncdf(d2)
    return strike * math.exp(-r_krw * t) * _ncdf(-d2) - spot * math.exp(-r_fc * t) * _ncdf(-d1)


def compare_instruments(
    currency: str, amount_fc: float, direction: str, spot: float, days: int,
    r_krw: float, r_fc: float, vol: float, bank_spread: float = 0.001,
    insurance_fee: float = 0.0003, strike: float | None = None,
) -> dict:
    """단일 노출에 대한 헤지 수단 비교.

    direction: 'receive' (외화 받을 예정, 수출) | 'pay' (외화 지급 예정, 수입)
    """
    receive = direction == "receive"
    fwd_mid = forward_rate(spot, r_krw, r_fc, days)
    # 수출기업은 매도(비드)로 낮게, 수입기업은 매입(오퍼)로 높게 체결
    fwd = fwd_mid * (1 - bank_spread if receive else 1 + bank_spread)
    kind = "put" if receive else "call"
    k = strike or fwd_mid
    prem = gk_option(spot, k, r_krw, r_fc, vol, days, kind)
    ins_rate = fwd_mid * (1 - insurance_fee if receive else 1 + insurance_fee)

    # 만기 환율 시나리오별 원화 결과 (받는 경우 +, 내는 경우 -)
    sign = 1 if receive else -1
    grid = [-0.10, -0.05, 0.0, 0.05, 0.10]
    payoff = []
    for g in grid:
        st = fwd_mid * (1 + g)
        unhedged = sign * amount_fc * st
        forward = sign * amount_fc * fwd
        opt_rate = max(st, k) if receive else min(st, k)
        option = sign * amount_fc * opt_rate - amount_fc * prem
        payoff.append({
            "rate_at_maturity": round(st, 4),
            "unhedged_krw": round(unhedged),
            "forward_krw": round(forward),
            "option_krw": round(option),
        })

    return {
        "currency": currency, "amount_fc": amount_fc, "direction": direction, "days": days,
        "spot": spot,
        "forward": {
            "rate": round(fwd, 4), "mid_rate": round(fwd_mid, 4),
            "forward_points": round(fwd_mid - spot, 4),
            "carry_vs_spot_krw": round(sign * amount_fc * (fwd - spot)),
            "note": "확정환율. 증거금/한도 필요할 수 있음. 환율이 유리하게 움직여도 이익 없음.",
        },
        "option": {
            "type": f"{currency} {kind} 매입", "strike": round(k, 4),
            "premium_per_unit": round(prem, 4), "premium_krw": round(prem * amount_fc),
            "premium_pct": round(prem / spot * 100, 3),
            "note": "최저(최고) 환율 보장 + 유리한 방향 이익 유지. 선급 프리미엄 비용. 매도 포함 구조(KIKO 등)는 비권장.",
        },
        "fx_insurance": {
            "rate_estimate": round(ins_rate, 4),
            "note": "한국무역보험공사 환변동보험(중소·중견 수출기업). 선물환형 확정환율, 은행 한도 불필요. "
                    "보험료·가입한도·대상통화는 공사 확인 필요." + ("" if receive else " (수입기업은 가입 대상 여부 확인)"),
        },
        "scenario_payoff": payoff,
        "assumptions": {"r_krw": r_krw, "r_fc": r_fc, "vol": vol, "bank_spread": bank_spread},
    }


def recommend(
    pf: Portfolio, policy: str = "moderate", today: date | None = None,
) -> dict:
    """정책별 목표 헤지비율에 맞춰 통화·만기 버킷별 추가 헤지 필요량을 계산."""
    if policy not in POLICY_TARGETS:
        raise ValueError(f"policy 는 {list(POLICY_TARGETS)} 중 하나")
    targets = POLICY_TARGETS[policy]
    gross: dict[tuple[str, str], float] = {}
    hedged: dict[tuple[str, str], float] = {}
    for e in pf.exposures:
        key = (e.currency, bucket_for(e.due_date, today))
        gross[key] = gross.get(key, 0.0) + e.signed
    for h in pf.hedges:
        key = (h.currency, bucket_for(h.maturity, today))
        hedged[key] = hedged.get(key, 0.0) + h.signed

    order = [b for _, b in BUCKETS] + [LAST_BUCKET]
    actions = []
    for (ccy, bucket), net in sorted(gross.items(), key=lambda kv: (kv[0][0], order.index(kv[0][1]) if kv[0][1] in order else 99)):
        if bucket not in targets or abs(net) < 1e-9:
            continue
        target = targets[bucket]
        existing = -hedged.get((ccy, bucket), 0.0)  # 순노출과 반대방향 헤지를 양수로
        need = target * net - existing
        if abs(need) < 0.01 * abs(net):
            status = "목표 충족"
        elif (need > 0) == (net > 0):
            status = "추가 헤지 필요"
        else:
            status = "과다 헤지 (일부 청산/만기 조정 검토)"
        actions.append({
            "currency": ccy, "bucket": bucket, "net_exposure_fc": round(net, 2),
            "existing_hedge_fc": round(existing, 2) + 0.0, "target_ratio": target,
            "target_hedge_fc": round(target * net, 2),
            "additional_fc": round(need, 2),
            "action": ("외화 매도 헤지" if need > 0 else "외화 매입 헤지") if status == "추가 헤지 필요" else "-",
            "status": status,
        })
    return {"policy": policy, "policy_label": POLICY_LABELS[policy], "targets": targets, "actions": actions}
