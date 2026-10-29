#!/usr/bin/env python3
"""
nova_kb_harvest.py — harness workspace report.md → KB projects/nova-harness-log.md 자동 기록
brain_watcher harness 실행 후 호출. nova_kb_full_sync.sh 에서도 실행.

흐름:
  ~/.nova/workspace/{harness}/report.md  →  brain.db pages 인덱싱
  최신 20개 harness report 요약  →  KB/projects/nova-harness-log.md 갱신
"""
import sqlite3, os, hashlib
from pathlib import Path
from datetime import datetime, timezone

NOVA_HOME   = Path(os.environ.get("NOVA_HOME",   str(Path.home()/".nova")))
HERMES_HOME = Path(os.environ.get("HERMES_HOME", str(Path.home()/".hermes")))
BRAIN_DB    = NOVA_HOME / "brain.db"
KB          = HERMES_HOME / "kb"
WORKSPACE   = NOVA_HOME / "workspace"
LOG_KEY     = "projects/nova-harness-log.md"

HARNESS_NAMES = [
    "research", "investigate", "code_implement", "code_review",
    "document_gen", "document_release", "learn", "retro",
    "go_nogo", "kpi_evaluate", "system_audit",
]

now = datetime.now(timezone.utc)
now_str = now.strftime("%Y-%m-%d %H:%M UTC")

# 1. workspace report.md → brain.db 인덱싱  (2026-10-19: pages 직접 INSERT 제거 -> kb_core.write_page 단일 경로, 전문 청킹)
import sys as _sys
_sys.path.insert(0, str(HERMES_HOME / "bin"))
import kb_core
indexed = 0
for h in HARNESS_NAMES:
    report = WORKSPACE / h / "report.md"
    if not report.exists():
        continue
    try:
        content = report.read_text(errors="ignore")
        # 경로 단일화: 오케스트레이터/에이전트워커와 같은 'workspace/<하니스>/report.md' (구 'nova_workspace/' 접두 제거)
        r = kb_core.write_page(f"workspace/{h}/report.md", content, agent="harness", page_type="harness",
                               title=f"harness:{h} report", embed=False)
        if r.get("status") in ("created", "updated"):
            indexed += 1
    except Exception as e:
        print(f"  [{h}] ERROR: {e}")

print(f"[harvest] {indexed}개 harness report 갱신 → brain.db")

# 2. KB/projects/nova-harness-log.md 갱신
lines = [
    f"# NOVA Harness 실행 로그\n",
    f"최종갱신: {now_str}\n",
    "---\n",
    "## 최신 harness workspace 보고서\n",
]

for h in HARNESS_NAMES:
    report = WORKSPACE / h / "report.md"
    if not report.exists():
        continue
    mtime = datetime.fromtimestamp(report.stat().st_mtime, tz=timezone.utc)
    mtime_str = mtime.strftime("%Y-%m-%d %H:%M UTC")
    size = report.stat().st_size
    # 요약: 첫 5줄
    try:
        preview = "\n".join(report.read_text(errors="ignore").split("\n")[:5])
        preview = preview.replace("#", "").strip()[:200]
    except Exception:
        preview = "(읽기 실패)"
    lines.append(f"\n### {h}\n")
    lines.append(f"- 최종실행: {mtime_str} | 크기: {size:,}B\n")
    lines.append(f"- 내용 요약: {preview}\n")

lines.append("\n---\n")
lines.append(f"- [[projects/toollist-face-check]] — 누우+세타III 공구매핑 점검\n")
lines.append(f"- [[projects/ct_monitor_server]] — CT 모니터링 서버\n")

out_path = KB / LOG_KEY
out_path.parent.mkdir(parents=True, exist_ok=True)
out_path.write_text("".join(lines), encoding="utf-8")
print(f"[harvest] {LOG_KEY} 갱신 완료")

# 3. log.md append
log_path = KB / "log.md"
with open(str(log_path), "a", encoding="utf-8") as f:
    f.write(f"\n## [{now_str}] harvest | harness workspace → KB 동기화 ({indexed}개 갱신)")

print("[harvest] 완료")
