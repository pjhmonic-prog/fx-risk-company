"""환율 데이터 소스.

우선순위:
1. 한국수출입은행 현재환율 API (KOREAEXIM_API_KEY 필요) - 현물 매매기준율
2. Frankfurter (ECB 기준, 키 불필요) - 현물 + 과거 시계열
3. 오프라인 샘플 데이터 - 네트워크가 막혔을 때 데모/테스트용 (결과에 명시됨)

모든 환율은 "외화 1단위당 원화" (KRW per 1 unit) 로 통일한다.
수출입은행 API의 JPY(100), IDR(100) 같은 100단위 호가는 1단위로 환산한다.
"""

from __future__ import annotations

import json
import math
import os
import random
import threading
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import date, timedelta

EXIM_URL = "https://oapi.koreaexim.go.kr/site/program/financial/exchangeJSON"
FRANKFURTER_URL = os.environ.get("FRANKFURTER_URL", "https://api.frankfurter.dev/v1")
HTTP_TIMEOUT = 10

# 오프라인 샘플용 기준값 (KRW per 1 unit) 과 연 변동성
SAMPLE_SPOT = {
    "USD": 1385.0, "EUR": 1510.0, "JPY": 9.35, "CNY": 193.5,
    "GBP": 1805.0, "HKD": 177.5, "SGD": 1070.0, "VND": 0.0545, "AUD": 905.0,
}
SAMPLE_VOL = {
    "USD": 0.08, "EUR": 0.09, "JPY": 0.11, "CNY": 0.07,
    "GBP": 0.10, "HKD": 0.08, "SGD": 0.07, "VND": 0.08, "AUD": 0.12,
}


@dataclass
class Quote:
    currency: str
    rate: float  # KRW per 1 unit
    as_of: str
    source: str


def _get_json(url: str):
    req = urllib.request.Request(url, headers={"User-Agent": "fx-risk-agent/0.1"})
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _parse_exim(rows: list[dict]) -> dict[str, float]:
    out: dict[str, float] = {}
    for row in rows:
        if row.get("result") not in (1, "1", None):
            continue
        unit = row.get("cur_unit", "")
        raw = row.get("deal_bas_r", "").replace(",", "")
        if not unit or not raw:
            continue
        per = 1
        if "(100)" in unit:
            per = 100
            unit = unit.replace("(100)", "")
        out[unit.strip()] = float(raw) / per
    return out


class RateProvider:
    """환율 조회. 실패 시 다음 소스로 자동 폴백한다."""

    def __init__(self, exim_key: str | None = None, offline: bool | None = None,
                 spot_ttl: float = 0, history_ttl: float = 6 * 3600):
        self.exim_key = exim_key if exim_key is not None else os.environ.get("KOREAEXIM_API_KEY")
        self.offline = offline if offline is not None else os.environ.get("FXAGENT_OFFLINE") == "1"
        self.errors: list[str] = []
        # 웹 서버처럼 오래 떠 있는 프로세스에서 외부 API 호출을 줄이기 위한 TTL 캐시
        self.spot_ttl, self.history_ttl = spot_ttl, history_ttl
        self._cache: dict[tuple, tuple[float, object]] = {}
        self._lock = threading.Lock()

    def _cached(self, key: tuple, ttl: float, fn):
        if ttl <= 0:
            return fn()
        now = time.monotonic()
        with self._lock:
            hit = self._cache.get(key)
            if hit and now - hit[0] < ttl:
                return hit[1]
        value = fn()
        with self._lock:
            self._cache[key] = (now, value)
        return value

    # ---- 현물 ----
    def spot(self, currencies: list[str]) -> dict[str, Quote]:
        currencies = sorted({c.upper() for c in currencies})
        return dict(self._cached(("spot", tuple(currencies)), self.spot_ttl, lambda: self._spot(currencies)))

    def _spot(self, currencies: list[str]) -> dict[str, Quote]:
        result: dict[str, Quote] = {}
        if not self.offline and self.exim_key:
            result.update(self._spot_exim(currencies))
        missing = [c for c in currencies if c not in result]
        if missing and not self.offline:
            result.update(self._spot_frankfurter(missing))
        missing = [c for c in currencies if c not in result]
        for c in missing:
            if c in SAMPLE_SPOT:
                result[c] = Quote(c, SAMPLE_SPOT[c], date.today().isoformat(), "offline-sample")
        return result

    def _spot_exim(self, currencies: list[str]) -> dict[str, Quote]:
        # 주말/공휴일/11시 이전에는 빈 배열이 오므로 최근 영업일까지 거슬러 올라간다.
        day = date.today()
        for _ in range(7):
            q = urllib.parse.urlencode(
                {"authkey": self.exim_key, "searchdate": day.strftime("%Y%m%d"), "data": "AP01"}
            )
            try:
                rows = _get_json(f"{EXIM_URL}?{q}")
            except Exception as e:  # noqa: BLE001 - 어떤 실패든 다음 소스로 폴백
                self.errors.append(f"koreaexim: {e}")
                return {}
            rates = _parse_exim(rows or [])
            if rates:
                return {
                    c: Quote(c, rates[c], day.isoformat(), "koreaexim")
                    for c in currencies if c in rates
                }
            day -= timedelta(days=1)
        return {}

    def _spot_frankfurter(self, currencies: list[str]) -> dict[str, Quote]:
        out = {}
        for c in currencies:
            try:
                data = _get_json(f"{FRANKFURTER_URL}/latest?base={c}&symbols=KRW")
                out[c] = Quote(c, float(data["rates"]["KRW"]), data["date"], "frankfurter")
            except Exception as e:  # noqa: BLE001
                self.errors.append(f"frankfurter {c}: {e}")
        return out

    # ---- 과거 시계열 ----
    def history(self, currency: str, days: int = 365) -> tuple[list[tuple[str, float]], str]:
        """(날짜, KRW per unit) 오름차순 리스트와 소스명을 반환."""
        currency = currency.upper()
        return self._cached(("hist", currency, days), self.history_ttl, lambda: self._history(currency, days))

    def _history(self, currency: str, days: int) -> tuple[list[tuple[str, float]], str]:
        if not self.offline:
            start = (date.today() - timedelta(days=days)).isoformat()
            try:
                data = _get_json(f"{FRANKFURTER_URL}/{start}..?base={currency}&symbols=KRW")
                series = sorted((d, float(v["KRW"])) for d, v in data["rates"].items())
                if len(series) > 20:
                    return series, "frankfurter"
            except Exception as e:  # noqa: BLE001
                self.errors.append(f"frankfurter history {currency}: {e}")
        return sample_history(currency, days), "offline-sample"


def sample_history(currency: str, days: int = 365, seed: int = 7) -> list[tuple[str, float]]:
    """재현 가능한 GBM 샘플 시계열 (영업일 기준). 실데이터가 아님."""
    if currency not in SAMPLE_SPOT:
        raise ValueError(f"샘플 데이터가 없는 통화: {currency}")
    rng = random.Random(f"{seed}-{currency}")
    vol_d = SAMPLE_VOL[currency] / math.sqrt(252)
    # 마지막 값이 SAMPLE_SPOT 이 되도록 역방향으로 생성
    end = date.today()
    dates, d = [], end
    while len(dates) < int(days * 252 / 365):
        if d.weekday() < 5:
            dates.append(d)
        d -= timedelta(days=1)
    dates.reverse()
    rates = [SAMPLE_SPOT[currency]]
    for _ in range(len(dates) - 1):
        rates.append(rates[-1] / math.exp(rng.gauss(0, vol_d)))
    rates.reverse()
    return [(dt.isoformat(), r) for dt, r in zip(dates, rates)]
