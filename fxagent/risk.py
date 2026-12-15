"""리스크 측정: VaR / Expected Shortfall / 스트레스 시나리오.

포지션은 통화별 순노출(외화) × 현물환율 = 원화 환산 익스포저.
환율 상승(원화 약세)은 순유입(+) 포지션에 이익, 순유출(-) 포지션에 손실.
"""

from __future__ import annotations

import math

import numpy as np

Z = {0.90: 1.2816, 0.95: 1.6449, 0.975: 1.9600, 0.99: 2.3263}

# 스타일화된 역사적 시나리오 (원화 대비 외화 변동률, 대략적 크기)
NAMED_SCENARIOS = {
    "원화 약세 5%": {"*": 0.05},
    "원화 약세 10%": {"*": 0.10},
    "원화 강세 5%": {"*": -0.05},
    "원화 강세 10%": {"*": -0.10},
    "2008 금융위기형 (원화 급락)": {"*": 0.40, "JPY": 0.70},
    "2022 달러 강세형": {"USD": 0.20, "EUR": 0.05, "JPY": -0.02, "CNY": 0.10, "*": 0.10},
    "엔화 급락 (엔저 심화)": {"JPY": -0.15, "*": 0.0},
    "위안화 절하": {"CNY": -0.08, "*": 0.02},
}


def log_returns(series: list[tuple[str, float]]) -> dict[str, float]:
    return {series[i][0]: math.log(series[i][1] / series[i - 1][1]) for i in range(1, len(series))}


def align_returns(histories: dict[str, list[tuple[str, float]]]) -> tuple[list[str], np.ndarray]:
    """통화별 일간 로그수익률을 공통 날짜로 정렬. 반환 행렬 shape = (T, N)."""
    rets = {c: log_returns(s) for c, s in histories.items()}
    common = sorted(set.intersection(*(set(r) for r in rets.values()))) if rets else []
    ccys = list(histories)
    mat = np.array([[rets[c][d] for c in ccys] for d in common]) if common else np.empty((0, len(ccys)))
    return ccys, mat


def compute_var(
    positions_krw: dict[str, float],
    histories: dict[str, list[tuple[str, float]]],
    confidence: float = 0.95,
    horizon_days: int = 20,
) -> dict:
    """모수적(분산-공분산) VaR 과 역사적 시뮬레이션 VaR/ES 를 함께 계산 (원화, 손실을 양수로)."""
    ccys = [c for c in positions_krw if c in histories and abs(positions_krw[c]) > 0]
    if not ccys:
        return {"error": "노출이 있는 통화가 없습니다."}
    names, R = align_returns({c: histories[c] for c in ccys})
    if R.shape[0] < 30:
        return {"error": f"공통 관측치가 부족합니다 ({R.shape[0]}일)."}
    w = np.array([positions_krw[c] for c in names])
    h = horizon_days

    # 모수적
    cov = np.cov(R, rowvar=False).reshape(len(names), len(names))
    sigma_p = math.sqrt(float(w @ cov @ w)) * math.sqrt(h)
    z = Z.get(confidence) or _z(confidence)
    param_var = z * sigma_p

    # 역사적: h일 중첩 수익률 (관측치가 부족하면 1일 × sqrt(h)).
    # 관측기간의 추세가 손실분포를 한쪽으로 밀지 않도록 평균을 제거한다.
    Rc = R - R.mean(axis=0)
    if R.shape[0] >= h + 60:
        Rh = np.array([Rc[i:i + h].sum(axis=0) for i in range(R.shape[0] - h + 1)])
        pnl = (np.exp(Rh) - 1) @ w
        method = f"{h}일 중첩 수익률"
    else:
        pnl = ((np.exp(Rc) - 1) @ w) * math.sqrt(h)
        method = "1일 수익률 × √h"
    q = np.quantile(pnl, 1 - confidence)
    hist_var = -float(q)
    es = -float(pnl[pnl <= q].mean())

    vols = np.sqrt(np.diag(cov) * 252)
    standalone = {
        c: round(z * abs(w[i]) * math.sqrt(cov[i, i] * h)) for i, c in enumerate(names)
    }
    undiversified = sum(standalone.values())
    corr = np.corrcoef(R, rowvar=False).reshape(len(names), len(names))
    return {
        "confidence": confidence,
        "horizon_days": h,
        "observations": int(R.shape[0]),
        "parametric_var_krw": round(param_var),
        "historical_var_krw": round(hist_var),
        "expected_shortfall_krw": round(es),
        "historical_method": method,
        "standalone_var_krw": standalone,
        "diversification_benefit_krw": round(undiversified - param_var),
        "annual_volatility": {c: round(float(vols[i]), 4) for i, c in enumerate(names)},
        "correlation": {
            names[i]: {names[j]: round(float(corr[i, j]), 3) for j in range(len(names))}
            for i in range(len(names))
        },
    }


def _z(p: float) -> float:
    # Acklam 근사 대신 이분법 (표에 없는 신뢰수준용)
    lo, hi = 0.0, 10.0
    for _ in range(80):
        mid = (lo + hi) / 2
        if 0.5 * (1 + math.erf(mid / math.sqrt(2))) < p:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


def stress_test(net_fc: dict[str, float], spot: dict[str, float],
                scenarios: dict[str, dict[str, float]] | None = None) -> list[dict]:
    """시나리오별 원화 손익. shocks: {통화: 변동률, '*': 기본값}."""
    scenarios = scenarios or NAMED_SCENARIOS
    out = []
    for name, shocks in scenarios.items():
        by_ccy = {}
        for c, amt in net_fc.items():
            if c not in spot:
                continue
            s = shocks.get(c, shocks.get("*", 0.0))
            by_ccy[c] = round(amt * spot[c] * s)
        out.append({"scenario": name, "pnl_krw": sum(by_ccy.values()), "by_currency": by_ccy})
    return sorted(out, key=lambda r: r["pnl_krw"])


def breakeven_rate(net_fc: float, spot: float, budget_rate: float | None, loss_limit_krw: float | None) -> dict:
    """사업계획 환율 대비 손익과, 손실한도에 도달하는 환율."""
    res = {}
    if budget_rate:
        res["pnl_vs_budget_krw"] = round(net_fc * (spot - budget_rate))
    if loss_limit_krw and net_fc:
        res["loss_limit_rate"] = round(spot - loss_limit_krw / net_fc, 4)
    return res
