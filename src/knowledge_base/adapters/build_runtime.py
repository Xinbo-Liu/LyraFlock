"""从固定挂载和固定内部客户端装配一次知识版本构建运行时。"""

from __future__ import annotations

import asyncio
import os
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path

from agent_contracts.deployment.runtime_layout import KNOWLEDGE_BUILD_STAGING_ROOT_PATH, KNOWLEDGE_CAS_ROOT_PATH
from agent_contracts.knowledge.primitives import KnowledgeContractError, require_uuidv7_v1
from knowledge_base.adapters.build.qdrant_build_writer import QdrantBuildWriterAdapterV1
from knowledge_base.adapters.build.vector_reuse_reader import VerifiedBuildVectorReuseReaderV1
from knowledge_base.adapters.embedding_client import create_embedding_client_v1
from knowledge_base.adapters.embedding_instance import installed_embedding_profile_v1
from knowledge_base.adapters.execution.knowledge_service_endpoints_runtime import (
    read_knowledge_service_endpoints_binding_v1,
)
from knowledge_base.adapters.filesystem.build_content import (
    PosixBuildMaterialContentReaderV1,
    PosixEvidenceContentCasV1,
)
from knowledge_base.adapters.filesystem.content_addressed_store import (
    PosixContentAddressedStore,
    Sha256TwoLevelContentAddressedPathPolicyV1,
)
from knowledge_base.adapters.postgres.build_attempts import (
    PostgresBuildAttemptAuthority,
    PostgresBuildAttemptCompletion,
)
from knowledge_base.adapters.postgres.build_input import PostgresBuildInputReader
from knowledge_base.adapters.qdrant.client import FixedQdrantBuildClientV1
from knowledge_base.adapters.qdrant.protocol import (
    ValidatedQdrantWriterJwtV1,
    load_fixed_qdrant_writer_jwt_v1,
)
from knowledge_base.adapters.query.document_embedding import DocumentEmbeddingAdapterV1
from knowledge_base.adapters.query.locked_tokenizer import LockedTokenizerV1
from knowledge_base.adapters.query.tokenizer_runtime_binding import (
    read_tokenizer_runtime_binding_v1,
)
from knowledge_base.application.build.evidence_unit_builder import (
    DeterministicEvidenceUnitBuilderV1,
)
from knowledge_base.application.build.vector_index_attempt import (
    VectorIndexBuildAttemptRunnerV1,
)
from knowledge_base.domain.build.build_broker import (
    ImportBuildOperationKindV1,
    ImportBuildWorkerInputV1,
    KnowledgeBuildIdentityContextBindingV1,
)
from knowledge_base.domain.build.vector_build import BuildAttemptIdentityV1
from knowledge_base.domain.foundation.cas_space import canonical_space_cas_leaf_v1
from knowledge_base.ports.embedding import ManagedEmbeddingClientPort

__all__ = [
    "ProductionKnowledgeVersionBuildRunnerProviderV1",
    "linux_boottime_ns_v1",
]


class ProductionKnowledgeVersionBuildRunnerProviderV1:
    """为一个数据库解析出的空间和尝试创建唯一真实构建运行器。"""

    def __init__(
        self,
        *,
        task_input: ImportBuildWorkerInputV1,
        profile_digest: bytes,
        boottime_ns: Callable[[], int] | None = None,
    ) -> None:
        """固定使用 Linux CLOCK_BOOTTIME，并把所有运行资源绑定到同一密封构建任务。

        参数:
            task_input（ImportBuildWorkerInputV1）表示当前父工作器经 broker 密封的完整知识版本构建输入。
            profile_digest（bytes）来自与任务完整发布身份一致的本地只读运行记录。
            boottime_ns（Callable[[], int] | None）表示单调且计入挂起时间的时钟；为空时选择
                Linux ``CLOCK_BOOTTIME``。
        """

        if (
            not isinstance(task_input, ImportBuildWorkerInputV1)
            or task_input.operation_kind is not ImportBuildOperationKindV1.KNOWLEDGE_VERSION_BUILD
            or not isinstance(task_input.authority_binding, KnowledgeBuildIdentityContextBindingV1)
        ):
            raise TypeError("knowledge_version_build_task_input_invalid")
        selected_clock = linux_boottime_ns_v1 if boottime_ns is None else boottime_ns
        if not callable(selected_clock):
            raise TypeError("knowledge_version_build_boottime_clock_invalid")
        self._boottime_ns = selected_clock
        self._authority_binding = task_input.authority_binding
        self._capacity_profile = task_input.storage_capacity_profile
        self._service_endpoints = read_knowledge_service_endpoints_binding_v1(task_input)
        self._tokenizer_binding = read_tokenizer_runtime_binding_v1(task_input)
        installed_embedding_profile_v1().require_binding(self._tokenizer_binding.identity, profile_digest)
        self._vector_profile = profile_digest

    @asynccontextmanager
    async def open_runner(
        self,
        *,
        authority_binding: KnowledgeBuildIdentityContextBindingV1,
        worker_start_ref: str,
    ) -> AsyncIterator[VectorIndexBuildAttemptRunnerV1]:
        """只为构造时密封的同一权限绑定装配运行器，退出时关闭 嵌入与 Qdrant 连接池。

        参数:
            authority_binding（KnowledgeBuildIdentityContextBindingV1）表示必须与密封任务逐字段一致的构建权限绑定。
            worker_start_ref（str）表示当前工作器启动实例的规范 UUIDv7。

        产出:
            VectorIndexBuildAttemptRunnerV1: 只服务当前权限绑定且持有真实资源的构建运行器。
        """

        if (
            not isinstance(authority_binding, KnowledgeBuildIdentityContextBindingV1)
            or authority_binding != self._authority_binding
        ):
            raise TypeError("knowledge_version_build_authority_binding_invalid")
        space_ref = authority_binding.space_ref
        attempt_ref = authority_binding.attempt_ref
        _require_uuidv7(worker_start_ref, field_name="worker_start_ref")
        store = PosixContentAddressedStore(
            root=Path(KNOWLEDGE_CAS_ROOT_PATH) / canonical_space_cas_leaf_v1(space_ref),
            path_policy=Sha256TwoLevelContentAddressedPathPolicyV1(),
            capacity_profile=self._capacity_profile,
        )
        tokenizer = LockedTokenizerV1(
            model_root=Path(self._tokenizer_binding.container_root),
            binding=self._tokenizer_binding,
        )
        embedding_client: ManagedEmbeddingClientPort | None = None
        qdrant_client: FixedQdrantBuildClientV1 | None = None
        primary_error: BaseException | None = None
        try:
            embedding_client = create_embedding_client_v1(endpoints=self._service_endpoints)
            qdrant_client = FixedQdrantBuildClientV1(endpoints=self._service_endpoints)

            def load_credential(attempt: BuildAttemptIdentityV1) -> ValidatedQdrantWriterJwtV1:
                """读写端口使用相同的密封基准期望值，不从 JWT 自述扩大权限。"""
                if attempt.attempt_ref != authority_binding.attempt_ref or attempt.space_ref != space_ref:
                    raise KnowledgeContractError("build_credential_attempt_mismatch")
                base = authority_binding.reuse_base
                return load_fixed_qdrant_writer_jwt_v1(
                    attempt_ref=attempt.attempt_ref, collection_ref=attempt.collection_ref,
                    writer_credential_ref=attempt.writer_credential_ref,
                    credential_collection_ref=attempt.credential_collection_ref,
                    credential_expires_at=attempt.credential_expires_at,
                    reuse_collection_ref=None if base is None else base.collection_ref,
                )

            runner = VectorIndexBuildAttemptRunnerV1(
                authority=PostgresBuildAttemptAuthority(endpoints=self._service_endpoints),
                completion=PostgresBuildAttemptCompletion(endpoints=self._service_endpoints),
                input_reader=PostgresBuildInputReader(endpoints=self._service_endpoints),
                content_reader=PosixBuildMaterialContentReaderV1(store),
                evidence_builder=DeterministicEvidenceUnitBuilderV1(
                    tokenizer=tokenizer,
                    tokenizer_identity=self._tokenizer_binding.identity,
                ),
                evidence_content_store=PosixEvidenceContentCasV1(
                    store=store,
                    capacity_profile=self._capacity_profile,
                    staging_root=Path(KNOWLEDGE_BUILD_STAGING_ROOT_PATH) / attempt_ref,
                    monotonic_ns=self._boottime_ns,
                ),
                embedding=DocumentEmbeddingAdapterV1(
                    client=embedding_client,
                    monotonic_ns=self._boottime_ns,
                ),
                reuse_reader=VerifiedBuildVectorReuseReaderV1(
                    binding=authority_binding, profile_digest=self._vector_profile,
                    endpoints=self._service_endpoints, client=qdrant_client,
                    credential_loader=load_credential, monotonic_ns=self._boottime_ns,
                ),
                writer=QdrantBuildWriterAdapterV1(
                    client=qdrant_client,
                    worker_start_ref=worker_start_ref,
                    monotonic_ns=self._boottime_ns,
                    credential_loader=load_credential,
                ),
                storage_capacity=store,
                authority_binding=authority_binding,
                monotonic_ns=self._boottime_ns,
            )
            yield runner
        except BaseException as error:
            primary_error = error
            raise
        finally:
            close_calls = []
            if embedding_client is not None:
                close_calls.append(embedding_client.aclose())
            if qdrant_client is not None:
                close_calls.append(qdrant_client.aclose())
            close_results = await asyncio.gather(
                *close_calls,
                return_exceptions=True,
            )
            if primary_error is None and any(isinstance(result, BaseException) for result in close_results):
                raise RuntimeError("knowledge_version_build_client_cleanup_failed")


def linux_boottime_ns_v1() -> int:
    """读取计入挂起时间的 Linux CLOCK_BOOTTIME。

    返回:
        int: Linux 从启动起累计且包含挂起时段的单调纳秒数。
    """

    if os.name != "posix" or not hasattr(time, "CLOCK_BOOTTIME"):
        raise RuntimeError("knowledge_version_build_boottime_unavailable")
    return time.clock_gettime_ns(time.CLOCK_BOOTTIME)


def _require_uuidv7(value: object, *, field_name: str) -> None:
    """在形成任何动态挂载子路径前拒绝非规范 UUIDv7。"""

    try:
        require_uuidv7_v1(value, field_name=field_name)
    except KnowledgeContractError:
        raise KnowledgeContractError(f"{field_name} 必须为 UUIDv7") from None
