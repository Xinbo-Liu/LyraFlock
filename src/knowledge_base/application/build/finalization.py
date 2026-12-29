"""在撤权和清理完成后独立重算清单，回读规范正文并提交版本采用。"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Mapping
from datetime import UTC, datetime

from agent_contracts.knowledge.primitives import (
    KnowledgeContractError,
    canonical_json_bytes_v1,
    decode_canonical_json_object_v1,
)
from agent_contracts.observability.phases import observe_runtime_phase_v1
from knowledge_base.application.build.coverage import BuildCoverageVerifierV1
from knowledge_base.domain.build.build_attempts import BuildAttemptClaimV1, BuildAttemptFailureStateV1
from knowledge_base.domain.build.build_inventory import EvidenceInventoryAccumulatorV2, VectorInventoryAccumulatorV1
from knowledge_base.domain.build.vector_build import BuildAttemptIdentityV1
from knowledge_base.domain.execution.task_result import read_task_result_uint64_v1
from knowledge_base.domain.query.source_freshness import build_freshness_projection_v1
from knowledge_base.ports.build_attempts import BuildAttemptCompletionPort
from knowledge_base.ports.build_finalization import (
    BuildFinalizationDeferred,
    BuildFinalizationInvalidated,
    BuildFinalizationReaderPort,
    CanonicalEvidenceVerifierPort,
)
from knowledge_base.ports.operation_authority import OperationAuthorityGuardPortV1, OperationAuthorityRevoked


class KnowledgeBuildFinalizationServiceV1:
    """一个命令恢复同一 revoking 尝试；SQL 对所有正式结果再次独立核验。"""

    def __init__(
        self,
        *,
        reader: BuildFinalizationReaderPort,
        completion: BuildAttemptCompletionPort,
        canonical: CanonicalEvidenceVerifierPort,
        coverage_factory: Callable[[], BuildCoverageVerifierV1],
        ref_factory: Callable[[], str],
        operation_authority: OperationAuthorityGuardPortV1,
    ) -> None:
        """注入唯一只读数据库、阶段完成端口及固定版本树读取者。

        参数:
            reader（BuildFinalizationReaderPort）表示持有同一只读持久快照并按固定字段分页的端口。
            completion（BuildAttemptCompletionPort）表示以控制凭据登记真实撤权清理及最终结果的固定动作端口。
            canonical（CanonicalEvidenceVerifierPort）表示只读访问同一已发布版本树并复核对象身份的端口。
            coverage_factory（Callable[[], BuildCoverageVerifierV1]）表示仅成功核验分支加载锁定分词器，
                并生成独立覆盖核验器的工厂。
            ref_factory（Callable[[], str]）表示产生阶段动作所需唯一 UUIDv7 引用的工厂。
            operation_authority（OperationAuthorityGuardPortV1）表示采用新候选前按原主体重新核验当前权限。
        """

        self._reader, self._completion, self._canonical, self._ref_factory = reader, completion, canonical, ref_factory
        self._coverage_factory = coverage_factory
        self._operation_authority = operation_authority

    async def finalize(self, *, operation_ref: str, attempt_ref: str) -> None:
        """只将确定失效的成功候选转入原失败清理；连接故障和未就绪状态保持可恢复。

        参数:
            operation_ref（str）表示持久操作记录中的构建操作 UUIDv7 引用。
            attempt_ref（str）表示已领取并须完整匹配的构建尝试 UUIDv7 引用。
        """

        try:
            with observe_runtime_phase_v1("finalizing", operation_ref=operation_ref, attempt_ref=attempt_ref):
                await self._finalize(operation_ref=operation_ref, attempt_ref=attempt_ref)
        except _CandidateFailure as error:
            await self._completion.request_finalization_failure(claim=error.claim, failure_code=error.code)

    async def _finalize(self, *, operation_ref: str, attempt_ref: str) -> None:
        """已登记撤权或清理仍在途时暂缓；损坏记录与真实故障保持失败。"""

        async with self._reader.open_snapshot(operation_ref=operation_ref, attempt_ref=attempt_ref) as snapshot:
            context = snapshot.context
            attempt = _mapping(context.get("attempt"))
            version = _mapping(context.get("knowledge_version"))
            space = _mapping(context.get("space"))
            if attempt.get("attempt_ref") != attempt_ref or attempt.get("created_operation_ref") != operation_ref:
                raise KnowledgeContractError("build_finalization_identity_mismatch")
            if attempt.get("state") == "succeeded":
                if not isinstance(attempt.get("retrieval_manifest_ref"), str):
                    raise KnowledgeContractError("build_finalization_success_identity_missing")
                return
            if attempt.get("state") != "revoking":
                raise KnowledgeContractError("build_finalization_not_revoking")
            claim = _original_claim(attempt)
            if (
                version.get("knowledge_version_ref") != claim.knowledge_version_ref
                or version.get("space_ref") != claim.identity.space_ref
            ):
                raise KnowledgeContractError("build_finalization_version_mismatch")
            tasks = context.get("writer_revoke_tasks")
            if not isinstance(tasks, list) or len(tasks) != 1:
                raise KnowledgeContractError("build_finalization_record_invalid")
            task = _mapping(tasks[0])
            payload = _mapping(task.get("payload"))
            if (
                payload.get("action_code") != "writer_credential_revoke"
                or payload.get("attempt_ref") != attempt_ref
                or payload.get("collection_ref") != claim.identity.collection_ref
                or payload.get("writer_credential_ref") != claim.identity.writer_credential_ref
                or payload.get("target_ref") != claim.identity.writer_credential_ref
            ):
                raise KnowledgeContractError("build_finalization_revoke_identity_mismatch")
            cleanup_obligations = context.get("cleanup_obligations")
            reason = _cleanup_reason(cleanup_obligations, _text(payload, "terminal_reason_code"))
            succeeded = reason == "successful_index_finalization"
            cleanup_pending = False
            try:
                _require_cleanup(cleanup_obligations, claim, succeeded=succeeded)
            except BuildFinalizationDeferred:
                cleanup_pending = True
            if task.get("state") == "running":
                raise BuildFinalizationDeferred("build_finalization_revoke_running")
            if task.get("state") in {"pending", "result_unknown"}:
                raise BuildFinalizationDeferred("build_finalization_revoke_pending")
            if task.get("state") != "succeeded":
                raise KnowledgeContractError("build_finalization_revoke_failed")
            observed = _mapping(payload.get("server_verified_result"))
            if observed.get("writer_credential_negative_probe_verified") is not True:
                raise KnowledgeContractError("build_finalization_revoke_not_ready")
            if (
                observed.get("attempt_ref") != attempt_ref
                or observed.get("collection_ref") != claim.identity.collection_ref
            ):
                raise KnowledgeContractError("build_finalization_revoke_identity_mismatch")
            if cleanup_pending:
                # 正常撤权的宿主在负向探针提交后还要提交两条已验证的退役回执。
                # 只给这两项目标交接时间。运行中和结果未知的义务交回删除服务。
                if succeeded and isinstance(cleanup_obligations, list) and all(
                    _mapping(row).get("outbox_state") in {"pending", "succeeded"} for row in cleanup_obligations
                ):
                    raise BuildFinalizationDeferred("build_finalization_retirement_pending")
                raise BuildFinalizationDeferred("build_finalization_cleanup_pending")
            # 格式异常属于观察记录不可用，不是资料失效；不得进入下方候选失败清理。
            observed_count = read_task_result_uint64_v1(observed.get("qdrant_record_count")) if succeeded else None
            if succeeded:
                try:
                    if (
                        space.get("state") != "active"
                        or space.get("pending_access_revision") is not None
                        or _integer(space, "access_revision") < _integer(version, "built_access_revision")
                    ):
                        raise KnowledgeContractError("build_finalization_access_changed")
                    evidence_inventory = EvidenceInventoryAccumulatorV2(
                        space_ref=claim.identity.space_ref,
                        knowledge_version_ref=claim.knowledge_version_ref,
                        attempt_ref=attempt_ref,
                    )
                    points = VectorInventoryAccumulatorV1(claim.identity.collection_ref)
                    objects: dict[str, int] = {}
                    async for row in snapshot.evidence():
                        evidence_inventory.append(row)
                        content_ref = _text(row, "content_object_ref")
                        ranges = _mapping(row.get("content_byte_range"))
                        size = _integer(ranges, "end_byte_exclusive") - _integer(ranges, "start_byte")
                        if size <= 0 or content_ref != "sha256:" + _text(row, "content_digest_hex"):
                            raise KnowledgeContractError("build_finalization_content_identity_invalid")
                        if content_ref in objects and objects[content_ref] != size:
                            raise KnowledgeContractError("build_finalization_content_size_conflict")
                        objects[content_ref] = size
                        # 下方覆盖核验从完整材料重算检索投影；此处只汇总同一登记摘要，不重复读取切片。
                        input_digest = "sha256:" + _text(row, "retrieval_input_digest_hex")
                        points.append(
                            point_ref=_text(row, "evidence_unit_ref"),
                            material_ref=_text(row, "material_ref"),
                            source_ref=_text(row, "source_ref"),
                            unit_identity_digest="sha256:" + _text(row, "unit_identity_digest_hex"),
                            dense_input_digest=input_digest,
                            lexical_input_digest=input_digest,
                            required_relations_digest="sha256:" + _text(row, "required_relations_digest_hex"),
                            point_write_digest="sha256:" + _text(row, "point_write_digest_hex"),
                        )
                    count, projection_digest, write_digest = points.result()
                    evidence_count, evidence_digest = evidence_inventory.result()
                    if (
                        count <= 0
                        or count != evidence_count
                        or observed_count != count
                        or observed.get("point_evidence_inventory_digest") != projection_digest
                        or observed.get("qdrant_record_inventory_digest") != write_digest
                    ):
                        raise KnowledgeContractError("build_three_way_inventory_mismatch")
                    non_retrievable_bytes = await self._coverage_factory().verify(
                        snapshot=snapshot, canonical=self._canonical, space_ref=claim.identity.space_ref,
                        knowledge_version_ref=claim.knowledge_version_ref, attempt_ref=attempt_ref,
                        proposed_bytes=_degradation_bytes(payload),
                        expected_objects=objects, expected_evidence_count=count,
                    )
                    self._canonical.verify(
                        space_ref=claim.identity.space_ref,
                        knowledge_version_ref=claim.knowledge_version_ref,
                        attempt_ref=attempt_ref,
                        expected_objects=objects,
                    )
                    sources = [dict(row) async for row in snapshot.sources()]
                    lineages = [dict(row) async for row in snapshot.lineages()]
                    freshness = build_freshness_projection_v1(
                        space_ref=claim.identity.space_ref,
                        knowledge_version_ref=claim.knowledge_version_ref,
                        access_revision=_integer(space, "access_revision"),
                        evaluated_at=_text(context, "observed_at"),
                        sources=sources,
                        lineages=lineages,
                        snapshot_ref=self._ref_factory(),
                    )
                    finalization: dict[str, object] = {
                        "expected_record_count": count,
                        "expected_record_inventory_digest_hex": write_digest[7:],
                        "postgres_evidence_inventory_digest_hex": evidence_digest[7:],
                        "qdrant_record_count": count,
                        "qdrant_record_inventory_digest_hex": write_digest[7:],
                        "temporary_attempt_resources_zero": True,
                        "writer_credential_negative_probe_verified": True,
                    }
                    record_bytes = canonical_json_bytes_v1(finalization)
                    finalization["index_finalization_record_canonical_bytes_hex"] = record_bytes.hex()
                    manifest_ref = self._ref_factory()
                    manifest_document: dict[str, object] = {
                        "schema_version": 1,
                        "space_ref": claim.identity.space_ref,
                        "retrieval_manifest_ref": manifest_ref,
                        "attempt_ref": attempt_ref,
                        "knowledge_version_ref": claim.knowledge_version_ref,
                        "collection_ref": claim.identity.collection_ref,
                        "point_count": count,
                        "evidence_unit_count": count,
                        "point_evidence_inventory_digest": projection_digest,
                        "qdrant_record_inventory_digest": write_digest,
                        "collection_schema_digest": _text(observed, "collection_schema_digest"),
                        "index_finalization_record_digest": "sha256:" + hashlib.sha256(record_bytes).hexdigest(),
                        "non_retrievable_segments": decode_canonical_json_object_v1(
                            non_retrievable_bytes, field_name="non_retrievable_segments",
                        ),
                    }
                    manifest_bytes = canonical_json_bytes_v1(manifest_document)
                    manifest: dict[str, object] = {
                        "retrieval_manifest_ref": manifest_ref,
                        "collection_ref": claim.identity.collection_ref,
                        "point_count": count,
                        "evidence_unit_count": count,
                        "point_evidence_inventory_digest_hex": projection_digest[7:],
                        "qdrant_record_inventory_digest_hex": write_digest[7:],
                        "collection_schema_digest_hex": _text(observed, "collection_schema_digest")[7:],
                        "index_finalization_record_digest_hex": hashlib.sha256(record_bytes).hexdigest(),
                        "manifest_digest_hex": hashlib.sha256(manifest_bytes).hexdigest(),
                        "manifest_digest_input_canonical_bytes_hex": manifest_bytes.hex(),
                        "non_retrievable_segments_canonical_bytes_hex": non_retrievable_bytes.hex(),
                    }
                except KnowledgeContractError as error:
                    raise _CandidateFailure(claim, str(error)) from error
        # 完成函数在独立写事务中复核当前访问、权利、来源全集、撤权结果与所有清理义务。
        if succeeded:
            try:
                await self._operation_authority.verify(operation_ref)
                await self._completion.finalize_success(
                    claim=claim,
                    retrieval_manifest=manifest,
                    freshness_snapshot=freshness,
                    index_finalization_record=finalization,
                )
            except (BuildFinalizationInvalidated, OperationAuthorityRevoked) as error:
                raise _CandidateFailure(claim, str(error)) from error
        else:
            await self._completion.finalize_failure(
                claim=claim,
                failure_code=reason,
                terminal_state=BuildAttemptFailureStateV1.ORPHANED
                if reason == "orphaned"
                else BuildAttemptFailureStateV1.FAILED,
            )


class _CandidateFailure(Exception):
    """携带已验证领取身份跨只读事务退出，随后才允许登记失败义务。"""

    def __init__(self, claim: BuildAttemptClaimV1, code: str) -> None:
        self.claim, self.code = claim, code
        super().__init__(code)


def _degradation_bytes(payload: Mapping[str, object]) -> bytes:
    """读取原撤权提交的完整降级声明，损坏字节进入同尝试失败清理。"""

    value = _text(payload, "non_retrievable_segments_canonical_bytes_hex")
    try:
        result = bytes.fromhex(value)
    except ValueError as error:
        raise KnowledgeContractError("build_non_retrievable_segments_invalid") from error
    if result.hex() != value:
        raise KnowledgeContractError("build_non_retrievable_segments_invalid")
    return result


def _cleanup_reason(value: object, revoke_reason: str) -> str:
    """升级失败保留原撤权记录，新增清理义务提供唯一失败原因。"""

    if not isinstance(value, list):
        raise KnowledgeContractError("build_finalization_record_invalid")
    reasons = {_text(_mapping(row), "terminal_reason_code") for row in value}
    failures = reasons - {"successful_index_finalization"}
    if len(failures) > 1 or failures and revoke_reason not in failures | {"successful_index_finalization"}:
        raise KnowledgeContractError("build_finalization_cleanup_reason_mismatch")
    return next(iter(failures)) if failures else revoke_reason


def _original_claim(row: Mapping[str, object]) -> BuildAttemptClaimV1:
    """从权威 revoking 行恢复原工作器领取身份；running 表示原领取快照而非当前状态。"""

    return BuildAttemptClaimV1(
        identity=BuildAttemptIdentityV1(
            space_ref=_text(row, "space_ref"),
            attempt_ref=_text(row, "attempt_ref"),
            collection_ref=_text(row, "collection_ref"),
            writer_credential_ref=_text(row, "writer_credential_ref"),
            started_at=_time(_text(row, "started_at")),
            credential_expires_at=_time(_text(row, "credential_expires_at")),
            worker_start_ref=_text(row, "worker_start_ref"),
            state="running",
        ),
        knowledge_version_ref=_text(row, "knowledge_version_ref"),
        created_operation_ref=_text(row, "created_operation_ref"),
        heartbeat_boottime_ns=_integer(row, "heartbeat_boottime_ns"),
    )


def _require_cleanup(value: object, claim: BuildAttemptClaimV1, *, succeeded: bool) -> None:
    """只接受同尝试所有义务均已独立核验消失，不把退出码当成删除证明。"""

    _require_cleanup_identity(value, claim, succeeded=succeeded)
    if not isinstance(value, list):
        raise KnowledgeContractError("build_finalization_record_invalid")
    pending = False
    for item in value:
        row = _mapping(item)
        kind = _text(row, "target_kind")
        state, outbox_state = row.get("state"), row.get("outbox_state")
        if state == outbox_state == "succeeded":
            result = _mapping(row.get("server_verified_result"))
            if (
                result.get("target_absent") is not True
                or result.get("obligation_ref") != row.get("obligation_ref")
                or result.get("target_kind") != kind
                or result.get("target_ref") != row.get("target_ref")
            ):
                raise KnowledgeContractError("build_finalization_cleanup_result_invalid")
        elif state in {"pending", "running", "result_unknown"} and outbox_state in {
            "pending", "running", "result_unknown"
        }:
            if row.get("server_verified_result") is not None:
                raise KnowledgeContractError("build_finalization_cleanup_result_invalid")
            pending = True
        else:
            raise KnowledgeContractError("build_finalization_cleanup_failed")
    if pending:
        raise BuildFinalizationDeferred("build_finalization_cleanup_pending")


def _require_cleanup_identity(value: object, claim: BuildAttemptClaimV1, *, succeeded: bool) -> None:
    """在等待在途任务前先排除缺项、重复和错目标清理记录。"""

    if not isinstance(value, list):
        raise KnowledgeContractError("build_finalization_record_invalid")
    required = {"build_workspace", "writer_credential"}
    if not succeeded:
        required.update({"cache", "qdrant_collection", "task_workspace", "canonical_content"})
    fixed = required if succeeded else required | {"snapshot_staging"}
    allowed = fixed if succeeded else fixed | {"evidence_content", "postgres_relation", "postgres_wal"}
    found: set[str] = set()
    obligation_refs: set[str] = set()
    targets: set[tuple[str, str]] = set()
    for item in value:
        row = _mapping(item)
        kind = _text(row, "target_kind")
        obligation_ref = _text(row, "obligation_ref")
        target_ref = _text(row, "target_ref")
        if kind not in allowed or obligation_ref in obligation_refs or (kind, target_ref) in targets:
            raise KnowledgeContractError("build_finalization_cleanup_identity_mismatch")
        obligation_refs.add(obligation_ref)
        targets.add((kind, target_ref))
        if kind in fixed:
            expected_ref = (
                claim.knowledge_version_ref
                if kind == "canonical_content"
                else claim.identity.writer_credential_ref
                if kind == "writer_credential"
                else claim.identity.collection_ref
                if kind == "qdrant_collection"
                else claim.identity.attempt_ref
            )
            if kind in found or row.get("target_ref") != expected_ref:
                raise KnowledgeContractError("build_finalization_cleanup_identity_mismatch")
            found.add(kind)
    if not required <= found:
        raise KnowledgeContractError("build_finalization_cleanup_identity_mismatch")


def _mapping(value: object) -> Mapping[str, object]:
    """只接受固定数据库对象形状。"""
    if not isinstance(value, Mapping):
        raise KnowledgeContractError("build_finalization_record_invalid")
    return value


def _text(row: Mapping[str, object], key: str) -> str:
    """读取必需文本，不提供缺省事实。"""
    value = row.get(key)
    if not isinstance(value, str) or not value:
        raise KnowledgeContractError("build_finalization_text_invalid")
    return value


def _integer(row: Mapping[str, object], key: str) -> int:
    """只接受数据库返回的非布尔整数。"""
    value = row.get(key)
    if type(value) is not int or value < 0:
        raise KnowledgeContractError("build_finalization_integer_invalid")
    return value


def _time(value: str) -> datetime:
    """统一 PostgreSQL UTC 时间，拒绝无时区值。"""
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None or parsed.utcoffset() != UTC.utcoffset(parsed):
        raise KnowledgeContractError("build_finalization_time_invalid")
    return parsed.astimezone(UTC)
