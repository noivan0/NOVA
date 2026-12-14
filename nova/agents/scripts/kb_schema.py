#!/usr/bin/env python3
"""kb_schema.py - KB 어휘 단일 출처(kb/schema.yaml) 로더 / 점검기 / SCHEMA.md 생성기.

  python3 kb_schema.py --check            frontmatter 를 schema.yaml 과 대조 (읽기 전용, 위반 있으면 rc=1)
  python3 kb_schema.py --render           kb/SCHEMA.md 를 schema.yaml 로부터 재생성 (사람이 쓴 고정 문단 유지)
  python3 kb_schema.py --suggest-aliases  태그 이형(밑줄/하이픈/대소문자) 묶음을 재산출해 출력
  python3 kb_schema.py --types            허용 type 목록(신규 작성용) 출력

라이브러리: from kb_schema import load, valid_types, canonical_type  (nova/kb/manager.py 가 사용)
원칙: 자동 변경 없음. --render 만 SCHEMA.md 를 쓴다(백업 .bak 1개 유지).
"""
import os, re, sys, collections
from pathlib import Path

KB = Path(os.environ.get('NOVA_KB_ROOT', str(Path.home() / '.hermes' / 'kb')))
YAML = KB / 'schema.yaml'
_cache = {}


def load(path=None):
    p = Path(path or YAML)
    key = (str(p), p.stat().st_mtime)
    if key in _cache:
        return _cache[key]
    import yaml
    d = yaml.safe_load(p.read_text(encoding='utf-8'))
    _cache.clear(); _cache[key] = d
    return d


def valid_types(d=None, include_legacy=True, include_deprecated=False):
    d = d or load()
    out = set()
    for k, v in d['types'].items():
        if v['state'] == 'deprecated' and not include_deprecated: continue
        if v['state'] == 'legacy' and not include_legacy: continue
        out.add(k)
    return out


def canonical_type(t, d=None):
    d = d or load()
    return d.get('type_aliases', {}).get(t, t)


def _fm(path):
    t = Path(path).read_text(encoding='utf-8', errors='ignore')[:3000]
    m = re.match(r'\s*---\s*\n(.*?)\n---', t, re.S)
    if not m: return None
    fm = {}
    for line in m.group(1).splitlines():
        mm = re.match(r'^([A-Za-z_][\w-]*):\s*(.*)$', line)
        if mm: fm[mm.group(1)] = mm.group(2).strip().strip('"').strip("'")
    return fm


def _tags(raw):
    m = re.match(r'^\[(.*)\]$', (raw or '').strip())
    return [x.strip().strip('"\'') for x in m.group(1).split(',') if x.strip()] if m else []


def _files(d):
    skip_dirs = {'raw', 'archive', '__pycache__', 'weekly', 'nova_workspace'}
    skip_names = {'log.md', 'index.md', 'SCHEMA.md', '_registry.md', 'TEMPLATE.md', 'index_hub.md', 'nova_wiki_index.md'}
    for dp, dn, fn in os.walk(KB):
        dn[:] = [x for x in dn if x not in skip_dirs]
        for f in fn:
            if f.endswith('.md') and f not in skip_names:
                yield Path(dp) / f


def _tiers():
    """brain.db 의 path->tier (읽기 전용). 트리거 규칙을 코드에 복제하지 않기 위해 DB 를 단일 출처로 쓴다."""
    import sqlite3
    db = os.environ.get('NOVA_BRAIN_DB', str(Path.home() / '.nova' / 'brain.db'))
    try:
        c = sqlite3.connect('file:%s?mode=ro' % db, uri=True, timeout=20)
        return {p: t for p, t in c.execute('select path, tier from pages')}
    except Exception as e:
        print('WARN: brain.db tier 조회 실패(%s) -> 필수 필드 점검을 curated 로 간주해 전체 적용' % str(e)[:60])
        return {}


def check(verbose=True):
    d = load()
    tiers = _tiers()
    types = valid_types(d, include_deprecated=True)
    dep = {k for k, v in d['types'].items() if v['state'] == 'deprecated'}
    leg = {k for k, v in d['types'].items() if v['state'] == 'legacy'}
    dirs = set(d['dirs'])
    exempt = tuple(d.get('legacy_exempt_prefixes', []))
    req = d['required_fields']
    life = set(d['lifecycle']); conf = set(d['confidence'])
    tagpat = re.compile(d['tag_pattern']); alias = d['tag_aliases']
    v = collections.defaultdict(list); counts = collections.Counter()
    for f in _files(d):
        rel = f.relative_to(KB).as_posix()
        top = rel.split('/')[0] if '/' in rel else None
        counts['files'] += 1
        if top and top not in dirs:
            v['dir_unregistered'].append(rel); continue
        fm = _fm(f)
        tier = tiers.get(rel, 'curated')          # DB 에 없으면(신규 미색인) curated 로 엄격 적용
        legacy = rel.startswith(exempt) or tier != 'curated' or rel in d.get('exempt_files', [])
        if fm is None:
            (v['exempt_no_frontmatter'] if legacy else v['no_frontmatter']).append(rel); continue
        miss = [k for k in req if k not in fm]
        if miss:
            (v['exempt_missing_required'] if legacy else v['missing_required']).append('%s (%s)' % (rel, ','.join(miss)))
        t = fm.get('type')
        if t:
            ct = canonical_type(t, d)
            if t != ct: v['type_alias_used'].append('%s: %s -> %s' % (rel, t, ct))
            elif ct not in types: v['type_unknown'].append('%s: %s' % (rel, t))
            elif ct in dep: v['type_deprecated'].append('%s: %s' % (rel, t))
            elif top and top in d['dirs'] and d['dirs'][top]['types'] and ct not in d['dirs'][top]['types']:
                v['type_dir_mismatch(참고)'].append('%s: %s (허용 %s)' % (rel, ct, d['dirs'][top]['types']))
        s = fm.get('status')
        if s and not any(s.startswith(x) for x in life):
            v['status_unknown'].append('%s: %s' % (rel, s[:40]))
        elif s and (len(s) > 14 or '#' in s):
            v['status_dirty'].append('%s: %s' % (rel, s[:40]))
        c = fm.get('confidence')
        if c and c not in conf: v['confidence_unknown'].append('%s: %s' % (rel, c))
        for _k in ('last_verified', 'verify_by'):
            _x = fm.get(_k)
            if _x and not re.fullmatch(r'\d{4}-\d{2}-\d{2}', str(_x).strip()): v['verified_date_bad'].append('%s: %s=%s' % (rel, _k, str(_x)[:20]))
        for tg in _tags(fm.get('tags', '')):
            if tg in alias: v['tag_alias_used'].append('%s: %s -> %s' % (rel, tg, alias[tg]))
            elif not tagpat.match(tg): v['tag_bad_format'].append('%s: %s' % (rel, tg))
    strict = ['dir_unregistered', 'no_frontmatter', 'missing_required', 'type_unknown', 'type_deprecated', 'status_unknown', 'confidence_unknown']
    rc = 0
    print('KB schema v%s 점검: 파일 %d' % (d['version'], counts['files']))
    for k in strict + ['status_dirty', 'verified_date_bad', 'type_alias_used', 'tag_alias_used', 'tag_bad_format', 'type_dir_mismatch(참고)', 'exempt_no_frontmatter', 'exempt_missing_required']:
        items = v.get(k, [])
        tag = 'FAIL' if (k in strict and items) else ('INFO' if items else 'ok  ')
        if k in strict and items: rc = 1
        print('  %s %-26s %5d' % (tag, k, len(items)))
        if verbose and items and tag != 'ok  ':
            for x in items[:4]: print('        ', x[:150])
    return rc


def suggest_aliases():
    tagc = collections.Counter()
    for f in _files(load()):
        fm = _fm(f)
        if fm:
            for t in _tags(fm.get('tags', '')): tagc[t] += 1
    groups = collections.defaultdict(list)
    for t, n in tagc.items(): groups[re.sub(r'[_\s]+', '-', t.lower())].append((t, n))
    for k, g in sorted(groups.items(), key=lambda x: -sum(n for _, n in x[1])):
        if len(g) > 1: print(sorted(g, key=lambda x: -x[1]))


_INTEGRITY_DOC = """
## KB 쓰기 방어선 (오염 방지)
KB 에는 **정상 데이터만** 쌓이도록 쓰기 경로마다 같은 규칙(`schema.yaml` 의 `integrity`, 구현 `scripts/kb_integrity.py`)을 적용한다.

| 방어선 | 위치 | 동작 |
|---|---|---|
| ① 쓰기 훅 | Hermes `kb_guard` 플러그인 (`write_file`/`patch` 직전) | 무손실 오염(ANSI·줄번호)은 **자동 교정**, 절단 표식·도구출력 잔재·깨진 문자·frontmatter 미종결·미등록 type·대량 축소 덮어쓰기는 **차단 + 사유 전달**. 검증기 오류는 fail-open |
| ② 색인 게이트 | `kb_core.write_page` / `index_file` | 훅을 우회한 쓰기(터미널·스크립트·NOVA 커널)도 검사. 오염이면 **파일을 덮어쓰지 않거나 색인하지 않고** 마지막 정상 색인본 유지, `kb_quarantine` 테이블에 사유 기록(고쳐서 재색인되면 자동 해제) |
| ③ 이력 | `scripts/kb_history.py` (KB 밖 git: `~/.hermes/kb-history`) | **정상 파일만** 스냅샷. `restore <path>` 로 직전 정상본 복원(현재본은 `.corrupt-시각` 보관), 삭제 파일도 복원 |
| ④ 상시 점검 | 크론 `*/15` `scripts/kb_integrity_watch.sh` | 교정 가능 오염 자동 교정, 차단 대상은 직전 정상본으로 자동 복원(1회 최대 10건), 스냅샷, 상태 JSON(`logs/kb_integrity_state.json`) |

차단되었을 때 에이전트가 할 일: 메시지의 사유를 해결해서 다시 쓴다. 우회(터미널로 같은 내용 쓰기)는 ②④가 다시 잡는다.
의도한 대폭 축소는 본문에 `<!-- kb:allow-shrink -->` 를 넣거나 `patch` 로 부분 수정한다.
규칙 추가/완화는 `schema.yaml` 의 `integrity` 만 고친다(코드 수정 불필요, mtime 변경 시 즉시 반영).
오염 의심 시: `python3 scripts/kb_integrity.py --scan` · `python3 scripts/kb_history.py log <path>` · `python3 scripts/kb_history.py restore <path>`
"""

FIXED_HEAD = '''---
title: Hermes KB Schema
created: 2026-04-13
updated: {today}
type: concept
tags: [kb, schema]
confidence: high
---

# Hermes KB Schema (v{ver})

> 이 파일은 `kb/schema.yaml` 에서 **자동 생성**된다 (`python3 ~/.hermes/scripts/kb_schema.py --render`).
> 어휘(type/디렉터리/태그/필드)를 바꾸려면 schema.yaml 을 고치고 render 한다. 이 파일을 직접 고치지 않는다.
> 점검: `kb_schema.py --check`. 코드 소비처: `nova/kb/manager.py`(쓰기 검증). 설계 근거: [[concepts/kb-schema-redesign-review-20261019]] · 청킹/검색: [[fixes/nova-kb-single-indexer-inplace-update-20261019]]

## 도메인
Hermes AI 에이전트의 운영 지식: 시스템 설정과 사실, 버그 수정과 해결 패턴, 프로젝트 맥락, 환경·인프라 정보, 사용자 정보.

## 두 개의 상태 축 (섞지 않는다)
- **lifecycle** (frontmatter `status`, 사람이 씀): {life}
- **db status** (brain.db `pages.status`, 기계가 관리): {dbs}. 파일이 삭제·교체되면 reconcile 이 superseded 로 바꾼다. 조회는 `--all`.
'''

FIXED_TAIL = '''
## 청크·검색 규격 (구현 사실, 변경 시 이 문서가 아니라 kb_core.py/nova_kb_search.py 를 먼저 고친다)
- 청킹: 파일 전문 입력 -> 헤딩 경로 단위. 청크 앞에 `제목 > H2 > H3` 접두어. 목표 1,000자 / 상한 1,800자 / 최소 120자 / 겹침 120자(강제 분할 시). 표는 행 경계 분할 + 헤더 반복, 코드블록 불분할.
- 청크 id = hash(path, 헤딩경로, 본문). 갱신은 변경 청크만 교체. 모든 인덱싱은 `kb_core.index_file` 단일 함수.
- 검색: `nova_kb_search.py` — 청크 trigram FTS + 제목 + 벡터. 질의어 포함률(coverage) >= 0.6 이면 FTS 만, 미만이면 벡터 중심 융합, 임베딩 실패 시 FTS 폴백.
- 기본 검색 대상: tier curated + generated, status active. `catalog` 는 포인터 전용(전문 로드 금지, grep 발췌).

## 페이지 작성 규칙
- 동일 주제가 2회 이상 나오거나 중요한 단일 사실이면 페이지를 만든다. 같은 주제는 **새 파일 대신 제자리 갱신**한다(반복 보고서는 `status/`).
- 모든 curated 페이지는 최소 2개의 `[[wikilink]]` 와 필수 필드를 가진다. 신규는 필수 필드 누락 시 점검이 실패한다.
- 200줄 초과 시 분리. 새 정보가 기존과 충돌하면 날짜 최신 우선, 충돌 자체는 양쪽 기록 후 `status: conflicted`.
- 모든 변경은 log.md 에 기록, 신규 페이지는 index.md 에 등록, 변경 직후 `nova_kb_on_change.py` 실행.

## [ACTIVE] 태그 운영 정책 (MEMORY.md)
- 진행 중인 작업만 `[ACTIVE]` 접두어로 기록. 완료/취소 시 삭제하고 결과는 KB 에 기록. 최대 5개, 초과 시 가장 오래된 것부터 KB 로 이전.

## Weekly Summary — 폐지 (2026-10-19)
자동 생성도 소비자도 없어 삭제. 시간순 회상은 session_search + log.md 로 한다.

## 확장 절차
1. **새 type**: schema.yaml `types` 에 추가(group/state/desc) -> render -> check. 코드 수정 불필요(manager 는 yaml 을 읽음).
2. **새 디렉터리**: `dirs` 에 등록(허용 type 포함). 자동 생성물이면 tier 트리거(경로 규칙)도 함께 확인.
3. **type 폐지**: state 를 legacy -> deprecated 로 바꾼다. 기존 페이지는 유지(삭제·이동 금지, wikilink 보존).
4. **태그 정리**: `--suggest-aliases` 로 이형을 확인하고 `tag_aliases` 에 추가. 파일 일괄 치환은 하지 않는다(표시·검색 시 정규화).
5. **필수 필드 추가**: `required_fields` 에 넣기 전에 `--check` 로 영향 파일 수를 보고 `legacy_exempt_prefixes` 로 완충한다.
'''


def render():
    import datetime
    d = load()
    out = FIXED_HEAD.format(today=datetime.date.today().isoformat(), ver=d['version'], life=' · '.join(d['lifecycle']), dbs=' · '.join(d['db_status']))
    out += '\n## type 어휘\n| type | 그룹 | 상태 | 설명 |\n|---|---|---|---|\n'
    order = {'document': 0, 'record': 1, 'catalog': 2}
    for k, v in sorted(d['types'].items(), key=lambda kv: (order[kv[1]['group']], kv[1]['state'] != 'active', kv[0])):
        out += '| %s | %s | %s | %s |\n' % (k, v['group'], v['state'], v['desc'])
    out += '\n별칭(frontmatter 에 이 값이 오면 정규형으로 취급): ' + ', '.join('`%s`→`%s`' % kv for kv in d['type_aliases'].items()) + '\n'
    out += '\n## 디렉터리\n| 경로 | 용도 | 허용 type |\n|---|---|---|\n'
    for k, v in d['dirs'].items():
        out += '| %s/ | %s | %s |\n' % (k, v['desc'], ', '.join(v['types']) or '-')
    out += '\n루트 파일: ' + ', '.join(d['root_files']) + '\n\nDB 전용 경로(파일 없음, 정상): ' + ', '.join(d['db_only_prefixes']) + '\n'
    out += '\n## tier (검색 우선순위)\n' + ''.join('- **%s**: %s\n' % kv for kv in d['tiers'].items())
    out += '\n## frontmatter 필드\n- 필수: ' + ', '.join(d['required_fields']) + '\n- 권장: ' + ', '.join(d['recommended_fields']) + '\n- confidence: ' + ' | '.join(d['confidence']) + '\n- 소급 보완 전 예외(레거시): ' + ', '.join(d.get('legacy_exempt_prefixes', [])) + '\n'
    out += _INTEGRITY_DOC
    out += '\n## 태그 규칙\n- 형식 `%s` (소문자, 밑줄·하이픈 허용). 자유 어휘 + 별칭 정규화.\n- 핵심 태그: %s\n- 별칭 %d개는 schema.yaml `tag_aliases` 참조.\n' % (d['tag_pattern'], ', '.join(d['tag_core']), len(d['tag_aliases']))
    out += FIXED_TAIL
    p = KB / 'SCHEMA.md'
    if p.exists():
        (KB / 'SCHEMA.md.bak').write_text(p.read_text(encoding='utf-8'), encoding='utf-8')
    p.write_text(out, encoding='utf-8')
    print('SCHEMA.md 생성: %d자' % len(out))


if __name__ == '__main__':
    a = sys.argv[1:]
    if '--render' in a: render()
    elif '--suggest-aliases' in a: suggest_aliases()
    elif '--types' in a: print(' '.join(sorted(valid_types(include_legacy=False))))
    else: sys.exit(check())
