#!/usr/bin/env python3
import os
"""
NOVA 하네스 체인 엔진 v3.0
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
노이반 확정 설계 원칙 (2026-05-29):
  1. 정방향은 순서 엄수 — DoD 통과 없이 다음 단계 이동 불가
  2. 역방향은 점프 허용 — 실패 단계에서 원인 단계로 직접 복귀
  3. LEARN 완료 = 한 라운드 완주 → 새 스프린트 자동 킥오프
  4. 보드 동적 등록 — boards.json으로 프로젝트별 관리

변경 이력:
  v2.0: on_done/on_fail 체인, 병목 감지, 자동 배정
  v3.0: DoD 게이트, 역방향 점프 로직, 동적 보드, 정방향 강제 검증
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
"""
import os as _os
from pathlib import Path as _Path
_HERMES_HOME = _os.environ.get("HERMES_HOME", str(_Path.home() / ".hermes"))

import json, re, subprocess, sys, time, os, fcntl, sqlite3
from datetime import datetime, timezone
from pathlib import Path

# ── 2단계(락 개선): 쓰기 연결 = nova_db.connect(role=write, busy_timeout 30s) / 모듈 없으면 기존 동작 ──
def _wconn(_p, **_k):
    try:
        import sys as _s, os as _o
        _s.path.insert(0, _o.path.expanduser("~/.hermes/bin"))
        import nova_db as _n
    except Exception:
        import sqlite3 as _q
        return _q.connect(_p, **_k)
    return _n.connect(_p, role="write")

# ── 단일 실행 보장 (brain_watcher ↔ autonomous_engine 동시 트리거 방지)
CHAIN_LOCK_FILE = "/tmp/nova_chain.lock"

# ============================================================
# 에이전트 → NOVA Harness 매핑
# ready 상태 태스크의 assignee가 이 맵에 있으면 harness 자동 실행
# ============================================================
HARNESS_AGENTS = {
    # 자율 지식 탐구
    "nova-research":    "research",
    "nova-autoplan":    "research",
    # 자율 코드 구현
    "nova-dev":         "code_implement",
    # 자율 코드 리뷰 (security+quality 병렬)
    "nova-review":      "code_review",
    # 자율 QA (pytest 실행 + LLM 분석)
    "nova-qa":          "qa",
    # 자율 GO/NO-GO 판정
    "nova-checkpoint":  "go_nogo",
    # 자율 보안 최종 승인 (OWASP 평가)
    "nova-cso":         "security_sign_off",
    # 자율 KPI 평가 (brain_health 기반)
    "nova-evaluator":   "kpi_evaluate",
    # 자율 배포 (NOVA_DEPLOY_CMD / DEPLOY_HEALTH_URL 기반)
    "nova-ship":        "ship",
    # 자율 카나리 모니터링 (CANARY_METRICS_CMD 기반)
    "nova-canary":      "canary",
    # 자율 헬스 모니터링 (brain.db health + DEPLOY_HEALTH_URL)
    "nova-health":      "health",
    # 자율 회고 (brain.db takes + health 기반)
    "nova-retro":       "retro",
    # 자율 지식 학습 (learn_engine + takes 패턴)
    "nova-learn":       "learn",
    # 자율 문서화 (코드 아티팩트 → API 문서 + 릴리즈 노트)
    "nova-document":    "document_gen",
    # 자율 문서 배포 + 루프 재진입 트리거
    "nova-document-release": "document_release",
    # 시스템 자가 감사 — 매 스프린트 완주 후 NOVA 코드베이스 무결성 점검
    # AUDIT_PASS: 정상 재진입 / AUDIT_ISSUES: 이슈 handoff로 다음 스프린트에 반영
    "nova-sysaudit":         "system_audit",
    # 자율 장애 조사 (5 Whys RCA) — CHAIN_FAIL 폴백 에이전트
    "nova-investigate":  "investigate",
    # ── superpowers 신규 harness ────────────────────────────────────
    # 완료 주장 전 신선한 검증 강제 (superpowers Iron Law)
    "nova-validator":    "verification_gate",
    # ── 사이드체인 에이전트 (5개) ──────────────────────────────
    "nova-marketing":    "go_nogo",           # 시장 가치 검증
    "nova-strategy":     "document_gen",      # 전략 문서
    "nova-careful":      "security_sign_off", # 위험 분석
    "nova-validator":    "qa",                # 통합 검증
    "nova-benchmark":    "kpi_evaluate",      # 성능 실측
    # 2026-09-11 근본배선: ASSIGN_RULES 전체 매칭 실패 시 auto_assign_agent()의
    # 최종 폴백(nova-investigate와 동일 패턴). 사람 요청을 역할풀(Ring2)
    # 적합도로 판단 후 nova-autoplan으로 handoff(harness 자체가 처리, 별도
    # CHAIN_DONE 불필요 -- team_router의 handoff_to_chain phase가 담당).
    "nova-router":       "team_router",
}

def _execute_harness_for_agent(agent: str, context: dict = None) -> bool:
    harness_name = HARNESS_AGENTS.get(agent)
    if not harness_name:
        return False
    # 2026-09-08 근본수정(결함#7) → 2026-09-09 리팩토링: router 태그 파싱을
    # nova/kernel/harness_routing.py로 단일화(공통 진실원). nova_orchestrator.py의
    # dispatch_agent()(정상 성공 경로)와 이 함수(예외 폴백 경로) 양쪽이 이제 동일
    # 함수를 호출하므로, 한쪽만 고치고 다른 쪽을 빠뜨리는 결함#7류 재발이
    # 구조적으로 불가능해졌다.
    try:
        import sys as _sys
        from pathlib import Path as _Path
        nova_src = _Path.home() / "nova"
        if str(nova_src) not in _sys.path:
            _sys.path.insert(0, str(nova_src))
        from nova.kernel.harness_routing import resolve_harness_for_agent
        harness_name = resolve_harness_for_agent(agent, harness_name, context)
    except Exception:
        # kernel import 실패 시 기존 인라인 로직으로 폴백(가용성 우선).
        if agent == "nova-dev" and context:
            title = str(context.get("topic", ""))
            m = re.search(r"\[router:[0-9a-f]+\]\s*(\[[^\]]*\])", title)
            if m:
                import ast
                try:
                    teams = ast.literal_eval(m.group(1))
                except Exception:
                    teams = []
                non_code_teams = {"team-planning", "team-analysis"}
                if teams and all(t in non_code_teams for t in teams):
                    harness_name = "document_gen"
    try:
        import sys as _sys
        from pathlib import Path as _Path
        nova_src   = _Path.home() / "nova"
        hermes_bin = _Path(os.environ.get("HERMES_HOME", str(_Path.home()/".hermes"))) / "bin"
        for p in (str(hermes_bin), str(nova_src)):
            if p not in _sys.path:
                _sys.path.insert(0, p)
        from nova.core.config import load_config
        from nova.core.harness import HarnessLoader
        from nova.core.orchestrator import Orchestrator
        nova_home = _Path(os.environ.get("NOVA_HOME", str(_Path.home()/".nova")))
        cfg = load_config(str(nova_home/"nova.yaml"))
        cfg.harnesses_dir = str(_Path(cfg.harnesses_dir).expanduser())
        cfg.workspace     = str(_Path(cfg.workspace).expanduser())
        loader  = HarnessLoader(cfg.harnesses_dir)
        harness = loader.load(harness_name)
        orch    = Orchestrator(cfg)
        ok      = orch.run(harness, context=context or {}, resume=False)
        log(f"  [HARNESS] {agent} → {harness_name}: {'OK' if ok else 'FAIL'}")
        # BUG-D3 수정: harness 성공 후 kb_sync로 brain.db 인덱싱 (BUG-NEW-2: returncode 체크 추가)
        if ok:
            hermes_home = _Path(os.environ.get("HERMES_HOME", str(_Path.home()/".hermes")))
            hermes_bin  = hermes_home / "bin"
            nova_src    = _Path.home() / "nova"
            # sqlite_vec가 설치된 python3 우선 (Hermes venv에는 sqlite_vec 없음 — agent_worker 동일 방식)
            for _py in ("/usr/bin/python3", "/usr/local/bin/python3", _sys.executable):
                if not _Path(_py).exists():
                    continue
                sync_r = subprocess.run(
                    [_py, str(hermes_bin / "nova_kb_sync.py")],
                    env={**os.environ,
                         "HERMES_HOME": str(hermes_home),
                         "NOVA_HOME":   str(nova_home),
                         "PYTHONPATH":  str(hermes_bin)+":"+str(nova_src)},
                    capture_output=True, text=True, timeout=120,
                )
                if sync_r.returncode == 0:
                    break
                if "sqlite_vec" not in sync_r.stderr:
                    log(f"  [kb_sync] FAIL rc={sync_r.returncode} {(sync_r.stderr or sync_r.stdout)[:80]}")
                    break
        return ok
    except Exception as e:
        log(f"  [HARNESS-ERR] {agent} → {e}")
        return False

# ============================================================
# 9단계 정방향 순서 (정방향 건너뛰기 절대 금지)
# ============================================================
STAGE_ORDER = [
    "nova-autoplan",     # 1-THINK/PLAN
    "nova-dev",          # 2-BUILD
    "nova-review",       # 3-REVIEW
    "nova-cso",          # 4-SECURITY
    "nova-qa",           # 5-QA
    "nova-ship",         # 6-SHIP
    "nova-checkpoint",   # 7-CHECKPOINT (GO/NO-GO)
    "nova-canary",       # 8-MONITOR (점진 배포)
    "nova-health",       # 8-MONITOR (헬스)
    "nova-evaluator",    # 8-MONITOR (KPI)
    "nova-retro",        # 9-LEARN
    "nova-learn",        # 9-LEARN
    "nova-document",     # POST-LEARN
    "nova-document-release",  # POST-LEARN
    "nova-sysaudit",          # SYSTEM-AUDIT — 매 라운드 완주 후 자가 점검
]

# ============================================================
# 정방향 체인 (on_done — DoD 통과 후만)
# ============================================================
CHAIN_DONE = {
    "nova-autoplan":          "nova-dev",
    # nova-dev → CHAIN_FORK로 이관 (review+cso 병렬 분기)
    # nova-review → CHAIN_FORK 이후 JOIN으로 합류 (nova-cso와 병렬)
    "nova-cso":               "nova-qa",   # JOIN fallback 역할 유지
    "nova-qa":                "nova-ship",
    "nova-ship":              "nova-checkpoint",
    "nova-checkpoint":        "nova-canary",   # 기본 체인 (CHAIN_FORK가 우선 적용)
    # canary/health/retro/document → JOIN 처리 (CHAIN_JOIN)
    # CHAIN_DONE에서 제거해 FORK 분기 에이전트가 독자적으로 다음 에이전트를 생성하지 않도록
    "nova-canary":            "",   # JOIN: canary+health 둘 다 완료 → evaluator
    "nova-health":            "",   # JOIN: 위와 동일
    "nova-evaluator":         "nova-retro",   # 기본 체인 (CHAIN_FORK가 우선)
    "nova-retro":             "",   # JOIN: retro+document 둘 다 완료 → document-release
    "nova-document":          "",   # JOIN: 위와 동일
    "nova-learn":             "nova-document",
    "nova-document-release":  "nova-sysaudit",  # ← 라운드 완주 → 시스템 감사 → 새 스프린트

    # 시스템 자가 감사: document-release 완료 후 시스템 상태 점검
    # AUDIT_PASS → nova-autoplan 재진입 (정상 스프린트)
    # AUDIT_ISSUES → nova-dev에 수정 지시 (시스템 버그 수정 스프린트)
    "nova-sysaudit":          "nova-autoplan",

    # 사이드 체인
    "nova-research":          "nova-strategy",
    "nova-marketing":         "nova-strategy",
    "nova-strategy":          "nova-autoplan",
    "nova-investigate":       "nova-dev",
    "nova-careful":           "nova-dev",
    "nova-validator":         "nova-ship",
    "nova-benchmark":         "nova-evaluator",
}

# ============================================================
# 병렬 분기 체인 — 한 에이전트 완료 시 여러 에이전트를 동시 생성
# 이 테이블에 있는 에이전트는 CHAIN_DONE 대신 CHAIN_FORK 사용
# ============================================================
CHAIN_FORK: dict[str, list[str]] = {
    # nova-dev 완료 → review + cso 동시 생성 (병렬 리뷰/보안 검증)
    "nova-dev":        ["nova-review", "nova-cso"],
    # nova-checkpoint 완료 → canary + health 동시 생성 (병렬 모니터링)
    "nova-checkpoint": ["nova-canary", "nova-health"],
    # nova-evaluator 완료 → retro + learn 병렬 생성
    # nova-learn 완료 → CHAIN_DONE("nova-document") → nova-document 생성
    # nova-retro + nova-document 완료 → JOIN → nova-document-release
    "nova-evaluator":  ["nova-retro", "nova-learn"],
}

# ============================================================
# CHAIN_JOIN — FORK 분기 합류 테이블
# {합류 에이전트: [반드시 완료돼야 할 에이전트 목록]}
# 이 목록의 에이전트가 모두 done 상태일 때만 합류 에이전트 생성
# ============================================================
CHAIN_JOIN: dict[str, list[str]] = {
    # review + cso 둘 다 완료 → nova-qa 합류
    "nova-qa":                ["nova-review", "nova-cso"],
    # canary + health 둘 다 완료 → evaluator 합류
    "nova-evaluator":         ["nova-canary", "nova-health"],
    # retro + document 둘 다 완료 → document-release 합류
    "nova-document-release":  ["nova-retro",  "nova-document"],
}

# ============================================================
# 역방향 점프 테이블
# 실패/DoD 미달 시 어느 단계로 돌아갈지 명시
# 규칙: 역방향만 허용. 정방향 건너뛰기 불가.
#       SECURITY/QA는 역방향 건너뛰기도 금지 (항상 통과 필수)
# ============================================================
BACKWARD_JUMP = {
    # (실패 에이전트): (점프 대상, 입구 조건)
    "nova-review":     ("nova-dev",      "REVIEW DoD 미달 — 코드 수정 후 REVIEW부터 재시작"),
    "nova-cso":        ("nova-dev",      "SECURITY CRITICAL 발견 — 패치 후 SECURITY부터 재시작"),
    "nova-qa":         ("nova-dev",      "QA 실패 — 버그 수정 후 SECURITY→QA 재통과 필수"),
    "nova-checkpoint": ("nova-cso",      "GO-NOGO 실패 — 보안/QA 재확인 후 CHECKPOINT 재시도"),
    "nova-canary":     ("nova-dev",      "Canary 이상 — 코드 롤백 후 전 단계 재순환"),
    "nova-health":     ("nova-dev",      "헬스 이상 — 긴급 패치 후 REVIEW부터 재시작"),
    "nova-evaluator":  ("nova-checkpoint", "KPI 미달 — 체크포인트로 돌아가 기준 재설정 후 전략 수정"),
    "nova-document":   ("nova-dev",      "문서 생성 실패 — 코드/API 수정 후 재시도"),
    "nova-ship":       ("nova-qa",         "배포 실패 — 코드/스크립트 수정 후 QA→SECURITY→CHECKPOINT 재통과 필수"),
    # ── 사이드체인 에이전트 역방향 ────────────────────────────────
    "nova-marketing":  ("nova-autoplan",  "시장 검증 실패 — 전략 수정된 후 재시도"),
    "nova-strategy":   ("nova-autoplan",  "전략 수립 실패 — 재기획 후 재시도"),
    "nova-careful":    ("nova-autoplan",  "위험 감지 — 기획 단계에서 순환 재실행"),
    "nova-validator":  ("nova-dev",       "검증 실패 — 코드 수정 후 재검증"),
    "nova-benchmark":  ("nova-dev",       "KPI 미달 — 코드 개선 후 재비교"),
}

# ============================================================
# DoD (Definition of Done) 게이트
# 각 에이전트가 done 선언 시 task body에서 검증
# ============================================================
DOD_REQUIRED_KEYWORDS = {
    "nova-dev": [
        "py_compile",      # 문법 오류 없음
        "IMPORT OK",       # 전체 import 성공
    ],
    "nova-review": [
        r"CRITICAL[=:\s]\s*0",  # 치명 이슈 없음 (=0 / : 0 / 공백 모두 허용)
        r"HIGH[=:\s]\s*0",      # 높음 이슈 없음
    ],
    "nova-cso": [
        "OWASP",                # OWASP 체크 수행
        r"CRITICAL[=:\s]\s*0",  # 보안 치명 이슈 없음
    ],
    "nova-qa": [
        "passed",               # 테스트 통과
        r"(?:failed:\s*0|0\s+failed)",  # pytest: '0 failed' / Jest: 'failed: 0' 모두 허용
    ],
    "nova-checkpoint": [
        # 판정 줄(마크다운 장식을 뗀 뒤 줄 머리가 GO/LGTM)만 인정한다. 그 앞에 NO-GO/BLOCK 판정 줄이 먼저 나오면 불인정.
        # (이전 정규식은 문서 어디에든 독립 단어 go 가 있으면 통과 -> "NO-GO — 지금은 go 할 수 없다" 가 GO 로 진행: 실측 6/6)
        r"(?m)\A(?:(?![\s#>*_`\-]*(?:no-go|block)(?![-a-z0-9_]))[^\n]*\n)*?[\s#>*_`\-]*(?:go|lgtm)(?![-a-z0-9_])",
    ],
    # BUG-NEW-3 수정: nova-evaluator DoD 추가 → BACKWARD_JUMP nova-checkpoint 발동 가능
    "nova-evaluator": [
        r"KPI_(?:PASS|FAIL)",   # kpi_evaluate harness 출력 키워드
    ],
    # nova-ship: ship harness write_dod_summary 출력 키워드
    "nova-ship": [
        "HTTP 200",     # 헬스체크 통과
        "deploy",       # 배포 수행
    ],
    # nova-canary: canary harness write_dod_summary 출력 키워드
    "nova-canary": [
        r"CANARY_(?:OK|ANOMALY)",   # canary 판정
    ],
    # nova-health: health harness write_dod_summary 출력 키워드
    "nova-health": [
        r"HEALTH_(?:OK|DEGRADED)",  # health 판정
    ],
    # nova-retro: generate_retro llm 출력 (report.md)
    "nova-retro": [
        r"(?:What Went Well|\ud68c\uace0|\uac1c\uc120)",  # 회고 키워드 (영/한)
    ],
    # nova-learn: write_learn_summary llm 출력
    "nova-learn": [
        r"(?:Knowledge|learn|\ud559\uc2b5)",              # 학습 키워드
    ],
    # nova-document: write_dod_summary 출력 키워드
    "nova-document": [
        "document",     # 문서화 수행
    ],
    # nova-document-release: write_loop_summary 출력 키워드
    "nova-document-release": [
        "release",      # 릴리즈 수행
        "complete",     # 루프 완결
    ],
    # nova-sysaudit: system_audit harness write_audit_summary 출력 키워드
    "nova-sysaudit": [
        "system_audit",   # 감사 수행
        r"AUDIT_(?:PASS|ISSUES)",  # 최종 판정 (PASS or ISSUES 모두 DoD 통과)
    ],
    # ── 사이드체인 에이전트 DoD ────────────────────────────────
    "nova-marketing":  [r"(?:GO|LGTM|PASS|reject|no-go)"],
    "nova-strategy":   ["document", "strategy"],
    "nova-careful":    ["OWASP", r"CRITICAL[=:\s]\s*0"],
    "nova-validator":  ["passed", r"(?:failed:\s*0|0\s+failed)"],
    "nova-benchmark":  [r"KPI_(?:PASS|FAIL)"],
}

# ============================================================
# on_fail 체인 (실패 시 → 역방향 점프 or nova-investigate)
# ============================================================
CHAIN_FAIL = {
    "nova-dev":               "nova-investigate",
    "nova-review":            "nova-dev",          # 역방향
    "nova-cso":               "nova-dev",          # 역방향
    "nova-qa":                "nova-dev",          # 역방향
    "nova-ship":              "nova-investigate",
    "nova-checkpoint":        "nova-cso",          # 역방향
    "nova-canary":            "nova-investigate",
    "nova-health":            "nova-investigate",
    "nova-evaluator":         "nova-investigate",
    "nova-retro":             "nova-investigate",
    "nova-learn":             "nova-investigate",
    "nova-document":          "nova-investigate",
    "nova-document-release":  "nova-investigate",
    "nova-sysaudit":          "nova-investigate",  # 감사 실패 → 5Whys 조사
    "nova-autoplan":          "nova-investigate",
    "nova-research":          "nova-investigate",
    "nova-marketing":         "nova-investigate",
    "nova-strategy":          "nova-investigate",
    "nova-benchmark":         "nova-investigate",
    "nova-validator":         "nova-investigate",
    "nova-careful":           "nova-investigate",
}

BOTTLENECK_SEC = 60 * 60  # 60분
LOOP_DEPTH_MAX = 10

# 2026-12-12: FORK 분기에서 DoD 미달이면 분기를 막고 일반 경로(역방향 점프)로 보낼 노드. 관찰(DOD-OBSERVE)로 미달 빈도를 본 뒤 노드별로 넓힌다.
# 현재는 체크포인트만(10월 이후 미달 1%). review/dev 는 미달 81%/49%(결과 800자 절단 포함)라 아직 넣지 않는다.
FORK_DOD_ENFORCE = {"nova-checkpoint"}
# 2026-12-12: dev 무작업(NO_TARGETS) 사이클을 canary/health 로 바로 보낸다. 문제 시 False 로 끄면 이전 동작.
NOOP_SKIP_ENABLED = True
# 2026-12-14: 무작업 사이클의 QA 증거 복원. NOOP-SKIP 이 QA 를 건너뛰어 `QA_DOD=NOOP_PASS`(kpi_evaluate 의 noop_clean 조건, 6시간 신선도)가
# 만들어지지 않았다(보관 QA 카드 NOOP_PASS 는 10-26~11-17 에만). dev(무작업) -> qa -> (NOOP_PASS 이면) canary+health 로 순차 진행한다.
# review/cso/ship/checkpoint 는 여전히 건너뛴다(체크포인트는 리뷰·QA 고정경로 산출물이 없으면 SCORE 25 NO-GO). 문제 시 False 로 끄면 이전 동작.
NOOP_QA_ENABLED = True

# ============================================================
# 동적 보드 관리
# ~/.hermes/kanban/nova_boards.json 에서 보드 목록 로드
# 없으면 기존 3개 앱 기본값 사용
# ============================================================
BOARDS_CONFIG = Path(os.environ.get("HERMES_HOME", str(Path.home() / ".hermes"))) / "kanban/nova_boards.json"

# PATH에 ~/.local/bin 추가 (hermes 명령이 여기에 있음 — subprocess 환경 보정)
_local_bin = str(Path.home() / ".local" / "bin")
if _local_bin not in os.environ.get("PATH", ""):
    os.environ["PATH"] = _local_bin + ":" + os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin")

def load_boards() -> list[str]:
    if BOARDS_CONFIG.exists():
        data = json.loads(BOARDS_CONFIG.read_text())
        return data.get("boards", [])
    # 기본값 (하위 호환)
    return ["saju-wellness", "mental-load", "senior-care"]


def load_chain_boards() -> list[str]:
    """STAGE_ORDER 실행체인(run_chain)을 적용할 board만 반환.
    2026-09-11 근본수정(실측 발견): load_boards()가 반환하는 전체
    board(nova-loop + team-* 역할풀 4개)에 run_chain()을 무차별
    적용해온 결과, team-planning/team-backend/team-qa에 STAGE_ORDER
    Fork/Join/Chain 카드가 137개 오염되어 있었다(팀보드는 Ring2
    참조저장소일 뿐 실행체인 대상이 아님 -- nova-agent-os-final-
    design-v2.md 원칙). nova_boards.json에 chain_boards 키가 있으면
    그것만 사용하고, 없으면 하위호환으로 boards 전체를 반환한다
    (chain_boards 키 자체가 없는 구버전 설정 파일 보호).
    """
    if BOARDS_CONFIG.exists():
        data = json.loads(BOARDS_CONFIG.read_text())
        if "chain_boards" in data:
            return data["chain_boards"]
        return data.get("boards", [])
    return ["saju-wellness", "mental-load", "senior-care"]


def register_board(board: str) -> bool:
    """새 보드를 nova_boards.json에 등록.
    A01 방어: board 이름에 경로 분리 문자 포함 시 거부.
    2026-09-13 근본수정(실측 발견): 이전 구현이 `data = {"boards": load_boards()}`로
    파일 전체를 새로 만들어 기존 chain_boards/description/created_at 키를
    통째로 날려버렸다. chain_boards 키가 사라지면 load_chain_boards()가
    하위호환 폴백으로 boards 전체(신규 board 포함)를 반환해, 9/11에
    근본수정했다고 선언한 STAGE_ORDER 오염 버그(team-board-stage-order-
    pollution-20260911)가 새 board 등록 즉시 재발한다 — 실측 재현 확인
    (register_board() 1회 호출 후 chain_boards 키 소실, load_chain_boards()가
    신규 board까지 포함한 6개를 반환). 새로 등록되는 board는 Ring2
    참조저장소(팀-4개와 동일 역할)이지 실행체인 대상이 아니므로,
    chain_boards에는 추가하지 않고 다른 키는 전부 보존해야 한다.
    """
    if not re.match(r"^[a-zA-Z0-9_-]+$", board):
        log(f"  [SECURITY] register_board 거부: 유효하지 않은 보드 이름 '{board}'")
        return False
    data = json.loads(BOARDS_CONFIG.read_text()) if BOARDS_CONFIG.exists() else {}
    data.setdefault("boards", load_boards())
    if board not in data["boards"]:
        data["boards"].append(board)
        BOARDS_CONFIG.write_text(json.dumps(data, indent=2, ensure_ascii=False))
        return True
    return False


def load_child_exists_set(board: str) -> set:
    """Return set of (parent_id, child_assignee) for non-cancelled/archived children.
    Used for lineage-aware dedup: prevents duplicate forward/backward tasks for the
    same parent + target assignee pair regardless of child status.
    """
    db_path = Path(f"{_HERMES_HOME}/kanban/boards/{board}/kanban.db")
    if not db_path.exists():
        return set()
    try:
        with sqlite3.connect(db_path) as conn:
            rows = conn.execute("""
                SELECT tl.parent_id, t.assignee
                FROM task_links tl
                JOIN tasks t ON t.id = tl.child_id
                WHERE t.status NOT IN ('cancelled', 'archived')
                  AND t.assignee IS NOT NULL
            """).fetchall()
        return {(r[0], r[1]) for r in rows}
    except Exception:
        return set()


# ============================================================
# 유틸
# ============================================================
LOG_FILE = f"/tmp/nova_chain_{datetime.now().strftime('%Y%m%d')}.log"

def log(msg):
    ts = datetime.now().strftime("%H:%M:%S")
    line = f"[{ts}] {msg}"
    print(line)
    try:
        with open(LOG_FILE, "a") as f:
            f.write(line + "\n")
    except Exception:
        pass


def is_restored_history_stub(task: dict, board: str | None = None) -> bool:
    """실제 이력 복원 stub만 판별.

    과거 구현은 title/body 어디에든 `restored history` 문구가 들어가면 복원 stub로 간주해,
    복원 버그를 설명하는 일반 작업(`Patch false DoD reverse-jump on restored history tasks`)까지
    오탐했다. 복원 stub는 매우 좁게 판별해야 한다.
    """
    if (task.get("created_by") or "").strip().lower() == "nova_restore":
        return True

    result_text = (task.get("result") or "").strip()
    if result_text:
        return False

    # 실제 실행/완료 이력이 있으면 일반 작업으로 본다.
    if latest_completed_run_summary(board, task.get("id")):
        return False

    if (task.get("status") or "").strip().lower() != "done":
        return False

    title = str(task.get("title") or "").strip()
    body = str(task.get("body") or "").strip()
    meta_text = " ".join([title, body]).lower()
    restore_markers = [
        "이력 복원",
        "history restore",
        "restored history",
    ]
    if not any(marker in meta_text for marker in restore_markers):
        return False

    # 복원 stub는 짧은 메타데이터 성격의 카드여야 한다.
    # 긴 조사/패치 본문에서 restore marker를 언급하는 경우는 일반 작업이다.
    return len(title) <= 120 and len(body) <= 160



def latest_completed_run_summary(board: str | None, task_id: str | None) -> str:
    """task.result가 비어 있을 때 board DB의 최신 completed run summary를 가져온다."""
    if not board or not task_id:
        return ""

    db_path = Path(f"{_HERMES_HOME}/kanban/boards/{board}/kanban.db")
    if not db_path.exists():
        return ""

    try:
        with sqlite3.connect(db_path) as conn:
            row = conn.execute(
                """
                SELECT summary
                FROM task_runs
                WHERE task_id = ?
                  AND status = 'done'
                  AND summary IS NOT NULL
                  AND TRIM(summary) != ''
                ORDER BY COALESCE(ended_at, 0) DESC, id DESC
                LIMIT 1
                """,
                (task_id,),
            ).fetchone()
        return (row[0] or "").strip() if row else ""
    except Exception as _e:
        log(f"  [SUMMARY-READ-ERR] task={task_id} 요약 조회 실패(빈 값으로 진행): {type(_e).__name__}: {_e}")
        return ""



def resolve_dod_evidence(task: dict, board: str | None = None) -> tuple[str, str]:
    """DoD 검증 텍스트와 출처(task.result 또는 task_runs.summary)를 반환."""
    result_text = (task.get("result") or "").strip()
    if result_text:
        return result_text, "task.result"

    run_summary = latest_completed_run_summary(board, task.get("id"))
    if run_summary:
        return run_summary, "task_runs.summary"

    return "", ""



def build_rework_evidence(task: dict, board: str | None = None, max_chars: int = 2500) -> str:
    """역방향 점프 시 재작업 에이전트에게 실을 '실패 증거'를 만든다.

    2026-10-22 근본수정: 역방향 태스크 본문에는 실패 에이전트/태스크ID/정규식 키워드만 있고 실패 원인이 없어,
    재작업 nova-dev 가 고장난 파일을 고치지 않고 전혀 다른 파일을 새로 구현했다(실측: QA 4 failed 후
    재작업이 kb_drift.py 대신 tools/*.py 6개를 새로 만들어 QA 가 '테스트 대상 교체'로 PASS).
    실패 단계의 원본 결과(task.result, 없으면 run summary) 중 판단에 필요한 줄(FAILED/E/Error/REASON/PROVENANCE
    등)만 추려 싣는다. 새 수집 로직 없이 check_dod 가 이미 읽는 증거를 재사용한다."""
    try:
        text, _src = resolve_dod_evidence(task, board)
    except Exception:
        text = (task.get("result") or "")
    # 2026-10-22: 에이전트가 kanban_complete 에 쓴 요약(LLM 문장)에는 실패한 테스트 이름/E 줄이 없다(실측: 'passed / QA_DOD=FAIL'
    # 뿐이라 재작업 nova-dev 가 어느 파일을 고칠지 알 수 없었다). 원본 pytest 출력이 남는 고정경로 파일을 직접 읽어 덧붙인다.
    # 고정경로는 다음 QA 가 덮어쓰므로 '방금 끝난 실패'에서만 유효 -> 수정시각이 15분 이내일 때만 신뢰한다.
    raw_files = {"nova-qa": "qa/qa_raw.txt", "nova-ship": "ship/report.md", "nova-review": "code_review/review.md"}
    rel = raw_files.get(task.get("assignee", ""))
    if rel:
        try:
            rp = os.path.join(os.environ.get("NOVA_HOME", os.path.expanduser("~/.nova")), "workspace", rel)
            _done_ts = task.get("completed_at") or 0
            _mt = os.path.getmtime(rp) if os.path.exists(rp) else 0
            # 실패 태스크가 끝난 시각 근처(±120초)에 쓰인 파일만 그 실패의 증거다. completed_at 이 없으면 15분 규칙.
            _fresh = (abs(_mt - _done_ts) <= 120) if _done_ts else (time.time() - _mt < 900)
            if _mt and _fresh:
                text = (text or "") + "\n" + open(rp, errors="replace").read()
        except Exception as _e:
            log(f"  [EVIDENCE-READ-ERR] 재작업 증거 파일을 읽지 못했다(증거 없이 진행): {type(_e).__name__}: {_e}")
    if not text:
        return "(실패 단계 결과 없음)"
    key = re.compile(r"(FAILED|^E\s|Error|Traceback|REASON|PROVENANCE|STALE_|NO_TESTS|SCOPE_DRIFT|failed|"
                     r"EXIT_CODE|SPRINT_TESTS|passed|DoD|BLOCK|CRITICAL|py_compile)", re.IGNORECASE | re.MULTILINE)
    picked, seen = [], set()
    for ln in text.splitlines():
        ln = ln.rstrip()
        if ln and key.search(ln) and ln not in seen:
            seen.add(ln)
            picked.append(ln[:220])
    out = "\n".join(picked) if picked else text
    return out[:max_chars]


def is_dev_noop(task: dict, board: str | None = None) -> bool:
    """nova-dev 가 '수정 대상 없음(NO_TARGETS)'으로 정당하게 끝낸 무작업 결과인가.
    조건: ARTIFACT_FILES=0 이고 py_compile SKIPPED 이고 NO_TARGETS/수정 대상 없음/소스 0개 문구가 있다.
    2026-12-12: 무작업 사이클에 review/cso/qa/ship/checkpoint 를 돌리면 검토할 코드가 없어 NO_CODE -> NO-GO 순환이 생긴다."""
    if task.get("assignee") != "nova-dev":
        return False
    try:
        _txt, _src = resolve_dod_evidence(task, board)
    except Exception:
        return False
    _t = (_txt or "").lower()
    _m = re.search(r"artifact_files\s*=\s*(\d+)", _t)
    return bool(_m and int(_m.group(1)) == 0 and "py_compile: skipped" in _t
                and re.search(r"no_targets|수정 대상 없음|소스 0개", _t))


def is_noop_qa(task: dict, board: str | None = None) -> bool:
    """무작업 경로(dev -> qa 분기 카드)에서 완료된 QA 카드인가. 일반 경로(review+cso Join)의 QA 는 제외한다.
    결과(NOOP_PASS/FAIL)는 묻지 않는다: 무작업 사이클에는 고칠 코드가 없어 QA FAIL 이 nova-dev 역방향 점프를 만들면 순환만 생긴다.
    QA 결과는 증거로만 쓰인다(kpi_evaluate 의 noop_clean 은 qa/report.md 의 QA_DOD=NOOP_PASS 를 요구하므로 FAIL 이면 NOOP 종료가 성립하지 않을 뿐이다)."""
    if task.get("assignee") != "nova-qa":
        return False
    _ti = task.get("title") or ""
    return _ti.startswith("[Fork→]") and _ti.rstrip().endswith("/ nova-qa")


# 판정 레코드 observe(G1 도입 1단계). 하니스가 낸 VERDICT_JSON 레코드와 현행 키워드 판정을 나란히 놓고 일치 여부만 기록한다.
# 판정에는 쓰지 않는다(enforce 는 일치율을 측정한 뒤 게이트별로 별도 결정). 어떤 예외도 삼켜 check_dod 를 막지 않는다.
# 기록: ~/.nova/logs/verdict_observe.jsonl (한 줄 = 한 번의 check_dod). 분석: 같은 task 는 마지막 줄을 쓴다.
VERDICT_OBSERVE_GATES = {"nova-qa": "qa", "nova-review": "code_review", "nova-cso": "security_sign_off", "nova-checkpoint": "go_nogo"}
_OBS_MOD = None


def _observe_verdict_record(agent: str, task: dict, evidence_text: str, kw_ok: bool) -> None:
    global _OBS_MOD
    gate = VERDICT_OBSERVE_GATES.get(agent)
    if not gate:
        return
    try:
        if _OBS_MOD is None:
            import importlib.util as _ilu
            _vp = next((str(_c) for _c in (os.environ.get("NOVA_VERDICT_PY"),
                        Path.home() / ".nova/src/nova-playbook/nova/core/nova-standalone/nova/core/verdict.py",
                        Path(os.environ.get("NOVA_REPO") or (Path.home() / "nova")) / "nova/core/verdict.py") if _c and Path(_c).is_file()), "")
            _vs = _ilu.spec_from_file_location("nova_verdict_obs", _vp)
            _OBS_MOD = _ilu.module_from_spec(_vs)
            sys.modules["nova_verdict_obs"] = _OBS_MOD
            _vs.loader.exec_module(_OBS_MOD)
        rec, why = _OBS_MOD.extract_carrier(evidence_text or "")
        if rec is None:
            rec_ok, rec_status, rec_why = None, None, [why]
        else:
            rec_ok, rec_why = _OBS_MOD.is_pass(rec, expected_gate=gate)
            rec_status = rec.get("status")
        agree = (rec_ok is not None) and (bool(rec_ok) == bool(kw_ok))
        row = {"ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "task": task.get("id"), "agent": agent, "gate": gate,
               "keyword_pass": bool(kw_ok), "record_status": rec_status, "record_pass": rec_ok, "agree": agree, "why": rec_why}
        _lp = Path(os.environ.get("NOVA_HOME", str(Path.home() / ".nova"))) / "logs" / "verdict_observe.jsonl"
        _lp.parent.mkdir(parents=True, exist_ok=True)
        with open(_lp, "a", encoding="utf-8") as _f:
            _f.write(json.dumps(row, ensure_ascii=False) + "\n")
        if rec_ok is not None and not agree:
            log(f"  [VERDICT-OBSERVE] 불일치 {agent}: 키워드={kw_ok} 레코드={rec_status}({','.join(rec_why) or 'ok'}) task={task.get('id')}")
    except Exception as _e:   # observe 는 어떤 경우에도 판정을 막지 않는다
        try:
            log(f"  [VERDICT-OBSERVE-ERR] {type(_e).__name__}: {str(_e)[:80]}")
        except Exception:
            pass


def check_dod(task: dict, board: str | None = None) -> tuple[bool, list[str]]:
    """
    DoD 게이트: kanban_complete(summary=...)가 저장되는 result 필드 또는
    비어 있을 때 최신 completed run summary에 필수 키워드가 있는지 확인.
    Returns (passed: bool, missing: list[str])

    body/title은 태스크 지시사항 또는 이력 복원 메타데이터일 뿐 완료 증거가 아니며,
    body/title까지 스캔하면 restored-history stub에서 거짓 역방향 점프가 발생한다.
    따라서 이력 복원 stub만 예외적으로 통과시키고, 실제 태스크는 run summary fallback까지 확인한다.
    """
    agent = task.get("assignee", "")
    required = DOD_REQUIRED_KEYWORDS.get(agent)
    if not required:
        return True, []  # DoD 정의 없으면 통과

    evidence_text, _evidence_source = resolve_dod_evidence(task, board)
    if not evidence_text and is_restored_history_stub(task, board):
        return True, []
    search_text = evidence_text.lower()

    # 2026-12-12: nova-dev 는 산출물 수에 따라 조건부 판정한다(실측: 10월 이후 키워드 미달 111건 중 99건이 NO_TARGETS 정당 무작업,
    # 키워드 통과 중 2건은 산출물 0 인데 통과). ARTIFACT_FILES 줄이 없으면 기존 키워드 판정으로 폴백한다.
    if agent == "nova-dev":
        _m = re.search(r"artifact_files\s*=\s*(\d+)", search_text)
        if _m:
            if int(_m.group(1)) > 0:
                _miss = [k for k in ("py_compile: ok", "import ok") if k not in search_text]
            else:
                _miss = [] if ("py_compile: skipped" in search_text and
                               re.search(r"no_targets|수정 대상 없음|소스 0개", search_text)) else ["py_compile: skipped + NO_TARGETS(산출물 0)"]
            return len(_miss) == 0, _miss

    def _match(kw: str, text: str) -> bool:
        # 특수문자 포함 키워드는 regex, 그 외는 단순 포함 체크
        # 주: Python dict에 저장된 r"..." 리터럴은 prefix 없이 저장되므로
        #     특수문자 체크(elif)로 자동 처리됨 — r"..." 분기는 dead code
        if any(c in kw for c in r"\.^$*+?{}[]|()"):
            try:
                return bool(re.search(kw, text, re.IGNORECASE))
            except re.error:
                return kw.lower() in text
        return kw.lower() in text

    missing = [kw for kw in required if not _match(kw, search_text)]
    _kw_ok = len(missing) == 0
    _observe_verdict_record(agent, task, evidence_text, _kw_ok)   # observe 전용: 반환값(판정)에 영향 없음
    return _kw_ok, missing


def is_backward_allowed(from_agent: str, to_agent: str) -> bool:
    """
    정방향 건너뛰기 차단 검증.
    to_agent가 from_agent보다 뒤 단계이면 False(금지).
    역방향이면 True(허용).
    """
    if from_agent not in STAGE_ORDER or to_agent not in STAGE_ORDER:
        return True  # 사이드 체인은 제한 없음
    from_idx = STAGE_ORDER.index(from_agent)
    to_idx = STAGE_ORDER.index(to_agent)
    return to_idx <= from_idx  # 역방향(같거나 앞)만 허용


LOOP_WINDOW_HOURS = 24


def backward_recent_count(board: str, candidate_agent: str, hours: float = LOOP_WINDOW_HOURS) -> int:
    """최근 `hours` 시간 안에 만든 `[역방향↩]` 카드 수(archived 포함).
    2026-12-12 실측: detect_loop 는 `list --json` 에 보이는 살아있는 카드만 센다. 정리 로직(done>60 -> 30)과 watchdog 이 카드를
    계속 archive 해서 역방향 카드 수명 중앙값이 1.3시간이고 대상별 관측 최대치가 cso 4 로 상한 10 에 닿지 못한다.
    DB 를 읽기 전용으로 직접 센다. 조회 실패는 0(이전 동작)으로 두고 로그를 남긴다."""
    if candidate_agent == "nova-investigate":
        return 0
    try:
        _p = Path(os.environ.get("HERMES_HOME", str(Path.home() / ".hermes"))) / "kanban/boards" / board / "kanban.db"
        if not _p.exists():
            return 0
        _cut = time.time() - hours * 3600
        with sqlite3.connect(f"file:{_p}?mode=ro", uri=True, timeout=3) as _db:
            return int(_db.execute(
                "SELECT COUNT(*) FROM tasks WHERE assignee=? AND title LIKE '%[역방향↩]%' AND created_at>=?",   # 2026-12-14: '[Fork→] [역방향↩]' 접두 카드도 센다(실측 cso 12 vs 8)
                (candidate_agent, _cut)).fetchone()[0])
    except Exception as _e:
        log(f"  [LOOPCAP-ERR] {board}/{candidate_agent}: {type(_e).__name__}: {_e}")
        return 0


def loop_rca_recent(board: str, title: str, hours: float = LOOP_WINDOW_HOURS) -> bool:
    """최근 `hours` 시간 안에 같은 제목의 nova-investigate 카드가 있었는가(archived 포함).
    `list --json` 은 archived 를 빼므로 archived 된 RCA 카드가 중복 방지에 걸리지 않고 사이클마다 재생성된다.
    조회 실패는 False(이전 동작)."""
    try:
        _p = Path(os.environ.get("HERMES_HOME", str(Path.home() / ".hermes"))) / "kanban/boards" / board / "kanban.db"
        if not _p.exists():
            return False
        with sqlite3.connect(f"file:{_p}?mode=ro", uri=True, timeout=3) as _db:
            return _db.execute(
                "SELECT COUNT(*) FROM tasks WHERE assignee='nova-investigate' AND title=? AND created_at>=?",
                (title, time.time() - hours * 3600)).fetchone()[0] > 0
    except Exception as _e:
        log(f"  [LOOPCAP-ERR] rca {board}: {type(_e).__name__}: {_e}")
        return False


def detect_loop(tasks: list, candidate_agent: str) -> bool:
    """무한루프 감지.

    /roop는 max_sprints=0 무제한이 기본 설계다.
    nova-autoplan/nova-dev 같은 메인 체인 에이전트는 스프린트마다 반복되는 것이 정상.
    따라서 단순 완료 횟수로 루프를 판정하면 정상 동작을 차단한다.

    실제 루프 감지 기준:
      - 같은 태스크 계보(lineage) 안에서 동일 에이전트가 LOOP_DEPTH_MAX회 연속 역방향
      - 즉 짧은 시간 안에 같은 에이전트가 fail→retry→fail→retry 를 반복하는 경우만 감지
      - 정방향 체인(스프린트 전진)은 루프가 아님
    """
    if candidate_agent == "nova-investigate":
        return False

    # 역방향(BACKWARD_JUMP) 태스크만 카운팅 — 정방향 스프린트 진행은 제외
    # title에 "[역방향↩]" 또는 "[LOOP]" 패턴이 있는 것만 역방향 태스크
    backward = [t for t in tasks
                if t.get("assignee") == candidate_agent
                and (str(t.get("title", "")).startswith("[역방향↩]")
                     or str(t.get("title", "")).startswith("[LOOP]"))
                and t.get("status") in ("done", "failed", "blocked", "ready")]
    return len(backward) >= LOOP_DEPTH_MAX


ASSIGN_RULES = [
    # ── 기존 규칙 ────────────────────────────────────────────────
    (["배포", "deploy", "docker", "서버"], "nova-ship"),
    (["테스트", "test", "pytest", "coverage", "qa"], "nova-qa"),
    (["문서", "document", "docs", "release note"], "nova-document"),
    (["감사", "review", "코드 리뷰", "PR"], "nova-review"),
    (["구현", "implement", "개발", "기능", "dev"], "nova-dev"),
    (["성능", "benchmark", "metric", "DORA"], "nova-benchmark"),
    (["canary", "SLO", "헬스", "health", "watchdog"], "nova-health"),
    (["마케팅", "marketing", "SEO", "GEO", "블로그"], "nova-marketing"),
    (["계획", "plan", "sprint", "스프린트", "autoplan"], "nova-autoplan"),
    (["학습", "learn", "evolution", "패턴"], "nova-learn"),
    (["회고", "retro", "retrospective", "KPI"], "nova-retro"),

    # ── gstack 트리거 키워드 (강화된 보안/조사) ─────────────────────
    # gstack CSO: OWASP + STRIDE 통합 보안 감사
    (["보안", "security", "OWASP", "취약", "cso", "STRIDE", "위협모델",
      "injection", "xss", "csrf", "취약점", "penetration", "pentest",
      "보안감사", "trust boundary", "LLM trust", "spoofing", "tampering"], "nova-cso"),
    # gstack Iron Law 조사: 근본원인, 3회 실패
    (["조사", "investigate", "RCA", "원인", "root cause", "근본원인",
      "5 whys", "whys", "디버그", "debug", "버그원인", "장애원인",
      "재현", "reproduce", "증상", "symptom", "실패원인"], "nova-investigate"),
    # gstack review: CI 통과 후 프로덕션 버그 탐지
    (["staff engineer", "production bug", "코드감사", "sql injection",
      "completeness gap", "side effect", "conditional bug",
      "TODO 확인", "placeholder 확인"], "nova-review"),

    # ── superpowers 트리거 키워드 (신규 harness 라우팅) ───────────────
    # verification_gate: 완료 주장 전 검증 강제
    (["검증", "verify", "verification", "완료 확인", "done 확인",
      "fresh verification", "완료 전 검증", "테스트 통과 확인",
      "빌드 확인", "완료 주장"], "nova-validator"),
]

def auto_assign_agent(title: str, body: str) -> str | None:
    text = (title + " " + (body or "")).lower()
    for keywords, agent in ASSIGN_RULES:
        if any(kw.lower() in text for kw in keywords):
            return agent
    # 2026-09-11 근본배선(실측 발견): ASSIGN_RULES 전체 매칭 실패 시
    # nova-investigate처럼 방치하지 않고 nova-router(team_router harness)로
    # 폴백한다. 실측 사례: "고양이 사료 브랜드 비교해줘" 등 미리 정의된
    # 키워드에 없는 신규 유형 요청이 UNASSIGNED로 계속 방치되어 왔다
    # (nova_chain_2026091*.log 실측). nova-router는 키워드매칭 실패시도
    # 강제배정하지 않고 NEW_ROLE_POOL_PROPOSED로 안전하게 사람 승인을
    # 구하므로(Ring1 원칙), 여기서 자동 위임해도 안전하다.
    return "nova-router"


# ============================================================
# active=1 고착 자동 복구 (BUG-FAIL-3)
# ============================================================
def _recover_stuck_loop(board: str) -> None:
    """active=1이고 running 태스크가 10분 이상 고착 → kanban block 후 역방향 복구 트리거."""
    import time as _time
    try:
        r = subprocess.run(
            ["hermes", "kanban", "--board", board, "list", "--json"],
            capture_output=True, text=True, timeout=10
        )
        if r.returncode != 0:
            return
        tasks = json.loads(r.stdout)
        active_cnt  = sum(1 for t in tasks if t.get("status") == "running")
        running_tasks = [t for t in tasks if t.get("status") == "running"]
        if active_cnt != 1 or not running_tasks:
            return
        task = running_tasks[0]
        started_raw = task.get("started_at") or task.get("created_at") or 0
        if not started_raw:
            return
        # ISO 문자열 또는 unix timestamp 처리
        if isinstance(started_raw, str):
            try:
                from datetime import datetime as _dt, timezone as _tz
                started_ts = _dt.fromisoformat(started_raw.replace("Z", "+00:00")).timestamp()
            except Exception as _e:
                log(f"  [STUCK-CHECK-ERR] started_at 파싱 실패({started_raw!r}): {type(_e).__name__} — 고착 판정 생략")
                return
        else:
            started_ts = float(started_raw)
        elapsed = _time.time() - started_ts
        if elapsed >= 600:  # 10분 이상 고착
            agent   = task.get("assignee", "unknown")
            task_id = task.get("id", "")
            log(f"  [STUCK-RECOVER] {agent} {elapsed/60:.1f}분 고착 → kanban block")
            subprocess.run(
                ["hermes", "kanban", "--board", board, "block", task_id,
                 f"auto-recover: {elapsed/60:.0f}분 고착"],
                capture_output=True, timeout=5
            )
            log(f"  [STUCK-RECOVER] block 완료 → run_chain에서 역방향 처리 예정")
    except Exception as _e:
        log(f"  [STUCK-RECOVER-ERR] {board}: {_e}")


# ============================================================
# 메인 체인 로직
# ============================================================
INFLIGHT_STATUSES = ("running", "todo", "ready", "pending", "created")
INFLIGHT_MAX_AGE_S = 1800  # 진행 중 상태로 30분 넘게 머문 태스크는 정체로 보고 가드 근거에서 제외(영구 점프 억제 방지)


def inflight_successor(tasks, agent, failed_id, failed_done_ts, now_ts):
    """실패(DoD 미달) 태스크보다 나중에 생성됐고 아직 진행 중인 같은 에이전트 태스크 id 를 돌려준다(없으면 None).
    실측(2026-10-26): 최근 7일 역방향 점프 22건 전부 nova-qa, 22/22 가 점프 시점에 더 최신 시도가 있었고 19/22 는 진행 중이었다.
    기존 최신성 가드는 done+DoD통과만 봐서 진행 중인 후속 시도를 놓쳤다. 후속 시도가 실패하면 다음 사이클에 그 태스크가
    새로 평가되어 점프가 생성되므로 판정 손실은 없다."""
    for t in tasks:
        if t.get("assignee") != agent or t.get("id") == failed_id:
            continue
        if t.get("status") not in INFLIGHT_STATUSES:
            continue
        try:
            c = float(t.get("created_at") or 0)
        except (TypeError, ValueError):
            continue
        if c >= (failed_done_ts or 0) and (now_ts - c) <= INFLIGHT_MAX_AGE_S:
            return t.get("id")
    return None


def run_chain(board: str):
    log(f"--- [{board}] 체인 점검 (v3.0) ---")

    # BUG-C5 수정: switch+list 방식 → --board 직접 파라미터로 교체
    # switch는 별도 subprocess라 list subprocess에서 효과 없음
    list_r = subprocess.run(
        ["hermes", "kanban", "--board", board, "list", "--json"],
        capture_output=True, text=True
    )
    if list_r.returncode != 0 or not list_r.stdout.strip():
        log(f"  [WARN] {board}: 태스크 목록 빈 값")
        return

    try:
        tasks = json.loads(list_r.stdout)
    except json.JSONDecodeError as e:
        log(f"  [ERROR] JSON 파싱 실패: {e}")
        return

    now = time.time()
    done_tasks    = [t for t in tasks if t.get("status") == "done"]
    # cancelled는 수동 중단 의사 표현 — 자동 역방향 점프 대상 제외 (BUG-B1 수정)
    # blocked는 failed와 분리: EXTERNAL_DEPENDENCY/DoD-stall은 역방향 점프 대상 아님
    # blocked → stalled_tasks로 분리 처리 (nova-cso DoD 순환 폭발 방지)
    failed_tasks  = [t for t in tasks if t.get("status") == "failed"]
    stalled_tasks = [t for t in tasks if t.get("status") == "blocked"]
    running_tasks = [t for t in tasks if t.get("status") == "running"]

    # "현재 처리 중"인 에이전트만 중복 방지 대상
    # done/blocked/failed/cancelled/archived = 완료 또는 막힘 → 새 태스크 허용
    # running/todo/ready/pending = 진행 중 → 중복 생성 방지
    ACTIVE_STATUSES = {"running", "todo", "ready", "pending", "created"}
    all_active_assignees = {
        t.get("assignee") for t in tasks
        if t.get("status") in ACTIVE_STATUSES
    }

    child_exists_set = load_child_exists_set(board)

    spawned = 0
    _fork_enforced_fail: set = set()  # FORK enforce 에서 미달로 판정된 task_id (이번 사이클 한정)

    # ── ① done → DoD 게이트 → 정방향 next_agent (CHAIN_FORK 병렬 분기 우선)
    for task in done_tasks:
        agent   = task.get("assignee", "")
        task_id = task.get("id", "")
        title   = task.get("title", "")

        # ── CHAIN_FORK 병렬 분기: 단일 에이전트 완료 → 여러 에이전트 동시 생성
        fork_targets = CHAIN_FORK.get(agent)
        if fork_targets and agent == "nova-dev" and NOOP_SKIP_ENABLED and is_dev_noop(task, board):
            # 무작업 사이클: review/cso/qa/ship/checkpoint 를 건너뛰고 라운드 후반(canary/health)으로 간다.
            # 체크포인트는 고정 경로의 리뷰·QA 산출물이 없으면 SCORE 25 로 NO-GO 를 내므로 건너뛰지 않으면 순환이 남는다.
            _noop_targets = CHAIN_FORK.get("nova-checkpoint")
            if _noop_targets:
                if NOOP_QA_ENABLED:
                    # 이미 canary/health 로 분기된 과거 dev 카드는 QA 를 새로 만들지 않는다(사이클마다 QA 가 생기는 것을 막는다).
                    _has_child = any(_pp == task_id for _pp, _cc in child_exists_set)
                    if _has_child and (task_id, "nova-qa") not in child_exists_set:
                        fork_targets = _noop_targets
                    else:
                        fork_targets = ["nova-qa"]
                        log(f"  [NOOP-QA] {agent} 무작업(NO_TARGETS) -> review/cso/ship/checkpoint 생략, QA 로 NOOP_PASS 증거 확보 후 진행: task={task_id}")
                else:
                    log(f"  [NOOP-SKIP] {agent} 무작업(NO_TARGETS) -> review/cso/qa/ship/checkpoint 생략, {_noop_targets} 로 이동: task={task_id}")
                    fork_targets = _noop_targets
        elif fork_targets is None and agent == "nova-qa" and NOOP_SKIP_ENABLED and NOOP_QA_ENABLED and is_noop_qa(task, board):
            # 무작업 QA 가 끝났다(결과 무관): ship/checkpoint 로 가지 않고 라운드 후반(canary/health)으로 진행한다.
            fork_targets = CHAIN_FORK.get("nova-checkpoint")
            if fork_targets:
                log(f"  [NOOP-QA] nova-qa 완료(결과 무관) -> ship/checkpoint 생략, {fork_targets} 로 이동: task={task_id}")
        if fork_targets and agent in FORK_DOD_ENFORCE:
            # enforce: 미달이면 분기를 만들지 않고 아래 일반 경로(DoD 게이트 -> 역방향 점프)로 내려보낸다. 검사 예외는 fail-closed.
            try:
                _fe_ok, _fe_miss = check_dod(task, board)
            except Exception as _e:
                log(f"  [DOD-ENFORCE-ERR] {agent}: {type(_e).__name__}: {_e} — fail-closed(분기 보류)")
                _fe_ok, _fe_miss = False, ["check_dod-error"]
            if not _fe_ok:
                log(f"  [DOD-ENFORCE] {agent} DoD 미달 -> FORK 보류, 역방향 판정으로 이동: task={task_id}")
                fork_targets = None
                # 일반 경로의 DoD 재검사가 (일시 오류 등으로) 다르게 나와도 정방향으로 새지 않도록 판정을 고정한다.
                _fork_enforced_fail.add(task_id)
        if fork_targets:
            new_forks = [ag for ag in fork_targets if ag not in all_active_assignees
                         and (task_id, ag) not in child_exists_set]
            if new_forks:
                # 2026-12-12 관찰 전용(동작 불변): FORK 경로는 DoD 를 검사하지 않아 체크포인트 NO-GO 에도 분기가 진행된다(실측
                # t_4373e61e). enforce 전환 전에 미달 빈도를 로그로 쌓는다. 검사 실패가 분기를 막지 않도록 예외는 삼킨다.
                try:
                    _fok, _fmiss = check_dod(task, board)
                    if not _fok:
                        log(f"  [DOD-OBSERVE] {agent} DoD 미달이지만 FORK 는 진행(관찰 모드): task={task_id} missing={str(_fmiss)[:80]}")
                except Exception as _e:
                    log(f"  [DOD-OBSERVE-ERR] {agent}: {type(_e).__name__}: {_e}")
                log(f"  [FORK→] {agent} → 병렬 분기: {new_forks}")
                for fork_ag in new_forks:
                    fork_title = f"[Fork→] {title[:45]} / {fork_ag}"
                    fork_body  = (
                        f"NOVA 병렬 분기 체인 (CHAIN_FORK)\n"
                        f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                        f"트리거 에이전트: {agent} (완료)\n"
                        f"현재 에이전트: {fork_ag} (병렬 실행)\n"
                        f"파트너 에이전트: {[a for a in fork_targets if a != fork_ag]}\n"
                        f"상위 태스크: {task_id}\n"
                        f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                        f"★ DoD 키워드: {DOD_REQUIRED_KEYWORDS.get(fork_ag, ['해당 없음'])}\n"
                        f"생성: {datetime.now().isoformat()}"
                    )
                    cmd = ["hermes", "kanban", "--board", board, "create", fork_title,
                           "--assignee", fork_ag, "--parent", task_id, "--body", fork_body]
                    r = subprocess.run(cmd, capture_output=True, text=True)
                    if r.returncode == 0:
                        log(f"  [FORK ✓] {fork_ag} 생성 (병렬)")
                        spawned += 1
                        all_active_assignees.add(fork_ag)
                        child_exists_set.add((task_id, fork_ag))
                        record_chain_step(board, agent, fork_ag, task_id, "fork")
            continue  # FORK 처리했으면 CHAIN_DONE 스킵

        # ── CHAIN_JOIN 합류 처리: 여러 에이전트가 모두 완료됐을 때 합류 에이전트 생성
        # done_assignees: 이 board에서 done 상태인 에이전트 집합
        done_assignees = {t.get("assignee", "") for t in tasks if t.get("status") == "done"}
        for join_ag, prereqs in CHAIN_JOIN.items():
            if join_ag in all_active_assignees:
                continue
            if agent not in prereqs:
                continue
            # 전제 에이전트 모두 done인지 확인
            if all(p in done_assignees for p in prereqs):
                # child_exists_set으로 1차 방어 (BUG-A2 수정: FORK와 동일 방식)
                if (task_id, join_ag) in child_exists_set:
                    continue
                # BUG-JOIN-1 수정 (2026-07-30): "done" 포함 시 이전 라운드 evaluator가
                # 차단 → ACTIVE_STATUSES만 체크. 이미 done된 이전 라운드는 재진입 허용.
                # prereqs 중 가장 최신 created_at 이후에 생성된 join_ag task만 중복으로 간주
                # BUG-JOIN-2 수정 (2026-07-30): prereqs 중 done 없을 때 max() 빈 sequence ValueError
                # default=0 으로 방어
                prereq_max_ts = max(
                    (
                        (t.get("created_at") or 0) for t in tasks
                        if t.get("assignee") in prereqs and t.get("status") == "done"
                    ),
                    default=0
                )
                existing_join = [t for t in tasks if t.get("assignee") == join_ag
                                 and t.get("status") in ACTIVE_STATUSES
                                 and (t.get("created_at") or 0) >= prereq_max_ts]
                if not existing_join:
                    join_title = f"[Join→] {'+'.join(prereqs)} → {join_ag}"
                    join_body  = (
                        f"NOVA 병렬 합류 체인 (CHAIN_JOIN)\n"
                        f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                        f"완료된 분기: {prereqs}\n"
                        f"합류 에이전트: {join_ag}\n"
                        f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                        f"★ DoD 키워드: {DOD_REQUIRED_KEYWORDS.get(join_ag, ['해당 없음'])}\n"
                        f"생성: {datetime.now().isoformat()}"
                    )
                    cmd = ["hermes", "kanban", "--board", board, "create", join_title,
                           "--assignee", join_ag, "--body", join_body]
                    r = subprocess.run(cmd, capture_output=True, text=True)
                    if r.returncode == 0:
                        log(f"  [JOIN ✓] {prereqs} 완료 → {join_ag} 합류 생성")
                        spawned += 1
                        all_active_assignees.add(join_ag)
                        record_chain_step(board, "+".join(prereqs), join_ag, task_id, "join")

        next_ag = CHAIN_DONE.get(agent)
        if not next_ag:
            continue

        # ── nova-sysaudit → nova-autoplan: KPI_PASS/max_sprints 체크 ──
        # BUG-1 수정: 체인이 doc-release→sysaudit→autoplan으로 변경됨
        # KPI_PASS 체크는 반드시 nova-autoplan 재진입 직전(nova-sysaudit→autoplan)에 있어야 함
        if agent == "nova-sysaudit" and next_ag == "nova-autoplan":
            _nova_home = Path(os.environ.get("NOVA_HOME", str(Path.home() / ".nova")))
            # BUG-KPI-STALE 수정 (2026-08-11): kpi_evaluate harness가 panel judge 구조로
            # 개편되며 evaluate_kpi phase의 output_file이 kpi_report.md → kpi_report_claude.md로
            # 변경됨. 이후 kpi_report.md는 더 이상 갱신되지 않는데 이 판정 로직만 옛 파일을
            # 그대로 봐서, 과거(예: 21시간 전)의 stale KPI_PASS가 영구 박제되어 매 체인마다
            # nova-autoplan 재진입을 잘못 차단하는 회귀가 발생함(자율루프 완전 정지).
            # 수정: dod_verify가 실제로 쓰는 report.md(항상 최신 판정 반영)를 최우선으로 보고,
            # 없을 때만 구 kpi_report.md로 폴백.
            # G1 이식(2026-12-09): 산문 토큰(report.md 의 KPI_PASS)은 종료 근거가 아니다. 11-17 에 박제된 한 줄이
            # 3주간 매 사이클 루프를 종료시켰다(전이 0건). kpi_evaluate 가 게시한 verdict.json 이 게시 링크의 run 과
            # 일치하고 gate·증거를 만족할 때만 종료한다. 파일이 없거나 판독이 실패하면 종료하지 않는다(fail-closed).
            # 운영 엔진의 'import nova' 는 구 ~/nova/nova 라 소스의 nova.core.verdict 를 직접 파일로 로드한다.
            _kpi_pass = False
            try:
                import importlib.util as _ilu
                _vp = next((str(_c) for _c in (os.environ.get("NOVA_VERDICT_PY"), Path.home() / ".nova/src/nova-playbook/nova/core/nova-standalone/nova/core/verdict.py",
                                                  Path(__file__).resolve().parents[3] / "nova/core/verdict.py") if _c and Path(_c).is_file()), "")
                _vs = _ilu.spec_from_file_location("nova_verdict_g1", _vp)
                _VK = _ilu.module_from_spec(_vs)
                sys.modules["nova_verdict_g1"] = _VK  # dataclass/typing 해석용
                _vs.loader.exec_module(_VK)
                _krec, _kpi_pass, _kwhy = _VK.read_published(_nova_home / "workspace" / "kpi_evaluate", "kpi_evaluate")
                if not _kpi_pass:
                    log(f"  [ROOP] KPI 레코드 미통과 -> 루프 계속: {','.join(_kwhy)}")
            except Exception as _ek:
                log(f"  [ROOP] KPI 레코드 판독 실패 -> 루프 계속(fail-closed): {type(_ek).__name__}: {str(_ek)[:80]}")
            if _kpi_pass:
                log(f"  [ROOP COMPLETE] kpi_evaluate verdict 레코드 PASS({_krec.get('status')}, run={_krec.get('run_id')}) — nova-autoplan 재진입 차단, 루프 종료")
                continue
            # max_sprints 체크
            _state_f = _nova_home / "logs" / "roop_state.json"
            if _state_f.exists():
                try:
                    _st = json.loads(_state_f.read_text())
                    _max_s  = _st.get("max_sprints", 0)
                    _sp_n   = _st.get("sprint", 1)
                    if _max_s > 0 and _sp_n >= _max_s:
                        log(f"  [ROOP] max_sprints({_max_s}) 도달 — 루프 종료")
                        continue
                    _st["sprint"] = _sp_n + 1
                    _state_f.write_text(json.dumps(_st, ensure_ascii=False, indent=2))
                except Exception as _e:
                    import sys as _sys
                    print(f"[chain_engine] 스프린트 카운터 증가 실패: {_e}", file=_sys.stderr)

        # 중복 방지: 현재 진행 중인 에이전트
        if next_ag in all_active_assignees:
            log(f"  [SKIP] {agent}→{next_ag}: 이미 존재")
            continue

        # 이미 done된 next_ag 태스크가 있으면 SKIP (반복 체인 방지) — 단, 이 task_id의 자녀인 경우만
        done_next = [t for t in tasks
                     if t.get("assignee") == next_ag
                     and t.get("status") == "done"
                     and (task_id, next_ag) in child_exists_set]
        if done_next:
            log(f"  [SKIP] {agent}→{next_ag}: 이미 done 완료 ({len(done_next)}건)")
            continue

        # ★ DoD 게이트 — 키워드 미달 시 역방향 점프
        dod_passed, missing_kw = check_dod(task, board)
        if task_id in _fork_enforced_fail and dod_passed:
            dod_passed, missing_kw = False, ["fork-enforce-pinned"]
        # 2026-10-23: 최신성 가드. done 태스크는 사이클마다 다시 평가되는데, 같은 에이전트의 '더 최신' done 태스크가
        # 이미 DoD 를 통과했다면 이 실패는 후속 시도로 해소된 것이다(실측: 07:36 QA FAIL 이 07:41 PASS 이후인
        # 07:45 에 역방향 점프를 만들었다 -> 고칠 실패가 없는 재작업이 스프린트를 낭비).
        if not dod_passed:
            _my_done = task.get("completed_at") or task.get("created_at") or 0
            _newer_ok = None
            for _t in tasks:
                if (_t.get("assignee") == agent and _t.get("status") == "done" and _t.get("id") != task_id
                        and (_t.get("completed_at") or _t.get("created_at") or 0) > _my_done):
                    try:
                        _ok, _ = check_dod(_t, board)
                    except Exception:
                        _ok = False
                    if _ok:
                        _newer_ok = _t.get("id")
                        break
            if _newer_ok:
                log(f"  [SUPERSEDED] {agent} {task_id}: 더 최신 {_newer_ok} 가 DoD 통과 -> 역방향 점프 생략")
                continue
            _infl = inflight_successor(tasks, agent, task_id, _my_done, time.time())
            if _infl:
                log(f"  [SUPERSEDED-INFLIGHT] {agent} {task_id}: 더 최신 {_infl} 가 진행 중 -> 역방향 점프 보류(후속 시도 결과로 판정)")
                continue
        if not dod_passed:
            jump_target, jump_reason = BACKWARD_JUMP.get(agent, ("nova-investigate", "DoD 미달"))
            log(f"  [DoD FAIL] {agent}: 누락 키워드={missing_kw} → 역방향 점프 → {jump_target}")
            log(f"    입구 조건: {jump_reason}")

            # 역방향 허용 확인
            if not is_backward_allowed(agent, jump_target):
                log(f"  [FORWARD BLOCKED] {agent}→{jump_target}: 정방향 건너뛰기 금지!")
                continue

            # 2026-12-12 (플레이북 G11 이식): 역방향 생성에도 반복 상한. 같은 대상의 역방향 카드가 LOOP_DEPTH_MAX 개면
            # nova-investigate(5Whys)로 넘기고 더 만들지 않는다. 같은 사유 카드가 이미 있으면(상태 무관) 다시 만들지 않는다.
            if detect_loop(tasks, jump_target) or backward_recent_count(board, jump_target) >= LOOP_DEPTH_MAX:
                log(f"  [LOOP DETECTED] 역방향 {agent}→{jump_target} {LOOP_DEPTH_MAX}회 초과(archived 포함 {LOOP_WINDOW_HOURS}h) → nova-investigate 트리거")
                _rca_title = f"[LOOP] {jump_target} 역방향 무한루프 감지"
                if (any(t.get("assignee") == "nova-investigate" and t.get("title") == _rca_title for t in tasks)
                        or loop_rca_recent(board, _rca_title)):
                    log("    [SKIP] 같은 사유의 nova-investigate 카드가 이미 존재(상태 무관) — 중복 생성 방지")
                elif "nova-investigate" not in all_active_assignees:
                    cmd = ["hermes", "kanban", "--board", board, "create", _rca_title,
                           "--assignee", "nova-investigate",
                           "--body", f"R13: {agent}→{jump_target} 역방향 {LOOP_DEPTH_MAX}회 반복. 같은 사유로 재시도해도 해소되지 않는다. 5Whys RCA 필요."]
                    subprocess.run(cmd, capture_output=True, text=True)
                    all_active_assignees.add("nova-investigate")
                continue

            # 역방향 태스크 생성
            if (jump_target not in all_active_assignees
                    and (task_id, jump_target) not in child_exists_set):
                back_title = f"[역방향↩] DoD 미달: {agent} → {jump_target}"
                back_body = (
                    f"NOVA 역방향 점프 (v3.0 DoD 게이트 트리거)\n"
                    f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                    f"실패 에이전트: {agent}\n"
                    f"실패 태스크: {task_id} ({title[:60]})\n"
                    f"DoD 미달 키워드: {missing_kw}\n"
                    f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                    f"입구 조건: {jump_reason}\n\n"
                    f"## REWORK_EVIDENCE (실패 단계의 원본 결과 — 이것을 근거로 '같은 파일'을 고칠 것)\n"
                    f"{build_rework_evidence(task, board)}\n"
                    f"## /REWORK_EVIDENCE\n\n"
                    f"규칙: 새 주제를 시작하지 말고, 이전 시도에서 실패한 파일을 수정한다.\n\n"
                    f"SECURITY/QA는 역방향 건너뛰기 불가 — 반드시 재통과 필수.\n"
                    f"완료 후 done body에 DoD 키워드 필수 기록.\n"
                    f"생성: {datetime.now().isoformat()}"
                )
                cmd = ["hermes", "kanban", "--board", board, "create", back_title,
                       "--assignee", jump_target, "--parent", task_id, "--body", back_body]
                r = subprocess.run(cmd, capture_output=True, text=True)
                if r.returncode == 0:
                    log(f"  [BACKWARD ✓] {agent} → {jump_target} 역방향 점프 생성")
                    spawned += 1
                    all_active_assignees.add(jump_target)
                    child_exists_set.add((task_id, jump_target))
                    record_chain_step(board, agent, jump_target, task_id, "backward")
            else:
                log(f"  [SKIP-BACKWARD] {agent}→{jump_target}: 이미 lineage 자녀 존재 또는 활성 중")
            continue

        # ★ 정방향 강제 검증 — SECURITY(nova-cso), QA(nova-qa) 건너뛰기 불가
        MANDATORY_STAGES = {"nova-cso", "nova-qa"}  # 이전 단계로 건너뛰기 불가
        skipped_mandatory = False
        if next_ag in CHAIN_DONE:
            from_idx = STAGE_ORDER.index(agent) if agent in STAGE_ORDER else -1
            to_idx = STAGE_ORDER.index(next_ag) if next_ag in STAGE_ORDER else -1
            if from_idx >= 0 and to_idx >= 0:
                skipped = MANDATORY_STAGES.intersection(
                    STAGE_ORDER[from_idx + 1:to_idx]
                )
                if skipped:
                    log(f"  [MANDATORY SKIP BLOCKED] {agent}→{next_ag}: {skipped} 건너뛰기 금지")
                    skipped_mandatory = True

        if skipped_mandatory:
            continue

        # ★ 무한루프 감지
        if detect_loop(tasks, next_ag):
            log(f"  [LOOP DETECTED] {next_ag} → nova-investigate 강제 트리거")
            if "nova-investigate" not in all_active_assignees:
                cmd = ["hermes", "kanban", "--board", board, "create",
                       f"[LOOP] {next_ag} 무한루프 감지", "--assignee", "nova-investigate",
                       "--body", f"R13: {next_ag} 연속 {LOOP_DEPTH_MAX}회 감지. 5Whys RCA 필요."]
                subprocess.run(cmd, capture_output=True, text=True)
                all_active_assignees.add("nova-investigate")
            continue

        # ★ 정상 정방향 체인 생성
        next_title = f"[Chain→] {title[:50]} / {next_ag}"
        next_body = (
            f"NOVA 정방향 체인 (v3.0 — DoD 통과 확인)\n"
            f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            f"이전 단계: {agent} (DoD 통과 ✅)\n"
            f"현재 단계: {next_ag}\n"
            f"상위 태스크: {task_id}\n"
            f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            f"★ 완료 시 task body에 DoD 키워드 반드시 기록:\n"
            f"  {DOD_REQUIRED_KEYWORDS.get(next_ag, ['해당 없음'])}\n\n"
            f"★ 역방향 점프 조건 ({next_ag}):\n"
            f"  {BACKWARD_JUMP.get(next_ag, ('없음', '직접 done 처리'))[1]}\n\n"
            f"생성: {datetime.now().isoformat()}"
        )
        cmd = ["hermes", "kanban", "--board", board, "create", next_title,
               "--assignee", next_ag, "--parent", task_id, "--body", next_body]
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode == 0:
            log(f"  [CHAIN→ ✓] {agent} → {next_ag} (DoD 통과)")
            spawned += 1
            all_active_assignees.add(next_ag)
            child_exists_set.add((task_id, next_ag))
            record_chain_step(board, agent, next_ag, task_id, "forward")
        else:
            log(f"  [ERROR] 체인 생성 실패({next_ag}): {r.stderr.strip()[:120]}")

    # ── ② failed → 역방향 점프 or nova-investigate
    for task in failed_tasks:
        agent   = task.get("assignee", "")
        task_id = task.get("id", "")
        title   = task.get("title", "")

        # EXTERNAL_DEPENDENCY 태그가 있는 blocked 태스크는 자율 처리 불가 — 무시
        body_str = str(task.get("body", "") or "")
        if "EXTERNAL_DEPENDENCY" in body_str or "TWILIO" in title.upper() or "서버 배포" in title:
            log(f"  [SKIP-EXTERNAL] {agent}: 외부 의존성 blocked — 인간 입력 대기 중")
            continue

        fail_ag = CHAIN_FAIL.get(agent, "nova-investigate")

        # 자기 역방향 순환 방지: nova-investigate → nova-investigate 불가
        if fail_ag == agent:
            log(f"  [SKIP-SELF-LOOP] {agent}: 자기 역방향 순환 방지")
            continue

        if fail_ag in all_active_assignees:
            log(f"  [SKIP-FAIL] {agent}→{fail_ag}: 이미 존재")
            continue

        # 역방향 허용 확인
        if not is_backward_allowed(agent, fail_ag):
            log(f"  [FORWARD BLOCKED] on_fail {agent}→{fail_ag}: 정방향 금지. nova-investigate로 전환")
            fail_ag = "nova-investigate"
            if fail_ag in all_active_assignees:
                continue

        # BACKWARD_JUMP 테이블에서 입구 조건 가져오기
        jump_reason = BACKWARD_JUMP.get(agent, (fail_ag, "실패 — 재구현 필요"))[1]

        fail_title = f"[역방향↩] {agent} 실패 → {fail_ag}"
        fail_body = (
            f"NOVA 역방향 점프 (v3.0 on_fail)\n"
            f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            f"실패 에이전트: {agent} (상태: {task.get('status')})\n"
            f"실패 태스크: {task_id} ({title[:60]})\n"
            f"점프 대상: {fail_ag}\n"
            f"입구 조건: {jump_reason}\n"
            f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            f"5 Whys RCA 실행 후:\n"
            f"  - 근본 원인 → 수정 → DoD 키워드 포함하여 done 처리\n"
            f"  - Iron Law: 동일 실패 3회 → 설계 재검토\n"
            f"  - SECURITY/QA는 역방향 건너뛰기 금지 — 항상 재통과 필수\n"
            f"생성: {datetime.now().isoformat()}"
        )
        cmd = ["hermes", "kanban", "--board", board, "create", fail_title,
               "--assignee", fail_ag, "--parent", task_id, "--body", fail_body]
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode == 0:
            log(f"  [BACKWARD↩ ✓] {agent} 실패 → {fail_ag} 역방향 점프")
            spawned += 1
            all_active_assignees.add(fail_ag)
            record_chain_step(board, agent, fail_ag, task_id, "backward_fail")

    # ── ②-b stalled(blocked) → 모니터링만 (역방향 점프 금지)
    # blocked는 DoD 미달 일시 정지 상태 — 자동 역방향 점프 시 순환 폭발 위험
    # nova-review/nova-cso가 ready로 바뀌면 체인이 자연스럽게 재시도
    stalled_cnt = len(stalled_tasks)
    if stalled_cnt >= 1:
        stalled_agents = [t.get("assignee") for t in stalled_tasks]
        lvl = "WARN" if stalled_cnt > 3 else "INFO"
        log(f"  [STALLED-{lvl}] blocked {stalled_cnt}개: {set(stalled_agents)}" + (" — 수동 확인 권장" if stalled_cnt > 3 else ""))

    # ── ③ 병목 감지 (60분+ running → nova-investigate)
    for task in running_tasks:
        started_at = task.get("started_at", 0)
        if not started_at or (now - started_at) < BOTTLENECK_SEC:
            continue
        agent = task.get("assignee", "")
        task_id = task.get("id", "")
        elapsed_min = int((now - started_at) / 60)
        if "nova-investigate" in all_active_assignees:
            continue
        cmd = ["hermes", "kanban", "--board", board, "create",
               f"[병목] {agent} {elapsed_min}분 체류 → nova-investigate",
               "--assignee", "nova-investigate",
               "--body", f"병목 감지: {agent} {elapsed_min}분. 태스크: {task_id}. 5Whys RCA."]
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode == 0:
            log(f"  [BOTTLENECK] {agent} {elapsed_min}분 → nova-investigate")
            all_active_assignees.add("nova-investigate")
            spawned += 1

    # ── ④ unassigned ready 태스크 자동 배정
    for task in [t for t in tasks if t.get("status") == "ready" and not t.get("assignee")]:
        task_id = task.get("id", "")
        title = task.get("title", "")
        agent = auto_assign_agent(title, task.get("body", ""))
        if not agent:
            log(f"  [UNASSIGNED] {task_id}: 자동 배정 불가 ({title[:40]})")
            continue
        cmd = ["hermes", "kanban", "--board", board, "assign", task_id, agent]
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode == 0:
            log(f"  [AUTO-ASSIGN ✓] {task_id} → {agent}")
            all_active_assignees.add(agent)
            spawned += 1

    log(f"  → [{board}] {spawned}개 체인/점프 처리 완료" if spawned else f"  → [{board}] 신규 체인 없음")

    # ── ⑤ HARNESS_AGENTS: ready 태스크 → nova_orchestrator.py 통해 독립 subprocess 파견
    # ★ BUG-F 수정: chain 실행 도중 생성된 ready 태스크를 포함하기 위해 kanban을 재조회
    # (run_chain 시작 시점과 체인 처리 완료 시점의 태스크 목록이 다름)
    fresh_r = subprocess.run(
        ["hermes", "kanban", "--board", board, "list", "--json"],
        capture_output=True, text=True
    )
    try:
        fresh_tasks = json.loads(fresh_r.stdout) if fresh_r.returncode == 0 else tasks
    except Exception:
        fresh_tasks = tasks

    ready_harness_tasks = [t for t in fresh_tasks
                           if t.get("status") == "ready"
                           and t.get("assignee") in HARNESS_AGENTS]

    if ready_harness_tasks:
        orchestrator_py = Path(os.environ.get("HERMES_HOME",
                               str(Path.home() / ".hermes"))) / "bin" / "nova_orchestrator.py"
        _hermes_home = os.environ.get("HERMES_HOME", str(Path.home() / ".hermes"))
        env_orch = {
            **os.environ,
            "HERMES_HOME": _hermes_home,
            "NOVA_HOME":   os.environ.get("NOVA_HOME",   str(Path.home() / ".nova")),
            # BUG-D3 수정: HERMES_HOME 환경변수 기준으로 PYTHONPATH 설정 (하드코딩 제거)
            "PYTHONPATH":  str(Path(_hermes_home) / "bin") + ":" + str(Path.home() / "nova"),
            # PATH에 ~/.local/bin 추가 (hermes 명령 위치)
            "PATH": str(Path.home()/".local"/"bin") + ":" + os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        }

        agent_names = [t.get("assignee", "") for t in ready_harness_tasks]
        log(f"  [DISPATCH→ORCH] {len(ready_harness_tasks)}개 에이전트 파견: {agent_names}")

        # orchestrator --dispatch 호출: 내부에서 Popen 후 비데몬 스레드 감시
        # --wait 로 모든 에이전트 완료까지 대기 (워커가 kanban 직접 처리)
        r = subprocess.run(
            [sys.executable, str(orchestrator_py),
             "--dispatch", "--board", board, "--wait"],
            capture_output=True, text=True,
            timeout=3600,  # 최대 1시간 (harness 실행 시간 고려)
            env=env_orch,
        )

        if r.returncode == 0:
            try:
                result = json.loads(r.stdout.strip().split("\n")[-1])
                n = result.get("dispatched", 0)
                log(f"  [ORCH ✓] {n}개 에이전트 완료 (kanban은 워커가 직접 처리)")
            except Exception:
                log(f"  [ORCH ✓] 오케스트레이터 완료")

            # ★ BUG-INOTIFY-DEADEND 수정: orchestrator 완료 후 새로 생긴 ready tasks 재파견
            # 체인 처리 도중 nova-sysaudit 등이 nova-autoplan을 ready로 만들면
            # ⑤번 fresh_tasks는 이를 포함하지 않아 영구 미파견 상태가 됨
            remaining_r = subprocess.run(
                ["hermes", "kanban", "--board", board, "list", "--json"],
                capture_output=True, text=True, timeout=10, env=env_orch
            )
            if remaining_r.returncode == 0 and remaining_r.stdout.strip():
                try:
                    remaining = json.loads(remaining_r.stdout)
                    leftover = [t for t in remaining
                                if t.get("status") == "ready"
                                and t.get("assignee") in HARNESS_AGENTS]
                    if leftover:
                        log(f"  [ORCH-2ND] 신규 ready {len(leftover)}개 발견 → 2차 파견")
                        orch2 = subprocess.run(
                            [sys.executable, str(orchestrator_py),
                             "--board", board, "--dispatch", "--wait"],
                            env=env_orch, capture_output=True, text=True,
                            timeout=300  # 2차 파견은 300초 제한 (1차 3600s와 합산 방지)
                        )
                        if orch2.returncode == 0:
                            log(f"  [ORCH-2ND ✓] 2차 파견 완료")
                        else:
                            log(f"  [ORCH-2ND ERR] {orch2.stderr[:80]}")
                except Exception as e2:
                    log(f"  [ORCH-2ND] 재파견 오류: {e2}")
        else:
            log(f"  [ORCH ERR] 오케스트레이터 실패: {r.stderr[:120]}")
            # Fallback: 기존 방식으로 직접 실행
            log("  [FALLBACK] _execute_harness_for_agent 직접 실행")
            for task in ready_harness_tasks:
                ag  = task.get("assignee", "")
                tid = task.get("id", "")
                ttl = task.get("title", "")
                ok_fb = _execute_harness_for_agent(ag, context={"topic": ttl[:60]})
                if ok_fb:
                    subprocess.run(["hermes", "kanban", "--board", board,
                                    "complete", tid], capture_output=True, text=True)
                else:
                    subprocess.run(["hermes", "kanban", "--board", board,
                                    "block", tid, f"{ag} harness 실패"],
                                   capture_output=True, text=True)

    # ── ⑥ BUG-C-1 수정: HARNESS_AGENTS 미등록 ready 태스크 passthrough 처리
    #    nova-ship / nova-canary / nova-health 등 harness 없는 에이전트가
    #    ready 상태일 때 영구 방치되는 문제 수정.
    #    harness가 추가되면 HARNESS_AGENTS에 등록 → 이 블록은 자동으로 건너뜀.
    STAGE_ORDER_SET = set(STAGE_ORDER)
    passthrough_count = 0
    for task in [t for t in fresh_tasks  # WARN-4 수정: tasks → fresh_tasks (최신 상태 반영)
                 if t.get("status") == "ready"
                 and t.get("assignee") not in HARNESS_AGENTS
                 and t.get("assignee") in STAGE_ORDER_SET]:
        agent   = task.get("assignee", "")
        task_id = task.get("id", "")
        title   = task.get("title", "")
        log(f"  [PASSTHROUGH] {agent} harness 미구현 → 자동 complete 처리 (title={title[:40]})")
        subprocess.run(
            ["hermes", "kanban", "--board", board, "complete", task_id],
            capture_output=True, text=True,
        )
        record_chain_step(board, agent, CHAIN_DONE.get(agent, "?"), task_id, "passthrough")
        passthrough_count += 1
    if passthrough_count:
        log(f"  → [{board}] passthrough {passthrough_count}개 완료 (harness 미구현 에이전트)")


BRAIN_DB = str(Path(os.environ.get("NOVA_HOME", str(Path.home()/".nova"))) / "brain.db")

def record_chain_step(board: str, from_agent: str, to_agent: str, task_id: str, direction: str = "forward"):
    """체인 스텝 단위 nova_brain.db takes 기록 — DreamCycle 학습 소재.

    2026-09-09 커널 배선: nova/kernel/syscall.py의 KernelAPI.take_write()가
    정확히 이 용도(takes 테이블 기록, write_lock으로 동시쓰기 보호)로 이미
    존재했는데 이 함수는 그걸 안 쓰고 직접 INSERT하고 있었다 — 실제 미배선
    사례. take_write()로 교체하되, 그 API에 없는 기존 동작(오늘 동일 claim
    중복 방지, direction별 동적 weight)은 호출 전/인자로 보존한다.
    """
    try:
        import sys as _sys
        from pathlib import Path as _Path
        nova_src = _Path.home() / "nova"
        if str(nova_src) not in _sys.path:
            _sys.path.insert(0, str(nova_src))
        from nova.kernel.syscall import KernelAPI

        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        claim = f"[chain] {board}: {from_agent}→{to_agent} ({direction}) task={task_id[:8]}"

        k = KernelAPI.from_config()
        # 오늘 동일 claim 중복 방지 (기존 동작 보존) — 커널은 중복체크 API가
        # 없으므로 읽기 전용 조회는 그대로 직접 SELECT.
        db = sqlite3.connect(BRAIN_DB, timeout=5)
        try:
            existing = db.execute(
                "SELECT id FROM takes WHERE claim=? AND created_at LIKE ?",
                (claim, f"{today}%")
            ).fetchone()
        finally:
            db.close()
        if existing:
            return
        weight = 0.85 if direction == "forward" else (0.65 if direction == "backward_fail" else 0.72)
        k.take_write(claim=claim, kind="fact", agent="nova-chain", weight=weight)
    except Exception as e:
        log(f"  [CHAIN-TAKE-ERR] {e}")


def handle_memory_events():
    """hermes_events에서 MEMORY_SLIM 이벤트 확인 (chain 실행 전 처리)"""
    try:
        db = _wconn(BRAIN_DB, timeout=3)
        c = db.cursor()
        events = c.execute(
            "SELECT id, event_type, title FROM hermes_events WHERE event_type IN ('MEMORY_SLIM','MEMORY_SLIM_FAIL') AND is_read=0"
        ).fetchall()
        for eid, etype, title in events:
            log(f"  [MEMORY-EVENT] {etype}: {title}")
            c.execute("UPDATE hermes_events SET is_read=1 WHERE id=?", (eid,))
        db.commit()
        db.close()
        return len(events)
    except Exception as _e:
        log(f"  [MEMORY-EVENT-ERR] hermes_events 처리 실패: {type(_e).__name__}: {_e}")
        return 0


def main():
    # ── flock: watcher ↔ autonomous_engine 동시 실행 방지 ─────────
    lock_fd = open(CHAIN_LOCK_FILE, "w")
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        log("[chain-engine] flock 획득 실패 — 다른 인스턴스 실행 중. SKIP.")
        lock_fd.close()
        return

    try:
        boards = load_boards()
        log("==== NOVA 체인 엔진 v3.1 시작 ====")
        log(f"  보드: {boards}")
        log(f"  정방향 체인: {len(CHAIN_DONE)}개 | 역방향 점프 테이블: {len(BACKWARD_JUMP)}개")
        log(f"  DoD 게이트 적용 에이전트: {list(DOD_REQUIRED_KEYWORDS.keys())}")
        # MEMORY 이벤트 확인
        mem_events = handle_memory_events()
        if mem_events > 0:
            log(f"  [MEMORY] {mem_events}개 이벤트 처리 완료")
        # done 태스크 과다 시 자동 정리 (Broken pipe 방지)
        for board in boards:
            try:
                _db_p = Path(os.environ.get("HERMES_HOME", str(Path.home()/".hermes"))) / "kanban/boards" / board / "kanban.db"
                if _db_p.exists():
                    with sqlite3.connect(str(_db_p), timeout=3) as _db:
                        _done_cnt = _db.execute("SELECT COUNT(*) FROM tasks WHERE status='done'").fetchone()[0]
                    if _done_cnt > 60:
                        with sqlite3.connect(str(_db_p), timeout=3) as _conn2:
                            _old = _conn2.execute(
                                "SELECT id FROM tasks WHERE status='done' ORDER BY created_at ASC LIMIT ?",
                                (_done_cnt - 30,)).fetchall()
                        for (_tid,) in _old:
                            subprocess.run(["hermes", "kanban", "--board", board, "archive", _tid],
                                capture_output=True, timeout=5)
                        log(f"  [CLEANUP] {board}: done {_done_cnt}→{_done_cnt-len(_old)}개 정리")
            except Exception as _e:
                log(f"  [CLEANUP-ERR] {board}: {_e}")
        # 2026-09-11 근본수정(실측 발견): run_chain()은 STAGE_ORDER 실행체인
        # 대상 board(chain_boards)에만 적용한다. team-* 역할풀 board까지
        # 포함시키면(과거 boards 전체 순회) Fork/Join/Chain 로직이 그대로
        # 적용되어 STAGE_ORDER 마라톤 카드가 역할풀에 오염 생성된다(137개
        # 실측 확인, kb/fixes/team-board-stage-order-pollution-20260911.md).
        chain_boards = load_chain_boards()
        log(f"  체인실행 대상 보드: {chain_boards} (전체 boards={boards} 중)")
        for board in chain_boards:
            try:
                # active=1 고착 감지 및 자동 복구 (BUG-FAIL-3)
                _recover_stuck_loop(board)
                run_chain(board)
            except Exception as e:
                log(f"[FATAL] {board}: {e}")
        log("==== NOVA 체인 엔진 v3.1 완료 ====")
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        lock_fd.close()


if __name__ == "__main__":
    main()
