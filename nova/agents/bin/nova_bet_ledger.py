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

def _read_qa(d: Path):
    f = d / "report.md"
    if not f.exists(): return None
    import re as _re
    m = _re.search(r"QA_DOD=([A-Z_]+)", f.read_text(encoding="utf-8", errors="ignore"))
    return None if not m else (m.group(1) in ("PASS", "NOOP_PASS"))

LEDGER_PAGE = "status/nova-dream-cycle.md"   # 기존 상태 페이지에 걸어 page_id 를 채운다(새 페이지 생성 없음)

GATES = {"go_nogo": _read_go_nogo, "kpi_evaluate": _read_kpi, "qa": _read_qa}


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
        if gate == "qa":
            import importlib.util as _iu
            _p = NOVA_HOME / "harnesses" / "qa" / "plugins" / "nova_noop_state.py"
            _sp = _iu.spec_from_file_location("nova_noop_state", _p); _m = _iu.module_from_spec(_sp); _sp.loader.exec_module(_m)
            st = _m.evaluate()
            return (f"QA 직전 결정론 신호(nova_noop_state): noop={st.get('noop')}, 감사 FAIL={st.get('audit_failed')}건, "
                    f"수정 대상 없음={st.get('targets_none')}, 사유={st.get('reasons')}. noop=true 이면 테스트 0건도 NOOP_PASS 로 통과, "
                    f"false 이면 테스트 0건은 FAIL.")
        run = _latest_run(gate)
        v = json.loads((WS / gate / run / "kpi_panel_verdict.json").read_text(encoding="utf-8"))
        return f"직전 결정론 점검: {v.get('deterministic_checks')}, 직전 패널 득표 {v.get('pass_votes')}/{v.get('total_votes')}"
    except Exception:
        return "(요약 불가)"

def cmd_agent_predict(brain, call_llm):
    """LLM 예측자: 게이트별로 열린 bet 이 없을 때만 다음 판정의 통과 확률을 묻고 연다. 결과를 보지 않은 상태에서만 연다.
    p 는 LLM 이 낸 값을 검증해 (0.02~0.98) 범위로만 제한한다. 값을 우리가 정하지 않는다. 이유는 evidence 에 남긴다."""
    opened = []; skipped = []; errors = []
    for gate in GATES:
        dup = brain.conn.execute("SELECT 1 FROM takes WHERE kind='bet' AND holder=? AND outcome IS NULL AND superseded_by IS NULL AND source=?",
                                 (AGENT_HOLDER, f"bet:{gate}")).fetchone()
        if dup: continue
        hist = _history(gate)
        known = [c for c in hist if c in "PF"]
        # 이력에 변별이 없으면(전부 P 또는 전부 F, 또는 판독 3건 미만) LLM 은 이력 통과율 한 값으로 굳어(실측 p=0.07 x6) 기준선과
        # 같은 정보를 이중 집계한다 -> 정보가 없는 게이트는 예측하지 않는다(기준선 bet 이 이미 있다).
        if len(known) < 3 or len(set(known)) < 2:
            skipped.append((gate, hist)); continue
        prompt = (f"게이트 '{gate}' 의 다음 판정이 PASS 일 확률을 추정하라.\n최근 판정 이력(오래된→최신, P=통과 F=불통과 ?=판독불가): {hist}\n"
                  f"{_evidence_brief(gate)}\n규칙: 이력과 근거만 사용하고, 모르면 이력의 통과 비율에 가깝게 답하라. "
                  f"JSON 한 줄만: {{\"p\": 0.0~1.0, \"reason\": \"한 문장\"}}")
        try:
            raw = call_llm(prompt, max_tokens=600, role="researcher")     # 200 은 한국어 이유 문장이 잘려 파싱 실패(실측 1/5)
            import re as _re
            m = _re.search(r"\{.*\}", raw or "", _re.S)
            if not m:
                # 잘린 응답이라도 p 는 앞에서 나온다 -> p 만 살리고 이유는 비운다
                m2 = _re.search(r'"p"\s*:\s*([0-9.]+)', raw or "")
                if not m2: raise ValueError("응답에서 p 를 찾지 못함: " + repr((raw or "")[:60]))
                d = {"p": float(m2.group(1)), "reason": "(응답 잘림 — p 만 사용)"}
            else:
                d = json.loads(m.group(0))
            p = float(d["p"])
        except Exception as _e:
            errors.append((gate, str(_e)[:120])); continue     # 조용히 삼키지 않는다 — 호출부가 보고한다
        if not (0.0 < p < 1.0): continue
        p = min(0.98, max(0.02, p))
        tid = cmd_open(brain, AGENT_HOLDER, gate, round(p, 3),
                       claim=f"다음 {gate} 판정은 PASS 다 [LLM 예측: {str(d.get('reason'))[:80]}]",
                       source_extra={"history": hist, "predictor": "llm"})
        if tid: opened.append((gate, round(p, 3), hist))
    cmd_agent_predict.last_skipped = skipped; cmd_agent_predict.last_errors = errors
    return opened


def cmd_status(brain) -> str:
    """holder 별 Brier 와 '같은 run 을 두고 겨룬' 예측 쌍 비교. 무효(superseded) 행은 제외한다.
    쌍 비교가 핵심이다: 기준선과 LLM 예측이 같은 게이트·같은 직전 run 에 대해 서로 다른 p 를 냈을 때만 우열을 말할 수 있다."""
    q = brain.conn.execute(
        "SELECT holder, source, weight, outcome, brier_score, evidence FROM takes "
        "WHERE kind='bet' AND superseded_by IS NULL AND source LIKE 'bet:%'").fetchall()
    lines, by_holder, open_n, pairs = [], {}, {}, {}
    for holder, src, w, out, br, ev in q:
        if out is None:
            open_n[holder] = open_n.get(holder, 0) + 1; continue
        b = br if br is not None else (float(w) - (1.0 if out == "yes" else 0.0)) ** 2
        by_holder.setdefault(holder, []).append(b)
        try: key = (src, json.loads(ev or "{}").get("opened_after_run"))
        except Exception: continue
        pairs.setdefault(key, {})[holder] = b
    lines.append("holder 별 채점(무효 제외)")
    for h, bl in sorted(by_holder.items()):
        lines.append(f"  {h:15} n={len(bl):3}  Brier평균={sum(bl)/len(bl):.4f}  열린 bet={open_n.get(h, 0)}")
    for h, n in open_n.items():
        if h not in by_holder: lines.append(f"  {h:15} n=  0  (채점 전)  열린 bet={n}")
    both = [v for v in pairs.values() if AGENT_HOLDER in v and "baseline-rate" in v]
    lines.append(f"같은 run 쌍 비교(llm-predictor vs baseline-rate): {len(both)}쌍")
    if both:
        w = sum(1 for v in both if v[AGENT_HOLDER] < v["baseline-rate"])
        lines.append(f"  llm 이 더 낮은(좋은) Brier: {w}/{len(both)}쌍. 표본 5쌍 미만이면 우열 판단 보류")
    else:
        lines.append("  아직 쌍이 없다 — 같은 run 에서 두 holder 가 모두 채점되면 비교한다")
    return "\n".join(lines)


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
            print(cmd_status(brain))
    finally:
        brain.close() if hasattr(brain, "close") else None


if __name__ == "__main__":
    main()
