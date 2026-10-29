#!/usr/bin/env python3
"""청크/벡터 누락 페이지 보충 (멱등). tier in (curated, generated), status=active 만 대상. ephemeral 제외.
DB의 compiled_truth/timeline 으로 직접 청킹 -> page_chunks(+chunks_fts 트리거) + chunk_vectors.
사용: python nova_chunk_backfill.py [--limit N] [--tiers curated,generated] [--no-embed]
"""
import os
import argparse, sys, time
sys.path.insert(0, os.path.expanduser('~/.hermes/bin'))
from datetime import datetime, timezone
import nova_brain as nb

ap = argparse.ArgumentParser()
ap.add_argument('--limit', type=int, default=100000)
ap.add_argument('--tiers', default='curated,generated')
ap.add_argument('--no-embed', action='store_true')
ap.add_argument('--budget', type=int, default=240, help='초 단위 시간 예산')
a = ap.parse_args()

b = nb.NovaBrain()
conn = b.conn
conn.execute('PRAGMA busy_timeout=60000')
tiers = a.tiers.split(',')
rows = conn.execute(
    f"SELECT p.id,p.path,p.compiled_truth,p.timeline FROM pages p WHERE p.tier IN ({','.join('?'*len(tiers))}) "
    "AND COALESCE(p.status,'active')='active' AND NOT EXISTS (SELECT 1 FROM page_chunks k WHERE k.page_id=p.id) "
    "ORDER BY CASE p.tier WHEN 'curated' THEN 0 ELSE 1 END, p.char_count LIMIT ?", (*tiers, a.limit)).fetchall()
print('대상 페이지', len(rows))
t0 = time.time(); done = pages_no_chunks = nchunks = nvec = fail_emb = 0
for r in rows:
    if time.time() - t0 > a.budget:
        print('시간예산 소진 -> 남은 페이지는 다음 실행에서 이어서 처리(멱등)'); break
    pid = r['id']
    chunks = nb.chunk_text(r['compiled_truth'] or '', 'compiled_truth') + nb.chunk_text(r['timeline'] or '', 'timeline')
    if not chunks:
        pages_no_chunks += 1; continue
    now = datetime.now(timezone.utc).isoformat()
    # 2026-10-19: 네트워크(임베딩) 호출을 쓰기 락 밖에서 먼저 끝낸다. 이전 구현은 INSERT 후 임베딩을 호출해
    # 락을 20초+ 보유 -> kb_pipeline(timeout=15)이 'database is locked'로 실패시켰다(실측 재현).
    prepared = []
    for idx, ch in enumerate(chunks):
        cid = b._chunk_id(pid, idx, ch['section'])
        v = None if a.no_embed else nb.get_embedding(ch['content'])
        if not a.no_embed and not v:
            fail_emb += 1
        prepared.append((cid, idx, ch, v))
    try:
        for cid, idx, ch, v in prepared:   # 이 구간은 순수 로컬 쓰기(밀리초)
            conn.execute("INSERT OR REPLACE INTO page_chunks (id,page_id,chunk_idx,section,content,char_count,indexed_at) VALUES (?,?,?,?,?,?,?)",
                         (cid, pid, idx, ch['section'], ch['content'], len(ch['content']), now))
            nchunks += 1
            if v:
                conn.execute("INSERT OR REPLACE INTO chunk_vectors (chunk_id, embedding) VALUES (?,?)", (cid, nb.serialize_vec(v)))
                nvec += 1
        conn.commit(); done += 1
    except Exception as e:
        conn.rollback(); print('FAIL', r['path'][:60], repr(e)[:80])
print(f'완료 pages={done} chunks={nchunks} vectors={nvec} emb_fail={fail_emb} 청킹불가(내용빈약)={pages_no_chunks} {time.time()-t0:.0f}s')
