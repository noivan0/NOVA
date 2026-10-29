#!/usr/bin/env python3
"""
nova_marathon_status.py — 마라톤/NOVA 상태 수집 -> 변화 시에만 status/nova-marathon.md 제자리 갱신 (no_agent cron용)
(구 nova-marathon-monitor 크론은 LLM 에이전트가 30분마다 새 KB 문서를 생성: 20/20이 '전회와 동일', 연 4,500개 증식)
수집은 실측만(추측 없음). 어떤 소스가 실패해도 그 항목만 'N/A'로 기록하고 계속 진행한다.
"""
import json, os, sqlite3, subprocess, sys, time
from pathlib import Path
NOVA = Path(os.environ.get('NOVA_HOME', os.path.expanduser('~/.nova')))
HERMES = Path(os.environ.get('HERMES_HOME', os.path.expanduser('~/.hermes')))
M = {}
L = []

def mtime(p):
    try: return time.strftime('%Y-%m-%d %H:%M', time.localtime(Path(p).stat().st_mtime))
    except Exception: return 'N/A'

# 1) 마라톤 상태
try:
    s = json.load(open(NOVA / 'logs/marathon_state.json'))
    M['marathon_round'] = s.get('round'); M['marathon_results'] = len(s.get('results', []))
    M['marathon_state_mtime'] = mtime(NOVA / 'logs/marathon_state.json')
    L.append(f"- 마라톤: round={M['marathon_round']}/100, results={M['marathon_results']}, state 파일 갱신 {M['marathon_state_mtime']}")
except Exception as e:
    M['marathon_round'] = 'N/A'; L.append(f'- 마라톤: 수집 실패 ({type(e).__name__})')

# 2) brain_health 최신 + 실제 takes
try:
    db = sqlite3.connect(f'file:{NOVA}/brain.db?mode=ro', uri=True, timeout=20)
    r = db.execute('SELECT score_overall,score_coverage,score_depth,score_evolution,takes_total,measured_at FROM brain_health ORDER BY measured_at DESC LIMIT 1').fetchone()
    M.update(health=r[0], coverage=r[1], depth=r[2], evolution=r[3], takes_snapshot=r[4], health_measured_at=str(r[5])[:16])
    M['takes_actual'] = db.execute('select count(*) from takes').fetchone()[0]
    M['pages'] = db.execute("select count(*) from pages where status='active' and tier in('curated','generated')").fetchone()[0]
    L.append(f"- brain_health: health={r[0]} cov={r[1]} depth={r[2]} evo={r[3]}, takes 스냅샷={r[4]} / 실제={M['takes_actual']}, 측정 {M['health_measured_at']}, 활성 페이지={M['pages']}")
    db.close()
except Exception as e:
    L.append(f'- brain_health: 수집 실패 ({type(e).__name__})')

# 3) kanban
try:
    kb = sqlite3.connect(f'file:{HERMES}/kanban/boards/nova-loop/kanban.db?mode=ro', uri=True, timeout=10)
    M['kanban'] = dict(kb.execute('SELECT status,COUNT(*) FROM tasks GROUP BY status').fetchall())
    L.append(f"- kanban(nova-loop): {M['kanban']}")
    kb.close()
except Exception as e:
    M['kanban'] = 'N/A'; L.append(f'- kanban: 수집 실패 ({type(e).__name__})')

# 4) 프로세스 생존
alive = {}
for name, pidf in (('marathon', 'logs/roop_marathon.pid'), ('brain_watcher', 'logs/brain_watcher.pid'), ('kb_watcher', 'logs/kb_watcher.pid')):
    p = NOVA / pidf
    try:
        os.kill(int(p.read_text().strip()), 0); alive[name] = 'ALIVE'
    except Exception:
        alive[name] = 'DEAD' if p.exists() else 'NO_PID'
M['alive'] = alive
L.append('- 프로세스: ' + ', '.join(f'{k}={v}' for k, v in alive.items()))

# 5) 자율 루프/자가감사 신선도
for nm, f in (('autonomous_loop', NOVA / 'logs/autonomous_loop.log'), ('kb_watcher', NOVA / 'logs/kb_watcher.log')):
    try: M[nm + '_age_h'] = round((time.time() - f.stat().st_mtime) / 3600, 1) if (time.time() - f.stat().st_mtime) > 7200 else 'fresh'
    except Exception: M[nm + '_age_h'] = 'N/A'
L.append(f"- 로그 신선도: autonomous_loop={M['autonomous_loop_age_h']}, kb_watcher={M['kb_watcher_age_h']}")

body = '\n'.join(L)
r = subprocess.run([sys.executable, str(HERMES / 'bin/kb_upsert_report.py'), '--series', 'nova-marathon', '--title', 'NOVA 마라톤·시스템 상태 (제자리 갱신)'],
                   input=json.dumps({'본문': body, '지표': M}, ensure_ascii=False), capture_output=True, text=True, timeout=120)
print((r.stdout.strip().splitlines() or ['?'])[0], '|', body.splitlines()[0] if body else '')
sys.exit(0 if r.returncode == 0 else 1)
