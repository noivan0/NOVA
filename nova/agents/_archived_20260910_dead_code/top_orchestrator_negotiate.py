#!/usr/bin/env python3
# top_orchestrator_negotiate.py -- v2 (persistent teams + dynamic assignment)
import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path.home() / "nova" / "nova" / "agents" / "bin"))
import importlib.util

_spec = importlib.util.spec_from_file_location(
    "orch", str(Path.home() / "nova" / "nova" / "agents" / "bin" / "nova_multi_agent_orchestrator.py")
)
_orch = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_orch)
KBBus = _orch.KBBus

TOP_ORCHESTRATOR = "top-orchestrator"

# 상설 4개 팀 (2026-09-08 확정: 기획/리서치/개발/평가감사검증).
# 이 팀들은 절대 삭제되지 않는다 -- 각 kanban board가 방법론/과거사례를
# 카드로 영구 보존하는 저장소다. 매 과제마다 새로 만드는 것은 "팀"이
# 아니라 "이번 과제에 어느 팀을 투입할지"라는 배정 결정뿐이다.
TEAM_BOARDS = {
    "team-planning": {
        "name": "기획팀",
        "keywords": ["기획", "스코핑", "우선순위", "계획", "planning", "scope", "priority"],
    },
    "team-analysis": {
        "name": "리서치팀",
        "keywords": ["리서치", "분석", "설계", "조사", "아키텍처", "research", "design", "analysis"],
    },
    "team-backend": {
        "name": "개발팀",
        "keywords": ["백엔드", "api", "구현", "개발", "devops", "프론트엔드", "backend", "implement"],
    },
    "team-qa": {
        "name": "평가감사검증팀",
        "keywords": ["검증", "테스트", "보안", "감사", "회고", "qa", "test", "security", "audit"],
    },
}

# Anthropic 프로덕션 원칙("Scale effort to complexity") 반영:
# 과제 길이/키워드 개수로 복잡도를 대략 추정해 몇 개 팀까지 동시 투입
# 가능한지 상한을 정한다 -- 무조건 전체 4팀을 부르지 않는다.
def estimate_complexity(task: str) -> str:
    word_count = len(task.split())
    if word_count <= 4:
        return "simple"
    if word_count <= 12:
        return "medium"
    return "complex"

COMPLEXITY_MAX_TEAMS = {"simple": 1, "medium": 2, "complex": 4}
ASSIGN_THRESHOLD = 0.3  # 이 점수 이상인 팀은 전부 동시 배정 후보


def score_task_fit(task: str, keywords: list) -> float:
    task_lower = task.lower()
    hits = sum(1 for kw in keywords if kw.lower() in task_lower)
    return round(hits / max(len(keywords), 1) * 3, 3)


def propose_to_all_teams(bus, task: str) -> None:
    print("[Top Orchestrator] 과제 접수: " + repr(task))
    for board in TEAM_BOARDS:
        ok = bus.send_to_board(TOP_ORCHESTRATOR, board, "TASK_PROPOSAL", {"task": task})
        status = "성공" if ok else "실패"
        print("  -> " + board + "에 제안 전송: " + status)


def collect_team_responses(bus, task: str) -> list:
    responses = []
    for board, meta in TEAM_BOARDS.items():
        msgs = bus.read_board(board, msg_type="TASK_PROPOSAL", mark_read=True)
        for m in msgs:
            if m["data"]["payload"].get("task") != task:
                continue
            score = score_task_fit(task, meta["keywords"])
            bus.send_to_board(board, TOP_ORCHESTRATOR, "TASK_RESPONSE", {"task": task, "score": score})
            print("  <- " + board + " 응답: score=" + str(score))
            responses.append((board, score))
    return responses


def negotiate_and_assign(task: str, dry_run: bool = False) -> dict:
    complexity = estimate_complexity(task)
    max_teams = COMPLEXITY_MAX_TEAMS[complexity]
    print("[Top Orchestrator] 복잡도 판단: " + complexity + " (최대 " + str(max_teams) + "개 팀 투입 가능)")

    bus = KBBus()
    propose_to_all_teams(bus, task)
    time.sleep(0.3)
    collect_team_responses(bus, task)

    final_responses = []
    msgs = bus.read_board(TOP_ORCHESTRATOR, msg_type="TASK_RESPONSE", mark_read=True)
    for m in msgs:
        if m["data"]["payload"].get("task") == task:
            final_responses.append((m["data"]["from_board"], m["data"]["payload"]["score"]))

    if not final_responses:
        print("[Top Orchestrator] 응답 수신 실패 -- 배정 불가")
        return {"assigned_to": [], "complexity": complexity, "responses": []}

    final_responses.sort(key=lambda x: -x[1])

    # 임계값 이상인 팀을 전부 후보로 삼되, 복잡도별 상한을 넘지 않는다.
    candidates = [r for r in final_responses if r[1] >= ASSIGN_THRESHOLD]
    if not candidates:
        candidates = final_responses[:1]  # 아무도 임계값 못 넘으면 최고점 1팀이라도 배정
    assigned = candidates[:max_teams]

    print("[Top Orchestrator] 최종 배정: " + str(assigned) + " (전체응답=" + str(final_responses) + ")")

    result = {
        "complexity": complexity,
        "assigned_to": [a[0] for a in assigned],
        "scores": assigned,
        "all_responses": final_responses,
    }

    if not dry_run:
        created = []
        for board, score in assigned:
            card = subprocess.run(
                ["hermes", "kanban", "--board", board, "create", task,
                 "--body", "Top Orchestrator 협상 배정 (score=" + str(score) + ", complexity=" + complexity + ")"],
                capture_output=True, text=True, stdin=subprocess.DEVNULL,
            )
            created.append({"board": board, "stdout": card.stdout.strip(), "returncode": card.returncode})
            print("[Top Orchestrator] " + board + " kanban create rc=" + str(card.returncode) + " " + card.stdout.strip())
        result["kanban_creates"] = created

    return result


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--task", required=True)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    result = negotiate_and_assign(args.task, dry_run=args.dry_run)
    print("")
    print("=== 최종 결과(JSON) ===")
    print(json.dumps(result, ensure_ascii=False, indent=2))
