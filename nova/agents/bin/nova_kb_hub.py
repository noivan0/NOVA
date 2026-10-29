#!/usr/bin/env python3
"""
nova_kb_hub.py — brain.db에서 KB 탐색 허브(kb/index_hub.md)를 생성한다 (멱등, 읽기전용 DB 접근).
 - index.md(340KB, 자동 append 대상)는 건드리지 않는다. 사람/에이전트는 이 허브(100줄 이내)에서 시작해
   nova_kb_search.py 로 들어간다.
 - 내용: 검색 사용법 / 영역별(curated 기준) 문서수 + 최신 문서 / 반복 보고서 롤업(활성 N, 격리 M) / 건강 지표
 - 내용이 (생성시각 제외) 바뀐 경우에만 파일을 쓴다 -> kb_watcher 이벤트 폭주 방지
"""
import os
import hashlib, re, sqlite3, sys
from datetime import datetime
from pathlib import Path

DB = os.path.expanduser('~/.nova/brain.db')
OUT = Path(os.path.expanduser('~/.hermes/kb/index_hub.md'))
AREAS = [('fixes/', '오류 원인·해결 (재발 방지)'), ('projects/', '프로젝트 상태·맥락'), ('lessons/', '교훈'),
         ('config/', '설정·엔드포인트·환경'), ('concepts/', '개념·원칙'), ('core/', '핵심 원칙'), ('agents/', '에이전트별 기록'),
         ('user/', '사용자 프로필')]
FAMILIES = [('projects/nova-roop-marathon-status-%', '마라톤 상태 보고'), ('fixes/nova-marathon%-monitoring-%', '마라톤 모니터링'),
            ('fixes/nova-roop-marathon-%-stalled-%', '마라톤 정체 보고'), ('agents/nova-patterns-%', '패턴 일지'), ('%nova-dream-cycle-%', 'Dream 사이클')]


def main():
    c = sqlite3.connect(f'file:{DB}?mode=ro', uri=True, timeout=30)
    L = []
    L += ['---', 'title: KB 탐색 허브 (자동 생성)', 'created: 2026-10-19', 'updated: __TS__', 'type: concept',
          'tags: [kb, index, search, hub]', 'confidence: high', '---', '',
          '# KB 탐색 허브', '',
          '> brain.db 에서 자동 생성 (`~/.hermes/bin/nova_kb_hub.py`). 직접 수정 금지. 전체 카탈로그는 [[index]], 규칙은 [[SCHEMA]].', '',
          '## 1. 찾는 법 (한 곳으로 통일)', '',
          '```', 'python3 ~/.hermes/bin/nova_kb_search.py "질문" -k 8 [--prefix fixes/] [--type fix] [--sources kb,skills,sessions] [--all] [--json]', '```',
          '- 기본: curated+generated, status=active 만 (하니스 산출물·낡은 반복 보고서 제외). `--all` 로 전체.',
          '- 신호: 청크 FTS(한글 부분일치) + 제목/경로 + 벡터 → RRF. 결과마다 path 출처 표시. `[CATALOG]` 표시는 전문로드 금지(grep 발췌).', '']
    tiers = c.execute("select tier,status,count(*) from pages group by 1,2").fetchall()
    d = {(t, s): n for t, s, n in tiers}
    L += ['## 2. 규모', '', '| tier | active | superseded |', '|---|---|---|']
    for t in ('curated', 'generated', 'ephemeral'):
        L.append(f"| {t} | {d.get((t,'active'),0)} | {d.get((t,'superseded'),0)} |")
    L.append('')
    L += ['## 3. 영역별 (curated·active)', '']
    for pre, desc in AREAS:
        n = c.execute("select count(*) from pages where tier='curated' and status='active' and path like ?", (pre + '%',)).fetchone()[0]
        if not n:
            continue
        rows = c.execute("select path,title from pages where tier='curated' and status='active' and path like ? "
                         "order by coalesce(updated_at,created_at,'') desc, path desc limit 5", (pre + '%',)).fetchall()
        L.append(f'### {pre} — {desc} ({n}건)')
        for p, t in rows:
            nm = re.sub(r'\.md$', '', p)
            L.append(f"- [[{nm}]] — {(t or '')[:60]}")
        L.append('')
    L += ['## 4. 반복 보고서 롤업 (원본 보존, 검색에선 최신 일부만 active)', '', '| 계열 | 전체 | active | 격리(superseded) |', '|---|---|---|---|']
    for pat, nm in FAMILIES:
        tot, act = c.execute("select count(*), sum(status='active') from pages where path like ?", (pat,)).fetchone()
        L.append(f"| {nm} | {tot} | {act or 0} | {(tot or 0)-(act or 0)} |")
    L.append('')
    h = c.execute("select score_overall,score_coverage,score_depth,takes_total,measured_at from brain_health order by id desc limit 1").fetchone()
    if h:
        L += ['## 5. 건강 지표 (최신 측정)', '', f'- overall {h[0]} / coverage {h[1]} / depth {h[2]} / takes {h[3]} / 측정 {h[4][:16]}', '']
    body = '\n'.join(L)
    key = hashlib.md5(body.replace('__TS__', '').encode()).hexdigest()
    new = body.replace('__TS__', datetime.now().strftime('%Y-%m-%d'))
    if OUT.exists() and key == hashlib.md5(re.sub(r'(?m)^updated: .*$', 'updated: ', OUT.read_text()).replace('updated: ', 'updated: ', 1).encode()).hexdigest():
        print('hub unchanged'); return
    # 변경 감지는 (updated 줄 제외) 내용 해시로
    old = OUT.read_text() if OUT.exists() else ''
    strip = lambda s: re.sub(r'(?m)^updated: .*$', '', s)
    if strip(old) == strip(new):
        print('hub unchanged'); return
    OUT.write_text(new)
    print('hub written', len(new), 'chars,', new.count('\n'), 'lines')


if __name__ == '__main__':
    main()
