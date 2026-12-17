#!/usr/bin/env python3
"""
kb_core.py — NOVA KB 단일 인덱서 (2026-10-19)

원칙
  1. 입력은 항상 '파일 전문'. DB의 compiled_truth([:2000] 절단본)를 청킹 입력으로 쓰지 않는다.
  2. 헤딩 경로 단위 청킹 + 문맥 접두어('제목 > H2 > H3') 를 청크 본문에 포함 -> FTS/임베딩이 문맥을 갖는다.
  3. 표/코드블록은 중간에서 자르지 않는다 (원자 블록).
  4. 청크 id 는 (path, 헤딩경로, 순번) 기반이 아니라 '내용 해시' 기반 diff 로 갱신: 변경된 청크만 교체/임베딩.
  5. 멱등: 같은 파일을 여러 번 호출해도 DB 변화 0.
순수 함수(parse/chunk)와 DB 함수를 분리해 단위 테스트 가능.
"""
from __future__ import annotations
import hashlib, re
from dataclasses import dataclass, field

TARGET = 1000      # 목표 청크 길이(문맥 접두어 제외)
HARD_MAX = 1800    # 이를 넘기면 강제 분할
MIN_CHARS = 400    # 이보다 작으면 인접 청크와 병합 (2026-10-26: 120->300. 2026-12-14: 300->400, score_depth 49.8->51.4 투영. 쌍체 부트스트랩 400질의에서 유의한 악화 없음. 롤백: 300 복원 후 kb_rechunk.py --online)
OVERLAP = 120      # 강제 분할 시 앞 청크 꼬리 중복


@dataclass
class Doc:
    title: str
    meta: dict
    body: str
    off: int = 0          # body 가 원문(text)에서 시작하는 위치(frontmatter 길이)


def parse_doc(text: str, stem: str) -> Doc:
    """frontmatter(간이 YAML) 분리 + 제목 결정(frontmatter > 첫 헤딩 > 파일명)."""
    meta, body = {}, text or ''
    m = re.match(r'\s*---\s*\n(.*?)\n---\s*\n?', body, re.S)
    if m:
        for line in m.group(1).splitlines():
            mm = re.match(r'^([A-Za-z_][\w-]*):\s*(.*)$', line)
            if mm:
                meta[mm.group(1)] = mm.group(2).strip().strip('"').strip("'")
        body = body[m.end():]
    title = meta.get('title', '')
    if not title or title in ('>', '|', '---'):
        mh = re.search(r'(?m)^#{1,3}\s+(.+?)\s*$', body)
        title = mh.group(1).strip() if mh else stem
    return Doc(title[:100], meta, body, (m.end() if m else 0))


def _blocks(body: str):
    """본문을 (헤딩경로, 블록텍스트) 의 시퀀스로. 코드펜스/표는 하나의 블록."""
    path: list[tuple[int, str]] = []
    lines = body.split('\n')
    starts = [0]
    for _l in lines:
        starts.append(starts[-1] + len(_l) + 1)
    i, n = 0, len(lines)
    buf: list[str] = []
    buf_a = [None]
    pend_i: list[int] = []

    def hp():
        return ' > '.join(h for _, h in path)

    out = []
    pend: list[str] = []          # 직전 블록 이후 등장한 헤딩 원문 줄(내용 없는 헤딩 포함) -> 합쳐진 청크에서도 헤딩이 보존되게 전달

    def add(sec, txt, tbl, a, b):
        s0 = starts[pend_i[0]] if pend_i else starts[a]      # 앞선 헤딩 줄부터 포함
        out.append((sec, txt, tbl, list(pend), s0, starts[b] - 1))
        pend.clear(); pend_i.clear()

    def flush():
        t = '\n'.join(buf).strip('\n')
        if t.strip():
            add(hp(), t, False, buf_a[0], buf_a[0] + len(buf))
        buf.clear(); buf_a[0] = None

    while i < n:
        ln = lines[i]
        mh = re.match(r'^(#{1,6})\s+(.+?)\s*$', ln)
        if mh:
            flush()
            lvl = len(mh.group(1))
            while path and path[-1][0] >= lvl:
                path.pop()
            path.append((lvl, mh.group(2).strip()))
            pend.append(ln.strip()); pend_i.append(i)
            i += 1
            continue
        if ln.lstrip().startswith('```'):                       # 코드펜스: 닫힐 때까지 원자 블록
            flush()
            j = i + 1
            while j < n and not lines[j].lstrip().startswith('```'):
                j += 1
            add(hp(), '\n'.join(lines[i:j + 1]), False, i, min(j + 1, n))
            i = j + 1
            continue
        if re.match(r'^\s*\|.*\|\s*$', ln):                      # 표: 연속된 | 행 전체가 원자 블록
            flush()
            j = i
            while j < n and re.match(r'^\s*\|.*\|\s*$', lines[j]):
                j += 1
            add(hp(), '\n'.join(lines[i:j]), True, i, j)   # True = 표(분할 시 헤더 행 반복)
            i = j
            continue
        if not ln.strip():                                       # 빈 줄 = 문단 경계
            flush()
            i += 1
            continue
        if not buf: buf_a[0] = i
        buf.append(ln)
        i += 1
    flush()
    return out


def _split_table(text: str, limit: int = HARD_MAX):
    """표가 한계를 넘으면 행 경계에서만 분할하고, 모든 조각 앞에 헤더 2행(제목행+구분행)을 반복한다."""
    rows = text.split('\n')
    head = rows[:2] if len(rows) > 2 and re.match(r'^\s*\|[\s:\-|]+\|\s*$', rows[1]) else []
    hdr = '\n'.join(head)
    pieces, cur = [], list(head)
    for r in rows[len(head):]:
        if len('\n'.join(cur + [r])) > limit and len(cur) > len(head):
            pieces.append('\n'.join(cur)); cur = list(head)
        cur.append(r)
    if len(cur) > len(head):
        pieces.append('\n'.join(cur))
    return pieces or [text]


def _split_long(text: str, limit: int = HARD_MAX, overlap: int = OVERLAP):
    """원자 블록이 HARD_MAX 초과 시: 줄 단위 -> 그래도 길면 글자 단위 + overlap."""
    if len(text) <= limit:
        return [text]
    pieces, cur = [], ''
    for ln in text.split('\n'):
        while len(ln) > limit:                                    # 한 줄이 한계 초과(로그 등)
            if cur:
                pieces.append(cur); cur = ''
            pieces.append(ln[:limit]); ln = ln[limit - overlap:]
        if len(cur) + len(ln) + 1 > limit and cur:
            pieces.append(cur); cur = (cur[-overlap:] + '\n' + ln) if overlap else ln
        else:
            cur = cur + '\n' + ln if cur else ln
    if cur:
        pieces.append(cur)
    return pieces


def chunk_doc(doc: Doc) -> list[dict]:
    """-> [{'ord','section','text','ctx'}]  ctx=문맥 접두어, 실제 색인 문자열 = ctx + '\\n' + text"""
    blocks = _blocks(doc.body)
    chunks, cur_txt, cur_sec, cur_heads, cur_s, cur_e = [], '', None, [], None, 0

    def emit():
        nonlocal cur_txt, cur_sec, cur_heads, cur_s, cur_e
        if cur_txt.strip():
            chunks.append({'section': cur_sec or '', 'text': cur_txt.strip(), 'heads': cur_heads, 's': cur_s, 'e': cur_e})
        cur_txt, cur_sec, cur_heads, cur_s, cur_e = '', None, [], None, 0

    for sec, blk, is_tbl, heads, b_s, b_e in blocks:
        first_piece = True
        for piece in (_split_table(blk) if (is_tbl and len(blk) > HARD_MAX) else _split_long(blk)):
            if cur_sec is not None and sec != cur_sec and len(cur_txt) >= MIN_CHARS:
                emit()                                           # 헤딩이 바뀌고 충분히 찼으면 경계
            if cur_txt and len(cur_txt) + len(piece) + 2 > TARGET and len(cur_txt) >= MIN_CHARS:
                emit()
            if cur_sec is None:
                cur_sec = sec                                      # 청크 첫 블록: 헤딩 경로는 ctx 접두어에 이미 있다
                cur_heads = heads                                  # (다른 청크에 병합될 때를 위해 보관)
            elif first_piece and heads:
                piece = '\n'.join(heads) + '\n\n' + piece         # 같은 청크에 합쳐지는 뒤쪽 섹션: 헤딩 원문을 본문에 보존
            first_piece = False
            cur_s = b_s if cur_s is None else min(cur_s, b_s); cur_e = max(cur_e, b_e)
            cur_txt = cur_txt + '\n\n' + piece if cur_txt else piece
    emit()
    # 너무 작은 청크는 앞 청크에 병합(같은 섹션 우선)
    merged = []
    for c in chunks:
        if merged and len(c['text']) < MIN_CHARS and len(merged[-1]['text']) + len(c['text']) <= HARD_MAX:
            hd = '\n'.join(c.get('heads') or [])               # 병합되면 이 청크의 ctx 접두어가 사라지므로 헤딩 원문을 본문에 보존
            merged[-1]['text'] += '\n\n' + (hd + '\n\n' if hd else '') + c['text']
            merged[-1]['s'] = min(merged[-1]['s'], c['s']); merged[-1]['e'] = max(merged[-1]['e'], c['e'])
        else:
            merged.append(c)
    out = []
    for k, c in enumerate(merged):
        ctx = doc.title + (' > ' + c['section'] if c['section'] else '')
        out.append({'ord': k, 'section': c['section'], 'text': c['text'], 'ctx': ctx, 'start': doc.off + c['s'], 'end': doc.off + c['e']})
    return out


def chunk_hash(path: str, ctx: str, text: str) -> str:
    return hashlib.sha256(f'{path}\x00{ctx}\x00{text}'.encode()).hexdigest()[:16]


def coverage(original: str, chunks: list[dict]) -> float:
    """원문 비공백 문자 중 청크에 보존된 비율(헤딩/frontmatter 제외 본문 기준). 1.0 이상이면 손실 없음(overlap 포함)."""
    d = parse_doc(original, 'x')
    body = re.sub(r'(?m)^#{1,6}\s+.*$', '', d.body)
    a = re.sub(r'\s+', '', body)
    b = re.sub(r'\s+', '', ''.join(c['text'] for c in chunks))
    return (len(b) / len(a)) if a else 1.0


# ───────────────────────── DB 계층 ─────────────────────────
import os, sqlite3, struct, time
from datetime import datetime, timezone
from pathlib import Path

BRAIN = os.environ.get('NOVA_BRAIN_DB', os.path.expanduser('~/.nova/brain.db'))
KB_ROOT = Path(os.environ.get('NOVA_KB_ROOT', os.path.expanduser('~/.hermes/kb')))


def _connect(db=None, timeout=60):
    c = sqlite3.connect(db or BRAIN, timeout=timeout)
    c.execute('PRAGMA busy_timeout=60000')
    try:
        import sqlite_vec
        c.enable_load_extension(True); sqlite_vec.load(c); c.enable_load_extension(False)
    except Exception:
        pass
    return c


def _page_id(path: str) -> str:
    return hashlib.sha256(path.encode()).hexdigest()[:16]


def _embed(text: str, embed_fn):
    if embed_fn is None:
        return None
    try:
        return embed_fn(text)
    except Exception:
        return None


def _default_embed():
    try:
        import sys
        sys.path.insert(0, str(Path(__file__).parent))
        import nova_brain as nb
        return nb.get_embedding
    except Exception:
        return None


# 인덱싱 제외 규칙의 단일 정의 — kb_index / kb_pipeline / reconcile 이 모두 이 값을 쓴다(서로 어긋나면 영구 불일치 또는 누락 발생)
INDEX_SKIP_FILES = {'log.md', 'index.md', 'INDEX.md', 'SCHEMA.md', '_registry.md', 'TEMPLATE.md', 'memory_pending.md',
                    'nova_wiki_index.md', 'index_hub.md', 'log-2026.md'}
INDEX_SKIP_DIRS = {'archive', 'weekly', '__pycache__', 'nova_workspace'}


def is_indexable(rel_path) -> bool:
    parts = str(rel_path).replace(chr(92), '/').split('/')
    return parts[-1].endswith('.md') and parts[-1] not in INDEX_SKIP_FILES and not (set(parts[:-1]) & INDEX_SKIP_DIRS)


def canon_path(p) -> str:
    """같은 파일이 'kb/x.md', '/home/.../kb/x.md', 'x.md' 로 따로 등록되던 문제(별칭 행 5개) 차단: 모든 입구에서 KB 루트 상대경로로 정규화."""
    s = str(p).replace(chr(92), '/')
    for pre in (str(KB_ROOT) + '/', os.path.expanduser('~/.nova/kb/'), os.path.expanduser('~/.hermes/kb/'),  'kb/', './'):
        if s.startswith(pre):
            s = s[len(pre):]
    return s


# ── 무결성 게이트 (2026-10-19) ─────────────────────────────────────────────────
# 훅(kb_guard)을 우회한 쓰기(터미널 cat>, 스크립트, NOVA 커널)도 여기서 걸러낸다.
# 규칙의 단일 출처는 scripts/kb_integrity.py + kb/schema.yaml(integrity). 로드 실패 시 fail-open(색인을 막지 않음).
#  - write_page : 파일을 쓰기 '전에' 검사 -> 오염이면 파일을 건드리지 않고 rejected (정상본 보존). 무손실 교정은 자동 적용.
#  - index_file : 이미 디스크에 있는 파일 색인 전 검사 -> 오염이면 색인하지 않고(마지막 정상 색인본 유지) kb_quarantine 에 기록.
_INTEGRITY_MOD = {'mod': None, 'tried': False}


def _load_integrity():
    """kb_integrity 를 프로세스당 1회만 로드한다. (파일마다 재로드하면 모듈 import 시 schema.yaml 을 매번 파싱 -> 색인 전체가 느려짐)
    실패하면 None -> 게이트 fail-open. 로드 실패는 재시도하지 않는다(매 파일 비용 방지)."""
    if _INTEGRITY_MOD['tried']:
        return _INTEGRITY_MOD['mod']
    _INTEGRITY_MOD['tried'] = True
    try:
        import importlib.util
        sp = os.path.join(os.environ.get('HERMES_HOME', os.path.expanduser('~/.hermes')), 'scripts', 'kb_integrity.py')
        spec = importlib.util.spec_from_file_location('kb_integrity', sp)
        mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
        _INTEGRITY_MOD['mod'] = mod
    except Exception:
        _INTEGRITY_MOD['mod'] = None
    return _INTEGRITY_MOD['mod']


def _integrity_check(rel_path: str, text: str):
    """(blocked_reasons, fixed_text|None, fixes). strict_new=False: 내용 오염만 차단(스키마 위반은 훅/점검이 담당)."""
    mod = _load_integrity()
    if mod is None:
        return [], None, []
    try:
        v = mod.validate(rel_path, text, None, strict_new=False)
        return list(v.blocked), v.fixed_text, list(v.fixes)
    except Exception:
        return [], None, []


_QUAR_CACHE = {'t': 0.0, 'paths': frozenset(), 'db': None}


def _quarantine_known(rel_path, db=None) -> bool:
    """이 경로에 미해결 격리 기록이 있는가. 읽기 전용 + 30초 캐시 — 정상 파일 색인에서 DB 쓰기 연결을 만들지 않기 위함."""
    import time as _t
    now = _t.time()
    key = str(db or BRAIN)
    if _QUAR_CACHE['db'] != key or now - _QUAR_CACHE['t'] > (5 if _QUAR_CACHE['paths'] else 30):
        paths = frozenset()
        try:
            c = sqlite3.connect('file:%s?mode=ro' % key, uri=True, timeout=5)
            try:
                paths = frozenset(r[0] for r in c.execute("select path from kb_quarantine where resolved_at is null"))
            finally:
                c.close()
        except Exception:
            pass                                           # 테이블 없음/잠김 -> 격리 기록 없음으로 간주(오염이면 reasons 경로가 따로 쓴다)
        _QUAR_CACHE.update(t=now, paths=paths, db=key)
    return rel_path in _QUAR_CACHE['paths']


_QUAR_READY = set()          # 프로세스당 DB 별 1회만 테이블 생성 (매 파일 CREATE TABLE = 쓰기 락 → sync 시간 폭증의 원인이었음)


def _quarantine_mark(con, rel_path, reasons, page_hash):
    """격리 상태가 '바뀔 때만' 쓴다. 정상 파일(대다수)은 읽기 1회로 끝나 쓰기 락을 잡지 않는다."""
    if 'q' not in _QUAR_READY:
        row = con.execute("select 1 from sqlite_master where type='table' and name='kb_quarantine'").fetchone()
        if row is None:
            if not reasons:
                return                                     # 테이블도 없고 오염도 없음 -> 아무것도 안 함
            con.execute("CREATE TABLE IF NOT EXISTS kb_quarantine (path TEXT PRIMARY KEY, reasons TEXT, content_hash TEXT, "
                        "first_seen TEXT, last_seen TEXT, resolved_at TEXT)")
        _QUAR_READY.add('q')
    cur = con.execute("select content_hash, resolved_at from kb_quarantine where path=?", (rel_path,)).fetchone()
    now = datetime.now(timezone.utc).isoformat()
    if reasons:
        _QUAR_CACHE['paths'] = frozenset(_QUAR_CACHE['paths'] | {rel_path})     # 즉시 반영(30초 TTL 대기 없이)
        if cur and cur[0] == page_hash and cur[1] is None:
            return                                         # 이미 같은 내용으로 격리 중 -> 쓰기 생략
        con.execute("INSERT INTO kb_quarantine (path,reasons,content_hash,first_seen,last_seen,resolved_at) VALUES (?,?,?,?,?,NULL) "
                    "ON CONFLICT(path) DO UPDATE SET reasons=excluded.reasons, content_hash=excluded.content_hash, "
                    "last_seen=excluded.last_seen, resolved_at=NULL", (rel_path, ' | '.join(reasons)[:600], page_hash, now, now))
    elif cur and cur[1] is None:
        con.execute("UPDATE kb_quarantine SET resolved_at=? WHERE path=? AND resolved_at IS NULL", (now, rel_path))
        _QUAR_CACHE['paths'] = frozenset(_QUAR_CACHE['paths'] - {rel_path})


_PATH_AGENT_FN = []


def _path_agent(rel_path):
    """fix_orphan._get_agent(경로 규칙) 호출. 로드 실패 시 None(기존 동작 유지)."""
    try:
        if not _PATH_AGENT_FN:
            import importlib.util
            nova_home = os.environ.get('NOVA_HOME') or os.path.expanduser('~/.nova')
            p = os.path.join(nova_home, 'engines', 'fix_orphan.py')
            spec = importlib.util.spec_from_file_location('_fo_rules', p)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            _PATH_AGENT_FN.append(mod._get_agent)
        a = _PATH_AGENT_FN[0](rel_path)
        return a if a and re.fullmatch(r'[A-Za-z0-9_.-]{1,64}', str(a)) else None
    except Exception:
        return None


def _sync_supersede_status(con, rel_path: str, doc) -> None:
    """frontmatter `superseded_by:` <-> DB pages.status 를 맞춘다(2026-12-17).
    KB 문서를 supersede 하면(스킬 unlearning-supersede 3단계) 문서에는 `superseded_by:` 가 남지만 DB status 는 active 로 남아
    검색이 폐기된 옛 버전을 계속 활성 결과로 돌려주고, 모순 탐지기가 옛/새 쌍을 '모순'으로 열어 두었다(실측: 10건 전부 active).
    규칙: 값이 있으면 superseded 로 '단방향' 전환만 한다. 되살리기(active 복원)는 하지 않는다.
    이유(실측): DB 에는 이 필드와 무관한 사유(reconcile·마이그레이션)로 superseded 인데 파일이 실재하는 행이 585건 있다.
    복원 분기를 두면 재색인(--force)이 그 행들을 일괄 active 로 되살렸다. 복원은 사람이 명시적으로(스킬 unlearning-supersede 되돌리기) 한다."""
    val = str((doc.meta or {}).get('superseded_by') or '').strip().strip('"').strip("'")
    if val and val.lower() not in ('none', 'null', '~', '-'):
        con.execute("UPDATE pages SET status='superseded' WHERE path=? AND status IS NOT 'superseded'", (rel_path,))


def index_file(rel_path: str, *, db=None, embed=True, embed_fn=None, kb_root: Path | None = None,
               text: str | None = None, meta: dict | None = None, gate: bool = True) -> dict:
    """파일 1개를 pages/page_chunks/chunk_vectors 에 동기화. 멱등.
    반환: {'status': 'unchanged'|'updated'|'created'|'missing', 'chunks_added', 'chunks_removed', 'chunks_kept', 'embedded', 'embed_failed'}"""
    rel_path = canon_path(rel_path)
    root = kb_root or KB_ROOT
    meta = meta or {}
    if text is None:                                           # 일반 경로: 파일 전문을 읽는다
        fp = root / rel_path
        if not fp.exists():
            return {'status': 'missing'}
        text = fp.read_text(errors='ignore')
    stem = Path(rel_path).stem
    if is_ephemeral(rel_path):
        embed = False                                          # 하니스 산출물은 FTS 청킹만(검색 기본에서 제외되는 계층이라 임베딩 비용을 쓰지 않는다)
    if gate and not is_ephemeral(rel_path):
        _reasons, _fixed, _fx = _integrity_check(rel_path, text)
        if _fixed is not None and not _reasons:
            _reasons = ['교정 가능한 오염(%s) — 훅을 거치지 않은 쓰기' % '; '.join(_fx)]
        if _reasons or _quarantine_known(rel_path, db):
            _gc = _connect(db)
            try:
                _quarantine_mark(_gc, rel_path, _reasons, hashlib.sha256(text.encode()).hexdigest()[:16])
                _gc.commit()
            finally:
                _gc.close()
        if _reasons:
            return {'status': 'rejected', 'reasons': _reasons, 'path': rel_path}
    doc = parse_doc(text, stem)
    _fm_agent = str(doc.meta.get('agent') or '').strip()
    _agent = meta.get('agent') or (_fm_agent if re.fullmatch(r'[A-Za-z0-9_.-]{1,64}', _fm_agent) else None)
    if not _agent:
        # 2026-10-29: 색인 직후 ~30분간 agent=NULL 이면 감사 FAIL -> 체인 NOOP 게이트가 패널 투표로 복귀해 KPI_FAIL.
        # fix_orphan 과 같은 경로 규칙을 단일 출처로 즉시 적용한다(실패하면 None 유지 = 기존 동작, fix_orphan 이 후속 보정).
        _agent = _path_agent(rel_path)
    chunks = chunk_doc(doc)
    for c in chunks:
        c['hash'] = chunk_hash(rel_path, c['ctx'], c['text'])
        c['body'] = c['ctx'] + '\n' + c['text']                 # 실제 색인 문자열(문맥 접두어 포함)
    page_hash = hashlib.sha256(text.encode()).hexdigest()[:16]
    pid = _page_id(rel_path)
    now = datetime.now(timezone.utc).isoformat()

    con = _connect(db)
    try:
        prow = con.execute('select id, content_hash from pages where path=?', (rel_path,)).fetchone()
        if prow:
            pid = prow[0]
        old = {r[0]: r[1] for r in con.execute('select id, char_count from page_chunks where page_id=?', (pid,))}
        # 구 방식 청크(section='compiled_truth'/'timeline', [:2000] 절단 기반)는 새 청킹과 중복되므로 이 파일에 한해 교체 대상으로 취급
        legacy = {r[0] for r in con.execute("select id from page_chunks where page_id=? and section in ('compiled_truth','timeline')", (pid,))}
        new_ids = {c['hash'] for c in chunks}
        add = [c for c in chunks if c['hash'] not in old]
        remove = [i for i in old if i not in new_ids]
        res = {'page_id': pid, 'path': rel_path, 'chunks_added': len(add), 'chunks_removed': len(remove), 'chunks_kept': len(chunks) - len(add), 'embedded': 0, 'embed_failed': 0}
        remove = list(dict.fromkeys(remove + [i for i in legacy if i not in new_ids]))
        res['chunks_removed'] = len(remove)
        offs = {r[0]: (r[1], r[2]) for r in con.execute('select id, char_start, char_end from page_chunks where page_id=?', (pid,))}
        offs_ok = all(offs.get(c['hash']) == (c['start'], c['end']) for c in chunks)      # 위치 정보도 최신이어야 unchanged
        if prow and prow[1] == page_hash and not add and not remove and offs_ok:
            res['status'] = 'unchanged'
            if _agent:
                con.execute('UPDATE pages SET agent=? WHERE path=? AND agent IS NOT ?', (_agent, rel_path, _agent))
            _sync_supersede_status(con, rel_path, doc)
            con.commit()
            return res

        # 임베딩은 쓰기 락 밖에서 (네트워크 지연 동안 락 보유 금지)
        vecs = {}
        if embed:
            fn = embed_fn or _default_embed()
            if len(add) > 1 and fn is not None:                   # 병렬(측정: 16건 8병렬 2.5s vs 직렬 ~10s). 쓰기 락 밖.
                from concurrent.futures import ThreadPoolExecutor
                with ThreadPoolExecutor(min(6, len(add))) as ex:
                    outs = list(ex.map(lambda c: _embed(c['body'], fn), add))
            else:
                outs = [_embed(c['body'], fn) for c in add]
            for c, v in zip(add, outs):
                if v:
                    vecs[c['hash']] = v; res['embedded'] += 1
                else:
                    res['embed_failed'] += 1

        con.execute('BEGIN IMMEDIATE')
        ct = text if len(text) <= 2000 else text[:2000]          # pages.compiled_truth 는 미리보기 전용(청킹 입력 아님)
        con.execute(
            """INSERT INTO pages (id, path, title, page_type, compiled_truth, char_count, content_hash, indexed_at, updated_at, created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(path) DO UPDATE SET title=excluded.title, page_type=COALESCE(excluded.page_type,pages.page_type),
                 compiled_truth=excluded.compiled_truth, char_count=excluded.char_count, content_hash=excluded.content_hash,
                 indexed_at=excluded.indexed_at, updated_at=excluded.updated_at""",
            (pid, rel_path, meta.get('title') or doc.title, meta.get('page_type') or doc.meta.get('type'), ct, len(text), page_hash, now, now, now))
        if _agent:
            con.execute('UPDATE pages SET agent=? WHERE path=?', (_agent, rel_path))
        for cid in remove:
            try:
                con.execute('DELETE FROM chunk_vectors WHERE chunk_id=?', (cid,))
            except sqlite3.OperationalError:
                pass
            con.execute('DELETE FROM page_chunks WHERE id=?', (cid,))
        for c in add:
            con.execute(
                """INSERT OR REPLACE INTO page_chunks (id,page_id,chunk_idx,section,content,char_count,char_start,char_end,indexed_at)
                   VALUES (?,?,?,?,?,?,?,?,?)""", (c['hash'], pid, c['ord'], c['section'], c['body'], len(c['body']), c['start'], c['end'], now))
            v = vecs.get(c['hash'])
            if v:
                try:
                    con.execute('DELETE FROM chunk_vectors WHERE chunk_id=?', (c['hash'],))
                    con.execute('INSERT INTO chunk_vectors (chunk_id, embedding) VALUES (?,?)', (c['hash'], struct.pack(f'{len(v)}f', *v)))
                except sqlite3.OperationalError:
                    res['embed_failed'] += 1
        _sync_supersede_status(con, rel_path, doc)
        # chunk_idx 재정렬(유지된 청크의 순서가 바뀐 경우)
        for c in chunks:
            con.execute('UPDATE page_chunks SET chunk_idx=?, char_start=?, char_end=? WHERE id=? AND (chunk_idx!=? OR coalesce(char_start,-1)!=? OR coalesce(char_end,-1)!=?)',
                        (c['ord'], c['start'], c['end'], c['hash'], c['ord'], c['start'], c['end']))
        con.commit()
        res['status'] = 'updated' if prow else 'created'
        return res
    except Exception:
        try:
            con.rollback()
        except Exception:
            pass
        raise
    finally:
        con.close()


EPHEMERAL_PREFIXES = ('workspace/', 'nova_workspace/')


def is_ephemeral(rel_path) -> bool:
    """하니스 실행 산출물(파일 원본이 KB 밖 ~/.nova/workspace). tier='ephemeral' 트리거 규칙과 같은 정의."""
    return canon_path(rel_path).startswith(EPHEMERAL_PREFIXES)


def write_page(path: str, content: str, *, agent: str | None = None, page_type: str | None = None,
               title: str | None = None, db=None, kb_root: Path | None = None, embed=True, embed_fn=None) -> dict:
    """페이지 '내용'을 쓰는 유일한 진입점. 호출자가 파일 없이 텍스트만 가진 경우(커널 kb_write 등)용.
      - KB 문서(그 외 경로): KB 루트에 파일을 원자적으로 쓰고 index_file 로 색인 -> 파일이 정본, DB는 파생(재색인으로 복원 가능)
      - 하니스 산출물(workspace/ 계열): 원본이 KB 밖이므로 DB 전용 행으로 색인(text 입력, 임베딩 생략)
    반환: index_file 결과(+page_id, path)."""
    rel = canon_path(path)
    meta = {k: v for k, v in (('agent', agent), ('page_type', page_type), ('title', title)) if v}
    if is_ephemeral(rel):
        return index_file(rel, db=db, kb_root=kb_root, text=content, meta=meta, embed=embed, embed_fn=embed_fn)
    root = kb_root or KB_ROOT
    fp = root / rel
    _reasons, _fixed, _fx = _integrity_check(rel, content)
    if _reasons:                                   # 오염 -> 정상 파일을 덮어쓰지 않고 거부
        try:
            _gc = _connect(db)
            try:
                _quarantine_mark(_gc, rel, _reasons, hashlib.sha256(content.encode()).hexdigest()[:16]); _gc.commit()
            finally:
                _gc.close()
        except Exception:
            pass
        return {'status': 'rejected', 'reasons': _reasons, 'path': rel, 'page_id': None}
    if _fixed is not None:                         # 무손실 교정(ANSI/줄번호)
        content = _fixed
    fp.parent.mkdir(parents=True, exist_ok=True)
    tmp = fp.with_name(fp.name + '.tmp-write')
    tmp.write_text(content, encoding='utf-8')
    os.replace(tmp, fp)
    return index_file(rel, db=db, kb_root=kb_root, meta=meta, embed=embed, embed_fn=embed_fn)


def repair_titles(db=None, dry_run=False) -> dict:
    """제목 오염('---', 빈 값, '#') 복구. 제목은 index_file 이 색인 때마다 계산하지만, 내용이 안 바뀐 오염 행은 재색인이
    unchanged 로 건너뛰므로 여기서 한 번에 고친다. 파일이 있으면 파일, 없으면 compiled_truth 로 같은 parse_doc 를 쓴다."""
    con = _connect(db)
    try:
        rows = con.execute("select id,path,title,compiled_truth from pages where title is null or trim(title)='' or title like '---%' or title='#'").fetchall()
        fixes = []
        for pid, path, title, ct in rows:
            fp = KB_ROOT / path
            txt = fp.read_text(errors='ignore') if fp.exists() else (ct or '')
            new = parse_doc(txt, Path(path).stem).title
            if new and new != title:
                fixes.append((new, pid))
        if fixes and not dry_run:
            con.execute('BEGIN IMMEDIATE')
            con.executemany('UPDATE pages SET title=? WHERE id=?', fixes)
            try:
                con.execute("INSERT INTO pages_fts(pages_fts) VALUES('rebuild')")
            except sqlite3.OperationalError:
                pass
            con.commit()
        return {'polluted': len(rows), 'fixed': len(fixes), 'dry_run': dry_run}
    finally:
        con.close()




if __name__ == '__main__':
    import sys, json
    rels = [a for a in sys.argv[1:] if not a.startswith('--')]
    for r in rels:
        print(r, json.dumps(index_file(r, embed='--no-embed' not in sys.argv), ensure_ascii=False))


def embed_missing(limit=None, db=None, embed_fn=None, workers=6, tiers=('curated', 'generated')):
    """불변식: 활성 페이지의 모든 청크는 벡터를 가진다. 벡터 없는 청크를 찾아 채운다(멱등).
    임베딩은 쓰기 락 밖에서 병렬 계산 -> 짧은 트랜잭션으로 저장."""
    con = _connect(db)
    q = ("select k.id, k.content from page_chunks k join pages p on p.id=k.page_id "
         f"where p.status='active' and p.tier in ({','.join('?'*len(tiers))}) "
         "and k.id not in (select chunk_id from chunk_vectors)")
    rows = con.execute(q + (f' limit {int(limit)}' if limit else ''), tiers).fetchall()
    con.close()
    if not rows:
        return {'missing': 0, 'embedded': 0, 'failed': 0}
    fn = embed_fn or _default_embed()
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(workers) as ex:
        outs = list(ex.map(lambda r: _embed(r[1], fn), rows))
    ok = [(r[0], v) for r, v in zip(rows, outs) if v]
    con = _connect(db)
    con.execute('BEGIN IMMEDIATE')
    for cid, v in ok:
        con.execute('INSERT OR REPLACE INTO chunk_vectors(chunk_id, embedding) VALUES (?, ?)', (cid, struct.pack(f'{len(v)}f', *v)))
    con.commit(); con.close()
    return {'missing': len(rows), 'embedded': len(ok), 'failed': len(rows) - len(ok)}
