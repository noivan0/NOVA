#!/usr/bin/env python3
"""
nova_takes_link.py — orphan takes → pages 자동연결 엔진
=======================================================
트리거: brain_watcher → orphan_pages >= 3 시 fix_orphan 대신/추가로 실행
         또는 수동 실행: python3 nova_takes_link.py

문제:
  takes.page_id = NULL인 orphan takes가 누적됨 (hermes insight/pattern 등)
  brain_watcher는 pages.agent=NULL인 orphan pages만 감시하고
  takes orphan(page_id=NULL)은 감시/수정하지 않음
  → score_coverage 낮음: 연결된 takes가 없는 페이지가 coverage에 불리

해결:
  1. page_chunks 내용을 기반으로 BM25/키워드 매칭
  2. 한국어/영어 모두 지원 (brain_watcher fix_orphan이 한국어에 불리했음)
  3. 임계값 기반 연결 (0.2 이상)
  4. 연결 후 brain_health 갱신 트리거 (nudge)
"""

from __future__ import annotations
import os
import re
import sqlite3
import uuid
from pathlib import Path
from datetime import datetime, timezone
from collections import Counter

HERMES_HOME = Path(os.environ.get("HERMES_HOME", str(Path.home() / ".hermes"))).expanduser()
NOVA_HOME    = Path(os.environ.get("NOVA_HOME",   str(Path.home() / ".nova"))).expanduser()
BRAIN_DB     = NOVA_HOME / "brain.db"
LOG_FILE     = NOVA_HOME / "logs" / "takes_link.log"


def _log(msg: str) -> None:
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[takes-link] [{ts}] {msg}"
    print(line, flush=True)
    try:
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(LOG_FILE, "a") as f:
            f.write(line + "\n")
    except Exception:
        pass


def _tokenize(text: str) -> list[str]:
    """한국어 + 영어 토큰화. 2자 이상만."""
    # 영어: 소문자 단어
    eng = re.findall(r"[a-z]{2,}", text.lower())
    # 한국어: 2자 이상 한글 문자열
    kor = re.findall(r"[가-힣]{2,}", text)
    # 알파뉴메릭 식별자 (snake_case, camelCase 등)
    ids = re.findall(r"[a-zA-Z_][a-zA-Z0-9_]{2,}", text)
    return eng + kor + ids


def _bm25_score(query_tokens: list[str], doc_tokens: list[str],
                k1: float = 1.5, b: float = 0.75,
                avg_dl: float = 100.0) -> float:
    """BM25 스코어링 (한국어 지원)."""
    if not query_tokens or not doc_tokens:
        return 0.0
    dl = len(doc_tokens)
    doc_counter = Counter(doc_tokens)
    score = 0.0
    for qt in set(query_tokens):
        tf = doc_counter.get(qt, 0)
        if tf == 0:
            continue
        idf = 1.0  # 단순화 (전체 corpus IDF는 생략)
        tf_norm = tf * (k1 + 1) / (tf + k1 * (1 - b + b * dl / avg_dl))
        score += idf * tf_norm
    return score


def link_orphan_takes(db: sqlite3.Connection, threshold: float = 0.2,
                      max_per_run: int = 50) -> int:
    """orphan takes를 page_chunks와 매칭하여 연결. 연결 수 반환."""
    # orphan takes 로드
    orphans = db.execute(
        "SELECT id, claim, kind, holder FROM takes WHERE page_id IS NULL LIMIT ?",
        (max_per_run * 2,)
    ).fetchall()

    if not orphans:
        return 0

    # 2026-11-26 근본수정(실측): 질의 토큰이 2개 미만인 orphan 은 아래 루프에서 항상 건너뛴다. 그런 orphan 만 남아 있어도
    # (실측 9개 전부) 청크 약 3만 개를 매번 토큰화(3~5초, CPU 경합 시 30~60초)한 뒤에야 건너뛰어, 하루 110~140회 호출 중
    # 일부가 nova_kb_on_change 의 90초 한도에 걸렸다. 처리할 질의가 없으면 청크를 읽지 않는다(결과는 동일).
    todo = []
    for take_id, claim, kind, holder in orphans:
        query_toks = _tokenize(claim or "")
        if len(query_toks) >= 2:
            todo.append((take_id, query_toks))
    if not todo:
        return 0

    # page_chunks 로드 (content + page_id)
    chunks = db.execute(
        "SELECT page_id, content FROM page_chunks WHERE content IS NOT NULL"
    ).fetchall()

    if not chunks:
        return 0

    # 청크별 토큰 사전 계산
    chunk_tokens = [(pid, _tokenize(content or "")) for pid, content in chunks]
    avg_dl = sum(len(toks) for _, toks in chunk_tokens) / max(len(chunk_tokens), 1)

    # 2026-12-14 근본수정(실측): 계산(청크 3만 개 BM25, 수 초~수십 초)과 쓰기를 한 연결의 열린 읽기 트랜잭션 안에서 섞으면
    # 마지막 UPDATE 가 읽기->쓰기 승격 중 다른 쓰기 연결(dream·판정기)과 부딪쳐 'database is locked' 로 끝나 계산한 연결 전부를
    # 잃었다(9~12월 6회, 마지막 12-14 11:46). 계산은 끝까지 읽기만 하고, 쓰기는 짧은 트랜잭션으로 모아서 재시도한다.
    matches = []
    for take_id, query_toks in todo:
        best_pid = None
        best_score = 0.0
        for page_id, doc_toks in chunk_tokens:
            score = _bm25_score(query_toks, doc_toks, avg_dl=avg_dl)
            if score > best_score:
                best_score = score
                best_pid = page_id
        if best_score >= threshold and best_pid:
            matches.append((best_pid, take_id))

    if not matches:
        return 0
    db.rollback()  # 읽기 스냅숏을 놓아 준다(쓰기 승격 충돌 방지)
    return _apply_matches(db, matches)


def _apply_matches(db: sqlite3.Connection, matches: list, retries: int = 6, wait: float = 5.0) -> int:
    """연결 결과를 한 트랜잭션으로 쓴다. 잠기면 기다렸다 다시 시도한다. page_id 가 아직 NULL 인 행만 갱신한다(경합 시 중복 방지)."""
    import time as _t
    for attempt in range(1, retries + 1):
        try:
            db.execute("BEGIN IMMEDIATE")
            n = 0
            for best_pid, take_id in matches:
                # BUG-SOURCE-NULL-4 (2026-07-31): orphan 연결 시 source 기록
                cur = db.execute(
                    "UPDATE takes SET page_id=?, source=COALESCE(source,'takes_link') WHERE id=? AND page_id IS NULL",
                    (best_pid, take_id))
                n += cur.rowcount
            db.commit()
            return n
        except sqlite3.OperationalError as e:
            try:
                db.rollback()
            except Exception:
                pass
            if "locked" not in str(e).lower() and "busy" not in str(e).lower():
                raise
            _log(f"WARN: 쓰기 잠김({attempt}/{retries}) — {wait:.0f}초 후 재시도")
            _t.sleep(wait)
    _log("WARN: 쓰기 잠김이 계속되어 이번 주기 연결을 건너뜀(다음 주기 재시도)")
    return 0


def nudge_brain_watcher(db: sqlite3.Connection) -> None:
    """brain_watcher에 WAL 이벤트 전송 → _react() 트리거."""
    try:
        eid = uuid.uuid4().hex[:16]
        now = datetime.now(timezone.utc).isoformat()
        db.execute(
            "INSERT OR IGNORE INTO hermes_events "
            "(id, event_type, severity, title, detail, source_agent, is_read, created_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (eid, "TAKES_LINKED", "info", "orphan takes 연결 완료",
             "takes_link engine", "nova-takes-link", 0, now)
        )
        db.execute("DELETE FROM hermes_events WHERE event_type='TAKES_LINKED'")
        db.commit()
    except Exception as e:
        _log(f"WARN: nudge 실패: {e}")


def main() -> None:
    _log("=== takes_link 시작 ===")

    if not BRAIN_DB.exists():
        _log(f"SKIP: {BRAIN_DB} 없음")
        return

    db = sqlite3.connect(str(BRAIN_DB), timeout=10, isolation_level=None)  # 트랜잭션은 직접 제어(BEGIN IMMEDIATE)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA busy_timeout=5000")

    try:
        before = db.execute("SELECT COUNT(*) FROM takes WHERE page_id IS NULL").fetchone()[0]
        _log(f"orphan takes: {before}개")

        linked = link_orphan_takes(db)

        after = db.execute("SELECT COUNT(*) FROM takes WHERE page_id IS NULL").fetchone()[0]
        _log(f"연결 완료: {linked}개 연결 ({before} → {after} orphan 잔존)")

        if linked > 0:
            nudge_brain_watcher(db)
            _log("brain_watcher nudge 완료 → coverage 재계산 예정")
    finally:
        db.close()

    _log("=== takes_link 완료 ===")


if __name__ == "__main__":
    main()
