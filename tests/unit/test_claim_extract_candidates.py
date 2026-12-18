"""nova_kb_claim_extract 후보 선정 회귀 테스트.

보호하는 불변식
 1. 사람이 쓴 지식(curated)·자동합성(generated) 페이지가 하니스 산출물(ephemeral)보다 먼저 claim 추출 대상이 된다.
    (정렬이 updated_at 뿐이면 자주 갱신되는 하니스 보고서가 한 번에 20건 한도를 계속 차지해 curated 가 굶는다)
 2. superseded 페이지는 대상이 아니다.
 3. 시간 예산을 넘으면 남은 후보를 처리하지 않고 끝난다(호출자 brain_watcher 가 60초에 프로세스를 끊는다).
"""
import importlib.util
import sqlite3
import sys
import types
from pathlib import Path

MOD_PATH = Path(__file__).resolve().parents[2] / "nova" / "agents" / "bin" / "nova_kb_claim_extract.py"

DDL = """
CREATE TABLE pages (id TEXT PRIMARY KEY, path TEXT, title TEXT, page_type TEXT, compiled_truth TEXT,
                    tier TEXT, status TEXT, updated_at TEXT);
CREATE TABLE takes (id TEXT PRIMARY KEY, page_id TEXT, kind TEXT, holder TEXT, claim TEXT, weight REAL,
                    source TEXT, superseded_by TEXT, created_at TEXT, updated_at TEXT);
"""
LONG = "본문 " * 60   # > 100자


def _load(tmp_db, call_llm):
    fake = types.ModuleType("nova_llm")
    fake.call_llm = call_llm
    sys.modules["nova_llm"] = fake
    sys.modules.pop("nova_db", None)          # 운영 환경의 nova_db 가 있어도 쓰지 않는다(tmp DB 직결)
    spec = importlib.util.spec_from_file_location("nova_kb_claim_extract_t", MOD_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.DB = str(tmp_db)
    return mod


def _seed(tmp_path, rows):
    db = tmp_path / "brain.db"
    c = sqlite3.connect(db)
    c.executescript(DDL)
    for pid, path, tier, status, upd in rows:
        c.execute("INSERT INTO pages VALUES (?,?,?,?,?,?,?,?)", (pid, path, pid, "general", LONG, tier, status, upd))
    c.commit(); c.close()
    return db


def _claimed(db):
    c = sqlite3.connect(db)
    out = [r[0] for r in c.execute("SELECT page_id FROM takes WHERE source='claim_extract' ORDER BY created_at, rowid")]
    c.close()
    return out


def test_curated_before_fresher_ephemeral(tmp_path):
    rows = [(f"e{i}", f"workspace/qa/.run_{i}/report.md", "ephemeral", "active", f"2026-12-18T10:0{i}:00") for i in range(5)]
    rows += [("c1", "fixes/old-fix.md", "curated", "active", "2026-11-01T00:00:00"),
             ("g1", "wiki/old-wiki.md", "generated", "active", "2026-10-01T00:00:00")]
    db = _seed(tmp_path, rows)
    mod = _load(db, lambda *a, **k: '{"claim": "테스트 claim 입니다 길이를 충분히 늘립니다"}')
    mod.MAX_LLM_PER_RUN = 2
    mod.run()
    got = _claimed(db)
    assert set(got) == {"c1", "g1"}, got       # 더 최신인 ephemeral 5건이 있어도 curated/generated 가 먼저


def test_superseded_pages_are_skipped(tmp_path):
    rows = [("c1", "fixes/dead.md", "curated", "superseded", "2026-12-18T00:00:00"),
            ("c2", "fixes/alive.md", "curated", "active", "2026-01-01T00:00:00")]
    db = _seed(tmp_path, rows)
    mod = _load(db, lambda *a, **k: '{"claim": "테스트 claim 입니다 길이를 충분히 늘립니다"}')
    mod.run()
    assert _claimed(db) == ["c2"]


def test_time_budget_stops_early(tmp_path):
    rows = [(f"c{i}", f"fixes/f{i}.md", "curated", "active", f"2026-12-0{i + 1}T00:00:00") for i in range(5)]
    db = _seed(tmp_path, rows)
    mod = _load(db, lambda *a, **k: '{"claim": "테스트 claim 입니다 길이를 충분히 늘립니다"}')
    mod.TIME_BUDGET_S = -1                      # 시작하자마자 예산 초과
    mod.run()
    assert _claimed(db) == []                   # 아무것도 쓰지 않고 정상 종료


def _take(db, tid, page_id, claim):
    c = sqlite3.connect(db)
    c.execute("INSERT INTO takes VALUES (?,?,?,?,?,?,?,?,?,?)",
              (tid, page_id, "fact", "nova-evaluator", claim, 0.74, "claim_extract", None, "2026-08-01", "2026-08-01"))
    c.commit(); c.close()


def test_shell_claim_page_is_reextracted_and_old_one_superseded(tmp_path):
    """과거 LLM 실패로 '껍데기' claim 만 가진 curated 페이지는 재추출 대상이고, 성공하면 껍데기는 삭제가 아니라 supersede 된다."""
    db = _seed(tmp_path, [("c1", "fixes/a.md", "curated", "active", "2026-11-01T00:00:00")])
    _take(db, "old1", "c1", "KB 문서: 제목 (system)")
    mod = _load(db, lambda *a, **k: '{"claim": "진짜 지식 claim 입니다 길이를 충분히 늘립니다"}')
    mod.run()
    c = sqlite3.connect(db)
    rows = {r[0]: r[1] for r in c.execute("SELECT id, superseded_by FROM takes WHERE page_id='c1'")}
    assert len(rows) == 2 and rows["old1"] is not None, rows               # 삭제 없이 supersede
    new_id = [k for k in rows if k != "old1"][0]
    assert rows[new_id] is None and rows["old1"] == new_id


def test_shell_claim_page_not_duplicated_when_llm_fails(tmp_path):
    """재추출이 실패하면 기존 take 를 그대로 두고 껍데기를 또 만들지 않는다(무한 증식 방지)."""
    db = _seed(tmp_path, [("c1", "fixes/a.md", "curated", "active", "2026-11-01T00:00:00")])
    _take(db, "old1", "c1", "KB 문서: 제목 (system)")
    mod = _load(db, lambda *a, **k: "응답 형식 오류")
    mod.run()
    c = sqlite3.connect(db)
    assert c.execute("SELECT count(*) FROM takes WHERE page_id='c1'").fetchone()[0] == 1
    assert c.execute("SELECT superseded_by FROM takes WHERE id='old1'").fetchone()[0] is None


def test_new_pages_before_shell_reextraction(tmp_path):
    """takes 가 아예 없는 페이지가 재추출 대상보다 먼저 처리된다(신규 우선)."""
    db = _seed(tmp_path, [("c_shell", "fixes/shell.md", "curated", "active", "2026-12-18T00:00:00"),
                          ("c_new", "fixes/new.md", "curated", "active", "2026-01-01T00:00:00")])
    _take(db, "old1", "c_shell", "KB 문서: 제목 (system)")
    mod = _load(db, lambda *a, **k: '{"claim": "진짜 지식 claim 입니다 길이를 충분히 늘립니다"}')
    mod.MAX_LLM_PER_RUN = 1
    mod.run()
    assert _claimed(db)[-1:] == ["c_new"], _claimed(db)


def test_shell_curated_before_new_ephemeral(tmp_path):
    """껍데기 claim 만 있는 curated 가 takes 없는 ephemeral 보다 먼저다(tier 가 1순위)."""
    db = _seed(tmp_path, [("c_shell", "fixes/shell.md", "curated", "active", "2026-01-01T00:00:00"),
                          ("e_new", "workspace/qa/.run_1/report.md", "ephemeral", "active", "2026-12-18T00:00:00")])
    _take(db, "old1", "c_shell", "KB 문서: 제목 (system)")
    mod = _load(db, lambda *a, **k: '{"claim": "진짜 지식 claim 입니다 길이를 충분히 늘립니다"}')
    mod.MAX_LLM_PER_RUN = 1
    mod.run()
    got = _claimed(db)                     # 시드한 껍데기 1건 + 이번 실행 1건 = c_shell 2건, e_new 는 한도(1)에 밀려 0건
    assert got.count("c_shell") == 2 and "e_new" not in got, got


def test_curated_outside_path_whitelist_is_candidate(tmp_path):
    """concepts/ analysis/ raw/ 처럼 경로 화이트리스트 밖이어도 curated 면 대상이다(과거엔 영구 제외)."""
    db = _seed(tmp_path, [("c1", "concepts/x.md", "curated", "active", "2026-11-01T00:00:00"),
                          ("e1", "somewhere/else.md", "ephemeral", "active", "2026-11-01T00:00:00")])
    mod = _load(db, lambda *a, **k: '{"claim": "진짜 지식 claim 입니다 길이를 충분히 늘립니다"}')
    mod.run()
    assert _claimed(db) == ["c1"], _claimed(db)     # ephemeral 은 경로가 목록 밖이라 여전히 제외
