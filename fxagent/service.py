"""도메인 로직 오케스트레이션: 설정, 알림, 분석, 리포트.

에이전트 도구(tools.py)와 CLI 명령(cli.py) 모두 이 모듈을 통해 동작한다.
"""

from __future__ import annotations

import json
import uuid
from datetime import date, datetime
from pathlib import Path

from . import hedging, risk
from .portfolio import TYPE_LABELS, Portfolio
from .rates import SAMPLE_VOL, RateProvider

DEFAULT_CONFIG = {
    "company": "우리회사",
    "risk_policy": "moderate",  # conservative | moderate | aggressive
    "var_confidence": 0.95,
    "var_horizon_days": 20,
    "loss_limit_krw": None,  # 월간 환차손 한도 (원)
    "var_warn_pct": 80,  # VaR 가 손실한도의 이 비율(%) 이상이면 check-alerts 가 한도 경고
    "budget_rates": {},  # 사업계획 환율 {"USD": 1350}
    # 금리/스프레드는 예시 가정값 - 실제 사용 전 최신 값으로 갱신할 것
    "interest_rates": {"KRW": 0.025, "USD": 0.04, "EUR": 0.02, "JPY": 0.005, "CNY": 0.015},
    "bank_spread": 0.001,
    "fx_insurance_fee": 0.0003,
}


SOURCE_LABELS = {"koreaexim": "한국수출입은행", "frankfurter": "ECB 기준(Frankfurter)",
                 "offline-sample": "샘플 데이터(offline-sample, 실제 시세 아님)"}


def _fmt_sources(sources) -> str:
    """{"USD": "koreaexim", ...} → "USD·JPY: 한국수출입은행" 처럼 읽기 쉽게."""
    if not isinstance(sources, dict):
        return str(sources)
    by: dict[str, list[str]] = {}
    for ccy, src in sources.items():
        by.setdefault(src, []).append(ccy)
    return "; ".join(f"{'·'.join(sorted(c))}: {SOURCE_LABELS.get(src, src)}" for src, c in by.items())


class FXService:
    def __init__(self, data_dir: str | Path = "data", provider: RateProvider | None = None):
        self.dir = Path(data_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.portfolio = Portfolio(self.dir / "portfolio.json")
        self.provider = provider or RateProvider()
        self._config_path = self.dir / "config.json"
        self._alerts_path = self.dir / "alerts.json"

    # ---------- 설정 ----------
    @property
    def config(self) -> dict:
        cfg = dict(DEFAULT_CONFIG)
        if self._config_path.exists():
            cfg.update(json.loads(self._config_path.read_text(encoding="utf-8")))
        return cfg

    def update_config(self, changes: dict, replace_dicts: bool = False) -> dict:
        """설정 변경. 사전형 값(budget_rates 등)은 기본적으로 병합하고, replace_dicts=True 면 통째로 바꾼다."""
        unknown = set(changes) - set(DEFAULT_CONFIG)
        if unknown:
            raise ValueError(f"알 수 없는 설정 키: {sorted(unknown)}")
        cfg = self.config
        for k, v in changes.items():
            if isinstance(v, dict):
                v = {kk.upper() if len(kk) == 3 else kk: vv for kk, vv in v.items()}
                base = {} if replace_dicts or not isinstance(cfg.get(k), dict) else cfg[k]
                cfg[k] = {**base, **v}
            elif isinstance(DEFAULT_CONFIG[k], dict) and v is None:
                raise ValueError(f"{k} 는 비울 수 없습니다. 빈 객체 {{}} 를 쓰세요.")
            else:
                cfg[k] = v
        self._config_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        return cfg

    # ---------- 시장 데이터 ----------
    def spot(self, currencies: list[str]) -> dict:
        quotes = self.provider.spot(currencies)
        return {c: {"rate": q.rate, "as_of": q.as_of, "source": q.source} for c, q in quotes.items()}

    def history(self, currency: str, days: int = 365):
        return self.provider.history(currency, days)

    def reload(self) -> None:
        """다른 프로세스(cron, CLI, 에이전트)가 바꾼 포지션 파일을 다시 읽는다."""
        self.portfolio = Portfolio(self.dir / "portfolio.json")

    def market_summary(self, currency: str, days: int = 90) -> dict:
        series, source = self.history(currency, max(days, 60))
        series = series[-int(days * 252 / 365):] if len(series) > days * 252 / 365 else series
        rates = [r for _, r in series]
        rets = list(risk.log_returns(series).values())
        import statistics
        vol = statistics.pstdev(rets) * (252 ** 0.5) if len(rets) > 2 else None
        ma20 = sum(rates[-20:]) / min(20, len(rates))
        return {
            "currency": currency, "source": source, "period": f"{series[0][0]} ~ {series[-1][0]}",
            "last": round(rates[-1], 4), "high": round(max(rates), 4), "low": round(min(rates), 4),
            "change_pct": round((rates[-1] / rates[0] - 1) * 100, 2),
            "ma20": round(ma20, 4), "annual_vol": round(vol, 4) if vol else None,
        }

    # ---------- 분석 ----------
    def exposure_report(self) -> dict:
        net = self.portfolio.net_exposure()
        if not net:
            return {"message": "등록된 외화 포지션이 없습니다."}
        spot = self.spot(list(net))
        cfg = self.config
        for c, d in net.items():
            s = spot.get(c, {}).get("rate")
            d["spot"] = s
            d["net_after_hedge_krw"] = round(d["net_after_hedge"] * s) if s else None
            if s:
                d.update(risk.breakeven_rate(d["net_after_hedge"], s, cfg["budget_rates"].get(c), None))
        total = sum(d["net_after_hedge_krw"] or 0 for d in net.values())
        return {"by_currency": net, "total_net_krw": total, "rate_sources": {c: v["source"] for c, v in spot.items()}}

    def _positions(self) -> tuple[dict[str, float], dict[str, float], dict[str, float]]:
        net = self.portfolio.net_exposure()
        fc = {c: d["net_after_hedge"] for c, d in net.items() if abs(d["net_after_hedge"]) > 0}
        spot = {c: v["rate"] for c, v in self.spot(list(fc)).items()}
        krw = {c: fc[c] * spot[c] for c in fc if c in spot}
        return fc, spot, krw

    def var(self, confidence: float | None = None, horizon_days: int | None = None) -> dict:
        cfg = self.config
        fc, spot, krw = self._positions()
        if not krw:
            return {"message": "순노출이 없어 VaR 를 계산할 수 없습니다."}
        hist, sources = {}, {}
        for c in krw:
            hist[c], sources[c] = self.history(c, 730)
        res = risk.compute_var(krw, hist, confidence or cfg["var_confidence"], horizon_days or cfg["var_horizon_days"])
        res["positions_krw"] = {c: round(v) for c, v in krw.items()}
        res["data_sources"] = sources
        if cfg.get("loss_limit_krw") and "historical_var_krw" in res:
            res["loss_limit_krw"] = cfg["loss_limit_krw"]
            res["var_to_limit_pct"] = round(res["historical_var_krw"] / cfg["loss_limit_krw"] * 100, 1)
        return res

    def stress(self, custom: dict[str, float] | None = None) -> list[dict]:
        fc, spot, _ = self._positions()
        scenarios = dict(risk.NAMED_SCENARIOS)
        if custom:
            scenarios["사용자 시나리오"] = {k.upper() if k != "*" else k: v for k, v in custom.items()}
        return risk.stress_test(fc, spot, scenarios)

    def compare_hedges(self, currency: str, amount_fc: float, direction: str, days: int,
                       strike: float | None = None) -> dict:
        currency = currency.upper()
        cfg = self.config
        spot = self.spot([currency])[currency]["rate"]
        rates = cfg["interest_rates"]
        if currency not in rates:
            raise ValueError(f"{currency} 금리 가정이 없습니다. update_settings 로 interest_rates 에 추가하세요.")
        try:
            vol = self.market_summary(currency, 90)["annual_vol"] or SAMPLE_VOL.get(currency, 0.1)
        except Exception:  # noqa: BLE001
            vol = SAMPLE_VOL.get(currency, 0.1)
        return hedging.compare_instruments(
            currency, amount_fc, direction, spot, days, rates["KRW"], rates[currency], vol,
            cfg["bank_spread"], cfg["fx_insurance_fee"], strike,
        )

    def recommend(self, policy: str | None = None) -> dict:
        return hedging.recommend(self.portfolio, policy or self.config["risk_policy"])

    # ---------- 알림 ----------
    def _load_alerts(self) -> list[dict]:
        if self._alerts_path.exists():
            return json.loads(self._alerts_path.read_text(encoding="utf-8"))
        return []

    def _save_alerts(self, alerts: list[dict]) -> None:
        self._alerts_path.write_text(json.dumps(alerts, ensure_ascii=False, indent=2), encoding="utf-8")

    def add_alert(self, currency: str, condition: str, rate: float, note: str = "") -> dict:
        if condition not in ("above", "below"):
            raise ValueError("condition 은 above 또는 below")
        alert = {"id": uuid.uuid4().hex[:8], "currency": currency.upper(), "condition": condition,
                 "rate": float(rate), "note": note, "active": True, "triggered_at": None}
        alerts = self._load_alerts() + [alert]
        self._save_alerts(alerts)
        return alert

    def list_alerts(self) -> list[dict]:
        return self._load_alerts()

    def remove_alert(self, alert_id: str) -> bool:
        alerts = self._load_alerts()
        kept = [a for a in alerts if a["id"] != alert_id]
        self._save_alerts(kept)
        return len(kept) != len(alerts)

    def check_alerts(self) -> list[dict]:
        """활성 알림을 점검하고, 발동된 알림은 비활성화한 뒤 반환."""
        alerts = self._load_alerts()
        active = [a for a in alerts if a["active"]]
        if not active:
            return []
        spot = self.spot(sorted({a["currency"] for a in active}))
        fired = []
        for a in active:
            q = spot.get(a["currency"])
            if not q:
                continue
            hit = q["rate"] >= a["rate"] if a["condition"] == "above" else q["rate"] <= a["rate"]
            if hit:
                a["active"] = False
                a["triggered_at"] = datetime.now().isoformat(timespec="seconds")
                fired.append({**a, "current_rate": q["rate"], "source": q["source"]})
        self._save_alerts(alerts)
        return fired

    def reactivate_alerts(self, alert_ids: list[str]) -> None:
        """알림 전송에 실패했을 때 다음 점검에서 다시 발동되도록 되돌린다."""
        alerts = self._load_alerts()
        for a in alerts:
            if a["id"] in alert_ids:
                a["active"], a["triggered_at"] = True, None
        self._save_alerts(alerts)

    def limit_breach(self) -> dict | None:
        """VaR 가 손실한도 대비 var_warn_pct 이상이면 VaR 결과를, 아니면 None."""
        cfg = self.config
        if not cfg.get("loss_limit_krw") or not cfg.get("var_warn_pct"):
            return None
        v = self.var()
        if v.get("var_to_limit_pct", 0) >= cfg["var_warn_pct"]:
            return v
        return None

    # ---------- 리포트 ----------
    def report_summary(self) -> dict:
        """리포트에 들어가는 계산 결과 묶음 (마크다운 리포트, Slack 요약 공용)."""
        exp = self.exposure_report()
        if "by_currency" not in exp:
            return {"exposure": exp}
        return {"exposure": exp, "var": self.var(), "stress": self.stress(), "recommend": self.recommend()}

    def build_report(self, summary: dict | None = None) -> str:
        """계산 결과만으로 만드는 정형 리포트(마크다운). LLM 없이도 동작."""
        cfg = self.config
        summary = summary or self.report_summary()
        lines = [f"# {cfg['company']} 외환 리스크 리포트", f"작성일: {date.today().isoformat()}", ""]
        exp = summary["exposure"]
        if "by_currency" not in exp:
            return "\n".join(lines + [exp["message"]])
        lines += ["## 1. 통화별 순노출", "",
                  "| 통화 | 유입 | 유출 | 헤지 | 헤지 후 순노출 | 현물환율 | 원화 환산 |",
                  "|---|---:|---:|---:|---:|---:|---:|"]
        for c, d in exp["by_currency"].items():
            lines.append(f"| {c} | {d['inflow']:,.0f} | {d['outflow']:,.0f} | {d['hedged']:,.0f} | "
                         f"{d['net_after_hedge']:,.0f} | {d['spot'] or '-'} | {d['net_after_hedge_krw'] or 0:,.0f} |")
        lines += ["", f"환율 출처: {_fmt_sources(exp['rate_sources'])}", ""]

        v = summary["var"]
        if "historical_var_krw" in v:
            lines += ["## 2. VaR", "",
                      f"- 신뢰수준 {v['confidence']:.0%}, 보유기간 {v['horizon_days']}영업일",
                      f"- 역사적 VaR: **{v['historical_var_krw']:,}원** / 모수적 VaR: {v['parametric_var_krw']:,}원",
                      f"- Expected Shortfall: {v['expected_shortfall_krw']:,}원",
                      f"- 데이터: {_fmt_sources(v['data_sources'])} ({v['observations']}일)"]
            if "var_to_limit_pct" in v:
                lines.append(f"- 손실한도 대비 VaR: {v['var_to_limit_pct']}%")
            lines.append("")

        lines += ["## 3. 스트레스 테스트", "", "| 시나리오 | 원화 손익 |", "|---|---:|"]
        for s in summary["stress"]:
            lines.append(f"| {s['scenario']} | {s['pnl_krw']:,.0f} |")
        lines.append("")

        rec = summary["recommend"]
        lines += [f"## 4. 헤지 제안 (정책: {rec['policy_label']})", "",
                  "| 통화 | 만기 | 순노출 | 기존 헤지 | 목표비율 | 추가 필요 | 조치 |",
                  "|---|---|---:|---:|---:|---:|---|"]
        for a in rec["actions"]:
            lines.append(f"| {a['currency']} | {a['bucket']} | {a['net_exposure_fc']:,.0f} | {a['existing_hedge_fc']:,.0f} | "
                         f"{a['target_ratio']:.0%} | {a['additional_fc']:,.0f} | {a['action']} ({a['status']}) |")
        lines.append("")

        alerts = [a for a in self.list_alerts() if a["active"]]
        if alerts:
            lines += ["## 5. 활성 환율 알림", ""]
            lines += [f"- {a['currency']} {'≥' if a['condition'] == 'above' else '≤'} {a['rate']:,} {a['note']}" for a in alerts]
        lines += ["", "> 본 리포트의 가격·위험 수치는 추정치이며 투자 권유가 아닙니다. 실제 거래 전 거래은행 호가를 확인하세요."]
        return "\n".join(lines)

    @staticmethod
    def type_labels() -> dict:
        return TYPE_LABELS
