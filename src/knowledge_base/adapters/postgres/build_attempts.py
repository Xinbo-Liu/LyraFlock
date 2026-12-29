"""通过 PostgreSQL 受控函数领取、续持并提交索引构建任务。"""

from __future__ import annotations

import re
import uuid
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from hashlib import sha256
from typing import Literal

from agent_contracts.knowledge.primitives import KnowledgeContractError, canonical_json_bytes_v1, require_uuidv7_v1
from knowledge_base.adapters.postgres.cas_publication import register_cas_publication_v1
from knowledge_base.adapters.postgres.connection import (
    open_postgres_async_transaction_connection,
)
from knowledge_base.adapters.postgres.contract import (
    PostgresCredentialProfileV1,
    PostgresStatementExecutionError,
    PostgresStatementRejectedError,
)
from knowledge_base.domain.build.build_attempts import (
    BuildAttemptClaimV1,
    BuildAttemptFailureStateV1,
    BuildAttemptPhaseResultV1,
)
from knowledge_base.domain.build.build_execution import (
    BuildNonRetrievableSegmentV1,
    read_non_retrievable_segments_v1,
    require_build_degradation_transport_v1,
)
from knowledge_base.domain.build.build_reuse import BuildReuseSummaryV1
from knowledge_base.domain.build.cas_publication import CasPublicationObjectV1
from knowledge_base.domain.build.vector_build import BuildAttemptIdentityV1
from knowledge_base.domain.execution.service_endpoints import KnowledgeServiceEndpointsV1
from knowledge_base.ports.build_attempts import BuildAttemptWriteRejected
from knowledge_base.ports.build_finalization import BuildFinalizationInvalidated

__all__ = [
    "PostgresBuildAttemptAuthority",
    "PostgresBuildAttemptAuthorityError",
    "PostgresBuildAttemptCompletion",
    "PostgresBuildAttemptCompletionError",
]

_HEARTBEAT_INTERVAL_NS = 30_000_000_000
_HEARTBEAT_STALE_AFTER_NS = 300_000_000_000
_FAILURE_CODE = re.compile(r"[a-z][a-z0-9_]{0,127}")
_RAW_SHA256 = re.compile(r"[0-9a-f]{64}")
_SIGNED_BIGINT_MAX = (1 << 63) - 1
_POSTGRES_INTEGER_MAX = (1 << 31) - 1
_EVIDENCE_REQUIRED_FIELDS = frozenset(
    {
        "content_byte_range",
        "content_digest_hex",
        "content_object_ref",
        "evidence_unit_ref",
        "material_ref",
        "parent_stable_locator_ref",
        "point_write_digest_hex",
        "retrieval_input_digest_hex",
        "required_relations_digest_hex",
        "stable_locator_ref",
        "token_count",
        "token_range",
        "unit_identity_digest_hex",
        "unit_kind",
        "unit_ordinal",
    }
)
_EVIDENCE_ALLOWED_FIELDS = _EVIDENCE_REQUIRED_FIELDS | {"parent_unit_ref"}
_TOKEN_RANGE_FIELDS = frozenset({"end_token_exclusive", "start_token"})
_CONTENT_BYTE_RANGE_FIELDS = frozenset({"end_byte_exclusive", "start_byte"})
_RETRIEVAL_MANIFEST_FIELDS = frozenset(
    {
        "collection_ref",
        "collection_schema_digest_hex",
        "evidence_unit_count",
        "manifest_digest_hex",
        "manifest_digest_input_canonical_bytes_hex",
        "non_retrievable_segments_canonical_bytes_hex",
        "point_count",
        "point_evidence_inventory_digest_hex",
        "qdrant_record_inventory_digest_hex",
        "retrieval_manifest_ref",
        "index_finalization_record_digest_hex",
    }
)
_FRESHNESS_SNAPSHOT_FIELDS = frozenset(
    {
        "access_revision",
        "evaluated_at",
        "freshness_policy_digest_hex",
        "freshness_snapshot_ref",
        "snapshot_digest_hex",
        "snapshot_digest_input_canonical_bytes_hex",
        "source_items",
        "source_version_universe_digest_hex",
        "supersession_digest_hex",
        "valid_through",
    }
)
_FRESHNESS_SOURCE_ITEM_FIELDS = frozenset(
    {
        "access_state",
        "business_effective_at",
        "business_timezone",
        "conflict_group_ref",
        "currentness",
        "rights_effective_at",
        "rights_expires_at",
        "source_ref",
        "source_version_ref",
    }
)
_INDEX_FINALIZATION_RECORD_FIELDS = frozenset(
    {
        "expected_record_count",
        "expected_record_inventory_digest_hex",
        "postgres_evidence_inventory_digest_hex",
        "qdrant_record_count",
        "qdrant_record_inventory_digest_hex",
        "index_finalization_record_canonical_bytes_hex",
        "temporary_attempt_resources_zero",
        "writer_credential_negative_probe_verified",
    }
)
_BuildPhase = Literal[
    "append_evidence_batch",
    "append_file_receipts",
    "request_success_revoke",
    "request_failure_revoke",
    "finalize_success",
    "finalize_failure",
]


class PostgresBuildAttemptAuthorityError(RuntimeError):
    """构建任务调用参数或数据库返回行不符合固定合同。"""


class PostgresBuildAttemptCompletionError(RuntimeError):
    """构建完成动作、数据库异常或十四列返回值不符合固定合同。"""


class PostgresBuildAttemptAuthority:
    """只调用构建任务函数的领取或心跳动作。"""

    def __init__(self, *, endpoints: KnowledgeServiceEndpointsV1) -> None:
        """绑定父工作器已经核验的闭集 PostgreSQL 服务端点。

        参数:
            endpoints（KnowledgeServiceEndpointsV1）表示当前生产或隔离 profile 的固定数据库地址。
        """

        if not isinstance(endpoints, KnowledgeServiceEndpointsV1):
            raise TypeError("knowledge service endpoints invalid")
        self._endpoints = endpoints

    async def claim(
        self,
        *,
        space_ref: str,
        attempt_ref: str,
        worker_start_ref: str,
        heartbeat_boottime_ns: int,
    ) -> BuildAttemptClaimV1:
        """首次领取任务；集合和写凭据必须已经由控制任务创建成功。

        参数:
            space_ref（str）表示本构建尝试所属的知识空间 UUIDv7。
            attempt_ref（str）表示控制面已创建的构建尝试 UUIDv7。
            worker_start_ref（str）表示当前一次性工作器的启动 UUIDv7。
            heartbeat_boottime_ns（int）表示领取时读取的正整数 Linux boottime 纳秒值。

        返回:
            BuildAttemptClaimV1: 数据库确认且绑定集合、写凭据、版本与工作器身份的领取结果。
        """

        _require_uuidv7(space_ref, field_name="space_ref")
        _require_uuidv7(attempt_ref, field_name="attempt_ref")
        _require_uuidv7(worker_start_ref, field_name="worker_start_ref")
        _require_boottime(heartbeat_boottime_ns)
        async with _claim_or_heartbeat(
            endpoints=self._endpoints,
            space_ref=space_ref,
            attempt_ref=attempt_ref,
            worker_start_ref=worker_start_ref,
            heartbeat_boottime_ns=heartbeat_boottime_ns,
        ) as row:
            return _claim_from_row(
                row,
                expected_space_ref=space_ref,
                expected_attempt_ref=attempt_ref,
                expected_worker_start_ref=worker_start_ref,
                expected_heartbeat_boottime_ns=heartbeat_boottime_ns,
            )

    async def heartbeat(
        self,
        *,
        claim: BuildAttemptClaimV1,
        heartbeat_boottime_ns: int,
    ) -> BuildAttemptClaimV1:
        """更新同一任务；过早或已经达到失效窗口时不触达数据库。

        参数:
            claim（BuildAttemptClaimV1）表示上一轮数据库确认的完整构建领取身份。
            heartbeat_boottime_ns（int）表示本轮续持时读取且晚于前值的 Linux boottime 纳秒值。

        返回:
            BuildAttemptClaimV1: 仅心跳值更新、其余任务与资源身份保持不变的数据库结果。
        """

        _require_claim(claim)
        _require_boottime(heartbeat_boottime_ns)
        elapsed = heartbeat_boottime_ns - claim.heartbeat_boottime_ns
        if not _HEARTBEAT_INTERVAL_NS <= elapsed < _HEARTBEAT_STALE_AFTER_NS:
            raise PostgresBuildAttemptAuthorityError("build_heartbeat_interval_invalid")
        async with _claim_or_heartbeat(
            endpoints=self._endpoints,
            space_ref=claim.identity.space_ref,
            attempt_ref=claim.identity.attempt_ref,
            worker_start_ref=claim.identity.worker_start_ref,
            heartbeat_boottime_ns=heartbeat_boottime_ns,
        ) as row:
            renewed = _claim_from_row(
                row,
                expected_space_ref=claim.identity.space_ref,
                expected_attempt_ref=claim.identity.attempt_ref,
                expected_worker_start_ref=claim.identity.worker_start_ref,
                expected_heartbeat_boottime_ns=heartbeat_boottime_ns,
            )
            if (
                renewed.identity != claim.identity
                or renewed.knowledge_version_ref != claim.knowledge_version_ref
                or renewed.created_operation_ref != claim.created_operation_ref
            ):
                raise PostgresBuildAttemptAuthorityError("build_heartbeat_identity_changed")
            return renewed


class PostgresBuildAttemptCompletion:
    """只用资料处理角色执行五种固定索引构建完成动作。"""

    def __init__(self, *, endpoints: KnowledgeServiceEndpointsV1 | None = None) -> None:
        """绑定执行五种固定构建完成动作所使用的数据库服务端点。

        参数:
            endpoints（KnowledgeServiceEndpointsV1 | None）表示父工作器注入且不得现场改写的闭集 PostgreSQL 地址。
        """

        if endpoints is not None and not isinstance(endpoints, KnowledgeServiceEndpointsV1):
            raise TypeError("knowledge service endpoints invalid")
        self._endpoints = endpoints

    async def register_publication(
        self,
        *,
        claim: BuildAttemptClaimV1,
        publication_ref: str,
        objects: Sequence[CasPublicationObjectV1],
    ) -> None:
        """在独立短事务核原 attempt 和 worker，提交当前批次的完整明细。"""
        validated = _require_completion_claim(claim)
        await register_cas_publication_v1(
            publication_ref=publication_ref,
            producer={
                "space_ref": validated.identity.space_ref,
                "operation_ref": validated.created_operation_ref,
                "producer_kind": "build",
                "producer_ref": validated.identity.attempt_ref,
                "producer_claim_ref": validated.identity.worker_start_ref,
            },
            objects=objects,
            endpoints=self._endpoints,
        )

    async def append_file_receipts(self, *, claim: BuildAttemptClaimV1, receipts: Mapping[str, str]) -> None:
        """通过原工作器完成入口幂等记录最多一页索引点回执。"""
        validated = _require_completion_claim(claim)
        commit = _base_commit(validated, "append_file_receipts")
        commit["file_points"] = dict(receipts)
        await _complete_build_phase(endpoints=self._endpoints, claim=validated, commit=commit,
                                    succeeded=True, failure_code=None, expected_state="running")

    async def append_evidence_batch(
        self,
        *,
        claim: BuildAttemptClaimV1,
        evidence_units: Sequence[Mapping[str, object]],
        publication_ref: str,
        reuse_summary: BuildReuseSummaryV1,
    ) -> BuildAttemptPhaseResultV1:
        """规范编码一批证据单元，并让数据库核对摘要与逐项身份。

        参数:
            claim（BuildAttemptClaimV1）表示当前数据库确认且仍处于运行态的构建领取。
            evidence_units（Sequence[Mapping[str, object]]）表示最多一批、顺序固定的完整证据字段映射。

        返回:
            BuildAttemptPhaseResultV1: 数据库接受该批证据后返回且仍处于 running 的任务身份。
        """

        try:
            validated_claim = _require_completion_claim(claim)
            units, batch_bytes = _prepare_evidence_batch(evidence_units)
            if (not isinstance(reuse_summary, BuildReuseSummaryV1)
                    or reuse_summary.reused + reuse_summary.recomputed != len(units)):
                raise PostgresBuildAttemptCompletionError("build_reuse_summary_invalid")
            if len(batch_bytes) > 1_048_576:
                raise PostgresBuildAttemptCompletionError("build_evidence_batch_bytes_invalid")
            commit = _base_commit(validated_claim, "append_evidence_batch")
            commit.update(
                {
                    "cas_publication_ref": publication_ref,
                    "batch_canonical_bytes_hex": batch_bytes.hex(),
                    "batch_digest_hex": sha256(batch_bytes).hexdigest(),
                    "evidence_units": list(units),
                    "reuse_summary": reuse_summary.to_json_object(),
                }
            )
            return await _complete_build_phase(
                endpoints=self._endpoints,
                claim=validated_claim,
                commit=commit,
                succeeded=True,
                failure_code=None,
                expected_state="running",
            )
        except (PostgresBuildAttemptCompletionError, BuildAttemptWriteRejected):
            raise
        except Exception as error:
            raise PostgresBuildAttemptCompletionError("build_evidence_batch_failed") from error

    async def request_success_revoke(
        self,
        *,
        claim: BuildAttemptClaimV1,
        non_retrievable_segments: tuple[BuildNonRetrievableSegmentV1, ...] = (),
    ) -> BuildAttemptPhaseResultV1:
        """登记写凭据与构建目录清理；宿主回读目录时同时证明父容器私有缓存已释放。

        参数:
            claim（BuildAttemptClaimV1）表示全部证据与向量批已经提交的当前构建领取。
            non_retrievable_segments（tuple[BuildNonRetrievableSegmentV1, ...]）表示所有完整超长结构的原定位。

        返回:
            BuildAttemptPhaseResultV1: 成功清理任务已登记且状态进入 revoking 的数据库结果。
        """

        try:
            validated_claim = _require_completion_claim(claim)
            segment_bytes = require_build_degradation_transport_v1(
                claim=validated_claim, segments=non_retrievable_segments,
            )
            commit = _base_commit(validated_claim, "request_success_revoke")
            commit["non_retrievable_segments_canonical_bytes_hex"] = segment_bytes.hex()
            return await _complete_build_phase(
                endpoints=self._endpoints,
                claim=validated_claim,
                commit=commit,
                succeeded=True,
                failure_code=None,
                expected_state="revoking",
            )
        except (PostgresBuildAttemptCompletionError, BuildAttemptWriteRejected):
            raise
        except Exception as error:
            raise PostgresBuildAttemptCompletionError("build_success_revoke_request_failed") from error

    async def request_failure_revoke(
        self,
        *,
        claim: BuildAttemptClaimV1,
        failure_code: str,
    ) -> BuildAttemptPhaseResultV1:
        """以固定失败代码请求六类资源和目录派生物清理。

        参数:
            claim（BuildAttemptClaimV1）表示发生失败时最后一次数据库确认的构建领取。
            failure_code（str）表示允许写入目录且不携带上游文本的稳定失败分类。

        返回:
            BuildAttemptPhaseResultV1: 失败清理任务已登记且状态进入 revoking 的数据库结果。
        """

        try:
            validated_claim = _require_completion_claim(claim)
            code = _require_failure_code(failure_code)
            return await _complete_build_phase(
                endpoints=self._endpoints,
                claim=validated_claim,
                commit=_base_commit(validated_claim, "request_failure_revoke"),
                succeeded=False,
                failure_code=code,
                expected_state="revoking",
            )
        except PostgresBuildAttemptCompletionError:
            raise
        except Exception as error:
            raise PostgresBuildAttemptCompletionError("build_failure_revoke_request_failed") from error

    async def request_finalization_failure(
        self, *, claim: BuildAttemptClaimV1, failure_code: str
    ) -> BuildAttemptPhaseResultV1:
        """用控制凭据恢复已撤权尝试的失败结果提交，数据库再次核对状态和完整领取身份。

        参数:
            claim（BuildAttemptClaimV1）表示数据库已领取尝试的完整身份、工作器与租约绑定。
            failure_code（str）表示已确定不可恢复的构建失效原因码，不用于连接故障。

        返回:
            BuildAttemptPhaseResultV1: 数据库再次核验同尝试后返回的阶段动作结果。
        """

        validated = _require_completion_claim(claim)
        return await _complete_build_phase(
            endpoints=self._endpoints,
            claim=validated,
            commit=_base_commit(validated, "request_failure_revoke"),
            succeeded=False,
            failure_code=_require_failure_code(failure_code),
            expected_state="revoking",
            control_finalization_failure=True,
        )

    async def finalize_success(
        self,
        *,
        claim: BuildAttemptClaimV1,
        retrieval_manifest: Mapping[str, object],
        freshness_snapshot: Mapping[str, object],
        index_finalization_record: Mapping[str, object],
    ) -> BuildAttemptPhaseResultV1:
        """提交精确三对象封存载荷，并恢复数据库生成的成功任务行。

        参数:
            claim（BuildAttemptClaimV1）表示成功撤权已经完成且可进入封存的构建领取。
            retrieval_manifest（Mapping[str, object]）表示绑定集合与查询配置的固定检索清单。
            freshness_snapshot（Mapping[str, object]）表示封存时输入资料新鲜度的完整快照。
            index_finalization_record（Mapping[str, object]）表示集合与凭据清理完成的权威记录。

        返回:
            BuildAttemptPhaseResultV1: 三项载荷被数据库接纳并进入 succeeded 的最终构建结果。
        """

        try:
            validated_claim = _require_completion_claim(claim)
            manifest = _prepare_retrieval_manifest(
                retrieval_manifest,
                expected_collection_ref=validated_claim.identity.collection_ref,
            )
            freshness = _prepare_freshness_snapshot(freshness_snapshot)
            finalization_record = _prepare_index_finalization_record(index_finalization_record)
            commit = _base_commit(validated_claim, "finalize_success")
            commit.update(
                {
                    "freshness_snapshot": freshness,
                    "retrieval_manifest": manifest,
                    "index_finalization_record": finalization_record,
                }
            )
            return await _complete_build_phase(
                endpoints=self._endpoints,
                claim=validated_claim,
                commit=commit,
                succeeded=True,
                failure_code=None,
                expected_state="succeeded",
                expected_retrieval_manifest_ref=_require_completion_uuid(
                    manifest["retrieval_manifest_ref"],
                    field_name="retrieval_manifest_ref",
                ),
            )
        except (PostgresBuildAttemptCompletionError, BuildFinalizationInvalidated):
            raise
        except Exception as error:
            raise PostgresBuildAttemptCompletionError("build_finalize_success_failed") from error

    async def finalize_failure(
        self,
        *,
        claim: BuildAttemptClaimV1,
        terminal_state: BuildAttemptFailureStateV1,
        failure_code: str,
    ) -> BuildAttemptPhaseResultV1:
        """在失败清理已验证后写入 failed 或 orphaned。

        参数:
            claim（BuildAttemptClaimV1）表示失败撤权和资源清理所对应的原构建领取。
            terminal_state（BuildAttemptFailureStateV1）表示数据库允许的 failed 或 orphaned 终态。
            failure_code（str）表示不携带敏感详情且符合固定字符集的失败分类。

        返回:
            BuildAttemptPhaseResultV1: 数据库确认清理证据并写入指定失败终态的结果。
        """

        try:
            validated_claim = _require_completion_claim(claim)
            if not isinstance(terminal_state, BuildAttemptFailureStateV1):
                raise PostgresBuildAttemptCompletionError("build_terminal_state_invalid")
            code = _require_failure_code(failure_code)
            commit = _base_commit(validated_claim, "finalize_failure")
            commit["terminal_state"] = terminal_state.value
            return await _complete_build_phase(
                endpoints=self._endpoints,
                claim=validated_claim,
                commit=commit,
                succeeded=False,
                failure_code=code,
                expected_state=terminal_state.value,
                expected_failure_code=code,
            )
        except PostgresBuildAttemptCompletionError:
            raise
        except Exception as error:
            raise PostgresBuildAttemptCompletionError("build_finalize_failure_failed") from error


def _base_commit(claim: BuildAttemptClaimV1, phase: _BuildPhase) -> dict[str, object]:
    """形成所有索引构建结果共用且不可由调用方覆盖的六个身份字段。"""

    return {
        "attempt_ref": claim.identity.attempt_ref,
        "commit_kind": "build",
        "knowledge_version_ref": claim.knowledge_version_ref,
        "phase": phase,
        "space_ref": claim.identity.space_ref,
        "worker_start_ref": claim.identity.worker_start_ref,
    }


async def _complete_build_phase(
    *,
    endpoints: KnowledgeServiceEndpointsV1 | None,
    claim: BuildAttemptClaimV1,
    commit: Mapping[str, object],
    succeeded: bool,
    failure_code: str | None,
    expected_state: str,
    expected_retrieval_manifest_ref: str | None = None,
    expected_failure_code: str | None = None,
    control_finalization_failure: bool = False,
) -> BuildAttemptPhaseResultV1:
    """在独立事务内调用构建收尾函数，并严格恢复唯一十四列结果。"""

    try:
        commit_json = canonical_json_bytes_v1(commit).decode("utf-8")
        async with (
            open_postgres_async_transaction_connection(
                (
                    PostgresCredentialProfileV1.CONTROL_SERVICE
                    if control_finalization_failure or commit["phase"] in {"finalize_success", "finalize_failure"}
                    else PostgresCredentialProfileV1.IMPORT_BUILD_SERVICE
                ),
                endpoints=endpoints,
            ) as connection,
            connection.transaction(),
            connection.cursor() as cursor,
        ):
            await cursor.execute(
                """
                SELECT space_ref, attempt_ref, knowledge_version_ref, state,
                       collection_ref, writer_credential_ref, credential_expires_at,
                       worker_start_ref, heartbeat_boottime_ns, retrieval_manifest_ref,
                       failure_code, created_operation_ref, started_at, finished_at
                  FROM kb_control.complete_build_attempt(
                      %s::jsonb, %s::boolean, %s::text
                  )
                """,
                (commit_json, succeeded, failure_code),
            )
            row = await cursor.fetchone()
            # 返回值只有在领域与本次请求身份均通过后才允许事务提交。
            if row is None:
                raise PostgresBuildAttemptCompletionError("build_attempt_completion_row_missing")
            result = _phase_result_from_row(
                row,
                claim=claim,
                expected_state=expected_state,
            )
            if result.retrieval_manifest_ref != expected_retrieval_manifest_ref:
                raise PostgresBuildAttemptCompletionError("build_attempt_completion_manifest_changed")
            if result.failure_code != expected_failure_code:
                raise PostgresBuildAttemptCompletionError("build_attempt_completion_failure_code_changed")
            return result
    except PostgresBuildAttemptCompletionError:
        raise
    except Exception as error:
        # 事务上下文已完成退出；只有明确的业务拒绝可走失败撤权，连接和提交断线仍是未知。
        if commit["phase"] in {"append_evidence_batch", "append_file_receipts", "request_success_revoke"} and (
            isinstance(error, PostgresStatementRejectedError)
            or isinstance(error, PostgresStatementExecutionError) and error.sqlstate == "P0001"
        ):
            raise BuildAttemptWriteRejected("vector_build_database_rejected") from error
        code = (error.failure_code if isinstance(error, PostgresStatementRejectedError)
                else getattr(getattr(error, "diag", None), "message_primary", None))
        if commit["phase"] == "finalize_success" and code in {
            "build_governance_review_missing",
            "build_governance_review_universe_changed",
            "build_access_revision_mismatch",
            "freshness_source_universe_mismatch",
            "build_source_universe_mismatch",
        }:
            raise BuildFinalizationInvalidated(code) from error
        raise PostgresBuildAttemptCompletionError("build_attempt_completion_database_failed") from error


def _phase_result_from_row(
    row: Sequence[object],
    *,
    claim: BuildAttemptClaimV1,
    expected_state: str,
) -> BuildAttemptPhaseResultV1:
    """逐列转换完成函数返回的十四列，并核对领取时全部身份。"""

    if len(row) != 14:
        raise PostgresBuildAttemptCompletionError("build_attempt_completion_column_count_invalid")
    try:
        result = BuildAttemptPhaseResultV1(
            space_ref=str(row[0]),
            attempt_ref=str(row[1]),
            knowledge_version_ref=str(row[2]),
            state=str(row[3]),
            collection_ref=str(row[4]),
            writer_credential_ref=str(row[5]),
            credential_expires_at=_require_utc(row[6], field_name="credential_expires_at"),
            worker_start_ref=str(row[7]),
            heartbeat_boottime_ns=_require_boottime(row[8]),
            retrieval_manifest_ref=None if row[9] is None else str(row[9]),
            failure_code=None if row[10] is None else str(row[10]),
            created_operation_ref=str(row[11]),
            started_at=_require_utc(row[12], field_name="started_at"),
            finished_at=None if row[13] is None else _require_utc(row[13], field_name="finished_at"),
        )
    except Exception as error:
        raise PostgresBuildAttemptCompletionError("build_attempt_completion_contract_invalid") from error
    identity = claim.identity
    if (
        result.space_ref != identity.space_ref
        or result.attempt_ref != identity.attempt_ref
        or result.knowledge_version_ref != claim.knowledge_version_ref
        or result.collection_ref != identity.collection_ref
        or result.writer_credential_ref != identity.writer_credential_ref
        or result.credential_expires_at != identity.credential_expires_at
        or result.worker_start_ref != identity.worker_start_ref
        or result.heartbeat_boottime_ns != claim.heartbeat_boottime_ns
        or result.created_operation_ref != claim.created_operation_ref
        or result.started_at != identity.started_at
        or result.state != expected_state
    ):
        raise PostgresBuildAttemptCompletionError("build_attempt_completion_identity_changed")
    return result


def _require_completion_claim(value: object) -> BuildAttemptClaimV1:
    """把领取值对象的任何异常统一转换为完成适配器错误。"""

    try:
        return _require_claim(value)
    except Exception as error:
        raise PostgresBuildAttemptCompletionError("build_attempt_completion_claim_invalid") from error


def _prepare_evidence_batch(
    value: object,
) -> tuple[tuple[dict[str, object], ...], bytes]:
    """验证并复制证据单元，同时返回唯一一次编码的规范数组字节供摘要和载荷共用。"""

    try:
        if not isinstance(value, Sequence) or isinstance(value, str | bytes | bytearray):
            raise PostgresBuildAttemptCompletionError("build_evidence_units_invalid")
        if not 1 <= len(value) <= 16:
            raise PostgresBuildAttemptCompletionError("build_evidence_units_invalid")
        rows: list[dict[str, object]] = []
        refs: list[str] = []
        for raw_item in value:
            if not isinstance(raw_item, Mapping):
                raise PostgresBuildAttemptCompletionError("build_evidence_unit_invalid")
            item: dict[str, object] = {}
            for key, nested in raw_item.items():
                if not isinstance(key, str):
                    raise PostgresBuildAttemptCompletionError("build_evidence_unit_invalid")
                item[key] = nested
            fields = set(item)
            if not fields >= _EVIDENCE_REQUIRED_FIELDS or not fields <= _EVIDENCE_ALLOWED_FIELDS:
                raise PostgresBuildAttemptCompletionError("build_evidence_unit_fields_invalid")
            evidence_ref = _require_completion_uuid(item["evidence_unit_ref"], field_name="evidence_unit_ref")
            _require_completion_uuid(item["material_ref"], field_name="material_ref")
            parent_ref = item.get("parent_unit_ref")
            if parent_ref is not None:
                validated_parent_ref = _require_completion_uuid(
                    parent_ref,
                    field_name="parent_unit_ref",
                )
                if validated_parent_ref == evidence_ref:
                    raise PostgresBuildAttemptCompletionError("build_evidence_parent_cycle")
            _require_raw_sha256(item["unit_identity_digest_hex"], field_name="unit_identity_digest_hex")
            _require_raw_sha256(item["point_write_digest_hex"], field_name="point_write_digest_hex")
            _require_raw_sha256(item["retrieval_input_digest_hex"], field_name="retrieval_input_digest_hex")
            content_digest_hex = _require_raw_sha256(
                item["content_digest_hex"],
                field_name="content_digest_hex",
            )
            _require_raw_sha256(
                item["required_relations_digest_hex"],
                field_name="required_relations_digest_hex",
            )
            unit_ordinal = _require_nonnegative_bigint(
                item["unit_ordinal"],
                field_name="unit_ordinal",
            )
            token_range = _require_exact_json_mapping(
                item["token_range"],
                expected_fields=_TOKEN_RANGE_FIELDS,
                field_name="token_range",
            )
            start_token = _require_nonnegative_bigint(
                token_range["start_token"],
                field_name="start_token",
            )
            end_token = _require_nonnegative_bigint(
                token_range["end_token_exclusive"],
                field_name="end_token_exclusive",
            )
            content_byte_range = _require_exact_json_mapping(
                item["content_byte_range"],
                expected_fields=_CONTENT_BYTE_RANGE_FIELDS,
                field_name="content_byte_range",
            )
            start_byte = _require_nonnegative_bigint(
                content_byte_range["start_byte"],
                field_name="start_byte",
            )
            end_byte = _require_nonnegative_bigint(
                content_byte_range["end_byte_exclusive"],
                field_name="end_byte_exclusive",
            )
            token_count = _require_postgres_positive_integer(
                item["token_count"],
                field_name="token_count",
            )
            if end_token <= start_token or token_count != end_token - start_token:
                raise PostgresBuildAttemptCompletionError("token_range_invalid")
            if end_byte <= start_byte:
                raise PostgresBuildAttemptCompletionError("content_byte_range_invalid")
            for field_name in (
                "content_object_ref",
                "parent_stable_locator_ref",
                "stable_locator_ref",
                "unit_kind",
            ):
                _require_completion_text(item[field_name], field_name=field_name)
            if item["content_object_ref"] != "sha256:" + content_digest_hex:
                raise PostgresBuildAttemptCompletionError("content_object_ref_invalid")
            item["unit_ordinal"] = unit_ordinal
            item["token_range"] = token_range
            item["content_byte_range"] = content_byte_range
            rows.append(item)
            refs.append(evidence_ref)
        expected_refs = sorted(set(refs), key=lambda item: uuid.UUID(item).bytes)
        if refs != expected_refs:
            raise PostgresBuildAttemptCompletionError("build_evidence_unit_order_invalid")
        return tuple(rows), _canonical_evidence_batch_bytes(rows)
    except PostgresBuildAttemptCompletionError:
        raise
    except Exception as error:
        raise PostgresBuildAttemptCompletionError("build_evidence_units_invalid") from error


def _prepare_retrieval_manifest(
    value: object,
    *,
    expected_collection_ref: str,
) -> dict[str, object]:
    """验证检索清单闭集与完整规范降级声明，数据库另行核对当前清单。"""

    result = _require_exact_json_mapping(
        value,
        expected_fields=_RETRIEVAL_MANIFEST_FIELDS,
        field_name="retrieval_manifest",
    )
    _require_completion_uuid(result["retrieval_manifest_ref"], field_name="retrieval_manifest_ref")
    if result["collection_ref"] != expected_collection_ref:
        raise PostgresBuildAttemptCompletionError("retrieval_manifest_collection_ref_invalid")
    for field_name in ("point_count", "evidence_unit_count"):
        _require_positive_int(result[field_name], field_name=field_name)
    for field_name in (
        "collection_schema_digest_hex",
        "manifest_digest_hex",
        "point_evidence_inventory_digest_hex",
        "qdrant_record_inventory_digest_hex",
        "index_finalization_record_digest_hex",
    ):
        _require_raw_sha256(result[field_name], field_name=field_name)
    _require_hex_bytes(
        result["manifest_digest_input_canonical_bytes_hex"],
        field_name="manifest_digest_input_canonical_bytes_hex",
    )
    declaration = _require_hex_bytes(
        result["non_retrievable_segments_canonical_bytes_hex"],
        field_name="non_retrievable_segments_canonical_bytes_hex",
    )
    try:
        read_non_retrievable_segments_v1(bytes.fromhex(declaration))
    except KnowledgeContractError as error:
        raise PostgresBuildAttemptCompletionError("build_non_retrievable_segments_invalid") from error
    return result


def _prepare_freshness_snapshot(value: object) -> dict[str, object]:
    """验证时效快照及其来源项的 SQL 固定字段集合。"""

    result = _require_exact_json_mapping(
        value,
        expected_fields=_FRESHNESS_SNAPSHOT_FIELDS,
        field_name="freshness_snapshot",
    )
    _require_completion_uuid(result["freshness_snapshot_ref"], field_name="freshness_snapshot_ref")
    _require_positive_int(result["access_revision"], field_name="access_revision")
    for field_name in ("evaluated_at", "valid_through"):
        if field_name == "evaluated_at" or result[field_name] is not None:
            _require_completion_text(result[field_name], field_name=field_name)
    for field_name in (
        "freshness_policy_digest_hex",
        "snapshot_digest_hex",
        "source_version_universe_digest_hex",
        "supersession_digest_hex",
    ):
        _require_raw_sha256(result[field_name], field_name=field_name)
    _require_hex_bytes(
        result["snapshot_digest_input_canonical_bytes_hex"],
        field_name="snapshot_digest_input_canonical_bytes_hex",
    )
    raw_items = result["source_items"]
    if not isinstance(raw_items, Sequence) or isinstance(raw_items, str | bytes | bytearray) or not raw_items:
        raise PostgresBuildAttemptCompletionError("freshness_source_items_invalid")
    items: list[dict[str, object]] = []
    source_keys: list[bytes] = []
    for raw_item in raw_items:
        item = _require_exact_json_mapping(
            raw_item,
            expected_fields=_FRESHNESS_SOURCE_ITEM_FIELDS,
            field_name="freshness_source_item",
        )
        source_ref = _require_completion_uuid(item["source_ref"], field_name="source_ref")
        source_version_ref = _require_completion_uuid(
            item["source_version_ref"],
            field_name="source_version_ref",
        )
        if item["access_state"] != "readable" or item["currentness"] != "current":
            raise PostgresBuildAttemptCompletionError("freshness_source_item_state_invalid")
        business_effective_at = item["business_effective_at"]
        if business_effective_at is not None:
            _require_completion_text(
                business_effective_at,
                field_name="business_effective_at",
            )
        _require_completion_text(item["business_timezone"], field_name="business_timezone")
        if item["conflict_group_ref"] is not None:
            _require_completion_uuid(item["conflict_group_ref"], field_name="freshness_conflict_group_ref")
        _require_completion_text(item["rights_effective_at"], field_name="rights_effective_at")
        if item["rights_expires_at"] is not None:
            _require_completion_text(item["rights_expires_at"], field_name="rights_expires_at")
        items.append(item)
        source_keys.append(uuid.UUID(source_ref).bytes + uuid.UUID(source_version_ref).bytes)
    if source_keys != sorted(set(source_keys)):
        raise PostgresBuildAttemptCompletionError("freshness_source_item_order_invalid")
    result["source_items"] = items
    canonical_json_bytes_v1(result)
    return result


def _prepare_index_finalization_record(value: object) -> dict[str, object]:
    """验证封存证据的八个 SQL 固定字段。"""

    result = _require_exact_json_mapping(
        value,
        expected_fields=_INDEX_FINALIZATION_RECORD_FIELDS,
        field_name="index_finalization_record",
    )
    for field_name in ("expected_record_count", "qdrant_record_count"):
        _require_positive_int(result[field_name], field_name=field_name)
    for field_name in (
        "expected_record_inventory_digest_hex",
        "postgres_evidence_inventory_digest_hex",
        "qdrant_record_inventory_digest_hex",
    ):
        _require_raw_sha256(result[field_name], field_name=field_name)
    _require_hex_bytes(
        result["index_finalization_record_canonical_bytes_hex"],
        field_name="index_finalization_record_canonical_bytes_hex",
    )
    for field_name in (
        "temporary_attempt_resources_zero",
        "writer_credential_negative_probe_verified",
    ):
        if result[field_name] is not True:
            raise PostgresBuildAttemptCompletionError(f"{field_name}_invalid")
    return result


def _require_exact_json_mapping(
    value: object,
    *,
    expected_fields: frozenset[str],
    field_name: str,
) -> dict[str, object]:
    """复制文本键 JSON 对象，并要求字段集合逐项等于 SQL 合同。"""

    try:
        if not isinstance(value, Mapping):
            raise PostgresBuildAttemptCompletionError(f"{field_name}_invalid")
        result: dict[str, object] = {}
        for key, nested in value.items():
            if not isinstance(key, str):
                raise PostgresBuildAttemptCompletionError(f"{field_name}_invalid")
            result[key] = nested
        if set(result) != expected_fields:
            raise PostgresBuildAttemptCompletionError(f"{field_name}_fields_invalid")
        canonical_json_bytes_v1(result)
        return result
    except PostgresBuildAttemptCompletionError:
        raise
    except Exception as error:
        raise PostgresBuildAttemptCompletionError(f"{field_name}_invalid") from error


def _require_failure_code(value: object) -> str:
    """要求 SQL 接受的固定小写失败代码。"""

    if not isinstance(value, str) or _FAILURE_CODE.fullmatch(value) is None:
        raise PostgresBuildAttemptCompletionError("build_failure_code_invalid")
    return value


def _require_completion_uuid(value: object, *, field_name: str) -> str:
    """要求规范小写 UUIDv7。"""

    try:
        return require_uuidv7_v1(value, field_name=field_name)
    except KnowledgeContractError:
        raise PostgresBuildAttemptCompletionError(f"{field_name}_invalid") from None


def _require_raw_sha256(value: object, *, field_name: str) -> str:
    """要求不带算法前缀的 64 位小写 SHA-256 十六进制。"""

    if not isinstance(value, str) or _RAW_SHA256.fullmatch(value) is None:
        raise PostgresBuildAttemptCompletionError(f"{field_name}_invalid")
    return value


def _require_hex_bytes(value: object, *, field_name: str) -> str:
    """要求非空、偶数字符的小写十六进制字节表示。"""

    if (
        not isinstance(value, str)
        or not value
        or len(value) % 2 != 0
        or any(character not in "0123456789abcdef" for character in value)
    ):
        raise PostgresBuildAttemptCompletionError(f"{field_name}_invalid")
    return value


def _require_positive_int(value: object, *, field_name: str) -> int:
    """拒绝布尔伪整数、零值和负值。"""

    if type(value) is not int or value <= 0:
        raise PostgresBuildAttemptCompletionError(f"{field_name}_invalid")
    return value


def _require_nonnegative_bigint(value: object, *, field_name: str) -> int:
    """要求可无损写入 PostgreSQL signed bigint 的非负整数。"""

    if type(value) is not int or not 0 <= value <= _SIGNED_BIGINT_MAX:
        raise PostgresBuildAttemptCompletionError(f"{field_name}_invalid")
    return value


def _require_postgres_positive_integer(value: object, *, field_name: str) -> int:
    """要求可无损写入现有 PostgreSQL integer 列的正整数。"""

    if type(value) is not int or not 0 < value <= _POSTGRES_INTEGER_MAX:
        raise PostgresBuildAttemptCompletionError(f"{field_name}_invalid")
    return value


def _canonical_evidence_batch_bytes(value: Sequence[Mapping[str, object]]) -> bytes:
    """规范拼接已验证对象数组，保持公共规范函数的对象型窄入口。"""

    return b"[" + b",".join(canonical_json_bytes_v1(item) for item in value) + b"]"


def _require_completion_text(value: object, *, field_name: str) -> str:
    """要求非空且不含控制字符的 JSON 文本。"""

    if not isinstance(value, str) or not value or any(ord(character) < 32 for character in value):
        raise PostgresBuildAttemptCompletionError(f"{field_name}_invalid")
    return value


@asynccontextmanager
async def _claim_or_heartbeat(
    *,
    endpoints: KnowledgeServiceEndpointsV1,
    space_ref: str,
    attempt_ref: str,
    worker_start_ref: str,
    heartbeat_boottime_ns: int,
) -> AsyncIterator[Sequence[object]]:
    """保持固定函数调用事务打开，直到领取或续持的全部返回身份核对完成。"""

    try:
        async with (
            open_postgres_async_transaction_connection(
                PostgresCredentialProfileV1.IMPORT_BUILD_SERVICE,
                endpoints=endpoints,
            ) as connection,
            connection.transaction(),
            connection.cursor() as cursor,
        ):
            await cursor.execute(
                """
                SELECT result_space_ref, result_attempt_ref,
                       result_knowledge_version_ref, result_state,
                       result_collection_ref, result_writer_credential_ref,
                       result_credential_expires_at, result_worker_start_ref,
                       result_heartbeat_boottime_ns, result_retrieval_manifest_ref,
                       result_failure_code, result_created_operation_ref,
                       result_started_at, result_finished_at
                  FROM kb_control.claim_build_attempt(
                      'claim_or_heartbeat', NULL::uuid, %s::uuid, %s::uuid,
                      %s::uuid, %s::bigint, NULL::uuid
                  )
                """,
                (space_ref, attempt_ref, worker_start_ref, heartbeat_boottime_ns),
            )
            row = await cursor.fetchone()
            if row is None:
                raise PostgresBuildAttemptAuthorityError("build_attempt_claim_row_missing")
            yield row
    except PostgresBuildAttemptAuthorityError:
        raise
    except Exception as error:
        raise PostgresBuildAttemptAuthorityError("build_attempt_database_operation_failed") from error


def _claim_from_row(
    row: Sequence[object],
    *,
    expected_space_ref: str,
    expected_attempt_ref: str,
    expected_worker_start_ref: str,
    expected_heartbeat_boottime_ns: int,
) -> BuildAttemptClaimV1:
    """严格还原受控函数返回的十四列运行中任务。"""

    if len(row) != 14:
        raise PostgresBuildAttemptAuthorityError("build_attempt_claim_column_count_invalid")
    if row[9] is not None or row[10] is not None or row[13] is not None:
        raise PostgresBuildAttemptAuthorityError("build_attempt_claim_terminal_fields_present")
    heartbeat = _require_boottime(row[8])
    if heartbeat != expected_heartbeat_boottime_ns:
        raise PostgresBuildAttemptAuthorityError("build_attempt_heartbeat_value_changed")
    try:
        identity = BuildAttemptIdentityV1(
            space_ref=str(row[0]),
            attempt_ref=str(row[1]),
            collection_ref=_require_text(row[4], field_name="collection_ref"),
            writer_credential_ref=str(row[5]),
            started_at=_require_utc(row[12], field_name="started_at"),
            credential_expires_at=_require_utc(row[6], field_name="credential_expires_at"),
            worker_start_ref=str(row[7]),
            state=_require_text(row[3], field_name="state"),
        )
    except KnowledgeContractError as error:
        raise PostgresBuildAttemptAuthorityError("build_attempt_claim_contract_invalid") from error
    if (
        identity.space_ref != expected_space_ref
        or identity.attempt_ref != expected_attempt_ref
        or identity.worker_start_ref != expected_worker_start_ref
    ):
        raise PostgresBuildAttemptAuthorityError("build_attempt_claim_identity_changed")
    try:
        return BuildAttemptClaimV1(
            identity=identity,
            knowledge_version_ref=str(row[2]),
            created_operation_ref=str(row[11]),
            heartbeat_boottime_ns=heartbeat,
        )
    except KnowledgeContractError as error:
        raise PostgresBuildAttemptAuthorityError("build_attempt_claim_contract_invalid") from error


def _require_claim(value: object) -> BuildAttemptClaimV1:
    """拒绝宽泛对象或已经改变的领取结果。"""

    if not isinstance(value, BuildAttemptClaimV1):
        raise PostgresBuildAttemptAuthorityError("build_attempt_claim_invalid")
    try:
        BuildAttemptClaimV1(
            identity=value.identity,
            knowledge_version_ref=value.knowledge_version_ref,
            created_operation_ref=value.created_operation_ref,
            heartbeat_boottime_ns=value.heartbeat_boottime_ns,
        )
    except KnowledgeContractError as error:
        raise PostgresBuildAttemptAuthorityError("build_attempt_claim_invalid") from error
    return value


def _require_uuidv7(value: object, *, field_name: str) -> str:
    """要求规范小写 UUIDv7。"""

    try:
        return require_uuidv7_v1(value, field_name=field_name)
    except KnowledgeContractError:
        raise PostgresBuildAttemptAuthorityError(f"{field_name}_invalid") from None


def _require_boottime(value: object) -> int:
    """要求正整数 ``CLOCK_BOOTTIME`` 纳秒值。"""

    if type(value) is not int or value <= 0:
        raise PostgresBuildAttemptAuthorityError("heartbeat_boottime_ns_invalid")
    return value


def _require_utc(value: object, *, field_name: str) -> datetime:
    """要求 PostgreSQL 返回带时区的 UTC 时间。"""

    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() != UTC.utcoffset(value):
        raise PostgresBuildAttemptAuthorityError(f"{field_name}_invalid")
    return value


def _require_text(value: object, *, field_name: str) -> str:
    """要求非空且不含控制字符的数据库文本。"""

    if not isinstance(value, str) or not value or any(ord(character) < 32 for character in value):
        raise PostgresBuildAttemptAuthorityError(f"{field_name}_invalid")
    return value
