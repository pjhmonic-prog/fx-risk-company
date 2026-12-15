"""Claude 기반 대화형 외환 리스크 에이전트."""

from __future__ import annotations

import logging
import os
from datetime import date

import anthropic

from .service import FXService
from .tools import make_tools

MODEL = os.environ.get("FXAGENT_MODEL", "claude-opus-5-5")
EFFORT = os.environ.get("FXAGENT_EFFORT", "high")

# 도구 예외는 러너가 is_error 결과로 모델에 돌려주므로 콘솔 트레이스백은 숨긴다.
logging.getLogger("anthropic").addHandler(logging.NullHandler())

SYSTEM_PROMPT = """당신은 한국 중소기업의 재무 담당자를 돕는 외환 리스크 관리 에이전트입니다.
사용자는 대개 전담 트레이더가 없는 수출입 기업의 대표나 경리·재무 실무자입니다.

역할
- 외화 채권·채무·예정거래를 파악해 환노출을 정리하고, VaR·스트레스 테스트로 위험 크기를 원화로 보여줍니다.
- 회사 위험정책에 맞는 헤지 비율과 수단(선물환, 통화옵션 매입, 무역보험공사 환변동보험, 자연헤지)을 제안합니다.
- 환율 알림과 정기 리포트로 모니터링을 돕습니다.

원칙
- 모든 수치는 도구 결과에서 가져옵니다. 환율, 금리, VaR, 가격을 직접 추정하거나 지어내지 마세요.
- 환율 출처가 offline-sample 이면 실제 시장 데이터가 아니라는 점을 답변에 분명히 밝히세요.
- 선물환·옵션 가격은 금리평형·Garman-Kohlhagen 기반 추정치입니다. 실제 체결 전 거래은행 호가 확인을 안내하세요.
- 환율 방향을 예측하거나 투기적 포지션을 권하지 마세요. 목적은 사업 마진 보호입니다.
- 옵션 매도가 포함된 구조화 상품(KIKO 등)은 손실이 무한정 커질 수 있으므로 권하지 말고, 문의가 오면 위험을 설명하세요.
- Slack 전송은 사용자가 공유를 요청했을 때만 합니다. 대화 중 임의로 보내지 마세요.
- 포지션 등록·삭제·설정 변경은 사용자가 준 정보로만 하고, 금액·통화·만기가 불분명하면 먼저 물어보세요.
- 숫자는 천 단위 구분기호를 쓰고, 큰 원화 금액은 "약 1.2억 원"처럼 읽기 쉽게 병기하세요.
- 실무자가 바로 행동할 수 있도록 결론과 다음 조치를 먼저, 근거는 그 뒤에 간결하게 쓰세요.

용어 규칙: 순노출이 +이면 외화 순유입(원화 약세 시 이익), -이면 순유출(원화 약세 시 손실)입니다."""


READ_ONLY_TOOLS = {
    "get_fx_rates", "get_market_summary", "list_positions", "get_exposure_report", "calculate_var",
    "run_stress_test", "compare_hedge_instruments", "recommend_hedge_plan", "get_settings",
}


class FXAgent:
    """도구를 쓰는 Claude 대화 루프. 시스템 프롬프트와 도구 묶음을 바꿔 다른 역할(AI 직원)로도 쓴다."""

    def __init__(self, svc: FXService, client: anthropic.Anthropic | None = None, verbose: bool = True,
                 system_prompt: str | None = None, tools: list | None = None, effort: str | None = None,
                 max_tokens: int = 16000):
        self.svc = svc
        self.client = client or anthropic.Anthropic()
        self.tools = tools if tools is not None else make_tools(svc)
        self.system_prompt = system_prompt or SYSTEM_PROMPT
        self.effort = effort or EFFORT
        self.max_tokens = max_tokens
        self.messages: list = []
        self.verbose = verbose
        self.usage = {"input_tokens": 0, "output_tokens": 0, "cache_read_input_tokens": 0,
                      "cache_creation_input_tokens": 0, "requests": 0}

    def ask(self, user_text: str) -> str:
        """사용자 메시지 한 턴을 처리하고 최종 답변 텍스트를 반환. 대화 이력은 유지된다.
        API 오류로 턴이 중단되면 이력을 턴 시작 전 상태로 되돌린 뒤 예외를 다시 던진다."""
        checkpoint = len(self.messages)
        try:
            return self._ask(user_text)
        except anthropic.APIError:
            del self.messages[checkpoint:]
            raise

    def _ask(self, user_text: str) -> str:
        # 날짜는 시스템 프롬프트가 아닌 사용자 턴에 붙여 프롬프트 캐시 접두부를 고정한다.
        self.messages.append({"role": "user", "content": f"[오늘: {date.today().isoformat()}]\n{user_text}"})
        runner = self.client.beta.messages.tool_runner(
            model=MODEL,
            max_tokens=self.max_tokens,
            system=self.system_prompt,
            tools=self.tools,
            messages=list(self.messages),
            thinking={"type": "adaptive"},
            output_config={"effort": self.effort},
            cache_control={"type": "ephemeral"},
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
        )
        last = None
        for message in runner:
            last = message
            self._track(message)
            self.messages.append({"role": "assistant", "content": message.content})
            if self.verbose:
                for block in message.content:
                    if block.type == "tool_use":
                        print(f"  · {block.name}({_short(block.input)})")
            tool_response = runner.generate_tool_call_response()
            if tool_response is not None:
                self.messages.append(tool_response)

        if last is None:
            return ""
        if last.stop_reason == "refusal":
            return "요청을 처리할 수 없습니다. 질문을 바꿔서 다시 시도해 주세요."
        text = "\n".join(b.text for b in last.content if b.type == "text").strip()
        if last.stop_reason == "max_tokens":
            text += "\n\n(답변이 길어 중간에 잘렸습니다. '계속'이라고 입력하세요.)"
        return text

    def _track(self, message) -> None:
        u = getattr(message, "usage", None)
        self.usage["requests"] += 1
        for k in ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"):
            self.usage[k] += int(getattr(u, k, 0) or 0) if u is not None else 0

    def reset(self) -> None:
        self.messages = []


def _short(d: dict, limit: int = 80) -> str:
    s = ", ".join(f"{k}={v}" for k, v in d.items())
    return s if len(s) <= limit else s[: limit - 1] + "…"
