"""定义宿主已验证制品到单次资料处理父工作的运行身份。"""

from __future__ import annotations

import hmac
import re
from dataclasses import dataclass, field
from hashlib import sha256
from typing import Final

from agent_contracts.knowledge.primitives import (
    KnowledgeContractError,
    canonical_json_bytes_v1,
    decode_canonical_json_object_v1,
    require_uuidv7_v1,
)
from knowledge_base.domain.build.build_broker import (
    ImportBuildOperationKindV1,
    ImportBuildWorkerInputV1,
    ImportPackageIdentityContextBindingV1,
)

__all__ = [
    "DocumentProcessingArtifactIdentityV1",
    "DocumentProcessingRuntimeBindingV1",
    "parse_document_processing_runtime_binding_v1",
]

_SCHEMA_VERSION: Final[int] = 1
_PROJECT_BINDING_ID: Final[str] = "knowledge-project-service-image-digest"
_PARSER_BINDING_ID: Final[str] = "docling-worker-image-digest"
_DIGEST: Final[re.Pattern[str]] = re.compile(r"sha256:[0-9a-f]{64}")
_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "schema_version",
        "launcher_invocation_ref",
        "operation_ref",
        "parent_input_digest",
        "candidate_lock_digest",
        "version_manifest_digest",
        "project_binding_id",
        "project_binding_record_digest",
        "classifier_identity_digest",
        "parser_binding_id",
        "parser_binding_record_digest",
        "parser_identity_digest",
        "parser_policy_digest",
        "runtime_binding_digest",
    }
)


@dataclass(frozen=True, slots=True)
class DocumentProcessingArtifactIdentityV1:
    """保存本次 launcher 已接受的项目镜像与 Docling 制品事实。"""

    project_binding_record_digest: str
    project_image_manifest_digest: str
    parser_binding_record_digest: str
    parser_image_manifest_digest: str
    parser_policy_digest: str

    def __post_init__(self) -> None:
        """拒绝缺失或非规范的运行制品摘要。"""

        for name in (
            "project_binding_record_digest",
            "project_image_manifest_digest",
            "parser_binding_record_digest",
            "parser_image_manifest_digest",
            "parser_policy_digest",
        ):
            _require_digest(getattr(self, name), field_name=name)

    def bind(self, task_input: ImportBuildWorkerInputV1) -> DocumentProcessingRuntimeBindingV1:
        """把已验证制品绑定到唯一资料处理父工作输入。

        参数:
            task_input（ImportBuildWorkerInputV1）表示经身份摘要绑定、交给一次性工作者的输入记录。

        返回:
            DocumentProcessingRuntimeBindingV1: 返回同时绑定父工作、分类器、解析器和策略身份的运行记录。
        """

        if (
            not isinstance(task_input, ImportBuildWorkerInputV1)
            or task_input.operation_kind is not ImportBuildOperationKindV1.IMPORT_PACKAGE_PROCESSING
            or not isinstance(task_input.authority_binding, ImportPackageIdentityContextBindingV1)
        ):
            raise KnowledgeContractError("资料处理运行制品只能绑定导入包父工作")
        return DocumentProcessingRuntimeBindingV1(
            launcher_invocation_ref=task_input.launcher_invocation_ref,
            operation_ref=task_input.authority_binding.operation_ref,
            parent_input_digest=task_input.input_digest,
            candidate_lock_digest=task_input.candidate_lock_digest,
            version_manifest_digest=task_input.version_manifest_digest,
            project_binding_record_digest=self.project_binding_record_digest,
            classifier_identity_digest=self.project_image_manifest_digest,
            parser_binding_record_digest=self.parser_binding_record_digest,
            parser_identity_digest=self.parser_image_manifest_digest,
            parser_policy_digest=self.parser_policy_digest,
        )


@dataclass(frozen=True, slots=True)
class DocumentProcessingRuntimeBindingV1:
    """父容器只读文件中绑定任务、版本、两份验证记录和三项制品身份。"""

    launcher_invocation_ref: str
    operation_ref: str
    parent_input_digest: str
    candidate_lock_digest: str
    version_manifest_digest: str
    project_binding_record_digest: str
    classifier_identity_digest: str
    parser_binding_record_digest: str
    parser_identity_digest: str
    parser_policy_digest: str
    schema_version: int = _SCHEMA_VERSION
    _canonical_bytes: bytes = field(init=False, repr=False)
    _runtime_binding_digest: str = field(init=False, repr=False)

    def __post_init__(self) -> None:
        """形成带自摘要的规范 JSON，防止父工作接收拼接身份。"""

        require_uuidv7_v1(self.launcher_invocation_ref, field_name="launcher_invocation_ref")
        require_uuidv7_v1(self.operation_ref, field_name="operation_ref")
        for name in (
            "parent_input_digest",
            "candidate_lock_digest",
            "version_manifest_digest",
            "project_binding_record_digest",
            "classifier_identity_digest",
            "parser_binding_record_digest",
            "parser_identity_digest",
            "parser_policy_digest",
        ):
            _require_digest(getattr(self, name), field_name=name)
        _require_schema_version(self.schema_version)
        body = self._body()
        digest = "sha256:" + sha256(canonical_json_bytes_v1(body)).hexdigest()
        canonical = canonical_json_bytes_v1({**body, "runtime_binding_digest": digest})
        object.__setattr__(self, "_runtime_binding_digest", digest)
        object.__setattr__(self, "_canonical_bytes", canonical)

    @property
    def canonical_bytes(self) -> bytes:
        """返回父容器固定挂载所使用的规范字节。

        返回:
            bytes: 返回字段顺序稳定、可直接参与摘要计算的规范字节。
        """

        return self._canonical_bytes

    @property
    def runtime_binding_digest(self) -> str:
        """返回覆盖任务、版本与两份验证记录的自摘要。

        返回:
            str: 返回运行绑定记录的 SHA-256 身份摘要。
        """

        return self._runtime_binding_digest

    def require_task_input(self, task_input: ImportBuildWorkerInputV1) -> None:
        """在使用任何数据库、导入箱或内容代理前重证父工作身份。

        参数:
            task_input（ImportBuildWorkerInputV1）表示经身份摘要绑定、交给一次性工作者的输入记录。
        """

        binding = task_input.authority_binding if isinstance(task_input, ImportBuildWorkerInputV1) else None
        if not (
            isinstance(binding, ImportPackageIdentityContextBindingV1)
            and task_input.operation_kind is ImportBuildOperationKindV1.IMPORT_PACKAGE_PROCESSING
            and self.launcher_invocation_ref == task_input.launcher_invocation_ref
            and self.operation_ref == binding.operation_ref
            and hmac.compare_digest(self.parent_input_digest, task_input.input_digest)
            and hmac.compare_digest(self.candidate_lock_digest, task_input.candidate_lock_digest)
            and hmac.compare_digest(self.version_manifest_digest, task_input.version_manifest_digest)
        ):
            raise KnowledgeContractError("资料处理运行身份与父工作输入不一致")

    def _body(self) -> dict[str, object]:
        return {
            "schema_version": self.schema_version,
            "launcher_invocation_ref": self.launcher_invocation_ref,
            "operation_ref": self.operation_ref,
            "parent_input_digest": self.parent_input_digest,
            "candidate_lock_digest": self.candidate_lock_digest,
            "version_manifest_digest": self.version_manifest_digest,
            "project_binding_id": _PROJECT_BINDING_ID,
            "project_binding_record_digest": self.project_binding_record_digest,
            "classifier_identity_digest": self.classifier_identity_digest,
            "parser_binding_id": _PARSER_BINDING_ID,
            "parser_binding_record_digest": self.parser_binding_record_digest,
            "parser_identity_digest": self.parser_identity_digest,
            "parser_policy_digest": self.parser_policy_digest,
        }


def parse_document_processing_runtime_binding_v1(payload: bytes) -> DocumentProcessingRuntimeBindingV1:
    """严格解析宿主生成的单次资料处理运行身份文件。

    参数:
        payload（bytes）表示待解析、规范化并做字段闭包校验的原始载荷。

    返回:
        DocumentProcessingRuntimeBindingV1: 返回通过任务、分类器、解析器和策略摘要交叉校验的运行绑定。
    """

    document = decode_canonical_json_object_v1(payload, field_name="document_processing_runtime_binding")
    if set(document) != _FIELDS:
        raise KnowledgeContractError("资料处理运行身份字段不一致")
    if (
        document.get("project_binding_id") != _PROJECT_BINDING_ID
        or document.get("parser_binding_id") != _PARSER_BINDING_ID
    ):
        raise KnowledgeContractError("资料处理运行身份 binding 无效")
    expected_digest = _require_digest(document.get("runtime_binding_digest"), field_name="runtime_binding_digest")
    value = DocumentProcessingRuntimeBindingV1(
        launcher_invocation_ref=_require_text(document.get("launcher_invocation_ref"), "launcher_invocation_ref"),
        operation_ref=_require_text(document.get("operation_ref"), "operation_ref"),
        parent_input_digest=_require_text(document.get("parent_input_digest"), "parent_input_digest"),
        candidate_lock_digest=_require_text(document.get("candidate_lock_digest"), "candidate_lock_digest"),
        version_manifest_digest=_require_text(document.get("version_manifest_digest"), "version_manifest_digest"),
        project_binding_record_digest=_require_text(
            document.get("project_binding_record_digest"),
            "project_binding_record_digest",
        ),
        classifier_identity_digest=_require_text(
            document.get("classifier_identity_digest"),
            "classifier_identity_digest",
        ),
        parser_binding_record_digest=_require_text(
            document.get("parser_binding_record_digest"),
            "parser_binding_record_digest",
        ),
        parser_identity_digest=_require_text(document.get("parser_identity_digest"), "parser_identity_digest"),
        parser_policy_digest=_require_text(document.get("parser_policy_digest"), "parser_policy_digest"),
        schema_version=_require_schema_version(document.get("schema_version")),
    )
    if not hmac.compare_digest(value.runtime_binding_digest, expected_digest) or not hmac.compare_digest(
        value.canonical_bytes,
        payload,
    ):
        raise KnowledgeContractError("资料处理运行身份摘要或规范字节无效")
    return value


def _require_digest(value: object, *, field_name: str) -> str:
    if not isinstance(value, str) or _DIGEST.fullmatch(value) is None:
        raise KnowledgeContractError(f"{field_name} 必须为规范 SHA-256")
    return value


def _require_text(value: object, field_name: str) -> str:
    if not isinstance(value, str):
        raise KnowledgeContractError(f"{field_name} 必须为字符串")
    return value


def _require_schema_version(value: object) -> int:
    if type(value) is not int or value != _SCHEMA_VERSION:
        raise KnowledgeContractError("资料处理运行身份版本无效")
    return value
