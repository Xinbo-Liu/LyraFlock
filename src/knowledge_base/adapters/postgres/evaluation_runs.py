"""评测运行、逐项观察和内容评阅的持久适配；正文始终随当前账户和来源授权读取。"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from hashlib import sha256
from typing import Literal

from agent_contracts.foundation.references import is_wire_safe_reference
from agent_contracts.knowledge.context import CurrentUserAccessSnapshotV1
from agent_contracts.knowledge.primitives import (
    KnowledgeContractError,
    canonical_json_bytes_v1,
    decode_canonical_json_object_v1,
    require_uuidv7_v1,
)
from agent_contracts.runtime.model_configuration import TaskModelBinding
from knowledge_base.adapters.postgres.connection import (
    open_postgres_async_transaction_connection,
)
from knowledge_base.adapters.postgres.contract import PostgresCredentialProfileV1
from knowledge_base.adapters.postgres.credentials import PostgresHostControlBindingV1
from knowledge_base.adapters.postgres.errors import postgres_command_errors_v1, postgres_read_errors_v1
from knowledge_base.adapters.postgres.protocol import AsyncPostgresCursorPort
from knowledge_base.domain.evaluation.evaluation_target import EvaluationTargetBindingV1
from knowledge_base.domain.execution.local_launcher import OneShotTaskInputV1
from knowledge_base.domain.execution.service_endpoints import KnowledgeServiceEndpointsV1
from knowledge_base.domain.governance.outbox import OutboxTaskTypeV1
from knowledge_base.evaluation.dataset_assets import EVALUATION_OBJECT_MAXIMUM_BYTES_V1, EvaluationDatasetDefinitionV1
from knowledge_base.evaluation.ending import EvaluationExecutionReceiptV1, EvaluationRunResourceObservationV1
from knowledge_base.evaluation.execution_input import (
    CalibrationSelectionV1,
    EvaluationAuthoritySourceV1,
    EvaluationRunDescriptorV1,
)
from knowledge_base.evaluation.policy import EVALUATION_AXES_V1, require_frozen_evaluation_policy_v1
from knowledge_base.evaluation.records import (
    EVALUATION_AXIS_RECORD_MAXIMUM_BYTES_V1,
    EvaluationRecordedAxisV1,
    read_evaluation_review_v1,
)
from knowledge_base.evaluation.review import EvaluationReviewV1
from knowledge_base.ports.evaluation_storage import (
    EVALUATION_RECORD_PAGE_SIZE_V1,
    EvaluationAuthorizedAxisV1,
    EvaluationAxisAccessV1,
    EvaluationAxisSummaryV1,
    EvaluationRunRecordV1,
)


def _scope(space_ref: str, organization: str, run_ref: str) -> tuple[str, str, str]:
    """固定业务身份作为绑定参数，拒绝空组织及非规范引用。"""
    require_uuidv7_v1(space_ref, field_name="space_ref")
    require_uuidv7_v1(run_ref, field_name="run_ref")
    if not is_wire_safe_reference(organization):
        raise KnowledgeContractError("evaluation_run_organization_invalid")
    return space_ref, organization, run_ref


def _axis(sample_ref: str, axis_code: str) -> tuple[str, str]:
    require_uuidv7_v1(sample_ref, field_name="sample_ref")
    if axis_code not in EVALUATION_AXES_V1:
        raise KnowledgeContractError("evaluation_axis_invalid")
    return sample_ref, axis_code


def _access(actor: CurrentUserAccessSnapshotV1) -> tuple[object, ...]:
    actor.verify_at(datetime.now(UTC))
    return (actor.identity_source, actor.user_account_ref, list(actor.department_refs), list(actor.position_refs),
            list(actor.effective_scope_refs), actor.expires_at)


def _bytes(value: object, maximum: int = EVALUATION_OBJECT_MAXIMUM_BYTES_V1) -> bytes:
    if not isinstance(value, bytes | memoryview) or not 0 < len(value) <= maximum:
        raise KnowledgeContractError("evaluation_record_unavailable")
    return bytes(value)


async def pending_evaluation_count_v1(endpoints: KnowledgeServiceEndpointsV1, refs: list[str]) -> int:
    """发布窗口内按受影响的对话绑定统计仍会调用旧端点的评测任务。"""
    async with (
        open_postgres_async_transaction_connection(PostgresCredentialProfileV1.MIGRATOR, endpoints=endpoints)
        as connection,
        connection.transaction(), connection.cursor() as cursor,
    ):
        await cursor.execute("SET TRANSACTION READ ONLY")
        await cursor.execute("SET LOCAL ROLE kb_control_owner")
        await cursor.execute(
            "SELECT count(*) FROM kb_control.outbox WHERE task_type='kb-release-evaluation-once' "
            "AND (state NOT IN ('succeeded','failed') OR (state='failed' AND next_attempt_at IS NOT NULL)) "
            "AND payload #>> '{model_binding,model_ref}' = ANY(%s)", (refs,),
        )
        row = await cursor.fetchone()
        if row is None or type(count := row[0]) is not int:
            raise ValueError("model_evaluation_count_unavailable")
        return count


class PostgresEvaluationRunRepositoryV1:
    """控制进程按原待办身份写入；查询凭据只有有界读取能力，没有运行或版本写权限。"""

    def __init__(self, *, endpoints: KnowledgeServiceEndpointsV1 | None = None,
                 profile: PostgresCredentialProfileV1 = PostgresCredentialProfileV1.CONTROL_SERVICE,
                 host_control: PostgresHostControlBindingV1 | None = None) -> None:
        if profile not in (PostgresCredentialProfileV1.CONTROL_SERVICE, PostgresCredentialProfileV1.QUERY_READER):
            raise KnowledgeContractError("evaluation_run_profile_invalid")
        self._endpoints, self._profile = endpoints, profile
        self._host_control = host_control

    @asynccontextmanager
    async def _transaction(self, *, write: bool = False) -> AsyncIterator[AsyncPostgresCursorPort]:
        """共享短事务设置，调用方法只能执行自身固定 SQL；不接受页面传来的查询。"""
        with postgres_command_errors_v1() if write else postgres_read_errors_v1():
            if write and self._profile is not PostgresCredentialProfileV1.CONTROL_SERVICE:
                raise KnowledgeContractError("evaluation_run_write_forbidden")
            async with (
                open_postgres_async_transaction_connection(
                    self._profile, endpoints=self._endpoints, host_control=self._host_control,
                ) as connection,
                connection.transaction(), connection.cursor() as cursor,
            ):
                if not write:
                    await cursor.execute("SET TRANSACTION READ ONLY")
                await cursor.execute("SET LOCAL statement_timeout='5s'")
                await cursor.execute("SET LOCAL lock_timeout='3s'")
                yield cursor

    async def begin(self, *, run_ref: str, definition: EvaluationDatasetDefinitionV1,
                    target: EvaluationTargetBindingV1, policy_canonical_bytes: bytes,
                    authority_source: Literal["application", "workbench"],
                    actor: CurrentUserAccessSnapshotV1) -> bool:
        """原待办、候选和定义在数据库中共同核验；重传不更换输入。"""
        actor.verify_at(datetime.now(UTC))
        if target.space_ref != definition.space_ref:
            raise KnowledgeContractError("evaluation_run_input_invalid")
        policy = require_frozen_evaluation_policy_v1(policy_canonical_bytes)
        if policy["evaluator_artifact_digest"] != target.implementation_artifact_digest:
            raise KnowledgeContractError("evaluation_run_input_invalid")
        scope = _scope(target.space_ref, actor.organization_context_ref, run_ref)
        async with self._transaction(write=True) as cursor:
            await cursor.execute("SELECT kb_control.begin_evaluation_run_v1(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (*scope, definition.dataset_ref, bytes.fromhex(definition.identity_digest[7:]),
                 target.canonical_bytes(), policy_canonical_bytes, authority_source,
                 actor.identity_source, actor.user_account_ref, list(actor.effective_scope_refs)))
            row = await cursor.fetchone()
        if row is None or type(row[0]) is not bool:
            raise KnowledgeContractError("evaluation_run_identity_conflict")
        return row[0]

    async def read_execution_descriptor(self, task_input: OneShotTaskInputV1, *, organization_context_ref: str,
                                        implementation_artifact_digest: str, implementation_lock_digest: str,
                                        authority_source: EvaluationAuthoritySourceV1) -> EvaluationRunDescriptorV1:
        """宿主只沿已领取任务取得冻结构建和定义，制品身份来自原安装核验；不从网页或最新版本推断。"""
        if (self._profile is not PostgresCredentialProfileV1.CONTROL_SERVICE
                or task_input.task_code != OutboxTaskTypeV1.RELEASE_EVALUATION.value
                or not is_wire_safe_reference(organization_context_ref)):
            raise KnowledgeContractError("evaluation_run_task_conflict")
        async with self._transaction() as cursor:
            await cursor.execute("SELECT * FROM kb_control.read_evaluation_execution_input_v1(%s,%s,%s,%s,%s,%s)",
                (task_input.outbox_ref, task_input.operation_ref, task_input.attempt_count,
                 task_input.database_claimed_at, canonical_json_bytes_v1(task_input.task_input_object()),
                 organization_context_ref))
            row = await cursor.fetchone()
        if row is None or len(row) != 7 or type(row[2]) is not int:
            raise KnowledgeContractError("evaluation_run_task_conflict")
        target = EvaluationTargetBindingV1.for_build(space_ref=str(row[0]), knowledge_version_ref=str(row[1]),
            built_access_revision=row[2], build_input_digest="sha256:" + _bytes(row[3], 32).hex(),
            retrieval_manifest_digest="sha256:" + _bytes(row[4], 32).hex(),
            implementation_artifact_digest=implementation_artifact_digest,
            implementation_lock_digest=implementation_lock_digest)
        return EvaluationRunDescriptorV1(task_input.outbox_ref, target, str(row[5]),
                                         "sha256:" + _bytes(row[6], 32).hex(), authority_source,
                                         model_binding=TaskModelBinding.from_canonical_object(
                                             task_input.task_input_object().get("model_binding")))

    async def read_calibration_target(self, selection: CalibrationSelectionV1, *,
                                      implementation_artifact_digest: str,
                                      implementation_lock_digest: str) -> tuple[EvaluationTargetBindingV1, str, str]:
        """从原采用构建取得封存目标、责任操作和实际空间组织；不接受安装级组织覆盖。"""
        if (
            self._profile is not PostgresCredentialProfileV1.CONTROL_SERVICE
            or type(selection) is not CalibrationSelectionV1
        ):
            raise KnowledgeContractError("calibration_target_unavailable")
        async with self._transaction() as cursor:
            await cursor.execute("SELECT * FROM kb_control.read_calibration_target_v1(%s,%s,%s,%s)",
                (selection.space_ref, selection.knowledge_version_ref,
                 selection.dataset_ref, bytes.fromhex(selection.definition_digest[7:])))
            row = await cursor.fetchone()
            extra = await cursor.fetchone()
        if (row is None or extra is not None or len(row) != 5 or type(row[0]) is not int
                or not isinstance(row[4], str) or not is_wire_safe_reference(row[4])):
            raise KnowledgeContractError("calibration_target_unavailable")
        revision, build, manifest, operation, organization = row
        assert isinstance(revision, int)
        assert isinstance(organization, str)
        target = EvaluationTargetBindingV1.for_build(
            space_ref=selection.space_ref, knowledge_version_ref=selection.knowledge_version_ref,
            built_access_revision=revision, build_input_digest="sha256:" + _bytes(build, 32).hex(),
            retrieval_manifest_digest="sha256:" + _bytes(manifest, 32).hex(),
            implementation_artifact_digest=implementation_artifact_digest,
            implementation_lock_digest=implementation_lock_digest,
        )
        require_uuidv7_v1(str(operation), field_name="calibration_operation_ref")
        return target, str(operation), organization

    async def save_axis(self, *, run_ref: str, space_ref: str, record: EvaluationRecordedAxisV1,
                        actor: CurrentUserAccessSnapshotV1) -> str:
        """只保存一项实际观察，派生正文与来源关联同事务提交。"""
        scope = _scope(space_ref, actor.organization_context_ref, run_ref)
        raw = _bytes(record.canonical_bytes(), EVALUATION_AXIS_RECORD_MAXIMUM_BYTES_V1)
        async with self._transaction(write=True) as cursor:
            await cursor.execute("SELECT kb_control.save_evaluation_axis_v1(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                                 (*scope, raw, *_access(actor)))
            row = await cursor.fetchone()
        if row is None or _bytes(row[0], 32) != sha256(raw).digest():
            raise KnowledgeContractError("evaluation_axis_identity_conflict")
        return "sha256:" + sha256(raw).hexdigest()

    async def finish(self, *, run_ref: str, space_ref: str, organization_context_ref: str,
                     failure_code: str | None, resources: EvaluationRunResourceObservationV1 | None = None) -> None:
        """记录开发评测执行结束；评阅进度与空间活动版本状态独立。"""
        scope = _scope(space_ref, organization_context_ref, run_ref)
        async with self._transaction(write=True) as cursor:
            await cursor.execute("SELECT kb_control.finish_evaluation_observations_v1(%s,%s,%s,%s,%s)",
                                 (*scope, failure_code, None if resources is None else
                                  canonical_json_bytes_v1(resources.to_object())))

    async def read_run(self, *, run_ref: str, space_ref: str,
                       organization_context_ref: str) -> EvaluationRunRecordV1:
        """读取一条评测运行的冻结目标、执行终态、策略与资源事实。"""
        scope = _scope(space_ref, organization_context_ref, run_ref)
        async with self._transaction() as cursor:
            await cursor.execute("SELECT dataset_ref,definition_digest,target_canonical_bytes,authority_source,"
                "created_by,created_by_identity_source,created_at,execution_finished_at,"
                "failure_code,policy_canonical_bytes,"
                "resource_canonical_bytes "
                "FROM kb_control.read_evaluation_run_v1(%s,%s,%s)", scope)
            row = await cursor.fetchone()
        if (row is None or row[3] not in ("application", "workbench") or not isinstance(row[4], str)
                or row[5] not in ("workbench",)
                or not isinstance(row[6], datetime) or (row[7] is not None and not isinstance(row[7], datetime))
                or (row[8] is not None and not isinstance(row[8], str))):
            raise KnowledgeContractError("evaluation_run_unavailable")
        target = EvaluationTargetBindingV1.from_canonical_bytes(_bytes(row[2], 16384))
        if target.space_ref != space_ref:
            raise KnowledgeContractError("evaluation_run_identity_conflict")
        policy_raw = _bytes(row[9], 65536)
        require_frozen_evaluation_policy_v1(policy_raw)
        resources = None if row[10] is None else EvaluationRunResourceObservationV1.from_object(
            decode_canonical_json_object_v1(_bytes(row[10], 1024), field_name="evaluation_resources"))
        return EvaluationRunRecordV1(run_ref, str(row[0]), "sha256:" + _bytes(row[1], 32).hex(), target, policy_raw,
                                    row[3], row[4], row[6], row[7], row[8], resources,
                                    created_by_identity_source=row[5])

    async def read_review_input_digest(self, *, run_ref: str, space_ref: str,
                                       organization_context_ref: str) -> str:
        """不读取答案；固定函数在同一事务汇总实际内容身份、退役状态和评阅修订。"""
        scope = _scope(space_ref, organization_context_ref, run_ref)
        async with self._transaction() as cursor:
            await cursor.execute("SELECT kb_control.read_evaluation_review_input_v1(%s,%s,%s)", scope)
            row = await cursor.fetchone()
        if row is None:
            raise KnowledgeContractError("evaluation_run_unavailable")
        return "sha256:" + _bytes(row[0], 32).hex()

    async def read_execution_receipt(self, *, run_ref: str, space_ref: str,
                                     organization_context_ref: str) -> EvaluationExecutionReceiptV1 | None:
        """只读原任务已经独立核验并采纳的退出事实，普通轮询不加载评测正文。"""
        scope = _scope(space_ref, organization_context_ref, run_ref)
        async with self._transaction() as cursor:
            await cursor.execute("SELECT execution_receipt_canonical_bytes "
                "FROM kb_control.read_evaluation_run_v1(%s,%s,%s)", scope)
            row = await cursor.fetchone()
        if row is None:
            raise KnowledgeContractError("evaluation_run_unavailable")
        return None if row[0] is None else EvaluationExecutionReceiptV1.from_canonical_bytes(_bytes(row[0], 16384))

    async def read_decision(self, *, run_ref: str, space_ref: str,
                            organization_context_ref: str) -> bytes | None:
        """历史结论只含聚合指标及原输入引用，不复制逐轴答案或后来追加的评阅。"""
        scope = _scope(space_ref, organization_context_ref, run_ref)
        async with self._transaction() as cursor:
            await cursor.execute(
                "SELECT result_canonical_bytes FROM kb_control.read_evaluation_run_v1(%s,%s,%s)", scope)
            row = await cursor.fetchone()
        if row is None:
            raise KnowledgeContractError("evaluation_run_unavailable")
        return None if row[0] is None else _bytes(row[0])

    async def adopt_decision(self, *, run_ref: str, space_ref: str, decision_canonical_bytes: bytes,
                             actor: CurrentUserAccessSnapshotV1) -> bytes:
        """只接受应用聚合器产生的结论；数据库以当前身份、回执和评阅修订原子采纳。"""
        scope = _scope(space_ref, actor.organization_context_ref, run_ref)
        raw = _bytes(decision_canonical_bytes)
        async with self._transaction(write=True) as cursor:
            await cursor.execute("SELECT kb_control.adopt_evaluation_result_v1(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                                 (*scope, raw, *_access(actor)))
            row = await cursor.fetchone()
        if row is None or _bytes(row[0]) != raw:
            raise KnowledgeContractError("evaluation_decision_conflict")
        return raw

    async def read_page(self, *, run_ref: str, space_ref: str, organization_context_ref: str,
                        after: tuple[str, str] | None,
                        ) -> tuple[tuple[EvaluationAxisSummaryV1, ...], tuple[str, str] | None]:
        """按稳定游标读取一页轴摘要，并返回下一页起点而不加载轴正文。"""
        scope = _scope(space_ref, organization_context_ref, run_ref)
        cursor_identity = (None, None) if after is None else _axis(*after)
        async with self._transaction() as cursor:
            await cursor.execute("SELECT * FROM kb_control.read_evaluation_axis_page_v1(%s,%s,%s,%s,%s)",
                                 (*scope, *cursor_identity))
            rows = []
            for _ in range(EVALUATION_RECORD_PAGE_SIZE_V1 + 2):
                row = await cursor.fetchone()
                if row is None:
                    break
                rows.append(row)
        summaries = []
        for row in rows:
            if (not isinstance(row[1], str) or type(row[2]) is not bool or type(row[3]) is not int
                    or row[3] < 0 or type(row[4]) is not bool):
                raise KnowledgeContractError("evaluation_axis_page_invalid")
            summaries.append(EvaluationAxisSummaryV1(*_axis(str(row[0]), row[1]), row[2], row[3], row[4]))
        if len(summaries) > EVALUATION_RECORD_PAGE_SIZE_V1 + 1:
            raise KnowledgeContractError("evaluation_axis_page_invalid")
        page = tuple(summaries[:EVALUATION_RECORD_PAGE_SIZE_V1])
        next_after = (page[-1].sample_ref, page[-1].axis_code) if len(summaries) > len(page) else None
        return page, next_after

    async def read_axis(self, *, run_ref: str, space_ref: str, sample_ref: str, axis_code: str,
                        actor: CurrentUserAccessSnapshotV1) -> EvaluationAuthorizedAxisV1:
        """按当前操作者授权读取单项原观察及其最新内容评阅。"""
        scope, axis = _scope(space_ref, actor.organization_context_ref, run_ref), _axis(sample_ref, axis_code)
        async with self._transaction() as cursor:
            await cursor.execute("SELECT * FROM kb_control.read_evaluation_axis_v1(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                                 (*scope, *axis, *_access(actor)))
            row = await cursor.fetchone()
        actor.verify_at(datetime.now(UTC))
        if (row is None or len(row) != 5 or type(row[2]) is not int or row[2] < 0
                or type(row[3]) is not int or row[3] < 1 or not isinstance(row[4], datetime)
                or row[4].tzinfo is None or row[4] <= datetime.now(UTC)):
            raise KnowledgeContractError("evaluation_axis_unavailable")
        record = EvaluationRecordedAxisV1.from_canonical_bytes(
            _bytes(row[0], EVALUATION_AXIS_RECORD_MAXIMUM_BYTES_V1))
        review = None if row[1] is None else read_evaluation_review_v1(
            decode_canonical_json_object_v1(_bytes(row[1], 16384), field_name="evaluation_review"))
        if ((record.result.sample_ref, record.result.axis_code) != axis
                or (review is None) != (row[2] == 0)
                or (review is not None and (
                    record.review_material is None or review.target != record.review_material.target))):
            raise KnowledgeContractError("evaluation_record_review_identity_invalid")
        return EvaluationAuthorizedAxisV1(record, review, row[2], row[3], row[4].astimezone(UTC))

    async def authorize_axis(self, *, run_ref: str, space_ref: str, sample_ref: str, axis_code: str,
                             actor: CurrentUserAccessSnapshotV1) -> EvaluationAxisAccessV1:
        """只读原轴和评阅身份的当前权限，避免页面持续编辑时反复加载答案正文。"""
        scope, axis = _scope(space_ref, actor.organization_context_ref, run_ref), _axis(sample_ref, axis_code)
        async with self._transaction() as cursor:
            await cursor.execute(
                "SELECT content_digest,sample_digest,review_revision,access_revision,access_expires_at "
                "FROM kb_control.authorize_evaluation_axis_v1(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (*scope, *axis, *_access(actor)))
            row = await cursor.fetchone()
        actor.verify_at(datetime.now(UTC))
        if (row is None or len(row) != 5 or type(row[2]) is not int or row[2] < 0
                or type(row[3]) is not int or row[3] < 1 or not isinstance(row[4], datetime)
                or row[4].tzinfo is None or row[4] <= datetime.now(UTC)
                or len(_bytes(row[0], 32)) != 32 or len(_bytes(row[1], 32)) != 32):
            raise KnowledgeContractError("evaluation_axis_unavailable")
        return EvaluationAxisAccessV1("sha256:" + _bytes(row[0], 32).hex(), "sha256:" + _bytes(row[1], 32).hex(),
                                      row[2], row[3], row[4].astimezone(UTC))

    async def save_review(self, *, run_ref: str, space_ref: str, request_ref: str,
                          review: EvaluationReviewV1, expected_revision: int,
                          actor: CurrentUserAccessSnapshotV1) -> tuple[EvaluationReviewV1, int]:
        """以原请求原子保存带执行方式的评阅，责任账户和修订由数据库核对。"""
        scope = _scope(space_ref, actor.organization_context_ref, run_ref)
        require_uuidv7_v1(request_ref, field_name="review_request_ref")
        if (review.reviewer_identity_source != actor.identity_source
                or review.reviewer_ref != actor.user_account_ref or review.review_method is None
                or type(expected_revision) is not int or expected_revision < 0):
            raise KnowledgeContractError("evaluation_review_record_invalid")
        raw = canonical_json_bytes_v1(review.to_object())
        async with self._transaction(write=True) as cursor:
            await cursor.execute(
                "SELECT * FROM kb_control.save_evaluation_review_v1(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (*scope, request_ref, raw, expected_revision, *_access(actor)),
            )
            row = await cursor.fetchone()
        if row is None or type(row[1]) is not int or row[1] < 1:
            raise KnowledgeContractError("evaluation_review_record_invalid")
        saved = read_evaluation_review_v1(decode_canonical_json_object_v1(_bytes(row[0], 16384),
                                                                            field_name="evaluation_review"))
        if (saved.target != review.target or saved.claims != review.claims or saved.numerics != review.numerics
                or saved.review_method != review.review_method or saved.review_agent != review.review_agent
                or saved.reviewer_identity_source != review.reviewer_identity_source
                or saved.reviewer_ref != review.reviewer_ref):
            raise KnowledgeContractError("evaluation_review_request_conflict")
        return saved, row[1]
