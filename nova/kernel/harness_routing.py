"""nova/kernel/harness_routing.py — 결함#7 근본수정의 단일 진실원.

2026-09-09: nova_orchestrator.py(dispatch_agent)와 nova_chain_engine.py
(_execute_harness_for_agent) 두 곳에 router 태그 파싱 + harness 오버라이드
로직이 복제되어 있었다(결함#7 재발 원인 — 폴백 경로에만 수정을 심었다가
정상 경로가 안 고쳐진 사고). 이 모듈로 단일화해 앞으로 두 함수가 항상
동일한 로직을 실행하도록 강제한다.

teams가 전부 "코드 구현이 아닌 팀"(team-planning, team-analysis)이면
nova-dev의 harness를 code_implement -> document_gen 으로 재배정한다.
"""
from __future__ import annotations

import ast
import re

# team_router harness가 카드 title에 심는 형식: "[router:xxxx] ['team-planning'] -> ..."
_ROUTER_TAG_RE = re.compile(r"\[router:[0-9a-f]+\]\s*(\[[^\]]*\])")

# 코드 구현이 필요 없는(문서/기획 성격) 팀 목록. 이 팀들로만 구성된 태스크는
# nova-dev를 code_implement가 아닌 document_gen으로 돌린다.
NON_CODE_TEAMS = frozenset({"team-planning", "team-analysis"})


def resolve_harness_for_agent(agent: str, default_harness: str | None,
                               context: dict | None) -> str | None:
    """agent + context(카드 title 등)를 보고 실제 실행할 harness 이름을 반환.

    router 태그가 없거나 파싱 실패, agent가 nova-dev가 아니거나, teams에
    코드 구현 팀이 하나라도 섞여 있으면 default_harness를 그대로 반환한다
    (회귀 없는 안전한 조건부 분기 — 기존 동작 100% 보존).
    """
    if not default_harness or agent != "nova-dev" or not context:
        return default_harness

    title = str(context.get("topic", ""))
    m = _ROUTER_TAG_RE.search(title)
    if not m:
        return default_harness

    try:
        teams = ast.literal_eval(m.group(1))
    except Exception:
        return default_harness

    if teams and all(t in NON_CODE_TEAMS for t in teams):
        return "document_gen"
    return default_harness
