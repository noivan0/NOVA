"""NOOP(무이슈) 상태의 결정론적 판정 — qa / kpi_evaluate 하네스가 공용으로 쓴다.

배경: 감사가 AUDIT_PASS(수정할 이슈 0건)이면 nova-dev 가 고칠 대상이 없고 테스트도 만들어지지 않는다.
이전 QA 는 "테스트 0건"을 무조건 FAIL 로 처리해, 시스템이 건강할수록 체인이 FAIL 로 끝났다.

원칙(거짓 PASS 방지): 무이슈는 아래 4조건을 **모두** 만족할 때만 인정한다. 하나라도 불확실하면 NOOP 아님.
  1) 감사 원본(audit_report.json)이 존재하고 신선(<= max_age_h)하다.
  2) 감사 원본의 FAIL 이 0건이다.  # fix_list.json 은 MEDIUM 을 세지 않아 쓰지 않는다(실측 결함)
  3) 감사 원본의 결과 항목이 1건 이상이다(빈 감사를 통과로 보지 않는다).
  4) code_implement 의 target_sources.md 가 (NO_TARGETS) 로 시작한다 = 수정 대상이 지정된 이슈 없음.
이 모듈은 어떤 파일도 쓰지 않는다(읽기 전용).
"""
from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path


def _age_hours(iso: str | None, fallback_mtime: float | None = None) -> float | None:
    if iso:
        try:
            dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return (time.time() - dt.timestamp()) / 3600.0
        except Exception:
            pass
    if fallback_mtime is not None:
        return (time.time() - fallback_mtime) / 3600.0
    return None


def _latest_run(ws: Path, name: str):
    """(run_path, published_at) 또는 (None, None)."""
    try:
        info = json.loads((ws / name / "latest_run.json").read_text())
        return Path(info["run_path"]), info.get("published_at")
    except Exception:
        return None, None


def evaluate(nova_home: str | os.PathLike | None = None, max_age_h: float = 6.0) -> dict:
    home = Path(nova_home or os.environ.get("NOVA_HOME") or Path.home() / ".nova").expanduser()
    ws = home / "workspace"
    out = {"noop": False, "reasons": [], "audit_total": None, "audit_failed": None,
           "audit_age_h": None, "targets_none": None, "ci_age_h": None}

    # 1~3) 감사 원본
    run, pub = _latest_run(ws, "system_audit")
    rep = None
    if run is not None and (run / "audit_report.json").exists():
        try:
            rep = json.loads((run / "audit_report.json").read_text())
        except Exception as e:  # 손상된 감사 = 근거 없음
            out["reasons"].append(f"audit_report 파싱 실패: {type(e).__name__}")
    else:
        out["reasons"].append("audit_report.json 없음")
    if rep is not None:
        res = rep.get("results") or []
        failed = [r for r in res if str(r.get("status")).upper() != "PASS"]
        out["audit_total"], out["audit_failed"] = len(res), len(failed)
        age = _age_hours(pub, (run / "audit_report.json").stat().st_mtime)
        out["audit_age_h"] = None if age is None else round(age, 2)
        if not res:
            out["reasons"].append("감사 결과가 비어 있음")
        if failed:
            out["reasons"].append(f"감사 FAIL {len(failed)}건: " + "; ".join(
                f"{r.get('category')}|{r.get('name')}" for r in failed[:3]))
        if age is None or age > max_age_h:
            out["reasons"].append(f"감사가 낡음({out['audit_age_h']}h > {max_age_h}h)")

    # 4) 수정 대상 없음
    crun, cpub = _latest_run(ws, "code_implement")
    ts = (crun / "target_sources.md") if crun is not None else None
    if ts is not None and ts.exists():
        txt = ts.read_text(errors="replace").lstrip()
        out["targets_none"] = txt.startswith("(NO_TARGETS)")
        cage = _age_hours(cpub, ts.stat().st_mtime)
        out["ci_age_h"] = None if cage is None else round(cage, 2)
        if not out["targets_none"]:
            out["reasons"].append("수정 대상이 지정된 이슈가 있음(target_sources.md)")
        if cage is None or cage > max_age_h:
            out["reasons"].append(f"code_implement 산출물이 낡음({out['ci_age_h']}h)")
    else:
        out["reasons"].append("target_sources.md 없음 — 수정 대상 유무를 확인할 수 없음")

    out["noop"] = not out["reasons"]
    return out


if __name__ == "__main__":
    r = evaluate()
    if len(sys.argv) > 2 and sys.argv[1] == "--field":
        v = r.get(sys.argv[2])
        print(str(v).lower() if isinstance(v, bool) else v)
    else:
        print(json.dumps(r, ensure_ascii=False))
