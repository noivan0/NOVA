"""워커의 kanban 종결 호출(complete/block) 내결함성 회귀 테스트.

배경(2026-12-17): kanban DB 쓰기 경합으로 `hermes kanban complete` 가 10초 타임아웃되면 예외가
워커 밖으로 새어 워커가 Traceback 으로 죽었고, 카드는 complete/block 어느 쪽도 받지 못해 ready 로
29시간 방치됐다(실측 20건: 마지막 로그가 'KB 동기화 완료' 10~13초 뒤 사망).
외부 CLI 는 호출하지 않는다 — subprocess.run 을 가짜로 바꿔 상태기계만 검증한다.
"""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

WORKER = Path(__file__).resolve().parents[1] / "nova" / "agents" / "scripts" / "nova_agent_worker.py"


@pytest.fixture()
def w(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["x"])
    spec = importlib.util.spec_from_file_location("nova_agent_worker_under_test", WORKER)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "_log", lambda *_a, **_k: None)
    monkeypatch.setattr(mod.time, "sleep", lambda *_a, **_k: None)
    return mod


class FakeCLI:
    """hermes kanban 의 최소 모의. calls 순서대로 동작을 지정한다."""

    def __init__(self, complete_script, status="ready"):
        self.complete_script = list(complete_script)  # "ok" | "timeout" | "gate" | "terminal"
        self.status = status
        self.calls = []

    def __call__(self, cmd, **kw):
        verb = cmd[4] if len(cmd) > 4 else ""
        self.calls.append(verb)
        if verb == "show":
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"task": {"status": self.status}}), "")
        step = self.complete_script.pop(0) if self.complete_script else "ok"
        if step == "timeout":
            raise subprocess.TimeoutExpired(cmd, kw.get("timeout", 30))
        if step == "timeout_but_applied":
            self.status = "done"
            raise subprocess.TimeoutExpired(cmd, kw.get("timeout", 30))
        if step == "gate":
            return subprocess.CompletedProcess(cmd, 1, "", "cannot complete t_x: completion blocked: no result")
        if step == "terminal":
            return subprocess.CompletedProcess(cmd, 1, "", "cannot complete t_x (unknown id or terminal state)")
        self.status = "done" if verb == "complete" else "blocked"
        return subprocess.CompletedProcess(cmd, 0, "ok", "")


def test_timeout_then_success_returns_true(w, monkeypatch):
    cli = FakeCLI(["timeout", "ok"])
    monkeypatch.setattr(w.subprocess, "run", cli)
    assert w._kanban_terminal_call(["hermes", "kanban", "--board", "b", "complete", "t_x"], "b", "t_x", "complete") is True


def test_timeout_but_db_already_applied_is_idempotent(w, monkeypatch):
    """CLI 는 타임아웃났지만 DB 에는 반영된 경우: 재호출하지 않고 상태 확인으로 성공 처리."""
    cli = FakeCLI(["timeout_but_applied"])
    monkeypatch.setattr(w.subprocess, "run", cli)
    assert w._kanban_terminal_call(["hermes", "kanban", "--board", "b", "complete", "t_x"], "b", "t_x", "complete") is True
    assert cli.calls.count("complete") == 1


def test_never_raises_after_exhausting_retries(w, monkeypatch):
    cli = FakeCLI(["timeout"] * 10)
    monkeypatch.setattr(w.subprocess, "run", cli)
    assert w._kanban_terminal_call(["hermes", "kanban", "--board", "b", "complete", "t_x"], "b", "t_x", "complete") is False
    assert cli.calls.count("complete") == 4


def test_deterministic_rejection_is_not_retried(w, monkeypatch):
    """DoD 게이트 거부·이미 종결은 재시도해도 같으므로 즉시 False(시간 낭비 방지)."""
    cli = FakeCLI(["gate"])
    monkeypatch.setattr(w.subprocess, "run", cli)
    assert w._kanban_terminal_call(["hermes", "kanban", "--board", "b", "complete", "t_x"], "b", "t_x", "complete") is False
    assert cli.calls.count("complete") == 1


def test_already_done_counts_as_success(w, monkeypatch):
    cli = FakeCLI(["terminal"], status="done")
    monkeypatch.setattr(w.subprocess, "run", cli)
    assert w._kanban_terminal_call(["hermes", "kanban", "--board", "b", "complete", "t_x"], "b", "t_x", "complete") is True


def test_block_uses_transient_kind(w, monkeypatch):
    seen = []

    def run(cmd, **kw):
        seen.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "ok", "")

    monkeypatch.setattr(w.subprocess, "run", run)
    w.kanban_block("b", "t_x", "사유")
    assert "--kind" in seen[0] and "transient" in seen[0]
