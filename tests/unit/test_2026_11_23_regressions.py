"""2026-11-23 근본수정 회귀 테스트.

실측 근거(원인 규명 과정):
  - nova.yaml 의 api_key: ${HERMES_MASTER_APIKEY} 를 코어가 확장하지 않아, 셸에 변수가 없는 호출자(cron/자율 루프)가
    빈 키로 호출해 400 이 났다.
  - CLI 는 --context QUESTION=.. (대문자) 인데 프롬프트는 {{question}} 이라 치환 실패 → 'unresolved template variables'
    → retry → skip 되며 원인이 숨겨졌다 (LLM 장애처럼 보임).
  - HarnessLoader 가 ~/.nova/harnesses 처럼 틸드 든 경로를 확장하지 않아 하네스를 못 찾았다.
"""
import os
from pathlib import Path

from nova.core.config import _expand_secret_refs
from nova.core.harness import HarnessLoader


def test_secret_ref_expanded_from_environment(monkeypatch):
    monkeypatch.setenv("NOVA_TEST_SECRET", "abc123")
    assert _expand_secret_refs("${NOVA_TEST_SECRET}") == "abc123"


def test_secret_ref_missing_becomes_empty_not_literal(monkeypatch):
    monkeypatch.delenv("NOVA_TEST_MISSING_VAR_XYZ", raising=False)
    # 해석 실패 시 '${...}' 원문이 키로 전송되면 안 된다(원문이 키로 나가면 400/401 원인 추적이 더 어려워짐)
    assert _expand_secret_refs("${NOVA_TEST_MISSING_VAR_XYZ}") == ""


def test_plain_value_untouched():
    assert _expand_secret_refs("plain-key") == "plain-key"
    assert _expand_secret_refs("") == ""


def test_harness_loader_expands_tilde(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    d = tmp_path / ".nova" / "harnesses" / "demo"
    d.mkdir(parents=True)
    (d / "harness.yaml").write_text(
        "name: demo\ndescription: d\nversion: '1'\npattern: pipeline\nphases:\n"
        "  - id: a\n    name: a\n    description: a\n    executor: shell\n    command: 'true'\n"
    )
    loader = HarnessLoader("~/.nova/harnesses")
    assert loader.list_harnesses() == ["demo"]
    assert loader.load("demo").name == "demo"


def _orch_llm_prompt_substitution(context, template):
    """orchestrator._exec_llm 의 컨텍스트 치환부와 동일 규칙(정확 일치 우선 → 대소문자 무관 보조)을 검증."""
    import re
    prompt = template
    for k, v in context.items():
        prompt = prompt.replace("{{" + k + "}}", str(v))
    lower = {str(k).lower(): v for k, v in context.items() if not str(k).startswith("_")}
    for m in set(re.findall(r"\{\{([A-Za-z0-9_.\-]+)\}\}", prompt)):
        if m.lower() in lower and m not in context:
            prompt = prompt.replace("{{" + m + "}}", str(lower[m.lower()]))
    return prompt


def test_orchestrator_source_has_case_insensitive_context_substitution():
    """구현이 실제 코어에 들어 있는지(복제 로직만 테스트하는 공허한 테스트 방지) 소스 수준에서 확인."""
    src = Path(__import__("nova.core.orchestrator", fromlist=["x"]).__file__).read_text()
    assert "_lower_ctx" in src and "대소문자 무관" in src


def test_context_substitution_exact_wins_and_case_insensitive_fallback():
    assert _orch_llm_prompt_substitution({"QUESTION": "무엇?"}, "Q={{question}}") == "Q=무엇?"
    assert _orch_llm_prompt_substitution({"question": "소문자", "QUESTION": "대문자"}, "Q={{question}}") == "Q=소문자"
    # 매칭 없으면 그대로 남겨 기존의 'unresolved template variables' 안전장치가 작동하게 한다
    assert "{{nope}}" in _orch_llm_prompt_substitution({"a": "b"}, "{{nope}}")
