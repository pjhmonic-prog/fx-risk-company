# 외환 리스크 관리 에이전트 (중소기업용)

수출입 중소기업의 재무 담당자가 환노출을 파악하고, 위험을 원화로 측정하고, 헤지 계획을 세울 수 있게 돕는 Claude 기반 에이전트입니다. 터미널 대화, 웹 대시보드, Slack 알림으로 쓸 수 있고, AI 직원과 대표 승인함으로 여러 고객사를 맡는 1인 자문사 운영 도구(`fxcompany`)도 들어 있습니다.

```
나> 다음 달 들어올 달러 85만 불, 40일 뒤 나갈 원자재 대금 40만 불 등록해줘. 거래처는 Acme, 원자재 공급사.
  · add_exposure(type=receivable, currency=USD, amount=850000, due_date=2026-10-18, …)
  · add_exposure(type=payable, currency=USD, amount=400000, due_date=2026-11-02, …)
나> 지금 우리 환리스크가 한도 대비 어느 정도야? 헤지를 얼마나 더 해야 해?
  · calculate_var()
  · recommend_hedge_plan()
에이전트> 결론: 20영업일 95% VaR는 약 0.9억 원으로 월 손실한도(1억 원)의 90%입니다. …
```

## 기능

| 영역 | 내용 |
|---|---|
| 환노출 집계 | 매출채권·매입채무·외화예금·외화차입금·예정 수출입대금을 통화별·만기 버킷별(1개월/3개월/6개월/12개월)로 집계합니다. 기존 헤지를 반영한 순노출, 자연헤지 비율, 사업계획 환율 대비 손익을 계산합니다. |
| 리스크 측정 | 모수적 VaR와 역사적 VaR(20일 중첩 수익률), Expected Shortfall, 통화별 단독 VaR와 분산효과, 상관계수를 계산합니다. 스트레스 테스트는 원화 ±5/10%, 2008형, 2022형, 엔저, 위안화 절하 시나리오와 사용자 정의 시나리오를 지원합니다. |
| 헤지 제안 | 선물환(금리평형), 통화옵션 매입(Garman-Kohlhagen), 무역보험공사 환변동보험의 추정가를 비교하고, 만기 환율 ±10% 구간별 원화 결과를 보여줍니다. 위험정책(보수/중립/적극)별 목표 헤지비율에 맞춰 추가로 필요한 헤지량을 계산합니다. |
| 모니터링 | 환율 알림(이상/이하)을 걸 수 있고, `check-alerts`는 cron에서 쓰기 쉽게 알림이 발동하면 종료코드 2를 반환합니다. 주간 리포트(마크다운)를 만들 수 있고, `--ai`를 붙이면 Claude가 경영진 요약을 덧붙입니다. |

**설계 원칙:** 수치 계산은 모두 결정적인 파이썬 코드(`risk.py`, `hedging.py`)가 수행합니다. Claude는 도구를 골라 호출하고, 결과를 해석·설명하고, 대화로 정보를 받아 등록하는 역할만 합니다. 시스템 프롬프트에서 수치를 지어내지 말 것, 환율 방향을 예측하지 말 것, KIKO처럼 옵션 매도가 들어간 구조를 권하지 말 것을 지시합니다.

## 설치

```bash
pip install -e ".[dev]"
export ANTHROPIC_API_KEY=sk-ant-...        # 대화형 에이전트 / report --ai 에 필요
export KOREAEXIM_API_KEY=...               # 선택: 한국수출입은행 현재환율 API 인증키
export SLACK_WEBHOOK_URL=https://hooks.slack.com/services/...   # 선택: Slack 알림
```

### 환율 데이터 소스 (자동 폴백)

1. **한국수출입은행 현재환율 API**: 매매기준율이며 `KOREAEXIM_API_KEY`가 필요합니다. 수출입은행 Open API 사이트에서 인증키를 발급받습니다. 주말·공휴일과 오전 11시 이전에는 데이터가 없어서 최근 영업일로 거슬러 올라가 조회합니다. `JPY(100)`처럼 100단위로 오는 호가는 1단위로 환산합니다.
2. **Frankfurter**: ECB 기준이고 키가 필요 없습니다. 현물과 과거 시계열(VaR용)을 가져옵니다.
3. **오프라인 샘플**: 네트워크가 막혔을 때 쓰는 재현 가능한 합성 데이터입니다. 결과에 `offline-sample`로 표시되고, 에이전트도 실데이터가 아니라고 밝히도록 지시되어 있습니다. `FXAGENT_OFFLINE=1`로 강제할 수 있습니다.

## 사용법

```bash
fxagent demo                      # 예시 포지션·헤지·알림 불러오기 (처음 둘러볼 때)
fxagent import data/sample_exposures.csv   # 엑셀에서 내보낸 CSV로 일괄 등록
fxagent chat                      # 대화형 에이전트
fxagent report -o reports/weekly.md        # 정형 리포트 (API 키 불필요)
fxagent report --ai -o reports/weekly.md   # + Claude 요약·권장조치
fxagent check-alerts              # 알림 점검 (발동 시 exit 2)
fxagent check-alerts --slack      # + 발동 알림·한도 경고를 Slack 으로
fxagent report --ai --slack       # 리포트 요약을 Slack 으로
fxagent slack-test                # 웹훅 연결 확인
fxagent web                       # 웹 대시보드 → http://localhost:8765
```

CSV 열: `type,currency,amount,due_date,counterparty,note`
`type` 값: `receivable`, `payable`, `deposit`, `loan`, `forecast_sales`, `forecast_purchase`

## 웹 대시보드

```bash
fxagent web                  # http://localhost:8765 (이 컴퓨터에서만 접속 가능)
fxagent web --port 9000
```

한 화면에서 다음을 보고 관리할 수 있습니다. 추가 설치는 필요 없습니다(파이썬 표준 라이브러리 서버, 외부 CDN 없음).

- **핵심 지표:** 헤지 후 순노출 합계, VaR와 손실한도 대비 게이지(경고 기준·한도 초과 시 아이콘과 문구로 표시), 최악 스트레스 시나리오, 추가 헤지 필요 건수
- **차트:** 통화별 순노출, 스트레스 시나리오별 손익, 통화별 환율 추이(사업계획 환율·알림 기준선 표시), 만기 구간별 순노출. 마우스를 올리면 상세 수치가 나옵니다.
- **헤지 제안:** 위험정책을 바꿔 가며 추가 헤지량 비교
- **헤지 수단 비교:** 통화·금액·만기를 넣으면 선물환·옵션·환변동보험 추정가와 만기 환율별 원화 결과 표
- **관리:** 포지션·헤지 계약·환율 알림 추가/삭제, 알림 즉시 점검, 설정 변경, Slack으로 요약 보내기
- **AI에게 묻기:** 오른쪽 아래 버튼으로 에이전트와 대화합니다. 서버를 `ANTHROPIC_API_KEY`와 함께 실행해야 합니다. 에이전트가 포지션을 바꾸면 대시보드가 자동으로 새로고침됩니다.

라이트/다크 모드와 모바일 화면을 지원합니다. 샘플 환율로 계산 중이면 화면 상단에 경고가 뜹니다.

**다른 PC에서 접속하려면** 토큰을 설정하고 주소를 지정하세요. 토큰 없이 외부 주소로는 열리지 않습니다.

```bash
export FXAGENT_WEB_TOKEN=$(python3 -c "import secrets; print(secrets.token_urlsafe(24))")
fxagent web --host 0.0.0.0
# 접속: http://<서버IP>:8765/?token=<토큰>
```

이 경우 통신이 암호화되지 않으므로 사내망에서만 쓰거나, 외부에 노출할 때는 HTTPS 리버스 프록시(nginx, Caddy 등) 뒤에 두세요. 사용자별 계정·권한 관리는 아직 없습니다.

## Slack 알림

1. Slack 앱 관리 화면(api.slack.com/apps)에서 앱을 만들고 **Incoming Webhooks**를 켠 뒤, 알림 받을 채널을 골라 웹훅 URL을 발급받습니다.
2. `SLACK_WEBHOOK_URL` 환경변수에 넣고 `fxagent slack-test`로 확인합니다. 웹훅 URL은 비밀값이라 설정 파일에는 저장하지 않습니다.
3. 선택: `SLACK_MENTION="<!channel>"` 또는 `"<@U012ABCDEF>"`를 설정하면 환율 알림과 한도 경고에 멘션이 붙습니다. 리포트에는 붙지 않습니다.

| 보내는 것 | 명령 | 내용 |
|---|---|---|
| 환율 알림 | `check-alerts --slack` | 발동한 알림의 현재 환율, 기준 환율, 메모 |
| 한도 경고 | `check-alerts --slack` | VaR가 손실한도의 `var_warn_pct`(기본 80%) 이상일 때. `loss_limit_krw`를 설정해야 동작합니다 |
| 리포트 요약 | `report --slack` | 통화별 순노출, VaR, 최악 시나리오, 필요한 헤지 조치. `--ai`를 붙이면 Claude 요약도 들어갑니다 |
| 대화 중 공유 | 에이전트에 "슬랙에 공유해줘" | `send_slack_message` 도구. 사용자가 요청할 때만 보내도록 지시되어 있습니다 |

- 발동한 환율 알림은 한 번만 보내고 비활성화합니다.
- Slack 전송에 실패하면 알림을 다시 활성화하고 종료코드 1을 반환합니다. 다음 점검 때 다시 전송을 시도합니다.
- 한도 경고는 조건이 유지되는 동안 점검할 때마다 보냅니다.
- 샘플 환율로 계산한 경우에는 메시지에 그렇다고 표시됩니다.

cron 예시 (평일 11:30 알림 점검, 월요일 08:00 주간 리포트):

```cron
30 11 * * 1-5  cd /opt/fx && fxagent check-alerts --slack
0 8 * * 1      cd /opt/fx && fxagent report --ai --slack -o reports/$(date +\%F).md
```

cron에는 로그인 셸의 환경변수가 전달되지 않으므로 `SLACK_WEBHOOK_URL` 등은 crontab 상단이나 래퍼 스크립트에서 설정하세요.

### 대화 예시

- "엔화 결제 4,500만 엔이 55일 뒤에 있는데 선물환이랑 옵션 중 뭐가 나아?"
- "사업계획 환율은 달러 1,350원, 월 손실한도는 1억 원으로 설정해줘"
- "원화가 8% 강세가 되면 손익이 어떻게 돼?"
- "달러가 1,420원 넘으면 알려줘. 선물환 매도 늘릴 거야"
- "보수적 정책으로 바꾸면 헤지를 얼마나 더 해야 해?"

## 1인 회사 운영: AI 직원 + 대표 승인함

이 도구를 서비스로 팔 때 쓰는 운영 계층입니다. 대표 한 명이 여러 고객사를 맡고, 반복 업무는 AI 직원이 처리합니다.

- **SaaS:** 고객사마다 전용 포털(위 웹 대시보드)을 줍니다. 고객사는 자기 데이터만 볼 수 있습니다.
- **자문 (프로 요금제):** AI 직원이 자문 리포트를 쓰고 검토합니다. **대표가 승인해야만** 고객에게 나갑니다.

| AI 직원 | 하는 일 | 도구 |
|---|---|---|
| 리스크 애널리스트 | 노출·VaR·스트레스·헤지 현황 분석 메모 | 조회 전용 9개 + 메모 제출 |
| 리포트 작성자 | 메모를 고객용 자문 리포트로 작성, 검토 지적·대표 피드백 반영 재작성 | 조회 전용 + 리포트 제출 |
| 컴플라이언스 검토자 | 수치를 도구로 다시 조회해 대조, 예측·보장·KIKO 권유 등 원칙 위반 확인 | 조회 전용 + 판정 제출 |
| 고객지원 매니저 | 포털 'AI에게 묻기' 응대. 개별 자문·계약·불만은 대표에게 이관 | 조회 전용 + 대표 이관 |
| 비서실장 | 매일 아침 승인 대기·주의 고객사·실패 업무·AI 비용 브리핑 | 회사 현황 조회 |

AI 직원은 포지션이나 설정을 바꾸지 못하고, 고객에게 직접 보내지도 못합니다. 모든 수치는 계산 엔진(도구)에서 나옵니다.

**자문 리포트 흐름**

```
애널리스트 메모 → 작성자 초안 → 규칙 점검 + 검토자 판정 ─(수정 요청, 최대 2회)→ 작성자 재작성
                                                 └→ 대표 승인함 → 승인: 포털 게시 + 고객 Slack 통보
                                                              → 반려+피드백: 작성자가 반영해 다시 올림
```

규칙 점검(`company/compliance.py`)은 AI와 별개로 항상 돕니다. 환율 방향 예측, 수익 보장, 옵션 매도 구조 권유, 샘플 데이터 미고지, 빈 자리표시자를 잡습니다. 오류가 남은 리포트는 승인 버튼으로 바로 나가지 않고 한 번 더 확인을 받습니다. 발송 시 면책 문구가 자동으로 붙습니다.

**업무 일정 (한국 시간)**

| 일정 | 기본값 | 하는 일 |
|---|---|---|
| 환율 알림·한도 점검 | 평일 9~18시 매시 05분 | 고객사 알림 발동 시 고객 Slack 통보, 손실한도 경고 시 프로 고객사 리포트 자동 작성 → 승인함 |
| 아침 브리핑 | 평일 08:30 | 비서실장 브리핑 → 승인함(+ 대표 Slack) |
| 주간 자문 리포트 | 월요일 07:00 | 프로 고객사 전체 리포트 작성 → 승인함 |

### 시작하기

```bash
fxcompany setup --name "환리스크랩" --owner "홍길동" --pro-fee 300000
fxcompany client add hanbit "한빛정밀" --plan pro --csv 한빛_포지션.csv --slack-env SLACK_WEBHOOK_HANBIT
#  → 포털 접속 토큰이 한 번만 표시됩니다. 고객에게 안전하게 전달하세요.
fxcompany web --scheduler     # 대표 콘솔 http://localhost:8800/admin?token=... / 고객 포털 /?token=<고객 토큰>
```

대표 콘솔에서 승인함 처리(본문 수정 후 승인, 피드백 반려), 고객사 추가·요금제 변경·토큰 재발급, 리포트 작성 지시, 일정 켜기/끄기·즉시 실행, AI 직원별 업무 횟수와 비용, 활동 로그를 볼 수 있습니다.

터미널로도 모두 할 수 있습니다.

```bash
fxcompany status                    # 고객사별 위험, 승인 대기, 월 매출, AI 비용
fxcompany report hanbit             # AI 직원에게 리포트 작성 지시
fxcompany inbox                     # 승인함
fxcompany show <항목ID>             # 본문·검토 의견·규칙 점검 결과
fxcompany approve <항목ID> [--edit 수정본.md]
fxcompany reject <항목ID> --feedback "엔화 권고를 더 구체적으로"
fxcompany reply <항목ID> "답변 내용"  # 고객 문의 답변
fxcompany schedule                  # 일정 보기 / enable·disable·set·run
```

웹 서버를 상시 띄우지 않는다면 cron 으로 `*/5 * * * * cd /opt/fx && fxcompany run-due` 를 돌리세요. 예정 시각이 지난 일정만 한 번씩 실행합니다.

**설정·보안 메모**
- 데이터는 `company/` 폴더(`--root`, `FXCOMPANY_ROOT`)에 고객사별로 나뉘어 저장됩니다. 포털 토큰은 해시만 저장합니다.
- 대표 토큰은 `FXCOMPANY_OWNER_TOKEN` 또는 처음 실행 때 만든 `company/.owner_token`(권한 600)입니다.
- 고객사 Slack 웹훅 주소는 설정 파일에 넣지 않고 환경변수 이름만 등록합니다(`--slack-env`). 대표용 브리핑은 `SLACK_WEBHOOK_URL`로 갑니다.
- `ANTHROPIC_API_KEY`가 없으면 AI 직원 없이 **정형 모드**로 돕니다: 계산 결과 표로 만든 리포트가 규칙 점검만 거쳐 승인함에 올라갑니다.
- AI 비용은 토큰 사용량 × 단가(`company.json`의 `ai_price_per_mtok`, `usd_krw`)로 추정합니다. 실제 청구액은 Anthropic 콘솔에서 확인하세요.
- 인터넷에 공개할 때는 HTTPS 리버스 프록시 뒤에 두세요. 결제·전자계약·고객 계정 관리는 포함되어 있지 않습니다.

## 설정 (`data/config.json`)

| 키 | 기본값 | 설명 |
|---|---|---|
| `risk_policy` | `moderate` | `conservative` / `moderate` / `aggressive` |
| `var_confidence`, `var_horizon_days` | 0.95, 20 | VaR 신뢰수준, 보유기간(영업일) |
| `loss_limit_krw` | 없음 | 환차손 한도. 설정하면 VaR 대비 비율을 표시합니다 |
| `var_warn_pct` | 80 | VaR가 한도의 이 비율(%) 이상이면 한도 경고를 보냅니다 |
| `budget_rates` | `{}` | 사업계획 환율 |
| `interest_rates` | 예시값 | **예시 가정값이므로 실제 사용 전에 최신 금리로 갱신하세요.** 선물환·옵션 추정에 쓰입니다 |
| `bank_spread`, `fx_insurance_fee` | 0.1%, 0.03% | 은행 스프레드, 환변동보험 보험료 가정 |

대화 중에 "설정 바꿔줘"라고 해도 되고(`update_settings` 도구), 파일을 직접 고쳐도 됩니다.

## 구조

```
fxagent/
  rates.py      환율 소스 (수출입은행 → Frankfurter → 오프라인 샘플)
  portfolio.py  포지션·헤지 저장소, 통화별/만기별 순노출
  risk.py       VaR, ES, 스트레스 테스트
  hedging.py    선물환·옵션·환변동보험 추정, 정책별 헤지 제안
  service.py    설정·알림·리포트 등 오케스트레이션
  notify.py     Slack 웹훅 전송과 메시지 템플릿
  tools.py      Claude 도구 15개 (@beta_tool)
  agent.py      Claude 도구 실행 루프 (대화 이력 유지)
  cli.py        명령행
  web.py        웹 대시보드 서버와 JSON API
  static/       대시보드 페이지 (index.html 한 파일)
  company/      1인 회사 운영 계층
    store.py      고객사·업무·승인함·일정·활동 로그 (파일 잠금 JSON)
    staff.py      AI 직원 역할·프롬프트·도구 묶음·실행기
    office.py     리포트 흐름, 승인·반려, 알림 점검, 브리핑, 고객지원
    compliance.py 발송 전 규칙 점검
    scheduler.py  업무 일정
    cli.py        fxcompany 명령
    web.py        대표 콘솔 + 고객사 포털 서버, static/admin.html
tests/          계산 로직, 에이전트 루프, Slack, 웹 API, 회사 운영 테스트 (로컬 스텁 서버)
```

- 모델: `claude-opus-5-5`(adaptive thinking, effort `high`). `FXAGENT_MODEL`, `FXAGENT_EFFORT` 환경변수로 바꿀 수 있습니다.
- 서버 측 refusal fallback(`fallbacks="default"`)을 켜 두었습니다. 안전 분류기가 요청을 거절하면 API가 대체 모델로 자동 재시도합니다.
- 시스템 프롬프트와 도구 정의는 고정하고 날짜는 사용자 메시지에 붙여서, 프롬프트 캐시 적중률을 유지합니다.

## 한계와 다음 단계

- 선물환·옵션 가격은 이론가 추정치이므로 실제 체결 전에 거래은행 호가를 반드시 확인해야 합니다. 환변동보험의 조건(대상 기업, 한도, 보험료)은 한국무역보험공사에 확인해야 합니다.
- 스트레스 시나리오의 2008형·2022형 수치는 대략적인 크기를 반영한 스타일화 값입니다.
- 확장 후보:
  - 알림 채널 추가 (카카오워크·이메일)
  - ERP·회계 데이터 자동 연동
  - 은행 선물환 호가 API 연동
  - 고객사 안 여러 사용자 계정·권한 (지금은 고객사당 토큰 하나)
  - 결제·세금계산서 연동, 고객 온보딩 자동화
  - AI 직원 결과물 품질 평가 세트 (실제 API로 검증한 적 없음 — 아래 참고)
- 이 저장소의 테스트는 Claude API·Slack·환율 API를 로컬 스텁과 샘플 데이터로 대신합니다. 실제 키로 AI 직원을 돌려 본 결과물은 운영 전에 대표가 직접 몇 차례 검토하세요.
