#!/usr/bin/env python3
"""
nova_agent_worker.py — NOVA 독립 에이전트 워커 프로세스 v2
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

오케스트레이터(nova_orchestrator.py)가 subprocess.Popen()으로
이 스크립트를 에이전트별 독립 프로세스로 실행한다.

자체 kanban 처리 보장:
  완료 시 self → kanban complete/block 직접 처리
  오케스트레이터 생존 여부와 무관하게 동작.

공유 자원 (WAL 동시 접근):
  brain.db  → WAL 모드, busy_timeout=10s, 동시 읽기 OK
  KB 파일   → page_chunks BM25 읽기 전용
  MEMORY.md → 실시간 보조 읽기 전용
  handoff.json → workspace별 읽기/쓰기

실행:
  python3 nova_agent_worker.py \\
      --agent   nova-dev \\
      --harness code_implement \\
      --task-id t_abc123 \\
      --board   nova-loop \\
      --context '{"topic":"구현 주제"}'
"""
from __future__ import annotations

import os, sys, json, re, uuid, sqlite3, time, argparse, signal, subprocess, traceback
from pathlib import Path
try:
    sys.path.insert(0, os.path.expanduser('~/.hermes/bin')); from db_metrics import record as _dbm
except Exception:
    def _dbm(*a, **k): return False
from typing import Optional
from datetime import datetime, timezone

# ── 2단계(락 개선): 쓰기 연결 = nova_db.connect(role=write, busy_timeout 30s) / 모듈 없으면 기존 동작 ──
def _wconn(_p, **_k):
    try:
        import sys as _s, os as _o
        _s.path.insert(0, _o.path.expanduser("~/.hermes/bin"))
        import nova_db as _n
    except Exception:
        import sqlite3 as _q
        return _q.connect(_p, **_k)
    return _n.connect(_p, role="write")

# ── 환경 ─────────────────────────────────────────────────────────────────────
HERMES_HOME = Path(os.environ.get("HERMES_HOME", str(Path.home() / ".hermes"))).expanduser()
NOVA_HOME   = Path(os.environ.get("NOVA_HOME",   str(Path.home() / ".nova"))).expanduser()
BRAIN_DB    = NOVA_HOME / "brain.db"
KB_ROOT     = HERMES_HOME / "kb"
MEMORY_FILE = HERMES_HOME / "memories" / "MEMORY.md"

# nova 패키지 sys.path 주입
for _p in (str(Path.home() / "nova"), str(HERMES_HOME / "bin")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

# api_key 주입 — 1순위: .env HERMES_MASTER_APIKEY / 2순위: config.yaml model.api_key
def _inject_api_key() -> None:
    try:
        import yaml as _yaml
        key = ""
        _env_path = HERMES_HOME / ".env"
        if _env_path.exists():
            for _ln in _env_path.read_text(errors="replace").splitlines():
                if _ln.strip().startswith("HERMES_MASTER_APIKEY="):
                    key = _ln.strip().split("=", 1)[1].strip()
                    break
        if not key:
            key = _yaml.safe_load((HERMES_HOME / "config.yaml").read_text()).get("model", {}).get("api_key", "")
        if key:
            # 2026-10-23: 환경 의존 값(게이트웨이 URL/모델)을 코드에서 분리했다. 운영은 ~/.hermes/.env 의
            # NOVA_LLM_* 가 오케스트레이터 환경으로 이미 상속되므로(실측) 코드에 리터럴을 둘 이유가 없다.
            # 이 파일은 공개 미러와 같은 코드가 되어야 하므로(사본 drift 근절), .env 에서 읽고 없으면 비워 둔다.
            for _ln in (_env_path.read_text(errors="replace").splitlines() if _env_path.exists() else []):
                _ln = _ln.strip()
                for _k in ("NOVA_LLM_PROVIDER", "NOVA_LLM_BASE_URL", "NOVA_LLM_MODEL"):
                    if _ln.startswith(_k + "="):
                        os.environ.setdefault(_k, _ln.split("=", 1)[1].strip().strip('"').strip("'"))
            for var in ("NOVA_LLM_API_KEY", "HMG_API_KEY", "ANTHROPIC_API_KEY",
                        "OPENAI_API_KEY", "NOVA_KB_EMBEDDING_API_KEY", "NOVA_CODEX_API_KEY",
                        "NOVA_IMAGE_GEN_API_KEY"):
                os.environ.setdefault(var, key)
    except Exception:
        pass

_inject_api_key()


# ── 로그 ─────────────────────────────────────────────────────────────────────
_AGENT = ""  # main()에서 설정

def _log(msg: str) -> None:
    ts  = datetime.now().strftime("%H:%M:%S")
    pid = os.getpid()
    line = f"[{ts}][pid={pid}][{_AGENT or 'worker'}] {msg}"
    print(line, flush=True)
    try:
        lf = NOVA_HOME / "logs" / f"agent_{_AGENT}.log"
        lf.parent.mkdir(parents=True, exist_ok=True)
        with open(lf, "a") as f:
            f.write(line + "\n")
    except Exception:
        pass


# ── brain.db 공유 접근 ────────────────────────────────────────────────────────
def _db(timeout: float = 15.0) -> sqlite3.Connection:
    c = _wconn(str(BRAIN_DB), timeout=timeout)       # 2단계: 헬퍼면 busy_timeout 30s, 헬퍼 없으면 아래 기존 설정
    if c.execute("PRAGMA busy_timeout").fetchone()[0] < 30000:
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA busy_timeout=10000")
    return c


# ── KB + MEMORY 컨텍스트 읽기 (공유 읽기 전용) ────────────────────────────────
def read_shared_context(topic: str, agent: str = "") -> str:
    """
    nova_shared_kb 모듈 사용 — KB + wiki + MEMORY + 스프린트 진행 상황 통합.
    모든 에이전트가 동일한 지식베이스 기반으로 같은 방향으로 진행.
    """
    try:
        # nova_shared_kb.py를 직접 임포트 (같은 HERMES_HOME/bin 디렉토리)
        shared_kb_path = HERMES_HOME / "bin" / "nova_shared_kb.py"
        import importlib.util as _ilu
        spec = _ilu.spec_from_file_location("nova_shared_kb", shared_kb_path)
        mod  = _ilu.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod.read_context(topic, agent=agent, max_chars=3000)
    except Exception as e:
        # fallback: 기본 KB 읽기
        _log(f"nova_shared_kb 로드 실패, fallback 사용: {e}")
        return _read_context_fallback(topic)


def _read_context_fallback(topic: str) -> str:
    """nova_shared_kb 실패 시 기본 KB + MEMORY 읽기"""
    parts = []
    try:
        uri  = f"file:{BRAIN_DB}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=5)
        conn.execute("PRAGMA query_only=ON")
        kws  = [w.lower() for w in topic.split() if len(w) > 2][:4]
        if kws:
            cond = " OR ".join(f"content LIKE '%{k}%'" for k in kws)
            rows = conn.execute(
                f"SELECT section, content FROM page_chunks WHERE {cond} LIMIT 5"
            ).fetchall()
            if rows:
                parts.append("=== KB ===\n" + "\n".join(
                    f"[{s}] {(c or '')[:200]}" for s, c in rows))
        conn.close()
    except Exception:
        pass
    if MEMORY_FILE.exists():
        try:
            parts.append("=== MEMORY ===\n" +
                         MEMORY_FILE.read_text(encoding="utf-8", errors="ignore")[:500])
        except Exception:
            pass
    return "\n\n".join(parts)


# ── brain.db 쓰기 (WAL 직렬화) ────────────────────────────────────────────────
def record_activity(agent: str, task_id: str, action: str,
                    result: str, duration_s: float, summary: str) -> None:
    try:
        conn = _db()
        conn.execute(
            "INSERT OR IGNORE INTO agent_activity "
            "(id, agent, task_id, action, result, duration_s, summary, recorded_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (uuid.uuid4().hex[:16], agent, task_id, action,
             result, duration_s, summary[:500],
             datetime.now(timezone.utc).isoformat())
        )
        conn.commit()
        conn.close()
    except Exception as e:
        _dbm("worker:record_activity", e)
        _log(f"activity 기록 실패 (무시): {e}")


def broadcast(agent: str, status: str, detail: str = "") -> None:
    """brain.db hermes_events → 다른 에이전트가 상태 공유"""
    try:
        conn = _db()
        eid = uuid.uuid4().hex[:16]
        now = datetime.now(timezone.utc).isoformat()
        conn.execute(
            "INSERT OR IGNORE INTO hermes_events "
            "(id, event_type, severity, title, detail, source_agent, is_read, created_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (eid, f"AGENT_STATUS:{status}", "info",
             f"[{agent}] {status}", detail[:400], agent,
             1 if status in ("RUNNING", "DONE") else 0, now)  # 정상 상태는 처음부터 읽음 → 미읽 이벤트 폭주(컨텍스트 2MB 주입) 방지
        )
        conn.commit()
        conn.close()
    except Exception:
        pass


def write_handoff(agent: str, harness: str, context: dict,
                  summary: str, ok: bool, workspace: Optional[Path] = None) -> None:
    """완료 결과 → workspace/handoff.json (다음 에이전트가 읽음). atomic rename.
    2026-09-10 근본수정(동시성 크로스토크): workspace를 고정경로(NOVA_HOME/
    workspace/{harness})로 재계산하지 않고, 호출자(run_harness가 반환한
    orch.last_workspace)로부터 실제 사용된 경로를 그대로 받는다 -- resume=False
    자율경로는 격리된 임시 디렉토리일 수 있으므로 여기서 고정경로를 다시
    조합하면 동시실행 중인 다른 harness 인스턴스의 결과와 뒤섞인다(3차 수정
    실측재현으로 확인). 근거: kb/fixes/orchestrator-workspace-race-condition-20260910.md
    2026-09-17 근본수정 이식(worker 이원화 해소): 이 로직은 nova/repo(공개
    OSS 미러)에서 먼저 만들어졌으나 환경변수 기본값(NOVA_LLM_PROVIDER 등)은
    그 저장소의 새니타이징(oss-prep) 커밋으로 비워진 더미이므로 이식 대상에서
    제외, 로직만 이 실행경로 실체에 병합함. 근거: kb/fixes/nova-agent-worker-dual-file-merge-20260917.md
    """
    ws = workspace if workspace is not None else (NOVA_HOME / "workspace" / harness)
    ws.mkdir(parents=True, exist_ok=True)
    report = ws / "report.md"
    payload = json.dumps({
        "from_agent":     agent,
        "harness":        harness,
        "context":        context,
        "output_summary": summary[:800],
        "ok":             ok,
        "completed_at":   datetime.now(timezone.utc).isoformat(),
        "report_path":    str(report) if report.exists() else None,
        "pid":            os.getpid(),
    }, ensure_ascii=False, indent=2)
    # atomic rename으로 부분 기록 방지
    tmp = ws / "handoff.json.tmp"
    tmp.write_text(payload, encoding="utf-8")
    tmp.replace(ws / "handoff.json")


# ── KB 동기화 ─────────────────────────────────────────────────────────────────
def sync_kb() -> None:
    """harness 완료 후 workspace → brain.db 인덱싱.
    주의: nova_brain.py가 sqlite_vec를 요구하므로 /usr/bin/python3 사용
    (Hermes venv python에는 sqlite_vec 없음)
    """
    kb_sync = HERMES_HOME / "bin" / "nova_kb_sync.py"
    if not kb_sync.exists():
        return
    # sqlite_vec가 설치된 python3 우선 사용
    for py in ("/usr/bin/python3", "/usr/local/bin/python3", sys.executable):
        if not Path(py).exists():
            continue
        r = subprocess.run(
            [py, str(kb_sync)],
            capture_output=True, text=True, timeout=60,
            env={**os.environ,
                 "HERMES_HOME": str(HERMES_HOME), "NOVA_HOME": str(NOVA_HOME),
                 "PYTHONPATH": str(HERMES_HOME / "bin") + ":" + str(Path.home() / "nova")}
        )
        if r.returncode == 0:
            _log("KB 동기화 완료")
            return
        if "sqlite_vec" not in r.stderr:
            _log(f"kb_sync 실패: {r.stderr[:80]}")
            return
        # sqlite_vec 없으면 다음 python 시도
    _log("kb_sync: sqlite_vec 지원 python3 없음 — 스킵")


# ── kanban 직접 처리 (오케스트레이터 불필요) ──────────────────────────────────

def _on_done_register_takes(board: str, task_id: str, harness_name: str, summary: str, workspace: Optional[Path] = None) -> None:
    """harness 완료 후 brain.db takes 자동 등록 (insight/pattern/lesson 분류).
    2026-09-10 근본수정(동시성 크로스토크): ws_dir를 고정경로로 재계산하지
    않고 호출자로부터 실제 사용된 경로를 받는다(다른 동시실행 harness의
    report.md를 잘못 읽어 오분류된 take가 등록되는 것을 방지). 근거:
    kb/fixes/orchestrator-workspace-race-condition-20260910.md
    """
    import sqlite3, uuid, re
    from datetime import datetime, timezone
    BRAIN = NOVA_HOME / "brain.db"
    if not BRAIN.exists(): return
    ws_dir = workspace if workspace is not None else (NOVA_HOME / "workspace" / harness_name)
    report = ws_dir / "report.md"
    if not report.exists(): return
    text = report.read_text(encoding="utf-8", errors="ignore")
    if len(text) < 50: return
    path_key = str(ws_dir.relative_to(NOVA_HOME)) + "/report.md" if ws_dir.is_relative_to(NOVA_HOME) else str(report)
    now = datetime.now(timezone.utc).isoformat()
    # 섹션별 kind 판별
    SECTION_KIND = {
        'root cause': 'insight', 'rca': 'insight', '원인': 'insight',
        'lesson': 'lesson',      '교훈': 'lesson',
        'pattern': 'pattern',    '패턴': 'pattern', '반복': 'pattern',
        'finding': 'insight',    '발견': 'insight', '결론': 'insight',
        'recommendation': 'insight', '권고': 'insight',
    }
    takes_to_insert = []
    lines = text.split(chr(10))
    cur_kind = 'fact'
    cur_lines = []
    for line in lines:
        m = re.match(r'^#+\s+(.*)', line)
        if m:
            if cur_lines:
                takes_to_insert.append((cur_kind, ' '.join(cur_lines[:3])))
            heading = m.group(1).lower()
            cur_kind = next((v for k, v in SECTION_KIND.items() if k in heading), 'fact')
            cur_lines = []
        else:
            stripped = line.strip().lstrip('-').strip()
            if stripped and len(stripped) > 10:
                cur_lines.append(stripped[:120])
    if cur_lines:
        takes_to_insert.append((cur_kind, ' '.join(cur_lines[:3])))
    if not takes_to_insert:
        takes_to_insert = [('fact', text.strip()[:200].replace(chr(10), ' '))]
    # 2026-10-19 경로 단일화: pages 직접 INSERT 제거 -> kb_core.write_page (전문 청킹, 경로 정규화)
    import kb_core
    _first = (text.lstrip('#').split(chr(10))[0].strip() or harness_name)[:80]
    _wp = kb_core.write_page(path_key, text, agent="harness", page_type="workspace", title=_first, embed=False)
    page_id = _wp["page_id"]
    with _wconn(str(BRAIN)) as c:
        c.execute("PRAGMA journal_mode=WAL")
        existing = c.execute("SELECT COUNT(*) FROM takes WHERE page_id=?", (page_id,)).fetchone()[0]
        if existing > 0: return
        cnt = 0
        for kind, claim in takes_to_insert[:5]:
            if not claim.strip(): continue
            weight = {'insight':0.8,'lesson':0.85,'pattern':0.9,'fact':0.7}.get(kind, 0.7)
            c.execute(
                "INSERT OR IGNORE INTO takes (id,page_id,kind,holder,claim,weight,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?)",
                (uuid.uuid4().hex[:16], page_id, kind, 'nova-harness', claim[:200], weight, now, now)
            )
            cnt += 1
        c.commit()
        _log("takes 등록: " + harness_name + " kind_mix=" + str(cnt))


def kanban_complete(board: str, task_id: str, harness: str = "", workspace: Optional[Path] = None) -> bool:
    """kanban complete 처리. harness report.md 내용을 --result로 전달해 DoD 게이트 통과.
    2026-09-10 근본수정(동시성 크로스토크): workspace를 NOVA_HOME/workspace/
    {harness} 고정경로로 재계산하지 않고, 호출자로부터 실제 사용된 경로를
    받는다(write_handoff와 동일 이유). 근거:
    kb/fixes/orchestrator-workspace-race-condition-20260910.md
    """
    if not board or not task_id:
        return True
    # harness workspace의 report.md를 읽어 DoD 키워드가 들어있는 결과를 task.result에 저장
    result_text = ""
    if harness:
        ws = workspace if workspace is not None else (NOVA_HOME / "workspace" / harness)
        for fname in ("report.md", "summary_report.md", "dod_summary.md"):
            rpt = ws / fname
            if rpt.exists():
                try:
                    result_text = rpt.read_text(encoding="utf-8", errors="ignore")[:2000]
                    break
                except Exception:
                    pass
    cmd = ["hermes", "kanban", "--board", board, "complete", task_id]
    if result_text:
        cmd += ["--result", result_text[:800]]
    # 2026-12-17 근본수정(카드 29h 방치): kanban DB 쓰기 경합으로 이 호출이 10초 타임아웃되면 예외가
    # main() 밖으로 새어 워커가 Traceback 으로 죽고, 카드는 complete/block 어느 쪽도 못 받아 ready 로 영구 방치됐다
    # (실측 20건 전부 '마지막 로그=KB 동기화 완료 → 10~13초 뒤 사망'). 재시도 + 예외 흡수 + 실패 시 block 폴백.
    return _kanban_terminal_call(cmd, board, task_id, "complete", f"result={'있음' if result_text else '없음'}")


def _kanban_state(board: str, task_id: str) -> str:
    """카드 상태 조회(실패 시 '')."""
    try:
        r = subprocess.run(["hermes", "kanban", "--board", board, "show", task_id, "--json"],
                           capture_output=True, text=True, timeout=30)
        if r.returncode == 0:
            return str((json.loads(r.stdout).get("task") or {}).get("status") or "")
    except Exception:
        pass
    return ""


def _kanban_terminal_call(cmd: list, board: str, task_id: str, verb: str, note: str = "") -> bool:
    """complete/block 같은 '카드 종결' 호출. 타임아웃·일시 실패를 재시도하고, 호출이 타임아웃돼도 실제로는
    DB에 반영됐을 수 있으므로 매 시도 뒤 카드 상태로 멱등 확인한다. 예외는 절대 밖으로 내보내지 않는다."""
    for attempt in range(1, 5):
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
            if r.returncode == 0:
                _log(f"kanban {verb}: {task_id} ({note}{', 시도 %d' % attempt if attempt > 1 else ''})")
                return True
            err = (r.stderr or r.stdout or "")[:80]
            if "completion blocked" in err or "unknown id or terminal state" in err or "cannot block" in err:
                # 결정적 거부(DoD 게이트·이미 종결): 재시도해도 같다. 상태만 확인하고 즉시 판정.
                st = _kanban_state(board, task_id)
                if (verb == "complete" and st == "done") or (verb == "block" and st in ("blocked", "done")):
                    _log(f"kanban {verb} 이미 반영됨: {task_id} status={st}")
                    return True
                _log(f"kanban {verb} 거부(재시도 안 함): {task_id} {err} status={st or '?'}")
                return False
        except subprocess.TimeoutExpired:
            err = "timeout 30s"
        except Exception as e:
            err = f"{type(e).__name__}: {e}"[:80]
        st = _kanban_state(board, task_id)
        if (verb == "complete" and st == "done") or (verb == "block" and st in ("blocked", "done")):
            _log(f"kanban {verb} 이미 반영됨: {task_id} status={st} (시도 {attempt}, 직전 오류: {err})")
            return True
        _log(f"kanban {verb} 실패(시도 {attempt}/4): {task_id} {err} status={st or '?'}")
        time.sleep(min(2 ** attempt, 8))
    return False


def kanban_block(board: str, task_id: str, reason: str) -> None:
    if not board or not task_id:
        return
    _kanban_terminal_call(["hermes", "kanban", "--board", board, "block", task_id, reason[:100], "--kind", "transient"],
                          board, task_id, "block", reason[:40])


# ── harness 실행 ─────────────────────────────────────────────────────────────
def run_harness(agent: str, harness_name: str, context: dict, task_id: str = "") -> tuple:
    """HarnessLoader + Orchestrator 직접 호출 (독립 프로세스 내에서).
    2026-09-10 근본수정(동시성 크로스토크): (ok, workspace) 튜플을 반환
    -- 이전엔 bool만 반환해 호출부가 NOVA_HOME/workspace/{harness} 고정
    경로를 재계산했는데, resume=False 자율경로가 격리된 임시 디렉토리를
    쓰게 되면서(orch.last_workspace) 고정경로 재계산 자체가 동시실행중인
    다른 harness 인스턴스의 결과를 잘못 읽는 원인이 됨(실측재현 확인).
    근거: kb/fixes/orchestrator-workspace-race-condition-20260910.md
    """
    from nova.core.config import load_config        # type: ignore
    from nova.core.harness import HarnessLoader     # type: ignore
    from nova.core.orchestrator import Orchestrator  # type: ignore

    cfg = load_config(str(NOVA_HOME / "nova.yaml"))
    cfg.harnesses_dir = str(Path(cfg.harnesses_dir).expanduser())
    cfg.workspace     = str(Path(cfg.workspace).expanduser())

    loader  = HarnessLoader(cfg.harnesses_dir)
    harness = loader.load(harness_name)
    orch    = Orchestrator(cfg)

    # 2026-10-22 근본수정(역방향 점프에 실패 증거 전달): 역방향 태스크 본문의 REWORK_EVIDENCE 블록(nova_chain_engine 이
    # 싣는 실패 단계 원본 결과)을 harness context 로 전달한다. 이전엔 재작업 에이전트가 무엇이 실패했는지 몰라
    # 고장난 파일을 고치지 않고 다른 파일을 새로 구현했다. 블록이 없는 일반 태스크는 그대로 둔다.
    if task_id and "rework_evidence" not in context:
        try:
            _r = subprocess.run(["hermes", "kanban", "--board", os.environ.get("NOVA_BOARD", "nova-loop"),
                                 "show", task_id, "--json"], capture_output=True, text=True, timeout=30)
            _body = (json.loads(_r.stdout).get("task", {}) or {}).get("body", "") if _r.returncode == 0 else ""
            _m = re.search(r"## REWORK_EVIDENCE[^\n]*\n(.*?)\n## /REWORK_EVIDENCE", _body, re.DOTALL)
            if _m and _m.group(1).strip():
                context = {**context, "rework_evidence": _m.group(1).strip()[:2500]}
                _log(f"rework_evidence 주입 ({len(context['rework_evidence'])}자)")
        except Exception as _e:
            _log(f"rework_evidence 로드 실패(무시): {_e}")

    # KB + MEMORY 컨텍스트를 harness context에 주입
    shared_ctx = read_shared_context(context.get("topic", agent))
    if shared_ctx:
        context = {**context, "kb_context": shared_ctx[:2000]}
    # 2026-09-17 근본수정(추적성 결함): task_id가 context에 전혀 전달되지
    # 않아 team_router 같은 harness가 원본 요청 카드를 참조할 방법이
    # 없었다(신규 STAGE_ORDER 카드가 parents=[]로 생성되는 근본원인).
    # context에 이미 명시적으로 있으면 그 값을 존중하고, 없을 때만 채운다.
    if task_id and "origin_task_id" not in context:
        context = {**context, "origin_task_id": task_id}
    return orch.run(harness, context=context, resume=False), orch.last_workspace


# ── 메인 ─────────────────────────────────────────────────────────────────────
def main() -> None:
    global _AGENT
    parser = argparse.ArgumentParser(description="NOVA 독립 에이전트 워커")
    parser.add_argument("--agent",    required=True)
    parser.add_argument("--harness",  required=True)
    parser.add_argument("--task-id",  required=True, dest="task_id")
    parser.add_argument("--board",    default="nova-loop")
    parser.add_argument("--context",  default="{}")
    args = parser.parse_args()

    _AGENT   = args.agent
    agent    = args.agent
    harness  = args.harness
    task_id  = args.task_id
    board    = args.board
    context  = json.loads(args.context)

    # SIGTERM: 정리 후 종료
    def _on_term(sig, frame):
        broadcast(agent, "KILLED", "SIGTERM received")
        kanban_block(board, task_id, "에이전트 강제 종료 (SIGTERM)")
        sys.exit(130)
    signal.signal(signal.SIGTERM, _on_term)

    _log(f"시작 — harness={harness} task={task_id} board={board}")
    broadcast(agent, "RUNNING", json.dumps(context, ensure_ascii=False)[:200])

    t0 = time.time()
    ok = False
    summary = ""
    run_workspace: Optional[Path] = None

    try:
        ok, run_workspace = run_harness(agent, harness, context, task_id=task_id)
        summary = f"harness={harness} ok={ok} pid={os.getpid()}"
        _log(f"{'완료 OK' if ok else '완료 FAIL'}")

        if ok:
            sync_kb()
            write_handoff(agent, harness, context, summary, ok, workspace=run_workspace)
        else:
            # WARN-2 수정: 실패 시에도 handoff 기록 (다음 에이전트가 실패 컨텍스트 인식)
            write_handoff(agent, harness, context, f"FAILED: {summary}", ok, workspace=run_workspace)

    except Exception as e:
        summary = f"예외: {traceback.format_exc()[-500:]}"
        _log(f"예외: {e}")
        # WARN-5 수정: exception 시에도 handoff 기록 (다음 에이전트 handoff chain 유지)
        try:
            write_handoff(agent, harness, context, f"EXCEPTION: {summary[:200]}", False)
        except Exception:
            pass

    duration = round(time.time() - t0, 2)
    status   = "DONE" if ok else "FAILED"

    broadcast(agent, status, summary[:300])
    record_activity(agent, task_id, harness, status, duration, summary[:300])

    # ★ kanban 직접 처리 (오케스트레이터 생존 여부와 무관하게 확실히 처리)
    if ok:
        if not kanban_complete(board, task_id, harness, workspace=run_workspace):
            # complete 가 끝내 실패하면 카드가 ready 로 남지 않도록 transient block (워치독이 24h 후 정리, 재파견 폭주 없음)
            kanban_block(board, task_id, f"{agent} 완료했으나 kanban complete 실패(DB 경합) - 재시도 소진")
        # harness 완료 → takes 자동 등록
        try:
            _on_done_register_takes(board, task_id, harness, summary, workspace=run_workspace)
        except Exception as _te:
            _dbm('worker:on_done_takes', _te)
            _log(f'on_done_takes skip: {_te}')
    else:
        kanban_block(board, task_id, f"{agent} harness 실패: {summary[:60]}")

    # ★ 스프린트 진행 상황 공유 기록 (다음 에이전트가 read_context로 읽음)
    try:
        shared_kb_path = HERMES_HOME / "bin" / "nova_shared_kb.py"
        import importlib.util as _ilu
        spec = _ilu.spec_from_file_location("nova_shared_kb", shared_kb_path)
        mod  = _ilu.module_from_spec(spec)
        spec.loader.exec_module(mod)
        mod.write_progress(agent, "DONE" if ok else "FAILED", summary[:200], ok)
    except Exception:
        pass

    # 오케스트레이터가 읽는 결과 JSON
    result_json = json.dumps({
        "agent": agent, "harness": harness,
        "task_id": task_id, "board": board,
        "ok": ok, "duration": duration, "summary": summary[:200],
        "pid": os.getpid(),
    }, ensure_ascii=False)
    print(f"__AGENT_RESULT__{result_json}__END_RESULT__", flush=True)
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
