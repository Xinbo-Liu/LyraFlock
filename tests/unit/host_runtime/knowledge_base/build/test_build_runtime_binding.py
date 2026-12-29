"""生产构建运行器必须与 broker 密封的任务权限保持同一身份。"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime

import pytest

from knowledge_base.adapters import build_runtime
from knowledge_base.adapters.build_runtime import ProductionKnowledgeVersionBuildRunnerProviderV1
from knowledge_base.adapters.embedding_instance import installed_embedding_profile_v1
from knowledge_base.adapters.query.tokenizer_runtime_binding import tokenizer_binding_from_candidate_v1
from knowledge_base.domain.build.build_broker import (
    ImportBuildOperationKindV1,
    ImportBuildWorkerInputV1,
    ImportPackageIdentityContextBindingV1,
    KnowledgeBuildIdentityContextBindingV1,
)
from knowledge_base.domain.execution.local_launcher import OneShotDirectTaskTypeV1
from knowledge_base.domain.governance.outbox import QdrantControlActionV1
from scripts.common.repository_layout import REPOSITORY_ROOT

_OPERATION_REF = "01890f3a-7c00-7000-8000-000000000101"
_SPACE_REF = "01890f3a-7c00-7000-8000-000000000102"
_VERSION_REF = "01890f3a-7c00-7000-8000-000000000103"
_ATTEMPT_REF = "01890f3a-7c00-7000-8000-000000000104"
_OTHER_ATTEMPT_REF = "01890f3a-7c00-7000-8000-000000000105"
_WRITER_REF = "01890f3a-7c00-7000-8000-000000000106"
_COLLECTION_TASK_REF = "01890f3a-7c00-7000-8000-000000000107"
_CREDENTIAL_TASK_REF = "01890f3a-7c00-7000-8000-000000000108"
_LAUNCHER_REF = "01890f3a-7c00-7000-8000-000000000109"
_WORKER_REF = "01890f3a-7c00-7000-8000-00000000010a"
_HOST_BOOT_ID = "00000000-0000-4000-8000-000000000002"


def _build_binding(*, attempt_ref: str = _ATTEMPT_REF) -> KnowledgeBuildIdentityContextBindingV1:
    return KnowledgeBuildIdentityContextBindingV1(
        operation_ref=_OPERATION_REF,
        space_ref=_SPACE_REF,
        knowledge_version_ref=_VERSION_REF,
        attempt_ref=attempt_ref,
        source_snapshot_ref="sha256:" + "1" * 64,
        build_input_digest="sha256:" + "2" * 64,
        built_access_revision=1,
        collection_ref=f"kb_{_SPACE_REF.replace('-', '')}_{attempt_ref.replace('-', '')}",
        writer_credential_ref=_WRITER_REF,
        credential_expires_at=datetime(2030, 1, 1, tzinfo=UTC),
        qdrant_setup_tasks={
            QdrantControlActionV1.BUILD_COLLECTION_CREATE.value: _COLLECTION_TASK_REF,
            QdrantControlActionV1.WRITER_CREDENTIAL_ISSUE.value: _CREDENTIAL_TASK_REF,
        },
    )


def _worker_input(
    *,
    binding: ImportPackageIdentityContextBindingV1 | KnowledgeBuildIdentityContextBindingV1,
    operation_kind: ImportBuildOperationKindV1,
) -> ImportBuildWorkerInputV1:
    return ImportBuildWorkerInputV1(
        launcher_invocation_ref=_LAUNCHER_REF,
        task_code=OneShotDirectTaskTypeV1.IMPORT_BUILD_WORKER,
        candidate_lock_digest="sha256:" + "3" * 64,
        version_manifest_digest="sha256:" + "4" * 64,
        host_boot_id=_HOST_BOOT_ID,
        preclaim_boottime_ns=100,
        profile_deadline_boottime_ns=2_000,
        operation_deadline_boottime_ns=1_000,
        operation_kind=operation_kind,
        authority_binding=binding,
    )


def test_provider_rejects_import_task_before_loading_build_runtime_bindings() -> None:
    task_input = _worker_input(
        binding=ImportPackageIdentityContextBindingV1(
            operation_ref=_OPERATION_REF,
            space_ref=_SPACE_REF,
            manifest_digest="sha256:" + "5" * 64,
        ),
        operation_kind=ImportBuildOperationKindV1.IMPORT_PACKAGE_PROCESSING,
    )

    with pytest.raises(TypeError, match="knowledge_version_build_task_input_invalid"):
        ProductionKnowledgeVersionBuildRunnerProviderV1(task_input=task_input, profile_digest=b"p" * 32,
                                                       boottime_ns=lambda: 500)


def test_provider_rejects_authority_not_bound_to_sealed_task(monkeypatch: pytest.MonkeyPatch) -> None:
    binding = _build_binding()
    task_input = _worker_input(
        binding=binding,
        operation_kind=ImportBuildOperationKindV1.KNOWLEDGE_VERSION_BUILD,
    )
    monkeypatch.setattr(build_runtime, "read_knowledge_service_endpoints_binding_v1", lambda _task: object())
    candidate = json.loads((REPOSITORY_ROOT / "docs/knowledge_base/contract/candidate-lock.json").read_bytes())
    tokenizer = tokenizer_binding_from_candidate_v1(candidate)
    digest = bytes.fromhex(installed_embedding_profile_v1().vector_profile_digest[7:])
    monkeypatch.setattr(build_runtime, "read_tokenizer_runtime_binding_v1", lambda _task: tokenizer)
    provider = ProductionKnowledgeVersionBuildRunnerProviderV1(task_input=task_input, profile_digest=digest,
                                                               boottime_ns=lambda: 500)

    mismatched = _build_binding(attempt_ref=_OTHER_ATTEMPT_REF)

    async def open_mismatched_runner() -> None:
        async with provider.open_runner(authority_binding=mismatched, worker_start_ref=_WORKER_REF):
            raise AssertionError("mismatched authority must not open a build runner")

    with pytest.raises(TypeError, match="knowledge_version_build_authority_binding_invalid"):
        asyncio.run(open_mismatched_runner())
