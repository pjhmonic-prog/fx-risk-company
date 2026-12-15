"""외화 포지션(환노출) 및 기존 헤지 계약 저장소.

부호 규칙: 외화 유입(+) / 외화 유출(-)
- receivable(매출채권), deposit(외화예금), forecast_sales(예정 수출대금) → +
- payable(매입채무), loan(외화차입금), forecast_purchase(예정 수입대금) → -
헤지: sell = 외화 매도 계약(수출기업 선물환 매도) → 노출 감소 효과 -, buy = 외화 매입 → +
"""

from __future__ import annotations

import csv
import json
import uuid
from dataclasses import asdict, dataclass, field
from datetime import date
from pathlib import Path

INFLOW = {"receivable", "deposit", "forecast_sales"}
OUTFLOW = {"payable", "loan", "forecast_purchase"}
EXPOSURE_TYPES = INFLOW | OUTFLOW
TYPE_LABELS = {
    "receivable": "매출채권", "deposit": "외화예금", "forecast_sales": "예정 수출대금",
    "payable": "매입채무", "loan": "외화차입금", "forecast_purchase": "예정 수입대금",
}
BUCKETS = [(30, "1개월 이내"), (90, "1~3개월"), (180, "3~6개월"), (365, "6~12개월")]
LAST_BUCKET = "1년 초과"


def bucket_for(due: str | None, today: date | None = None) -> str:
    if not due:
        return "만기 없음"
    days = (date.fromisoformat(due) - (today or date.today())).days
    if days < 0:
        return "만기 경과"
    for limit, label in BUCKETS:
        if days <= limit:
            return label
    return LAST_BUCKET


@dataclass
class Exposure:
    type: str
    currency: str
    amount: float  # 항상 양수로 저장, 부호는 type 으로 결정
    due_date: str | None = None
    counterparty: str = ""
    note: str = ""
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:8])

    def __post_init__(self):
        if self.type not in EXPOSURE_TYPES:
            raise ValueError(f"알 수 없는 유형 '{self.type}'. 가능: {sorted(EXPOSURE_TYPES)}")
        self.currency = self.currency.upper()
        self.amount = abs(float(self.amount))
        if self.due_date:
            date.fromisoformat(self.due_date)

    @property
    def signed(self) -> float:
        return self.amount if self.type in INFLOW else -self.amount


@dataclass
class Hedge:
    instrument: str  # forward / option / fx_insurance
    direction: str  # sell | buy (외화 기준)
    currency: str
    amount: float
    rate: float  # 계약환율 / 행사가
    maturity: str
    note: str = ""
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:8])

    def __post_init__(self):
        if self.direction not in ("sell", "buy"):
            raise ValueError("direction 은 sell 또는 buy")
        self.currency = self.currency.upper()
        self.amount = abs(float(self.amount))
        date.fromisoformat(self.maturity)

    @property
    def signed(self) -> float:
        return -self.amount if self.direction == "sell" else self.amount


class Portfolio:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.exposures: list[Exposure] = []
        self.hedges: list[Hedge] = []
        if self.path.exists():
            data = json.loads(self.path.read_text(encoding="utf-8"))
            self.exposures = [Exposure(**e) for e in data.get("exposures", [])]
            self.hedges = [Hedge(**h) for h in data.get("hedges", [])]

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        data = {
            "exposures": [asdict(e) for e in self.exposures],
            "hedges": [asdict(h) for h in self.hedges],
        }
        self.path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    def add_exposure(self, **kw) -> Exposure:
        e = Exposure(**kw)
        self.exposures.append(e)
        self.save()
        return e

    def add_hedge(self, **kw) -> Hedge:
        h = Hedge(**kw)
        self.hedges.append(h)
        self.save()
        return h

    def remove(self, item_id: str) -> bool:
        n = len(self.exposures) + len(self.hedges)
        self.exposures = [e for e in self.exposures if e.id != item_id]
        self.hedges = [h for h in self.hedges if h.id != item_id]
        changed = n != len(self.exposures) + len(self.hedges)
        if changed:
            self.save()
        return changed

    def import_csv(self, csv_path: str | Path) -> int:
        """열: type,currency,amount,due_date,counterparty,note"""
        count = 0
        with open(csv_path, encoding="utf-8-sig") as f:
            for row in csv.DictReader(f):
                row = {k.strip(): (v or "").strip() for k, v in row.items() if k}
                self.exposures.append(Exposure(
                    type=row["type"], currency=row["currency"], amount=float(row["amount"].replace(",", "")),
                    due_date=row.get("due_date") or None, counterparty=row.get("counterparty", ""),
                    note=row.get("note", ""),
                ))
                count += 1
        self.save()
        return count

    def currencies(self) -> list[str]:
        return sorted({e.currency for e in self.exposures} | {h.currency for h in self.hedges})

    def net_exposure(self, today: date | None = None) -> dict:
        """통화별 총유입/총유출/헤지/순노출, 만기 버킷별 순노출."""
        out: dict[str, dict] = {}
        for c in self.currencies():
            out[c] = {"inflow": 0.0, "outflow": 0.0, "gross_net": 0.0, "hedged": 0.0,
                      "net_after_hedge": 0.0, "by_bucket": {}}
        for e in self.exposures:
            d = out[e.currency]
            d["inflow" if e.signed > 0 else "outflow"] += e.amount
            d["gross_net"] += e.signed
            b = bucket_for(e.due_date, today)
            d["by_bucket"][b] = d["by_bucket"].get(b, 0.0) + e.signed
        for h in self.hedges:
            d = out[h.currency]
            d["hedged"] += h.signed
            b = bucket_for(h.maturity, today)
            d["by_bucket"][b] = d["by_bucket"].get(b, 0.0) + h.signed
        for d in out.values():
            d["net_after_hedge"] = d["gross_net"] + d["hedged"]
            # 자연헤지 비율: 유입·유출 중 서로 상쇄되는 비중
            gross = max(d["inflow"], d["outflow"])
            d["natural_hedge_ratio"] = round(min(d["inflow"], d["outflow"]) / gross, 4) if gross else 0.0
            # 헤지 비율: 순노출 대비 반대방향 헤지 비중
            d["hedge_ratio"] = (round(-d["hedged"] / d["gross_net"], 4) + 0.0 if d["gross_net"] else 0.0)
        return out
