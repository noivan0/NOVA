"""
nova/core/publish.py
--------------------
격리 실행(.run_<id>) 결과를 고정경로(workspace/<harness>)로 "게시"한다.

배경(2026-10-22 실측): 기존 미러링은 run 폴더의 *파일*만 복사하고 하위 디렉토리(artifacts/)는
복사하지 않았다. 그래서 고정경로를 읽는 소비자(QA 등)는 report.md/extracted_files.json 은 최신 run 의 것,
artifacts/ 는 몇 스프린트 전 낡은 사본을 보게 됐다 -> QA 가 이번 스프린트 코드와 무관한 테스트를 돌렸다.
고정경로가 "버전도 원자성도 출처도 없는 가변 공유 폴더"인 것이 근본 원인이다.

설계:
  1. run 폴더는 완료 후 불변으로 취급한다(수정하지 않는다).
  2. 하위 디렉토리는 복사하지 않고 최신 run 을 가리키는 심볼릭 링크로 게시한다. 링크 교체는
     임시 링크 -> os.replace (rename) 로 원자적이다. 읽는 쪽은 항상 한 run 의 일관된 전체를 본다.
  3. 새 run 에 없는 디렉토리의 기존 링크는 제거한다(낡은 산출물이 새 report 와 섞여 보이지 않게).
  4. latest_run.json 을 마지막에 원자적으로 기록한다(어느 run 이 게시됐는지의 커밋 표식).
  5. 링크 대상 run 은 오래된 run 정리에서 보호한다.
호출자는 harness 별 mirror lock 을 잡은 상태여야 한다.
"""

from __future__ import annotations

import json
import os
import shutil
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List

APPEND_FILES = {"evolution.jsonl", "evolution.md"}
_SKIP_DIRS = {"__pycache__"}
LATEST_FILE = "latest_run.json"


def _is_run_dir(p: Path) -> bool:
    return p.name.startswith(".run_")


def publish_run(run_dir: Path, canonical: Path) -> Dict[str, object]:
    """run_dir 의 결과를 canonical 로 게시하고 게시 내역을 반환한다."""
    run_dir = Path(run_dir)
    canonical = Path(canonical)
    run_real = run_dir.resolve()
    files: List[str] = []
    dirs: List[str] = []

    # 1) 파일: 기존 동작 유지(호환). evolution 로그만 append.
    for item in run_dir.iterdir():
        if item.is_symlink() or not item.is_file():
            continue
        dest = canonical / item.name
        if item.name in APPEND_FILES:
            with open(item, "r") as sf, open(dest, "a") as df:
                df.write(sf.read())
            continue
        shutil.copy2(str(item), str(dest))
        files.append(item.name)

    # 2) 하위 디렉토리: 심볼릭 링크로 원자적 게시
    for item in run_dir.iterdir():
        if not item.is_dir() or item.is_symlink():
            continue
        if item.name.startswith(".") or item.name in _SKIP_DIRS:
            continue
        name = item.name
        dest = canonical / name
        tmp = canonical / f".{name}.lnk.{os.getpid()}"
        try:
            if tmp.is_symlink() or tmp.exists():
                tmp.unlink()
            os.symlink(str(run_real / name), str(tmp))
            if dest.exists() and not dest.is_symlink() and dest.is_dir():
                # 최초 전환: 기존 실제 디렉토리는 삭제하지 않고 보존용으로 옮긴다.
                legacy = canonical / f".legacy_{name}_{int(time.time())}"
                os.rename(str(dest), str(legacy))
            os.replace(str(tmp), str(dest))  # 링크 -> 링크/없음: 원자적
            dirs.append(name)
        finally:
            if tmp.is_symlink():
                try:
                    tmp.unlink()
                except OSError:
                    pass

    # 3) 새 run 에 없는 디렉토리를 가리키는 낡은 링크 제거
    for p in canonical.iterdir():
        if not p.is_symlink() or p.name.startswith("."):
            continue
        try:
            target = Path(os.readlink(p))
        except OSError:
            continue
        if any(part.startswith(".run_") for part in target.parts) and p.name not in dirs:
            p.unlink()

    # 4) 커밋 표식(마지막, 원자적)
    info = {
        "run_id": run_dir.name,
        "run_path": str(run_real),
        "published_at": datetime.now(timezone.utc).isoformat(),
        "dirs": dirs,
        "files": files,
    }
    tmpj = canonical / f".{LATEST_FILE}.{os.getpid()}"
    tmpj.write_text(json.dumps(info, ensure_ascii=False, indent=2))
    os.replace(str(tmpj), str(canonical / LATEST_FILE))
    return info


def protected_runs(canonical: Path) -> set:
    """게시 링크/latest_run.json 이 가리키는 run 폴더(정리 대상에서 제외할 것)."""
    canonical = Path(canonical)
    keep = set()
    try:
        for p in canonical.iterdir():
            if p.is_symlink():
                for anc in Path(os.readlink(p)).parents:
                    if anc.name.startswith(".run_"):
                        keep.add(anc.resolve())
                        break
    except OSError:
        pass
    try:
        info = json.loads((canonical / LATEST_FILE).read_text())
        keep.add(Path(info["run_path"]).resolve())
    except (OSError, ValueError, KeyError):
        pass
    return keep


def cleanup_old_runs(canonical: Path, max_age_s: float = 86400.0, legacy_age_s: float = 7 * 86400.0) -> List[str]:
    """오래된 .run_* 를 정리한다. 게시 중인 run 과 최근 것은 유지한다."""
    canonical = Path(canonical)
    now = time.time()
    keep = protected_runs(canonical)
    removed: List[str] = []
    for d in canonical.glob(".run_*"):
        if d.is_dir() and d.resolve() not in keep and d.stat().st_mtime < now - max_age_s:
            shutil.rmtree(d, ignore_errors=True)
            removed.append(d.name)
    for d in canonical.glob(".legacy_*"):
        if d.is_dir() and not d.is_symlink() and d.stat().st_mtime < now - legacy_age_s:
            shutil.rmtree(d, ignore_errors=True)
            removed.append(d.name)
    return removed
