#!/usr/bin/env python3
"""research 하네스 v3 래퍼 — 오케스트레이터(shell phase) → nova_deep_research.py(venv-research) 호출.

오케스트레이터는 phase cwd 를 workspace 로 주고 컨텍스트는 NOVA_CTX_* 환경변수로 준다.
이 래퍼는 (1) 주제 확보 (2) 엔진 실행(별도 venv) (3) 하네스가 읽는 표준 산출물(web_research.md,
claims_report.md)로 변환한다. 엔진이 일부만 성공해도(예: LLM 실패) WIDE/DEEP 산출물은 남긴다.
"""
import json, os, subprocess, sys
from pathlib import Path

HOME = Path.home()
ENGINE = HOME / ".nova/re-tools/nova_deep_research.py"
PY = HOME / ".nova/re-tools/venv-research/bin/python"
ws = Path.cwd()

topic = (os.environ.get("NOVA_CTX_TOPIC") or os.environ.get("NOVA_CTX_GOAL") or os.environ.get("NOVA_CTX_TASK") or "").strip()
if not topic and len(sys.argv) > 1:
    topic = " ".join(sys.argv[1:])
if not topic:
    ctx = ws / "context.json"
    if ctx.exists():
        try:
            d = json.loads(ctx.read_text()); topic = (d.get("topic") or d.get("goal") or "").strip()
        except Exception:
            pass
if not topic:
    print("ERROR: 주제(topic)가 없습니다 (NOVA_CTX_TOPIC / argv / context.json)", file=sys.stderr); sys.exit(2)

profile = os.environ.get("NOVA_CTX_PROFILE", "auto")
rounds = os.environ.get("NOVA_CTX_ROUNDS", "3")
top = os.environ.get("NOVA_CTX_TOP", "24")
out = ws / "deep"

env = dict(os.environ)   # 키는 nova.core.config 가 ${HERMES_MASTER_APIKEY} 를 해석한다(엔진 llm() 서브프로세스가 load_config 사용)

cmd = [str(PY), str(ENGINE), "--topic", topic, "--out", str(out), "--rounds", rounds, "--top", top, "--profile", profile]
r = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=int(os.environ.get("NOVA_RESEARCH_TIMEOUT", "1500")))
sys.stderr.write("\n".join(l for l in r.stdout.splitlines() if not l.startswith(("INFO", "WARNING"))) + "\n")
# 엔진 stderr 를 숨기지 않는다: 실패 시 마지막 Traceback/오류를 그대로 노출(원인 은폐 방지). 어댑터 경고([nova_research])는 건수만 요약.
_err = r.stderr.splitlines()
_warn = [l for l in _err if l.startswith("[nova_research]")]
_hard = [l for l in _err if not l.startswith("[nova_research]") and l.strip()]
if _warn: sys.stderr.write(f"[wrapper] 어댑터 경고 {len(_warn)}건 (예: {_warn[-1][:160]})\n")
if r.returncode != 0 or not (out / "summary.json").exists():
    sys.stderr.write(f"[wrapper] 엔진 rc={r.returncode}. stderr 마지막 25줄:\n" + "\n".join(_hard[-25:]) + "\n")

# ---- 표준 산출물 변환 (하네스 후속 phase 가 읽음)
lines = [f"# Deep Research Evidence — {topic}", ""]
summ = out / "summary.json"
if summ.exists():
    s = json.loads(summ.read_text())
    lines += ["## 실행 요약", f"- profile: {s.get('profile')}  후보 {s.get('candidates')}건 / 원문확보 {s.get('fetched')}건",
              f"- 소스 종류({len(s.get('source_kinds', []))}): {', '.join(s.get('source_kinds', []))}", f"- 등급분포(확보분): {s.get('grades')}",
              f"- 주장 검증: {json.dumps(s.get('claims', {}), ensure_ascii=False)}", ""]
vf = out / "verified_claims.json"
for name, title in (("verified_claims.json", "검증됨(verified)"), ("unresolved_claims.json", "미해결(unresolved)"), ("refuted_claims.json", "반박됨(refuted)")):
    f = out / name
    if f.exists():
        try:
            d = json.loads(f.read_text()); d = d if isinstance(d, list) else d.get("claims", [])
            lines += [f"## {title} — {len(d)}건"]
            for c in d[:40]:
                lines.append(f"- [{c.get('claim_id')}] {c.get('text')}  (src: {', '.join(c.get('source_ids', []))}; 근거: \"{(c.get('quote') or '')[:140]}\")" if isinstance(c, dict) else f"- {c}")
            lines.append("")
        except Exception as e:
            lines.append(f"({name} 파싱 실패: {e})")
gaps = sorted(out.glob("gaps_round*.json"))
if gaps:
    g = json.loads(gaps[-1].read_text()); lines += ["## 남은 갭/충돌", *(f"- 갭: {x}" for x in g.get("gaps", [])[:10]), *(f"- 충돌: {x}" for x in g.get("conflicts", [])[:10]), ""]
fetched = out / "sources_fetched.jsonl"
if fetched.exists():
    lines += ["## 확보 소스 목록(원문 읽음)"]
    for l in fetched.read_text().splitlines():
        d = json.loads(l)
        if d.get("fetched"): lines.append(f"- [{d['id']}] ({d['grade']}/{d['source']}) {d['title'][:80]} — {d['url']}")
Path("web_research.md").write_text("\n".join(lines), encoding="utf-8")
sys.stderr.write(f"web_research.md {len(lines)}줄 작성, 엔진 rc={r.returncode}\n")
# 하네스는 이 스크립트의 stdout 을 web_research.md 로 저장한다 → 증거 본문 자체를 stdout 으로 내보낸다(로그만 저장되던 결함 수정)
sys.stdout.write("\n".join(lines) + "\n")
sys.exit(0 if (out / "summary.json").exists() else (r.returncode or 1))
