"""무작업(NOOP) 사이클 체인 분기 회귀 테스트(nova_chain_engine.is_noop_qa).

배경: 무작업 사이클이 QA 를 건너뛰어 `QA_DOD=NOOP_PASS`(kpi_evaluate 의 noop_clean 조건)가 만들어지지 않았다.
이제 dev(무작업) -> qa(분기 카드) -> canary+health 로 진행한다. 일반 경로의 QA(review+cso Join 뒤)는 이 분기에서
제외해야 한다. 그렇지 않으면 일반 QA 가 ship/checkpoint 를 건너뛰고 체인이 단축된다.
"""
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "nova" / "agents" / "scripts"))

E = pytest.importorskip("nova_chain_engine")


def _qa(title, assignee="nova-qa"):
    return {"assignee": assignee, "title": title}


def test_noop_branch_qa_card_is_recognised():
    assert E.is_noop_qa(_qa("[Fork→] [Chain→] nova-dev / nova-qa"))


@pytest.mark.parametrize("title", [
    "[Fork→] [Chain→] [Chain→] [Join→] nova-review+cso / nova-qa-extra",   # 다른 대상
    "[Chain→] nova-review / nova-qa",                                       # Fork 접두 아님(일반 순방향)
    "[Join→] nova-review+nova-cso / nova-qa",                               # 일반 경로 Join
    "",
])
def test_normal_path_qa_card_is_not_noop_branch(title):
    assert not E.is_noop_qa(_qa(title))


def test_other_assignee_is_never_noop_qa():
    assert not E.is_noop_qa(_qa("[Fork→] [Chain→] nova-dev / nova-qa", assignee="nova-dev"))


def test_flag_exists_and_can_be_turned_off():
    assert isinstance(E.NOOP_QA_ENABLED, bool)
    assert isinstance(E.NOOP_SKIP_ENABLED, bool)
