"""把候选机器入口绑定到唯一知识库源码根和职责目录。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Final

from scripts.docs.knowledge_base.schema.primitives import (
    KnowledgeContractError,
    require_exact_version,
    require_nonempty_string,
)

VERSION_BASELINE_FUNCTION: Final[str] = "resolve_knowledge_contract_baseline_v1"


@dataclass(frozen=True, slots=True)
class CandidateNamingProfile:
    """保存固定合同的机器名、入口路径与 owner 对应值。"""

    knowledge_implementation_module: str
    task_policy_key: str
    task_schema_id: str
    temporary_task_result_key: str
    task_verifier_leaf: str
    import_processing_policy_key: str
    import_processing_start_free_memory_field: str
    processing_claim_expires_at_field: str
    processing_claim_ref_field: str
    binding_verification_policy_key: str
    generation_profile_source_field: str
    generation_profile_source_code: str
    runtime_baseline_field_prefix: str
    import_build_service_role: str
    catalog_deletion_function: str
    import_claim_function: str
    internal_import_claim_function: str | None
    import_claim_code: str
    rights_lookup_field: str
    rights_lookup_relation: str
    inbox_result_record_usage_code: str
    operation_outbox_role_code: str
    inbox_busy_reason_code: str
    model_result_profile_digest_field: str

    @property
    def filesystem_adapter_module(self) -> str:
        """返回当前本地文件适配模块。

        返回:
            str: 当前命名配置下文件系统适配包的完整 Python 模块名。
        """

        return f"{self.knowledge_implementation_module}.adapters.filesystem"

    @property
    def control_application_module(self) -> str:
        """返回当前控制面应用模块。

        返回:
            str: 当前命名配置下控制面应用包的完整 Python 模块名。
        """

        return f"{self.knowledge_implementation_module}.application.control"

    @property
    def version_baseline_module(self) -> str:
        """返回唯一知识合同基线解析模块。

        返回:
            str: 当前命名配置下知识合同基线解析器的完整 Python 模块名。
        """

        return f"{self.filesystem_adapter_module}.version_baseline"

    @property
    def version_baseline_entrypoint(self) -> str:
        """返回唯一知识合同基线解析入口。

        返回:
            str: 由模块名和固定函数名组成的 ``模块:函数`` 入口文本。
        """

        return f"{self.version_baseline_module}:{VERSION_BASELINE_FUNCTION}"

    @property
    def task_verifier_module(self) -> str:
        """返回生产者结果独立核验模块。

        返回:
            str: 当前命名配置下生产者结果独立核验器的完整 Python 模块名。
        """

        return f"{self.control_application_module}.{self.task_verifier_leaf}"

    @property
    def implementation_source_prefix(self) -> str:
        """返回职责文档使用的固定源码前缀。

        返回:
            str: 以斜杠结尾、可直接匹配 owner 源码路径的仓库相对前缀。
        """

        return f"src/{self.knowledge_implementation_module.replace('.', '/')}/"

_CURRENT_NAMING_PROFILE: Final = CandidateNamingProfile(
    knowledge_implementation_module="knowledge_base",
    task_policy_key="task_result",
    task_schema_id="OneShotTaskResultV1",
    temporary_task_result_key="temporary_task_result",
    task_verifier_leaf="producer_result_verification",
    import_processing_policy_key="import_package_processing",
    import_processing_start_free_memory_field="import_package_processing_start_free_memory_gib",
    processing_claim_expires_at_field="processing_claim_expires_at",
    processing_claim_ref_field="processing_claim_ref",
    binding_verification_policy_key="binding_verification_record",
    generation_profile_source_field="generation_profile_verification_record_source_code",
    generation_profile_source_code="current_verified_binding_record_digest",
    runtime_baseline_field_prefix="runtime_version_baseline_record",
    import_build_service_role="kb_import_build_service",
    catalog_deletion_function="kb_catalog.process_catalog_deletion_v1",
    import_claim_function="kb_control.claim_import_package",
    internal_import_claim_function="kb_catalog.begin_import_package_processing",
    import_claim_code=(
        "outer_validates_operation_space_and_manifest_then_internal_serializes_"
        "stale_claim_expiry_and_processing_row_creation"
    ),
    rights_lookup_field="lookup_relation",
    rights_lookup_relation="kb_catalog.query_evidence_metadata_v1",
    inbox_result_record_usage_code="result_record_bytes",
    operation_outbox_role_code="dispatch_and_result_record_only",
    inbox_busy_reason_code="import_package_processing_inbox_busy",
    model_result_profile_digest_field="generation_profile_verification_record_digest",
)


def require_candidate_naming_profile(document_version: object) -> CandidateNamingProfile:
    """返回固定合同的唯一命名配置。

    这里只核精确版本形状，机器命名不随合同版本变化。候选与当前发布版本的一致性由
    ``filesystem_snapshot`` 的合同基线核验，不建立版本到目录或机器名的第二份路由。

    参数:
        document_version（object）表示候选锁声称使用的知识库文档版本。

    返回:
        CandidateNamingProfile: 与固定合同绑定的不可变命名配置。
    """

    require_exact_version(document_version, label="document_version")
    return _CURRENT_NAMING_PROFILE


def current_candidate_naming_profile_v1() -> CandidateNamingProfile:
    """返回当前固定机器命名，供没有版本选择职责的任务结果校验消费。"""
    return _CURRENT_NAMING_PROFILE


_PYTHON_MODULE = re.compile(r"[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)+")
_PYTHON_FUNCTION = re.compile(r"[a-z][a-z0-9_]*")


def _source_path(module: str) -> PurePosixPath:
    """把受控 Python 模块名确定性映射为 ``src`` 下的源码文件。"""

    if _PYTHON_MODULE.fullmatch(module) is None:
        raise KnowledgeContractError("知识库目标模块必须是小写、点分隔的 Python 模块名")
    return PurePosixPath("src", *module.split(".")).with_suffix(".py")


def require_module_responsibility(
    value: object,
    *,
    expected_module: str,
    responsibility_module: str,
    label: str,
    implementation_module: str,
) -> PurePosixPath:
    """要求目标模块落入唯一知识库实现根内的指定职责目录。

    参数:
        value（object）表示候选锁声明的目标模块。
        expected_module（str）表示该合同唯一允许的完整模块名。
        responsibility_module（str）表示负责该行为的最窄模块目录。
        label（str）表示错误消息中的候选字段位置。
        implementation_module（str）表示所有合法模块必须落入的唯一知识库实现根。

    返回:
        PurePosixPath: 从模块名确定性推导出的仓库相对源码文件。
    """

    module = require_nonempty_string(value, label=label)
    source_path = _source_path(module)
    implementation_root = PurePosixPath("src", *implementation_module.split("."))
    responsibility_root = PurePosixPath("src", *responsibility_module.split("."))
    expected_path = _source_path(expected_module)
    if (
        module != expected_module
        or not source_path.is_relative_to(implementation_root)
        or not source_path.is_relative_to(responsibility_root)
        or source_path != expected_path
    ):
        raise KnowledgeContractError(
            f"{label} 必须唯一映射到职责目录 {responsibility_root.as_posix()} 下的 {expected_path.name}"
        )
    return source_path


def require_entrypoint_responsibility(
    value: object,
    *,
    expected_module: str,
    expected_function: str,
    responsibility_module: str,
    label: str,
    implementation_module: str,
) -> PurePosixPath:
    """要求 ``模块:函数`` 入口映射到指定职责目录中的唯一源码文件。

    参数:
        value（object）表示候选锁声明的完整 Python 入口。
        expected_module（str）表示唯一允许的模块名。
        expected_function（str）表示唯一允许的函数名。
        responsibility_module（str）表示该入口所属的最窄职责目录。
        label（str）表示错误消息中的候选字段位置。
        implementation_module（str）表示所有合法入口必须落入的唯一知识库实现根。

    返回:
        PurePosixPath: 通过检查的仓库相对源码文件。
    """

    entrypoint = require_nonempty_string(value, label=label)
    parts = entrypoint.split(":")
    if len(parts) != 2 or _PYTHON_FUNCTION.fullmatch(parts[1]) is None or parts[1] != expected_function:
        raise KnowledgeContractError(f"{label} 必须是固定模块和固定函数组成的唯一 Python 入口")
    return require_module_responsibility(
        parts[0],
        expected_module=expected_module,
        responsibility_module=responsibility_module,
        label=label,
        implementation_module=implementation_module,
    )
