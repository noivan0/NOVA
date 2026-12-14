"""takes_link 동시성 회귀 테스트.

배경: 계산(청크 BM25)과 쓰기를 한 연결의 열린 읽기 트랜잭션 안에서 섞으면, 마지막 UPDATE 가 읽기->쓰기 승격 중
다른 쓰기 연결과 부딪쳐 'database is locked' 로 끝나 계산한 연결 전부를 잃었다(9~12월 6회).
"""
import importlib.util
import sqlite3
import threading
import time
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[2] / "nova" / "agents" / "bin" / "nova_takes_link.py"


def _load(tmp_path, monkeypatch):
    monkeypatch.setenv("NOVA_HOME", str(tmp_path))
    spec = importlib.util.spec_from_file_location("nova_takes_link_t", SRC)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _seed(db_path):
    c = sqlite3.connect(db_path)
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("CREATE TABLE takes (id TEXT PRIMARY KEY, claim TEXT, kind TEXT, holder TEXT, page_id TEXT, source TEXT)")
    c.execute("CREATE TABLE page_chunks (page_id TEXT, content TEXT)")
    c.execute("CREATE TABLE other (x INTEGER)")
    c.execute("INSERT INTO page_chunks VALUES ('pg1', 'alpha beta gamma delta epsilon 알파 베타 감마 델타')")
    c.execute("INSERT INTO page_chunks VALUES ('pg2', 'zeta eta theta iota kappa 제타 에타 세타')")
    for i in range(5):
        c.execute("INSERT INTO takes VALUES (?, 'alpha beta gamma delta 알파 베타', 'insight', 'h', NULL, NULL)", (f"t{i}",))
    c.commit()
    c.close()


def _open(db_path):
    db = sqlite3.connect(db_path, timeout=10, isolation_level=None)
    db.execute("PRAGMA busy_timeout=200")   # 시험을 빠르게: 기다림은 재시도 루프가 맡는다
    return db


def test_links_when_database_is_free(tmp_path, monkeypatch):
    mod = _load(tmp_path, monkeypatch)
    p = str(tmp_path / "b.db")
    _seed(p)
    db = _open(p)
    assert mod.link_orphan_takes(db) == 5
    assert db.execute("SELECT count(*) FROM takes WHERE page_id='pg1' AND source='takes_link'").fetchone()[0] == 5


def test_survives_a_concurrent_writer_holding_the_lock(tmp_path, monkeypatch):
    """다른 연결이 잠시 쓰기 잠금을 쥐고 있어도 연결 결과를 잃지 않고 끝낸다."""
    mod = _load(tmp_path, monkeypatch)
    p = str(tmp_path / "b.db")
    _seed(p)

    def writer():
        w = sqlite3.connect(p, timeout=10, isolation_level=None)
        w.execute("BEGIN IMMEDIATE")
        w.execute("INSERT INTO other VALUES (1)")
        time.sleep(1.0)             # 재시도 한도(6회 x 대기)보다 짧게 쥔다
        w.execute("COMMIT")
        w.close()

    t = threading.Thread(target=writer)
    t.start()
    time.sleep(0.15)                # writer 가 잠금을 잡은 뒤에 시작
    db = _open(p)
    n = mod._apply_matches(db, [("pg1", f"t{i}") for i in range(5)], retries=60, wait=0.05)
    t.join()
    assert n == 5
    assert db.execute("SELECT count(*) FROM takes WHERE page_id IS NULL").fetchone()[0] == 0


def test_gives_up_quietly_when_lock_never_clears(tmp_path, monkeypatch):
    mod = _load(tmp_path, monkeypatch)
    p = str(tmp_path / "b.db")
    _seed(p)
    w = sqlite3.connect(p, timeout=10, isolation_level=None)
    w.execute("BEGIN IMMEDIATE")
    try:
        db = _open(p)
        assert mod._apply_matches(db, [("pg1", "t0")], retries=3, wait=0.01) == 0   # 예외 없이 0
    finally:
        w.execute("ROLLBACK")
        w.close()
    assert sqlite3.connect(p).execute("SELECT count(*) FROM takes WHERE page_id IS NULL").fetchone()[0] == 5


def test_does_not_overwrite_a_take_linked_meanwhile(tmp_path, monkeypatch):
    mod = _load(tmp_path, monkeypatch)
    p = str(tmp_path / "b.db")
    _seed(p)
    c = sqlite3.connect(p)
    c.execute("UPDATE takes SET page_id='other_pg' WHERE id='t0'")
    c.commit()
    c.close()
    db = _open(p)
    assert mod._apply_matches(db, [("pg1", "t0"), ("pg1", "t1")]) == 1
    assert db.execute("SELECT page_id FROM takes WHERE id='t0'").fetchone()[0] == "other_pg"
