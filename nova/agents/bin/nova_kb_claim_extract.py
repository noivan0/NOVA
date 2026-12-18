#!/usr/bin/env python3
"""nova_kb_claim_extract.py — 미커버 KB 파일에서 LLM claim 추출 → takes 생성

DreamCycle에서 또는 brain_watcher 주기체크에서 호출.
최근 30일 내 미커버 kb/ 페이지를 배치로 처리.
"""
import sys, os, re, uuid, sqlite3, datetime, time
from pathlib import Path
sys.path.insert(0, str(Path.home() / ".hermes" / "bin"))

from nova_llm import call_llm

DB = str(Path.home() / ".nova" / "brain.db")  # brain_watcher와 동일 DB — 자율 루프 피드백 통일
MAX_LLM_PER_RUN = 20  # 1회 실행당 LLM 처리 최대 수
TIME_BUDGET_S = 45     # 호출자(brain_watcher)가 60초에 프로세스를 끊는다. 예산을 넘기면 남은 후보는 다음 실행으로 넘긴다
FALLBACK_WEIGHT = 0.74  # LLM 실패 시 fallback weight

def run(dry_run: bool = False):
    try:
        sys.path.insert(0, os.path.expanduser("~/.hermes/bin")); import nova_db as _ndb
        db = _ndb.connect(DB, role="write")
    except Exception:
        db = sqlite3.connect(DB)
    c = db.cursor()
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    cutoff = (datetime.datetime.now() - datetime.timedelta(days=30)).strftime("%Y-%m-%d")

    # 미커버 kb/ 페이지 (최근 30일, compiled_truth 있는 것 우선)
    candidates = c.execute("""
        SELECT p.id, p.path, p.title, p.compiled_truth
        FROM pages p
        WHERE (p.path LIKE 'kb/%' OR p.path LIKE 'agents/%'
               OR p.path LIKE 'projects/%' OR p.path LIKE 'nova_workspace/%'
               OR p.path LIKE 'wiki/%' OR p.path LIKE 'workspace/%'
               OR p.path LIKE 'lessons/%' OR p.path LIKE 'config/%'
               OR p.path LIKE 'fixes/%' OR p.path LIKE 'user/%'
               OR p.path LIKE 'weekly/%' OR p.path LIKE 'core/%'
               OR p.path LIKE 'nova_synthesis/%'
               OR p.tier IN ('curated','generated'))   -- 12-18: concepts/ analysis/ raw/ 등 경로 목록 밖의 지식 페이지도 대상
        AND COALESCE(p.status,'active')='active'   -- 12-18: superseded 페이지에는 claim 을 만들지 않는다
        AND (NOT EXISTS (SELECT 1 FROM takes t WHERE t.page_id=p.id AND t.superseded_by IS NULL)
             -- 12-18: 과거 LLM 실패로 껍데기 claim('KB 문서: 제목')만 가진 지식 페이지는 영구 제외돼 있었다 -> 재추출 대상
             OR (p.tier IN ('curated','generated') AND length(COALESCE(p.compiled_truth,''))>100
                 AND NOT EXISTS (SELECT 1 FROM takes t WHERE t.page_id=p.id AND t.superseded_by IS NULL
                                 AND t.claim NOT LIKE 'KB 문서:%')))
        -- BUG-CLAIM-COVERAGE-2/3/4 (2026-07-31): 모든 하위 경로 전수 포함 → coverage 100% 목표
        -- 12-18: 지식 계층 우선. updated_at 만으로 정렬하면 계속 갱신되는 하니스 산출물(ephemeral)이 20건 한도를 독점해
        --        사람이 쓴 curated 페이지(121건이 실제 claim 없음)가 굶는다
        ORDER BY CASE p.tier WHEN 'curated' THEN 0 WHEN 'generated' THEN 1 ELSE 2 END,   -- 지식 계층이 먼저
                 EXISTS (SELECT 1 FROM takes t WHERE t.page_id=p.id AND t.superseded_by IS NULL),   -- 같은 계층에선 takes 없는 페이지 먼저
                 (p.compiled_truth IS NOT NULL) DESC, p.updated_at DESC
        LIMIT ?
    """, (MAX_LLM_PER_RUN,)).fetchall()
    # BUG-CLAIM-COVERAGE (2026-07-31): kb/만 처리 → agents/+projects/+nova_workspace/ 추가
    # agents/ 66개, projects/ 19개, nova_workspace/ 48개 미연결 → coverage +9.4% 예상

    llm_cnt = 0
    fallback_cnt = 0
    _t0 = time.monotonic()
    for page_id, path, title, compiled in candidates:
        if dry_run:
            print(f"  [DRY] {path[-50:]}")
            continue
        if time.monotonic() - _t0 > TIME_BUDGET_S:
            print(f"  kb_claim_extract: 시간 예산 {TIME_BUDGET_S}s 초과 — 남은 후보는 다음 실행으로")
            break
        claim = None
        if compiled and len(compiled) > 100:
            snippet = compiled[:400]
            prompt = (f"다음 KB 문서에서 핵심 지식 1문장(claim)을 추출하세요.\n"
                      f"JSON으로만: {{\"claim\": \"...\"}}")
            result = call_llm(f"{prompt}\n문서: {title}\n내용: {snippet}", max_tokens=400, role="summarizer")
            m = re.search(r'"claim"\s*:\s*"([^"]+)"', result)
            if m:
                claim = m.group(1)[:200]
                llm_cnt += 1

        _has_take = c.execute("SELECT 1 FROM takes WHERE page_id=? AND superseded_by IS NULL", (page_id,)).fetchone()
        if not claim and _has_take:
            continue                                   # 재추출 실패: 기존 take 를 그대로 둔다(껍데기 중복 생성 금지)
        if not claim:
            agent = path.split("/")[2] if path.count("/") >= 2 else "system"
            fn = path.split("/")[-1].replace(".md","")[:60]
            claim = f"KB 문서: {str(title or fn)[:80]} ({agent})"
            fallback_cnt += 1

        holder = path.split("/")[2] if path.count("/") >= 2 and path.split("/")[2].startswith("nova-") else "nova-evaluator"
        weight = 0.87 if llm_cnt and claim and len(claim) > 20 else FALLBACK_WEIGHT
        # BUG-KIND-HARDCODED (2026-07-31): page_type 기반 kind 자동 분류
        _pt_row = c.execute("SELECT page_type FROM pages WHERE id=?", (page_id,)).fetchone()
        _pt = (_pt_row[0] if _pt_row else None) or "general"
        _kind = {"lesson_learned":"lesson","audit":"fact","finding":"insight","evaluation":"insight","pattern":"pattern"}.get(_pt, "fact")
        _tid = uuid.uuid4().hex[:16]
        c.execute(
            "INSERT INTO takes (id,page_id,kind,holder,claim,weight,source,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
            # BUG-SOURCE-NULL (2026-07-31): source 컬럼 추가
            (_tid, page_id, _kind, holder, claim, weight, "claim_extract", now, now)
        )
        if _has_take:   # 껍데기 claim 을 삭제하지 않고 새 claim 으로 대체 표시(supersede) — 되돌릴 수 있다
            c.execute("UPDATE takes SET superseded_by=?, updated_at=? WHERE page_id=? AND superseded_by IS NULL "
                      "AND id!=? AND claim LIKE 'KB 문서:%'", (_tid, now, page_id, _tid))

    db.commit()
    remaining = c.execute("""
        SELECT count(*) FROM pages p
        WHERE (p.path LIKE 'kb/%' OR p.path LIKE 'agents/%'
               OR p.path LIKE 'projects/%' OR p.path LIKE 'nova_workspace/%'
               OR p.path LIKE 'wiki/%' OR p.path LIKE 'workspace/%'
               OR p.path LIKE 'lessons/%' OR p.path LIKE 'config/%'
               OR p.path LIKE 'fixes/%' OR p.path LIKE 'user/%'
               OR p.path LIKE 'weekly/%' OR p.path LIKE 'core/%'
               OR p.path LIKE 'nova_synthesis/%'
               OR p.tier IN ('curated','generated'))   -- 12-18: concepts/ analysis/ raw/ 등 경로 목록 밖의 지식 페이지도 대상
        AND COALESCE(p.status,'active')='active'
        AND (NOT EXISTS (SELECT 1 FROM takes t WHERE t.page_id=p.id AND t.superseded_by IS NULL)
             OR (p.tier IN ('curated','generated') AND length(COALESCE(p.compiled_truth,''))>100
                 AND NOT EXISTS (SELECT 1 FROM takes t WHERE t.page_id=p.id AND t.superseded_by IS NULL
                                 AND t.claim NOT LIKE 'KB 문서:%')))
    """).fetchone()[0]
    db.close()
    print(f"  kb_claim_extract: LLM={llm_cnt} fallback={fallback_cnt} 남은={remaining}")
    return llm_cnt + fallback_cnt

if __name__ == "__main__":
    import argparse
    p = argparse.ArgumentParser()
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args()
    run(dry_run=args.dry_run)
