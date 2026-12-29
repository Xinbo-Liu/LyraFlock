"""验证当前入口、权限与机器定义；不通过固定句式或重复字段清单判断业务正确性。"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from scripts.docs.knowledge_base.candidate.owner_machine_projection import (
    validate_owner_machine_projection,
)
from scripts.docs.knowledge_base.schema.primitives import KnowledgeContractError

OwnerMutation = Callable[[dict[str, Any], dict[str, str]], None]


def _replace_once(sources: dict[str, str], path: str, old: str, new: str) -> None:
    """精确替换 owner 正文中的一个事实，避免测试依赖行号。"""

    source = sources[path]
    if source.count(old) != 1:
        raise AssertionError(f"测试夹具要求 {path} 中恰有一个目标片段: {old}")
    sources[path] = source.replace(old, new)


def test_real_owner_machine_projection_closes(
    candidate_document: dict[str, Any],
    owner_sources: dict[str, str],
) -> None:
    """真实 owner 文档逐项投影当前机器锁关键合同。"""

    validate_owner_machine_projection(candidate_document, owner_sources)


def test_unrelated_missing_document_does_not_skip_existing_owner_checks(
    candidate_document: dict[str, Any], owner_sources: dict[str, str],
) -> None:
    """不消费的文档缺席不影响当前引用检查，也不能让错误引用绕过核验。"""
    owner_sources.pop("specifications/evaluation.md")
    validate_owner_machine_projection(candidate_document, owner_sources)
    path = "specifications/control_plane.md"
    owner_sources[path] = owner_sources[path].replace("`OneShotTaskResultV1`", "`UnknownTaskResultV1`")
    with pytest.raises(KnowledgeContractError, match="一次性任务结果"):
        validate_owner_machine_projection(candidate_document, owner_sources)


@pytest.mark.parametrize(
    ("path", "reference"),
    (
        ("specifications/delivery_and_operations.md", "adapters/filesystem/version_baseline.py"),
        ("specifications/control_plane.md", "knowledge_build_input_v4"),
    ),
)
def test_inert_examples_cannot_supply_missing_current_references(
    path: str, reference: str, candidate_document: dict[str, Any], owner_sources: dict[str, str],
) -> None:
    """旧路径或摘要域的反例可以保留，但不能充当已删除的当前说明。"""
    assert f"`{reference}`" in owner_sources[path]
    owner_sources[path] = owner_sources[path].replace(f"`{reference}`", "`unrelated_reference`")
    owner_sources[path] += f"\n```text\n`{reference}`\n```\n\n<!-- `{reference}` -->\n"
    with pytest.raises(KnowledgeContractError):
        validate_owner_machine_projection(candidate_document, owner_sources)


def test_current_application_reference_cannot_be_replaced_by_historical_quotation(
    candidate_document: dict[str, Any], owner_sources: dict[str, str],
) -> None:
    """当前方法必须有实际说明；历史引文不能替代已经删除的当前引用。"""
    path = "specifications/query_and_answers.md"
    current_method = "`agent_runtime.ports.ModelPort.generate_turn`"
    assert current_method in owner_sources[path]
    owner_sources[path] = owner_sources[path].replace(
        current_method, "`agent_runtime.ports.ModelPort.other_generate_turn`",
    )
    owner_sources[path] += f"\n> 历史使用 {current_method}。\n"
    with pytest.raises(KnowledgeContractError, match="运行时应用边界缺少当前定义的引用"):
        validate_owner_machine_projection(candidate_document, owner_sources)


def test_application_method_reference_accepts_its_owner_and_rejects_another_owner(
    candidate_document: dict[str, Any], owner_sources: dict[str, str],
) -> None:
    """同一方法可分开说明或使用准确限定名，其他所有者的同名方法不能替代。

    参数:
        candidate_document（dict[str, Any]）表示当前候选的独立内存副本。
        owner_sources（dict[str, str]）表示当前职责说明的独立文本副本。
    """
    path = "specifications/query_and_answers.md"
    standalone = "`authorize`"
    qualified = "`TaskKnowledgeAuthorization.authorize`"
    assert standalone in owner_sources[path]
    validate_owner_machine_projection(candidate_document, owner_sources)
    owner_sources[path] = owner_sources[path].replace(standalone, qualified)
    validate_owner_machine_projection(candidate_document, owner_sources)
    owner_sources[path] = owner_sources[path].replace(qualified, "`OtherAuthorization.authorize`")
    with pytest.raises(KnowledgeContractError, match="运行时应用边界缺少当前定义的引用"):
        validate_owner_machine_projection(candidate_document, owner_sources)


def _mutate_task_schema(document: dict[str, Any], sources: dict[str, str]) -> None:
    del document
    _replace_once(
        sources,
        "specifications/control_plane.md",
        "`OneShotTaskResultV1`",
        "`UnknownTaskResultV1`",
    )


def _mutate_entrypoint_source_path(document: dict[str, Any], sources: dict[str, str]) -> None:
    """把版本解析器投影移出文件适配职责。"""

    del document
    _replace_once(
        sources,
        "specifications/delivery_and_operations.md",
        "`adapters/filesystem/version_baseline.py`",
        "`safe_upstream/knowledge_base/version_baseline.py`",
    )


def test_entrypoint_explanations_may_repeat_paths_and_use_separate_paragraphs(
    candidate_document: dict[str, Any], owner_sources: dict[str, str],
) -> None:
    """段落调整和准确历史引文不改变机器锁中的唯一实际入口。"""
    path = "specifications/delivery_and_operations.md"
    owner_sources[path] = owner_sources[path].replace(
        "一次性任务结果的独立核验入口固定为", "\n\n一次性任务结果的独立核验入口固定为",
    )
    owner_sources[path] += (
        "\n再次说明 `adapters/filesystem/version_baseline.py` 的输入变化行为。\n\n"
        "> 历史路径为 `safe_upstream.knowledge_base.version_baseline`，当前入口见原机器绑定。\n"
    )
    validate_owner_machine_projection(candidate_document, owner_sources)


def _mutate_retention_uid(document: dict[str, Any], sources: dict[str, str]) -> None:
    del document
    path = "specifications/delivery_and_operations.md"
    sources[path] = sources[path].replace("`10024:10024`", "`10026:10026`")


def _mutate_qdrant_snapshot_secret(document: dict[str, Any], sources: dict[str, str]) -> None:
    del document
    path = "specifications/delivery_and_operations.md"
    sources[path] = sources[path].replace("`qdrant_snapshot_jwt`", "`qdrant_management_api_key`")


def _mutate_postgres_migration_secret(document: dict[str, Any], sources: dict[str, str]) -> None:
    del document
    path = "specifications/delivery_and_operations.md"
    sources[path] = sources[path].replace("`postgres_migrator_credentials`", "`postgres_query_reader_credentials`")


@pytest.mark.parametrize(
    "mutation",
    (
        _mutate_task_schema,
        _mutate_entrypoint_source_path,
        _mutate_retention_uid,
        _mutate_qdrant_snapshot_secret,
        _mutate_postgres_migration_secret,
    ),
    ids=lambda mutation: mutation.__name__.removeprefix("_mutate_"),
)
def test_owner_machine_projection_mutations_fail(
    mutation: OwnerMutation,
    candidate_document: dict[str, Any],
    owner_sources: dict[str, str],
) -> None:
    """任务类型、入口或凭据说明与机器合同不一致时拒绝。"""

    mutation(candidate_document, owner_sources)
    with pytest.raises(KnowledgeContractError):
        validate_owner_machine_projection(candidate_document, owner_sources)


@pytest.mark.parametrize("mutation", ("component", "sibling", "missing", "malformed"))
def test_hnsw_parameter_source_rejects_incorrect_or_ambiguous_owner_reference(
    mutation: str,
    candidate_document: dict[str, Any],
    owner_sources: dict[str, str],
) -> None:
    """存在的组件节点也不能冒充参数策略，缺失或并列来源同样必须拒绝。"""

    path = "specifications/query_and_answers.md"
    pointer = "#/fixed_policies/retrieval/qdrant/hnsw"
    hnsw_parent = candidate_document["fixed_policies"]["retrieval"]["qdrant"]
    if mutation == "component":
        _replace_once(owner_sources, path, pointer, "/components/qdrant-retrieval-1.20.0")
    elif mutation == "sibling":
        _replace_once(owner_sources, path, pointer, "#/fixed_policies/retrieval/qdrant/dense_vector")
    elif mutation == "missing":
        hnsw_parent.pop("hnsw")
    elif mutation == "malformed":
        hnsw_parent["hnsw"] = []

    with pytest.raises(KnowledgeContractError):
        validate_owner_machine_projection(candidate_document, owner_sources)


def test_hnsw_owner_reference_does_not_copy_parameter_values(
    candidate_document: dict[str, Any],
    owner_sources: dict[str, str],
) -> None:
    """来源检查只验证引用关系；参数值由机器合同校验负责，不在正文校验复制。"""

    candidate_document["fixed_policies"]["retrieval"]["qdrant"]["hnsw"]["query_ef"] += 1
    validate_owner_machine_projection(candidate_document, owner_sources)


def test_document_references_allow_repetition_and_explanatory_layout(
    candidate_document: dict[str, Any], owner_sources: dict[str, str],
) -> None:
    """文档可以调整句式、拆分当前引用或并列解释组件，机器定义仍在原所有者核对。"""
    runtime = "specifications/query_and_answers.md"
    pointer = "#/fixed_policies/retrieval/qdrant/hnsw"
    owner_sources[runtime] += f"\n参数仍读取 `{pointer}`，组件说明见 `/components/qdrant-retrieval-1.20.0`。\n"
    delivery = "specifications/delivery_and_operations.md"
    owner_sources[delivery] = owner_sources[delivery].replace("空数据库只能按以下顺序初始化：", "空库的安装步骤如下：")
    owner_sources[delivery] = owner_sources[delivery].replace(
        "JWT `qdrant_snapshot_jwt`", "JWT 凭据见下述引用。\n\n`qdrant_snapshot_jwt`",
    )
    validate_owner_machine_projection(candidate_document, owner_sources)
