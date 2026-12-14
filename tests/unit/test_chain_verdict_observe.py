"""판정 레코드 observe(G1 1단계) 회귀 테스트.

observe 는 하니스가 낸 VERDICT_JSON 레코드와 현행 키워드 판정을 나란히 기록만 한다. 불변식:
 1. check_dod 의 반환값(판정)은 observe 때문에 바뀌지 않는다.
 2. 레코드가 없으면 기록하되(record_pass=None) 판정은 키워드 그대로다.
 3. 레코드와 키워드가 어긋나면 agree=False 로 남긴다(enforce 전환 판단의 근거 데이터).
 4. observe 내부 오류가 check_dod 를 막지 않는다.
"""
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "nova" / "agents" / "scripts"))
E = pytest.importorskip("nova_chain_engine")
V = ROOT / "nova" / "core" / "verdict.py"


@pytest.fixture()
def obs(tmp_path, monkeypatch):
    monkeypatch.setenv("NOVA_HOME", str(tmp_path))
    monkeypatch.setenv("NOVA_VERDICT_PY", str(V))
    monkeypatch.setattr(E, "_OBS_MOD", None)
    monkeypatch.setattr(E, "log", lambda *a, **k: None)   # 운영 체인 로그(/tmp/nova_chain_*.log)를 시험 기록으로 오염시키지 않는다
    return tmp_path / "logs" / "verdict_observe.jsonl"


def _carrier(tmp_path, gate, status):
    sys.path.insert(0, str(ROOT))
    import importlib.util
    spec = importlib.util.spec_from_file_location("vv", V)
    m = importlib.util.module_from_spec(spec)
    sys.modules["vv"] = m
    spec.loader.exec_module(m)
    (tmp_path / "f.txt").write_text("evidence")
    rec = m.write_verdict(tmp_path, gate, status, [m.file_evidence(tmp_path, "f.txt", "x")], f"{gate}.t", "")
    return m.to_carrier_line(rec)


def _rows(p):
    return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []


def test_agreement_is_logged_and_verdict_unchanged(obs, tmp_path):
    text = _carrier(tmp_path, "qa", "PASS") + "\npassed\nfailed: 0\nQA_DOD=PASS\n"
    ok, miss = E.check_dod({"assignee": "nova-qa", "result": text, "id": "t1"}, None)
    assert ok is True and miss == []
    r = _rows(obs)
    assert len(r) == 1 and r[0]["agree"] is True and r[0]["record_status"] == "PASS" and r[0]["gate"] == "qa"


def test_missing_record_is_logged_and_keyword_decides(obs):
    ok, _ = E.check_dod({"assignee": "nova-qa", "result": "passed\nfailed: 0\n", "id": "t2"}, None)
    assert ok is True                               # 키워드 판정 그대로
    r = _rows(obs)
    assert r[0]["record_pass"] is None and r[0]["agree"] is False and "no_verdict_line" in r[0]["why"]


def test_disagreement_is_recorded(obs, tmp_path):
    # 산문은 통과 키워드를 갖췄지만 레코드는 FAIL -> 프로듀서 산문 위조 시나리오
    text = _carrier(tmp_path, "qa", "FAIL") + "\npassed\nfailed: 0\n"
    ok, _ = E.check_dod({"assignee": "nova-qa", "result": text, "id": "t3"}, None)
    assert ok is True                               # observe 단계: 판정은 바꾸지 않는다
    r = _rows(obs)
    assert r[0]["keyword_pass"] is True and r[0]["record_pass"] is False and r[0]["agree"] is False


def test_agent_without_gate_is_not_logged(obs):
    E.check_dod({"assignee": "nova-dev", "result": "py_compile\nIMPORT OK", "id": "t4"}, None)
    assert _rows(obs) == []


def test_observe_errors_never_block_the_gate(obs, monkeypatch):
    monkeypatch.setenv("NOVA_VERDICT_PY", "/nonexistent/verdict.py")
    monkeypatch.setenv("NOVA_REPO", "/nonexistent")
    monkeypatch.setattr(E.Path, "home", classmethod(lambda c: Path("/nonexistent")))
    ok, miss = E.check_dod({"assignee": "nova-qa", "result": "passed\nfailed: 0\n", "id": "t5"}, None)
    assert ok is True and miss == []
