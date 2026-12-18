#!/usr/bin/env python3
"""
nova_kb_reconcile.py — 파일 <-> brain.db 정합성 점검/정리 (2026-10-19)

불변식 (자가감사 nova_audit_ext 가 사용)
  I1  파일이 있는 활성 페이지: pages.content_hash == sha256(파일 전문)[:16]  (불일치 = 색인 누락/지연)
  I2  활성 페이지(curated/generated, 파일 존재)의 모든 청크는 벡터를 가진다
  I3  page_chunks 수 == chunks_fts 수 (고아 0)
  I4  파일이 있는데 DB에 없는 .md = 미색인  (SKIP 목록 제외)
  I5  DB-only 페이지(wiki/, memories/, nova_synthesis/ 등)는 파일 부재가 정상 -> 건드리지 않음
  I7  청크 없는 고아 벡터 -> --apply 시 삭제(검색은 JOIN 으로 이미 걸러지므로 정확도 영향 없음, 디스크/KNN 슬롯 낭비)
  I6  파일이 삭제된 일반 페이지(fixes/projects/kb/...)는 '낡은 지식' -> --apply 시 status=superseded (삭제 없음, 가역)

사용: nova_kb_reconcile.py            # 점검만 (exit 1 = 위반 있음)
      nova_kb_reconcile.py --apply    # I1 불일치/I4 미색인 재색인 + I6 superseded 표시
"""
import hashlib, json, os, sys
from pathlib import Path
HERMES = Path(os.environ.get('HERMES_HOME', os.path.expanduser('~/.hermes')))
sys.path.insert(0, str(HERMES / 'bin'))
import kb_core as k

KB = HERMES / 'kb'
DB_ONLY = ('wiki/', 'memories/', 'nova_synthesis/', 'harness/', 'workspace/', 'agents/')
SKIP, SKIP_DIRS = k.INDEX_SKIP_FILES, k.INDEX_SKIP_DIRS      # 인덱서와 동일 정의(단일 출처)
apply = '--apply' in sys.argv

con = k._connect()
pages = con.execute("select path,content_hash,tier,status from pages").fetchall()
rep = {'I1_hash_mismatch': [], 'I4_unindexed': [], 'I6_stale_file_gone': [], 'I5_db_only_ok': 0}
inDB = set()
for path, h, tier, st in pages:
    inDB.add(path)
    if st != 'active' or tier not in ('curated', 'generated') or not k.is_indexable(path):
        continue
    fp = KB / path
    if fp.exists():
        try: cur = hashlib.sha256(fp.read_text(encoding='utf-8', errors='ignore').encode()).hexdigest()[:16]
        except Exception: continue
        if h != cur: rep['I1_hash_mismatch'].append(path)
    elif path.startswith(DB_ONLY) or '/' not in path:
        rep['I5_db_only_ok'] += 1
    else:
        rep['I6_stale_file_gone'].append(path)
for md in KB.rglob('*.md'):
    rel = str(md.relative_to(KB))
    if md.name in SKIP or set(md.relative_to(KB).parts) & SKIP_DIRS or md.stat().st_size < 10: continue
    if rel not in inDB: rep['I4_unindexed'].append(rel)

rep['I2_chunks_without_vector'] = con.execute(
    "select count(*) from page_chunks k join pages p on p.id=k.page_id where p.status='active' and p.tier in('curated','generated') "
    "and k.id not in (select chunk_id from chunk_vectors)").fetchone()[0]
a = con.execute('select count(*) from page_chunks').fetchone()[0]; b = con.execute('select count(*) from chunks_fts').fetchone()[0]
rep['I3_fts_gap'] = a - b
# I7: 청크가 없는 고아 벡터(재색인으로 청크 id가 바뀌며 남은 찌꺼기). 검색 결과는 page_chunks JOIN 으로 걸러지지만
#     KNN 슬롯과 디스크를 차지한다. --apply 때만 정리한다(되돌릴 수 있게 건수를 출력).
rep['I7_orphan_vectors'] = con.execute(
    "select count(*) from chunk_vectors where chunk_id not in (select id from page_chunks)").fetchone()[0]
con.close()

if apply:
    fixed = {'reindexed': 0, 'superseded': 0}
    for p in rep['I1_hash_mismatch'] + rep['I4_unindexed']:
        try: k.index_file(p); fixed['reindexed'] += 1
        except Exception as e: print('ERR', p, repr(e)[:80])
    if rep['I6_stale_file_gone']:
        c = k._connect(); c.execute('BEGIN IMMEDIATE')
        c.executemany("update pages set status='superseded' where path=?", [(p,) for p in rep['I6_stale_file_gone']])
        c.commit(); c.close(); fixed['superseded'] = len(rep['I6_stale_file_gone'])
    if rep['I7_orphan_vectors']:
        c = k._connect(); c.execute('BEGIN IMMEDIATE')
        c.execute("delete from chunk_vectors where chunk_id not in (select id from page_chunks)")
        c.commit(); c.close(); fixed['orphan_vectors_removed'] = rep['I7_orphan_vectors']
        rep['I7_orphan_vectors'] = 0
    print('APPLY', fixed)

summary = {k_: (len(v) if isinstance(v, list) else v) for k_, v in rep.items()}
print(json.dumps(summary, ensure_ascii=False))
for key in ('I1_hash_mismatch', 'I4_unindexed', 'I6_stale_file_gone'):
    for p in rep[key][:5]: print(f'  {key}: {p}')
viol = len(rep['I1_hash_mismatch']) + len(rep['I4_unindexed']) + len(rep['I6_stale_file_gone']) + (rep['I3_fts_gap'] != 0) + (rep['I7_orphan_vectors'] > 0)
sys.exit(1 if viol else 0)
