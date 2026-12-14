"""tests/conftest.py — 호스트 셸의 NOVA_* 환경변수와 실제 운영 홈(~/.nova)이 테스트로 새지 않게 격리한다.

배경 1: NOVA_LLM_PROVIDER=hmg 같은 운영 환경변수가 설정된 셸에서 test_config 가 기대 기본값(openai/anthropic)과
        달라 실패했다(코드 결함이 아니라 격리 결함).
배경 2(실측): NOVA_* 를 지우기만 하면 NOVA_HOME 이 비어 장부·정책 경로가 ~/.nova 로 폴백한다. 통합 테스트(echo/fanout
        하네스)가 운영 llm_usage.jsonl 에 87건을 남겼고, 운영에 모델 정책 파일을 두면 그 정책이 테스트에 적용된다.
        그래서 모든 테스트는 빈 임시 NOVA_HOME 에서 시작한다. 각 테스트는 필요한 NOVA_* 값을 monkeypatch 로 직접 설정한다.
"""
import os

import pytest


@pytest.fixture(autouse=True)
def _isolate_nova_env(monkeypatch, tmp_path_factory):
    for key in [k for k in os.environ if k.startswith("NOVA_")]:
        monkeypatch.delenv(key, raising=False)
    home = tmp_path_factory.mktemp("nova_home")
    (home / "logs").mkdir()
    monkeypatch.setenv("NOVA_HOME", str(home))
    yield
