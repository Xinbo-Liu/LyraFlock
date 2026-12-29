"""校验本地知识库机器入口与交付源码职责一致。"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Final

from scripts.docs.knowledge_base.candidate.entrypoint_layout import (
    VERSION_BASELINE_FUNCTION,
    require_candidate_naming_profile,
    require_entrypoint_responsibility,
    require_module_responsibility,
)
from scripts.docs.knowledge_base.documents.markdown_syntax import markdown_code_references
from scripts.docs.knowledge_base.schema.primitives import KnowledgeContractError, require_mapping

_DELIVERY_PATH: Final[str] = "specifications/delivery_and_operations.md"


def validate_implementation_entrypoint_projection(
    root: Mapping[str, Any],
    owner_sources: Mapping[str, str],
) -> None:
    """把本地解析与结果核验入口反向核对到交付职责目录。

    参数:
        root（Mapping[str, Any]）表示完整候选机器锁。
        owner_sources（Mapping[str, str]）表示固定合同内 Markdown 路径到正文的映射。
    """

    delivery = owner_sources.get(_DELIVERY_PATH)
    if delivery is None:
        raise KnowledgeContractError("交付文档未纳入机器入口职责检查")
    document_version = root.get("document_version")
    profile = require_candidate_naming_profile(document_version)
    fixed = require_mapping(root.get("fixed_policies"), label="fixed_policies")
    baseline = require_mapping(fixed.get("version_baseline"), label="fixed_policies/version_baseline")
    task_result = require_mapping(
        fixed.get(profile.task_policy_key),
        label=f"fixed_policies/{profile.task_policy_key}",
    )
    baseline_path = require_entrypoint_responsibility(
        baseline.get("resolver_entrypoint"),
        expected_module=profile.version_baseline_module,
        expected_function=VERSION_BASELINE_FUNCTION,
        responsibility_module=profile.filesystem_adapter_module,
        label="version_baseline/resolver_entrypoint",
        implementation_module=profile.knowledge_implementation_module,
    )
    result_path = require_module_responsibility(
        task_result.get("independent_verifier_module"),
        expected_module=profile.task_verifier_module,
        responsibility_module=profile.control_application_module,
        label=f"{profile.task_policy_key}/independent_verifier_module",
        implementation_module=profile.knowledge_implementation_module,
    )
    prefix = profile.implementation_source_prefix
    expected = {path.as_posix().removeprefix(prefix) for path in (baseline_path, result_path)}
    if not expected.issubset(markdown_code_references(delivery)):
        raise KnowledgeContractError("交付文档缺少当前机器入口对应的源码职责路径")
    # 机器绑定已按职责模块严格校验。路径被重复引用或分段解释不等于存在第二个实现。
