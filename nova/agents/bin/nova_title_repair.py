#!/usr/bin/env python3
"""pages.title 오염('---', 빈 값, '#') 복구 — kb_core.repair_titles 위임 (2026-10-19 경로 통일: pages 직접 UPDATE 제거).
멱등. 사용: python nova_title_repair.py [--dry-run]"""
import json, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
import kb_core

if __name__ == '__main__':
    print(json.dumps(kb_core.repair_titles(dry_run='--dry-run' in sys.argv), ensure_ascii=False))
