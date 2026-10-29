#!/usr/bin/env python3
"""
nova_kb_migrate_20261019.py — brain.db KB 통합 마이그레이션 (멱등, 가역, 삭제 없음)

 1) pages.tier / pages.status 컬럼 추가 + 경로 규칙 백필
      tier  : curated(사람/에이전트가 쓴 지식) | generated(자동합성/반복보고/위키) | ephemeral(하니스 산출물)
      status: active | superseded (반복 보고서의 오래된 판)
 2) AFTER INSERT 트리거: 어떤 경로(kb_pipeline/kb_index/nova_brain/wiki_synthesize...)로 삽입돼도 tier/status 자동 지정
 3) chunks_fts: page_chunks 위에 trigram FTS5 (한글 부분일치 지원) + 동기화 트리거
 롤백: --rollback  (트리거/FTS 삭제, tier/status 값 NULL 초기화. 컬럼은 SQLite 제약상 유지)
사용: python nova_kb_migrate_20261019.py [--db PATH] [--dry-run] [--rollback]
"""
import os
import argparse, re, sqlite3, sys

TIER_SQL = """CASE
  WHEN {p} LIKE 'workspace/%' OR {p} LIKE 'nova_workspace/%' THEN 'ephemeral'
  WHEN {p} LIKE 'status/%' OR {p} LIKE 'wiki/%' OR {p} LIKE 'nova_wiki/%' OR {p} LIKE 'nova_synthesis/%' OR {p} LIKE 'memory_archive/%'
       OR {p} LIKE '%/synth-%' OR {p} LIKE 'synth-%' OR {p} LIKE '%marathon%' OR {p} LIKE '%stalled%'
       OR {p} GLOB 'agents/nova-evaluator/[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9].md'
       OR {p} LIKE '%nova-patterns-%' OR {p} LIKE '%nova-dream-cycle%' OR {p} LIKE '%monitoring-20%' THEN 'generated'
  ELSE 'curated' END"""

# 반복 보고서 패밀리 (최신 KEEP개만 active, 나머지 superseded)
NOISE_FAMILIES = [
    ("projects/nova-roop-marathon-status-%", 5),
    ("fixes/nova-marathon%-monitoring-%", 5),
    ("fixes/nova-roop-marathon-%-stalled-%", 3),
    ("fixes/roop-marathon-%-stalled-%", 3),
    ("agents/nova-patterns-%", 5),
    ("%nova-dream-cycle-%", 5),
]


def migrate(db, dry=False):
    c = sqlite3.connect(db, timeout=120)
    c.execute("PRAGMA busy_timeout=120000")
    cols = {r[1] for r in c.execute("pragma table_info(pages)")}
    log = []
    c.execute("BEGIN IMMEDIATE")
    try:
        for col in ("tier", "status"):
            if col not in cols:
                c.execute(f"ALTER TABLE pages ADD COLUMN {col} TEXT")
                log.append(f"add column {col}")
        # 백필 (tier 미지정 행만 -> 멱등, 이후 수동 지정값 보존)
        n = c.execute(f"UPDATE pages SET tier={TIER_SQL.format(p='path')} WHERE tier IS NULL OR tier=''").rowcount
        log.append(f"tier backfill {n}")
        n = c.execute("UPDATE pages SET status='active' WHERE status IS NULL OR status=''").rowcount
        log.append(f"status backfill {n}")
        # superseded: frontmatter에 명시된 문서
        n = c.execute("UPDATE pages SET status='superseded' WHERE status='active' AND "
                      "(compiled_truth LIKE '%status: superseded%' OR compiled_truth LIKE '%superseded_by:%') "
                      "AND path NOT IN ('index.md','log.md','SCHEMA.md')").rowcount
        log.append(f"superseded(frontmatter) {n}")
        # 반복 보고서 패밀리: 최신 N개 외 superseded (updated_at, 없으면 created_at, path 순)
        tot = 0
        for pat, keep in NOISE_FAMILIES:
            ids = [r[0] for r in c.execute(
                "SELECT id FROM pages WHERE path LIKE ? AND status='active' "
                "ORDER BY COALESCE(updated_at,created_at,'') DESC, path DESC", (pat,))]
            old = ids[keep:]
            for i in range(0, len(old), 400):
                chunk = old[i:i + 400]
                c.execute(f"UPDATE pages SET status='superseded' WHERE id IN ({','.join('?' * len(chunk))})", chunk)
            tot += len(old)
        log.append(f"superseded(noise families) {tot}")

        # 삽입 트리거 (모든 경로 공통)
        c.execute("DROP TRIGGER IF EXISTS trg_pages_tier_ai")
        c.execute(f"""CREATE TRIGGER trg_pages_tier_ai AFTER INSERT ON pages
                      WHEN NEW.tier IS NULL OR NEW.status IS NULL BEGIN
                        UPDATE pages SET tier=COALESCE(NEW.tier, {TIER_SQL.format(p='NEW.path')}),
                                         status=COALESCE(NEW.status,'active') WHERE id=NEW.id;
                      END""")
        log.append("trigger trg_pages_tier_ai")
        c.execute("CREATE INDEX IF NOT EXISTS idx_pages_tier_status ON pages(tier,status)")

        # chunks_fts (trigram) -- 독립 저장형(non external-content) + 멱등 트리거.
        # 외부콘텐츠 FTS는 INSERT OR REPLACE(삭제 트리거 미발동) / 이중 delete 시 'malformed'로 오염됨(실측 재현).
        # 독립 저장형은 DELETE FROM chunks_fts WHERE rowid=? 가 멱등이라 어떤 쓰기 경로에서도 안전하다.
        row = c.execute("select sql from sqlite_master where name='chunks_fts'").fetchone()
        if row and "content='page_chunks'" in row[0].replace('"', "'"):
            c.execute("DROP TABLE chunks_fts"); row = None; log.append("drop legacy external-content chunks_fts")
        for t_ in ("trg_chunks_fts_ai", "trg_chunks_fts_ad", "trg_chunks_fts_au", "trg_chunks_fts_bi"):
            c.execute(f"DROP TRIGGER IF EXISTS {t_}")
        if not row:
            c.execute("CREATE VIRTUAL TABLE chunks_fts USING fts5(content, tokenize='trigram')")
            c.execute("INSERT INTO chunks_fts(rowid, content) SELECT rowid, content FROM page_chunks")
            log.append("create+populate standalone chunks_fts")
        c.execute("""CREATE TRIGGER trg_chunks_fts_bi BEFORE INSERT ON page_chunks
                     WHEN EXISTS (SELECT 1 FROM page_chunks WHERE id=NEW.id) BEGIN
                       DELETE FROM chunks_fts WHERE rowid=(SELECT rowid FROM page_chunks WHERE id=NEW.id); END""")
        c.execute("""CREATE TRIGGER trg_chunks_fts_ai AFTER INSERT ON page_chunks BEGIN
                       DELETE FROM chunks_fts WHERE rowid=new.rowid;
                       INSERT INTO chunks_fts(rowid, content) VALUES (new.rowid, new.content); END""")
        c.execute("""CREATE TRIGGER trg_chunks_fts_ad AFTER DELETE ON page_chunks BEGIN
                       DELETE FROM chunks_fts WHERE rowid=old.rowid; END""")
        c.execute("""CREATE TRIGGER trg_chunks_fts_au AFTER UPDATE OF content ON page_chunks BEGIN
                       DELETE FROM chunks_fts WHERE rowid=old.rowid;
                       INSERT INTO chunks_fts(rowid, content) VALUES (new.rowid, new.content); END""")
        log.append("chunks_fts: 4 idempotent triggers (bi/ai/ad/au)")
        if dry:
            c.execute("ROLLBACK"); log.append("DRY-RUN rolled back")
        else:
            c.execute("COMMIT")
    except Exception:
        c.execute("ROLLBACK"); raise
    print("\n".join(log))
    dist = c.execute("select tier,status,count(*) from pages group by 1,2 order by 3 desc").fetchall()
    print("tier/status:", dist)
    c.close()


def rollback(db):
    c = sqlite3.connect(db, timeout=120)
    c.execute("PRAGMA busy_timeout=120000")
    for t in ("trg_pages_tier_ai", "trg_chunks_fts_ai", "trg_chunks_fts_ad", "trg_chunks_fts_au", "trg_chunks_fts_bi"):
        c.execute(f"DROP TRIGGER IF EXISTS {t}")
    c.execute("DROP TABLE IF EXISTS chunks_fts")
    c.execute("DROP INDEX IF EXISTS idx_pages_tier_status")
    c.execute("UPDATE pages SET tier=NULL, status=NULL")
    c.commit(); print("rolled back (columns kept, values NULL)")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=os.path.expanduser("~/.nova/brain.db"))
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--rollback", action="store_true")
    a = ap.parse_args()
    rollback(a.db) if a.rollback else migrate(a.db, a.dry_run)
