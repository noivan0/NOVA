#!/usr/bin/env python3
"""
nova_dream.py — NOVA Dream Cycle (GBrain 드림 사이클 이식)

GBrain 원본 14개 페이즈 → NOVA 8개 페이즈로 압축:

Phase 1: sync          변경된 KB 파일 nova_brain 인덱싱
Phase 2: synthesize    최근 대화 → CT+TL KB 자동 변환
Phase 3: extract       KB 내 링크/참조 자동 추출 → trajectories
Phase 4: patterns      크로스페이지 반복 테마 감지 → pattern 페이지
Phase 5: consolidate   중복/유사 Takes 통합
Phase 6: contradictions 모순 감지 + LLM 판정
Phase 7: embed         미처리 청크 벡터화
Phase 8: health        헬스 점수 측정 + 임계값 경고

사용:
  python3 nova_dream.py               # 전체 사이클
  python3 nova_dream.py --phase sync  # 특정 페이즈만
  python3 nova_dream.py --dry-run     # 시뮬레이션
"""
import sys
import os
import re
import json
import time
import subprocess
import argparse
from pathlib import Path
import sys, os
try:
    sys.path.insert(0, os.path.expanduser('~/.hermes/bin')); from db_metrics import record as _dbm
except Exception:
    def _dbm(*a, **k): return False
from datetime import datetime, timezone

sys.path.insert(0, str(Path(os.environ.get("HERMES_HOME", Path.home() / ".hermes")) / "bin"))
from nova_llm import call_llm as call_haiku

KB_ROOT   = Path(os.environ.get("HERMES_HOME", str(Path.home() / ".hermes"))) / "kb"
NOVA_BIN  = Path(os.environ.get("HERMES_HOME", str(Path.home() / ".hermes"))) / "bin"
LOG_PATH  = Path(os.environ.get("HERMES_HOME", str(Path.home() / ".hermes"))) / "logs/nova_dream.log"


def log(msg: str):
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] {msg}"
    print(line, flush=True)
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(LOG_PATH, "a") as f:
        f.write(line + "\n")


def run(cmd: list, timeout: int = 120) -> str:
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.stdout + r.stderr
    except subprocess.TimeoutExpired:
        return "[TIMEOUT]"
    except Exception as e:
        return f"[ERROR: {e}]"


def get_brain():
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "nova_brain", str(NOVA_BIN / "nova_brain.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.NovaBrain()


# ── Phase 1: sync ─────────────────────────────────────
def phase_sync(dry_run: bool = False) -> dict:
    log("[Phase 1] sync — 변경된 KB 파일 인덱싱")
    if dry_run:
        return {"phase": "sync", "status": "dry-run"}
    out = run([sys.executable, str(NOVA_BIN / "nova_kb_sync.py")])
    m = re.search(r"추가=(\d+).*업데이트=(\d+).*스킵=(\d+)", out)
    result = {"phase": "sync", "added": 0, "updated": 0, "skipped": 0}
    if m:
        result.update({"added": int(m.group(1)),
                       "updated": int(m.group(2)),
                       "skipped": int(m.group(3))})
    log(f"  sync: 추가={result['added']}, 업데이트={result['updated']}")
    return result


# ── Phase 2: synthesize ───────────────────────────────
def phase_synthesize(dry_run: bool = False) -> dict:
    log("[Phase 2] synthesize — 최근 대화 → CT+TL KB 변환")
    if dry_run:
        return {"phase": "synthesize", "status": "dry-run"}
    _t_start = time.time()
    out = run([sys.executable,
               str(NOVA_BIN / "nova_brain_synthesize.py"),
               "--auto", "--days", "1"], timeout=900)
    m = re.search(r"synthesize 완료: (\d+)개", out)
    # 완료 줄은 서브프로세스가 timeout 으로 죽으면 출력되지 않아 항상 0 으로 읽혔다(실측: 사이클 226개 중 195개가
    # 정확히 300초). 실제 저장된 synth 파일 수(이번 실행 중 갱신분)를 근거로 삼고, 완료 줄은 보조로만 쓴다.
    _saved = 0
    try:
        _kb = Path(os.environ.get("HERMES_HOME", str(Path.home() / ".hermes"))) / "kb" / "agents"
        _saved = sum(1 for _f in _kb.rglob("synth-*.md") if _f.stat().st_mtime >= _t_start)
    except Exception:
        pass
    count = max(int(m.group(1)) if m else 0, _saved)
    log(f"  synthesize: {count}개 새 KB 항목")
    return {"phase": "synthesize", "new_pages": count}


# ── Phase 3: extract ──────────────────────────────────
def phase_extract(dry_run: bool = False) -> dict:
    """KB 파일에서 수치 메트릭 자동 추출 → trajectories"""
    log("[Phase 3] extract — 수치 메트릭 자동 추출")
    if dry_run:
        return {"phase": "extract", "status": "dry-run"}

    brain = get_brain()
    extracted = 0

    # 에이전트 KB 파일에서 메트릭 패턴 추출
    metric_patterns = [
        (r"_run_.*?:\s*(\d+)", "run_methods"),
        (r"P&L.*?([+-]?\d+\.?\d*%)", "pnl"),
        (r"승률.*?(\d+\.?\d*%)", "win_rate"),
        (r"KB\s+파일.*?(\d+)개", "kb_files"),
        (r"벡터.*?(\d+)건", "vectors"),
        (r"health.*?(\d+\.?\d*)/100", "health_score"),
    ]

    today = datetime.now().strftime("%Y-%m-%d")
    # 확장 스캔: kb/agents + wiki/
    HERMES_HOME = KB_ROOT.parent
    scan_dirs = [
        (KB_ROOT / "agents", KB_ROOT),    # 기존 에이전트 KB
        (HERMES_HOME / "wiki", HERMES_HOME),  # wiki 추가
    ]
    for scan_dir, base_dir in scan_dirs:
        if not scan_dir.exists(): continue
        for f in scan_dir.rglob("*.md"):
            try:
                text = f.read_text(encoding="utf-8", errors="replace")
                rel = str(f.relative_to(base_dir))
                for pattern, metric in metric_patterns:
                    m = re.search(pattern, text, re.IGNORECASE)
                    if m:
                        raw = m.group(1).replace("%","").replace("+","")
                        try:
                            val = float(raw)
                            brain.record_metric(rel, metric, val, period=today)
                            extracted += 1
                        except ValueError:
                            pass
            except Exception:
                continue

    brain.close()
    log(f"  extract: {extracted}개 메트릭 기록")
    return {"phase": "extract", "metrics": extracted}


# ── Phase 4: patterns ─────────────────────────────────
def phase_patterns(dry_run: bool = False) -> dict:
    """크로스페이지 반복 테마 감지 → pattern 페이지 생성"""
    log("[Phase 4] patterns — 반복 테마 감지")
    if dry_run:
        return {"phase": "patterns", "status": "dry-run"}

    brain = get_brain()

    # 최근 업데이트된 페이지들에서 키워드 빈도 분석
    pages = brain.conn.execute("""
        SELECT path, compiled_truth FROM pages
        WHERE page_type IN ('project','fix','agent') AND compiled_truth IS NOT NULL
        AND length(compiled_truth) > 200
        ORDER BY updated_at DESC LIMIT 100
    """).fetchall()

    # 공통 테마 키워드 집계
    import collections
    keyword_pages = collections.defaultdict(list)
    important_terms = set()

    for path, ct in pages:
        words = re.findall(r'\b[A-Z][a-z]+(?:[A-Z][a-z]+)+\b|\b[가-힣]{3,}\b', ct or "")
        for w in words:
            if len(w) > 3:
                keyword_pages[w].append(path)

    # 3개 이상 페이지에 등장하는 테마
    patterns_found = []
    for kw, plist in keyword_pages.items():
        if len(set(plist)) >= 3:
            patterns_found.append((kw, list(set(plist))[:5]))

    patterns_found.sort(key=lambda x: len(x[1]), reverse=True)
    brain.close()

    # 상위 패턴이 있으면 패턴 페이지 생성
    created = 0
    if patterns_found[:5]:
        today = datetime.now().strftime("%Y-%m-%d")
        body_lines = [f"반복 테마 감지 기준일: {today}", "", "## 감지된 패턴", ""]
        for kw, plist in patterns_found[:10]:
            body_lines.append(f"### {kw}")
            body_lines.append(f"등장: {len(plist)}개 페이지")
            for pth in plist[:3]:
                body_lines.append(f"- {pth}")
            body_lines.append("")
        pat_metrics = {"themes_top10": [kw for kw, _ in patterns_found[:10]]}
        verdict = _upsert_status("nova-patterns", "NOVA 크로스페이지 패턴 (최신)", "\n".join(body_lines), pat_metrics)
        log(f"  patterns: {len(patterns_found)}개 테마 감지 -> status/nova-patterns.md {verdict}")
        created = 1 if verdict in ("CREATED", "UPDATED") else 0

    return {"phase": "patterns", "themes": len(patterns_found), "pages_created": created}


# ── Phase 5: consolidate ──────────────────────────────
def phase_consolidate(dry_run: bool = False) -> dict:
    """중복 Takes 통합
    BUG-DREAM-C1 fix: ORDER BY weight DESC, created_at DESC
    → 더 높은 weight의 take가 "원본"으로 살아남아야 함
    이전: ORDER BY created_at ASC (오래된 것이 원본 = 72% hq takes 제거 버그)
    수정: weight 높은 것 먼저 처리 → seen_claims에 먼저 등록 → 최고품질 take 보존
    """
    log("[Phase 5] consolidate — 중복 Takes 통합")
    if dry_run:
        return {"phase": "consolidate", "status": "dry-run"}

    brain = get_brain()
    takes = brain.conn.execute("""
        SELECT id, holder, claim, weight FROM takes
        WHERE superseded_by IS NULL
        ORDER BY weight DESC, created_at DESC
    """).fetchall()

    consolidated = 0
    seen_claims = {}
    now = datetime.now(timezone.utc).isoformat()

    for take_id, holder, claim, weight in takes:
        key = claim[:50].lower().strip()
        if key in seen_claims:
            # 중복 — supersede (현재 take이 더 낮은 weight이므로 supersede됨)
            brain.conn.execute(
                "UPDATE takes SET superseded_by=?, updated_at=? WHERE id=?",
                (seen_claims[key], now, take_id)
            )
            consolidated += 1
        else:
            seen_claims[key] = take_id

    brain.conn.commit()
    brain.close()
    log(f"  consolidate: {consolidated}개 중복 Takes 통합 (weight 우선 보존)")
    return {"phase": "consolidate", "consolidated": consolidated}



# ── Phase 5.4: bet_ledger (2026-12-12) ─────────────────
# 예측 원장: 이미 게시된 판정(go_nogo/kpi_evaluate)으로 열린 bet 을 닫고(resolve), 기준선 예측을 다음 판정용으로 연다.
# 판정 소스를 읽기만 한다(체인/하니스 무수정). calibrate(5.5)보다 먼저 돌아 같은 사이클에서 보정에 반영된다.
def phase_bet_ledger(dry_run: bool = False) -> dict:
    log("[Phase 5.4] bet_ledger — 예측 원장 resolve/baseline")
    if dry_run:
        return {"phase": "bet_ledger", "status": "dry-run"}
    try:
        import importlib.util
        spec = importlib.util.spec_from_file_location("nova_bet_ledger", str(NOVA_BIN / "nova_bet_ledger.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        brain = get_brain()
        try:
            resolved = mod.cmd_resolve(brain)
            opened = mod.cmd_baseline(brain)
            # 2026-12-14: 이력에 변별이 있는 게이트만 LLM 예측(없으면 건너뜀). 호출 실패는 무시, 끄기: NOVA_NO_AGENT_BET=1
            agent_opened, agent_skipped = [], []
            if not os.environ.get("NOVA_NO_AGENT_BET"):
                try:
                    from nova_llm import call_llm
                    agent_opened = mod.cmd_agent_predict(brain, call_llm)
                    agent_skipped = getattr(mod.cmd_agent_predict, "last_skipped", [])
                    for _g, _m in getattr(mod.cmd_agent_predict, "last_errors", []):
                        log(f"  agent_predict 실패 {_g}: {_m}")
                except Exception as _e:
                    log(f"  agent_predict 오류(무시): {_e}")
        finally:
            brain.close()
        log(f"  bet_ledger: resolve {len(resolved)}건, baseline 개설 {len(opened)}건, LLM 예측 개설 {len(agent_opened)}건, 건너뜀(변별 없음) {[g for g, _ in agent_skipped]}")
        return {"phase": "bet_ledger", "resolved": len(resolved), "baseline_opened": len(opened),
                "agent_opened": len(agent_opened), "agent_skipped": len(agent_skipped)}
    except Exception as e:
        _dbm("dream:bet_ledger", e)
        log(f"  bet_ledger 오류(무시): {e}")
        return {"phase": "bet_ledger", "error": str(e)}

# ── Phase 5.5: calibrate ──────────────────────────────
def phase_calibrate(dry_run: bool = False) -> dict:
    """bet Takes Brier Score 계산 및 brain_health calibration_score 기록"""
    log("[Phase 5.5] calibrate — bet Takes Brier Score 계산")
    if dry_run:
        return {"phase": "calibrate", "status": "dry-run"}

    try:
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "nova_calibration", str(NOVA_BIN / "nova_calibration.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        result = mod.compute_calibration()  # nova_calibration.py API 사용
        n_agents = len(result)
        total_bets = sum(d.get("n_bets", 0) for d in result.values())
        log(f"  calibrate: {total_bets}개 bet 판정, 에이전트={n_agents}")
        return {
            "phase": "calibrate",
            "total_resolved_bets": total_bets,
            "n_agents": n_agents,
        }
    except Exception as e:
        _dbm("dream:calibrate", e)
        log(f"  calibrate 오류: {e}", )
        return {"phase": "calibrate", "error": str(e)}


# ── Phase 5.6: emotional_weight ────────────────────────
def phase_emotional_weight(dry_run: bool = False) -> dict:
    """전체 페이지 감정가중치 재계산"""
    log("[Phase 5.6] emotional_weight — 전체 페이지 감정가중치 재계산")
    if dry_run:
        return {"phase": "emotional_weight", "status": "dry-run"}

    try:
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "nova_emotional", str(NOVA_BIN / "nova_emotional.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        updated = mod.compute_emotional_weights()
        log(f"  emotional_weight: {updated}개 페이지 갱신")
        return {"phase": "emotional_weight", "updated_pages": updated}
    except Exception as e:
        _dbm("dream:emotional_weight", e)
        log(f"  emotional_weight 오류: {e}")
        return {"phase": "emotional_weight", "error": str(e)}


# ── Phase 5.7: on_done_takes ───────────────────────────
def phase_on_done_takes(dry_run: bool = False) -> dict:
    """Kanban done 태스크 → Takes 자동 등록 (nova_on_done_takes bulk_register)
    Round6 linkage: nova_on_done_takes.py를 Dream Cycle에 연결
    """
    log("[Phase 5.7] on_done_takes — Kanban done 태스크 → Takes 등록")
    if dry_run:
        return {"phase": "on_done_takes", "status": "dry-run"}

    try:
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "nova_on_done_takes", str(NOVA_BIN / "nova_on_done_takes.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        ok = mod.bulk_register()
        log(f"  on_done_takes: {ok}개 takes 등록")
        return {"phase": "on_done_takes", "registered": ok}
    except Exception as e:
        log(f"  on_done_takes 오류: {e}")
        return {"phase": "on_done_takes", "error": str(e)}


# ── Phase 6: contradictions ───────────────────────────
def phase_contradictions(dry_run: bool = False) -> dict:
    """모순 감지 (키워드 기반, LLM 판정은 주간 배치로) + low severity 자동 dismiss"""
    log("[Phase 6] contradictions — 모순 감지")
    if dry_run:
        return {"phase": "contradictions", "status": "dry-run"}

    brain = get_brain()
    found = brain.detect_contradictions(top_k_pairs=10)  # 빠른 실행

    # low severity 자동 dismiss (Codex HIGH 권고: 매 Dream Cycle마다 40개 누적 원인 차단)
    # claim_a[:80] == claim_b[:80] 인 완전 동일 문서 쌍 OR low severity 전체 auto-dismiss
    auto_dismissed = 0
    try:
        import datetime as _dt
        now_iso = _dt.datetime.now(_dt.timezone.utc).isoformat()
        # 방금 감지된 것 중 low severity: claim 앞부분 동일하거나 모두 low → dismiss
        for c in found:
            if c.get("severity") == "low":
                brain.conn.execute(
                    "UPDATE contradictions SET status='dismissed', resolution=? WHERE id=? AND status='open'",
                    ("auto:low_severity_phase6_dismiss — KB 간 정상 cross-reference @ " + now_iso, c["id"])
                )
                auto_dismissed += 1
        # 누적된 기존 low severity open 항목도 일괄 처리 (이번 배치 외 과거 누적분)
        old_low = brain.conn.execute(
            "SELECT id FROM contradictions WHERE status='open' AND severity='low'"
        ).fetchall()
        for (cid,) in old_low:
            brain.conn.execute(
                "UPDATE contradictions SET status='dismissed', resolution=? WHERE id=?",
                ("auto:low_severity_bulk_dismiss — 자동화 정리 @ " + now_iso, cid)
            )
            auto_dismissed += 1
    except Exception as e:
        log(f"  [WARN] auto-dismiss 실패: {e}")

    brain.conn.commit()
    # 2026-12-12 S3: 같은 페이지 안 활성 takes 쌍을 LLM 으로 소량 판정(가역: supersede+사유, 고위험은 open 큐). 실패는 무시.
    judged = {}
    try:
        import importlib.util as _ilu
        _sp = _ilu.spec_from_file_location("nova_contradiction_judge", str(NOVA_BIN / "nova_contradiction_judge.py"))
        _cj = _ilu.module_from_spec(_sp); _sp.loader.exec_module(_cj)
        _res = _cj.run(brain.conn, call_haiku, apply=True, max_pairs=6, limit_pages=120)
        from collections import Counter as _C
        judged = dict(_C(r[4]["label"] for r in _res))
    except Exception as e:
        _dbm("dream:contradiction_judge", e)
        log(f"  [WARN] contradiction_judge 실패(무시): {e}")
    brain.close()
    log(f"  contradictions: {len(found)}개 감지 / {auto_dismissed}개 low severity 자동 dismiss / LLM 판정 {judged or 0}")
    return {"phase": "contradictions", "detected": len(found), "auto_dismissed": auto_dismissed, "judged": sum(judged.values()), "judged_labels": judged}





# ── Phase 7: embed ────────────────────────────────────
def phase_embed(dry_run: bool = False) -> dict:
    """미처리 벡터 배치 생성"""
    log("[Phase 7] embed — 미처리 벡터 생성")
    if dry_run:
        return {"phase": "embed", "status": "dry-run"}

    brain = get_brain()
    pending = brain.conn.execute("""
        SELECT COUNT(*) FROM page_chunks pc
        JOIN pages p ON p.id = pc.page_id
        LEFT JOIN chunk_vectors cv ON pc.id = cv.chunk_id
        WHERE cv.chunk_id IS NULL AND p.tier != 'ephemeral'
    """).fetchone()[0]
    brain.close()

    if pending == 0:
        log("  embed: 미처리 없음")
        return {"phase": "embed", "embedded": 0}

    log(f"  embed: {pending}개 처리 중...")
    out = run([sys.executable,
               str(NOVA_BIN / "nova_brain_embed.py"), "--sync"],
              timeout=300)
    m = re.search(r"임베딩 완료: (\d+)개", out)
    count = int(m.group(1)) if m else 0
    log(f"  embed: {count}개 완료")
    return {"phase": "embed", "embedded": count}



# ── Phase 7.9: write_health (2026-12-12) ───────────────
# 조용한 쓰기 실패(INSERT OR IGNORE x NOT NULL 등)를 사후에라도 잡는 읽기 전용 점검.
# 생산자(kind)가 7일간 쓰다 24h 0건이면 '끊김' 후보, 연속 2회 관측돼야 경보(오경보·경보 피로 억제).
def phase_write_health(dry_run: bool = False) -> dict:
    log("[Phase 7.9] write_health — 쓰기 건강 점검(읽기 전용)")
    if dry_run:
        return {"phase": "write_health", "status": "dry-run"}
    import sqlite3 as _sq
    state_p = Path.home() / ".hermes" / "state" / "write_health.json"
    try:
        db = _sq.connect(f"file:{Path.home()}/.nova/brain.db?mode=ro", uri=True, timeout=30)
        q = lambda sql, *a: db.execute(sql, a).fetchall()
        d1 = (datetime.now(timezone.utc) - __import__("datetime").timedelta(days=1)).isoformat()
        d7 = (datetime.now(timezone.utc) - __import__("datetime").timedelta(days=7)).isoformat()
        by_kind = {k: (n24 or 0, n7 or 0) for k, n24, n7 in
                   q("SELECT kind, SUM(created_at>=?), SUM(created_at>=?) FROM takes GROUP BY kind", d1, d7)}
        by_holder = {h: (n24 or 0, n7 or 0) for h, n24, n7 in
                     q("SELECT holder, SUM(created_at>=?), SUM(created_at>=?) FROM takes GROUP BY holder", d1, d7)}
        null_take = q("SELECT COUNT(*) FROM takes WHERE id IS NULL")[0][0]
        null_act = q("SELECT COUNT(*) FROM agent_activity WHERE id IS NULL")[0][0]
        bets = q("SELECT COUNT(*), SUM(outcome IS NOT NULL) FROM takes WHERE kind='bet'")[0]
        db.close()
        # 끊긴 생산자: 7일간 하루 평균 3건 이상이었는데 24h 0건
        silent = sorted([f"kind:{k}" for k, (a, b) in by_kind.items() if b >= 21 and a == 0] +
                        [f"holder:{h}" for h, (a, b) in by_holder.items() if h and b >= 21 and a == 0])
        try:
            prev = json.loads(state_p.read_text()).get("silent", [])
        except Exception:
            prev = []
        confirmed = sorted(set(silent) & set(prev))          # 연속 2회 관측
        state_p.parent.mkdir(parents=True, exist_ok=True)
        state_p.write_text(json.dumps({"silent": silent, "at": datetime.now(timezone.utc).isoformat()}, ensure_ascii=False))
        res = {"phase": "write_health", "takes_kind_24h": {k: v[0] for k, v in by_kind.items()},
               "id_null_takes": null_take, "id_null_agent_activity": null_act,
               "bets_total": bets[0], "bets_resolved": bets[1] or 0,
               "silent_candidates": silent, "silent_confirmed": confirmed}
        log(f"  write_health: id_null takes={null_take} activity={null_act} bets={bets[0]}/{bets[1] or 0} silent={confirmed or '없음'}")
        if null_take or null_act:
            log(f"  ⚠ id NULL 행 존재 — 쓰기 경로 id 누락 의심")
        if confirmed:
            log(f"  ⚠ 쓰기 생산자 끊김(연속 2회): {confirmed}")
        return res
    except Exception as e:
        _dbm("dream:write_health", e)
        log(f"  write_health 오류(무시): {e}")
        return {"phase": "write_health", "error": str(e)}

# ── Phase 8: health ───────────────────────────────────
def phase_health(dry_run: bool = False) -> dict:
    """헬스 측정 + 임계값 경고 + 개별 페이지 health_score 실제 계산"""
    log("[Phase 8] health — 헬스 측정")
    if dry_run:
        return {"phase": "health", "status": "dry-run"}

    brain = get_brain()
    h = brain.measure_health()

    # [수정 2026-05-22] 개별 페이지 health_score 실제 계산 (기본값 1.0 고착 수정)
    # 스코어 = chunk_depth(0~0.35) + takes_bonus(0.25) + char_quality(0~0.25) + contradiction_penalty(-0.15) + base(0.15)
    # [2026-10-19 락 개선 5단계] 전 페이지 단일 UPDATE(쓰기 락 ~4.5s, 실제 변경 행 0.3%) ->
    # 읽기 트랜잭션으로 새 점수 계산 후 '값이 바뀐 행만' 200행 배치로 짧게 쓴다(배치당 락 <10ms). 점수 공식·결과 동일.
    try:
        _SCORE = """
            SELECT p.id, p.health_score,
                (SELECT MIN(1.0, MAX(0.05,
                    0.15
                    + MIN(0.35, CAST(COUNT(pc.id) AS REAL) / 10.0)
                    + CASE WHEN EXISTS(SELECT 1 FROM takes t WHERE t.page_id=p.id AND t.superseded_by IS NULL) THEN 0.25 ELSE 0.0 END
                    + MIN(0.25, CAST(COALESCE(SUM(pc.char_count), 0) AS REAL) / 6000.0)
                    + CASE WHEN p.has_contradictions=1 THEN -0.15 ELSE 0.0 END))
                 FROM page_chunks pc WHERE pc.page_id=p.id)
            FROM pages p"""
        _rows = brain.conn.execute(_SCORE).fetchall()
        brain.conn.commit()                       # 읽기 트랜잭션 종료(락 미보유)
        _chg = [(new, pid) for pid, old, new in _rows
                if old is None or new is None or abs(old - new) > 1e-9]
        for _i in range(0, len(_chg), 200):
            brain.conn.execute("BEGIN IMMEDIATE")
            brain.conn.executemany("UPDATE pages SET health_score=? WHERE id=?", _chg[_i:_i + 200])
            brain.conn.commit()
        updated = len(_chg)
        log(f"  health_score 실제 계산 완료: {len(_rows)}개 검사 / {updated}개 변경")
    except Exception as e:
        _dbm("dream:health_score", e)
        log(f"  health_score 계산 실패(무시): {e}")

    brain.close()

    import json as _json
    alerts = _json.loads(h.get("thresholds_crossed") or "[]")
    log(f"  health: {h['score_overall']}/100, alerts={len(alerts)}")
    if alerts:
        for a in alerts:
            log(f"  ⚠ {a}")
    return {"phase": "health", **{k: v for k, v in h.items()
                                   if k != "thresholds_crossed"},
            "alerts": alerts}



# ── 변화시에만 제자리 갱신 (2026-10-19): 날짜별 새 파일 생성 금지 ─────────────────
# 이전: agents/nova-evaluator/<날짜>.md, nova-patterns-<날짜>.md 를 매일 새로 만들어 157개 누적 (내용은 숫자 몇 줄만 다름)
# 이후: status/<series>.md 1페이지. 지표 해시가 같으면 파일 미변경, 다르면 덮어쓰기 + 변경 이력 1줄.
UPSERT = NOVA_BIN / "kb_upsert_report.py"
SAFE_PY = Path.home() / ".nova" / "safe_venv" / "bin" / "python3"   # sqlite_vec 보유 (시스템 python은 없음)

def _upsert_status(series: str, title: str, body: str, metrics: dict) -> str:
    py = str(SAFE_PY) if SAFE_PY.exists() else sys.executable
    flat = {k: (v if isinstance(v, (int, float, str, bool)) or v is None else json.dumps(v, ensure_ascii=False, default=str))
            for k, v in metrics.items()}
    try:
        r = subprocess.run([py, str(UPSERT), "--series", series, "--title", title],
                           input=json.dumps({"body": body, "metrics": flat}, ensure_ascii=False),
                           capture_output=True, text=True, timeout=180)
        out = (r.stdout or "").strip().splitlines()
        if r.returncode != 0:
            log(f"[upsert:{series}] 실패 rc={r.returncode}: {(r.stderr or '')[-160:]}")
            return "ERROR"
        return out[0] if out else "ERROR"
    except Exception as e:
        log(f"[upsert:{series}] 예외: {e}")
        return "ERROR"

# ── Dream Cycle 전체 ──────────────────────────────────
PHASES = {
    "sync":            phase_sync,
    "synthesize":      phase_synthesize,
    "extract":         phase_extract,
    "patterns":        phase_patterns,
    "consolidate":     phase_consolidate,
    "bet_ledger":      phase_bet_ledger,
    "calibrate":       phase_calibrate,
    "emotional_weight": phase_emotional_weight,
    "on_done_takes":   phase_on_done_takes,  # Round6 linkage: Kanban done → Takes
    "contradictions":  phase_contradictions,
    "embed":           phase_embed,
    "write_health":    phase_write_health,
    "health":          phase_health,
}

def _dbm_skip():
    """건너뜀 횟수를 계측 로그에 남겨 직렬화 효과를 숫자로 본다(락 오류 아님 -> kind=dream_skip)."""
    import json as _j
    p = os.path.join(os.environ.get("NOVA_HOME", os.path.expanduser("~/.nova")), "logs", "db_lock_events.jsonl")
    line = _j.dumps({"ts": datetime.now().astimezone().strftime("%Y-%m-%dT%H:%M:%S%z"), "epoch": time.time(), "pid": os.getpid(),
                     "proc": "dream.py", "site": "dream:serialize_skip", "db": "-", "kind": "dream_skip", "err": "already running"}, ensure_ascii=False)
    fd = os.open(p, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
    try: os.write(fd, (line + "\n").encode())
    finally: os.close(fd)


DREAM_LOCK = LOG_PATH.parent / ".nova_dream.lock"


def _acquire_dream_lock():
    """전체 사이클 단일 실행 락. 얻으면 fd(닫지 말 것), 이미 실행 중이면 None. 락 인프라 오류는 fail-open(실행 허용)."""
    try:
        import fcntl
        DREAM_LOCK.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(DREAM_LOCK), os.O_RDWR | os.O_CREAT, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            holder = ""
            try:
                holder = os.pread(fd, 64, 0).decode("utf-8", "ignore").strip()
            except Exception:
                pass
            os.close(fd)
            return None, holder
        try:
            os.ftruncate(fd, 0)
            os.pwrite(fd, f"{os.getpid()} {int(time.time())}".encode(), 0)
        except Exception:
            pass
        return fd, ""
    except Exception:
        return -1, ""          # fail-open: 락 파일을 못 다뤄도 dream 은 돈다(기존 동작)


def run_dream(phases: list = None, dry_run: bool = False):
    # [2026-10-20 락 개선 4단계] 전체 사이클은 동시에 하나만. 호출자가 둘(autonomous_loop, watcher)이라
    # 10-19 에 겹친 사이클 3쌍이 관찰됨(4초 간격 동시 시작 포함). 부분 phase 실행은 막지 않는다.
    _lock_fd = None
    if phases is None and not dry_run:
        _lock_fd, _holder = _acquire_dream_lock()
        if _lock_fd is None:
            log(f"[SKIP] 다른 Dream Cycle 실행 중({_holder or '?'}) — 이번 호출은 건너뜀")
            try:
                _dbm_skip()
            except Exception:
                pass
            return []
    start = time.time()
    log("=" * 50)
    log(f"NOVA Dream Cycle 시작 {'[DRY-RUN]' if dry_run else ''}")

    if phases is None:
        phases = list(PHASES.keys())

    results = []
    for phase_name in phases:
        if phase_name not in PHASES:
            log(f"[SKIP] 알 수 없는 페이즈: {phase_name}")
            continue
        try:
            t0 = time.time()
            result = PHASES[phase_name](dry_run=dry_run)
            result["elapsed_s"] = round(time.time() - t0, 1)
            results.append(result)
        except Exception as e:
            _dbm("dream:phase:" + str(phase_name), e)
            log(f"[ERROR] {phase_name}: {e}")
            results.append({"phase": phase_name, "error": str(e)})

    elapsed = round(time.time() - start, 1)
    log(f"Dream Cycle 완료: {elapsed}s")

    # 결과 저장
    today = datetime.now().strftime("%Y-%m-%d")
    report_path = KB_ROOT / "status" / "nova-dream-cycle.md"
    metrics = {}
    body_lines = [f"최근 실행: {today} (총 소요 {elapsed}초)", ""]
    for r in results:
        phase = r.get("phase", "?")
        body_lines.append(f"## {phase} ({r.get('elapsed_s', '?')}s)")
        if r.get("error"):
            body_lines.append(f"ERROR: {r['error']}")
            metrics[f"{phase}.error"] = str(r["error"])[:80]
        else:
            for k, v in r.items():
                if k not in ("phase", "elapsed_s"):
                    body_lines.append(f"- {k}: {v}")
                    if k not in ("pages_created",):   # 실행 단위 카운터는 상태가 아님 -> 해시 제외
                        metrics[f"{phase}.{k}"] = v
        body_lines.append("")
    verdict = _upsert_status("nova-dream-cycle", "NOVA Dream Cycle 최신 상태", "\n".join(body_lines), metrics)
    log(f"보고서: {report_path} ({verdict})")

    # agent_activity 로깅 (Dream Cycle 실행 기록)
    if not dry_run:
        try:
            brain = get_brain()
            brain.log_activity(
                agent="nova-evaluator",
                action="dream_cycle",
                target_path=str(report_path.relative_to(KB_ROOT)),
                summary=f"Dream Cycle {elapsed}s — phases: {phases or list(PHASES.keys())}",
            )
            brain.close()
        except Exception:
            pass

    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--phase", nargs="+",
                        choices=list(PHASES.keys()),
                        help="실행할 페이즈 (기본: 전체)")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    run_dream(phases=args.phase, dry_run=args.dry_run)
