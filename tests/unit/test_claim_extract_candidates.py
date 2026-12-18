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
