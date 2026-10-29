"""kb_pipeline.py — KB MD -> brain.db 동기화 (2026-10-19 개편: kb_core 단일 인덱서의 얇은 래퍼)

이전: pages 행만 compiled_truth[:2000] 로 upsert 하고 청크는 만들지 않았음 (kb_index 는 [:3000], nova_brain 은 [:8000] — 서로 덮어씀)
이후: 모든 경로가 kb_core.index_file() 한 함수를 호출 -> 파일 전문 기반 청킹, 변경 청크만 갱신, 멱등.
kb_core 를 import 못 하면(배포 누락) 이전 동작으로 폴백하지 않고 명시적으로 실패한다(조용한 열화 금지).
"""
import os
import sys
from pathlib import Path

NOVA_HOME = Path(os.environ.get("NOVA_HOME", str(Path.home() / ".nova"))).expanduser()
HERMES_HOME = Path(os.environ.get("HERMES_HOME", str(Path.home() / ".hermes"))).expanduser()
KB = HERMES_HOME / "kb"
SKIP_NAMES = {"log.md", "TEMPLATE.md", "index.md", "INDEX.md", "memory_pending.md"}
SKIP_DIRS = {"archive", "__pycache__", "nova_workspace"}

for cand in (HERMES_HOME / "bin", Path(__file__).resolve().parents[1] / "agents" / "bin"):
    if (cand / "kb_core.py").exists():
        sys.path.insert(0, str(cand))
        break
import kb_core  # noqa: E402  (없으면 ImportError 로 명시 실패)


def _rel(p: Path) -> str:
    try:
        return str(p.resolve().relative_to(KB.resolve()))
    except ValueError:
        return str(p)


def run(changed_path: str | None = None) -> None:
    if changed_path:
        p = Path(changed_path)
        if p.suffix == ".md" and p.exists() and p.name not in SKIP_NAMES and not (set(p.parts) & SKIP_DIRS):
            r = kb_core.index_file(_rel(p))
            print(f"indexed: {p.name} [{r['status']}] +{r.get('chunks_added',0)}/-{r.get('chunks_removed',0)}")
        else:
            print(f"skip: {changed_path}")
        return
    cnt = ch = 0
    for md in sorted(KB.rglob("*.md")):
        if md.name in SKIP_NAMES or (set(md.relative_to(KB).parts) & SKIP_DIRS):
            continue
        r = kb_core.index_file(_rel(md))
        cnt += 1
        ch += r.get("chunks_added", 0)
    print(f"full KB scan: {cnt} files, +{ch} chunks")


if __name__ == "__main__":
    run(sys.argv[1] if len(sys.argv) > 1 else None)
