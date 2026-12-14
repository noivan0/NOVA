"""모순 판정기의 응답 파싱 회귀 테스트.

실측: max_tokens=300 에서 인용(evidence)이 긴 한국어 응답이 중간에 잘려 JSON 파싱이 실패했고(6쌍 중 2쌍),
그 실패가 'unsure(알 수 없음) confidence=0.0' 판정으로 기록되어 open 모순이 쌓였다. open 모순은
brain.score_consistency 를 깎아 health 를 낮춘다(02:18 74.3 -> 03:41 66.5). 파싱 실패는 판정이 아니므로
기록하지 않고 더 큰 토큰으로 다시 묻는다.
"""
import importlib.util
import sqlite3
from pathlib import Path

MOD_PATH = Path(__file__).resolve().parents[2] / "nova" / "agents" / "bin" / "nova_contradiction_judge.py"


def _load():
    spec = importlib.util.spec_from_file_location("nova_contradiction_judge_t", MOD_PATH)
    assert spec is not None and spec.loader is not None, MOD_PATH
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


A = ("a1", "requirements.txt에 PyYAML이 누락되어 CI가 실패한다", "2026-12-01", "h1")
B = ("b1", "requirements.txt에 PyYAML이 누락되어 CI가 10회 연속 실패한다", "2026-12-02", "h2")
FULL = '{"label":"duplicate","newer":"none","evidence":"","confidence":0.8}'
CUT = '{"label":"duplicate","newer":"none","evidence":"requirements.txt에 PyYAML이 누락'


def test_retries_with_larger_budget_when_first_reply_is_cut():
    mod = _load()
    seen = []

    def call(prompt, max_tokens=0):
        seen.append(max_tokens)
        return CUT if len(seen) == 1 else FULL

    d = mod.judge(A, B, call)
    assert d["label"] == "duplicate" and d["confidence"] == 0.8
    assert seen[0] >= 800 and seen[1] > seen[0], seen


def test_unparseable_is_marked_failed_not_unsure():
    mod = _load()
    d = mod.judge(A, B, lambda prompt, max_tokens=0: CUT)
    assert d.get("_parse_failed") is True
    assert d["label"] == "error"        # 'unsure' 가 아니다


def test_run_does_not_record_parse_failures(monkeypatch):
    mod = _load()
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE contradictions (id TEXT PRIMARY KEY, take_a TEXT, take_b TEXT, status TEXT, resolution TEXT,"
                 " created_at TEXT, severity TEXT, page_a TEXT, page_b TEXT, score REAL, auto_resolved INTEGER)")
    conn.execute("CREATE TABLE takes (id TEXT, page_id TEXT, kind TEXT, claim TEXT, created_at TEXT, holder TEXT,"
                 " superseded_by TEXT)")
    monkeypatch.setattr(mod, "candidates", lambda conn, limit_pages=300, max_pairs=20: [(0.5, "p1", A, B)], raising=True)
    res = mod.run(conn, lambda prompt, max_tokens=0: CUT, apply=True)
    assert res and res[0][4].get("_parse_failed")
    assert conn.execute("SELECT count(*) FROM contradictions").fetchone()[0] == 0


def test_unsure_is_deferred_not_open_so_health_is_not_penalised(monkeypatch):
    """unsure 는 모순이 아니다. open 으로 두면 brain 의 consistency 점수가 쌍당 깎인다(실측 13건 = -39점)."""
    mod = _load()
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE contradictions (id TEXT PRIMARY KEY, take_a TEXT, take_b TEXT, status TEXT, resolution TEXT,"
                 " created_at TEXT, severity TEXT, page_a TEXT, page_b TEXT, score REAL, auto_resolved INTEGER)")
    conn.execute("CREATE TABLE takes (id TEXT, page_id TEXT, kind TEXT, claim TEXT, created_at TEXT, holder TEXT,"
                 " superseded_by TEXT)")
    monkeypatch.setattr(mod, "candidates", lambda conn, limit_pages=300, max_pairs=20: [(0.5, "p1", A, B)], raising=True)
    reply = '{"label":"unsure","newer":"none","evidence":"","confidence":0.3}'
    mod.run(conn, lambda prompt, max_tokens=0: reply, apply=True)
    assert conn.execute("SELECT status FROM contradictions").fetchall() == [("deferred",)]
    # 같은 쌍은 이미 판정된 것으로 보고 다시 묻지 않는다(status 가 무엇이든)
    calls = []
    mod.run(conn, lambda prompt, max_tokens=0: calls.append(1) or reply, apply=True)
    assert conn.execute("SELECT count(*) FROM contradictions").fetchone()[0] == 1


def test_refuted_still_goes_to_human_queue(monkeypatch):
    mod = _load()
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE contradictions (id TEXT PRIMARY KEY, take_a TEXT, take_b TEXT, status TEXT, resolution TEXT,"
                 " created_at TEXT, severity TEXT, page_a TEXT, page_b TEXT, score REAL, auto_resolved INTEGER)")
    conn.execute("CREATE TABLE takes (id TEXT, page_id TEXT, kind TEXT, claim TEXT, created_at TEXT, holder TEXT,"
                 " superseded_by TEXT)")
    monkeypatch.setattr(mod, "candidates", lambda conn, limit_pages=300, max_pairs=20: [(0.5, "p1", A, B)], raising=True)
    mod.run(conn, lambda prompt, max_tokens=0: '{"label":"refuted","newer":"B","evidence":"x","confidence":0.9}', apply=True)
    assert conn.execute("SELECT status, severity FROM contradictions").fetchall() == [("open", "high")]
