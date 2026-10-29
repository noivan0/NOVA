#!/usr/bin/env python3
"""db_metrics — SQLite 락/DB 오류를 '삼키지 않고 센다' (개선안 1단계: 가시화).

원칙
- 동작을 바꾸지 않는다. 호출은 항상 fail-open(어떤 오류도 호출자에게 전파하지 않음).
- 락이 걸린 DB 안에는 기록할 수 없으므로 JSONL 파일에 O_APPEND 로 쓴다(한 줄 < 4KB -> 원자적).
- 락일 때만 '지금 그 DB 를 열고 있는 다른 프로세스'를 /proc 에서 스냅샷한다 -> 누가 락을 쥐고 있었는지(고아 프로세스 여부 포함) 사후 판정 가능.

사용
    from db_metrics import record
    except Exception as e:
        record('모듈:위치', e)            # brain.db 기본
        record('x', e, db='state.db')

보고
    python3 db_metrics.py --report [--days 7]
"""
import os, sys, json, time, sqlite3

LOG = os.path.join(os.environ.get('NOVA_HOME', os.path.expanduser('~/.nova')), 'logs', 'db_lock_events.jsonl')
MAX_BYTES = 8 * 1024 * 1024
_ME = os.path.basename(sys.argv[0]) if sys.argv and sys.argv[0] else 'python'


def _is_lock(exc) -> bool:
    m = str(exc).lower()
    return isinstance(exc, sqlite3.OperationalError) and ('locked' in m or 'busy' in m)


_REAPER_CACHE = {}
_DAEMON_HINTS = ('autonomous_loop.py', 'nova.watcher.brain', 'hermes gateway', 'hermes_cli', 'supervisord', 'nova_agent_worker.py --daemon',
                'brain_watcher', 'uvicorn', 'gunicorn', 'fastapi', 'server.py', 'app.py')


def _is_reaper(ppid: int) -> bool:
    """부모가 '프로세스 입양자'인가: PID 1, 또는 systemd --user 같은 subreaper. (WSL/systemd 환경에서는 고아가 PID 1 이 아니라
    systemd --user 에 입양되므로 ppid==1 만 보면 고아를 놓친다)"""
    if ppid <= 1:
        return True
    if ppid in _REAPER_CACHE:
        return _REAPER_CACHE[ppid]
    r = False
    try:
        cmd = open('/proc/%d/cmdline' % ppid).read().replace('\0', ' ')
        r = ('systemd' in cmd and ('--user' in cmd or '--system' in cmd)) or cmd.startswith('/sbin/init') or cmd.startswith('/init')
    except Exception:
        pass
    _REAPER_CACHE[ppid] = r
    return r


def _db_path(db: str) -> str:
    """'brain.db'/'state.db' 같은 이름 -> 이 프로세스가 실제로 쓰는 전체 경로. (파일명만으로 매칭하면 다른 NOVA_HOME 의 같은 이름 DB 가 섞임)"""
    if os.sep in db:
        return os.path.realpath(db)
    if db == 'state.db':
        return os.path.realpath(os.path.join(os.environ.get('HERMES_HOME', os.path.expanduser('~/.hermes')), 'state.db'))
    return os.path.realpath(os.path.join(os.environ.get('NOVA_HOME', os.path.expanduser('~/.nova')), db))


def _holders(db: str, limit: int = 6):
    """db 파일(전체 경로 일치, -wal/-shm 포함)을 열고 있는 '다른' 프로세스. 같은 uid 의 프로세스만 읽힌다."""
    target = _db_path(db)
    names = {target, target + '-wal', target + '-shm'}
    me = os.getpid()
    try:
        up = float(open('/proc/uptime').read().split()[0]); hz = os.sysconf('SC_CLK_TCK')
    except Exception:
        up, hz = 0.0, 100
    out = []
    for pid in os.listdir('/proc'):
        if not pid.isdigit() or int(pid) == me:
            continue
        try:
            fds = os.listdir('/proc/%s/fd' % pid)
        except Exception:
            continue
        hit = None
        for fd in fds:
            try:
                t = os.readlink('/proc/%s/fd/%s' % (pid, fd))
            except Exception:
                continue
            if t in names:
                hit = os.path.basename(t); break
        if not hit:
            continue
        try:
            st = open('/proc/%s/stat' % pid).read().rsplit(')', 1)[1].split()
            ppid = int(st[1]); age = int(up - int(st[19]) / hz)
            cmd = open('/proc/%s/cmdline' % pid).read().replace('\0', ' ').strip()[:110]
            ppcmd = ''
            try:
                ppcmd = open('/proc/%d/cmdline' % ppid).read().replace('\0', ' ').strip()[:50]
            except Exception:
                pass
            out.append({'pid': int(pid), 'ppid': ppid, 'age_s': age, 'orphan': _is_reaper(ppid), 'daemon': any(h in cmd for h in _DAEMON_HINTS), 'cmd': cmd, 'parent': ppcmd, 'via': hit})
        except Exception:
            continue
    out.sort(key=lambda x: -x['age_s'])
    return out[:limit]


def record(site: str, exc, db: str = 'brain.db', **extra) -> bool:
    """락/DB 오류만 기록한다(그 외 예외는 무시). 기록했으면 True. 절대 예외를 던지지 않는다."""
    try:
        if not isinstance(exc, sqlite3.Error):
            return False
        lock = _is_lock(exc)
        ev = {'ts': time.strftime('%Y-%m-%dT%H:%M:%S%z'), 'epoch': round(time.time(), 1), 'pid': os.getpid(), 'proc': _ME,
              'site': site, 'db': db, 'kind': 'lock' if lock else 'db_error', 'err': str(exc)[:160]}
        if extra:
            ev.update({k: (v if isinstance(v, (int, float, bool)) or v is None else str(v)[:120]) for k, v in extra.items()})
        if lock:
            ev['holders'] = _holders(db)
        line = (json.dumps(ev, ensure_ascii=False) + '\n').encode('utf-8')
        if len(line) > 3900:                       # PIPE_BUF 이내 유지(원자적 append)
            ev['holders'] = ev.get('holders', [])[:2]
            line = (json.dumps(ev, ensure_ascii=False) + '\n').encode('utf-8')[:3900]
        os.makedirs(os.path.dirname(LOG), exist_ok=True)
        try:
            if os.path.getsize(LOG) > MAX_BYTES:
                os.replace(LOG, LOG + '.1')
        except OSError:
            pass
        fd = os.open(LOG, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
        try:
            os.write(fd, line)
        finally:
            os.close(fd)
        return True
    except Exception:
        return False


def report(days: int = 7):
    import collections
    cut = time.time() - days * 86400
    rows = []
    for p in (LOG + '.1', LOG):
        if os.path.exists(p):
            for l in open(p, encoding='utf-8', errors='ignore'):
                try:
                    r = json.loads(l)
                    if r.get('epoch', 0) >= cut:
                        rows.append(r)
                except Exception:
                    pass
    if not rows:
        print('최근 %d일 기록 없음 (%s)' % (days, LOG)); return
    skips = [r for r in rows if r['kind'] == 'dream_skip']
    rows = [r for r in rows if r['kind'] != 'dream_skip']   # 직렬화 건너뜀은 DB 오류가 아니므로 분리 집계
    locks = [r for r in rows if r['kind'] == 'lock']
    print('기간 %d일 | 전체 %d건 | 락 %d건 | 기타 DB 오류 %d건 | dream 직렬화로 건너뛴 중복 실행 %d건' % (days, len(rows), len(locks), len(rows) - len(locks), len(skips)))
    print('\n[일자별 락]')
    d = collections.Counter(r['ts'][:10] for r in locks)
    for k in sorted(d): print('  %s  %3d' % (k, d[k]))
    print('\n[사이트별 락]')
    for k, v in collections.Counter(r['site'] for r in locks).most_common(12): print('  %3d  %s' % (v, k))
    print('\n[프로세스별 락(피해자)]')
    for k, v in collections.Counter(r['proc'] for r in locks).most_common(8): print('  %3d  %s' % (v, k))
    hold = collections.Counter(); orph = 0; with_h = 0
    for r in locks:
        hs = r.get('holders') or []
        if hs: with_h += 1
        if any(h.get('orphan') and not h.get('daemon') and h.get('age_s', 0) > 300 for h in hs): orph += 1
        for h in hs: hold[(h['cmd'][:70], h['orphan'])] += 1
    print('\n[락 순간 DB 를 열고 있던 프로세스(가해 후보)]  스냅샷 있는 락 %d건' % with_h)
    for (c, o), v in hold.most_common(10): print('  %3d  %s%s' % (v, '[고아] ' if o else '', c))
    print('\n[가설 판정] 5분 이상 된 고아(부모=init/systemd, 상주 데몬 제외) 프로세스가 DB 를 열고 있던 락: %d / %d건' % (orph, len(locks)))
    print('  ※ 한계: "열고 있음" 은 "락을 쥐고 있음" 의 필요조건일 뿐입니다. 상주 데몬은 항상 열려 있으므로 고아+비데몬+장기 조합만 가설 증거로 봅니다.')
    other = [r for r in rows if r['kind'] != 'lock']
    if other:
        print('\n[기타 DB 오류]')
        for k, v in collections.Counter((r['site'], r['err'][:60]) for r in other).most_common(6): print('  %3d  %s | %s' % (v, k[0], k[1]))


if __name__ == '__main__':
    if '--report' in sys.argv:
        dd = 7
        if '--days' in sys.argv:
            dd = int(sys.argv[sys.argv.index('--days') + 1])
        report(dd)
    else:
        print(__doc__)
