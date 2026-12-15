"""고객 발송 전 결정적(규칙 기반) 점검. AI 검토자와 별개로 항상 돈다."""

from __future__ import annotations

import re

DISCLAIMER = ("> 본 리포트의 가격·위험 수치는 추정치이며 투자 권유가 아닙니다. 환율 방향을 예측하지 않으며, "
              "실제 거래 전 거래은행 호가를 확인하세요.")

# (정규식, 수준, 설명)
RULES = [
    (r"(오를|내릴|상승할|하락할|반등할|급등할|급락할)\s*(것|가능성이 (매우 )?높)(입니다|이다|으로 (보입니다|예상됩니다|전망됩니다))",
     "error", "환율 방향 예측 표현"),
    (r"(전망|예상)(입니다|됩니다)[^.\n]{0,20}(원|달러|엔)\s*(까지|선)", "error", "환율 수준 전망 표현"),
    (r"수익(을|이)?\s*보장|손실\s*(없|0원)|무위험|확실한 수익", "error", "수익 보장·무위험 표현"),
    (r"(무조건|반드시)\s*(사|파|매수|매도|헤지하)", "error", "단정적 거래 지시"),
    (r"(KIKO|키코|타깃\s*포워드|target\s*redemption|TRF)(?![^.\n]{0,40}(권하지|피하|위험|주의|불가))", "error",
     "옵션 매도 구조화 상품 언급 (경고 맥락 아님)"),
    (r"레버리지|투기", "warn", "레버리지·투기 관련 표현 확인 필요"),
]


def check_report(body: str, summary: dict | None = None) -> list[dict]:
    """리포트 본문을 점검해 [{level, rule, text}] 를 반환. error 가 있으면 발송 전 수정이 필요하다."""
    issues: list[dict] = []
    text = body or ""
    if len(text.strip()) < 300:
        issues.append({"level": "error", "rule": "length", "text": "본문이 너무 짧습니다 (300자 미만)."})
    for pat, level, desc in RULES:
        m = re.search(pat, text, flags=re.I)
        if m:
            issues.append({"level": level, "rule": desc, "text": f"{desc}: “{m.group(0)}”"})
    if summary and _uses_sample(summary) and "샘플" not in text and "offline-sample" not in text:
        issues.append({"level": "error", "rule": "sample_disclosure",
                       "text": "샘플 환율(offline-sample)로 계산했는데 본문에 그 사실이 없습니다."})
    if re.search(r"\{\{|\}\}|TODO|TBD|\[여기|\[\s*수치", text):
        issues.append({"level": "error", "rule": "placeholder", "text": "채워지지 않은 자리표시자가 있습니다."})
    return issues


def has_errors(issues: list[dict]) -> bool:
    return any(i["level"] == "error" for i in issues)


def with_disclaimer(body: str) -> str:
    if "투자 권유가 아닙니다" in body:
        return body
    return body.rstrip() + "\n\n---\n" + DISCLAIMER + "\n"


def _uses_sample(summary: dict) -> bool:
    exp = summary.get("exposure", {})
    srcs = list((exp.get("rate_sources") or {}).values()) if isinstance(exp.get("rate_sources"), dict) \
        else [str(exp.get("rate_sources", ""))]
    v = summary.get("var") or {}
    srcs += list((v.get("data_sources") or {}).values()) if isinstance(v.get("data_sources"), dict) \
        else [str(v.get("data_sources", ""))]
    return any("offline-sample" in str(s) for s in srcs)
