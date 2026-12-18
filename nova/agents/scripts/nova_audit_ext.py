"""NOVA 자가감사 확장 검사 (2026-10-19 정밀감사에서 발견된 결함 유형의 재발 방지).
nova_self_audit.py 의 chk()를 재사용한다. 읽기 전용.
"""
from __future__ import annotations
import subprocess
import json, re, sqlite3, time
from datetime import datetime, timedelta
from pathlib import Path

_TPL = re.compile(r"[{][{][A-Za-z0-9_.\-]+[}][}]")


def _age_days(p: Path) -> float:
    return (time.time() - p.stat().st_mtime) / 86400 if p.exists() else 9e9


def _has(c, table: str) -> bool:
    return c.execute("select 1 from sqlite_master where type='table' and name=?", (table,)).fetchone() is not None


def _recent(lines, hours: float, tag_re=r"\[(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)\]"):
    """로그 줄 중 최근 hours 시간 이내(로컬시각) 줄만 반환"""
    out = []
    cut = datetime.now() - timedelta(hours=hours)
    for l in lines:
        m = re.search(tag_re, l)
        if m:
            try:
                if datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S") >= cut:
                    out.append(l)
            except ValueError:
                pass
    return out


def _snap_counts(c, t1: str, t2: str, retries: int = 3, wait: float = 1.5):
    """두 테이블 건수를 '단일 읽기 트랜잭션'에서 읽는다. 재색인이 두 테이블을 별도 커밋으로 갱신하는 틈에 걸리면
    COUNT 를 따로 읽는 방식은 일시적으로 어긋난다(실측: 재색인 흉내 시 296/300 불일치, 스냅샷 방식은 0/300).
    그래도 어긋나면 잠시 후 다시 읽는다 - 실제 불일치는 재시도 후에도 유지되므로 진짜 결함은 그대로 잡힌다."""
    a = b = None
    for i in range(retries):
        try:
            c.execute("begin")
            a = c.execute(f"select count(*) from {t1}").fetchone()[0]
            b = c.execute(f"select count(*) from {t2}").fetchone()[0]
        finally:
            try:
                c.execute("commit")
            except Exception:
                pass
        if a == b:
            break
        if i < retries - 1:
            time.sleep(wait)
    return a, b


def run(chk, NOVA: Path, HERMES: Path) -> None:
    print("\n── 확장 검사 (정밀감사 2026-10-19) ──")
    logs = NOVA / "logs"

    # 1) kb_index 연속 실패 (UNIQUE 충돌로 2개월 방치된 전례)
    kl = logs / "kb_watcher.log"
    if kl.exists():
        tail = kl.read_text(errors="replace").splitlines()[-3000:]
        # 코드 수정(kb_index.py mtime) 이후 발생한 오류만 집계: 수정 전 오류가 창에 남아 오탐되는 것을 방지
        ki = NOVA / "engines" / "kb_index.py"
        since = max(datetime.fromtimestamp(ki.resolve().stat().st_mtime), datetime.now() - timedelta(hours=6)) if ki.exists() else datetime.now() - timedelta(hours=6)  # 코드 수정 이후 + 최근 6시간만(일시 오류는 자연 소멸)
        # watcher가 한 이벤트의 오류를 여러 줄로 기록한다(머리 한 줄 + 이어지는 스택). 오류 블록 단위로 원인을 판정:
        #  - UNIQUE constraint  : 코드 결함(2개월 방치 전례) -> CRITICAL
        #  - database is locked : 일시 경합(대량 쓰기 작업과 겹침) -> 정보성(재시도로 자연 해소)
        # kb_index/kb_pipeline 모두 대상. 원인 줄이 잘린 구(舊) 포맷은 'unknown'으로 분류.
        import itertools
        blocks, cur = [], None
        for l in tail:
            m = re.match(r"\[kb-watcher\] \[(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)\]\s+\[(kb_index|kb_pipeline)\] ERROR", l)
            if m:
                cur = {"ts": datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S"), "who": m.group(2), "txt": l}
                blocks.append(cur)
            elif cur is not None and l.startswith("  "):
                cur["txt"] += " " + l.strip()
            else:
                cur = None
        recent = [b for b in blocks if b["ts"] > since]
        uniq = [b for b in recent if "UNIQUE constraint" in b["txt"]]
        lock = [b for b in recent if "database is locked" in b["txt"]]
        other = len(recent) - len(uniq) - len(lock)
        chk("EXT", "kb_index/kb_pipeline UNIQUE 위반 재발 없음", len(uniq) == 0,
            f"UNIQUE {len(uniq)}건 / locked {len(lock)}건(일시) / 원인미상 {other}건 (기준 {since:%m-%d %H:%M})", severity="CRITICAL")
        chk("EXT", "kb_watcher 쓰기 경합 오류 과다 아님", len(lock) + other <= 10,
            f"locked {len(lock)} + 원인미상 {other} (임계 10건/6h)", severity="LOW")
    else:
        chk("EXT", "kb_watcher.log 존재", False, "로그 없음", severity="HIGH")

    # 2) 상태 파일 신선도 (sprint/orchestrator/audit/health 정체 감지)
    al = logs / "autonomous_loop.log"      # 현역 자율루프(nova_loop_state.json은 6/30 이후 레거시 엔진 산출물이라 제외)
    if al.exists():
        a = _age_days(al) * 24
        chk("EXT", "autonomous_loop 로그 갱신(<2h)", a < 2, f"{a:.1f}h 경과", severity="CRITICAL")
    for name, limit in [("nova_audit_report.json", 7), ("marathon_state.json", 30)]:
        f = logs / name
        if f.exists():
            # 2026-10-26: 마라톤이 목표 라운드를 채워 '종료'된 상태면 상태파일이 갱신되지 않는 것이 정상이다(52일 경과가 결함이 아님).
            # 종료 판정은 round>=target_rounds 이고 마라톤 프로세스가 없을 때만 인정한다. 진행 중인데 멈춘 경우는 계속 잡는다.
            if name == "marathon_state.json":
                try:
                    _st = json.loads(f.read_text())
                    _done = int(_st.get("round", 0)) >= int(_st.get("target_rounds", 10**9))
                    # pgrep -f 는 이 검사를 실행한 셸/자기 자신의 명령줄도 매치한다(오탐). comm 이 python 이고 인자에 마라톤 스크립트가 있는 프로세스만 센다.
                    _ps = subprocess.run(["ps", "-eo", "comm=,args="], capture_output=True, text=True).stdout.splitlines()
                    _run = [l for l in _ps if l.split(None, 1)[0].startswith("python") and re.search(r"(^|/)(marathon|roop_marathon)\.py", l)]
                    if _done and not _run:
                        chk("EXT", "marathon_state.json 신선도(<30일) — 종료된 마라톤은 대상 아님", True, f"round={_st.get('round')}/{_st.get('target_rounds')} 종료", severity="LOW")
                        continue
                except Exception:
                    pass
            a = _age_days(f)
            chk("EXT", f"{name} 신선도(<{limit}일)", a < limit, f"{a:.1f}일 경과", severity="LOW")

    # 2b) 자율 수정 경로 카나리 (autofix_canary.py, 주 1회) — NOOP_PASS 가 '고치는 능력의 증거'가 아님을 보완한다.
    #     시나리오별 '최신 시도'가 PASS 여야 하고, 10일 넘게 실행되지 않았으면 경고한다. 카나리는 LLM 을 쓰므로 한 번 실패는
    #     주간 실행기가 1회 재시도하고 모든 시도를 기록한다(최근 시도 중 실패 비율은 detail 에 남긴다).
    cd = logs / "autofix_canary"
    if cd.is_dir():
        _att = {}
        for _f in sorted(cd.glob("*.json")):
            try:
                _d = json.loads(_f.read_text())
                _att.setdefault(_d.get("scenario", "single"), []).append((_f.stat().st_mtime, _d.get("result")))
            except Exception:
                continue
        if _att:
            for _sc, _l in sorted(_att.items()):
                _l.sort()
                _last_t, _last_r = _l[-1]
                _recent = _l[-10:]
                _fails = sum(1 for _, r in _recent if r != "PASS")
                _age_d = (time.time() - _last_t) / 86400
                chk("EXT", f"자율수정 카나리[{_sc}] 최신 시도 PASS", _last_r == "PASS",
                    f"최신={_last_r} 최근{len(_recent)}회 중 실패 {_fails}", severity="HIGH")
                chk("EXT", f"자율수정 카나리[{_sc}] 실행 신선도(<10일)", _age_d < 10, f"{_age_d:.1f}일 경과", severity="LOW")
        else:
            chk("EXT", "자율수정 카나리 결과 존재", False, "autofix_canary 결과 파일 없음", severity="LOW")

    # 2c) 무인 운영 수호자(nova_guardian) 생존 — 수호자가 멈추면 시동·알림이 함께 사라지므로 감사가 감시한다.
    #     상태 파일 last_status.t 는 30분 주기로 갱신된다. 킬스위치(guardian_disabled)가 있으면 의도된 정지이므로 HIGH 로 올리지 않는다.
    _gs = NOVA / "guardian_state.json"
    _gk = NOVA / "guardian_disabled"
    if _gk.exists():
        chk("EXT", "무인 운영 수호자 가동", False, "킬스위치(guardian_disabled) 활성 — 의도된 정지인지 확인", severity="LOW")
    elif _gs.exists():
        try:
            _gt = json.loads(_gs.read_text()).get("last_status", {}).get("t", 0)
            _gh = (time.time() - _gt) / 3600
            chk("EXT", "무인 운영 수호자 최근 실행(<2시간)", _gh < 2, f"{_gh:.1f}시간 전", severity="HIGH")
        except Exception as _e:
            chk("EXT", "무인 운영 수호자 상태 파일 판독", False, f"{type(_e).__name__}", severity="HIGH")
    else:
        chk("EXT", "무인 운영 수호자 최근 실행(<2시간)", False, "guardian_state.json 없음 — 수호자가 한 번도 실행되지 않음", severity="HIGH")

    # 3) health 측정 신선도 + 입력 측정 시각
    db = NOVA / "brain.db"
    if db.exists():
        try:
            c = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=10)
            r = c.execute("select max(measured_at) from brain_health").fetchone() if _has(c, "brain_health") else None
            if r and r[0]:
                try:
                    dt = datetime.fromisoformat(str(r[0])[:19])  # measured_at은 UTC
                    gap = (datetime.utcnow() - dt) / timedelta(days=1)
                    chk("EXT", "health 측정 신선도(<2일)", gap < 2, f"{gap:.1f}일 경과", severity="HIGH")
                except Exception:
                    pass
            # 4) 청크/벡터 정합 (누락 966 / 벡터 99 부족 전례)
            if _has(c, "page_chunks") and _has(c, "pages"):
                cols0 = [x[1] for x in c.execute("pragma table_info(pages)").fetchall()]
                tf = "and p.tier in ('curated','generated') and coalesce(p.status,'active')='active'" if "tier" in cols0 else ""
                n0 = c.execute(f"select count(*) from pages p where not exists (select 1 from page_chunks k where k.page_id=p.id) {tf}").fetchone()[0]
                tot = c.execute(f"select count(*) from pages p where 1=1 {tf}").fetchone()[0]
                chk("EXT", "청크 없는 활성(curated/generated) 페이지 비율(<3%)", n0 / max(tot, 1) < 0.03, f"{n0}/{tot}", severity="HIGH")
                if _has(c, "chunks_fts"):
                    nf, nc = _snap_counts(c, "chunks_fts", "page_chunks")
                    chk("EXT", "chunks_fts-page_chunks 동기", nf == nc, f"fts={nf} chunks={nc}", severity="HIGH")
                else:
                    chk("EXT", "chunks_fts 존재(검색 인덱스)", False, "마이그레이션 미적용", severity="HIGH")
            # 5) DB 전용(파일 없는) 페이지 중 curated tier 비율 (tier 도입 후)
            cols = [x[1] for x in c.execute("pragma table_info(pages)").fetchall()]
            if "tier" in cols:
                n = c.execute("select count(*) from pages where tier is null or tier=''").fetchone()[0]
                chk("EXT", "tier 미지정 페이지 없음(트리거 동작)", n == 0, f"{n}건", severity="HIGH")
                # ephemeral 격리 검증: 기본 검색에 workspace/ 결과가 섞이면 격리 실패
                try:
                    import importlib.util as _iu2
                    _s = _iu2.spec_from_file_location("nova_kb_search", str(HERMES / "bin" / "nova_kb_search.py"))
                    _m2 = _iu2.module_from_spec(_s); _s.loader.exec_module(_m2)
                    r = _m2.search("report 정밀 감사 상태 보고", top_k=8, mode="fts")
                    leaked = [x["path"] for x in r if x["path"].startswith(("workspace/", "nova_workspace/"))]
                    chk("EXT", "기본 검색에 ephemeral 미유입", not leaked, ",".join(leaked[:2]), severity="HIGH")
                    # 벡터 경로 격리: KNN 은 tier 필터 전에 상위 K 를 뽑으므로 ephemeral 벡터가 있으면 정상 문서를 밀어낸다(12-18 실측: K=120 창의 평균 22%, 최대 100%)
                    try:   # vec0 가상테이블은 확장 없이 못 읽는다. 실테이블 chunk_vectors_rowids(id=청크id)로 센다
                        _ev = c.execute("select count(*) from page_chunks k join pages p on p.id=k.page_id "
                                        "join chunk_vectors_rowids r on r.id=k.id where p.tier='ephemeral'").fetchone()[0]
                    except Exception:
                        _ev = None
                    if _ev is not None:
                        chk("EXT", "ephemeral 청크에 벡터 없음(KNN 창 점유 방지)", _ev == 0, f"{_ev}건", severity="MEDIUM")
                    # 검색 회귀: 고정 질의 3종이 기대 문서를 상위5에 반환
                    probes = [("kb_unified_search nova_search 통합 검색 진입점", None), ("Why 사고법 3단계 근본 목적", "why"),
                              ("claude-mem 벤치마킹 NOVA KB 토큰효율", "claude-mem")]
                    okc = 0
                    for q, key in probes:
                        rr = _m2.search(q, top_k=5, mode="fts")
                        okc += 1 if rr and (key is None or any(key in x["path"].lower() or key in (x["title"] or "").lower() for x in rr)) else 0
                    chk("EXT", "검색 회귀 프로브 3종", okc == 3, f"{okc}/3", severity="HIGH")
                except Exception as e2:
                    chk("EXT", "검색 모듈 점검", False, repr(e2)[:80], severity="HIGH")
            c.close()
        except Exception as e:
            chk("EXT", "brain.db 확장 점검", False, repr(e)[:80], severity="HIGH")

    # 6) 시스템 python(취약 SQLite) 잔존 경로
    bad = []
    for f in [HERMES / "scripts" / "nova_watcher_start.sh", NOVA / "nova_autostart.sh"]:
        if f.exists() and re.search(r"(^|[\s=])/usr/bin/python3\b", re.sub(r"(?m)^\s*#.*$", "", f.read_text(errors="replace"))):
            bad.append(f.name)
    chk("EXT", "시스템 python 하드코딩 없음(SQLite WAL-reset 버그)", not bad, ",".join(bad), severity="HIGH")

    # 7) harness 낙관 PASS 폴백 / 미치환 템플릿 잔존
    opt = []
    hdir = NOVA / "harnesses"
    for y in hdir.glob("*/harness.yaml"):
        for l in y.read_text(errors="replace").splitlines():
            if l.strip().startswith("#"):
                continue
            if re.search(r"\.exists\(\)\s*else\s*['\"]PASS", l):
                opt.append(y.parent.name)
                break
    chk("EXT", "harness 낙관적 PASS 폴백 없음", not opt, ",".join(opt), severity="CRITICAL")

    # 8) 최근 harness 산출물에 미치환 템플릿 {{var}} (Why 분석이 증거 없이 돈 전례)
    leftovers = []
    ws = NOVA / "workspace"
    if ws.exists():
        for f in list(ws.glob("*/rca_report.md")) + list(ws.glob("*/report.md")):
            if _age_days(f) < 14 and _TPL.search(f.read_text(errors="replace")[:20000]):
                leftovers.append(f"{f.parent.name}/{f.name}")
    chk("EXT", "최근 산출물 미치환 템플릿 없음", not leftovers, ",".join(leftovers[:3]), severity="HIGH")

    # 9) Why 사고 지시 커버리지 (기획/조사 프롬프트에 근본원인 지시 존재?)
    need = {"research": ("synthesis.txt", "web_search.txt"), "investigate": ("rca.txt",)}
    miss = []
    for h, files in need.items():
        txt = "".join((hdir / h / "prompts" / f).read_text(errors="replace") for f in files if (hdir / h / "prompts" / f).exists())
        if not re.search(r"(?i)why|왜|근본", txt):
            miss.append(h)
    chk("EXT", "기획/조사 프롬프트에 Why 지시 존재", not miss, ",".join(miss), severity="HIGH")

    # 10) 감시 주체: orchestrator/chain 정체 + 알림 도달성
    # harness 실행 산출물(workspace/*/report.md 등) 최신 mtime = 실제 하니스 가동 신호 (orchestrator.log는 레거시)
    stamps = [_age_days(p) for p in (NOVA / "workspace").glob("*/report.md")] if (NOVA / "workspace").exists() else []
    last = min(stamps) if stamps else 9e9
    chk("EXT", "harness 산출물 갱신(<3일)", last < 3, f"{last:.1f}일 경과", severity="HIGH")

    # 11) KB 단일화 불변식 (2026-10-19 kb_core/reconcile). 위반 = 색인 누락·낡은 지식·별칭 중복이 다시 쌓이는 중
    try:
        import hashlib as _h, sqlite3 as _s
        con = _s.connect(f"file:{NOVA / 'brain.db'}?mode=ro", uri=True, timeout=20)
        KB = HERMES / "kb"
        # I3: FTS 건수 일치
        a, b = _snap_counts(con, "page_chunks", "chunks_fts")
        chk("EXT", "KB 청크 FTS 일치(고아 0)", a == b, f"chunks={a} fts={b}", severity="CRITICAL")
        # 별칭 경로로 등록된 활성 페이지(같은 파일 중복 색인)
        n = con.execute("select count(*) from pages where status='active' and (path like 'kb/%' or path like '/%')").fetchone()[0]
        chk("EXT", "KB 별칭 경로 활성 페이지 0", n == 0, f"{n}건", severity="HIGH")
        # 구 방식(절단본 기반) 청크 잔존
        _legacy = [r[0] for r in con.execute("select distinct p.path from page_chunks k join pages p on p.id=k.page_id where p.status='active' and p.tier in('curated','generated') and k.section in('compiled_truth','timeline')")]
        n = sum(1 for _p in _legacy if (KB / _p).exists())
        chk("EXT", "KB 절단 기반 구 청크 0(파일 존재 페이지)", n == 0, f"{n}건", severity="MEDIUM")
        # I2: 벡터 없는 청크 (벡터 검색이 못 보는 영역)
        try:
            import sqlite_vec; con.enable_load_extension(True); sqlite_vec.load(con); con.enable_load_extension(False)
            nv = con.execute("select count(*) from page_chunks k join pages p on p.id=k.page_id where p.status='active' and p.tier in('curated','generated') and k.id not in (select chunk_id from chunk_vectors)").fetchone()[0]
            chk("EXT", "활성 KB 청크 벡터 누락 <1%", nv < max(20, a * 0.01), f"{nv}건", severity="MEDIUM")
        except Exception as e:
            try:   # 크론은 시스템 python(sqlite_vec 없음)으로 돈다 -> safe_venv 로 같은 질의를 대신 실행
                import subprocess as _sp
                _o = _sp.run([str(Path.home() / ".nova/safe_venv/bin/python3"), "-c",
                    "import sqlite3,sqlite_vec;c=sqlite3.connect('file:%s?mode=ro',uri=True,timeout=30);c.enable_load_extension(True);sqlite_vec.load(c);"
                    "print(c.execute(\"select count(*) from page_chunks k join pages p on p.id=k.page_id where p.status='active' and p.tier in('curated','generated') and k.id not in (select chunk_id from chunk_vectors)\").fetchone()[0])" % str(NOVA / 'brain.db')],
                    capture_output=True, text=True, timeout=60)
                nv = int(_o.stdout.strip().splitlines()[-1])
                chk("EXT", "활성 KB 청크 벡터 누락 <1%", nv < max(20, a * 0.01), f"{nv}건(safe_venv)", severity="MEDIUM")
            except Exception as e2:
                chk("EXT", "벡터 누락 점검 가능", False, f"{type(e).__name__}/{type(e2).__name__}", severity="LOW")
        # 최근 7일 신규 KB 파일 중 같은 계열 접두 5개 이상 = 반복 보고서 증식(제자리 갱신 위반)
        import collections as _c, re as _re, subprocess as _spb
        def _birth(_p):
            try:
                v = _spb.run(["stat", "-c", "%W", str(_p)], capture_output=True, text=True, timeout=5).stdout.strip()
                return float(v) if v and float(v) > 0 else None
            except Exception:
                return None
        cut = max(time.time() - 7 * 86400, datetime(2026, 10, 19, 11, 36).timestamp()); fam = _c.Counter()   # 제자리 갱신 도입 시각 이후 신규만
        # 2026-10-23 설계 수정: synth 보고서는 '세션 id 하나당 파일 하나'가 정상이다(synthesize 가 세션 키로 제자리 갱신).
        # 따라서 증식의 정의는 '같은 접두사 N개'가 아니라 '같은 세션 키의 중복 파일'이다. 서로 다른 세션 17개를 증식으로
        # 세면 정상 상태가 거짓 HIGH 가 되고, 그 FAIL 이 존재하지 않는 대상을 고치라는 지시서를 만든다(실측).
        _sess = _c.Counter()
        for p in KB.rglob("*.md"):
            try:
                _st = p.stat(); _born = getattr(_st, "st_birthtime", None) or _birth(p) or _st.st_ctime   # 제자리 수정(ctime 갱신)과 신규 생성을 구분
                # archive/ 는 이관 보관소다. mv 로 옮긴 파일은 birth time 이 바뀌어 '신규 생성'으로 오인되므로(2026-10-23 실측: 이관 364개가
                # 증식으로 집계되어 거짓 HIGH) 증식 집계에서 제외한다. 이관 자체는 증식이 아니다.
                # 2026-12-14: 세션 키 형식이 8자리 hex 외에 'local-XX' 도 생겼다(synth/lesson 공통). 옛 정규식은 이를 못 알아봐
                # 서로 다른 세션 파일 15~17개를 '같은 계열 증식' 으로 세어 거짓 HIGH 를 냈다(실측: 신규 51개 전부 세션키 서로 다름).
                _ms = _re.match(r"(?:synth|lesson)-\d{4}-\d{2}-\d{2}-((?:local-)?[a-f0-9]{2,8})-", p.name)
                if _ms and _born > cut and "archive" not in p.parts:
                    _sess[(p.parent.relative_to(KB).as_posix(), _ms.group(1))] += 1
                    continue
                if _born > cut and "status" not in p.parts and "archive" not in p.parts:
                    _par = p.parent.relative_to(KB).as_posix() if p.parent != KB else ""
                    fam[(_par + "/" if _par else "") + _re.sub(r"[-_]?\d{4}[-_]?\d{2}[-_]?\d{2}.*$|-\d{6,}.*$", "", p.stem)[:40]] += 1
            except OSError:
                pass
        burst = {k_: v for k_, v in fam.items() if v >= 12 and k_ and not k_.endswith("/")} | {k_: v for k_, v in fam.items() if k_.endswith("/") and v >= 12}
        _dup = {f"{a_}/session:{b_}": v for (a_, b_), v in _sess.items() if v >= 3}   # 한 세션이 신규 파일 3개 이상 = 제자리 갱신 위반
        burst.update(_dup)
        chk("EXT", "반복 보고서 증식 없음(도입 이후, 같은 계열 <12, synth 는 세션당 중복 <3)", not burst, ",".join(f"{k_}×{v}" for k_, v in list(burst.items())[:3]), severity="HIGH")
        # 쓰기 경로 단일화 점검: pages 의 '내용' 컬럼(INSERT / compiled_truth·content_hash·char_count UPDATE)은 kb_core 만 쓴다.
        # agent·health_score·emotional_weight·title 같은 메타 UPDATE 는 색인과 무관하므로 허용한다.
        import re as _re2
        _H = Path.home() / ".hermes"; _R = Path.home() / "nova" / "nova"
        _ALLOW = {"kb_core.py"}          # 유일한 내용 쓰기 구현
        _pat = _re2.compile(r"INSERT\s+(?:OR\s+\w+\s+)?INTO\s+pages\s*\(|UPDATE\s+pages\s+SET\s+(?:\w+\s*=\s*(?:\?|\w+|excluded\.\w+)\s*,\s*)*(?:compiled_truth|content_hash|char_count)\s*=", _re2.I)
        _viol = []
        for _root, _glob in ((_H / "bin", "*.py"), (_H / "scripts", "*.py"), (_R, "**/*.py")):
            for _f in _root.glob(_glob):
                _s = str(_f)
                if _f.name in _ALLOW or "/tests/" in _s or "/agents/" in _s or "__pycache__" in _s or "pre_" in _f.name or _f.name.endswith(".bak"):
                    continue
                try:
                    _src = _f.read_text(errors="ignore")
                except OSError:
                    continue
                for _m in _pat.finditer(_src):
                    _ln = _src.count("\n", 0, _m.start()) + 1
                    _line = _src.splitlines()[_ln - 1].strip()
                    if _line.startswith("#") or _line.startswith("-"):
                        continue
                    _viol.append(f"{_f.name}:{_ln}")
        _dup = con.execute("select count(*) from pages a join pages b on b.path='workspace/'||substr(a.path,16) where a.path like 'nova_workspace/%' and a.status='active' and b.status='active'").fetchone()[0]
        chk("EXT", "같은 산출물이 workspace/·nova_workspace/ 두 경로로 활성 등록되지 않음", _dup == 0, f"{_dup}쌍", severity="MEDIUM")
        chk("EXT", "pages 내용 쓰기는 kb_core 단일 경로", not _viol, ",".join(_viol[:4]), severity="HIGH")
        con.close()
    except Exception as e:
        chk("EXT", "KB 단일화 불변식 점검 실행", False, f"{type(e).__name__}: {e}"[:120], severity="HIGH")
