#!/usr/bin/env python3
"""kb_verify_config.py — config/ 문서의 '경로 존재' 사실을 기계 재검증하고 last_verified 를 찍는다(S4).

원칙 (2026-12-12)
- 기본은 읽기 전용 보고. --stamp 를 줘야 frontmatter 에 last_verified 한 줄을 추가/갱신한다(본문 불변, 백업 사본 생성).
- '없음'은 '틀림'이 아니다: 플래그 파일·삭제됨·예시 경로를 서술하는 문서가 있다. 그래서 문서를 conflicted 로 바꾸지 않고
  'unverified_paths' 로 보고만 한다. 사람이 보고 판단한다.
- last_verified 는 '모든 인용 경로가 존재할 때'만 오늘 날짜로 찍는다. 하나라도 없으면 건드리지 않는다(검증 못 한 것을 검증됨으로 만들지 않는다).
- 경로가 하나도 없는 문서는 검증 대상이 아니다(건너뜀) — 기계로 확인 불가능한 사실을 확인한 척하지 않는다.
"""
import argparse, datetime, os, re, shutil, sys
from pathlib import Path

KB = Path(os.environ.get("HERMES_HOME", str(Path.home() / ".hermes"))) / "kb"
PATH_RE = re.compile(r"(?<![\w/.])((?:~|/home/[A-Za-z0-9_.-]+|/mnt/[cd])/[A-Za-z0-9_./\-]+)")   # ASCII 경로 문자만: 조사('.env의')가 붙어 거짓 부재가 되는 것을 막는다


def paths_in(body: str):
    out = set()
    for p in PATH_RE.findall(body):
        p = p.rstrip(".,)`'\":;")
        if len(p) > 8 and not p.endswith("/") and "*" not in p and "<" not in p and ">" not in p:
            out.add(p)
    return out


def split_fm(text: str):
    m = re.match(r"^---\n(.*?)\n---\n", text, re.S)
    return (m.group(1), text[m.end():], m) if m else (None, text, None)


def run(dirname="config", stamp=False, today=None):
    today = today or datetime.date.today().isoformat()
    rep = {"ok": [], "partial": [], "no_paths": [], "stamped": []}
    for f in sorted((KB / dirname).glob("*.md")):
        text = f.read_text(encoding="utf-8", errors="replace")
        fm, body, m = split_fm(text)
        if fm is None:
            continue
        ps = paths_in(body)
        if not ps:
            rep["no_paths"].append(f.name); continue
        missing = sorted(p for p in ps if not os.path.exists(os.path.expanduser(p)))
        if missing:
            rep["partial"].append((f.name, len(ps), missing)); continue
        rep["ok"].append(f.name)
        if stamp:
            if re.search(r"^last_verified:", fm, re.M):
                new_fm = re.sub(r"^last_verified:.*$", f"last_verified: {today}", fm, flags=re.M)
            else:
                new_fm = fm + f"\nlast_verified: {today}"
            if new_fm != fm:
                bk = Path.home() / ".nova" / "backups" / "20261212_structure_s1" / "kb_config_pre_stamp"
                bk.mkdir(parents=True, exist_ok=True)
                if not (bk / f.name).exists(): shutil.copy2(f, bk / f.name)
                f.write_text("---\n" + new_fm + "\n---\n" + body, encoding="utf-8")
                rep["stamped"].append(f.name)
    return rep


def main():
    ap = argparse.ArgumentParser(); ap.add_argument("--dir", default="config"); ap.add_argument("--stamp", action="store_true")
    a = ap.parse_args()
    r = run(a.dir, a.stamp)
    print(f"모든 경로 존재 {len(r['ok'])} | 일부 경로 없음(사람 확인) {len(r['partial'])} | 경로 없는 문서(기계검증 불가) {len(r['no_paths'])} | 이번에 찍음 {len(r['stamped'])}")
    for n, tot, miss in r["partial"]:
        print(f"  ? {n}: {len(miss)}/{tot} 없음 → {miss[:3]}")


if __name__ == "__main__":
    main()
