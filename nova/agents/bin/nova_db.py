#!/usr/bin/env python3
"""nova_db — SQLite 연결/재시도의 단일 진입점 (락 근본 개선 2단계).

왜 필요한가 (실측): 쓰기 연결 239곳 중 90곳이 대기시간(timeout/busy_timeout) 전무, 198곳이 busy_timeout PRAGMA 없음.
호출자마다 5s/10s/60s 가 제각각이라 같은 DB 에서 '누가 먼저 포기하는가' 가 우연으로 정해졌다.

제공
    connect(path, *, role='write', timeout=None, vec=False, row=False)
        role='write'  : busy_timeout 30s  (배치/크론/엔진 — 기다려도 되는 작업)
        role='fast'   : busy_timeout  3s  (UI/폴링/훅 — 오래 막히면 안 되는 작업)
        role='read'   : mode=ro, busy_timeout 5s  (읽기 전용 URI)
    retry(fn, site='', attempts=4)
        fn() 을 실행. 'database is locked/busy' 면 지터 백오프 후 재시도, 매 실패를 db_metrics 에 기록.
        락이 아닌 오류는 즉시 전파(숨기지 않음). 마지막 시도도 실패하면 원래 예외를 그대로 던진다(=삼키지 않음).

보증
- 기본 격리/자동커밋 동작은 sqlite3 기본값 그대로(호출자 코드의 트랜잭션 의미를 바꾸지 않는다).
- journal_mode=WAL 은 'DB 가 WAL 이 아닐 때만' 설정(이미 WAL 이면 쓰기 락 요구 없음).
- db_metrics 가 없어도 동작(계측 실패는 무시).
"""
import os, random, sqlite3, sys, time

_ROLE_MS = {'write': 30000, 'fast': 3000, 'read': 5000}

try:
    sys.path.insert(0, os.path.expanduser('~/.hermes/bin'))
    from db_metrics import record as _record
except Exception:                                    # 계측 모듈이 없어도 동작
    def _record(*a, **k):
        return False


def _db_name(path) -> str:
    b = os.path.basename(str(path))
    return b if b else 'brain.db'


def connect(path, *, role: str = 'write', timeout=None, vec: bool = False, row: bool = False) -> sqlite3.Connection:
    ms = int((timeout * 1000) if timeout is not None else _ROLE_MS.get(role, 30000))
    p = str(path)
    if role == 'read':
        c = sqlite3.connect('file:%s?mode=ro' % p, uri=True, timeout=ms / 1000)
    else:
        c = sqlite3.connect(p, timeout=ms / 1000)
    c.execute('PRAGMA busy_timeout=%d' % ms)
    if role != 'read':
        try:                                         # 이미 WAL 이면 아무것도 쓰지 않는다
            if str(c.execute('PRAGMA journal_mode').fetchone()[0]).lower() != 'wal':
                c.execute('PRAGMA journal_mode=WAL')
        except sqlite3.Error:
            pass
    if row:
        c.row_factory = sqlite3.Row
    if vec:
        try:
            import sqlite_vec
            c.enable_load_extension(True); sqlite_vec.load(c); c.enable_load_extension(False)
        except Exception:
            pass
    return c


def _is_lock(e) -> bool:
    m = str(e).lower()
    return isinstance(e, sqlite3.OperationalError) and ('locked' in m or 'busy' in m)


def retry(fn, site: str = '', attempts: int = 4, db: str = 'brain.db', base: float = 0.4):
    """락이면 재시도. 마지막까지 실패하면 원래 예외를 전파한다(조용히 삼키지 않음)."""
    last = None
    for i in range(attempts):
        try:
            return fn()
        except sqlite3.OperationalError as e:
            if not _is_lock(e):
                raise
            last = e
            _record((site or 'retry') + (':try%d' % (i + 1)), e, db=db)
            if i < attempts - 1:
                time.sleep(base * (2 ** i) * (0.5 + random.random()))   # 0.2~0.6s, 0.4~1.2s, 0.8~2.4s
    raise last
