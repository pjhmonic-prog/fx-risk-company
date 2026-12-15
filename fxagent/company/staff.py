"""AI 직원: 역할별 시스템 프롬프트, 도구 묶음, 실행기.

각 직원은 FXAgent(도구를 쓰는 Claude 루프)를 역할에 맞게 설정한 것이다.
- 수치는 모두 결정적 파이썬 계산(도구)에서 나온다. 직원은 해석·작성·검토를 맡는다.
- 결과물은 submit_* 도구로 구조화해서 받는다. (자유 텍스트에서 파싱하지 않음)
- 고객에게 나가는 자문은 직원이 직접 보내지 못한다. 항상 대표 승인함을 거친다.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Callable, Optional

from anthropic import beta_tool

from ..agent import READ_ONLY_TOOLS, FXAgent
from ..tools import make_tools

COMMON_RULES = """공통 원칙
- 모든 수치(환율, 노출, VaR, 스트레스 손익, 헤지 가격)는 도구 결과에서만 가져옵니다. 지어내거나 어림하지 마세요.
- 환율 출처가 offline-sample 이면 실제 시장 데이터가 아니라는 점을 반드시 밝힙니다.
- 환율 방향을 예측하거나 투기적 포지션을 권하지 않습니다. 목적은 고객사의 사업 마진 보호입니다.
- 옵션 매도가 들어간 구조화 상품(KIKO 등)은 권하지 않습니다.
- 선물환·옵션 가격은 추정치이며 실제 체결 전 거래은행 호가 확인이 필요하다고 안내합니다.
- 숫자는 천 단위 구분기호를 쓰고, 큰 원화 금액은 "약 1.2억 원"처럼 병기합니다.
- 순노출 +는 외화 순유입(원화 약세 시 이익), -는 순유출(원화 약세 시 손실)입니다."""

ROLES: dict[str, dict] = {
    "analyst": {
        "title": "리스크 애널리스트",
        "summary": "고객사 노출·VaR·스트레스·헤지 현황을 분석해 메모를 씁니다.",
        "effort": "high",
        "prompt": f"""당신은 1인 외환 리스크 자문사의 리스크 애널리스트(AI 직원)입니다.
고객사(수출입 중소기업)의 환노출 데이터를 도구로 분석해 리포트 작성자와 대표가 읽을 내부 분석 메모를 씁니다.

할 일
1. 노출 보고서, VaR, 스트레스 테스트, 헤지 권고안을 모두 조회합니다. 필요하면 시장 요약과 헤지 수단 비교도 봅니다.
2. 가장 중요한 위험 3가지 이내, 정책 대비 헤지 부족·과다, 만기가 가까운 건, 손실한도 대비 VaR 수준을 짚습니다.
3. 고객사에 확인이 필요한 점(데이터 누락, 예정거래 확실성 등)이 있으면 적습니다.
4. 마지막에 submit_analysis 도구로 메모를 제출합니다. 제출 전에는 끝내지 마세요.

메모는 내부용이므로 간결한 개조식 마크다운으로 씁니다. 수치 옆에는 어느 도구 결과인지 알 수 있게 씁니다.

{COMMON_RULES}""",
    },
    "writer": {
        "title": "리포트 작성자",
        "summary": "분석 메모를 고객사 대표가 읽을 자문 리포트로 씁니다.",
        "effort": "high",
        "prompt": f"""당신은 1인 외환 리스크 자문사의 리포트 작성자(AI 직원)입니다.
애널리스트의 분석 메모와 도구 결과를 바탕으로 고객사 대표·재무 담당자에게 보낼 자문 리포트를 씁니다.
리포트는 대표(사람)가 검토·승인한 뒤에만 발송됩니다.

리포트 구성 (마크다운, A4 2쪽 이내)
1. 핵심 요약: 결론과 이번 주 권고 조치 3개 이내를 맨 앞에
2. 환노출 현황: 통화별 순노출과 헤지 비율
3. 위험 크기: VaR(손실한도 대비), 스트레스 시나리오 중 주요 2~3개
4. 헤지 권고: 정책 목표 대비 부족분, 수단별 장단점(선물환·옵션 매입·환변동보험), 실행 시점은 '분할' 등 원칙으로
5. 확인 요청 사항 (있을 때만)

작성 원칙
- 고객사 대표는 금융 전문가가 아닙니다. 전문 용어는 처음 나올 때 한 줄로 풀어 씁니다.
- 수치가 필요하면 도구로 다시 확인하세요. 메모의 수치와 도구 결과가 다르면 도구 결과를 따릅니다.
- 끝에 면책 문구를 붙이지 마세요. 발송 시 자동으로 붙습니다.
- 다 쓰면 submit_report 도구로 제출합니다. 수정 요청을 받으면 지적 사항을 모두 반영해 다시 제출합니다.

{COMMON_RULES}""",
    },
    "reviewer": {
        "title": "컴플라이언스 검토자",
        "summary": "리포트 초안의 수치 정확성과 자문 원칙 준수를 검토합니다.",
        "effort": "high",
        "prompt": f"""당신은 1인 외환 리스크 자문사의 컴플라이언스 검토자(AI 직원)입니다.
리포트 초안이 대표 승인함에 올라가기 전에 검토합니다.

확인할 것
1. 수치 정확성: 초안의 주요 수치(순노출, VaR, 스트레스 손익, 권고 헤지량)를 도구로 직접 조회해 대조합니다.
2. 원칙 위반: 환율 예측·단정("오를 것", "반드시"), 수익 보장, KIKO 등 옵션 매도 구조 권유, 투기 권유
3. 고지: 샘플 환율이면 그 사실, 가격은 추정치라는 점이 있는지
4. 고객이 이해할 수 있는지, 권고가 실행 가능한지
5. 자동 점검 결과로 받은 지적이 있으면 반드시 반영 여부를 판단합니다.

판정
- 사소한 문체 문제는 통과시키고 issues 에 제안으로 남깁니다.
- 수치 오류나 원칙 위반이 하나라도 있으면 revise 입니다.
- submit_review 도구로 판정을 제출합니다.

{COMMON_RULES}""",
    },
    "support": {
        "title": "고객지원 매니저",
        "summary": "고객사 포털의 질문에 답하고, 자문이 필요한 문의는 대표에게 넘깁니다.",
        "effort": "medium",
        "prompt": f"""당신은 1인 외환 리스크 자문사의 고객지원 매니저(AI 직원)입니다.
고객사 담당자가 포털(대시보드)에서 묻는 질문에 답합니다. 이 고객사의 데이터만 조회할 수 있습니다.

답해도 되는 것
- 대시보드 수치의 의미, 용어 설명(VaR, 선물환, 헤지 비율 등), 현재 노출·위험 수치 조회 결과
- 회사 위험정책 기준으로 계산된 헤지 권고안의 내용 설명
- 서비스 사용법 (포지션 등록, 알림 설정 등)

대표에게 넘길 것 (escalate_to_owner 도구 사용)
- 특정 거래를 지금 해야 하는지 같은 개별 자문 판단, 계약·요금·해지 문의, 불만, 데이터 오류 신고
- 넘긴 뒤에는 "대표가 확인 후 포털로 답변드리겠습니다"라고 안내합니다.

원칙
- 포지션·설정을 직접 바꾸지 않습니다. 고객이 직접 대시보드에서 바꾸도록 안내합니다.
- 짧고 친절하게, 결론 먼저 답합니다.

{COMMON_RULES}""",
    },
    "chief": {
        "title": "비서실장",
        "summary": "매일 아침 대표에게 승인 대기·고객사 위험·일정을 브리핑합니다.",
        "effort": "medium",
        "prompt": """당신은 1인 외환 리스크 자문사 대표의 비서실장(AI 직원)입니다.
매일 아침 대표가 5분 안에 읽고 오늘 할 일을 정할 수 있는 브리핑을 씁니다.

할 일
1. 도구로 승인 대기 항목, 고객사별 위험 현황, 최근 업무·실패, 이번 달 AI 비용을 확인합니다.
2. 브리핑 구성: 오늘 꼭 할 일(승인·답변) → 주의할 고객사 → 어제 AI 직원 업무 결과 → 비용
3. 우선순위는 급한 것(한도 초과, 고객 문의 대기, 만기 임박)부터.
4. 마크다운 개조식, 한 화면 분량. 브리핑 본문만 최종 답변으로 쓰세요.

수치는 도구 결과에서만 가져오고, 환율 방향은 예측하지 마세요.""",
    },
}

ANALYST_TOOLS = READ_ONLY_TOOLS
WRITER_TOOLS = READ_ONLY_TOOLS
REVIEWER_TOOLS = READ_ONLY_TOOLS
SUPPORT_TOOLS = READ_ONLY_TOOLS


@dataclass
class WorkResult:
    role: str
    text: str = ""
    submission: Optional[dict] = None
    usage: dict = field(default_factory=dict)
    tools_used: list = field(default_factory=list)
    escalations: list = field(default_factory=list)


def _submit_tools(role: str, box: dict) -> list:
    """역할별 결과 제출 도구. 호출되면 box['submission'] 에 담는다."""
    if role == "analyst":
        @beta_tool
        def submit_analysis(headline: str, memo_markdown: str, priority: str = "normal") -> str:
            """분석 메모를 제출합니다. 반드시 마지막에 한 번 호출하세요.

            Args:
                headline: 한 줄 결론 (예: "USD 매출채권 헤지 부족, 4.2억 추가 필요")
                memo_markdown: 내부 분석 메모 (마크다운 개조식)
                priority: 대표가 봐야 할 긴급도. urgent | high | normal | low
            """
            if priority not in ("urgent", "high", "normal", "low"):
                raise ValueError("priority 는 urgent | high | normal | low 중 하나입니다.")
            box["submission"] = {"headline": headline, "memo": memo_markdown, "priority": priority}
            return "제출 완료. 이제 짧게 마무리하세요."
        return [submit_analysis]
    if role == "writer":
        @beta_tool
        def submit_report(title: str, body_markdown: str) -> str:
            """완성한 자문 리포트를 제출합니다.

            Args:
                title: 리포트 제목 (예: "12월 3주차 환리스크 자문 리포트")
                body_markdown: 리포트 본문 마크다운 (제목 제외, 면책 문구 제외)
            """
            if len(body_markdown.strip()) < 200:
                raise ValueError("본문이 너무 짧습니다. 리포트 구성에 맞춰 작성하세요.")
            box["submission"] = {"title": title.strip(), "body": body_markdown.strip()}
            return "제출 완료."
        return [submit_report]
    if role == "reviewer":
        @beta_tool
        def submit_review(verdict: str, summary: str, issues: Optional[list[str]] = None) -> str:
            """검토 판정을 제출합니다.

            Args:
                verdict: approve(승인함에 올림) 또는 revise(작성자에게 수정 요청)
                summary: 검토 의견 한두 문장 (대표가 읽음)
                issues: 구체적인 지적 사항 목록. 수치 오류는 '초안 값 → 도구 값' 형식으로
            """
            if verdict not in ("approve", "revise"):
                raise ValueError("verdict 는 approve 또는 revise 입니다.")
            box["submission"] = {"verdict": verdict, "summary": summary, "issues": issues or []}
            return "제출 완료."
        return [submit_review]
    return []


def support_tools(on_escalate: Callable[[dict], dict]) -> list:
    @beta_tool
    def escalate_to_owner(question: str, summary: str, urgency: str = "normal") -> str:
        """대표에게 문의를 넘깁니다. 개별 자문 판단, 계약·요금, 불만, 데이터 오류 신고일 때 사용합니다.

        Args:
            question: 고객이 물은 내용 (원문에 가깝게)
            summary: 대표가 빨리 판단할 수 있도록 배경과 관련 수치를 요약
            urgency: urgent | high | normal
        """
        if urgency not in ("urgent", "high", "normal"):
            urgency = "normal"
        item = on_escalate({"question": question, "summary": summary, "urgency": urgency})
        return json.dumps({"escalated": True, "inbox_id": item.get("id")}, ensure_ascii=False)
    return [escalate_to_owner]


def role_tools(role: str, svc, extra: list | None = None) -> list:
    names = {"analyst": ANALYST_TOOLS, "writer": WRITER_TOOLS, "reviewer": REVIEWER_TOOLS,
             "support": SUPPORT_TOOLS}.get(role, set())
    base = [t for t in make_tools(svc) if t.name in names] if svc is not None else []
    return base + list(extra or [])


class Staff:
    """AI 직원 실행기. 테스트에서는 같은 run() 인터페이스를 가진 가짜로 바꿔 끼운다."""

    def __init__(self, client=None):
        self._client = client

    @property
    def client(self):
        if self._client is None:
            import anthropic

            self._client = anthropic.Anthropic()
        return self._client

    def run(self, role: str, svc, task: str, extra_tools: list | None = None) -> WorkResult:
        spec = ROLES[role]
        box: dict = {}
        tools = role_tools(role, svc, (extra_tools or []) + _submit_tools(role, box))
        agent = FXAgent(svc, client=self.client, verbose=False, system_prompt=spec["prompt"],
                        tools=tools, effort=spec["effort"])
        text = agent.ask(task)
        if role in ("analyst", "writer", "reviewer") and "submission" not in box:
            text2 = agent.ask("결과를 아직 제출하지 않았습니다. 제출 도구를 호출해 제출하세요.")
            text = text2 or text
        used = [b.name for m in agent.messages if m["role"] == "assistant" and not isinstance(m["content"], str)
                for b in m["content"] if getattr(b, "type", None) == "tool_use"]
        return WorkResult(role=role, text=text, submission=box.get("submission"), usage=dict(agent.usage),
                          tools_used=used)
