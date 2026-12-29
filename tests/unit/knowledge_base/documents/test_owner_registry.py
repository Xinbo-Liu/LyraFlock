"""验证 owner 注册表的表格语法、唯一性与稳定机器绑定。"""

from __future__ import annotations

import pytest

from scripts.docs.knowledge_base.documents.owner_registry import (
    build_owner_anchor_targets,
    parse_contract_owner_registry,
    validate_machine_binding_ownership,
)
from scripts.docs.knowledge_base.schema.primitives import KnowledgeContractError


def _registry(rows: str) -> str:
    """构造不携带真实批准术语的最小 owner 表。"""

    return (
        "# 索引\n\n"
        "| 合同编号（`contract_id`） | 受保护术语（`protected_terms`） | "
        "唯一所有者锚点（`owner_anchor`） | 使用方（`consumers`） | 机器绑定（`machine_binding`） |\n"
        "| --- | --- | --- | --- | --- |\n"
        f"{rows}"
    )


def test_owner_registry_parses_dynamic_contracts_and_normalizes_targets() -> None:
    """合同与术语来自表格自身，检查器只建立唯一 owner 和版本根锚点。"""

    source = _registry(
        "| KB-ONE-001 | ExampleTerm | [所有者](runtime%2FREADME.md#%65xample) | 使用方 | "
        "`scripts.docs.knowledge_base.check_contracts:example_owner` |\n"
    )
    records = parse_contract_owner_registry(source)
    assert records[0].protected_terms == ("ExampleTerm",)
    assert build_owner_anchor_targets(records)["KB-ONE-001"] == frozenset(
        {"specifications/runtime/README.md#example"}
    )


@pytest.mark.parametrize(("links", "error"), (
    ("[所有者](#%FF)", "UTF-8"),
    ("[一](#%EF%BF%BD)<br>[二](./README.md#�)", "重复 owner_anchor"),
))
def test_owner_anchors_reject_invalid_encoding_and_duplicate_targets(links: str, error: str) -> None:
    """真实存在的替换字符锚点可用合法编码引用，非法字节和同一目标的重复登记均拒绝。"""
    records = parse_contract_owner_registry(_registry(
        f"| KB-ONE-001 | — | {links} | 使用方 | `scripts.docs.knowledge_base.check_contracts:example_owner` |\n"
    ))
    with pytest.raises(KnowledgeContractError, match=error):
        build_owner_anchor_targets(records, document_anchors={"specifications/README.md": frozenset({"�"})})


def test_owner_registry_accepts_em_dash_for_contract_without_machine_object() -> None:
    """没有独立命名机器对象的合同用中文破折号表达，而不是伪造抽象类型。"""

    source = _registry(
        "| KB-ONE-001 | — | [所有者](runtime/README.md#example) | 使用方 | "
        "`scripts.docs.knowledge_base.check_contracts:example_owner` |\n"
    )
    records = parse_contract_owner_registry(source)
    assert records[0].protected_terms == ()


@pytest.mark.parametrize(
    "rows",
    (
        "| KB-ONE-001 | SameTerm | [一](#one) | 使用方 | `scripts.docs.knowledge_base.check_contracts:one` |\n"
        "| KB-TWO-001 | SameTerm | [二](#two) | 使用方 | `scripts.docs.knowledge_base.check_contracts:two` |\n",
        "| KB-ONE-001 | ExampleTerm | [一](#one) | 使用方 | `../candidate-lock.json#/components/0` |\n",
        "| KB-ONE-001 | Bad-Term | [一](#one) | 使用方 | `scripts.docs.knowledge_base.check_contracts:one` |\n",
        "| KB-ONE-001 | ExampleTerm<br>— | [一](#one) | 使用方 | "
        "`scripts.docs.knowledge_base.check_contracts:one` |\n",
    ),
)
def test_owner_registry_rejects_duplicate_terms_numeric_pointers_and_bad_terms(rows: str) -> None:
    """跨 owner 重名、数字身份指针和不稳定术语均失败关闭。"""

    with pytest.raises(KnowledgeContractError):
        parse_contract_owner_registry(_registry(rows))


@pytest.mark.parametrize(
    "binding",
    (
        "scripts.docs.knowledge_base.check_contracts:shared_owner",
        "../candidate-lock.json#/fixed_policies/shared_policy",
    ),
)
def test_owner_registry_rejects_machine_binding_shared_by_multiple_owners(binding: str) -> None:
    """固定合同中的检查器 ID 与候选指针都必须唯一。"""

    rows = (
        f"| KB-ONE-001 | FirstTerm | [一](#one) | 使用方 | `{binding}` |\n"
        f"| KB-TWO-001 | SecondTerm | [二](#two) | 使用方 | `{binding}` |\n"
    )
    records = parse_contract_owner_registry(_registry(rows))
    with pytest.raises(KnowledgeContractError, match="machine_binding"):
        validate_machine_binding_ownership(records)
