"""资料处理运行身份只绑定宿主已验证制品与唯一父工作。"""

from __future__ import annotations

import json
from dataclasses import replace

import pytest

from agent_contracts.knowledge.primitives import KnowledgeContractError
from knowledge_base.domain.build.build_broker import (
    ImportBuildOperationKindV1,
    ImportBuildWorkerInputV1,
    ImportPackageIdentityContextBindingV1,
)
from knowledge_base.domain.execution.local_launcher import OneShotDirectTaskTypeV1
from knowledge_base.domain.import_processing.document_processing_runtime import (
    DocumentProcessingArtifactIdentityV1,
    parse_document_processing_runtime_binding_v1,
)

_DIGEST_A = "sha256:" + "a" * 64
_DIGEST_B = "sha256:" + "b" * 64
_DIGEST_C = "sha256:" + "c" * 64
_DIGEST_D = "sha256:" + "d" * 64
_DIGEST_E = "sha256:" + "e" * 64
_INVOCATION_REF = "018f0a12-3456-7abc-8123-456789abcdef"
_OPERATION_REF = "018f0a12-3457-7abc-8123-456789abcdef"
_SPACE_REF = "018f0a12-3458-7abc-8123-456789abcdef"


def _task_input(*, operation_ref: str = _OPERATION_REF) -> ImportBuildWorkerInputV1:
    return ImportBuildWorkerInputV1(
        launcher_invocation_ref=_INVOCATION_REF,
        task_code=OneShotDirectTaskTypeV1.IMPORT_BUILD_WORKER,
        candidate_lock_digest=_DIGEST_A,
        version_manifest_digest=_DIGEST_B,
        host_boot_id="12345678-1234-4234-8234-123456789abc",
        preclaim_boottime_ns=100,
        profile_deadline_boottime_ns=300,
        operation_deadline_boottime_ns=200,
        operation_kind=ImportBuildOperationKindV1.IMPORT_PACKAGE_PROCESSING,
        authority_binding=ImportPackageIdentityContextBindingV1(
            operation_ref=operation_ref,
            space_ref=_SPACE_REF,
            manifest_digest=_DIGEST_C,
        ),
    )


def _artifacts() -> DocumentProcessingArtifactIdentityV1:
    return DocumentProcessingArtifactIdentityV1(
        project_binding_record_digest=_DIGEST_A,
        project_image_manifest_digest=_DIGEST_B,
        parser_binding_record_digest=_DIGEST_C,
        parser_image_manifest_digest=_DIGEST_D,
        parser_policy_digest=_DIGEST_E,
    )


def test_runtime_binding_round_trip_preserves_verified_artifact_sources() -> None:
    """验证运行绑定往返编码保留已验证制品的全部来源身份。"""
    task_input = _task_input()
    bound = _artifacts().bind(task_input)

    parsed = parse_document_processing_runtime_binding_v1(bound.canonical_bytes)
    parsed.require_task_input(task_input)

    assert parsed.classifier_identity_digest == _DIGEST_B
    assert parsed.parser_identity_digest == _DIGEST_D
    assert parsed.parser_policy_digest == _DIGEST_E

    for identity in (task_input, bound):
        with pytest.raises(KnowledgeContractError):
            replace(identity, schema_version=True)


def test_runtime_binding_rejects_noncanonical_or_tampered_bytes() -> None:
    """验证运行绑定拒绝非规范编码及被篡改的字节。"""
    bound = _artifacts().bind(_task_input())
    document = json.loads(bound.canonical_bytes)
    document["parser_policy_digest"] = _DIGEST_A

    with pytest.raises(KnowledgeContractError):
        parse_document_processing_runtime_binding_v1(
            json.dumps(document, separators=(",", ":"), sort_keys=True).encode()
        )


def test_runtime_binding_rejects_other_parent_operation() -> None:
    """验证运行绑定不能被另一个父操作复用。"""
    bound = _artifacts().bind(_task_input())
    other = _task_input(operation_ref="018f0a12-3459-7abc-8123-456789abcdef")

    with pytest.raises(KnowledgeContractError, match="父工作输入不一致"):
        bound.require_task_input(other)
