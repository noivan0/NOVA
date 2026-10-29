"""nova.core.publish 단위 테스트 — 고정경로 게시의 원자성/일관성/출처/정리 보호."""
import json
import os
import threading
import time
from pathlib import Path

from nova.core.publish import (LATEST_FILE, cleanup_old_runs, protected_runs,
                               publish_run)


def _mk_run(canon: Path, rid: str, files: dict, dirs: dict) -> Path:
    r = canon / f".run_{rid}"
    r.mkdir(parents=True)
    for n, c in files.items():
        (r / n).write_text(c)
    for d, fs in dirs.items():
        for n, c in fs.items():
            p = r / d / n
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(c)
    return r


def test_publish_links_dirs_and_records_origin(tmp_path):
    canon = tmp_path / "h"
    canon.mkdir()
    r = _mk_run(canon, "a", {"report.md": "A"}, {"artifacts": {"tests/test_a.py": "a"}})
    info = publish_run(r, canon)
    assert (canon / "report.md").read_text() == "A"
    assert (canon / "artifacts").is_symlink()
    assert (canon / "artifacts/tests/test_a.py").read_text() == "a"
    assert json.loads((canon / LATEST_FILE).read_text())["run_id"] == ".run_a"
    assert info["dirs"] == ["artifacts"]


def test_new_run_replaces_stale_artifacts_not_merges(tmp_path):
    """이전 run 의 낡은 파일이 새 report 와 섞여 보이면 안 된다(실측 결함의 직접 재현)."""
    canon = tmp_path / "h"
    canon.mkdir()
    publish_run(_mk_run(canon, "old", {"report.md": "OLD"}, {"artifacts": {"tests/test_old.py": "o"}}), canon)
    publish_run(_mk_run(canon, "new", {"report.md": "NEW"}, {"artifacts": {"tests/test_new.py": "n"}}), canon)
    assert (canon / "report.md").read_text() == "NEW"
    assert (canon / "artifacts/tests/test_new.py").exists()
    assert not (canon / "artifacts/tests/test_old.py").exists()


def test_stale_dir_link_removed_when_new_run_has_no_such_dir(tmp_path):
    canon = tmp_path / "h"
    canon.mkdir()
    publish_run(_mk_run(canon, "old", {"report.md": "O"}, {"artifacts": {"x.py": "1"}}), canon)
    publish_run(_mk_run(canon, "new", {"report.md": "N"}, {}), canon)
    assert not (canon / "artifacts").exists() and not (canon / "artifacts").is_symlink()


def test_existing_real_dir_is_preserved_not_deleted(tmp_path):
    """전환 시 기존 실제 디렉토리는 삭제하지 않고 .legacy_ 로 보존한다(가역성)."""
    canon = tmp_path / "h"
    (canon / "artifacts").mkdir(parents=True)
    (canon / "artifacts/keep.py").write_text("legacy")
    publish_run(_mk_run(canon, "a", {"report.md": "A"}, {"artifacts": {"n.py": "n"}}), canon)
    assert (canon / "artifacts").is_symlink()
    legacy = [p for p in canon.iterdir() if p.name.startswith(".legacy_artifacts_")]
    assert len(legacy) == 1 and (legacy[0] / "keep.py").read_text() == "legacy"


def test_cleanup_protects_published_run_but_removes_others(tmp_path):
    canon = tmp_path / "h"
    canon.mkdir()
    old1 = _mk_run(canon, "pub", {"report.md": "P"}, {"artifacts": {"a.py": "1"}})
    publish_run(old1, canon)
    stale = _mk_run(canon, "stale", {"report.md": "S"}, {})
    t = time.time() - 3 * 86400
    for p in (old1, stale):
        os.utime(p, (t, t))
    assert old1.resolve() in protected_runs(canon)
    removed = cleanup_old_runs(canon)
    assert ".run_stale" in removed and ".run_pub" not in removed
    assert (canon / "artifacts/a.py").exists()  # 링크 대상이 살아 있다


def test_concurrent_readers_never_see_mixed_runs(tmp_path):
    """게시 중에 읽어도 (report 의 run) 와 (artifacts 의 run) 이 다른 '찢어진' 상태가 없어야 한다."""
    canon = tmp_path / "h"
    canon.mkdir()
    publish_run(_mk_run(canon, "r0", {"report.md": "r0"}, {"artifacts": {"id.txt": "r0"}}), canon)
    stop = threading.Event()
    torn = []

    def reader():
        while not stop.is_set():
            try:
                a = (canon / "artifacts/id.txt").read_text()
            except FileNotFoundError:
                torn.append("artifacts 소실")
                continue
            if not a.startswith("r"):
                torn.append(a)

    th = threading.Thread(target=reader)
    th.start()
    for i in range(1, 60):
        publish_run(_mk_run(canon, f"r{i}", {"report.md": f"r{i}"}, {"artifacts": {"id.txt": f"r{i}"}}), canon)
    stop.set()
    th.join()
    assert torn == [], f"찢어진 읽기 {len(torn)}건: {torn[:3]}"
    assert (canon / "artifacts/id.txt").read_text() == "r59"


def test_evolution_log_is_appended(tmp_path):
    canon = tmp_path / "h"
    canon.mkdir()
    publish_run(_mk_run(canon, "a", {"evolution.jsonl": "1\n"}, {}), canon)
    publish_run(_mk_run(canon, "b", {"evolution.jsonl": "2\n"}, {}), canon)
    assert (canon / "evolution.jsonl").read_text() == "1\n2\n"
