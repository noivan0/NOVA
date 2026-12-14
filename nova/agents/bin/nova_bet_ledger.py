#!/usr/bin/env python3
"""nova_bet_ledger.py — 예측(bet) 원장: 열기(open) → 게시된 판정으로 닫기(resolve) → 보정(nova_calibration).

설계 원칙 (2026-12-12)
- 새 테이블/인프라 없음. 기존 takes 컬럼(kind='bet', weight=확률, evidence=JSON, outcome, brier_score)을 채운다.
- 예측은 결과 게시 '이전'에만 연다: evidence.opened_after_run 과 같은 run 의 판정으로는 닫지 않는다.
- 확신도(p)는 호출자가 준다. 코드 상수 금지. baseline-rate 예측자는 과거 통과율(라플라스 평활)이라 '기준선'일 뿐
  보정 지표를 좋아 보이게 만드는 용도가 아니다 — 에이전트 예측이 이 기준선보다 Brier 가 낮아야 의미가 있다.
- 체인 엔진/하니스는 수정하지 않는다(판정 산출물만 읽는다).

사용:
  nova_bet_ledger.py open --holder H --gate go_nogo --p 0.3 [--claim TEXT]
  nova_bet_ledger.py resolve
  nova_bet_ledger.py baseline        # baseline-rate 예측자: 게이트별 열린 bet 이 없으면 하나 연다
  nova_bet_ledger.py status
"""
import argparse, json, os, sys, sqlite3, glob
from pathlib import Path
from datetime import datetime, timezone

sys.path.insert(0, str(Path(__file__).resolve().parent))
NOVA_HOME = Path(os.environ.get("NOVA_HOME", str(Path.home() / ".nova")))
WS = NOVA_HOME / "workspace"

# gate → (판정 파일, PASS 판독 함수). 판독 불가/파일 없음 → None(닫지 않는다, fail-closed)
def _read_go_nogo(d: Path):
    f = d / "verdict.json"
    if not f.exists(): return None
    s = json.loads(f.read_text(encoding="utf-8")).get("status")
    return None if s is None else (s == "PASS")

def _read_kpi(d: Path):
    f = d / "kpi_panel_verdict.json"
    if not f.exists(): return None
    v = json.loads(f.read_text(encoding="utf-8")).get("panel_pass")
    return None if v is None else bool(v)

LEDGER_PAGE = "status/nova-dream-cycle.md"   # 기존 상태 페이지에 걸어 page_id 를 채운다(새 페이지 생성 없음)

GATES = {"go_nogo": _read_go_nogo, "kpi_evaluate": _read_kpi}


def _latest_run(gate: str):
    try:
        return json.loads((WS / gate / "latest_run.json").read_text(encoding="utf-8")).get("run_id")
    except Exception:
        return None


def _outcome_of(gate: str, run_id: str):
    d = WS / gate / run_id
    if not d.is_dir():
        return None
    try:
        return GATES[gate](d)
    except Exception:
        return None


def _brain():
    import nova_brain
    return nova_brain.NovaBrain()


def history_pass_rate(gate: str):
    """보존된 run 폴더들의 판정으로 (통과 수, 전체 수)."""
    ok = tot = 0
    for d in glob.glob(str(WS / gate / ".run_*")):
        try:
            r = GATES[gate](Path(d))
        except Exception:
            r = None
        if r is None: continue
        tot += 1; ok += 1 if r else 0
    return ok, tot


def cmd_open(brain, holder, gate, p, claim=None, source_extra=None):
    if gate not in GATES: raise SystemExit(f"gate 는 {list(GATES)} 중 하나")
    if not (0.0 < p < 1.0): raise SystemExit("p 는 0<p<1 (0/1 확신은 보정 불가)")
    run = _latest_run(gate)
    claim = claim or f"다음 {gate} 판정은 PASS 다"
    ev = json.dumps({"gate": gate, "opened_after_run": run,
                     "opened_at": datetime.now(timezone.utc).isoformat(), "source_extra": source_extra},
                    ensure_ascii=False)
    # 같은 holder/gate 에 열린 bet 이 있으면 중복 개설하지 않는다
    dup = brain.conn.execute(
        "SELECT id FROM takes WHERE kind='bet' AND holder=? AND outcome IS NULL AND superseded_by IS NULL AND source=?",
        (holder, f"bet:{gate}")).fetchone()
    if dup:
        return None
    # add_take 의 id 는 holder:claim:오늘 → 같은 날 같은 claim 이면 무시되므로, 열린 bet 이 닫힌 날 재개설 시 충돌 방지로 run 을 claim 에 넣는다
    claim = f"{claim} (직전 run={run})"
    tid = brain.add_take(holder, LEDGER_PAGE, "bet", claim, weight=float(p), source=f"bet:{gate}", evidence=ev)
    return tid


def cmd_resolve(brain):
    rows = brain.conn.execute(
        "SELECT id, holder, weight, evidence, source FROM takes WHERE kind='bet' AND outcome IS NULL "
        "AND superseded_by IS NULL AND source LIKE 'bet:%'").fetchall()
    done = []
    for tid, holder, p, ev, src in rows:
        try:
            e = json.loads(ev or "{}"); gate = e["gate"]
        except Exception:
            continue
        latest = _latest_run(gate)
        if not latest or latest == e.get("opened_after_run"):
            continue                       # 새 판정이 아직 없다
        res = _outcome_of(gate, latest)
        if res is None:
            continue                       # 판독 불가 → 닫지 않는다
        o = 1.0 if res else 0.0
        e.update({"resolved_run": latest, "resolved_at": datetime.now(timezone.utc).isoformat(), "gate_pass": bool(res)})
        brier = (float(p) - o) ** 2
        brain.conn.execute("UPDATE takes SET evidence=?, updated_at=? WHERE id=?",
                           (json.dumps(e, ensure_ascii=False), datetime.now(timezone.utc).isoformat(), tid))
        brain.resolve_take(tid, "yes" if res else "no", brier)
        done.append({"id": tid, "holder": holder, "gate": gate, "p": p, "pass": bool(res), "brier": round(brier, 4)})
    return done


def cmd_baseline(brain):
    opened = []
    for gate in GATES:
        ok, tot = history_pass_rate(gate)
        p = (ok + 1) / (tot + 2)                       # 라플라스 평활 → 0<p<1 보장
        tid = cmd_open(brain, "baseline-rate", gate, round(p, 4),
                       claim=f"다음 {gate} 판정은 PASS 다 [기준선: 과거 {ok}/{tot} 통과]")
        if tid: opened.append((gate, round(p, 4), f"{ok}/{tot}"))
    return opened


AGENT_HOLDER = "llm-predictor"

def _history(gate, n=8):
    """최근 n개 run 의 (시각 순) 통과 여부 문자열. 예: 'FFFPF' — 예측자는 이것과 최신 근거 요약만 본다(결과는 못 본다)."""
    runs = sorted(glob.glob(str(WS / gate / ".run_*")), key=os.path.getmtime)[-n:]
    out = []
    for d in runs:
        try:
            r = GATES[gate](Path(d))
        except Exception:
            r = None
        out.append("?" if r is None else ("P" if r else "F"))
    return "".join(out)

def _evidence_brief(gate):
    """다음 판정에 영향을 줄 최신 입력 요약(결과 아님). go_nogo: 심판이 받을 근거 크기, kpi: 결정론 점검."""
    try:
        if gate == "go_nogo":
            ws = WS
            sizes = {f: (ws / h / f).stat().st_size for h, f in (("code_review", "review.md"), ("code_review", "security_report.md"),
                                                                   ("code_review", "quality_report.md"), ("qa", "qa_report.md")) if (ws / h / f).exists()}
            return f"근거 파일 크기(B): {sizes}"
        run = _latest_run(gate)
        v = json.loads((WS / gate / run / "kpi_panel_verdict.json").read_text(encoding="utf-8"))
        return f"직전 결정론 점검: {v.get('deterministic_checks')}, 직전 패널 득표 {v.get('pass_votes')}/{v.get('total_votes')}"
    except Exception:
        return "(요약 불가)"

def cmd_agent_predict(brain, call_llm):
    """LLM 예측자: 게이트별로 열린 bet 이 없을 때만 다음 판정의 통과 확률을 묻고 연다. 결과를 보지 않은 상태에서만 연다.
    p 는 LLM 이 낸 값을 검증해 (0.02~0.98) 범위로만 제한한다. 값을 우리가 정하지 않는다. 이유는 evidence 에 남긴다."""
    opened = []
    for gate in GATES:
        dup = brain.conn.execute("SELECT 1 FROM takes WHERE kind='bet' AND holder=? AND outcome IS NULL AND superseded_by IS NULL AND source=?",
                                 (AGENT_HOLDER, f"bet:{gate}")).fetchone()
        if dup: continue
        hist = _history(gate)
        prompt = (f"게이트 '{gate}' 의 다음 판정이 PASS 일 확률을 추정하라.\n최근 판정 이력(오래된→최신, P=통과 F=불통과 ?=판독불가): {hist}\n"
                  f"{_evidence_brief(gate)}\n규칙: 이력과 근거만 사용하고, 모르면 이력의 통과 비율에 가깝게 답하라. "
                  f"JSON 한 줄만: {{\"p\": 0.0~1.0, \"reason\": \"한 문장\"}}")
        try:
            raw = call_llm(prompt, max_tokens=200)
            import re as _re
            m = _re.search(r"\{.*\}", raw or "", _re.S)
            d = json.loads(m.group(0))
            p = float(d["p"])
        except Exception:
            continue
        if not (0.0 < p < 1.0): continue
        p = min(0.98, max(0.02, p))
        tid = cmd_open(brain, AGENT_HOLDER, gate, round(p, 3),
                       claim=f"다음 {gate} 판정은 PASS 다 [LLM 예측: {str(d.get('reason'))[:80]}]",
                       source_extra={"history": hist, "predictor": "llm"})
        if tid: opened.append((gate, round(p, 3), hist))
    return opened


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    o = sub.add_parser("open"); o.add_argument("--holder", required=True); o.add_argument("--gate", required=True)
    o.add_argument("--p", type=float, required=True); o.add_argument("--claim")
    sub.add_parser("resolve"); sub.add_parser("baseline"); sub.add_parser("status"); sub.add_parser("agent")
    a = ap.parse_args()
    brain = _brain()
    try:
        if a.cmd == "open":
            print(cmd_open(brain, a.holder, a.gate, a.p, a.claim))
        elif a.cmd == "resolve":
            print(json.dumps(cmd_resolve(brain), ensure_ascii=False))
        elif a.cmd == "agent":
            from nova_llm import call_llm
            print(json.dumps(cmd_agent_predict(brain, call_llm), ensure_ascii=False))
        elif a.cmd == "baseline":
            print(json.dumps(cmd_baseline(brain), ensure_ascii=False))
        else:
            for r in brain.conn.execute("SELECT holder, source, round(weight,3), outcome, brier_score FROM takes WHERE kind='bet' ORDER BY created_at DESC LIMIT 20"):
                print(tuple(r))
    finally:
        brain.close() if hasattr(brain, "close") else None


if __name__ == "__main__":
    main()
