"""verdict.py(게이트 판정 레코드 계약) 모듈 단위 테스트.

규칙: PASS/NOOP_PASS 는 file(sha256)/metric 증거가 있어야 하고, 없으면 FAIL 로 낮춘다(fail-closed).
다른 게이트·다른 run 의 레코드는 받지 않는다. 카드 운반 줄은 정확히 1개일 때만 인정한다.
(엔진·프로듀서 통합 테스트는 플레이북 세대의 chain_engine 에 묶여 있어 여기에는 포함하지 않는다.)
"""
import json

import pytest

from nova.core import verdict as V


def _ws(tmp_path):
    w = tmp_path / ".run_abc123"
    w.mkdir()
    return w


def test_pass_without_hard_evidence_is_downgraded_to_fail(tmp_path):
    rec = V.build("qa", "PASS", [{"kind": "note", "ref": "x", "detail": "trust me"}], "t")
    assert rec["status"] == "FAIL"
    ok, _ = V.is_pass(rec, "qa")
    assert not ok


def test_pass_with_missing_or_empty_file_evidence_fails(tmp_path):
    ws = _ws(tmp_path)
    (ws / "empty.txt").write_text("")
    for name in ("nope.txt", "empty.txt"):
        rec = V.build("qa", "PASS", [V.file_evidence(ws, name)], "t")
        assert rec["status"] == "FAIL", name


def test_real_file_evidence_passes_and_is_hashed(tmp_path):
    ws = _ws(tmp_path)
    (ws / "raw.txt").write_text("5 passed")
    rec = V.write_verdict(ws, "qa", "PASS", [V.file_evidence(ws, "raw.txt")], "t")
    assert rec["status"] == "PASS" and rec["run_id"] == ".run_abc123"
    assert V.is_pass(rec, "qa", ".run_abc123")[0]
    assert not V.is_pass(rec, "qa", ".run_other")[0]          # 다른 실행의 레코드 재사용 차단
    assert (ws / "verdict.json").exists()


def test_gate_mismatch_rejected(tmp_path):
    ws = _ws(tmp_path)
    (ws / "raw.txt").write_text("ok")
    rec = V.build("go_nogo", "PASS", [V.file_evidence(ws, "raw.txt")], "t")
    assert not V.is_pass(rec, "qa")[0]


def test_invalid_status_and_malformed_rejected():
    assert V.build("qa", "MAYBE", [], "t")["status"] == "FAIL"
    for bad in (None, [], "PASS", {"status": "PASS"}, {"schema": 1, "status": "PASS", "gate": "qa", "by": "t", "evidence": "x"}):
        assert not V.is_pass(bad, "qa")[0]


def test_carrier_requires_exactly_one_line():
    rec = V.build("qa", "FAIL", [], "t")
    line = V.to_carrier_line(rec)
    assert V.extract_carrier("# 보고\n" + line + "\n본문")[0] == rec
    assert V.extract_carrier("본문만")[0] is None
    assert V.extract_carrier(line + "\n" + line)[0] is None            # 중복 = 인용/위조 가능성 -> 불인정
    assert V.extract_carrier("VERDICT_JSON: {broken")[0] is None
    assert V.extract_carrier("  VERDICT_JSON: " + "{}")[0] is None      # 줄 머리가 정확해야 함
