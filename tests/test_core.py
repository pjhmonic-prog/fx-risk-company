import json
import math
from datetime import date, timedelta

import pytest

from fxagent import hedging, rates, risk
from fxagent.portfolio import Portfolio, bucket_for
from fxagent.service import FXService

TODAY = date(2026, 9, 23)


def d(n):
    return (TODAY + timedelta(days=n)).isoformat()


@pytest.fixture
def svc(tmp_path):
    return FXService(tmp_path, provider=rates.RateProvider(offline=True))


# ---------- rates ----------
def test_parse_exim_handles_100_unit_quotes():
    rows = [
        {"result": 1, "cur_unit": "USD", "deal_bas_r": "1,385.5"},
        {"result": 1, "cur_unit": "JPY(100)", "deal_bas_r": "935.12"},
        {"result": 1, "cur_unit": "IDR(100)", "deal_bas_r": "8.5"},
        {"result": 4, "cur_unit": "EUR", "deal_bas_r": "1,500"},
    ]
    out = rates._parse_exim(rows)
    assert out["USD"] == 1385.5
    assert out["JPY"] == pytest.approx(9.3512)
    assert out["IDR"] == pytest.approx(0.085)
    assert "EUR" not in out


def test_provider_falls_back_exim_then_frankfurter_then_sample(monkeypatch):
    def fake_get(url):
        if "koreaexim" in url:
            if "20260923" in url:
                return []  # 오늘 데이터 없음 → 전일로
            return [{"result": 1, "cur_unit": "USD", "deal_bas_r": "1,390.0"}]
        if "base=EUR" in url:
            return {"date": "2026-09-22", "rates": {"KRW": 1511.0}}
        raise OSError("blocked")

    monkeypatch.setattr(rates, "_get_json", fake_get)
    monkeypatch.setattr(rates, "date", type("D", (), {"today": staticmethod(lambda: TODAY)}))
    p = rates.RateProvider(exim_key="k", offline=False)
    q = p.spot(["USD", "EUR", "JPY"])
    assert (q["USD"].source, q["USD"].rate, q["USD"].as_of) == ("koreaexim", 1390.0, "2026-09-22")
    assert (q["EUR"].source, q["EUR"].rate) == ("frankfurter", 1511.0)
    assert q["JPY"].source == "offline-sample"
    assert any("frankfurter JPY" in e for e in p.errors)


def test_sample_history_is_deterministic_and_ends_at_spot():
    a = rates.sample_history("USD", 365)
    b = rates.sample_history("USD", 365)
    assert a == b
    assert a[-1][1] == rates.SAMPLE_SPOT["USD"]
    assert len(a) > 200


# ---------- portfolio ----------
def test_buckets():
    assert bucket_for(d(10), TODAY) == "1개월 이내"
    assert bucket_for(d(60), TODAY) == "1~3개월"
    assert bucket_for(d(400), TODAY) == "1년 초과"
    assert bucket_for(d(-1), TODAY) == "만기 경과"
    assert bucket_for(None, TODAY) == "만기 없음"


def test_net_exposure_signs_and_ratios(tmp_path):
    pf = Portfolio(tmp_path / "p.json")
    pf.add_exposure(type="receivable", currency="usd", amount=1000, due_date=d(20))
    pf.add_exposure(type="payable", currency="USD", amount=400, due_date=d(20))
    pf.add_hedge(instrument="forward", direction="sell", currency="USD", amount=300, rate=1380, maturity=d(20))
    n = pf.net_exposure(TODAY)["USD"]
    assert n["gross_net"] == 600
    assert n["net_after_hedge"] == 300
    assert n["natural_hedge_ratio"] == 0.4
    assert n["hedge_ratio"] == 0.5
    # 저장 후 재로딩
    assert Portfolio(tmp_path / "p.json").net_exposure(TODAY)["USD"]["net_after_hedge"] == 300


def test_invalid_exposure_type_rejected(tmp_path):
    with pytest.raises(ValueError):
        Portfolio(tmp_path / "p.json").add_exposure(type="bogus", currency="USD", amount=1)


def test_import_csv(tmp_path):
    f = tmp_path / "x.csv"
    f.write_text("type,currency,amount,due_date,counterparty,note\nreceivable,USD,\"1,000\",2026-12-01,A,\n"
                 "deposit,EUR,50,,,\n", encoding="utf-8")
    pf = Portfolio(tmp_path / "p.json")
    assert pf.import_csv(f) == 2
    assert pf.exposures[0].amount == 1000 and pf.exposures[1].due_date is None


# ---------- hedging ----------
def test_forward_rate_interest_parity():
    # 원화 금리 < 달러 금리 → 선물환 디스카운트
    f = hedging.forward_rate(1400, 0.025, 0.04, 365)
    assert f == pytest.approx(1400 * 1.025 / 1.04)
    assert f < 1400


def test_gk_put_call_parity():
    s, k, rd, rf, v, days = 1400, 1390, 0.025, 0.04, 0.09, 90
    t = days / 365
    c = hedging.gk_option(s, k, rd, rf, v, days, "call")
    p = hedging.gk_option(s, k, rd, rf, v, days, "put")
    assert c - p == pytest.approx(s * math.exp(-rf * t) - k * math.exp(-rd * t), rel=1e-9)
    assert c > 0 and p > 0


def test_compare_instruments_exporter_floor():
    r = hedging.compare_instruments("USD", 100_000, "receive", 1400, 90, 0.025, 0.04, 0.09)
    assert r["forward"]["rate"] < r["forward"]["mid_rate"]  # 수출기업은 비드
    worst = r["scenario_payoff"][0]  # 환율 10% 하락
    assert worst["forward_krw"] > worst["unhedged_krw"]
    assert worst["option_krw"] > worst["unhedged_krw"]
    best = r["scenario_payoff"][-1]
    assert best["option_krw"] > best["forward_krw"]  # 옵션은 상승 이익 유지


def test_recommend_hedge_amounts(tmp_path):
    pf = Portfolio(tmp_path / "p.json")
    pf.add_exposure(type="receivable", currency="USD", amount=1000, due_date=d(20))
    pf.add_hedge(instrument="forward", direction="sell", currency="USD", amount=200, rate=1380, maturity=d(20))
    pf.add_exposure(type="payable", currency="JPY", amount=5000, due_date=d(60))
    pf.add_exposure(type="receivable", currency="EUR", amount=100, due_date=d(20))
    pf.add_hedge(instrument="forward", direction="sell", currency="EUR", amount=90, rate=1500, maturity=d(20))
    acts = {a["currency"]: a for a in hedging.recommend(pf, "moderate", TODAY)["actions"]}
    assert acts["USD"]["additional_fc"] == 400  # 60% × 1000 − 200
    assert acts["USD"]["action"] == "외화 매도 헤지"
    assert acts["JPY"]["additional_fc"] == -3000
    assert acts["JPY"]["action"] == "외화 매입 헤지"
    assert acts["EUR"]["status"].startswith("과다 헤지")


# ---------- risk ----------
def test_var_matches_single_currency_normal():
    hist = {"USD": rates.sample_history("USD", 730)}
    res = risk.compute_var({"USD": 1e9}, hist, 0.95, 1)
    daily_sd = res["annual_volatility"]["USD"] / math.sqrt(252)
    assert res["parametric_var_krw"] == pytest.approx(1.6449 * 1e9 * daily_sd, rel=0.01)
    assert 0.7 < res["historical_var_krw"] / res["parametric_var_krw"] < 1.3
    assert res["expected_shortfall_krw"] > res["historical_var_krw"]


def test_var_short_position_symmetric():
    hist = {"USD": rates.sample_history("USD", 730)}
    long_ = risk.compute_var({"USD": 1e9}, hist, 0.95, 20)
    short = risk.compute_var({"USD": -1e9}, hist, 0.95, 20)
    assert long_["parametric_var_krw"] == short["parametric_var_krw"]


def test_stress_test_direction():
    out = {s["scenario"]: s["pnl_krw"] for s in risk.stress_test({"USD": 1000, "JPY": -100_000},
                                                                 {"USD": 1400, "JPY": 9.0})}
    assert out["원화 약세 10%"] == round(1000 * 1400 * 0.1) + round(-100_000 * 9 * 0.1)
    assert out["엔화 급락 (엔저 심화)"] == round(-100_000 * 9 * -0.15)


# ---------- service ----------
def test_alerts_fire_once(svc):
    svc.add_alert("USD", "above", 1000, "test")
    svc.add_alert("USD", "below", 1000)
    fired = svc.check_alerts()
    assert len(fired) == 1 and fired[0]["condition"] == "above"
    assert svc.check_alerts() == []


def test_update_config_merges_and_validates(svc):
    cfg = svc.update_config({"budget_rates": {"usd": 1350}, "loss_limit_krw": 5e7})
    assert cfg["budget_rates"] == {"USD": 1350}
    assert svc.config["interest_rates"]["KRW"] == 0.025
    with pytest.raises(ValueError):
        svc.update_config({"nope": 1})


def test_report_end_to_end(svc):
    svc.portfolio.add_exposure(type="receivable", currency="USD", amount=500_000, due_date=d(30))
    svc.portfolio.add_exposure(type="payable", currency="JPY", amount=20_000_000, due_date=d(60))
    rep = svc.build_report()
    for section in ("통화별 순노출", "VaR", "스트레스 테스트", "헤지 제안"):
        assert section in rep
    assert "offline-sample" in rep


def test_tools_have_valid_schemas(svc):
    from fxagent.tools import make_tools

    tools = make_tools(svc)
    names = [t.name for t in tools]
    assert len(names) == len(set(names)) == 15
    for t in tools:
        spec = t.to_dict()
        assert spec["description"] and spec["input_schema"]["type"] == "object"
    by = {t.name: t for t in tools}
    out = json.loads(by["add_exposure"].call({"type": "receivable", "currency": "USD", "amount": 10}))
    assert out["added"]["currency"] == "USD"
    assert json.loads(by["manage_alert"].call({"action": "add"}))["error"]
