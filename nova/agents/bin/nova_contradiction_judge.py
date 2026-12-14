#!/usr/bin/env python3
"""nova_contradiction_judge.py — 모순 감지 재가동(S3). 같은 페이지 안의 활성 takes 쌍 중 어휘가 겹치되 동일하지 않은 후보만 LLM 판정.

원칙 (2026-12-12)
- 기본은 읽기 전용(--apply 없으면 판정 결과만 출력). 변경은 가역: 삭제 없음, superseded_by + 사유만. 고위험은 큐에만.
- 판정 라벨: duplicate | outdated | refuted | scope_differs | compatible | unsure.
  자동 supersede 는 'outdated'(더 새로운 쪽이 낡은 쪽을 대체한다고 판정 + 증거 문구 인용)만, 그것도 holder/kind 가
  config 성격이 아닐 때. refuted 는 사람 승인 큐(contradictions.status='open'). unsure 는 status='deferred'(기록만, 건강 지표 제외). 나머지는 resolved.
- 모든 판정은 contradictions 테이블에 take_a/take_b(실제 take id), page_a/page_b, severity, score, resolution(JSON 사유)로 남긴다.
- 한 번에 N쌍 상한. 이미 판정된 쌍(contradictions 에 있음)은 건너뛴다.
"""
import argparse, itertools, json, os, re, sys, hashlib
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
TOK = lambda s: set(re.findall(r"[가-힣A-Za-z0-9_]{2,}", (s or "").lower()))
RISK_RE = re.compile(r"(config|endpoint|credential|secret|token|key|password|포트|엔드포인트|경로|SOUL|정책|승인)", re.I)
LABELS = ("duplicate", "outdated", "refuted", "scope_differs", "compatible", "unsure")

PROMPT = """두 개의 지식 항목(A, B)이 같은 문서에서 나왔다. 두 항목의 관계를 판정하라.
라벨(정확히 하나): duplicate(같은 내용), outdated(한쪽이 시간이 지나 낡았고 다른 쪽이 그것을 대체), refuted(한쪽이 다른 쪽이 틀렸음을 보인다),
scope_differs(범위·조건이 달라 둘 다 참), compatible(충돌 없음), unsure(알 수 없음).
규칙: 어느 한쪽 문장을 그대로 인용하지 못하면 evidence 는 빈 문자열로 두고 unsure 로 답하라. 추측하지 마라.
JSON 한 줄만 출력: {{"label":"...","newer":"A|B|none","evidence":"인용 문구(없으면 빈 문자열)","confidence":0.0~1.0}}

[A] ({ta}) {a}
[B] ({tb}) {b}
"""


def candidates(conn, limit_pages=300, lo=0.35, hi=0.9, max_pairs=50, seed_order="random()"):
    pages = [r[0] for r in conn.execute(
        f"SELECT page_id FROM takes WHERE superseded_by IS NULL AND page_id IS NOT NULL AND id IS NOT NULL "
        f"AND kind IN ('fact','insight','lesson','pattern') GROUP BY page_id HAVING COUNT(*) BETWEEN 2 AND 40 "
        f"ORDER BY {seed_order} LIMIT ?", (limit_pages,))]
    out = []
    for p in pages:
        rows = conn.execute("SELECT id, claim, created_at, holder, kind FROM takes WHERE page_id=? AND superseded_by IS NULL "
                            "AND id IS NOT NULL AND kind IN ('fact','insight','lesson','pattern')", (p,)).fetchall()
        for a, b in itertools.combinations(rows, 2):
            ta, tb = TOK(a[1]), TOK(b[1])
            if not ta or not tb: continue
            j = len(ta & tb) / len(ta | tb)
            if (a[1] or "").startswith("KB 문서:") and (b[1] or "").startswith("KB 문서:"):
                continue   # 제목 복제 take(양쪽 모두 'KB 문서:' 접두)는 판정 가치 없음 — 실측 14쌍 중 9쌍이 이 유형이었다
            if lo <= j < hi:
                done = conn.execute("SELECT 1 FROM contradictions WHERE (take_a=? AND take_b=?) OR (take_a=? AND take_b=?)",
                                    (a[0], b[0], b[0], a[0])).fetchone()
                if not done: out.append((j, p, a, b))
            if len(out) >= max_pairs: return out
    return out


def _parse(raw):
    m = re.search(r"\{.*\}", raw or "", re.S)
    if not m: return None
    try: return json.loads(m.group(0))
    except Exception: return None


def judge(a, b, call):
    prompt = PROMPT.format(ta=(a[2] or "")[:10], a=(a[1] or "")[:600], tb=(b[2] or "")[:10], b=(b[1] or "")[:600])
    # 300 토큰은 인용(evidence)이 긴 한국어 응답을 중간에 자른다(실측 6쌍 중 2쌍). 잘리면 한 번 더 크게 다시 묻는다.
    d = None
    for mt in (800, 1600):
        raw = call(prompt, max_tokens=mt)
        d = _parse(raw)
        if d is not None: break
    if d is None:
        # 판정 자체가 실패한 것이지 '알 수 없음'이라는 판정이 아니다 -> 호출부가 기록하지 않고 다음 주기에 다시 시도한다.
        return {"label": "error", "newer": "none", "evidence": "", "confidence": 0.0, "_parse_failed": True, "_raw": (raw or "")[:120]}
    if d.get("label") not in LABELS: d["label"] = "unsure"
    # 증거 인용 검증: 인용문이 A 또는 B 원문에 실재해야 한다. 아니면 unsure 로 강등(환각 방지)
    ev = (d.get("evidence") or "").strip()
    if d["label"] in ("outdated", "refuted") and (not ev or (ev not in (a[1] or "") and ev not in (b[1] or ""))):
        d["_downgraded_from"] = d["label"]; d["label"] = "unsure"
    return d


def run(conn, call, apply=False, max_pairs=20, limit_pages=300):
    cands = candidates(conn, limit_pages=limit_pages, max_pairs=max_pairs)
    res = []
    now = datetime.now(timezone.utc).isoformat()
    for j, page, a, b in cands:
        d = judge(a, b, call)
        res.append((j, page, a, b, d))
        if d.get("_parse_failed"): continue      # 실패는 모순도 'unsure' 도 아니다: 기록하지 않는다(open 이 늘어 health 가 깎이는 것을 막는다)
        if not apply: continue
        # 새 쪽이 B 인지 A 인지는 created_at 으로도 교차 확인(LLM 의 newer 만 믿지 않는다)
        newer_by_time = "A" if (a[2] or "") > (b[2] or "") else "B"
        lab = d["label"]
        cid = hashlib.sha256(f"{a[0]}:{b[0]}".encode()).hexdigest()[:16]
        sev = "high" if lab in ("refuted", "outdated") else ("low" if lab in ("duplicate", "compatible", "scope_differs") else "medium")
        # 'unsure'(판단 불가)는 모순이 아니다. open 으로 두면 brain 의 score_consistency 가 개당 3점씩 깎여 health 가 떨어진다(실측 13건=-39).
        # 상태 'deferred' 로 기록만 남기고(사유·인용 보존) 지표에서 뺀다. 같은 쌍은 이미 판정된 것으로 다시 묻지 않는다.
        status = "open" if lab == "refuted" else ("deferred" if lab == "unsure" else "resolved")
        auto = 0
        if lab == "outdated" and d.get("newer") == newer_by_time and float(d.get("confidence") or 0) >= 0.8 \
                and not RISK_RE.search((a[1] or "") + (b[1] or "")) and a[3] == b[3]:
            old, new = (b, a) if newer_by_time == "A" else (a, b)
            conn.execute("UPDATE takes SET superseded_by=?, updated_at=? WHERE id=? AND superseded_by IS NULL", (new[0], now, old[0]))
            auto = 1; status = "resolved"
        elif lab == "outdated":
            status = "open"          # 자동 폐기 조건(신뢰도·시간순·위험어 아님·같은 holder) 미충족 → 사람 승인 큐
        res_note = json.dumps({"label": lab, "newer": d.get("newer"), "evidence": d.get("evidence"),
                               "confidence": d.get("confidence"), "auto_superseded": bool(auto), "judge": "llm", "at": now},
                              ensure_ascii=False)
        conn.execute("INSERT OR IGNORE INTO contradictions (id,take_a,take_b,status,resolution,created_at,severity,page_a,page_b,score,auto_resolved) "
                     "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                     (cid, a[0], b[0], status, res_note, now, sev, page, page, float(d.get("confidence") or 0), auto))
    if apply: conn.commit()
    return res


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true"); ap.add_argument("--max-pairs", type=int, default=20)
    ap.add_argument("--db"); a = ap.parse_args()
    import sqlite3
    from nova_llm import call_llm
    path = a.db or str(Path.home() / ".nova" / "brain.db")
    conn = sqlite3.connect(path, timeout=60) if a.apply else sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=60)
    res = run(conn, call_llm, apply=a.apply, max_pairs=a.max_pairs)
    from collections import Counter
    print(Counter(r[4]["label"] for r in res))
    for j, p, x, y, d in res:
        print(f"[{d['label']:13}] j={j:.2f} newer={d.get('newer')} conf={d.get('confidence')} ev={str(d.get('evidence'))[:50]!r}")
        print("   A:", (x[1] or "")[:110].replace("\n", " ")); print("   B:", (y[1] or "")[:110].replace("\n", " "))


if __name__ == "__main__":
    main()
