"""go_nogo / reverse_engineer 하니스 인라인 스크립트 회귀 테스트.

보호하는 불변식
 1. go_nogo.dod_verify 는 판정 줄(GO/LGTM/NO-GO/BLOCK)이 없거나 불명확하면 GO 를 찍지 않는다(fail-closed).
    예전에는 근거와 무관하게 'GO LGTM DoD complete' 를 하드코딩해 항상 통과했다.
 2. Lane C(역전불가 변경)면 자동 판정을 건너뛰고 사람 승인(NEEDS_HUMAN_APPROVAL)으로 전환한다.
 3. 판정 레코드 모듈을 못 찾아도(외부 경로) 판정은 줄 규칙대로 나온다(레코드는 관찰용).
 4. reverse_engineer 는 저장소 밖 도구가 없으면 즉시 원인을 알리고 실패한다(분석을 흉내 내지 않는다).
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent.parent


def _phase(harness: str, pid: str) -> dict:
    raw = yaml.safe_load((REPO / "harnesses" / harness / "harness.yaml").read_text(encoding="utf-8"))
    return next(p for p in raw["phases"] if p["id"] == pid)


def _run_dod(tmp_path: Path, monkeypatch, checkpoint: str | None, blast: str | None = None) -> str:
    monkeypatch.setenv("NOVA_VERDICT_PY", str(tmp_path / "does_not_exist.py"))
    if checkpoint is not None:
        (tmp_path / "checkpoint.md").write_text(checkpoint, encoding="utf-8")
    if blast is not None:
        (tmp_path / "blast_radius_report.txt").write_text(blast, encoding="utf-8")
    ns: dict = {"workspace": tmp_path}
    exec(compile(_phase("go_nogo", "dod_verify")["command"], "go_nogo.dod_verify", "exec"), ns)
    return ns["output"]


@pytest.mark.parametrize("text", ["GO\n근거 충분", "## LGTM\n모두 확인", "**GO** - 문제 없음", "> GO"])
def test_clear_approval_passes(tmp_path, monkeypatch, text):
    out = _run_dod(tmp_path, monkeypatch, text)
    assert "DoD complete" in out and "NO-GO" not in out


@pytest.mark.parametrize("text", [None, "", "   \n", "검토했으나 결론을 못 냈다", "NO-GO: 증거 부족", "BLOCK: 보안 이슈"])
def test_missing_or_unclear_or_negative_does_not_pass(tmp_path, monkeypatch, text):
    out = _run_dod(tmp_path, monkeypatch, text)
    assert "DoD complete" not in out
    assert "NO-GO" in out


def test_prose_containing_go_midline_is_not_approval(tmp_path, monkeypatch):
    out = _run_dod(tmp_path, monkeypatch, "결과: 아직 GO 라고 말할 수 없다\n")
    assert "DoD complete" not in out


def test_lane_c_requires_human(tmp_path, monkeypatch):
    out = _run_dod(tmp_path, monkeypatch, "GO\n", blast="BLAST_RADIUS_LANE=C\nDROP TABLE")
    assert out.startswith("NEEDS_HUMAN_APPROVAL")
    assert "DoD complete" not in out


def test_reverse_engineer_precheck_fails_fast_without_tools(tmp_path):
    cmd = _phase("reverse_engineer", "triage")["command"]
    env = {"HOME": str(tmp_path), "PATH": os.environ.get("PATH", ""), "NOVA_CTX_ARTIFACT": "/bin/true"}
    r = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, env=env, cwd=tmp_path, timeout=30)
    assert r.returncode == 3, (r.returncode, r.stderr)
    assert "re-tools" in r.stderr
    assert not (tmp_path / "workspace").exists()      # 분석 흉내(작업 폴더 생성)도 하지 않았다


def test_reverse_engineer_requires_artifact(tmp_path):
    cmd = _phase("reverse_engineer", "triage")["command"]
    env = {"HOME": str(tmp_path), "PATH": os.environ.get("PATH", "")}
    r = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, env=env, cwd=tmp_path, timeout=30)
    assert r.returncode == 2


def test_go_nogo_publishes_verdict_record_from_repo_copy_only(tmp_path, monkeypatch):
    """플레이북 설치본이 없어도(저장소 단독 설치) 판정 레코드가 발행된다. 이전에는 경로가 없으면 조용히 생략됐다."""
    home = tmp_path / "home"
    (home / "nova" / "nova" / "core").mkdir(parents=True)
    (home / "nova" / "nova" / "core" / "verdict.py").write_text(
        (REPO / "nova" / "core" / "verdict.py").read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("NOVA_VERDICT_PY", raising=False)
    monkeypatch.delenv("NOVA_REPO", raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "checkpoint.md").write_text("GO\n근거 충분", encoding="utf-8")
    ns: dict = {"workspace": ws}
    exec(compile(_phase("go_nogo", "dod_verify")["command"], "go_nogo.dod_verify", "exec"), ns)
    assert "DoD complete" in ns["output"]
    published = list(ws.glob("verdict*.json"))
    assert published, "저장소 사본만으로도 verdict 레코드가 발행되어야 한다"


# ── 판정 레코드(VERDICT_JSON) 발행: qa / code_review / security_sign_off ─────────────────────────────
# observe 단계의 불변식: (1) 헤더 키워드 판정은 레코드 블록 유무와 무관하게 같다, (2) 레코드가 헤더와 같은 결론을 낸다,
# (3) 레코드 모듈을 못 찾아도 헤더 판정은 그대로 나온다, (4) 레코드 줄은 첫 줄이고 카드 result 절단(800자) 안에 키워드가 남는다.
import importlib.util as _ilu
import json as _json
import re as _re

_V_PATH = REPO / "nova" / "core" / "verdict.py"


def _exec_phase(harness, pid, files, tmp_path, monkeypatch, verdict_py=None, strip_record=False):
    monkeypatch.setenv("NOVA_VERDICT_PY", str(verdict_py if verdict_py is not None else _V_PATH))
    ph = _phase(harness, pid)
    code = ph.get("command") or ph.get("script")
    if strip_record:
        code = code[: code.index("# 판정 레코드(VERDICT_JSON)")]
    for n, t in files.items():
        (tmp_path / n).write_text(t, encoding="utf-8")
    ns: dict = {"workspace": tmp_path, "__name__": "t"}
    exec(compile(code, f"{harness}.{pid}", "exec"), ns)
    return ns["output"]


def _rec(out):
    first = out.splitlines()[0]
    return _json.loads(first[len("VERDICT_JSON: "):]) if first.startswith("VERDICT_JSON: ") else None


_CASES = [
    ("qa", "write_dod_summary", {"qa_report.md": "ok", "qa_raw.txt": "12 passed in 1s\nEXIT_CODE=0\nPROVENANCE_OK run=.run_abc"}, "PASS", r"QA_DOD=PASS"),
    ("qa", "write_dod_summary", {"qa_report.md": "x", "qa_raw.txt": "5 failed, 3 passed\nEXIT_CODE=1"}, "FAIL", r"QA_DOD=FAIL"),
    ("qa", "write_dod_summary", {"qa_report.md": "x", "qa_raw.txt": "NOOP_STATE=CLEAN\nNO_TESTS_IN_SPRINT\nEXIT_CODE=0"}, "NOOP_PASS", r"QA_DOD=NOOP_PASS"),
    ("code_review", "dod_verify", {"review.md": "CRITICAL=0\nHIGH=0\nVERDICT: APPROVE", "review_input.md": "def f(): pass"}, "PASS", r"DoD complete"),
    ("code_review", "dod_verify", {"review.md": "CRITICAL=2\nHIGH=1\nVERDICT: BLOCK", "review_input.md": "def f(): pass"}, "FAIL", r"DoD incomplete"),
    ("code_review", "dod_verify", {"review.md": "CRITICAL=0\nHIGH=0", "review_input.md": "(NO_CODE)"}, "FAIL", r"NO_CODE"),
    ("security_sign_off", "dod_verify", {"cso_report.md": "OWASP checked\nCRITICAL=0"}, "PASS", r"CSO_DOD=PASS"),
    ("security_sign_off", "dod_verify", {"cso_report.md": "OWASP ok\nCRITICAL=2"}, "FAIL", r"CSO_DOD=FAIL"),
]


@pytest.mark.parametrize("harness,pid,files,status,header", _CASES)
def test_record_matches_header_and_does_not_change_it(tmp_path, monkeypatch, harness, pid, files, status, header):
    a = tmp_path / "with"
    b = tmp_path / "without"
    a.mkdir(); b.mkdir()
    with_rec = _exec_phase(harness, pid, files, a, monkeypatch)
    without = _exec_phase(harness, pid, files, b, monkeypatch, strip_record=True)
    rec = _rec(with_rec)
    assert rec is not None and rec["status"] == status and rec["gate"] == harness
    assert _re.search(header, without) and _re.search(header, with_rec)
    # 레코드 줄을 떼면 수정 전 출력과 같다(헤더 판정 불변)
    assert with_rec.split("\n", 1)[1] == without
    assert all(_re.search(k, with_rec[:800], _re.I) for k in (header,)), "카드 result 800자 절단 안에 키워드가 남아야 한다"


@pytest.mark.parametrize("harness,pid,files,status,header", _CASES[:1] + _CASES[3:4] + _CASES[6:7])
def test_missing_verdict_module_keeps_header_verdict(tmp_path, monkeypatch, harness, pid, files, status, header):
    # 로더 폴백(플레이북 설치 경로, 저장소 사본)까지 막아야 "모듈 없음"이 된다: HOME 과 NOVA_REPO 를 빈 폴더로 바꾼다.
    monkeypatch.setenv("HOME", str(tmp_path / "emptyhome"))
    monkeypatch.setenv("NOVA_REPO", str(tmp_path / "emptyrepo"))
    out = _exec_phase(harness, pid, files, tmp_path, monkeypatch, verdict_py=tmp_path / "nope.py")
    assert _re.search(header, out) and _rec(out) is None
