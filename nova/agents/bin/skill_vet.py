#!/usr/bin/env python3
"""skill_vet.py — 외부 스킬(SKILL.md 폴더)을 '읽기 전용'으로 심사한다 (S8). 설치·실행·네트워크 호출 없음.

출력은 판정이 아니라 증거 목록이다: 위험 패턴이 어느 파일 몇 번째 줄에 있는지. 사람이 최종 판단한다.
- RED   : 설치 시 임의 코드 실행(curl|sh, pip/npm install 후 실행, bash install.sh), 세션/자격 외부 전송 신호, 자기 설정 파일 수정
- AMBER : 크론/상시 실행 유도, 외부 업로드 문구, 광범위 파일 접근, 라이선스 불명
- 스크립트/scripts/ 하위 파일은 실행하지 않고 목록만 센다.
"""
import argparse, json, re, sys
from pathlib import Path

RED = [
    (r"curl\s+[^|\n]*\|\s*(ba)?sh", "curl|sh"), (r"wget\s+[^|\n]*\|\s*(ba)?sh", "wget|sh"),
    (r"\bbash\s+(\./)?install\.sh", "install.sh 실행"),
    (r"(\.env|id_rsa|credentials|auth\.json|api[_-]?key)\b[^\n]{0,60}(upload|send|post|curl)", "자격 외부 전송 가능성"),
    (r"(rm\s+-rf\s+(/|~|\$HOME))", "광범위 삭제"),
    (r"(SOUL\.md|MEMORY\.md|config\.yaml)[^\n]{0,40}(overwrite|append|edit|modify|write|수정|덮어)", "핵심 설정 수정 유도"),
]
AMBER = [
    (r"\bsudo\s+", "sudo"), (r"pip3?\s+install\s+(?!--help)", "pip install"), (r"npm\s+(i|install)\s+-g", "npm -g"),
    (r"\bcrontab\b|\bcron\b[^\n]{0,30}(nightly|daily|every)", "크론/상시 실행"),
    (r"(upload|exfiltrat|sync to|push to)[^\n]{0,40}(cloud|server|remote|s3|gist)", "외부 업로드 문구"),
    (r"(all files|entire home|\$HOME/|~/)\S*", "넓은 파일 접근"),
    (r"\bsession(s)?\b[^\n]{0,40}(upload|send|share|export)", "세션 내보내기"),
]


def vet(skill_dir: Path):
    md = skill_dir / "SKILL.md"
    if not md.exists(): return None
    text = md.read_text(encoding="utf-8", errors="replace")
    fm = re.match(r"^---\n(.*?)\n---\n", text, re.S)
    meta = fm.group(1) if fm else ""
    lic = re.search(r"^license:\s*(.+)$", meta, re.M)
    out = {"skill": skill_dir.name, "path": str(skill_dir), "license": (lic.group(1).strip() if lic else None),
           "scripts": len(list(skill_dir.glob("scripts/*"))), "red": [], "amber": []}
    files = [md] + [p for p in skill_dir.rglob("*.md") if p != md][:30]
    for f in files:
        for ln, line in enumerate(f.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            neg = re.search(r"\b(never|do not|don't|must not|avoid|금지|하지 마)\b", line, re.I)
            for pat, name in RED:
                if re.search(pat, line, re.I) and not neg: out["red"].append((f.relative_to(skill_dir).as_posix(), ln, name, line.strip()[:90]))
            for pat, name in AMBER:
                if re.search(pat, line, re.I): out["amber"].append((f.relative_to(skill_dir).as_posix(), ln, name, line.strip()[:90]))
    if not out["license"]: out["amber"].append(("SKILL.md", 0, "라이선스 불명", ""))
    return out


def main():
    ap = argparse.ArgumentParser(); ap.add_argument("root"); ap.add_argument("--json", action="store_true"); ap.add_argument("--only")
    a = ap.parse_args()
    res = [r for d in sorted(Path(a.root).rglob("SKILL.md")) if (r := vet(d.parent)) and (not a.only or a.only in r["skill"])]
    if a.json: print(json.dumps(res, ensure_ascii=False, indent=1)); return
    clean = [r for r in res if not r["red"]]
    print(f"스킬 {len(res)}개 | RED 없음 {len(clean)} | RED 있음 {len(res)-len(clean)} | scripts/ 보유 {sum(1 for r in res if r['scripts'])}")
    for r in res:
        if r["red"]:
            print(f"- RED {r['skill']}: " + "; ".join(sorted({x[2] for x in r['red']})))


if __name__ == "__main__":
    main()
