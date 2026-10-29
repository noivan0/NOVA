"""kb_core(단일 인덱서) 위치를 찾는 유일한 곳. kernel/orchestrator 등 repo 패키지가 pages 에 쓸 때 이것만 쓴다.

탐색 순서: $HERMES_HOME/bin (라이브) -> repo 의 agents/bin (배포 사본). 없으면 폴백 없이 ImportError —
조용히 구 방식(직접 INSERT)으로 돌아가면 경로가 다시 갈라지기 때문이다.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path


def load_kb_core():
    hermes = Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes").expanduser()
    for cand in (hermes / "bin", Path(__file__).resolve().parents[1] / "agents" / "bin"):
        if (cand / "kb_core.py").exists():
            if str(cand) not in sys.path:
                sys.path.insert(0, str(cand))
            import kb_core  # noqa: WPS433
            return kb_core
    raise ImportError("kb_core.py 를 찾을 수 없음 ($HERMES_HOME/bin, nova/agents/bin)")
