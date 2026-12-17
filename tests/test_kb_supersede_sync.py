"""frontmatter superseded_by <-> DB pages.status 동기화(단방향) 회귀 테스트.

배경: KB 문서를 supersede 해도 DB status 가 active 로 남아 검색이 폐기본을 활성 결과로 돌려주고,
모순 탐지기가 옛/새 쌍을 모순으로 열어 두었다. 반대로 '되살리기' 분기를 두면 파일 삭제·마이그레이션 사유로
superseded 인 행(파일은 실재)이 재색인 때 일괄 active 로 부활한다(실측 585건) — 단방향이어야 한다.
"""
import importlib.util
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "nova" / "agents" / "bin" / "kb_core.py"


def _load():
    sys.path.insert(0, str(SRC.parent))
    spec = importlib.util.spec_from_file_location("kb_core_under_test", SRC)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["kb_core_under_test"] = mod
    spec.loader.exec_module(mod)
    return mod


class _Doc:
    def __init__(self, meta):
        self.meta = meta


def _con():
    c = sqlite3.connect(":memory:")
    c.execute("CREATE TABLE pages (path TEXT PRIMARY KEY, status TEXT)")
    return c


def test_superseded_by_marks_page_superseded():
    k = _load()
    c = _con()
    c.execute("INSERT INTO pages VALUES ('a.md','active')")
    k._sync_supersede_status(c, "a.md", _Doc({"superseded_by": "projects/new"}))
    assert c.execute("SELECT status FROM pages").fetchone()[0] == "superseded"


def test_empty_or_null_value_does_not_mark():
    k = _load()
    for v in ("", "none", "null", "~", "-"):
        c = _con()
        c.execute("INSERT INTO pages VALUES ('a.md','active')")
        k._sync_supersede_status(c, "a.md", _Doc({"superseded_by": v}))
        assert c.execute("SELECT status FROM pages").fetchone()[0] == "active", v


def test_never_revives_pages_superseded_for_other_reasons():
    """파일이 실재하지만 reconcile/마이그레이션 사유로 superseded 인 행을 재색인이 되살리면 안 된다."""
    k = _load()
    c = _con()
    c.execute("INSERT INTO pages VALUES ('a.md','superseded')")
    k._sync_supersede_status(c, "a.md", _Doc({}))
    assert c.execute("SELECT status FROM pages").fetchone()[0] == "superseded"


def test_other_pages_untouched():
    k = _load()
    c = _con()
    c.executemany("INSERT INTO pages VALUES (?,?)", [("a.md", "active"), ("b.md", "active")])
    k._sync_supersede_status(c, "a.md", _Doc({"superseded_by": "x"}))
    assert dict(c.execute("SELECT path,status FROM pages")) == {"a.md": "superseded", "b.md": "active"}
