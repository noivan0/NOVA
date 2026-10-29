#!/usr/bin/env python3
"""
kb_upsert_report.py — 반복 보고서를 '변화가 있을 때만, 한 페이지에 제자리 갱신'으로 기록한다 (2026-10-19)

문제: nova-marathon-monitor 가 30분마다 새 KB 문서를 만들어 하루 12개/연 4,500개가 쌓이고, 20/20이 "전회와 동일"이었음.
해결: 계열(series)마다 정본 1페이지 status/<series>.md 를 유지.
  - 지표를 정규화(시각/경과시간 등 휘발값 제거)해 해시 -> 이전과 같으면 아무것도 쓰지 않는다(파일 mtime도 불변)
  - 다르면 '## 현재 상태' 를 덮어쓰고 '## 변경 이력' 맨 위에 한 줄만 추가(최근 N건 유지)
  - 쓰기 후 kb_core.index_file 로 즉시 재색인(변경 청크만)

사용
  echo '{"본문":"...", "지표":{"health":88.5,"takes":13651}}' | kb_upsert_report.py --series nova-marathon --title "NOVA 마라톤 상태"
  kb_upsert_report.py --series X --title T --body-file f.md --metrics-json '{"a":1}'
종료코드 0, stdout 첫 줄: UNCHANGED | UPDATED | CREATED
"""
import argparse, hashlib, json, re, sys, os
from datetime import datetime, timezone, timedelta
from pathlib import Path

KST = timezone(timedelta(hours=9))
KB = Path(os.environ.get('NOVA_KB_ROOT', os.path.expanduser('~/.hermes/kb')))
HIST_KEEP = 30
VOLATILE = re.compile(r'(\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(:\d{2})?|\d+\s*(시간|분|일)\s*(경과|전)|ELAPSED\s*\S+|elapsed[=: ]\S+|\d{2}:\d{2}:\d{2})', re.I)


def norm_metrics(m: dict) -> str:
    """지표 dict 정규화: 키 정렬, 부동소수 소수1자리, 값 문자열의 휘발 토큰 제거."""
    def nv(v):
        if isinstance(v, float): return round(v, 1)
        if isinstance(v, str): return VOLATILE.sub('', v).strip()
        return v
    return json.dumps({k: nv(v) for k, v in sorted(m.items())}, ensure_ascii=False, sort_keys=True)


def diff_summary(old: dict, new: dict) -> str:
    ch = []
    for k in sorted(set(old) | set(new)):
        a, b = old.get(k), new.get(k)
        if a != b:
            ch.append(f'{k}: {a}→{b}')
    return ', '.join(ch) if ch else '(본문만 변경)'


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--series', required=True)
    ap.add_argument('--title', required=True)
    ap.add_argument('--body-file')
    ap.add_argument('--metrics-json')
    ap.add_argument('--tags', default='status,monitoring')
    ap.add_argument('--no-index', action='store_true')
    a = ap.parse_args()

    if a.body_file:
        body, metrics = Path(a.body_file).read_text(), json.loads(a.metrics_json or '{}')
    else:
        raw = sys.stdin.read().strip()
        try:
            d = json.loads(raw); body, metrics = d.get('본문', d.get('body', '')), d.get('지표', d.get('metrics', {}))
        except Exception:
            body, metrics = raw, json.loads(a.metrics_json or '{}')
    if not re.fullmatch(r'[A-Za-z0-9가-힣_\-]+', a.series):
        print('ERROR invalid series'); sys.exit(2)

    rel = f'status/{a.series}.md'
    fp = KB / rel
    fp.parent.mkdir(parents=True, exist_ok=True)
    nm = norm_metrics(metrics)
    key = hashlib.sha256(nm.encode()).hexdigest()[:16]
    now = datetime.now(KST)

    old_key, old_metrics, hist, created = None, {}, [], now.strftime('%Y-%m-%d')
    if fp.exists():
        t = fp.read_text()
        m = re.search(r'(?m)^state_hash:\s*(\S+)', t); old_key = m.group(1) if m else None
        m = re.search(r'(?m)^created:\s*(\S+)', t); created = m.group(1) if m else created
        m = re.search(r'<!--metrics:(.*?)-->', t, re.S)
        if m:
            try: old_metrics = json.loads(m.group(1))
            except Exception: pass
        hist = re.findall(r'(?m)^- \d{4}-\d{2}-\d{2} \d{2}:\d{2} .*$', t.split('## 변경 이력', 1)[1]) if '## 변경 이력' in t else []

    if old_key == key:
        # 변화 없음: 파일을 건드리지 않는다(mtime·watcher 이벤트·임베딩 모두 0)
        print('UNCHANGED'); return

    verb = 'CREATED' if not fp.exists() else 'UPDATED'
    line = f"- {now.strftime('%Y-%m-%d %H:%M')} {'최초 기록' if verb == 'CREATED' else diff_summary(old_metrics, json.loads(nm))}"
    hist = ([line] + hist)[:HIST_KEEP]
    text = (f"---\ntitle: {a.title}\ncreated: {created}\nupdated: {now.strftime('%Y-%m-%d')}\ntype: status\n"
            f"tags: [{a.tags}]\nconfidence: high\nstate_hash: {key}\nseries: {a.series}\n---\n\n"
            f"# {a.title}\n\n> 제자리 갱신 페이지. 상태가 바뀔 때만 수정됩니다 (`kb_upsert_report.py`). 마지막 변화: {now.strftime('%Y-%m-%d %H:%M KST')}\n"
            f"> 관련: [[index_hub]] · [[SCHEMA]]\n\n## 현재 상태\n\n{body.strip()}\n\n"
            f"<!--metrics:{nm}-->\n\n## 변경 이력\n\n" + '\n'.join(hist) + '\n')
    tmp = fp.with_suffix('.md.tmp'); tmp.write_text(text); tmp.replace(fp)      # 원자적 교체
    print(verb)
    if not a.no_index:
        sys.path.insert(0, str(Path(__file__).parent))
        import kb_core
        r = kb_core.index_file(rel)
        print('index:', json.dumps(r, ensure_ascii=False))


if __name__ == '__main__':
    main()
