#!/usr/bin/env python3
"""
kb_curate.py — KB 단일 운영: 구 wiki 의 '관리 기능'을 KB 파일 자체에 제자리 적용 (2026-10-19)

wiki 는 KB 의 사본(97.7%)이라 폐기하고, wiki 가 하던 기능만 KB 로 가져온다. 사본/신규 파일을 만들지 않는다.
  links   : 교차링크 보강 — 본문이 다른 KB 문서의 '제목'을 언급하면 [[링크]]로 바꾸고, 유효 링크가 2개 미만이면
            '## 관련 문서' 에 관련 문서(같은 디렉터리 + 임베딩/FTS 근접)를 추가한다 (SCHEMA: 페이지당 최소 2링크)
  dead    : 깨진 [[링크]] 보고(자동 수정은 해석 가능한 단일 후보일 때만)
  stale   : 90일+ 미수정 curated 목록 (LLM 재작성 안 함 — 보고만. 근거 없는 재작성은 정확도를 해친다)
변화 없으면 파일을 쓰지 않는다. 쓴 파일은 kb_core.index_file 로 즉시 재색인한다. 기본은 dry-run.

  python3 kb_curate.py links [--apply] [--limit N]
  python3 kb_curate.py dead
  python3 kb_curate.py stale
"""
import re, sys, os, time, json, collections
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent))
import kb_core

KB = kb_core.KB_ROOT
LINK = re.compile(r'\[\[([^\]|#]+)(?:#[^\]|]*)?(?:\|[^\]]*)?\]\]')
SECTION = '## 관련 문서'
SKIP_PREFIX = ('status/', 'agents/', 'memory_archive/', 'raw/', 'wiki/')   # 생성물/원본은 손대지 않는다
MIN_TITLE = 6


def _fm_split(t):
    m = re.match(r'\A---\n.*?\n---\n?', t, re.S)
    return (t[:m.end()], t[m.end():]) if m else ('', t)


def load_index():
    con = kb_core._connect()
    rows = con.execute("select path,title,tier from pages where status='active' and tier in ('curated','generated')").fetchall()
    con.close()
    pages = [r for r in rows if (KB / r[0]).exists() and kb_core.is_indexable(r[0])]
    paths = {r[0] for r in pages}
    stems = collections.defaultdict(list)
    for p, _t, _ in pages:
        stems[Path(p).stem.lower()].append(p)
    return pages, paths, stems


def resolve(target, paths, stems, here=None):
    t = target.strip().removeprefix('kb/').removesuffix('.md')
    if t == 'index': return 'index.md' if (KB / 'index.md').exists() else None
    if (KB / (t + '.md')).exists(): return t + '.md'
    m = stems.get(Path(t).stem.lower(), [])
    if len(m) == 1: return m[0]
    if len(m) > 1 and here:                                   # 같은 디렉터리 우선
        same = [x for x in m if Path(x).parent == Path(here).parent]
        if len(same) == 1: return same[0]
    return None


def valid_links(text, paths, stems, here):
    out = set()
    for l in LINK.findall(text):
        d = resolve(l, paths, stems, here)
        if d and d != here: out.add(d)
    return out


def _page_vectors(path_set):
    """페이지별 대표 벡터 = 해당 페이지 청크 벡터의 평균 (DB에 이미 있는 벡터만 사용, 외부 호출 없음)."""
    import struct
    con = kb_core._connect()
    ids = {r[0]: r[1] for r in con.execute("select id,path from pages where status='active'")}
    acc = {}
    for pid, vec in con.execute("select k.page_id, v.embedding from chunk_vectors v join page_chunks k on k.id=v.chunk_id"):
        pth = ids.get(pid)
        if pth not in path_set: continue
        n = len(vec) // 4
        f = struct.unpack(f'{n}f', vec)
        if pth not in acc: acc[pth] = [list(f), 1]
        else:
            a_, c_ = acc[pth]
            for i in range(n): a_[i] += f[i]
            acc[pth][1] += 1
    con.close()
    out = {}
    for pth, (v, c_) in acc.items():
        norm = sum(x * x for x in v) ** 0.5 or 1.0
        out[pth] = [x / norm for x in v]
    return out


_VEC = None


def related(path, title, pages, text, k=3, exclude=(), min_sim=0.55):
    """관련 문서 = 임베딩 코사인 근접(평균 청크 벡터). 임계값 미만이면 링크하지 않는다(억지 연결 금지)."""
    global _VEC
    if _VEC is None:
        _VEC = _page_vectors({p for p, _t, tier in pages if tier == 'curated' and not p.startswith(SKIP_PREFIX)})
    v = _VEC.get(path)
    if not v: return []
    sc = []
    for p, u in _VEC.items():
        if p == path or p in exclude: continue
        s_ = sum(a * b for a, b in zip(v, u))
        if s_ >= min_sim: sc.append((s_, p))
    sc.sort(reverse=True)
    return [p for _, p in sc[:k]]


def plan_links(limit=None):
    pages, paths, stems = load_index()
    titles = {p: t for p, t, _ in pages if t and len(t) >= MIN_TITLE}
    changes = []
    for p, title, tier in pages:
        if tier != 'curated' or p.startswith(SKIP_PREFIX): continue
        text = (KB / p).read_text(errors='ignore')
        fm, body = _fm_split(text)
        have = valid_links(text, paths, stems, p)
        new_body = body
        added_inline = []
        if len(have) < 2:
            # (a) 본문에 다른 문서 '제목'이 그대로 언급되면 링크로 (첫 1회, 코드/기존 링크 밖)
            for q, qt in titles.items():
                if len(have) + len(added_inline) >= 2: break
                if q == p or q in have or q.startswith(SKIP_PREFIX) or (KB / q).stem == 'index': continue
                if qt in new_body and f'[[{Path(q).with_suffix("")}' not in new_body:
                    idx = new_body.find(qt)
                    pre = new_body[max(0, idx - 2):idx]
                    if '[[' in pre or '`' in pre: continue
                    new_body = new_body[:idx] + f'[[{Path(q).with_suffix("")}|{qt}]]' + new_body[idx + len(qt):]
                    added_inline.append(q)
            have2 = have | set(added_inline)
            # (b) 아직 2개 미만이면 '## 관련 문서' 에 근접 문서 추가
            need = 2 - len(have2)
            extra = []
            if need > 0:
                extra = related(p, title or Path(p).stem, pages, new_body, k=need + 1, exclude=have2)[:max(need, 2) if need > 0 else 0]
            if extra:
                lines = ''.join(f'- [[{Path(x).with_suffix("")}]] — {titles.get(x, Path(x).stem)}\n' for x in extra)
                if SECTION in new_body:
                    new_body = new_body.replace(SECTION, SECTION + '\n' + lines.rstrip('\n'), 1)
                else:
                    new_body = new_body.rstrip('\n') + f'\n\n{SECTION}\n' + lines
            if new_body != body:
                changes.append({'path': p, 'before': len(have), 'inline': added_inline, 'extra': extra, 'new': fm + new_body})
        if limit and len(changes) >= limit: break
    return changes


def cmd_links(apply=False, limit=None):
    ch = plan_links(limit)
    print(f'링크 보강 대상 {len(ch)}개 (유효 링크 2개 미만이던 curated 문서)')
    for c in ch[:6]: print(f"  {c['path'][:60]:60s} 기존{c['before']} +본문링크{len(c['inline'])} +관련문서{len(c['extra'])}")
    if not apply:
        print('(dry-run: 파일 변경 없음. --apply 로 적용)'); return ch
    done = 0
    for c in ch:
        fp = KB / c['path']
        if fp.read_text(errors='ignore') == c['new']: continue
        fp.write_text(c['new'], encoding='utf-8')
        r = kb_core.index_file(c['path'])
        done += 1
    print(f'적용 {done}개 파일 (재색인 포함)')
    return ch


def cmd_dead():
    pages, paths, stems = load_index()
    dead = collections.defaultdict(list)
    for p, _t, _ in pages:
        for l in LINK.findall((KB / p).read_text(errors='ignore')):
            if resolve(l, paths, stems, p) is None: dead[l].append(p)
    print(f'깨진 링크 대상 {len(dead)}종 / 총 {sum(len(v) for v in dead.values())}건')
    for l, v in sorted(dead.items(), key=lambda x: -len(x[1]))[:15]: print(f'  {len(v):3d}  [[{l}]]  예: {v[0]}')


def cmd_stale(days=90):
    pages, _, _ = load_index()
    old = sorted(((time.time() - (KB / p).stat().st_mtime) / 86400, p) for p, _t, tier in pages if tier == 'curated' and not p.startswith(SKIP_PREFIX))
    old = [(int(d), p) for d, p in old[::-1] if d > days]
    print(f'{days}일+ 미수정 curated {len(old)}개 (보고만 — 자동 재작성 안 함)')
    for d, p in old[:10]: print(f'  {d:4d}일  {p}')


if __name__ == '__main__':
    a = sys.argv[1:]
    cmd = a[0] if a else 'links'
    lim = int(a[a.index('--limit') + 1]) if '--limit' in a else None
    if cmd == 'links': cmd_links('--apply' in a, lim)
    elif cmd == 'dead': cmd_dead()
    elif cmd == 'stale': cmd_stale()
    else: print(__doc__)
