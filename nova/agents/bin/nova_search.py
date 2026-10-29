#!/usr/bin/env python3
"""
nova_search.py — NOVA 통합 검색 단일 진입점 (호환 래퍼, 2026-10-19 개편)

실체는 nova_kb_search.py (brain.db 직접 질의: 청크 trigram FTS + 제목매칭 + 벡터 RRF, tier/status 필터,
세션·스킬 소스 결합). 이 파일은 기존 호출자(kb_unified_search.py 심볼릭 링크, nova_phase0 등)의
인터페이스(search(), CLI 출력 형식, is_catalog 플래그)를 유지하는 얇은 어댑터다.
과거 구조(서브프로세스 호출 + 정규식 텍스트 파싱, 존재하지 않는 bin/kb_unified_search.py 의존)는 제거됨.
백업: ~/.nova/backups/20261019_unify/nova_search.py.bak
"""
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import nova_kb_search as _k  # noqa: E402

CATALOG_PAGES = _k.CATALOG
_MODE = {"hybrid": "hybrid", "keyword": "fts", "vector": "vector"}


def search(query: str, top_k: int = 10, mode: str = "hybrid", sources: str = "kb,skills,sessions",
           include_all: bool = False) -> list:
    """호환 반환형: [{title, path, content, rrf_score, source, is_catalog, source_type, ...}]"""
    res = _k.search(query, top_k=top_k, mode=_MODE.get(mode, "hybrid"), sources=sources, include_all=include_all)
    out = []
    for r in res:
        out.append({
            "title": r.get("title", ""),
            "path": r.get("path", ""),
            "content": (r.get("summary") or r.get("snip") or "")[:300],
            "rrf_score": r.get("score", 0.0),
            "score": r.get("score", 0.0),
            "source": "nova_kb",
            "source_type": r.get("page_type", ""),
            "signals": r.get("signals", []),
            "is_catalog": r.get("is_catalog", False),
        })
    return out


# nova_phase0 등이 탐색하는 이름
unified_search = search

if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(prog="nova_search")
    ap.add_argument("query", nargs="+")
    ap.add_argument("--top-k", type=int, default=10)
    ap.add_argument("--mode", choices=["hybrid", "vector", "keyword"], default="hybrid")
    ap.add_argument("--sources", default="kb,skills,sessions")
    ap.add_argument("--all", action="store_true", help="ephemeral/superseded 포함")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    q = " ".join(a.query)
    results = search(q, a.top_k, a.mode, a.sources, a.all)
    if a.json:
        print(json.dumps(results, ensure_ascii=False, indent=2))
    else:
        print(f"=== NOVA 통합 검색: '{q}' (mode={a.mode}) ===\n")
        for i, r in enumerate(results, 1):
            tag = " [CATALOG — read_file 전문로드 금지, search_files로 발췌]" if r.get("is_catalog") else ""
            print(f"{i}. [rrf={r['rrf_score']:.4f}] {r['title']} [{r['source_type']}|{'+'.join(r['signals'])}]{tag}")
            if r["path"]:
                print(f"   {r['path']}")
            if r["content"]:
                print(f"   {r['content'][:100]}...")
            print()
