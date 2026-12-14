#!/usr/bin/env python3
"""
nova_kb_search.py — NOVA KB 단일 검색 진입점 (2026-10-19)

설계 원칙
  1. brain.db를 직접 질의한다 (CLI 텍스트를 정규식으로 파싱하던 구조 제거)
  2. 3개 신호 RRF 융합: FTS5(BM25) + 제목/경로 매칭 + 벡터(sqlite-vec). 벡터 호출 실패 시 자동 폴백
  3. tier/status 필터: 기본은 curated+generated 중 active만 (ephemeral 하니스 산출물 / superseded 제외). --all 로 전체
  4. 출처 인용: 모든 결과에 path + 섹션 + 스니펫 포함. 읽기 전용.
사용:
  nova_kb_search.py "쿼리" [-k 8] [--tier curated,generated] [--type fix] [--prefix fixes/] [--all] [--json] [--mode hybrid|fts|vector]
  from nova_kb_search import search
"""
from __future__ import annotations
import argparse, json, os, re, sqlite3, sys, math
from pathlib import Path

DB = os.environ.get("NOVA_BRAIN_DB", str(Path.home() / ".nova" / "brain.db"))
RRF_K = 60
CATALOG = {"index.md", "nova_wiki_index.md", "log.md", "log-2026.md", "SCHEMA.md", "_registry.md"}

# tier 판정 (pages.metadata_json 에 tier가 없을 때 경로 규칙으로 폴백 -> migrate 후엔 컬럼 사용)
EPHEMERAL_PREFIX = ("workspace/", "nova_workspace/")
NOISE_RE = re.compile(r"(marathon|stalled|nova-patterns|nova-dream-cycle|monitoring-\d)")


def _conn():
    c = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=15)
    c.row_factory = sqlite3.Row
    vec = False
    try:
        import sqlite_vec
        c.enable_load_extension(True); sqlite_vec.load(c); c.enable_load_extension(False)
        vec = True
    except Exception:
        vec = False
    return c, vec


def _cols(c):
    return {r[1] for r in c.execute("pragma table_info(pages)")}


def _fts_query(q: str) -> str:
    """FTS5 안전 쿼리: 토큰을 따옴표로 감싸 OR 결합 (한글/기호 안전)"""
    toks = [t for t in re.findall(r"[0-9A-Za-z가-힣_]+", q) if len(t) >= 2]
    if not toks:
        return ""
    return " OR ".join(f'"{t}"' for t in toks[:24])


def _filters(cols, tiers, status, typ, prefix, include_all):
    where, params = [], []
    if not include_all:
        if "tier" in cols:
            ts = [t for t in tiers.split(",") if t]
            where.append(f"p.tier IN ({','.join('?' * len(ts))})"); params += ts
            if "status" in cols:
                where.append("COALESCE(p.status,'active')=?"); params.append(status)
        else:  # migrate 이전 폴백
            for pre in EPHEMERAL_PREFIX:
                where.append("p.path NOT LIKE ?"); params.append(pre + "%")
    if typ:
        where.append("p.page_type=?"); params.append(typ)
    if prefix:
        where.append("p.path LIKE ?"); params.append(prefix + "%")
    return (" AND " + " AND ".join(where)) if where else "", params


def _embed(q):
    sys.path.insert(0, str(Path.home() / ".hermes" / "bin"))
    try:
        import nova_brain
        v = nova_brain.get_embedding(q)
        return nova_brain.serialize_vec(v) if v else None
    except Exception:
        return None


HERMES = Path(os.environ.get("HERMES_HOME", str(Path.home() / ".hermes")))


def _search_skills(query: str, k: int) -> list[dict]:
    """스킬 SKILL.md 이름/설명/본문 토큰 매칭 (읽기 전용, 큐레이터 백업 제외)"""
    toks = [x.lower() for x in re.findall(r"[0-9A-Za-z가-힣_]+", query) if len(x) >= 2][:8]
    out = []
    if not toks:
        return out
    for f in (HERMES / "skills").rglob("SKILL.md"):
        if ".curator_backups" in f.parts or ".archive" in f.parts:
            continue
        try:
            txt = f.read_text(errors="replace")[:6000].lower()
        except Exception:
            continue
        name = f.parent.name
        hit = sum(1 for x in toks if x in txt) + 2 * sum(1 for x in toks if x in name.lower())
        if hit >= max(2, (len(toks) + 1) // 2) and any(x in name.lower() or x in txt[:600] for x in toks):
            m = re.search(r"description:\s*(.+)", txt)
            out.append({"path": f"skill:{f.parent.relative_to(HERMES / 'skills')}", "title": name, "page_type": "skill",
                        "agent": "skill", "summary": (m.group(1)[:140] if m else ""), "snip": "", "score": hit,
                        "signals": ["skill"], "is_catalog": False, "demote": False})
    out.sort(key=lambda x: -x["score"])
    return out[:k]


def _search_sessions(query: str, k: int) -> list[dict]:
    """과거 세션 메시지 trigram FTS (state.db messages_fts_trigram). 세션 단위 집계."""
    toks = [x for x in re.findall(r"[0-9A-Za-z가-힣_]+", query) if len(x) >= 3][:8]
    if not toks:
        return []
    try:
        c = sqlite3.connect(f"file:{HERMES / 'state.db'}?mode=ro", uri=True, timeout=10)
        fq = " OR ".join(f'"{x}"' for x in toks)
        rows = c.execute(
            "SELECT m.session_id, substr(m.content,1,160), m.role, rank FROM messages_fts_trigram f "
            "JOIN messages m ON m.id=f.rowid WHERE messages_fts_trigram MATCH ? ORDER BY rank LIMIT ?", (fq, k * 6)).fetchall()
    except Exception as e:
        print(f"[sessions error] {str(e)[:80]}", file=sys.stderr)
        return []
    seen, out = set(), []
    for sid, snip, role, rk in rows:
        if sid in seen:
            continue
        seen.add(sid)
        out.append({"path": f"session:{sid}", "title": f"session {sid[:12]}", "page_type": "session", "agent": role,
                    "summary": None, "snip": re.sub(r"\s+", " ", snip or ""), "score": 0.0, "signals": ["session"],
                    "is_catalog": False, "demote": False})
        if len(out) >= k:
            break
    return out


def _search_core(query: str, top_k: int = 8, tiers: str = "curated,generated", status: str = "active",
                 typ: str | None = None, prefix: str | None = None, include_all: bool = False,
                 mode: str = "hybrid", sources: str = "kb") -> list[dict]:
    c, has_vec = _conn()
    cols = _cols(c)
    flt, fparams = _filters(cols, tiers, status, typ, prefix, include_all)
    pool = max(top_k * 6, 40)
    ranks: dict[str, dict] = {}   # page_id -> {sig: rank}
    meta: dict[str, dict] = {}

    def add(sig, rows):
        for i, r in enumerate(rows, 1):
            pid = r["id"]
            ranks.setdefault(pid, {})[sig] = i
            if pid not in meta:
                meta[pid] = {k: r[k] for k in r.keys() if k != "id"}
                meta[pid]["page_id"] = pid

    sel = "p.id, p.path, p.title, p.page_type, p.agent, p.summary, substr(p.compiled_truth,1,400) AS snip" + \
          (", p.tier, p.status" if "tier" in cols else "")

    # 신호1: 청크 trigram FTS5 BM25 (한글 부분일치) -> 페이지 단위 최고 청크. chunks_fts 없으면 페이지 FTS 폴백
    if mode in ("hybrid", "fts"):
        has_cfts = c.execute("select 1 from sqlite_master where name='chunks_fts'").fetchone() is not None
        toks3 = [t_ for t_ in re.findall(r"[0-9A-Za-z가-힣_]+", query) if len(t_) >= 3][:24]
        if has_cfts and toks3:
            fq = " OR ".join(f'"{t_}"' for t_ in toks3)
            try:
                rows = c.execute(
                    f"SELECT {sel}, bm25(chunks_fts) AS s FROM chunks_fts JOIN page_chunks pc ON pc.rowid=chunks_fts.rowid "
                    f"JOIN pages p ON p.id=pc.page_id WHERE chunks_fts MATCH ? {flt} ORDER BY s LIMIT ?",
                    [fq] + fparams + [pool * 4]).fetchall()
                seen, uniq = set(), []
                for r in rows:
                    if r["id"] not in seen:
                        seen.add(r["id"]); uniq.append(r)
                add("fts", uniq[:pool])
            except sqlite3.OperationalError as e:
                print(f"[chunks_fts error] {e}", file=sys.stderr)
        else:
            fq = _fts_query(query)
            if fq:
                try:
                    rows = c.execute(
                        f"SELECT {sel}, bm25(pages_fts, 5.0, 1.0) AS s FROM pages_fts JOIN pages p ON p.rowid=pages_fts.rowid "
                        f"WHERE pages_fts MATCH ? {flt} ORDER BY s LIMIT ?", [fq] + fparams + [pool]).fetchall()
                    add("fts", rows)
                except sqlite3.OperationalError as e:
                    print(f"[fts error] {e}", file=sys.stderr)

    # 신호2: 제목/경로 토큰 매칭 (제목에 질의 토큰이 많이 포함될수록 상위)
    if mode in ("hybrid", "fts"):
        toks = [t.lower() for t in re.findall(r"[0-9A-Za-z가-힣_]+", query) if len(t) >= 2][:10]
        if toks:
            cond = " + ".join(["(CASE WHEN lower(p.title) LIKE ? OR lower(p.path) LIKE ? THEN 1 ELSE 0 END)"] * len(toks))
            prm = []
            for t in toks: prm += [f"%{t}%", f"%{t}%"]
            rows = c.execute(f"SELECT {sel}, ({cond}) AS hit FROM pages p WHERE ({cond}) >= ? {flt} "
                             f"ORDER BY hit DESC, length(p.path) ASC LIMIT ?",
                             prm + prm + [max(1, math.ceil(len(toks) * 0.6))] + fparams + [pool]).fetchall()
            add("title", rows)

    # 신호3: 벡터 (페이지 단위로 청크 최고순위 집계)
    if mode in ("hybrid", "vector") and has_vec:
        qv = _embed(query)
        if qv is not None:
            try:
                rows = c.execute(
                    f"SELECT {sel}, cv.distance AS d FROM (SELECT chunk_id, distance FROM chunk_vectors WHERE embedding MATCH ? AND K=?) cv "
                    f"JOIN page_chunks pc ON pc.id=cv.chunk_id JOIN pages p ON p.id=pc.page_id WHERE 1=1 {flt} ORDER BY cv.distance",
                    [qv, pool * 3] + fparams).fetchall()
                seen, uniq = set(), []
                for r in rows:
                    if r["id"] not in seen:
                        seen.add(r["id"]); uniq.append(r)
                add("vec", uniq[:pool])
            except Exception as e:
                print(f"[vector error] {e}", file=sys.stderr)

    out = []
    W = {"fts": 1.0, "title": 1.2, "vec": 1.0}
    for pid, sg in ranks.items():
        score = sum(W[s] / (RRF_K + r) for s, r in sg.items())
        m = meta[pid]
        name = m["path"].rsplit("/", 1)[-1]
        out.append({**m, "score": round(score, 5), "signals": sorted(sg), "is_catalog": name in CATALOG,
                    "demote": bool(NOISE_RE.search(m["path"])) or m.get("tier") == "generated"})
    # 반복 보고서(노이즈)는 동점 시 후순위
    out.sort(key=lambda x: (x["score"] * (0.6 if x["demote"] else 1.0)), reverse=True)
    c.close()
    out = out[:top_k]
    src = set(sources.split(","))
    extra = []
    if "skills" in src:
        extra += _search_skills(query, 3)
    if "sessions" in src:
        extra += _search_sessions(query, 3)
    return out + extra


# ── 질의 유형 게이트 (2026-10-19 실측: 정답셋 A~F 172문항, 홀짝 교차검증 75 대 64~65) ──
# 어휘형 질의(키워드가 문서에 그대로 있음)는 FTS가 우수하고 벡터를 섞으면 오히려 순위를 해친다.
# 의미형 질의(문서와 단어가 다름)는 FTS 1위의 질의어 포함률이 낮고 벡터가 우수하다.
# -> FTS 1위 문서의 포함률로 판별. 높으면 FTS만(임베딩 호출 생략), 낮으면 벡터 중심 융합.
GATE_COV = 0.6
GATE_W_FTS_LOW, GATE_W_VEC_LOW = 0.05, 1.0
_KB_ROOT = Path(os.environ.get("HERMES_HOME", str(Path.home() / ".hermes"))) / "kb"


def _coverage(query: str, hit: dict) -> float:
    toks = [x.lower() for x in re.findall(r"[0-9A-Za-z가-힣_]+", query) if len(x) >= 3]
    if not toks:
        return 1.0
    try:
        txt = (_KB_ROOT / hit["path"]).read_text(errors="ignore").lower()
    except Exception:
        txt = ""
    txt += " " + (hit.get("title") or "").lower() + " " + (hit.get("snip") or "").lower()
    return sum(1 for x in toks if x in txt) / len(toks)


def search(query: str, top_k: int = 8, tiers: str = "curated,generated", status: str = "active",
           typ: str | None = None, prefix: str | None = None, include_all: bool = False,
           mode: str = "hybrid", sources: str = "kb") -> list[dict]:
    if mode != "hybrid":
        return _search_core(query, top_k, tiers, status, typ, prefix, include_all, mode, sources)
    args = (tiers, status, typ, prefix, include_all)
    f = _search_core(query, 60, *args, "fts", "kb")
    extra = _extras(query, sources)
    cov = _coverage(query, f[0]) if f else 0.0
    if f and cov >= GATE_COV:
        for r in f: r["signals"] = sorted(set(r["signals"]) | {"gate:lex"})
        return f[:top_k] + extra
    v = _search_core(query, 60, *args, "vector", "kb")
    if not v:   # 임베딩 실패/빈 결과 -> FTS 폴백 (실측: 172질의 중 1건)
        for r in f: r["signals"] = sorted(set(r["signals"]) | {"gate:fallback"})
        return f[:top_k] + extra
    sc, meta = {}, {}
    for name, w, rows in (("fts", GATE_W_FTS_LOW, f), ("vec", GATE_W_VEC_LOW, v)):
        for i, r in enumerate(rows, 1):
            sc[r["path"]] = sc.get(r["path"], 0.0) + w / (RRF_K + i)
            meta.setdefault(r["path"], {**r, "signals": []})["signals"].append(name)
    out = []
    for pth, s_ in sc.items():
        m = meta[pth]; m["signals"] = sorted(set(m["signals"]) | {"gate:sem"}); m["score"] = round(s_, 5)
        out.append(m)
    out.sort(key=lambda x: x["score"] * (0.6 if x.get("demote") else 1.0), reverse=True)
    return out[:top_k] + extra


def _extras(query: str, sources: str) -> list[dict]:
    src = set(sources.split(","))
    ex = []
    if "skills" in src:
        ex += _search_skills(query, 3)
    if "sessions" in src:
        ex += _search_sessions(query, 3)
    return ex


# 2026-11-27 블라인드 비교(독립 라벨러 2명 x 20질의, 정답 없이 A/B 판정): 주석 종류별로 도움/방해가 갈렸다.
#   applies_to 3:0, uses 1:0 (도움) / derived_from 1:7, 인용 건수 1:4 (방해: 질문과 무관한 근거 문서를 가리켜 혼란).
# 표본이 작아 applies_to/uses 의 효과는 방향성만 있다. derived_from·인용 건수는 기본 끄고 환경변수로만 켠다.
GRAPH_NOTE_TYPES = {t for t in os.environ.get("NOVA_KB_NOTE_TYPES", "applies_to,uses").split(",") if t}
GRAPH_NOTE_INCOMING = os.environ.get("NOVA_KB_NOTE_INCOMING", "0") == "1"
HUB_IN = 10   # 도착 문서가 이만큼 이상 인용되면 '허브'로 보고 목록 대신 건수만 표기(허브가 결과를 도배하는 것을 막는다)


def annotate_graph(res: list, max_rel: int = 2) -> list:
    """검색 결과에 '확정된 의미 간선'을 주석으로 붙인다(점수는 바꾸지 않는다).

    실측(2026-11-26): 에이전트 확정 186건의 도착 문서가 83개뿐이고 상위 3개가 45% 라 점수에 가산하면 허브 문서가 과대 가중된다.
    그래서 순위는 그대로 두고 'derived_from X' 같은 근거 문서만 알려 준다. 간선이 없거나 DB 질의가 실패하면 조용히 원본을 돌려준다.
    """
    paths = [r.get("path") for r in res if r.get("path")]
    if not paths:
        return res
    try:
        c, _v = _conn()
        ph = ",".join("?" * len(paths))
        out = {}
        for p_, t_, dp, w in c.execute(
                f"SELECT s.path, e.edge_type, d.path, e.weight FROM knowledge_graph_edges e JOIN pages s ON s.id=e.src_page_id "
                f"JOIN pages d ON d.id=e.dst_page_id WHERE e.agent='kb_graph_agent' AND s.path IN ({ph}) ORDER BY e.weight DESC", paths):
            out.setdefault(p_, []).append({"type": t_, "to": dp, "weight": round(w, 2)})
        inc = {p_: n for p_, n in c.execute(
            f"SELECT d.path, count(*) FROM knowledge_graph_edges e JOIN pages d ON d.id=e.dst_page_id "
            f"WHERE e.agent='kb_graph_agent' AND d.path IN ({ph}) GROUP BY d.path", paths)}
        c.close()
    except Exception as e:                      # 주석은 보조 정보라 검색을 막지 않되, 실패를 숨기지 않는다(실측: 튜플 오용이 조용히 묻혔다)
        import sys
        print(f"[annotate_graph] 건너뜀: {type(e).__name__}: {str(e)[:80]}", file=sys.stderr)
        return res
    for r in res:
        rel = out.get(r.get("path"), [])
        rel = [g for g in rel if g["type"] in GRAPH_NOTE_TYPES]
        if rel:
            r["graph_out"] = rel[:max_rel]
        n = inc.get(r.get("path"), 0) if GRAPH_NOTE_INCOMING else 0
        if n:
            r["graph_in"] = n
            r["graph_hub"] = n >= HUB_IN
    return res


def main():
    ap = argparse.ArgumentParser(description="NOVA KB 단일 검색")
    ap.add_argument("query", nargs="+")
    ap.add_argument("-k", "--top-k", type=int, default=8)
    ap.add_argument("--tier", default="curated,generated")
    ap.add_argument("--status", default="active")
    ap.add_argument("--type", dest="typ")
    ap.add_argument("--prefix")
    ap.add_argument("--all", action="store_true", help="tier/status 필터 해제(ephemeral 포함)")
    ap.add_argument("--mode", choices=["hybrid", "fts", "vector"], default="hybrid")
    ap.add_argument("--sources", default="kb", help="kb,skills,sessions (콤마). 기본 kb")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    q = " ".join(a.query)
    res = search(q, a.top_k, a.tier, a.status, a.typ, a.prefix, a.all, a.mode, a.sources)
    res = annotate_graph(res)
    if a.json:
        print(json.dumps(res, ensure_ascii=False, indent=1)); return
    print(f"=== NOVA KB 검색: '{q}' (mode={a.mode}, {'ALL' if a.all else a.tier}) -> {len(res)}건 ===")
    for i, r in enumerate(res, 1):
        tag = " [CATALOG:전문로드금지]" if r["is_catalog"] else ""
        print(f"{i}. [{r['score']:.4f}] {r['title']}{tag}")
        print(f"   {r['path']}  (type={r['page_type']}, {'+'.join(r['signals'])})")
        sn = re.sub(r"\s+", " ", (r.get('summary') or r['snip'] or ""))[:110]
        if sn:
            print(f"   {sn}")
        for g in r.get("graph_out", []):
            print(f"   ↳ {g['type']}: {g['to']} ({g['weight']})")
        if r.get("graph_in"):
            print(f"   ↳ 이 문서를 근거로 인용한 문서 {r['graph_in']}건" + (" [허브]" if r.get("graph_hub") else ""))


if __name__ == "__main__":
    main()
