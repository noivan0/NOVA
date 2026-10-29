#!/usr/bin/env python3
"""kb_index.py — (2026-10-19 개편) kb_core 단일 인덱서의 얇은 래퍼.
이전: 인자 없이 호출되면 KB 전체(2,000+ 파일)를 매번 compiled_truth[:3000] 로 재작성 -> 쓰기 락 경합 + kb_pipeline 결과 덮어쓰기.
이후: 변경 없는 파일은 content_hash 비교만으로 즉시 unchanged (DB 쓰기 0).
"""
import os
import sys
from pathlib import Path

HERMES_HOME = Path(os.environ.get('HERMES_HOME', str(Path.home() / '.hermes')))
NOVA_HOME = Path(os.environ.get('NOVA_HOME', str(Path.home() / '.nova')))
KB_ROOT = HERMES_HOME / 'kb'
BRAIN_DB = NOVA_HOME / 'brain.db'
SKIP_FILES = {'log.md', 'index.md', 'INDEX.md', 'SCHEMA.md', '_registry.md', 'TEMPLATE.md', 'memory_pending.md'}
SKIP_DIRS = {'archive', 'weekly', '__pycache__', 'nova_workspace'}

for cand in (HERMES_HOME / 'bin', Path(__file__).resolve().parents[1] / 'agents' / 'bin'):
    if (cand / 'kb_core.py').exists():
        sys.path.insert(0, str(cand))
        break
import kb_core  # noqa: E402


def run(changed_path=None):
    if not BRAIN_DB.exists():
        return 0
    targets = [Path(changed_path)] if changed_path else sorted(KB_ROOT.rglob('*.md'))
    n = changed = 0
    for md in targets:
        if md.name in SKIP_FILES or (set(md.parts) & SKIP_DIRS) or not md.exists():
            continue
        try:
            rel = str(md.resolve().relative_to(KB_ROOT.resolve())).replace(chr(92), '/')
        except ValueError:
            rel = str(md)
        if md.stat().st_size < 10:
            continue
        r = kb_core.index_file(rel, embed=bool(changed_path))   # 전체 스캔 경로에서는 임베딩 호출 금지(변경 파일 단건 경로만)
        n += 1
        changed += r['status'] in ('created', 'updated')
    print('[kb_index]', n, 'pages checked,', changed, 'changed')
    return n


if __name__ == '__main__':
    run(sys.argv[1] if len(sys.argv) > 1 else None)
