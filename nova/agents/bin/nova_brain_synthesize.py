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
import argparse
import requests
from pathlib import Path
from datetime import datetime, timezone, timedelta

KB_ROOT     = Path(os.environ.get("HERMES_HOME", str(Path.home() / ".hermes"))) / "kb"
AGENTS_KB   = KB_ROOT / "agents"
LESSONS_KB  = KB_ROOT / "lessons"  # 실수/오판 lesson_learned 전용
SESSIONS_DB = Path(os.environ.get("HERMES_HOME", str(Path.home() / ".hermes"))) / "state.db"  # hermes는 state.db 사용 (sessions.db 없음)

# LLM API — nova_llm.py 공용 헬퍼 사용 (HMG haiku 미지원 → sonnet-4-6)
import sys as _sys
_sys.path.insert(0, str(Path(os.environ.get("HERMES_HOME", Path.home() / ".hermes")) / "bin"))
from nova_llm import call_llm  # noqa: E402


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


def get_session_text(session_id: str, max_chars: int = 8000) -> str:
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


def should_synthesize(session_text: str) -> bool:
    """Haiku로 처리 가치 판단 (GBrain synthesize 1단계)"""
    prompt = f"""다음 대화에 KB에 저장할 만한 중요 정보가 있나요?
중요 정보 = 기술적 발견, 버그 수정, 설계 결정, 프로젝트 상태, 중요 수치

대화:
{session_text[:2000]}

답변: YES 또는 NO 만 (이유 없이)"""
    result = call_llm(prompt, max_tokens=10)
    return "YES" in result.upper()


def should_learn_from_error(session_text: str) -> bool:
    """실수/오판/실패 접근법 감지 — lesson_learned KB 생성 트리거"""
    prompt = f"""다음 대화에 실수, 오판, 잘못된 접근법이 있나요?
감지 대상 = 버그 원인 오해, 잘못된 명령 실행, 설계 실수, 잘못된 판단 후 수정,
재발 방지가 필요한 패턴, false alarm 오탐, 롤백/재시도 상황

대화:
{session_text[:2000]}

답변: YES 또는 NO 만 (이유 없이)"""
    result = call_llm(prompt, max_tokens=10)
    return "YES" in result.upper()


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
    result = call_llm(prompt, max_tokens=800)
    try:
        m = re.search(r'\{.*\}', result, re.DOTALL)
        if m:
            return json.loads(m.group())
    except Exception:
        pass
    return {}


def save_lesson_to_kb(lesson: dict, session_id: str) -> Path:
    """실수/오판 lesson_learned를 kb/lessons/ 에 저장"""
    today = datetime.now().strftime("%Y-%m-%d")
    sid_short = session_id[:8] if session_id else "unknown"
    title = lesson.get("title", "lesson")
    safe_title = re.sub(r'[^\w\-]', '-', title)[:40].lower()

    LESSONS_KB.mkdir(parents=True, exist_ok=True)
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
    result = call_llm(prompt, max_tokens=800)
    try:
        # JSON 추출
        m = re.search(r'\{.*\}', result, re.DOTALL)
        if m:
            return json.loads(m.group())
    except Exception:
        pass
    return {}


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


def process_session(session_id: str, session_title: str = "") -> bool:
    """단일 세션 처리"""
    text = get_session_text(session_id)
    if not text or len(text) < 200:
        print(f"  SKIP: {session_id[:8]} (내용 부족)")
        return False

    saved = False

    # 1a단계: 일반 지식 판단 + 추출
    if should_synthesize(text):
        knowledge = extract_knowledge(text, session_title)
        if knowledge and knowledge.get("compiled_truth"):
            path = save_to_kb(knowledge, session_id)
            print(f"  SAVED: {path.relative_to(KB_ROOT)} — {knowledge.get('title')}")
            saved = True
        else:
            print(f"  SKIP: {session_id[:8]} (추출 실패 — knowledge)")
    else:
        print(f"  SKIP: {session_id[:8]} (일반 지식 없음)")

    # 1b단계: 실수/오판 감지 + lesson_learned 추출 (독립 실행)
    if should_learn_from_error(text):
        lesson = extract_lesson(text, session_title)
        if lesson and lesson.get("what_went_wrong"):
            path = save_lesson_to_kb(lesson, session_id)
            print(f"  LESSON: {path.relative_to(KB_ROOT)} — {lesson.get('title')}")
            saved = True
        else:
            print(f"  SKIP: {session_id[:8]} (추출 실패 — lesson)")

    return saved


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
    for f in (AGENTS_KB).rglob("synth-*.md"):
        m = re.search(r'synth-([\d-]+)-([a-f0-9]{8})-', f.name)
        if m:
            date, sid = m.groups()
            date = date[:10]
            if sid not in synthesized or date > synthesized[sid]:
                synthesized[sid] = date

    print(f"총 {len(rows)}개 세션 후보, {len(synthesized)}개 세션에 기존 synth 있음")
    processed = 0
    for session_id, title, started_at, last_activity_at in rows:
        sid_short = session_id[:8]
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
