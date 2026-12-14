# reverse_engineer 하니스

대상(파일 경로 또는 URL)을 정적 분석해 "관찰(OBSERVED) / 추론(INFERRED) / 모름(UNKNOWN)"을 분리한 보고서를 만든다.
모든 결론은 증거 원장의 ID(`ev_N`)로 인용해야 하고, 코드 단계(`evidence_gate`)가 그것을 검사한다.

## 이 저장소만으로는 동작하지 않는다

하니스 정의(`harness.yaml`)와 프롬프트(`prompts/analysis.txt`)만 이 저장소에 있다.
실제 분석 도구는 사용자 홈의 외부 경로에 별도로 설치해야 한다.

| 필요한 것 | 위치 | 용도 |
|---|---|---|
| 분석 래퍼 `nova_re.py` + 전용 가상환경 | `~/.nova/re-tools/` | triage / ledger / digest 명령 |
| 정적 분석 도구들(ghidra, jadx, ilspy, wabt, webcrack, angr, floss, lief 등) | `~/.nova/re-tools/` 아래 | 대상 유형별 라우팅 |
| .NET 6 런타임 | `~/.nova/re-tools/dotnet` (`DOTNET_ROOT`) | ILSpy |
| 작업 디렉터리 | `~/workspace/nova_re/` | Ghidra 가 점(.)으로 시작하는 경로를 거부하므로 숨김 폴더 밖에 둔다 |

도구는 sudo 없이 사용자 영역에만 설치한다(약 14GB). 설치본이 없으면 첫 단계(`triage`)가
`ERROR: ~/.nova/re-tools 미설치` 한 줄을 내고 즉시 종료 코드 3으로 실패한다(분석을 흉내 내지 않는다).

## 실행 입력

- `NOVA_CTX_ARTIFACT` (필수): 분석 대상 경로 또는 URL
- `NOVA_CTX_QUESTION` (선택): 역설계로 답하려는 질문

## 설계 원칙

- 대상을 실행하지 않는다(정적 분석만). 메타데이터가 없으면 "없음"이 아니라 UNKNOWN이다.
- 정적 diff는 원인의 후보이지 증명이 아니다.
- `evidence_gate`가 (1) 원장에 없는 증거 ID 인용, (2) 증거 ID 없는 OBSERVED 줄, (3) 필수 절 누락을 잡는다.
  통과하지 못하면 `GATE_FAIL` 이유가 보고서에 남는다.
