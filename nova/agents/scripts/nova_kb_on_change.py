#!/usr/bin/env python3
"""
nova_kb_on_change.py — KB 파일 변경 감지 즉시 동기화 트리거
사용법:
  python3 nova_kb_on_change.py          # 변경 감지 후 즉시 sync
  python3 nova_kb_on_change.py --force  # 무조건 즉시 sync

Hermes가 KB에 기록할 때 자동 호출 or 수동 호출.
brain.db 인덱싱 즉시 반영 → 다음 kb_unified_search부터 반영됨.
"""
import subprocess, sys, os, time, hashlib
from pathlib import Path

# brain.db를 건드리는 하위 스크립트는 반드시 안전 venv(SQLite 3.53 + sqlite_vec)로 실행한다.
# bare python3(관리형 venv)로 돌리면 sqlite_vec 가 없어 `no such module: vec0` 이 나고,
# 시스템 python(3.45.1)은 WAL-reset 버그 범위라 손상 위험이 있다. (nova-system-operations 스킬 규칙)
_SAFE_PY = str(Path.home() / ".nova" / "safe_venv" / "bin" / "python3")
if os.path.exists(_SAFE_PY) and os.path.realpath(sys.executable) != os.path.realpath(_SAFE_PY) and not os.environ.get("NOVA_KB_REEXEC"):
    os.environ["NOVA_KB_REEXEC"] = "1"
    os.execv(_SAFE_PY, [_SAFE_PY, os.path.abspath(__file__), *sys.argv[1:]])

NOVA_HOME   = os.environ.get("NOVA_HOME",   str(Path.home() / ".nova"))
HERMES_HOME = os.environ.get("HERMES_HOME", str(Path.home() / ".hermes"))
KB_PATH     = Path(HERMES_HOME) / "kb"
STAMP_FILE  = Path(NOVA_HOME) / "logs" / "kb_last_sync.stamp"

def _load_dotenv():
    """~/.hermes/.env 의 값을 (이미 있는 환경변수를 덮어쓰지 않고) 현재 프로세스 환경에 채운다. 값은 출력하지 않는다."""
    f = Path(os.environ.get("HERMES_HOME", str(Path.home() / ".hermes"))) / ".env"
    try:
        for line in f.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k, v = k.strip(), v.strip().strip("\"'")
            if k and v and k not in os.environ:
                os.environ[k] = v
    except OSError:
        pass

_load_dotenv()
ENV = {**os.environ,
       "NOVA_HOME":        NOVA_HOME,
       "HERMES_HOME":      HERMES_HOME,
       "NOVA_LLM_PROVIDER":os.environ.get("NOVA_LLM_PROVIDER", "anthropic"),
       "NOVA_LLM_BASE_URL":os.environ.get("NOVA_LLM_BASE_URL", ""),
       "NOVA_LLM_MODEL":   os.environ.get("NOVA_LLM_MODEL", "claude-sonnet-4-5")}

def kb_fingerprint():
    """KB 디렉토리의 파일 mtime 합산으로 변경 감지"""
    h = hashlib.md5()
    for f in sorted(KB_PATH.rglob("*.md")):
        h.update(str(f.stat().st_mtime).encode())
    return h.hexdigest()

def run_sync():
    steps = [
        ("kb_harvest",     [sys.executable, f"{HERMES_HOME}/bin/nova_kb_harvest.py"]),
        ("kb_pipeline",    [sys.executable, f"{NOVA_HOME}/engines/kb_pipeline.py"]),
        ("takes_link",     [sys.executable, f"{NOVA_HOME}/engines/takes_link.py"]),
        ("sync_to_hermes", [sys.executable, f"{NOVA_HOME}/sync_to_hermes.py"]),
    ]
    results = []
    for name, cmd in steps:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=90, env=ENV)
        status = "OK" if r.returncode == 0 else f"FAIL rc={r.returncode}"
        out = (r.stdout + r.stderr).strip()
        results.append(f"[{name}] {status} — {out[:100]}")
        print(results[-1])
    return results

def main():
    force = "--force" in sys.argv

    current_fp = kb_fingerprint()

    if not force:
        prev_fp = STAMP_FILE.read_text().strip() if STAMP_FILE.exists() else ""
        if current_fp == prev_fp:
            print("[nova_kb_on_change] KB 변경 없음 — sync 스킵")
            return

    print(f"[nova_kb_on_change] KB 변경 감지 — 즉시 sync 시작 ({time.strftime('%H:%M:%S')})")
    run_sync()

    STAMP_FILE.parent.mkdir(parents=True, exist_ok=True)
    STAMP_FILE.write_text(current_fp)

    # kb_graph_sync: wikilinks → knowledge_graph_edges 자동 파싱
    try:
        import subprocess as _sub
        _gs = subprocess.run(
            [sys.executable, str(Path(HERMES_HOME) / 'bin' / 'kb_graph_sync.py')],
            capture_output=True, text=True, timeout=60,
            env={**os.environ, 'HERMES_HOME': HERMES_HOME, 'NOVA_HOME': NOVA_HOME}
        )
        if _gs.returncode == 0:
            print(_gs.stdout.strip())
        else:
            print(f'[kb_graph_sync] WARN: {_gs.stderr[:100]}')
    except Exception as _e:
        print(f'[kb_graph_sync] skip: {_e}')

    # failure_to_test: CHAIN_FAIL 이벤트 → 영구 테스트 자동 전환
    try:
        _ft = subprocess.run(
            [sys.executable, str(Path(HERMES_HOME) / 'bin' / 'nova_failure_to_test.py')],
            capture_output=True, text=True, timeout=30,
            env={**os.environ, 'HERMES_HOME': HERMES_HOME, 'NOVA_HOME': NOVA_HOME}
        )
        if _ft.returncode == 0:
            print(_ft.stdout.strip())
        else:
            print(f'[failure_to_test] WARN: {_ft.stderr[:100]}')
    except Exception as _fe:
        print(f'[failure_to_test] skip: {_fe}')

    # kb_index_auto_update: 신규 KB 페이지 index.md 자동 등록 (Graph Engineering Step6)
    try:
        _iu = subprocess.run(
            [sys.executable, str(Path(HERMES_HOME) / 'bin' / 'kb_index_auto_update.py')],
            capture_output=True, text=True, timeout=30,
            env={**os.environ, 'HERMES_HOME': HERMES_HOME, 'NOVA_HOME': NOVA_HOME}
        )
        if _iu.returncode == 0:
            print(_iu.stdout.strip())
        else:
            print(f'[kb_index_auto_update] WARN: {_iu.stderr[:100]}')
    except Exception as _ie:
        print(f'[kb_index_auto_update] skip: {_ie}')

    # kb_core: 단일 인덱서 후속 정리 (2026-10-19). kb_pipeline/kb_index 가 이미 파일 전문 청킹을 하므로 옛 chunk_backfill(절단본 기반)은 호출하지 않는다.
    #  - 벡터 누락 청크만 보충(멱등, 변경 없으면 0건) -> 정합성 점검(--apply: 해시 불일치 재색인, 파일 사라진 페이지 superseded)
    try:
        _bf = subprocess.run(
            [sys.executable, '-c',
             "import sys; sys.path.insert(0, %r); import kb_core; r = kb_core.embed_missing(limit=60); print('[kb_core] embed_missing', r)" % str(Path(HERMES_HOME) / 'bin')],
            capture_output=True, text=True, timeout=120,
            env={**os.environ, 'HERMES_HOME': HERMES_HOME, 'NOVA_HOME': NOVA_HOME}
        )
        print((_bf.stdout.strip().splitlines() or ['[kb_core] no output'])[-1] if _bf.returncode == 0 else f'[kb_core] WARN: {_bf.stderr[-120:]}')
        _rc = subprocess.run(
            [sys.executable, str(Path(HERMES_HOME) / 'bin' / 'nova_kb_reconcile.py'), '--apply'],
            capture_output=True, text=True, timeout=120,
            env={**os.environ, 'HERMES_HOME': HERMES_HOME, 'NOVA_HOME': NOVA_HOME}
        )
        print('[kb_reconcile]', (_rc.stdout.strip().splitlines() or ['no output'])[-1][:160] if _rc.returncode in (0, 1) else f'WARN: {_rc.stderr[-120:]}')
    except Exception as _be:
        print(f'[kb_core] skip: {_be}')

    # kb_schema: 어휘 위반 점검(읽기 전용, 경고만 — 흐름을 막지 않는다. 2026-10-19)
    try:
        _ks = subprocess.run([sys.executable, str(Path(HERMES_HOME) / 'scripts' / 'kb_schema.py'), '--check'],
                             capture_output=True, text=True, timeout=60, env={**os.environ, 'HERMES_HOME': HERMES_HOME})
        _fails = [l.strip() for l in _ks.stdout.splitlines() if l.strip().startswith('FAIL')]
        print('[kb_schema] OK' if _ks.returncode == 0 else '[kb_schema] WARN ' + ' | '.join(_fails)[:150])
    except Exception as _se:
        print(f'[kb_schema] skip: {_se}')

    # nova_kb_hub: brain.db 기반 탐색 허브(kb/index_hub.md) 갱신 (2026-10-19, 변경 없으면 파일 미갱신)
    try:
        _hb = subprocess.run(
            [sys.executable, str(Path(HERMES_HOME) / 'bin' / 'nova_kb_hub.py')],
            capture_output=True, text=True, timeout=30,
            env={**os.environ, 'HERMES_HOME': HERMES_HOME, 'NOVA_HOME': NOVA_HOME}
        )
        print(_hb.stdout.strip() if _hb.returncode == 0 else f'[nova_kb_hub] WARN: {_hb.stderr[-120:]}')
    except Exception as _he:
        print(f'[nova_kb_hub] skip: {_he}')

    # nova_state_manager: brain.db → state.md compound memory 동기화
    try:
        _sm = subprocess.run(
            [sys.executable, str(Path(HERMES_HOME) / 'bin' / 'nova_state_manager.py'), 'sync'],
            capture_output=True, text=True, timeout=30,
            env={**os.environ, 'HERMES_HOME': HERMES_HOME, 'NOVA_HOME': NOVA_HOME}
        )
        if _sm.returncode == 0:
            print(_sm.stdout.strip())
    except Exception as _se:
        print(f'[state_manager] skip: {_se}')

    print(f"[nova_kb_on_change] 완료 ({time.strftime('%H:%M:%S')})")

if __name__ == "__main__":
    main()
