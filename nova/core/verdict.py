"""nova.core.verdict — 게이트 판정 레코드(verdict.json) 계약.

배경(G1): 게이트가 사람이 읽는 문장을 정규식으로 해석하는 구조에서 '가짜 PASS' 가 계열을 바꿔 14번 재발했다.
원칙: 판정은 기계가 읽는 레코드 하나로만 전달한다. 산문(report.md)은 근거 첨부용이며 엔진은 읽지 않는다.

레코드:
  {"schema": 1, "gate": "<하네스 이름>", "status": PASS|NOOP_PASS|FAIL|BLOCK|NEEDS_HUMAN,
   "evidence": [{"kind": "file|metric|note", "ref": "...", "detail": "...", "sha256": "..."(file)}],
   "by": "<판정을 만든 코드 위치>", "run_id": "<격리 실행 폴더 이름>"}

fail-closed 규칙:
  - PASS/NOOP_PASS 는 file 또는 metric 증거가 1개 이상 있어야 한다(note 만으로는 불가).
  - file 증거는 쓰는 시점에 실제로 존재하고 비어 있지 않아야 하며 sha256 이 기록된다.
  - 위 조건을 못 채우면 PASS 를 요청해도 FAIL 로 기록된다(이유 포함).
  - 소비자는 gate 와 run_id 가 기대값과 일치할 때만 받아들인다(다른 게이트/이전 실행의 PASS 재사용 차단).
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

SCHEMA = 1
PASS_STATUSES = frozenset({"PASS", "NOOP_PASS"})
ALL_STATUSES = PASS_STATUSES | {"FAIL", "BLOCK", "NEEDS_HUMAN"}
HARD_KINDS = frozenset({"file", "metric"})
VERDICT_FILE = "verdict.json"


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()[:16]


def file_evidence(workspace: Union[str, Path], name: str, detail: str = "") -> Dict[str, Any]:
    """workspace 안의 실제 파일을 증거로 만든다. 없거나 비어 있으면 ref 만 있고 sha256 이 없다(검증 시 탈락)."""
    p = Path(workspace) / name
    ev: Dict[str, Any] = {"kind": "file", "ref": name, "detail": detail}
    try:
        if p.is_file() and p.stat().st_size > 0:
            ev["sha256"] = _sha(p)
    except OSError:
        pass
    return ev


def metric_evidence(name: str, value: Any, detail: str = "") -> Dict[str, Any]:
    return {"kind": "metric", "ref": name, "detail": detail or str(value), "value": value}


def validate(rec: Any, expected_gate: Optional[str] = None,
             expected_run_id: Optional[str] = None) -> Tuple[bool, List[str]]:
    """레코드 자체가 계약을 만족하는지(통과 여부와 무관)를 본다. (형식 OK, 사유 목록)"""
    why: List[str] = []
    if not isinstance(rec, dict):
        return False, ["not_a_record"]
    if rec.get("schema") != SCHEMA:
        why.append("bad_schema")
    if rec.get("status") not in ALL_STATUSES:
        why.append("bad_status")
    if not str(rec.get("gate") or "").strip():
        why.append("no_gate")
    if not str(rec.get("by") or "").strip():
        why.append("no_by")
    ev = rec.get("evidence")
    if not isinstance(ev, list):
        why.append("evidence_not_list")
        ev = []
    for i, e in enumerate(ev):
        if not isinstance(e, dict) or not str(e.get("ref") or "").strip() or e.get("kind") not in (HARD_KINDS | {"note"}):
            why.append(f"bad_evidence_{i}")
    if expected_gate is not None and rec.get("gate") != expected_gate:
        why.append(f"gate_mismatch:{rec.get('gate')}!={expected_gate}")
    if expected_run_id is not None and rec.get("run_id") != expected_run_id:
        why.append(f"run_id_mismatch:{rec.get('run_id')}!={expected_run_id}")
    return (not why), why


def _hard_evidence_ok(ev: List[Dict[str, Any]]) -> Tuple[bool, str]:
    hard = [e for e in ev if isinstance(e, dict) and e.get("kind") in HARD_KINDS]
    if not hard:
        return False, "no_hard_evidence"
    for e in hard:
        if e.get("kind") == "file" and not e.get("sha256"):
            return False, f"file_evidence_missing_or_empty:{e.get('ref')}"
    return True, ""


def is_pass(rec: Any, expected_gate: Optional[str] = None,
            expected_run_id: Optional[str] = None) -> Tuple[bool, List[str]]:
    """소비자(체인엔진)용 단일 판정. 형식 + 상태 + 증거를 모두 만족해야 True. 사유는 항상 반환."""
    ok, why = validate(rec, expected_gate, expected_run_id)
    if not ok:
        return False, why
    if rec["status"] not in PASS_STATUSES:
        return False, [f"status={rec['status']}"]
    hard_ok, reason = _hard_evidence_ok(rec["evidence"])
    if not hard_ok:
        return False, [reason]
    return True, []


def build(gate: str, status: str, evidence: List[Dict[str, Any]], by: str,
          run_id: str = "", reason: str = "") -> Dict[str, Any]:
    """레코드를 만든다. PASS 요청이 증거 규칙을 못 채우면 FAIL 로 낮춘다(fail-closed)."""
    ev = [e for e in (evidence or []) if isinstance(e, dict)]
    final, notes = status, []
    if status not in ALL_STATUSES:
        final, notes = "FAIL", [f"invalid_status_requested:{status}"]
    elif status in PASS_STATUSES:
        ok, why = _hard_evidence_ok(ev)
        if not ok:
            final, notes = "FAIL", [f"downgraded:{why}"]
    if reason:
        notes.append(reason)
    if notes:
        ev = ev + [{"kind": "note", "ref": "verdict_note", "detail": "; ".join(notes)}]
    return {"schema": SCHEMA, "gate": gate, "status": final, "evidence": ev, "by": by, "run_id": run_id}


def write_verdict(workspace: Union[str, Path], gate: str, status: str,
                  evidence: List[Dict[str, Any]], by: str, reason: str = "") -> Dict[str, Any]:
    """workspace(격리 run 폴더)에 verdict.json 을 원자적으로 쓴다. run_id 는 폴더 이름."""
    ws = Path(workspace)
    rec = build(gate, status, evidence, by, run_id=ws.name, reason=reason)
    tmp = ws / f".{VERDICT_FILE}.tmp"
    tmp.write_text(json.dumps(rec, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(ws / VERDICT_FILE)
    return rec


def read_verdict_file(path: Union[str, Path]) -> Optional[Dict[str, Any]]:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


# ── 카드(result)로 운반하기 ─────────────────────────────────────────────
# 카드 완료 경로(워커/체인 실증기)는 report.md 앞부분을 task.result 로 넘긴다. 레코드를 그 안의 한 줄로 싣고
# 엔진은 이 한 줄만 파싱한다. 줄 머리가 정확히 `VERDICT_JSON: ` 이고 JSON 객체여야 하며, 여러 개면 마지막 것은 인정하지 않는다
# (산문이 레코드를 흉내 내거나 인용한 경우를 막기 위해 '정확히 1개'만 인정).
CARRIER_PREFIX = "VERDICT_JSON: "


def to_carrier_line(rec: Dict[str, Any]) -> str:
    return CARRIER_PREFIX + json.dumps(rec, ensure_ascii=False, separators=(",", ":"))


def extract_carrier(text: str) -> Tuple[Optional[Dict[str, Any]], str]:
    """result 텍스트에서 레코드를 꺼낸다. (레코드 또는 None, 사유). 정확히 1개일 때만 인정."""
    found: List[str] = []
    for ln in (text or "").splitlines():
        if ln.startswith(CARRIER_PREFIX):
            found.append(ln[len(CARRIER_PREFIX):].strip())
    if not found:
        return None, "no_verdict_line"
    if len(found) > 1:
        return None, f"multiple_verdict_lines:{len(found)}"
    try:
        rec = json.loads(found[0])
    except ValueError:
        return None, "verdict_line_not_json"
    if not isinstance(rec, dict):
        return None, "verdict_line_not_object"
    return rec, ""


# ── 소비자 공용: 게시된 판정 파일(verdict.json) 읽기 ──────────────────────
def read_published(dir_path: Union[str, Path], gate: str) -> Tuple[Optional[Dict[str, Any]], bool, List[str]]:
    """게시된(canonical) 폴더의 verdict.json 을 읽어 (레코드, 통과 여부, 사유)를 돌려준다.

    게시 링크가 가리키는 run 폴더 이름을 run_id 로 대조해, 다른 실행의 레코드를 빌려 쓰거나
    파일이 어긋난 경우를 막는다. 파일이 없거나 깨졌으면 통과가 아니다(fail-closed).
    """
    d = Path(dir_path)
    rec = read_verdict_file(d / VERDICT_FILE)
    if rec is None:
        return None, False, ["no_verdict_file"]
    run_id = None
    try:
        info = json.loads((d / "latest_run.json").read_text(encoding="utf-8"))
        run_id = info.get("run_id")
    except (OSError, ValueError):
        pass
    ok, why = is_pass(rec, expected_gate=gate, expected_run_id=run_id)
    return rec, ok, why
