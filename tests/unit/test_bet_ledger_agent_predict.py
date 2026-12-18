"""예측 원장 에이전트 예측(cmd_agent_predict)과 status 쌍 비교 회귀 테스트.

보호하는 불변식
 1. 이력에 변별이 없는 게이트(전부 P/전부 F/판독 3건 미만)는 예측하지 않는다 — LLM 이 이력 통과율
    한 값으로 굳는 것(기준선과 이중 집계)을 막는다.
 2. 한국어 이유가 잘린 응답이라도 앞쪽 p 는 살린다. 이유까지 못 구한 경우만 오류로 보고한다(조용히 삼키지 않는다).
 3. 범위 밖 p(0 또는 1)는 개설하지 않는다(보정 점수가 극단값이 되는 것을 막는다).
 4. status 는 같은 게이트·같은 직전 run 에 대해 두 holder 가 모두 채점된 쌍만 비교하고, 무효(superseded) 행은 제외한다.
"""
import importlib.util
import json
import sqlite3
from pathlib import Path

MOD_PATH = Path(__file__).resolve().parents[2] / "nova" / "agents" / "bin" / "nova_bet_ledger.py"

DDL = """CREATE TABLE takes (id TEXT PRIMARY KEY, page_id TEXT, kind TEXT, holder TEXT, claim TEXT, weight REAL,
 outcome TEXT, brier_score REAL, superseded_by TEXT, created_at TEXT, updated_at TEXT, source TEXT, evidence TEXT)"""


def _load():
    spec = importlib.util.spec_from_file_location("nova_bet_ledger_t", MOD_PATH)
    assert spec is not None and spec.loader is not None, MOD_PATH
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _Brain:
    def __init__(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.execute(DDL)
        self._n = 0

    def add_take(self, holder, page, kind, claim, weight=None, source=None, evidence=None):
        self._n += 1
        tid = f"t{self._n:04d}"
        self.conn.execute(
            "INSERT INTO takes(id,page_id,kind,holder,claim,weight,created_at,updated_at,source,evidence)"
            " VALUES(?,?,?,?,?,?,?,?,?,?)", (tid, None, kind, holder, claim, weight, "t", "t", source, evidence))
        return tid


def _run(mod, monkeypatch, history, reply):
    monkeypatch.setattr(mod, "_history", lambda g, n=8: history[g])
    monkeypatch.setattr(mod, "_evidence_brief", lambda g: "신호")
    monkeypatch.setattr(mod, "_latest_run", lambda g: ".run_x")
    brain = _Brain()
    opened = mod.cmd_agent_predict(brain, lambda prompt, max_tokens=0, **kw: reply)   # 운영 call_llm 은 role= 도 넘긴다
    return brain, opened


HIST = {"qa": "PFFFPFFF", "go_nogo": "FFFFFFF", "kpi_evaluate": "FFFFFFFF"}


def test_skips_gates_without_history_variation(monkeypatch):
    mod = _load()
    _, opened = _run(mod, monkeypatch, HIST, '{"p": 0.7, "reason": "ok"}')
    gates = [o[0] for o in opened]
    assert gates == ["qa"], gates
    skipped = [g for g, _ in mod.cmd_agent_predict.last_skipped]
    assert set(skipped) == {"go_nogo", "kpi_evaluate"}


def test_skips_when_history_too_short(monkeypatch):
    mod = _load()
    hist = {"qa": "PF", "go_nogo": "??F", "kpi_evaluate": "PPPP"}
    _, opened = _run(mod, monkeypatch, hist, '{"p": 0.5, "reason": "x"}')
    assert opened == []


def test_truncated_reply_keeps_p(monkeypatch):
    mod = _load()
    _, opened = _run(mod, monkeypatch, HIST, '{"p": 0.8, "reason": "최근 6연속 불통과')
    assert [(g, p) for g, p, _ in opened] == [("qa", 0.8)]


def test_garbage_reply_is_reported_not_swallowed(monkeypatch):
    mod = _load()
    _, opened = _run(mod, monkeypatch, HIST, "모르겠습니다")
    assert opened == []
    errs = mod.cmd_agent_predict.last_errors
    assert errs and errs[0][0] == "qa" and "p" in errs[0][1]


def test_extreme_p_is_not_opened(monkeypatch):
    mod = _load()
    for bad in ('{"p": 1.0, "reason": "x"}', '{"p": 0.0, "reason": "x"}'):
        _, opened = _run(mod, monkeypatch, HIST, bad)
        assert opened == [], bad


def test_status_pairs_only_same_run_and_ignores_voided():
    mod = _load()
    b = _Brain()

    def add(holder, gate, p, out, run, void=False):
        ev = json.dumps({"gate": gate, "opened_after_run": run})
        b.add_take(holder, None, "bet", "c", weight=p, source=f"bet:{gate}", evidence=ev)
        tid = f"t{b._n:04d}"
        b.conn.execute("UPDATE takes SET outcome=?, brier_score=?, superseded_by=? WHERE id=?",
                       (out, (p - (1.0 if out == "yes" else 0.0)) ** 2 if out else None,
                        "void:x" if void else None, tid))

    add("baseline-rate", "qa", 0.25, "yes", ".run_a")      # 쌍 1: baseline Brier 0.5625
    add("llm-predictor", "qa", 0.80, "yes", ".run_a")      # llm Brier 0.04 -> llm 승
    add("baseline-rate", "qa", 0.25, "no", ".run_b")       # 쌍 없음(llm 이 다른 run)
    add("llm-predictor", "qa", 0.80, "no", ".run_c")
    add("baseline-rate", "qa", 0.50, "yes", ".run_z", void=True)   # 무효 -> 제외
    out = mod.cmd_status(b)
    assert "1쌍" in out and "1/1쌍" in out, out
    assert "baseline-rate   n=  2" in out, out      # 무효 1건이 빠져 2건
