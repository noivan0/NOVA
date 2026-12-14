#!/usr/bin/env python3
"""
nova_brain_synthesize.py — 대화 세션 → KB 자동 변환 (GBrain synthesize 패턴)

세션에서 중요한 발견/결정/사실을 자동으로 KB 페이지로 변환.
kb_watcher가 30초 내 감지 → kb_pipeline Layer 4 → nova_brain.db 인덱싱.

사용:
  python3 nova_brain_synthesize.py --session <session_id>   # 특정 세션 처리
  python3 nova_brain_synthesize.py --recent <N>             # 최근 N개 세션
  python3 nova_brain_synthesize.py --auto                   # cron 패턴 (매일 실행)
"""
import sys
import os
import json
import re
import hashlib
import time
import argparse
import requests
from pathlib import Path
from datetime import datetime, timezone, timedelta

KB_ROOT     = Path(os.environ.get("HERMES_HOME", str(Path.home() / ".hermes"))) / "kb"
AGENTS_KB   = KB_ROOT / "agents"
LESSONS_KB  = KB_ROOT / "lessons"  # 실수/오판 lesson_learned 전용
REVIEWED_PATH = Path(os.environ.get("HERMES_HOME", str(Path.home() / ".hermes"))) / "state" / "synth_reviewed.json"  # 검토 완료 마커
SESSIONS_DB = Path(os.environ.get("HERMES_HOME", str(Path.home() / ".hermes"))) / "state.db"  # hermes는 state.db 사용 (sessions.db 없음)

# LLM API — nova_llm.py 공용 헬퍼 사용 (HMG haiku 미지원 → sonnet-4-6)
import sys as _sys
_sys.path.insert(0, str(Path(os.environ.get("HERMES_HOME", Path.home() / ".hermes")) / "bin"))
from nova_llm import call_llm  # noqa: E402
try:
    from nova_llm import last_status as _last_status  # noqa: E402  직전 호출이 '거부'였는지 구별
except ImportError:          # 구버전 nova_llm: 거부를 구별할 수 없다 -> 기존 동작(재시도)
    def _last_status() -> str:
        return "unknown"


def get_recent_sessions(n: int = 5, skip_cron: bool = True) -> list:
    """최근 세션 목록 조회 (기본값: cron 세션 제외)"""
    import sqlite3
    if not SESSIONS_DB.exists():
        return []
    with sqlite3.connect(str(SESSIONS_DB)) as conn:
        if skip_cron:
            rows = conn.execute("""
                SELECT id, title, started_at FROM sessions
                WHERE source != 'cron'
                ORDER BY started_at DESC LIMIT ?
            """, (n,)).fetchall()
        else:
            rows = conn.execute("""
                SELECT id, title, started_at FROM sessions
                ORDER BY started_at DESC LIMIT ?
            """, (n,)).fetchall()
    return [{"id": r[0], "title": r[1], "created_at": r[2]} for r in rows]


# 선별 판정(K/L)이 보는 입력 상한. get_session_text 기본 상한과 같아야 한다 — 어긋나면 한쪽이 다시 잘린다.
# 2026-11-27 실측: 판정이 앞 2000자만 보면 L 증거의 63%(뒤에만 있는 15/24)를 놓친다.
SCREEN_INPUT_MAX_CHARS = 8000


def get_session_text(session_id: str, max_chars: int = SCREEN_INPUT_MAX_CHARS) -> str:
    """세션 메시지를 텍스트로 추출.

    ★2026-09-01 근본수정(사용자 지시 "NOVA 지식화 프로세스 강화 검토" — budget_watchdog
    조사 중 발견): 기존엔 전체 메시지를 시간순으로 모은 뒤 마지막에 `[:8000]`으로
    잘랐다 — 즉 세션이 길어질수록(실측: 사흘짜리 세션이 782개 메시지) **앞부분
    수십 개 메시지만 LLM 판단에 들어가고, 실제 마지막 결론/최근 발견은 애초에
    텍스트에 포함되지도 않았다.** run_auto()가 "세션 시작일 기준 최근 1일"만 도는
    문제와 겹쳐, 여러 날 이어지는 세션의 후반 작업이 이중으로 누락될 구조적 위험이
    있었다(실측: 세션 0415cf07이 8/28~8/31 사흘 진행, synth는 8/28 스냅샷 1개뿐 —
    이후 3일치는 세션 내부 자율기록으로만 우연히 커버됨).

    수정: 앞부분(초기 목표/맥락, max_chars의 40%)과 뒷부분(최근 결론/발견,
    max_chars의 60% — 최근이 더 중요하므로 비중 높임)을 모두 포함. 세션이 짧으면
    기존과 동일하게 전체가 들어간다.
    """
    import sqlite3
    if not SESSIONS_DB.exists():
        return ""
    with sqlite3.connect(str(SESSIONS_DB)) as conn:
        rows = conn.execute("""
            SELECT role, content FROM messages
            WHERE session_id=? AND role IN ('user','assistant')
            ORDER BY timestamp
        """, (session_id,)).fetchall()
    parts = []
    for role, content in rows:
        if isinstance(content, str):
            parts.append(f"[{role}]: {content[:500]}")
    full = "\n".join(parts)
    if len(full) <= max_chars:
        return full
    head_budget = int(max_chars * 0.4)
    tail_budget = max_chars - head_budget
    return (full[:head_budget]
            + "\n\n...(중략 — 세션이 길어 중간 생략)...\n\n"
            + full[-tail_budget:])


_REFUSALS: list = []   # 직전 판정 호출이 거부로 끝났으면 사유가 쌓인다(process_session 이 비운다)


def _verdict(result):
    """판정 응답 -> True/False, 호출 실패(빈 응답)는 None.

    빈 문자열은 cyber 거부·타임아웃·예산 소진 같은 일시 실패다. 이를 "NO"로 읽으면 검토 완료 마커가 찍혀
    일시 실패가 영구 건너뛰기로 숨는다. None 도 falsy 이므로 기존 `if should_...()` 호출은 그대로 동작한다.
    """
    if not result or not result.strip():
        _st = _last_status()
        if isinstance(_st, str) and _st.startswith("refusal"):
            _REFUSALS.append(_st)    # 거부는 같은 입력이면 재현되는 결정이라 호출처가 '종료'로 다룰 수 있다
        return None
    return "YES" in result.upper()


def should_synthesize(session_text: str) -> bool:
    """Haiku로 처리 가치 판단 (GBrain synthesize 1단계)"""
    prompt = f"""다음 대화에 KB에 저장할 만한 중요 정보가 있나요?
중요 정보 = 기술적 발견, 버그 수정, 설계 결정, 프로젝트 상태, 중요 수치

대화:
{session_text[:SCREEN_INPUT_MAX_CHARS]}

답변: YES 또는 NO 만 (이유 없이)"""
    result = call_llm(prompt, max_tokens=10, role="knowledge_screen")
    return _verdict(result)


def should_learn_from_error(session_text: str) -> bool:
    """핵심 교훈이 될 실수 감지 — lesson_learned KB 생성 트리거.

    '재시도·롤백이 있었다'는 이유만으로는 YES 가 아니고, 증거가 있어도 잔실수면 YES 가 아니다.
    증거(사용자·에이전트의 정정, 오류 결과) + 중요성(결과·접근에 영향) + 일반화 가능한 교훈, 셋을 모두 요구한다.
    측정(2026-11-27, 긴 세션 128개, 라벨러 2명 합의 105건): 증거 기준만 있던 문구는 haiku 비-CORE 오탐률 0.64
    (긴 세션의 78%를 lesson 대상으로 봄)이었고, 이 문구는 정확도 0.83 / CORE 재현율 0.87 / 오탐률 0.20 이다.
    문구는 사전 등록 해시와 같아야 한다(테스트가 고정). 바꾸려면 새로 측정할 것.
    """
    prompt = f"""다음 대화에서 '핵심 교훈이 될 만한 실수나 오판'이 대화 본문에 증거와 함께 드러나 있는지 판단하세요.
YES 조건(셋 모두 충족): (1) 본문에 증거가 보인다 — 사용자가 에이전트의 잘못을 지적·정정했다 / 에이전트가 자신의 앞선 판단이 틀렸다고 인정·수정했다 / 오류 메시지나 실패 결과로 앞선 행동이 잘못이었음이 확인됐다. (2) 그 실수가 이 대화의 중요한 사건이다 — 산출물·결론·사용자 요청 처리에 실제로 영향을 줬거나, 상당한 재작업을 낳았거나, 접근 방식을 바꾸게 했다. (3) 같은 상황에서 다음에 행동을 바꿀 만한 재발 방지 교훈을 한 문장으로 말할 수 있다.
NO 조건: 잘못될 수 있다는 가능성만 언급, 규칙·주의사항 나열, 정상적인 재시도·오류 재현 후 수정, 오타·한 번의 도구 사용 실수·사소한 정정처럼 지나가는 자잘한 시행착오, 긴 작업 중 부수적으로 끼어든 잔실수, 일반적인 작업 진행.
애매하면 NO.

대화:
{session_text[:SCREEN_INPUT_MAX_CHARS]}

답변: YES 또는 NO 만 (이유 없이)"""
    result = call_llm(prompt, max_tokens=10, role="lesson_screen")
    return _verdict(result)


def extract_lesson(session_text: str, session_title: str) -> dict:
    """실수/오판 세션에서 lesson_learned 추출"""
    prompt = f"""다음 대화에서 발생한 실수/오판/잘못된 접근법을 분석하세요.

세션: {session_title}

대화:
{session_text}

다음 JSON 형식으로만 답변:
{{
  "title": "실수 제목 (짧게)",
  "situation": "어떤 맥락에서 발생했는가 (1-2줄)",
  "what_went_wrong": "무엇을 잘못했는가 (구체적으로)",
  "root_cause": "왜 잘못 판단했는가 — 재발 방지 핵심",
  "fix": "어떻게 해결했는가",
  "prevention": "다음에 같은 상황에서 → 이렇게 행동",
  "tags": ["태그1", "태그2"],
  "agent": "nova-research|nova-dev|nova-qa|nova-evaluator|nova-strategy|hermes"
}}"""
    return _extract_json(prompt)


def _find_lesson_file(session_id: str):
    """같은 전체 session_id 를 frontmatter 에 가진 기존 lesson 중 가장 최근 파일. 없으면 None.

    session_id 줄이 없는 파일(사람이 쓴 메모 등)은 절대 채택하지 않는다.
    """
    if not LESSONS_KB.exists():
        return None
    needle = f"session_id: {session_id}"
    hits = []
    for q in LESSONS_KB.glob(f"lesson-*-{session_id[:8]}-*.md"):
        try:
            head = q.read_text(encoding="utf-8")[:600]
        except OSError:
            continue
        if any(line.strip() == needle for line in head.splitlines()):
            hits.append(q)
    return max(hits, key=lambda q: q.stat().st_mtime) if hits else None


def save_lesson_to_kb(lesson: dict, session_id: str) -> Path:
    """실수/오판 lesson_learned를 kb/lessons/ 에 저장"""
    today = datetime.now().strftime("%Y-%m-%d")
    sid_short = session_id[:8] if session_id else "unknown"
    title = lesson.get("title", "lesson")
    safe_title = re.sub(r'[^\w\-]', '-', title)[:40].lower()

    LESSONS_KB.mkdir(parents=True, exist_ok=True)
    # 세션당 파일은 하나여야 한다. LLM 이 매번 다른 제목을 지어 같은 세션이 재처리될 때마다 새 파일이 쌓였다
    # (운영 실측: 하루 lesson 85개가 고유 세션 33개 — 중복 52개, 한 세션 6~7개). save_to_kb 와 같은 원칙이다.
    # 매칭은 파일명 앞 8자가 아니라 frontmatter 의 전체 session_id 로 한다(앞 8자가 같은 세션이 실제로 39개 있다).
    path = _find_lesson_file(session_id) if session_id else None
    if path is None:
        path = LESSONS_KB / f"lesson-{today}-{sid_short}-{safe_title}.md"


    content = f"""---
title: {title}
page_type: lesson_learned
agent: {lesson.get('agent', 'hermes')}
source: synthesized
session_id: {session_id}
date: {today}
tags: {', '.join(lesson.get('tags', []) + ['lesson'])}
synthesized_at: {datetime.now(timezone.utc).isoformat()}
---

# {title} — {today}

## 상황
{lesson.get('situation', '')}

## 실수/오판 내용
{lesson.get('what_went_wrong', '')}

## 근거 착오
{lesson.get('root_cause', '')}

## 수정 방법
{lesson.get('fix', '')}

## 재발 방지 원칙
{lesson.get('prevention', '')}

## Timeline

> 이 섹션은 추가전용입니다.

- {today}: [lesson] 세션에서 자동 추출됨 (session: {session_id[:8]})
"""
    path.write_text(content, encoding="utf-8")
    return path


EXTRACT_MAX_TOKENS = 4000   # 한국어 JSON 한 건이 1573~2000토큰까지 나와 2000 에서 간헐적으로 잘렸다(운영 실측, 5회 중 1회)


def _extract_json(prompt: str) -> dict:
    """추출 호출 -> JSON dict. 절단된 JSON 만 키운 예산으로 1회 재시도한다.

    - 빈 응답(cyber 거부·타임아웃): 결정적/일시 실패라 예산을 키워도 소용없다 -> 재시도하지 않는다.
    - JSON 이 아예 없는 산문: 형식 거부이지 예산 문제가 아니다 -> 재시도하지 않는다.
    - '{' 는 있으나 json.loads 가 실패: 절단으로 보고 EXTRACT_MAX_TOKENS*2 로 정확히 1회만 재시도.
    """
    for attempt, budget in enumerate((EXTRACT_MAX_TOKENS, EXTRACT_MAX_TOKENS * 2)):
        result = call_llm(prompt, max_tokens=budget, role="researcher")
        if not result or not result.strip():
            return {}
        m = re.search(r"\{.*", result, re.DOTALL)
        if not m:
            return {}
        try:
            end = re.search(r"\{.*\}", result, re.DOTALL)
            return json.loads(end.group()) if end else (_ for _ in ()).throw(ValueError("unterminated"))
        except Exception:
            if attempt == 0:
                continue
            return {}
    return {}


def extract_knowledge(session_text: str, session_title: str) -> dict:
    """Sonnet으로 지식 추출 (GBrain synthesize 2단계)"""
    prompt = f"""다음 대화에서 KB 페이지로 저장할 핵심 정보를 추출하세요.

세션: {session_title}

대화:
{session_text}

다음 JSON 형식으로만 답변:
{{
  "title": "짧은 제목",
  "page_type": "project|concept|fix|decision|finding",
  "compiled_truth": "현재 최선의 이해 (마크다운, 200-500자)",
  "timeline_entry": "오늘 날짜의 타임라인 항목 (1-2줄)",
  "tags": ["태그1", "태그2"],
  "agent": "nova-research|nova-dev|nova-qa|nova-evaluator|nova-strategy|hermes"
}}"""
    return _extract_json(prompt)


def save_to_kb(knowledge: dict, session_id: str) -> Path:
    """추출된 지식을 KB 파일로 저장 (CT+TL 구조)"""
    today = datetime.now().strftime("%Y-%m-%d")
    sid_short = session_id[:8] if session_id else "unknown"
    title = knowledge.get("title", "synthesized")
    safe_title = re.sub(r'[^\w\-]', '-', title)[:40].lower()

    # 저장 경로: agent 별로 분리
    agent = knowledge.get("agent", "hermes")
    if agent in ("nova-research","nova-dev","nova-qa","nova-evaluator","nova-strategy"):
        save_dir = AGENTS_KB / agent
    else:
        save_dir = KB_ROOT / "projects"  # 기본

    save_dir.mkdir(parents=True, exist_ok=True)
    # 2026-10-23 근본수정(실측): 파일명에 LLM 이 매번 새로 짓는 제목이 들어가 같은 세션을 재처리할 때마다
    # 새 파일이 생겼다(synth 406개 중 세션 42개, 한 세션이 138개). 세션당 파일은 하나여야 하므로
    # 같은 세션(앞8자)의 기존 파일을 찾아 그 경로를 재사용(제자리 갱신)하고, 없을 때만 새 이름을 만든다.
    # 날짜 필드는 이어서 최신 활동일로 갱신되도록 파일명은 바꾸지 않고 본문 date/timeline 에만 반영한다.
    path = None
    if sid_short != "unknown":
        _existing = sorted(save_dir.glob(f"synth-*-{sid_short}-*.md"), key=lambda q: q.stat().st_mtime)
        if _existing:
            path = _existing[-1]   # 가장 최근 파일을 정본으로 삼는다(나머지는 정리 대상, 별도 이관)
    if path is None:
        path = save_dir / f"synth-{today}-{sid_short}-{safe_title}.md"

    content = f"""---
title: {knowledge.get('title', title)}
agent: {agent}
page_type: {knowledge.get('page_type', 'general')}
source: synthesized
session_id: {session_id}
date: {today}
tags: {', '.join(knowledge.get('tags', []))}
synthesized_at: {datetime.now(timezone.utc).isoformat()}
---

## Compiled Truth

{knowledge.get('compiled_truth', '')}

## Timeline

> 이 섹션은 추가전용입니다.

- {today}: [synthesize] {knowledge.get('timeline_entry', '세션에서 자동 추출됨')} (session: {session_id[:8]})
"""
    # 제자리 갱신이면 '추가전용' Timeline 의 과거 항목을 보존한다(Compiled Truth 만 새 내용으로 교체).
    # Timeline 절 안의 '- ' 로 시작하는 항목 줄만 모아 새 항목 앞에 이어 붙인다(안내 문구 '> ...' 는 새 본문 것을 쓴다).
    if path.exists():
        try:
            _prev = path.read_text(encoding="utf-8")
            if "## Timeline" in _prev:
                _tl = _prev.split("## Timeline", 1)[1]
                _old_items = [ln for ln in _tl.splitlines() if ln.startswith("- ")]
                _lines = content.rstrip("\n").splitlines()
                _idx = max(i for i, ln in enumerate(_lines) if ln.startswith("- "))
                _new_item = _lines[_idx]
                _merged = _old_items + ([_new_item] if _new_item not in _old_items else [])
                content = "\n".join(_lines[:_idx] + _merged) + "\n"
        except Exception:
            pass
    path.write_text(content, encoding="utf-8")
    return path


LAST_REFUSAL = None   # 직전 process_session 이 거부로만 끝났으면 {reason, roles}
LAST_REVIEW_FINAL = False   # 직전 process_session 이 "다시 판정할 필요 없는" 결정적 결과로 끝났는가


def process_session(session_id: str, session_title: str = "") -> bool:
    """단일 세션 처리. 반환값은 '저장 여부'(기존 계약). 결정적 완료 여부는 LAST_REVIEW_FINAL 로 노출한다.

    결정적 완료 = (a) 내용 부족, (b) 두 판정이 모두 명확한 NO, (c) 저장이 필요한 판정에서 저장까지 성공.
    판정 호출이 비었거나(None) 추출이 실패한 경우는 일시 실패일 수 있어 완료로 보지 않는다(다음 사이클 재시도).
    """
    global LAST_REVIEW_FINAL, LAST_REFUSAL
    LAST_REVIEW_FINAL = False
    LAST_REFUSAL = None
    refused = []             # 판정 호출이 분류기 거부로 끝난 단계(재현되는 결정 — 재시도해도 같다)
    text = get_session_text(session_id)
    if not text or len(text) < 200:
        print(f"  SKIP: {session_id[:8]} (내용 부족)")
        LAST_REVIEW_FINAL = True
        return False

    saved = False
    final = True

    # 1a단계: 일반 지식 판단 + 추출
    _REFUSALS.clear()
    v1 = should_synthesize(text)
    ref1 = bool(_REFUSALS)
    if v1:
        knowledge = extract_knowledge(text, session_title)
        if knowledge and knowledge.get("compiled_truth"):
            path = save_to_kb(knowledge, session_id)
            print(f"  SAVED: {path.relative_to(KB_ROOT)} — {knowledge.get('title')}")
            saved = True
        else:
            print(f"  SKIP: {session_id[:8]} (추출 실패 — knowledge)")
            final = False
    elif v1 is None and ref1:
        print(f"  SKIP: {session_id[:8]} (판정 거부 — {_REFUSALS[0]}, 간격을 두고 재시도)")
        refused.append("knowledge_screen")
    elif v1 is None:
        print(f"  SKIP: {session_id[:8]} (판정 호출 실패 — 재시도 대상)")
        final = False
    else:
        print(f"  SKIP: {session_id[:8]} (일반 지식 없음)")

    # 1b단계: 실수/오판 감지 + lesson_learned 추출 (독립 실행)
    _reason = _REFUSALS[0] if _REFUSALS else ""
    _REFUSALS.clear()
    v2 = should_learn_from_error(text)
    ref2 = bool(_REFUSALS)
    _reason = _reason or (_REFUSALS[0] if _REFUSALS else "")
    if v2:
        lesson = extract_lesson(text, session_title)
        if lesson and lesson.get("what_went_wrong"):
            path = save_lesson_to_kb(lesson, session_id)
            print(f"  LESSON: {path.relative_to(KB_ROOT)} — {lesson.get('title')}")
            saved = True
        else:
            print(f"  SKIP: {session_id[:8]} (추출 실패 — lesson)")
            final = False
    elif v2 is None and ref2:
        refused.append("lesson_screen")
    elif v2 is None:
        final = False

    # 판정이 거부로만 끝나고 다른 일시 실패가 없으면 마커 대신 거부 기록(백오프)으로 다룬다. 일시 실패·추출 실패가 하나라도 있으면 기존대로 재시도한다.
    if refused and final:
        LAST_REFUSAL = {"reason": _reason, "roles": refused}
    LAST_REVIEW_FINAL = final and not refused
    return saved


# ── 검토 완료 마커 ────────────────────────────────────────────────────────────
MARKER_VERSION = 2


def _load_reviewed() -> dict:
    """{전체 세션 id: 검토한 시점의 last_activity_at(초)}. 없거나 손상되면 빈 dict(처리를 막지 않는다).

    파일은 {"version": 2, "sessions": {...}}. 버전이 없는 낡은 파일(앞 8자 접두사 키)은 키가 접두사인지
    8자 이하의 전체 id 인지 구별할 수 없다. 키 길이로 추측하면 id 가 짧은 세션(chain2b 등)이 영구히 지워져
    매 사이클 재처리된다(운영 실측) -> 통째로 버린다(재검토될 뿐 안전하다).
    """
    try:
        d = json.loads(REVIEWED_PATH.read_text(encoding="utf-8"))
        if not isinstance(d, dict) or d.get("version") != MARKER_VERSION or not isinstance(d.get("sessions"), dict):
            return {}
        return {k: v for k, v in d["sessions"].items() if isinstance(k, str)}
    except Exception:
        return {}


def _save_reviewed(d: dict) -> None:
    """원자적 쓰기(임시 파일 -> replace). 동시 실행/중단 시 반쪽 파일을 남기지 않는다."""
    REVIEWED_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = REVIEWED_PATH.with_name(REVIEWED_PATH.name + f".tmp{os.getpid()}")
    tmp.write_text(json.dumps({"version": MARKER_VERSION, "sessions": d}, ensure_ascii=False, sort_keys=True), encoding="utf-8")
    os.replace(tmp, REVIEWED_PATH)


REFUSED_PATH = REVIEWED_PATH.with_name("synth_refused.json")   # 거부로 종결한 세션과 사유(사람이 볼 수 있게 남긴다)
# 거부는 같은 입력에서도 시점에 따라 갈린다(2026-12-08 실측: 한 프로세스 안에서 거부·성공이 뒤섞이고, 이전에 거부되던 세션이
# 몇 시간 뒤 84회 연속 통과). 그래서 '종결'이 아니라 거부가 이어질수록 간격이 늘어나는 재시도로 다룬다.
# 세션 활동이 새로 생기면(내용이 바뀜) 즉시 다시 시도하고, 한 번이라도 거부 아닌 결과가 나오면 기록을 지운다.
REFUSAL_BACKOFF_S = (3600, 6 * 3600, 24 * 3600, 72 * 3600)   # 연속 1,2,3,4+회 거부 뒤 다음 시도까지의 간격


def _load_refused() -> dict:
    try:
        d = json.loads(REFUSED_PATH.read_text(encoding="utf-8"))
        return {k: v for k, v in d.items() if isinstance(k, str) and isinstance(v, dict)} if isinstance(d, dict) else {}
    except Exception:
        return {}


def _save_refused(d: dict) -> None:
    REFUSED_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = REFUSED_PATH.with_name(REFUSED_PATH.name + f".tmp{os.getpid()}")
    tmp.write_text(json.dumps(d, ensure_ascii=False, sort_keys=True, indent=1), encoding="utf-8")
    os.replace(tmp, REFUSED_PATH)


def run_auto(days_back: int = 1):
    """자동 실행: 최근 N일 세션 + 방치된 장기세션 중 미처리/재처리 필요 세션 synthesize.

    ★2026-09-01 근본수정: 기존엔 `started_at`(세션 시작 시각) 기준으로만 "최근
    N일"을 걸러서, 시작일에는 스캔되지만 그 후 며칠씩 이어지는 세션은 시작일이
    지나면 영원히 스캔 대상에서 빠졌다(실측: 0415cf07이 8/28 시작~8/31 종료,
    --days 1이면 8/28 당일에만 걸리고 이후 사흘은 다시는 안 걸림). 그리고 이미
    한 번 synth된 세션은 "세션ID가 synthesized set에 있다"는 이유만으로 완전히
    스킵되어, 재처리(최신 내용 반영) 자체가 불가능했다.

    수정 후 스캔 대상 = (A) 최근 N일 내 시작된 세션 UNION (B) 아직 종료 안 됐고
    (ended_at IS NULL) last_activity_at이 STALE_HOURS(6h) 이상 지난 "방치 세션".
    재처리 판정도 "세션ID 존재"가 아니라 "가장 최근 synth 날짜 vs 세션
    last_activity_at 날짜"로 바꿔, synth가 낡았으면 다시 처리한다.
    """
    import sqlite3
    if not SESSIONS_DB.exists():
        print("state.db 없음")
        return

    STALE_HOURS = 6
    cutoff_ts = (datetime.now(timezone.utc) - timedelta(days=days_back)).timestamp()
    stale_cutoff_ts = (datetime.now(timezone.utc) - timedelta(hours=STALE_HOURS)).timestamp()
    with sqlite3.connect(str(SESSIONS_DB)) as conn:
        rows = conn.execute("""
            SELECT id, title, started_at, last_activity_at FROM sessions
            WHERE source != 'cron'
              AND (
                    started_at > ?
                    OR (ended_at IS NULL AND last_activity_at IS NOT NULL AND last_activity_at < ?)
                  )
            ORDER BY started_at DESC
        """, (cutoff_ts, stale_cutoff_ts)).fetchall()

    # 세션ID(앞8자리) -> 가장 최신 synth 날짜 매핑 (재처리 필요 여부 판정용)
    synthesized = {}
    # 실측 수정: 기존엔 AGENTS_KB 만 훑었으나 save_to_kb 는 기본 에이전트 결과를 KB_ROOT/projects 에 저장한다 -> projects 에
    # 저장된 세션은 영원히 '미처리'로 보여 매 사이클 재처리(큐 정체). 또 제자리 갱신은 파일명 날짜를 바꾸지 않아 '낡음'이
    # 영구히 남으므로 파일 수정일(UTC)도 반영한다.
    for f in (KB_ROOT).rglob("synth-*.md"):
        m = re.search(r'synth-([\d-]+)-([a-f0-9]{8})-', f.name)
        if m:
            date, sid = m.groups()
            date = date[:10]
            try:
                date = max(date, datetime.fromtimestamp(f.stat().st_mtime, tz=timezone.utc).strftime("%Y-%m-%d"))
            except OSError:
                pass
            if sid not in synthesized or date > synthesized[sid]:
                synthesized[sid] = date

    reviewed = _load_reviewed()
    refused = _load_refused()
    print(f"총 {len(rows)}개 세션 후보, {len(synthesized)}개 세션에 기존 synth 있음, 검토 완료 마커 {len(reviewed)}개")
    processed = 0
    for session_id, title, started_at, last_activity_at in rows:
        sid_short = session_id[:8]
        # 검토 완료 마커: 검토 이후 새 활동이 없으면 건너뛴다. 키는 전체 세션 id(앞 8자는 접두사가 같은 세션끼리 충돌)
        _rv = reviewed.get(session_id)
        if isinstance(_rv, (int, float)) and last_activity_at and _rv >= last_activity_at:
            continue
        _rf = refused.get(session_id)
        if (_rf and last_activity_at and _rf.get("activity", 0) >= last_activity_at
                and time.time() < _rf.get("next", 0)):
            continue    # 거부 직후 백오프 중. 새 활동이 생기거나 간격이 지나면 다시 시도
        synth_date = synthesized.get(sid_short)
        if synth_date is not None and last_activity_at:
            last_act_date = datetime.fromtimestamp(last_activity_at, tz=timezone.utc).strftime("%Y-%m-%d")
            if synth_date >= last_act_date:
                continue  # 이미 최신 상태까지 반영됨
            print(f"재처리(낡음, synth={synth_date} < 활동={last_act_date}): {sid_short}")
        print(f"처리: {sid_short} — {title or '(무제)'}")
        ok = process_session(session_id, title or "")
        if ok:
            processed += 1
        if LAST_REFUSAL:
            _prev = refused.get(session_id) or {}
            _same = _prev.get("activity", 0) >= (last_activity_at or 0)      # 내용이 그대로인 채 또 거부됐나
            _cnt = (_prev.get("count", 0) + 1) if _same else 1
            _gap = REFUSAL_BACKOFF_S[min(_cnt, len(REFUSAL_BACKOFF_S)) - 1]
            refused[session_id] = {"activity": last_activity_at or time.time(), "at": time.time(), "count": _cnt,
                                   "next": time.time() + _gap, "reason": LAST_REFUSAL["reason"],
                                   "roles": LAST_REFUSAL["roles"], "title": (title or "")[:60]}
            try:
                _save_refused(refused)
            except OSError as e:
                print(f"  거부 기록 저장 실패(다음 사이클 재시도): {e}")
        elif session_id in refused:          # 이번엔 거부가 아니었다 -> 기록 해제
            refused.pop(session_id, None)
            try:
                _save_refused(refused)
            except OSError:
                pass
        if LAST_REVIEW_FINAL:
            reviewed[session_id] = last_activity_at or time.time()
            try:
                _save_reviewed(reviewed)
            except OSError as e:
                print(f"  마커 저장 실패(다음 사이클 재검토): {e}")

    print(f"\nsynthesize 완료: {processed}개 새 KB 항목")



if __name__ == "__main__":
    import urllib3
    urllib3.disable_warnings()

    parser = argparse.ArgumentParser()
    parser.add_argument("--session", help="특정 세션 ID 처리")
    parser.add_argument("--recent", type=int, help="최근 N개 세션 처리")
    parser.add_argument("--auto", action="store_true", help="자동 모드 (최근 1일)")
    parser.add_argument("--days", type=int, default=1, help="--auto 기준 일수")
    args = parser.parse_args()

    if args.session:
        ok = process_session(args.session)
        print("처리됨" if ok else "스킵")
    elif args.recent:
        sessions = get_recent_sessions(args.recent)
        for s in sessions:
            print(f"처리: {s['id'][:8]} — {s.get('title','')}")
            process_session(s["id"], s.get("title",""))
    elif args.auto:
        run_auto(days_back=args.days)
    else:
        parser.print_help()
