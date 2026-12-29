"""知识版本构建工作器必须沿用 broker 密封的绝对截止。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime

import pytest

from knowledge_base.application.build.operation_runner import (
    KnowledgeVersionBuildProcessingError,
    KnowledgeVersionBuildWorkerServiceV1,
)
from knowledge_base.application.build.vector_index_attempt import (
    BuildAttemptRunRequestV1,
    VectorIndexBuildAttemptRevokeRequestedV1,
)
from knowledge_base.domain.build.build_broker import (
    ImportBuildOperationKindV1,
    ImportBuildWorkerInputV1,
    KnowledgeBuildIdentityContextBindingV1,
)
from knowledge_base.domain.execution.local_launcher import OneShotDirectTaskTypeV1
from knowledge_base.domain.governance.outbox import QdrantControlActionV1

_OPERATION_REF = "01890f3a-7c00-7000-8000-000000000001"
_SPACE_REF = "01890f3a-7c00-7000-8000-000000000002"
_VERSION_REF = "01890f3a-7c00-7000-8000-000000000003"
_ATTEMPT_REF = "01890f3a-7c00-7000-8000-000000000004"
_WRITER_REF = "01890f3a-7c00-7000-8000-000000000005"
_COLLECTION_TASK_REF = "01890f3a-7c00-7000-8000-000000000006"
_CREDENTIAL_TASK_REF = "01890f3a-7c00-7000-8000-000000000007"
_LAUNCHER_REF = "01890f3a-7c00-7000-8000-000000000008"
_WORKER_REF = "01890f3a-7c00-7000-8000-000000000009"
_HOST_BOOT_ID = "00000000-0000-4000-8000-000000000001"


class _StopAfterRequest(RuntimeError):
    """让测试在 runner 收到请求后停止，避免构造无关的完整构建结果。"""


class _CapturingRunner:
    def __init__(self) -> None:
        self.request: BuildAttemptRunRequestV1 | None = None

    async def run(
        self,
        request: BuildAttemptRunRequestV1,
    ) -> VectorIndexBuildAttemptRevokeRequestedV1:
        self.request = request
        raise _StopAfterRequest


class _CapturingProvider:
    def __init__(self, runner: _CapturingRunner) -> None:
        self.runner = runner
        self.open_count = 0

    @asynccontextmanager
    async def open_runner(
        self,
        *,
        authority_binding: KnowledgeBuildIdentityContextBindingV1,
        worker_start_ref: str,
    ) -> AsyncIterator[_CapturingRunner]:
        assert authority_binding.operation_ref == _OPERATION_REF
        assert worker_start_ref == _WORKER_REF
        self.open_count += 1
        yield self.runner


def _task_input(*, operation_deadline_boottime_ns: int) -> ImportBuildWorkerInputV1:
    binding = KnowledgeBuildIdentityContextBindingV1(
        operation_ref=_OPERATION_REF,
        space_ref=_SPACE_REF,
        knowledge_version_ref=_VERSION_REF,
        attempt_ref=_ATTEMPT_REF,
        source_snapshot_ref="sha256:" + "1" * 64,
        build_input_digest="sha256:" + "2" * 64,
        built_access_revision=1,
        collection_ref=f"kb_{_SPACE_REF.replace('-', '')}_{_ATTEMPT_REF.replace('-', '')}",
        writer_credential_ref=_WRITER_REF,
        credential_expires_at=datetime(2030, 1, 1, tzinfo=UTC),
        qdrant_setup_tasks={
            QdrantControlActionV1.BUILD_COLLECTION_CREATE.value: _COLLECTION_TASK_REF,
            QdrantControlActionV1.WRITER_CREDENTIAL_ISSUE.value: _CREDENTIAL_TASK_REF,
        },
    )
    return ImportBuildWorkerInputV1(
        launcher_invocation_ref=_LAUNCHER_REF,
        task_code=OneShotDirectTaskTypeV1.IMPORT_BUILD_WORKER,
        candidate_lock_digest="sha256:" + "3" * 64,
        version_manifest_digest="sha256:" + "4" * 64,
        host_boot_id=_HOST_BOOT_ID,
        preclaim_boottime_ns=100,
        profile_deadline_boottime_ns=2_000,
        operation_deadline_boottime_ns=operation_deadline_boottime_ns,
        operation_kind=ImportBuildOperationKindV1.KNOWLEDGE_VERSION_BUILD,
        authority_binding=binding,
    )


def test_worker_preserves_sealed_operation_deadline() -> None:
    runner = _CapturingRunner()
    provider = _CapturingProvider(runner)
    service = KnowledgeVersionBuildWorkerServiceV1(
        runner_provider=provider,
        worker_start_ref_factory=lambda: _WORKER_REF,
        monotonic_ns=lambda: 500,
    )

    with pytest.raises(_StopAfterRequest):
        asyncio.run(service.run(_task_input(operation_deadline_boottime_ns=900)))

    assert provider.open_count == 1
    assert runner.request is not None
    assert runner.request.deadline.monotonic_deadline_ns == 900


def test_worker_rejects_elapsed_sealed_deadline_before_opening_runner() -> None:
    runner = _CapturingRunner()
    provider = _CapturingProvider(runner)
    service = KnowledgeVersionBuildWorkerServiceV1(
        runner_provider=provider,
        worker_start_ref_factory=lambda: _WORKER_REF,
        monotonic_ns=lambda: 900,
    )

    with pytest.raises(KnowledgeVersionBuildProcessingError) as captured:
        asyncio.run(service.run(_task_input(operation_deadline_boottime_ns=900)))

    assert captured.value.failure_code == "knowledge_version_build_dispatch_deadline_reached"
    assert provider.open_count == 0
    assert runner.request is None
