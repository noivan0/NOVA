"""nova_noop_state: 무이슈 판정의 양성 1 + 음성 다수(거짓 PASS 방지)."""
import importlib.util
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

_P = Path(__file__).resolve().parents[2] / "harnesses" / "qa" / "plugins" / "nova_noop_state.py"
_spec = importlib.util.spec_from_file_location("nova_noop_state", _P)
ns = importlib.util.module_from_spec(_spec)
sys.modules["nova_noop_state"] = ns  # dataclass/future-annotations 안전
_spec.loader.exec_module(ns)


def _iso(hours_ago=0.0):
    return (datetime.now(timezone.utc) - timedelta(hours=hours_ago)).isoformat()


def _mk(tmp, *, results=None, audit_age=0.0, targets="(NO_TARGETS) x", ci_age=0.0, with_audit=True, with_ts=True):
    ws = tmp / "workspace"
    sa = ws / "system_audit" / ".run_a"
    ci = ws / "code_implement" / ".run_c"
    sa.mkdir(parents=True); ci.mkdir(parents=True)
    if with_audit:
        if results is None:
            results = [{"category": "X", "name": "n%d" % i, "status": "PASS"} for i in range(5)]
        (sa / "audit_report.json").write_text(json.dumps({"results": results}))
    (ws / "system_audit" / "latest_run.json").write_text(json.dumps({"run_path": str(sa), "published_at": _iso(audit_age)}))
    if with_ts:
        (ci / "target_sources.md").write_text(targets)
    (ws / "code_implement" / "latest_run.json").write_text(json.dumps({"run_path": str(ci), "published_at": _iso(ci_age)}))
    return tmp


def test_positive_clean(tmp_path):
    r = ns.evaluate(_mk(tmp_path))
    assert r["noop"] is True and r["reasons"] == []


def test_negative_medium_fail_counts(tmp_path):
    # fix_list 는 MEDIUM 을 세지 않는다 -> 원본의 FAIL 로 판정해야 한다
    res = [{"category": "KB", "name": "orphan", "status": "FAIL", "severity": "MEDIUM"}, {"category": "X", "name": "a", "status": "PASS"}]
    r = ns.evaluate(_mk(tmp_path, results=res))
    assert r["noop"] is False and r["audit_failed"] == 1


def test_negative_empty_audit(tmp_path):
    assert ns.evaluate(_mk(tmp_path, results=[]))["noop"] is False


def test_negative_stale_audit(tmp_path):
    assert ns.evaluate(_mk(tmp_path, audit_age=7))["noop"] is False


def test_negative_targets_present(tmp_path):
    assert ns.evaluate(_mk(tmp_path, targets="## a.py\n```python\nx\n```"))["noop"] is False


def test_negative_missing_files(tmp_path):
    assert ns.evaluate(_mk(tmp_path, with_audit=False))["noop"] is False
    assert ns.evaluate(_mk(tmp_path / "b", with_ts=False))["noop"] is False


def test_negative_corrupt_audit(tmp_path):
    _mk(tmp_path)
    (next((tmp_path / "workspace" / "system_audit").glob(".run_*")) / "audit_report.json").write_text("{not json")
    assert ns.evaluate(tmp_path)["noop"] is False


def test_negative_stale_code_implement(tmp_path):
    assert ns.evaluate(_mk(tmp_path, ci_age=9))["noop"] is False
