"""在当前构建授权下核对封存点摘要，向共享构建器返回可复用稠密向量或重算原因。"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from datetime import UTC, datetime
from uuid import UUID

from agent_contracts.knowledge.primitives import KnowledgeContractError
from knowledge_base.adapters.embedding_instance import installed_embedding_profile_v1
from knowledge_base.adapters.postgres.connection import open_postgres_async_transaction_connection
from knowledge_base.adapters.postgres.contract import (
    PostgresConnectionError,
    PostgresCredentialProfileV1,
    PostgresStatementExecutionError,
)
from knowledge_base.adapters.qdrant.point_protocol import qdrant_observed_point_write_digest_v1
from knowledge_base.adapters.qdrant.protocol import (
    QdrantBuildClientPort,
    QdrantRequestRejected,
    QdrantUpstreamUnavailable,
    ValidatedQdrantWriterJwtV1,
)
from knowledge_base.domain.build.build_attempts import BuildAttemptClaimV1
from knowledge_base.domain.build.build_broker import KnowledgeBuildIdentityContextBindingV1
from knowledge_base.domain.build.build_execution import BuildEvidenceUnitDraftV1
from knowledge_base.domain.build.build_reuse import BuildReuseReasonV1, BuildVectorReuseResultV1, SealedFilePointV1
from knowledge_base.domain.build.vector_build import (
    AbsoluteBuildDeadlineV1,
    BuildAttemptIdentityV1,
    DenseVectorV1,
    DocumentEmbeddingInputV1,
    VectorBuildIntegrityError,
)
from knowledge_base.domain.execution.service_endpoints import KnowledgeServiceEndpointsV1


class VerifiedBuildVectorReuseReaderV1:
    """按固定基准批读已封存身份与向量；不提供任意集合读取或写入方法。"""

    def __init__(
        self, *, binding: KnowledgeBuildIdentityContextBindingV1, profile_digest: bytes,
        endpoints: KnowledgeServiceEndpointsV1, client: QdrantBuildClientPort,
        credential_loader: Callable[[BuildAttemptIdentityV1], ValidatedQdrantWriterJwtV1],
        monotonic_ns: Callable[[], int],
    ) -> None:
        """绑定密封任务与当前运行配置，数据库再次核对其受理记录。"""
        if not isinstance(profile_digest, bytes) or len(profile_digest) != 32:
            raise ValueError("build_reuse_profile_invalid")
        self._binding = binding
        self._profile = profile_digest
        self._endpoints = endpoints
        self._client = client
        self._credential_loader = credential_loader
        self._monotonic_ns = monotonic_ns

    async def read_batch(
        self, *, claim: BuildAttemptClaimV1, units: tuple[BuildEvidenceUnitDraftV1, ...],
        inputs: tuple[DocumentEmbeddingInputV1, ...], deadline: AbsoluteBuildDeadlineV1,
    ) -> tuple[BuildVectorReuseResultV1, ...]:
        """按当前证据顺序返回已核向量或重算原因。

        无兼容基准、基准输入不匹配、向量缺失或损坏、读取暂不可用时重算；
        当前任务、输入、凭据或目录响应结构不合法时失败，不能用重算绕过。
        """
        binding = self._binding
        if (claim.identity.space_ref != binding.space_ref or claim.identity.attempt_ref != binding.attempt_ref
                or claim.knowledge_version_ref != binding.knowledge_version_ref
                or claim.created_operation_ref != binding.operation_ref
                or not 1 <= len(units) <= 16 or len(inputs) != len(units)):
            raise VectorBuildIntegrityError("build_reuse_current_binding_invalid")
        requests: list[dict[str, object]] = []
        for unit, item in zip(units, inputs, strict=True):
            if (unit.evidence_unit_ref != item.evidence_unit_ref or unit.attempt_ref != binding.attempt_ref
                    or unit.space_ref != binding.space_ref
                    or unit.knowledge_version_ref != binding.knowledge_version_ref
                    or unit.worker_start_ref != claim.identity.worker_start_ref):
                raise VectorBuildIntegrityError("build_reuse_current_input_invalid")
            requests.append({
                "input_ref": unit.evidence_unit_ref, "material_ref": unit.material_ref,
                "stable_locator_ref": unit.stable_locator_ref, "unit_kind": unit.unit_kind,
                "unit_ordinal": unit.unit_ordinal, "content_digest": unit.content_digest.hex(),
                "retrieval_digest": item.dense_input_digest[7:],
                "start_byte": unit.content_byte_range.start_byte,
                "end_byte": unit.content_byte_range.end_byte_exclusive,
                "start_token": unit.token_range.start_token, "end_token": unit.token_range.end_token_exclusive,
            })
        if len({item.evidence_unit_ref for item in inputs}) != len(inputs):
            raise VectorBuildIntegrityError("build_reuse_current_input_invalid")
        base = binding.reuse_base
        if base is None:
            return _misses(inputs, BuildReuseReasonV1.NO_BASE)
        try:
            rows = await self._read_candidates(claim, requests)
        except (PostgresConnectionError, PostgresStatementExecutionError) as error:
            if not error.retryable:
                raise
            return _misses(inputs, BuildReuseReasonV1.READ_UNAVAILABLE)
        candidates: dict[str, tuple[BuildReuseReasonV1, str | None, bytes | None]] = {}
        for row in rows:
            if len(row) != 4:
                raise VectorBuildIntegrityError("build_reuse_catalog_result_invalid")
            ref, reason_value, old_ref, digest = row
            if not isinstance(ref, UUID) or not isinstance(reason_value, str):
                raise VectorBuildIntegrityError("build_reuse_catalog_result_invalid")
            reason = BuildReuseReasonV1(reason_value)
            if reason is BuildReuseReasonV1.REUSED:
                if not isinstance(old_ref, UUID) or not isinstance(digest, bytes) or len(digest) != 32:
                    raise VectorBuildIntegrityError("build_reuse_catalog_result_invalid")
            elif old_ref is not None or digest is not None:
                raise VectorBuildIntegrityError("build_reuse_catalog_result_invalid")
            if str(ref) in candidates:
                raise VectorBuildIntegrityError("build_reuse_catalog_result_invalid")
            candidates[str(ref)] = (reason, None if old_ref is None else str(old_ref), digest)
        if set(candidates) != {item.evidence_unit_ref for item in inputs}:
            raise VectorBuildIntegrityError("build_reuse_catalog_result_invalid")
        point_ids = tuple(value[1] for value in candidates.values() if value[1] is not None)
        observed: dict[str, Mapping[str, object]] = {}
        read_failure: BuildReuseReasonV1 | None = None
        if point_ids:
            credential = self._credential_loader(claim.identity)
            if (credential.reuse_collection_ref != base.collection_ref
                    or credential.collection_ref != binding.collection_ref
                    or credential.attempt_ref != binding.attempt_ref
                    or credential.writer_credential_ref != binding.writer_credential_ref
                    or datetime.now(UTC).timestamp() >= credential.expires_at_unix):
                raise VectorBuildIntegrityError("build_reuse_credential_invalid")
            remaining = deadline.remaining_seconds(monotonic_now_ns=self._monotonic_ns())
            if remaining <= 0:
                raise VectorBuildIntegrityError("build_reuse_deadline_exhausted")
            try:
                response = await self._client.get_points(
                    collection_ref=base.collection_ref, point_ids=point_ids, credential=credential,
                    timeout_seconds=min(30.0, remaining),
                )
                points = response.value.get("result")
                if not isinstance(points, list) or len(points) > len(point_ids):
                    raise ValueError("build_reuse_points_invalid")
                for point in points:
                    if not isinstance(point, dict) or not isinstance(point.get("id"), str):
                        raise ValueError("build_reuse_point_invalid")
                    ref = point["id"]
                    if ref not in point_ids or ref in observed:
                        raise ValueError("build_reuse_point_invalid")
                    observed[ref] = point
            except QdrantRequestRejected as error:
                if error.reason_code == "credential_rejected":
                    raise VectorBuildIntegrityError("build_reuse_credential_rejected") from error
                read_failure = BuildReuseReasonV1.READ_UNAVAILABLE
            except QdrantUpstreamUnavailable:
                read_failure = BuildReuseReasonV1.READ_UNAVAILABLE
            except ValueError:
                read_failure = BuildReuseReasonV1.VECTOR_INVALID
        result: list[BuildVectorReuseResultV1] = []
        for item in inputs:
            reason, old_ref, digest = candidates[item.evidence_unit_ref]
            vector = None
            if reason is BuildReuseReasonV1.REUSED:
                reason = read_failure or BuildReuseReasonV1.REUSED
                if read_failure is None:
                    point = observed.get(old_ref or "")
                    if point is None:
                        reason = BuildReuseReasonV1.VECTOR_MISSING
                    else:
                        try:
                            if qdrant_observed_point_write_digest_v1(point) != "sha256:" + (digest or b"").hex():
                                raise ValueError("build_reuse_point_digest_mismatch")
                            vectors = point["vector"]
                            if not isinstance(vectors, dict) or not isinstance(vectors.get("dense"), list):
                                raise ValueError("build_reuse_dense_invalid")
                            vector = DenseVectorV1(tuple(float(value) for value in vectors["dense"]),
                                                   dimension=installed_embedding_profile_v1().dimension)
                        except (KeyError, TypeError, ValueError, KnowledgeContractError):
                            reason = BuildReuseReasonV1.VECTOR_INVALID
            result.append(BuildVectorReuseResultV1(item.evidence_unit_ref, reason, vector))
        return tuple(result)

    async def sealed_points(self, claim: BuildAttemptClaimV1) -> AsyncIterator[SealedFilePointV1]:
        """分页读取当前尝试正式采用的文件，释放数据库连接后再复制内容。"""
        if (claim.identity.space_ref != self._binding.space_ref
                or claim.identity.attempt_ref != self._binding.attempt_ref
                or claim.created_operation_ref != self._binding.operation_ref
                or claim.knowledge_version_ref != self._binding.knowledge_version_ref):
            raise VectorBuildIntegrityError("build_reuse_current_binding_invalid")
        after: tuple[str | None, str | None] = (None, None)
        while True:
            async with (
                open_postgres_async_transaction_connection(
                    PostgresCredentialProfileV1.IMPORT_BUILD_SERVICE, endpoints=self._endpoints,
                ) as connection,
                connection.transaction(),
                connection.cursor() as cursor,
            ):
                await cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                await cursor.execute(
                    "SELECT material_ref,origin_point_ref,base_point_ref,base_digest,published_ref,"
                    "published_unit_digest,"
                    "published_relations_digest,content_digest,content_size FROM "
                    "kb_control.read_sealed_file_points_v1(%s::uuid,%s::uuid,%s::uuid,%s::bytea,%s::uuid,%s::uuid)",
                    (claim.created_operation_ref, claim.identity.attempt_ref, claim.identity.worker_start_ref,
                     self._profile, *after),
                )
                page: list[Sequence[object]] = []
                while len(page) <= 256:
                    row = await cursor.fetchone()
                    if row is None:
                        break
                    page.append(row)
            if len(page) > 256:
                raise VectorBuildIntegrityError("build_reuse_catalog_result_invalid")
            for material, origin, base_ref, base_digest, target, unit, relations, content, size in page:
                if (not isinstance(base_digest, bytes) or not isinstance(unit, bytes)
                        or not isinstance(relations, bytes) or not isinstance(content, bytes) or type(size) is not int):
                    raise VectorBuildIntegrityError("build_reuse_catalog_result_invalid")
                item = SealedFilePointV1(str(material), str(origin), str(base_ref), "sha256:" + base_digest.hex(),
                    str(target), "sha256:" + unit.hex(), "sha256:" + relations.hex(), "sha256:" + content.hex(), size)
                key = (item.material_ref, item.origin_point_ref)
                if after[0] is not None and after[1] is not None and key <= (after[0], after[1]):
                    raise VectorBuildIntegrityError("build_reuse_catalog_result_invalid")
                after = key
                yield item
            if len(page) < 256:
                return

    async def _read_candidates(
        self, claim: BuildAttemptClaimV1, requests: list[dict[str, object]],
    ) -> list[Sequence[object]]:
        """在一个只读快照中批量查询至多十六项基准证据。"""
        async with (
            open_postgres_async_transaction_connection(
                PostgresCredentialProfileV1.IMPORT_BUILD_SERVICE, endpoints=self._endpoints,
            ) as connection,
            connection.transaction(),
            connection.cursor() as cursor,
        ):
            await cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            await cursor.execute(
                "SELECT input_ref, reason, point_ref, point_digest "
                "FROM kb_control.read_build_reuse_v1(%s::uuid,%s::uuid,%s::uuid,%s::bytea,%s::jsonb)",
                (claim.created_operation_ref, claim.identity.attempt_ref, claim.identity.worker_start_ref,
                 self._profile, json.dumps(requests, ensure_ascii=False, separators=(",", ":"), sort_keys=True)),
            )
            rows: list[Sequence[object]] = []
            while len(rows) <= len(requests):
                row = await cursor.fetchone()
                if row is None:
                    return rows
                rows.append(row)
            raise VectorBuildIntegrityError("build_reuse_catalog_result_invalid")


def _misses(
    inputs: tuple[DocumentEmbeddingInputV1, ...], reason: BuildReuseReasonV1,
) -> tuple[BuildVectorReuseResultV1, ...]:
    """整批共享不可用原因时仍保留每项当前证据身份。"""
    return tuple(BuildVectorReuseResultV1(item.evidence_unit_ref, reason) for item in inputs)
