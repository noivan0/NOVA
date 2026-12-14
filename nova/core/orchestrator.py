"""
nova/core/orchestrator.py
--------------------------
NOVA Orchestrator — the central execution engine.

Responsibilities:
  1. Load harness definition
  2. Restore from checkpoint (if resuming)
  3. Execute phases in order (pipeline) or parallel (fanout)
  4. Apply quality gate between phases
  5. Trigger RunBook rules on failure
  6. Record evolution log on completion
  7. Notify via configured notifier

Single-agent design:
  Every phase runs within the same process using the configured
  LLM provider. There is no secondary agent, IPC, or SSH required.
  Phase executors: llm | shell | python | passthrough
"""

from __future__ import annotations

import fcntl
import os
import shutil
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from nova.core.checkpoint import Checkpoint
from nova.core.config import NOVAConfig
from nova.core.evolution import EvolutionLog
from nova.core.harness import HarnessDefinition, PhaseDefinition
from nova.core.kb import KB
from nova.kernel.careful import CarefulViolation, check_command
from nova.providers.llm import get_llm_provider
from nova.providers.notifier import get_notifier
from nova.providers.publisher import get_publisher


def _atomic_write(path: Path, content: str, encoding: str = "utf-8") -> None:
    """SECURITY-002: 원자적 파일 쓰기 — 중간 읽기로 인한 불완전 데이터 노출 방지.
    임시 파일에 먼저 쓴 후 os.replace()로 원자적으로 교체.
    POSIX에서 os.replace()는 atomic이므로 경쟁 조건(race condition) 없음.
    수정일: 2026-07-19 / 수정자: nova-dev (t_01323546)
    """
    tmp = path.with_suffix(".tmp")
    try:
        tmp.write_text(content, encoding=encoding)
        os.replace(str(tmp), str(path))
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


class PhaseResult:
    def __init__(
        self,
        phase_id: str,
        success: bool,
        output: str = "",
        quality_score: Optional[int] = None,
        error: str = "",
    ):
        self.phase_id = phase_id
        self.success = success
        self.output = output
        self.quality_score = quality_score
        self.error = error
        # 셸 phase 가 output_file 을 스스로 채웠는가(실행 전후 파일 상태 비교). True 면 stdout 으로 덮어쓰지 않는다.
        self.wrote_output_file = False


class Orchestrator:
    def __init__(self, config: NOVAConfig):
        self.config = config
        self.llm = get_llm_provider(config.llm)
        self.notifier = get_notifier(config.notifier)
        # FIX M4: instantiate publisher at orchestrator level so harness python
        # phases can access it via context["_publisher"] without importing nova internals
        self.publisher = get_publisher(config.publisher)
        self.kb = KB(config.kb.path)
        # 2026-09-10: run() 완료 후 호출자가 실제 사용된 workspace 경로를
        # 알 수 있게 노출(resume=False는 격리된 임시경로가 될 수 있음).
        # 근거: kb/fixes/orchestrator-workspace-race-condition-20260910.md
        self.last_workspace: Optional[Path] = None

    def run(
        self,
        harness: HarnessDefinition,
        context: Optional[Dict[str, Any]] = None,
        resume: bool = True,
    ) -> bool:
        """
        Execute a harness. Returns True if all phases succeeded.

        Args:
            harness: Loaded HarnessDefinition
            context: Optional dict injected into all LLM phase prompts
            resume: If True, attempt to resume from checkpoint
        """
        workspace = Path(self.config.workspace).expanduser() / harness.name

        # 2026-09-10 근본수정(동시성 크로스토크, 4차 최종 -- 3차 재현
        # 실패 후 재설계): 3차(임시경로 실행 + 완료후 canonical로 발행)는
        # 실측 재현 결과 여전히 크로스토크가 남았다 -- 원인: 발행은
        # orch.run() 내부에서 끝나지만, 실제 소비(kanban_complete()의
        # report.md 읽기)는 orch.run() 리턴 후 **별도 시점**에 일어난다
        # (nova_agent_worker.py: run_harness()→sync_kb()→write_handoff()
        # →kanban_complete() 순차호출). 두 실행이 몇 초 간격으로 완료되면
        # A가 발행한 직후 B가 발행해 덮어쓰고, 그 다음 A의 kanban_complete
        # 가 B의 report.md를 읽는 경합이 여전히 발생함(3차 수정 후 실제
        # 동시실행 재현 테스트로 확인: A/B 둘 다 team-qa로 오배정).
        # "고정경로를 나중에 읽는 소비자"가 있는 한 발행 방식으로는
        # 근본적으로 막을 수 없다 -- 유일한 근본해법은 "격리된 실행경로를
        # 소비자에게 그대로 알려주는 것". self.last_workspace에 실제
        # 사용된 workspace 경로를 노출하고, resume=False는 발행하지 않고
        # 격리된 경로를 유지한다(호출자가 이 경로에서 직접 읽음).
        # 임시 디렉토리는 삭제하지 않음 -- brain.db 인덱싱/KB harvest가
        # 비동기로 나중에 읽을 수 있어 즉시 삭제 시 유실 위험(별도 정리
        # 크론으로 오래된 것만 청소, 이번 범위 밖). 근거:
        # kb/fixes/orchestrator-workspace-race-condition-20260910.md
        workspace.mkdir(parents=True, exist_ok=True)
        self.last_workspace = workspace

        if not resume:
            import uuid as _uuid
            temp_workspace = workspace / f".run_{_uuid.uuid4().hex[:12]}"
            temp_workspace.mkdir(parents=True, exist_ok=True)
            self.last_workspace = temp_workspace
            try:
                return self._run_locked(harness, temp_workspace, context, resume=False)
            finally:
                # cross-process 소비자(예: nova_chain_engine.py의
                # kpi_evaluate 고정경로 판독)를 위한 베스트에포트 미러링.
                # in-process 소비자(nova_agent_worker.py 등)는 절대 이
                # canonical 경로를 읽지 않고 orch.last_workspace(temp)를
                # 직접 써야 한다 -- 이 미러링은 오직 프로세스 경계를
                # 넘어야 하는 소비자를 위한 "최선 스냅샷"일 뿐, 동시
                # 실행 시 마지막에 끝난 것으로 덮어써질 수 있음(해당
                # harness가 STAGE_ORDER처럼 순차 실행만 되는 경우에만
                # 안전 -- team_router처럼 동일 harness 동시실행이 있는
                # 경우 이 미러는 신뢰하지 말 것, in-process 반환값만 신뢰).
                try:
                    mirror_lock = workspace / ".mirror.lock"
                    mfd = open(mirror_lock, "w")
                    fcntl.flock(mfd, fcntl.LOCK_EX)
                    try:
                        # 2026-10-22 근본수정: 파일만 복사하던 미러링은 하위 디렉토리(artifacts/)를 게시하지 않아
                        # 소비자(QA 등)가 낡은 코드를 읽었다. 하위 디렉토리는 최신 run 으로의 원자적 심볼릭 링크로,
                        # 출처는 latest_run.json 으로 게시한다(상세: nova/core/publish.py).
                        from nova.core.publish import publish_run
                        publish_run(temp_workspace, workspace)
                    finally:
                        fcntl.flock(mfd, fcntl.LOCK_UN)
                        mfd.close()
                except Exception as _pub_exc:
                    # 게시 실패는 in-process 결과에는 영향이 없지만(반환값이 원본), 고정경로 소비자가 낡은 결과를
                    # 보게 되므로 조용히 삼키지 않고 기록한다(소비자는 latest_run.json 의 run_id 로 검증 가능).
                    try:
                        import logging as _lg
                        _lg.getLogger("nova.orchestrator").error(
                            "[publish] 고정경로 게시 실패 harness=%s run=%s: %s",
                            harness.name, temp_workspace.name, _pub_exc)
                        with open(workspace / "publish_errors.log", "a") as _pf:
                            _pf.write(f"{datetime.now(timezone.utc).isoformat()} {temp_workspace.name} {_pub_exc!r}\n")
                    except Exception:
                        pass

                # 오래된 .run_* 임시 디렉토리 청소(24시간 초과분만) --
                # 게시 링크/latest_run.json 이 가리키는 run 은 보호한다(링크가 끊기지 않게).
                try:
                    from nova.core.publish import cleanup_old_runs
                    cleanup_old_runs(workspace)
                except Exception:
                    pass

        # resume=True(CLI 수동 재개) 경로: 기존 공유경로 + flock 유지
        lock_path = workspace / ".orchestrator_run.lock"
        lock_fd = open(lock_path, "w")
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        try:
            return self._run_locked(harness, workspace, context, resume)
        finally:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
            lock_fd.close()

    def _run_locked(
        self,
        harness: HarnessDefinition,
        workspace: Path,
        context: Optional[Dict[str, Any]] = None,
        resume: bool = True,
    ) -> bool:
        """run()의 실제 본문 — harness별 flock 보호 하에서만 호출됨."""

        checkpoint = Checkpoint(str(workspace))
        evolution = EvolutionLog(str(workspace))

        # Attempt resume
        start_phase = 0
        run_id: Optional[str] = None
        saved = checkpoint.resume() if resume else None

        if saved:
            start_phase = saved["phase"]
            run_id = saved["run_id"]
            print(f"[nova] Resuming {harness.name} from phase {start_phase} ({saved['phase_id']})")
        else:
            run_id = checkpoint.start(harness.name, stale_threshold_secs=self.config.phase_timeout)
            print(f"[nova] Starting {harness.name} — run_id={run_id}")

        started_at = _now()
        t0 = time.monotonic()

        phases_run: List[str] = []
        phases_failed: List[str] = []
        runbook_fired: List[str] = []
        final_quality: Optional[int] = None

        # FIX M4: inject publisher into context so python phases don't need to import nova
        ctx = context or {}
        ctx.setdefault("_publisher", self.publisher)

        # Dispatch by pattern
        if harness.pattern in ("pipeline", "generative", "supervisor"):
            success = self._run_pipeline(
                harness, workspace, checkpoint, ctx,
                start_phase, phases_run, phases_failed, runbook_fired,
            )
        elif harness.pattern == "fanout":
            success = self._run_fanout(
                harness, workspace, checkpoint, ctx,
                start_phase, phases_run, phases_failed,
                runbook_fired=runbook_fired,  # BUG-3 수정
            )
        else:
            print(f"[nova] Unknown pattern '{harness.pattern}', defaulting to pipeline")
            success = self._run_pipeline(
                harness, workspace, checkpoint, ctx,
                start_phase, phases_run, phases_failed, runbook_fired,
            )

        duration = time.monotonic() - t0
        checkpoint.complete()

        # FIX H5: collect final quality score from last scored phase
        # (quality_score on individual phases is tracked per-run in phases_run context)
        final_quality = ctx.get("_last_quality_score")

        # Record evolution
        if harness.evolution.enabled:
            evolution.record(
                run_id=run_id,
                harness=harness.name,
                pattern=harness.pattern,
                started_at=started_at,
                success=success,
                duration_secs=duration,
                quality_score=final_quality,
                phases_run=phases_run,
                phases_failed=phases_failed,
                runbook_fired=runbook_fired,
            )

        # Auto-alert on consecutive failures
        if not success:
            consecutive = evolution.consecutive_failures()
            if consecutive >= 3:
                self.notifier.send(
                    f"[NOVA] {harness.name}: {consecutive} consecutive failures. "
                    f"Last failed phases: {phases_failed}"
                )

        # KB log
        status_str = "SUCCESS" if success else "FAILURE"
        self.kb.append_log(
            f"harness-run | {harness.name} — {status_str} "
            f"({len(phases_run)} phases, {int(duration)}s)"
        )

        # workspace output → brain.db 자동 인덱싱
        if success:
            try:
                self._index_workspace_output(harness.name, workspace)
            except Exception as _ie:
                pass  # 인덱싱 실패는 무시

        print(
            f"\n[nova] {'Done' if success else 'Failed'}: {harness.name} "
            f"in {int(duration)}s — phases: {phases_run}"
        )
        return success

    def _index_workspace_output(self, harness_name: str, workspace: Path) -> None:
        """harness workspace의 report.md / output.md를 brain.db pages에 자동 인덱싱."""
        import sqlite3, hashlib
        from datetime import datetime, timezone

        BRAIN_DB = Path(self.config.workspace).expanduser().parent / "brain.db"
        if not BRAIN_DB.exists():
            return

        targets = ["report.md", "output.md", "synthesis.md", "implementation.md"]
        for fname in targets:
            fpath = workspace / fname
            if not fpath.exists():
                continue
            try:
                text = fpath.read_text(encoding="utf-8", errors="ignore")
            except Exception:
                continue
            if len(text) < 50:
                continue

            path_key     = f"workspace/{harness_name}/{fname}"
            title_prefix = (text.lstrip("#").split(chr(10))[0].strip() or f"[{harness_name}]")[:80]
            try:
                # 2026-10-19 경로 단일화: pages 직접 INSERT(+text[:3000] 절단) 제거 -> kb_core.write_page (전문 청킹)
                from nova.kernel.kbcore_loader import load_kb_core
                load_kb_core().write_page(path_key, text, agent="harness", page_type="workspace",
                                          title=title_prefix, db=str(BRAIN_DB), embed=False)
            except Exception as _we:
                print(f"[nova] WARN workspace 인덱싱 실패 ({path_key}): {_we}")

    # ------------------------------------------------------------------ #
    # Pipeline execution
    # ------------------------------------------------------------------ #

    def _run_pipeline(
        self,
        harness: HarnessDefinition,
        workspace: Path,
        checkpoint: Checkpoint,
        context: Dict[str, Any],
        start_phase: int,
        phases_run: List[str],
        phases_failed: List[str],
        runbook_fired: List[str],
    ) -> bool:
        for i, phase in enumerate(harness.phases):
            if i < start_phase:
                print(f"[nova] Skipping phase {i} ({phase.id}) — already done")
                phases_run.append(phase.id)
                continue

            # Serialize only string/primitive context values to checkpoint
            # (objects like _publisher are non-serializable and rebuilt at startup)
            serializable_ctx = {
                k: v
                for k, v in context.items()
                if not k.startswith("_")
                and isinstance(
                    v,
                    (str, int, float, bool, list, dict, type(None)),
                )
            }
            checkpoint.update(i, phase.id, {"context": serializable_ctx})
            result = self._execute_phase(phase, workspace, context, harness)
            phases_run.append(phase.id)

            if not result.success:
                recovered = self._handle_failure(
                    phase, harness, workspace, context, result, runbook_fired
                )
                if not recovered:
                    if phase.on_failure == "skip":
                        print(f"[nova] Phase {phase.id} failed — skipping (on_failure=skip)")
                        # skip 실패는 phases_failed에 추가하지 않음 — fanout과 동일 동작
                        continue
                    phases_failed.append(phase.id)  # skip이 아닌 경우에만 추가
                    if phase.on_failure == "abort":
                        print(f"[nova] Phase {phase.id} failed — aborting harness")
                        return False
                    else:
                        return False

            # Write output to workspace — SECURITY-002: 원자적 쓰기 (race condition 방지)
            if result.output and phase.output_file and not getattr(result, "wrote_output_file", False):
                out = workspace / phase.output_file
                out.parent.mkdir(parents=True, exist_ok=True)
                _atomic_write(out, result.output)

            # Update context for next phase
            context[f"_phase_{phase.id}"] = result.output
            # Track last quality score for evolution log (FIX H5)
            if result.quality_score is not None:
                context["_last_quality_score"] = result.quality_score

        return True

    # ------------------------------------------------------------------ #
    # Fanout execution (parallel-style, sequential in single-agent mode)
    # ------------------------------------------------------------------ #

    def _run_fanout(
        self,
        harness: HarnessDefinition,
        workspace: Path,
        checkpoint: Checkpoint,
        context: Dict[str, Any],
        start_phase: int,
        phases_run: List[str],
        phases_failed: List[str],
        runbook_fired: Optional[List[str]] = None,  # BUG-3 수정: runbook 전달
    ) -> bool:
        """Fanout: skip-able phases run in parallel, abort phases run sequentially.
        Groups of consecutive skip phases execute concurrently via ThreadPoolExecutor.
        Abort phases always run sequentially (depend on prior phase output).
        FIX C3: start_phase respected so resume works for fanout harnesses.
        """
        fanout_results: Dict[str, str] = {}
        lock = threading.Lock()

        def _run_one(i: int, phase: PhaseDefinition) -> tuple[int, PhaseDefinition, "PhaseResult"]:
            serializable_ctx = {
                k: v for k, v in context.items()
                if not k.startswith("_")
                and isinstance(v, (str, int, float, bool, list, dict, type(None)))
            }
            checkpoint.update(i, phase.id, {"context": serializable_ctx})
            return i, phase, self._execute_phase(phase, workspace, context, harness)

        # 페이즈를 순차/병렬 그룹으로 분류
        # skip 페이즈 연속 그룹 → ThreadPool 병렬, abort 페이즈 → 단독 순차
        phases_to_run = [
            (i, ph) for i, ph in enumerate(harness.phases) if i >= start_phase
        ]

        i = 0
        while i < len(phases_to_run):
            idx, phase = phases_to_run[i]

            # abort/abort_noretry 페이즈는 단독 순차 실행
            if phase.on_failure in ("abort", "abort_noretry"):
                _, _, result = _run_one(idx, phase)
                phases_run.append(phase.id)
                if result.success:
                    fanout_results[phase.id] = result.output or ""
                    if result.output and phase.output_file and not getattr(result, "wrote_output_file", False):
                        out = workspace / phase.output_file
                        out.parent.mkdir(parents=True, exist_ok=True)
                        _atomic_write(out, result.output)  # SECURITY-002: 원자적 쓰기
                    if result.quality_score is not None:
                        context["_last_quality_score"] = result.quality_score
                else:
                    phases_failed.append(phase.id)
                    print(f"[nova] Fanout phase {phase.id} failed — aborting (on_failure=abort)")
                    if runbook_fired is not None:
                        self._handle_failure(phase, harness, workspace, context, result, runbook_fired)
                    context["_fanout_results"] = fanout_results
                    return False
                i += 1

            else:
                # skip 페이즈 연속 그룹 수집 → 병렬 실행
                skip_group: List[tuple[int, PhaseDefinition]] = []
                j = i
                while j < len(phases_to_run):
                    _, ph = phases_to_run[j]
                    if ph.on_failure not in ("abort", "abort_noretry"):
                        skip_group.append(phases_to_run[j])
                        j += 1
                    else:
                        break

                # 2026-10-23 근본수정(실측: research 하네스 재현): 연속 skip 그룹은 전부 동시에 시작하므로, 그룹 안의 한 phase 가
                # 같은 그룹 phase 의 output_file 을 input_files 로 쓰면(synthesis <- web_search, kb_context) 생산자가 끝나기 전에
                # 소비자가 시작해 입력 없이 실패/공회전했다(최근 12개 research run 전부 kb_context.md 없음).
                # 하네스마다 on_failure 를 abort 로 바꿔 우회하지 않도록 실행기가 의존성을 읽어 '파도(wave)'로 나눈다:
                # 입력이 같은 그룹의 미완료 산출물이면 다음 파도로 미루고, 각 파도 안에서만 병렬 실행한다.
                _producers = {gph.output_file: gi for gi, gph in skip_group if gph.output_file}
                _waves: List[List[tuple[int, PhaseDefinition]]] = []
                _placed: set = set()
                _pending = list(skip_group)
                while _pending:
                    _wave = []
                    for gi, gph in _pending:
                        _deps = {
                            _producers[f] for f in (gph.input_files or [])
                            if f in _producers and _producers[f] != gi
                        }
                        if _deps <= _placed:
                            _wave.append((gi, gph))
                    if not _wave:  # 순환 의존 방어: 남은 phase 는 순서대로 한 파도로 실행
                        _wave = list(_pending)
                    _waves.append(_wave)
                    _placed |= {gi for gi, _ in _wave}
                    _pending = [x for x in _pending if x[0] not in _placed]

                for _wave in _waves:
                    max_workers = min(len(_wave), 4)  # 최대 4개 병렬
                    with ThreadPoolExecutor(max_workers=max_workers) as pool:
                        futures = {pool.submit(_run_one, gi, gph): (gi, gph) for gi, gph in _wave}
                        for fut in as_completed(futures):
                            try:
                                _, ph, result = fut.result()
                                phases_run.append(ph.id)
                                if result.success:
                                    with lock:
                                        fanout_results[ph.id] = result.output or ""
                                    if result.output and ph.output_file and not getattr(result, "wrote_output_file", False):
                                        out = workspace / ph.output_file
                                        out.parent.mkdir(parents=True, exist_ok=True)
                                        _atomic_write(out, result.output)  # SECURITY-002: 원자적 쓰기
                                    if result.quality_score is not None:
                                        with lock:  # BUG-W8a: race condition 수정 - lock 추가
                                            context["_last_quality_score"] = result.quality_score
                                else:
                                    print(f"[nova] Fanout phase {ph.id} failed — skipping")
                            except Exception as e:
                                print(f"[nova] Fanout phase exception: {e}")
                i = j  # 처리한 그룹 다음으로

        context["_fanout_results"] = fanout_results
        return len(phases_failed) == 0

    # ------------------------------------------------------------------ #
    # Phase executor dispatch
    # ------------------------------------------------------------------ #

    def _execute_phase(
        self,
        phase: PhaseDefinition,
        workspace: Path,
        context: Dict[str, Any],
        harness: HarnessDefinition,
    ) -> PhaseResult:
        timeout = phase.timeout or self.config.phase_timeout
        max_retries = phase.retries if phase.retries is not None else self.config.max_retries

        print(f"\n[nova] Phase: {phase.id} ({phase.executor}) timeout={timeout}s")

        result: PhaseResult = PhaseResult(phase.id, False, error="No attempts made")
        for attempt in range(max_retries + 1):
            if attempt > 0:
                print(f"[nova]   retry {attempt}/{max_retries}")

            try:
                if phase.executor == "llm":
                    result = self._exec_llm(phase, workspace, context, harness, timeout)
                elif phase.executor == "shell":
                    result = self._exec_shell(phase, workspace, context, timeout)
                elif phase.executor == "python":
                    result = self._exec_python(phase, workspace, context, timeout)
                elif phase.executor == "passthrough":
                    result = PhaseResult(phase.id, True, output="")
                else:
                    result = PhaseResult(
                        phase.id,
                        False,
                        error=f"Unknown executor: {phase.executor}",
                    )

                if result.success:
                    # Optional quality gate
                    if phase.quality_check:
                        score = result.quality_score
                        if score is None:
                            # LLM이 스코어 패턴을 반환 안 하면 임계값 미달로 처리
                            print(f"[nova]   quality_score 미파싱 — threshold 미달로 처리")
                            score = 0
                        if score < self.config.quality_threshold:
                            print(
                                f"[nova]   quality={score} < "
                                f"threshold={self.config.quality_threshold} — retrying"
                            )
                            if attempt < max_retries:
                                continue
                            result.success = False
                    return result

            except Exception as e:
                result = PhaseResult(phase.id, False, error=str(e))
                print(f"[nova]   exception: {e}")

            if not result.success and result.error:
                # 2026-11-23: 원인을 출력한다(기존엔 'retry 1/2' 만 찍혀 템플릿 오류가 LLM 장애처럼 보였다)
                print(f"[nova]   attempt {attempt + 1} failed: {str(result.error)[:300]}")
            if attempt >= max_retries:
                break

        return result

    def _exec_llm(
        self,
        phase: PhaseDefinition,
        workspace: Path,
        context: Dict[str, Any],
        harness: HarnessDefinition,
        timeout: int,
    ) -> PhaseResult:
        # Build prompt: interpolate context variables
        prompt = phase.prompt
        for k, v in context.items():
            prompt = prompt.replace(f"{{{{{k}}}}}", str(v))
        # 2026-11-23 근본수정(실측): CLI 는 --context QUESTION=.. (대문자) 인데 프롬프트는 {{question}} 이면 치환이 안 돼
        # "unresolved template variables" 로 FAIL → retry → skip 되며 원인이 숨겨졌다. 정확 일치가 없을 때만
        # 대소문자 무관으로 한 번 더 치환한다(정확 일치 우선이라 기존 동작은 변하지 않는다).
        _lower_ctx = {str(k).lower(): v for k, v in context.items() if not str(k).startswith("_")}
        import re as _re0
        for _m in set(_re0.findall(r"\{\{([A-Za-z0-9_.\-]+)\}\}", prompt)):
            if _m.lower() in _lower_ctx and _m not in context:
                prompt = prompt.replace("{{" + _m + "}}", str(_lower_ctx[_m.lower()]))

        # 2026-12-12: 미치환 변수 검사는 템플릿 본문(여기까지 조립된 prompt)의 변수만 대상으로 한다. 입력 파일 내용은
        # 뒤에서 붙으므로, 파일 속 설명 예시("{{...}}" 등)가 변수로 오인돼 document_gen 5건이 blocked 됐다(실측).
        _tmpl_prompt = prompt
        # Inject input file contents — both appended AND available as {{ filename }} template vars
        inputs = {}
        # 2026-10-19 근본수정(Why 사고 감사에서 발견): shell phase는 NOVA_HOME/workspace/<harness>/에
        # 산출물을 쓰는데 격리 실행(.run_<id>)의 LLM phase는 workspace/<fname>만 읽어 입력이 비었고,
        # 템플릿 변수({{failure_context.txt}} 등)가 리터럴 그대로 LLM에 전달돼 investigate RCA가
        # 증거 0건으로 공란 5 Whys를 냈다. canonical 경로로 폴백 탐색한다.
        _canonical_ws = Path(self.config.workspace).expanduser() / harness.name
        _missing_inputs = []
        for fname in phase.input_files:
            fpath = workspace / fname
            if not fpath.exists():
                _alt = _canonical_ws / fname
                if _alt.exists():
                    fpath = _alt
            if fpath.exists():
                inputs[fname] = fpath.read_text()
            else:
                _missing_inputs.append(fname)

        # Template substitution for {{ filename }} in prompt
        for fname, content in inputs.items():
            prompt = prompt.replace(f"{{{{{fname}}}}}", content)

        # Append any remaining input files not already substituted
        unsubstituted = {
            fn: ct for fn, ct in inputs.items()
            if f"{{{{{fn}}}}}" not in phase.prompt  # already handled above
        }
        if unsubstituted:
            files_block = "\n\n".join(
                f"=== {fn} ===\n{content}" for fn, content in unsubstituted.items()
            )
            prompt = f"{prompt}\n\n{files_block}"

        if self.config.dry_run:
            print(f"[nova][dry-run] LLM prompt ({len(prompt)} chars)")
            return PhaseResult(phase.id, True, output=f"[dry-run] phase={phase.id}")

        # 2026-10-19: 조용한 실패 차단 -- 입력파일 누락 또는 템플릿 변수 잔존 시 LLM 호출 없이 FAIL.
        # (증거 없이 LLM이 '판정 불가' 문서를 쓰고 phase가 성공으로 기록되는 것을 방지)
        import re as _re
        _required_missing = [f for f in _missing_inputs if f"{{{{{f}}}}}" in phase.prompt]
        if _required_missing:
            return PhaseResult(
                phase.id, False,
                error=f"required input file(s) not found: {_required_missing} "
                      f"(searched {workspace} and {_canonical_ws})",
            )
        # kb_context는 에이전트 워커가 주입하는 선택적 컨텍스트 -> 없으면 빈 문자열로 대체(실패 아님)
        # 선택적 컨텍스트(없으면 빈 문자열, 실패 아님): kb_context 는 워커 주입, rework_evidence 는 역방향 점프
        # 재작업일 때만 존재한다(2026-10-22: 실패 단계의 원본 증거 — 일반 태스크에는 없는 것이 정상).
        for _opt in ("kb_context", "rework_evidence"):
            prompt = prompt.replace("{{" + _opt + "}}", "")
        _leftover = sorted(
            set(_re.findall(r"\{\{([A-Za-z0-9_.\-]+)\}\}", _tmpl_prompt))
            - set(inputs) - {"kb_context", "rework_evidence"}
        )
        if _leftover:
            return PhaseResult(
                phase.id, False,
                error=f"unresolved template variables in prompt: {_leftover}",
            )

        # Pass harness persona as system prompt
        system = harness.persona or ""

        # per-phase LLM 오버라이드: phase에 provider/model 지정 시 동적 인스턴스 생성
        if phase.provider:
            from nova.core.config import LLMConfig
            p = phase.provider.lower()
            # codex/openai provider → config.codex 설정 우선 폴백 (BUG-1 수정)
            if p in ("codex", "openai") and hasattr(self.config, "codex"):
                fallback = self.config.codex
                phase_llm_cfg = LLMConfig(
                    provider=phase.provider,
                    model=phase.model or fallback.model,
                    api_key=phase.api_key or fallback.api_key or self.config.llm.api_key,
                    base_url=phase.base_url or fallback.base_url,
                )
            else:
                phase_llm_cfg = LLMConfig(
                    provider=phase.provider,
                    model=phase.model or self.config.llm.model,
                    api_key=phase.api_key or self.config.llm.api_key,
                    base_url=phase.base_url or self.config.llm.base_url,
                )
            llm = get_llm_provider(phase_llm_cfg)
            print(f"[nova] Phase {phase.id}: provider={phase.provider} model={phase_llm_cfg.model}")
        else:
            llm = self.llm

        output = llm.complete(prompt, system=system, timeout=timeout)

        # Parse quality score from LLM output when quality_check is set
        quality_score: Optional[int] = None
        if phase.quality_check:
            quality_score = _parse_quality_score(output)

        return PhaseResult(phase.id, True, output=output, quality_score=quality_score)

    def _exec_shell(
        self,
        phase: PhaseDefinition,
        workspace: Path,
        context: Dict[str, Any],
        timeout: int,
    ) -> PhaseResult:
        # SECURITY (2026-08-28): 과거에는 context 값(특히 이전 LLM phase의
        # raw 출력 — context["_phase_x"] = result.output)을 `cmd.replace(
        # "{{key}}", str(v))`로 셸 명령 문자열에 직접 문자열치환했다.
        # 실제로 재현 확인: 프롬프트 인젝션 등으로 조작된 LLM 출력이 명령
        # 구분자(", ', ;, $(), 개행 등)를 깨고 임의 명령을 실행시킬 수
        # 있었다 — Black Hat 2026 Check Point 리서치가 LangChain/CrewAI/
        # AutoGen 등 주요 에이전트 프레임워크에서 지적한 것과 동일한
        # 클래스의 결함("prompt-controlled content crossing into trusted
        # framework logic"). shlex.quote()로 감싸는 완화책도 시도했으나,
        # harness 작성자가 이미 자체 인용부호로 값을 감싼 경우(예:
        # `echo "{{x}}"`) 이중 인용이 깨지는 것까지는 막지 못함을 실측
        # 재현으로 확인했다.
        #
        # 근본 수정: `{{key}}` 문자열 템플릿 치환을 셸 명령 조립에서
        # 완전히 제거한다. 실제 21개 harness 전수조사 결과 executor:shell
        # phase가 이 템플릿을 쓰는 사례는 0건이었으므로 제거해도 하위호환
        # 문제가 없다. 이전 phase의 결과가 필요한 harness는 대신
        # NOVA_CTX_<KEY> 환경변수(아래)를 읽도록 작성해야 한다 — 환경변수는
        # 셸이 명령 문자열을 "파싱"하는 단계 이후에 값이 통째로 전달되므로,
        # 값 안에 어떤 인용부호/구분자/개행이 있어도 명령 구조 자체를
        # 바꿀 수 없다(변수 확장 표기 `$NOVA_CTX_X`를 command 안에 직접
        # 쓰지 않는 한 셸이 그 내용을 재해석하지 않는다).
        cmd = phase.command

        env = dict(os.environ)
        for k, v in context.items():
            # 환경변수 이름 규칙: 영숫자/언더스코어만 허용, 나머지는 치환
            safe_key = "".join(c if c.isalnum() or c == "_" else "_" for c in str(k)).upper()
            env[f"NOVA_CTX_{safe_key}"] = str(v)

        # gstack `/careful` parity — 임의 셸 명령 실행 전 파괴적 패턴 검사.
        # HIGH 위험은 config와 무관하게 항상 차단(CarefulViolation),
        # MEDIUM은 careful_allow_medium_override에 따라 경고만 하거나 차단.
        if self.config.careful_enabled:
            try:
                finding = check_command(
                    cmd, allow_medium_override=self.config.careful_allow_medium_override
                )
                if finding is not None:
                    print(
                        f"[nova][careful] MEDIUM-risk command allowed with warning: "
                        f"{finding.pattern_name} — {finding.reason} (matched: {finding.matched_text!r})"
                    )
            except CarefulViolation as e:
                return PhaseResult(phase.id, False, error=str(e))

        if self.config.dry_run:
            print(f"[nova][dry-run] shell: {cmd}")
            return PhaseResult(phase.id, True, output="[dry-run]")

        def _sig(path):
            try:
                st = path.stat()
                return (st.st_mtime_ns, st.st_size)
            except OSError:
                return None

        _of = (workspace / phase.output_file) if getattr(phase, "output_file", None) else None
        _before = _sig(_of) if _of else None
        try:
            proc = subprocess.run(
                cmd, shell=True, capture_output=True, text=True,  # nosec B602 — harness-defined cmd only, no user input
                timeout=timeout, cwd=str(workspace), env=env,
            )
            success = proc.returncode == 0
            output = proc.stdout + proc.stderr
            res = PhaseResult(phase.id, success, output=output, error=proc.stderr)
            if _of is not None:
                _after = _sig(_of)
                # 실행 중 파일이 새로 생기거나 바뀌었고 내용이 있으면 셸이 직접 채운 것이다.
                res.wrote_output_file = bool(_after and _after[1] > 0 and _after != _before)
            return res
        except subprocess.TimeoutExpired:
            return PhaseResult(phase.id, False, error=f"Shell command timed out after {timeout}s")

    def _exec_python(
        self,
        phase: PhaseDefinition,
        workspace: Path,
        context: Dict[str, Any],
        timeout: int = 120,
    ) -> PhaseResult:
        """Execute inline Python code defined in phase.command."""
        import signal

        # gstack `/careful` parity — 인라인 Python 코드도 subprocess/os.system
        # 등을 통해 동일한 파괴적 명령을 실행할 수 있으므로 동일 검사를 적용.
        if self.config.careful_enabled:
            try:
                finding = check_command(
                    phase.command, allow_medium_override=self.config.careful_allow_medium_override
                )
                if finding is not None:
                    print(
                        f"[nova][careful] MEDIUM-risk command allowed with warning: "
                        f"{finding.pattern_name} — {finding.reason} (matched: {finding.matched_text!r})"
                    )
            except CarefulViolation as e:
                return PhaseResult(phase.id, False, error=str(e))

        local_vars: Dict[str, Any] = {"workspace": workspace, "context": context, "output": ""}

        def _timeout_handler(signum: int, frame: object) -> None:
            raise TimeoutError(f"Python phase '{phase.id}' timed out after {timeout}s")

        old_handler = None
        # 2026-10-23 근본수정(실측): signal.signal() 은 메인 스레드에서만 가능하다. fanout 의 연속 skip phase 는
        # ThreadPoolExecutor 스레드에서 실행되므로 python phase 가 항상 'signal only works in main thread' 로 실패했다
        # (code_review 의 trajectory_check/faithfulness_check/dod_verify 가 매 실행 실패 -> report.md 7월 이후 미생성,
        #  research 의 kb_context 12회 연속 미생성). 비메인 스레드에서는 SIGALRM 타임아웃을 쓰지 않는다
        # (phase 자체가 subprocess timeout 등으로 한정되어 있고, 전체는 워커의 AGENT_TIMEOUT 이 보호한다).
        import threading as _th
        use_signal = hasattr(signal, "SIGALRM") and _th.current_thread() is _th.main_thread()  # Windows/스레드 제외
        try:
            if use_signal:
                old_handler = signal.signal(signal.SIGALRM, _timeout_handler)
                signal.alarm(timeout)
            # NOTE: exec(code, globals, locals) 분리 시 genexpr/listcomp 스코프가 globals를
            # 참조하기 때문에 locals에 정의된 변수를 찾지 못하는 Python 버그가 있음.
            # globals dict에 local_vars를 병합하여 단일 namespace로 실행한다.
            exec_globals = {"__builtins__": __builtins__}
            exec_globals.update(local_vars)
            exec(phase.command, exec_globals)  # noqa: S102
            # local_vars "output" 키를 exec_globals에서 읽어온다
            local_vars.update(exec_globals)
            return PhaseResult(phase.id, True, output=str(local_vars.get("output", "")))
        except TimeoutError as e:
            return PhaseResult(phase.id, False, error=str(e))
        except Exception as e:
            return PhaseResult(phase.id, False, error=str(e))
        finally:
            if use_signal:
                signal.alarm(0)
                if old_handler is not None:
                    signal.signal(signal.SIGALRM, old_handler)

    # ------------------------------------------------------------------ #
    # Failure handling
    # ------------------------------------------------------------------ #

    def _handle_failure(
        self,
        phase: PhaseDefinition,
        harness: HarnessDefinition,
        workspace: Path,
        context: Dict[str, Any],
        result: PhaseResult,
        runbook_fired: List[str],
    ) -> bool:
        """Apply RunBook rules. Returns True if the phase should be considered recovered."""
        for rule in harness.runbook:
            if rule.symptom.lower() in result.error.lower():
                print(f"[nova] RunBook match: symptom='{rule.symptom}' action='{rule.action}'")
                runbook_fired.append(rule.symptom)

                if rule.action.startswith("wait:"):
                    secs = int(rule.action.split(":")[1])
                    print(f"[nova] RunBook: waiting {secs}s before escalating")
                    time.sleep(min(secs, 10))  # cap at 10s in practice
                    return False
                elif rule.action == "notify":
                    self.notifier.send(
                        f"[NOVA RunBook] {harness.name}/{phase.id}: {result.error}"
                    )
                    return False
                else:
                    # Treat action as a shell command
                    subprocess.run(rule.action, shell=True, cwd=str(workspace))  # nosec B602 — runbook action, harness-controlled
                    return False

        self.notifier.send(
            f"[NOVA] {harness.name}/{phase.id} failed: {result.error[:200]}"
        )
        return False


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_quality_score(text: str) -> Optional[int]:
    """
    FIX C2: Extract a numeric quality score (0-100) from LLM output.

    Looks for patterns like:
      SCORE: 85
      Quality: 72/100
      quality_score: 90
      [SCORE=88]
    Returns None if no score found (gate is skipped, not failed).
    """
    import re
    patterns = [
        r"(?:SCORE|quality[_\s]?score|score)\s*[:=]\s*(\d{1,3})",
        r"(\d{1,3})\s*/\s*100",
        r"\[SCORE=(\d{1,3})\]",
        r"(\d{1,3})\s*(?:out of|\/)\s*100",
    ]
    for pattern in patterns:
        m = re.search(pattern, text, re.IGNORECASE)
        if m:
            val = int(m.group(1))
            if 0 <= val <= 100:
                return val
    return None
