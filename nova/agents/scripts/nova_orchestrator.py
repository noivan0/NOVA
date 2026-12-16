#!/usr/bin/env python3
"""
nova_orchestrator.py — NOVA 멀티에이전트 오케스트레이터 v2
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

설계 원칙:
  - 에이전트별 subprocess.Popen() → 독립 PID
  - 워커(nova_agent_worker.py)가 kanban complete/block 자체 처리
    (오케스트레이터 생존 여부와 무관)
  - 오케스트레이터는 파견 + 감시 + 로그만 담당
  - PARALLEL_GROUPS: canary+health, retro+document 동시 Popen

공유 자원:
  brain.db  WAL 동시 읽기 OK
  KB 파일   읽기 전용
  MEMORY.md 읽기 전용
  handoff.json workspace 읽기/쓰기

실행:
  # kanban ready 태스크 전체 파견 (chain_engine이 호출)
  python3 nova_orchestrator.py --dispatch --board nova-loop

  # 단일 에이전트 파견 후 완료 대기
  python3 nova_orchestrator.py --agent nova-dev \\
      --task-id t_xxx --board nova-loop \\
      --context '{"topic":"..."}' --wait

  # 실행 중 에이전트 현황
  python3 nova_orchestrator.py --status
"""
from __future__ import annotations

import os, sys, json, uuid, time, sqlite3, subprocess, threading, signal, argparse, re, ast
from datetime import datetime
from pathlib import Path
from typing import Optional

try:
    # 2026-09-09 리팩토링: router 태그 파싱을 kernel 공통 모듈로 단일화.
    # 이 스크립트는 PYTHONPATH에 nova 저장소 루트가 실려서 실행되는 것이
    # 전제(nova_agent_worker.py 등과 동일 관례)이지만, 혹시 없어도 안전하게
    # 인라인 폴백으로 떨어지도록 방어한다(가용성 > 순수성).
    _nova_repo_candidates = [Path(__file__).resolve().parents[3], Path.home() / "nova"]
    for _p in _nova_repo_candidates:
        if str(_p) not in sys.path and (_p / "nova" / "kernel" / "harness_routing.py").exists():
            sys.path.insert(0, str(_p))
    from nova.kernel.harness_routing import resolve_harness_for_agent
except Exception:
    def resolve_harness_for_agent(agent, default_harness, context):
        """kernel.harness_routing import 실패 시 인라인 폴백(동일 로직 최소 복제)."""
        if not default_harness or agent != "nova-dev" or not context:
            return default_harness
        title = str(context.get("topic", ""))
        m = re.search(r"\[router:[0-9a-f]+\]\s*(\[[^\]]*\])", title)
        if not m:
            return default_harness
        try:
            teams = ast.literal_eval(m.group(1))
        except Exception:
            return default_harness
        non_code_teams = {"team-planning", "team-analysis"}
        if teams and all(t in non_code_teams for t in teams):
            return "document_gen"
        return default_harness

# ── 환경 ─────────────────────────────────────────────────────────────────────
HERMES_HOME = Path(os.environ.get("HERMES_HOME", str(Path.home() / ".hermes"))).expanduser()
NOVA_HOME   = Path(os.environ.get("NOVA_HOME",   str(Path.home() / ".nova"))).expanduser()
BRAIN_DB    = NOVA_HOME / "brain.db"
WORKER_PY   = HERMES_HOME / "bin" / "nova_agent_worker.py"

# api_key 주입 — 1순위: .env HERMES_MASTER_APIKEY / 2순위: config.yaml model.api_key
def _inject_api_key() -> None:
    try:
        import yaml as _y
        key = ""
        _env_path = HERMES_HOME / ".env"
        if _env_path.exists():
            for _ln in _env_path.read_text(errors="replace").splitlines():
                if _ln.strip().startswith("HERMES_MASTER_APIKEY="):
                    key = _ln.strip().split("=", 1)[1].strip()
                    break
        if not key:
            key = _y.safe_load((HERMES_HOME / "config.yaml").read_text()).get("model", {}).get("api_key", "")
        if key:
            for v in ("NOVA_LLM_API_KEY", "HMG_API_KEY", "ANTHROPIC_API_KEY",
                      "OPENAI_API_KEY", "NOVA_KB_EMBEDDING_API_KEY", "NOVA_CODEX_API_KEY",
                      "NOVA_IMAGE_GEN_API_KEY"):
                os.environ.setdefault(v, key)
    except Exception:
        pass

_inject_api_key()

# ── HARNESS_AGENTS 매핑 ───────────────────────────────────────────────────────
HARNESS_AGENTS: dict[str, str] = {
    "nova-autoplan":         "research",
    "nova-dev":              "code_implement",
    "nova-review":           "code_review",
    "nova-cso":              "security_sign_off",
    "nova-qa":               "qa",
    "nova-ship":             "ship",
    "nova-checkpoint":       "go_nogo",
    "nova-canary":           "canary",
    "nova-health":           "health",
    "nova-evaluator":        "kpi_evaluate",
    "nova-retro":            "retro",
    "nova-learn":            "learn",
    "nova-document":         "document_gen",
    "nova-document-release": "document_release",
    "nova-investigate":      "investigate",
    "nova-research":         "research",
    "nova-sysaudit":         "system_audit",    # BUG-FAIL-1: 누락 추가 — 체인 최후단계 파견 가능
    "nova-marketing":        "go_nogo",
    "nova-strategy":         "document_gen",
    "nova-careful":          "security_sign_off",
    "nova-validator":        "qa",
    "nova-benchmark":        "kpi_evaluate",
    # 2026-09-11 근본배선: auto_assign_agent() 폴백(nova_chain_engine.py)이
    # 배정하는 team_router 진입점. 매칭 안 되는 신규요청을 방치하지 않고
    # 역할풀(Ring2) 라우팅으로 넘긴다(실측: "고양이 사료 브랜드 비교해줘"
    # 등 UNASSIGNED 방치 사례 근본해결).
    "nova-router":           "team_router",
}

# 병렬 파견 그룹 (FORK 후 동시 ready 쌍)
PARALLEL_GROUPS: list[frozenset] = [
    frozenset({"nova-canary", "nova-health"}),    # checkpoint FORK 병렬
    frozenset({"nova-retro",  "nova-learn"}),     # evaluator FORK 병렬 (BUG-PARALLEL 수정: document→learn)
]

AGENT_TIMEOUT = 2400  # 워커 프로세스 최대 실행 시간 (2026-12-10: research 하네스 deep_research phase 가 1700s 라 600s 로는 매번 중도 kill 됐다. 체인엔진 호출 한도 3600s 미만 유지)

import threading, signal

# ── 로그 ─────────────────────────────────────────────────────────────────────
_log_lock = threading.Lock()

def log(msg: str, src: str = "orchestrator") -> None:
    ts   = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}][{src}] {msg}"
    with _log_lock:
        print(line, flush=True)
    try:
        lf = NOVA_HOME / "logs" / "orchestrator.log"
        lf.parent.mkdir(parents=True, exist_ok=True)
        with open(lf, "a") as f:
            f.write(line + "\n")
    except Exception:
        pass


# ── 에이전트 레지스트리 ───────────────────────────────────────────────────────
class AgentRegistry:
    """실행 중 에이전트 PID 추적 (thread-safe)"""
    def __init__(self):
        self._lock = threading.Lock()
        self._procs: dict[str, dict] = {}

    def add(self, agent: str, proc: subprocess.Popen, task_id: str) -> None:
        with self._lock:
            self._procs[agent] = {"proc": proc, "task_id": task_id,
                                   "pid": proc.pid, "started": time.time()}
        log(f"등록: {agent} pid={proc.pid}")

    def remove(self, agent: str) -> None:
        with self._lock:
            self._procs.pop(agent, None)

    def running(self) -> list[str]:
        with self._lock:
            return list(self._procs.keys())

    def kill_all(self) -> None:
        with self._lock:
            for ag, info in list(self._procs.items()):
                try:
                    _kill_group(info["proc"], grace=2)
                    log(f"종료 요청: {ag} pid={info['pid']}")
                except Exception:
                    pass
            self._procs.clear()

    def status(self) -> list[dict]:
        with self._lock:
            now = time.time()
            return [
                {"agent": ag, "pid": v["pid"], "task_id": v["task_id"],
                 "elapsed_s": round(now - v["started"], 1)}
                for ag, v in self._procs.items()
            ]


def _kill_group(proc, grace: float = 3.0) -> None:
    """워커의 프로세스 그룹 전체를 SIGTERM, 유예 후 남으면 SIGKILL. 그룹이 이미 없으면 무시."""
    try:
        pgid = os.getpgid(proc.pid)
    except (ProcessLookupError, OSError):
        proc.kill()
        return
    if pgid == os.getpgid(0):  # 방어: 우리 자신의 그룹이면 건드리지 않고 워커만 종료
        proc.kill()
        return
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(pgid, sig)
        except (ProcessLookupError, PermissionError):
            return
        if sig == signal.SIGTERM:
            end = time.time() + grace
            while time.time() < end:
                try:
                    os.killpg(pgid, 0)
                except (ProcessLookupError, PermissionError):
                    return
                time.sleep(0.1)


REGISTRY = AgentRegistry()


# ── 에이전트 파견 ─────────────────────────────────────────────────────────────
def _worker_env() -> dict:
    return {
        **os.environ,
        "HERMES_HOME": str(HERMES_HOME),
        "NOVA_HOME":   str(NOVA_HOME),
        "PYTHONPATH":  str(HERMES_HOME / "bin") + ":" + str(Path.home() / "nova"),
    }


def dispatch_agent(agent: str, task_id: str, board: str,
                   context: dict, on_done=None) -> Optional[subprocess.Popen]:
    """
    에이전트를 독립 subprocess로 파견.
    워커 자체가 kanban complete/block 처리 → 오케스트레이터 생존 불필요.
    on_done(agent, task_id, ok, summary) 는 선택적 감시 콜백.
    """
    harness = HARNESS_AGENTS.get(agent)
    if not harness:
        log(f"harness 없음: {agent} passthrough", agent)
        return None

    # 2026-09-09 근본수정(결함#7 재발 확정) → 2026-09-09 리팩토링: router 태그 파싱 로직을
    # nova/kernel/harness_routing.py로 단일화(공통 진실원). 이 dispatch_agent()(정상 성공
    # 경로)와 nova_chain_engine.py._execute_harness_for_agent()(예외 폴백 경로) 양쪽이
    # 동일 함수를 호출하므로, 한쪽만 고치고 다른 쪽을 빠뜨리는 결함#7류 재발이 구조적으로
    # 불가능해졌다.
    harness = resolve_harness_for_agent(agent, harness, context)

    if agent in REGISTRY.running():
        log(f"이미 실행 중: {agent}", agent)
        return None

    cmd = [
        sys.executable, str(WORKER_PY),
        "--agent",   agent,
        "--harness", harness,
        "--task-id", task_id,
        "--board",   board,
        "--context", json.dumps(context, ensure_ascii=False),
    ]

    log(f"파견: {agent}→{harness} pid=? task={task_id}")
    try:
        proc = subprocess.Popen(
            cmd, env=_worker_env(),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,  # 2026-12-09: 워커+자식을 한 프로세스 그룹으로 묶어 타임아웃 시 고아 방지
        )
    except Exception as e:
        log(f"Popen 실패: {agent} {e}")
        return None

    REGISTRY.add(agent, proc, task_id)

    # 감시 스레드 (비데몬 — 오케스트레이터 종료 후에도 완료까지 유지)
    t = threading.Thread(
        target=_watch, args=(agent, task_id, proc, on_done, board),
        daemon=False,  # ★ 비데몬: 프로세스 종료 후에도 완료 보장
        name=f"watch-{agent}",
    )
    t.start()
    log(f"파견 완료: {agent} pid={proc.pid}")
    return proc


def _watch(agent: str, task_id: str, proc: subprocess.Popen,
           on_done=None, board: str = "nova-loop") -> None:
    """워커 프로세스 완료 감시 (비데몬 스레드)"""
    try:
        stdout, stderr = proc.communicate(timeout=AGENT_TIMEOUT)
    except subprocess.TimeoutExpired:
        log(f"TIMEOUT ({AGENT_TIMEOUT}s): {agent}", agent)
        _kill_group(proc)  # 2026-12-09: proc.kill()만으로는 연구 자식이 고아로 남았다
        # BUG-D4 수정: kill 후 communicate에 timeout 추가 — 고아 자식이 pipe 보유 시 hang 방지
        try:
            stdout, stderr = proc.communicate(timeout=30)
        except subprocess.TimeoutExpired:
            stdout, stderr = "", "communicate timeout after kill"
        REGISTRY.remove(agent)
        # 2026-12-10: 워커가 죽으면 complete/block 을 처리할 주체가 없어 태스크가 ready 로 영구 방치됐다(t_04c1e383 22h).
        # 재파견 폭주를 막기 위해 transient 로 block 한다(워치독이 24h 후 stale-blocked 로 정리).
        if not str(task_id).startswith("manual-"):
            try:
                subprocess.run(["hermes", "kanban", "--board", board, "block", str(task_id),
                                f"orchestrator TIMEOUT {AGENT_TIMEOUT}s: {agent}", "--kind", "transient"],
                               capture_output=True, text=True, timeout=15)
            except Exception as _be:
                log(f"TIMEOUT 후 block 실패: {task_id} {_be}", agent)
        if on_done:
            on_done(agent, task_id, False, "TIMEOUT")
        return

    REGISTRY.remove(agent)
    ok  = (proc.returncode == 0)

    # 결과 JSON 파싱
    result = {}
    if stdout and "__AGENT_RESULT__" in stdout:
        try:
            raw    = stdout.split("__AGENT_RESULT__")[1].split("__END_RESULT__")[0]
            result = json.loads(raw)
        except Exception:
            pass

    summary = result.get("summary", (stderr or "")[:200])
    log(f"완료: {agent} ok={ok} pid={proc.pid} {summary[:50]}", agent)

    # 2026-12-17: 워커 사망 원인 보존. 이전엔 stderr 를 200자로 자르고 로그엔 50자만 남아(Traceback 첫 줄뿐)
    # 20건의 사망 원인을 사후에 확정할 수 없었다. 비정상 종료는 전체 stderr 를 파일로 남긴다.
    if not ok:
        try:
            ed = NOVA_HOME / "logs" / "worker_stderr"
            ed.mkdir(parents=True, exist_ok=True)
            (ed / f"{datetime.now().strftime('%Y%m%d_%H%M%S')}_{agent}_{proc.pid}.log").write_text(
                f"agent={agent} task={task_id} rc={proc.returncode}\n--- stderr ---\n{(stderr or '')[-20000:]}\n--- stdout(tail) ---\n{(stdout or '')[-4000:]}\n",
                encoding="utf-8")
            old_files = sorted(ed.glob("*.log"))[:-300]      # 최근 300개만 유지
            for _f in old_files:
                _f.unlink(missing_ok=True)
        except Exception as _e:
            log(f"stderr 보존 실패(무시): {_e}", agent)

    # 2026-12-17: 워커가 비정상 종료했는데 카드가 아직 ready/running 이면 아무도 종결 상태를 부여하지 않는다
    # (SIGKILL·OOM·인터프리터 Traceback 등 워커 자신이 block 못 하는 경우). 오케스트레이터가 마지막 안전망으로 transient block.
    if not ok and not str(task_id).startswith("manual-"):
        try:
            _s = subprocess.run(["hermes", "kanban", "--board", board, "show", str(task_id), "--json"],
                                capture_output=True, text=True, timeout=30)
            _st = str((json.loads(_s.stdout).get("task") or {}).get("status") or "") if _s.returncode == 0 else ""
            if _st in ("ready", "running", "todo", ""):
                _b = subprocess.run(["hermes", "kanban", "--board", board, "block", str(task_id),
                                     f"워커 비정상 종료(rc={proc.returncode}): {agent}", "--kind", "transient"],
                                    capture_output=True, text=True, timeout=30)
                log(f"비정상 종료 카드 회수: {task_id} {_st or '?'} -> block rc={_b.returncode}", agent)
        except Exception as _e:
            log(f"비정상 종료 카드 회수 실패: {task_id} {_e}", agent)

    if on_done:
        on_done(agent, task_id, ok, summary)


# ── kanban 연동 ───────────────────────────────────────────────────────────────
def kanban_list(board: str) -> list[dict]:
    r = subprocess.run(
        ["hermes", "kanban", "--board", board, "list", "--json"],
        capture_output=True, text=True, timeout=10
    )
    if r.returncode == 0 and r.stdout.strip():
        try:
            return json.loads(r.stdout)
        except Exception:
            pass
    return []


# ── ready 태스크 일괄 파견 ────────────────────────────────────────────────────
def dispatch_ready(board: str, wait: bool = False) -> int:
    """
    kanban ready 태스크 → 에이전트별 독립 Popen 파견.
    PARALLEL_GROUPS 에 속한 에이전트는 동시 파견.
    워커 자체가 kanban complete/block 처리하므로 오케스트레이터는 감시만.
    """
    tasks  = kanban_list(board)
    ready  = [t for t in tasks if t.get("status") == "ready"
              and t.get("assignee") in HARNESS_AGENTS]

    if not ready:
        log(f"ready 태스크 없음 (board={board})")
        return 0

    log(f"ready 태스크 {len(ready)}개 발견: {[t.get('assignee') for t in ready]}")

    dispatched  = 0
    handled     = set()
    ready_set   = {t.get("assignee", "") for t in ready}

    # 1) 병렬 그룹 동시 파견
    for grp in PARALLEL_GROUPS:
        overlap = grp & ready_set
        if len(overlap) < 2:
            continue
        log(f"병렬 파견: {list(overlap)}")
        for task in [t for t in ready if t.get("assignee") in overlap]:
            ag  = task["assignee"]
            tid = task["id"]
            ttl = task.get("title", "")
            proc = dispatch_agent(ag, tid, board, {"topic": ttl[:80]})
            if proc:
                dispatched += 1
                handled.add(ag)

    # 2) 단독 순차 파견
    for task in ready:
        ag  = task.get("assignee", "")
        tid = task.get("id", "")
        ttl = task.get("title", "")
        if ag in handled:
            continue
        proc = dispatch_agent(ag, tid, board, {"topic": ttl[:80]})
        if proc:
            dispatched += 1

    if wait:
        log("완료 대기...")
        while REGISTRY.running():
            time.sleep(2)
        log("전체 에이전트 완료")

    return dispatched


# ── 진입점 ───────────────────────────────────────────────────────────────────
def main() -> None:
    parser = argparse.ArgumentParser(description="NOVA 멀티에이전트 오케스트레이터")
    parser.add_argument("--board",    default="nova-loop")
    parser.add_argument("--agent",    help="단일 에이전트")
    parser.add_argument("--harness",  help="단일 파견 harness (선택)")
    parser.add_argument("--task-id",  dest="task_id",
                        default="manual-" + uuid.uuid4().hex[:8])
    parser.add_argument("--context",  default="{}")
    parser.add_argument("--dispatch", action="store_true", help="ready 일괄 파견")
    parser.add_argument("--status",   action="store_true", help="현황")
    parser.add_argument("--wait",     action="store_true", help="완료까지 대기")
    args = parser.parse_args()

    signal.signal(signal.SIGTERM, lambda s, f: (REGISTRY.kill_all(), sys.exit(0)))

    if args.status:
        st = REGISTRY.status()
        print(json.dumps({"running": st, "count": len(st)},
                         indent=2, ensure_ascii=False))
        return

    if args.agent:
        harness = args.harness or HARNESS_AGENTS.get(args.agent, "")
        if not harness:
            print(f"harness 없음: {args.agent}", file=sys.stderr)
            sys.exit(1)
        ctx = json.loads(args.context)
        done_ev   = threading.Event()
        result_hd = {}

        def _done(ag, tid, ok, summary):
            result_hd.update({"ok": ok, "summary": summary})
            done_ev.set()

        proc = dispatch_agent(args.agent, args.task_id, args.board, ctx, on_done=_done)
        if not proc:
            sys.exit(1)

        if args.wait:
            done_ev.wait(timeout=AGENT_TIMEOUT + 30)
            print(json.dumps(result_hd, ensure_ascii=False))
            sys.exit(0 if result_hd.get("ok") else 1)
        else:
            print(json.dumps({"agent": args.agent, "pid": proc.pid,
                               "task_id": args.task_id}, ensure_ascii=False))
            # 비데몬 스레드가 살아있으므로 프로세스는 완료까지 대기
            for t in threading.enumerate():
                if t.name.startswith("watch-") and t.is_alive():
                    t.join()

    elif args.dispatch:
        n = dispatch_ready(args.board, wait=args.wait)
        log(f"파견 완료: {n}개")
        print(json.dumps({"dispatched": n, "running": REGISTRY.running()},
                         ensure_ascii=False))
        if not args.wait:
            # 비데몬 감시 스레드 완료까지 대기
            for t in threading.enumerate():
                if t.name.startswith("watch-") and t.is_alive():
                    t.join()

    else:
        parser.print_help()


if __name__ == "__main__":
    main()
