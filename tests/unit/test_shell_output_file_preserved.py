"""셸 phase 가 output_file 을 직접 채웠을 때 stdout 으로 덮어쓰지 않는다 (go_nogo collect_artifacts 회귀).

배경: 셸이 근거 237줄을 artifacts.txt 에 쓰고 stdout 으로는 "수집 완료: N 줄" 한 줄만 낸다.
오케스트레이터가 stdout 으로 output_file 을 덮어쓰면 이후 LLM 심판이 근거 없이 판정한다(운영 run 5건 모두 23B).
수정을 되돌리면 test_run_keeps_shell_written_file 이 빨갛게 되어야 한다.
"""
import textwrap
from pathlib import Path

from nova.core.config import NOVAConfig
from nova.core.harness import HarnessLoader
from nova.core.orchestrator import Orchestrator


def _run(tmp_path, command, output_file="artifacts.txt"):
    hdir = tmp_path / "h" / "mini"
    hdir.mkdir(parents=True)
    (hdir / "harness.yaml").write_text(textwrap.dedent(f"""\
        name: mini
        description: shell output_file
        version: "1.0.0"
        pattern: pipeline
        persona: x
        phases:
          - id: collect
            name: collect
            executor: shell
            command: |
{textwrap.indent(command, ' ' * 14)}
            output_file: {output_file}
            on_failure: abort
        """))
    cfg = NOVAConfig()
    cfg.harnesses_dir = str(tmp_path / "h")
    cfg.workspace = str(tmp_path / "ws")
    cfg.kb.path = str(tmp_path / "kb")      # 기본 ./kb 는 추적 파일(kb/log.md)을 오염시킨다
    orch = Orchestrator(cfg)
    ok = orch.run(HarnessLoader(cfg.harnesses_dir).load("mini"), context={}, resume=False)
    assert orch.last_workspace is not None, "run 이 격리 workspace 를 기록하지 않았다"
    return ok, Path(str(orch.last_workspace))


def test_run_keeps_shell_written_file(tmp_path):
    ok, ws = _run(tmp_path, "for i in 1 2 3 4 5; do echo evidence$i >> artifacts.txt; done\necho summary-only")
    assert ok
    body = (ws / "artifacts.txt").read_text()
    assert body.count("evidence") == 5, "셸이 쓴 근거가 stdout 요약으로 덮어써졌다"
    assert "summary-only" not in body


def test_run_writes_stdout_when_shell_did_not_write(tmp_path):
    ok, ws = _run(tmp_path, "echo hello-from-stdout")
    assert ok
    assert "hello-from-stdout" in (ws / "artifacts.txt").read_text()   # 기존 동작 유지
