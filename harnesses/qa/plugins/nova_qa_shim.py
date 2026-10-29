"""QA 전용 pytest 플러그인 (nova-qa 가 -p nova_qa_shim 으로 로드).

배경(실측 2026-10-23): LLM 이 쓴 테스트가 importlib.util.spec_from_file_location + module_from_spec 로 대상 모듈을
sys.modules 등록 없이 로드한다. Python 3.12 에서 `from __future__ import annotations` + @dataclass 를 가진 모듈은
이 방식에서 'NoneType' object has no attribute '__dict__' 로 수집 단계가 중단된다(최소 재현 확인).
이것은 대상 코드의 결함이 아니라 '일반 import 와 다른 로드 방식'의 부작용이므로, 일반 import 처럼
module_from_spec 결과를 spec.name 으로 sys.modules 에 등록해 준다.

가리지 않는다: 등록 횟수를 세션 끝에 'QA_SHIM=registered:N' 으로 출력해 report 에 남는다.
이미 sys.modules 에 같은 이름이 있으면 건드리지 않는다(덮어쓰기 금지).
"""
import importlib.util
import sys

_orig = importlib.util.module_from_spec
_count = {"registered": 0}


def _patched(spec):
    mod = _orig(spec)
    try:
        name = getattr(spec, "name", None)
        if name and name not in sys.modules:
            sys.modules[name] = mod
            _count["registered"] += 1
    except Exception:
        pass
    return mod


importlib.util.module_from_spec = _patched


def pytest_terminal_summary(terminalreporter):
    terminalreporter.write_line("QA_SHIM=registered:%d" % _count["registered"])
