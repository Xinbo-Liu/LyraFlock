"""文件库拟稿的快速受理与原操作对账；页面无需自行填写问题、标准或操作者。"""

import logging
from typing import Literal

from pydantic import Field

from agent_contracts.knowledge.primitives import KnowledgeContractError
from app.schemas.common import StrictSchema
from business_workbench.accounts import AccountSession, AccountStore
from business_workbench.context import workbench_scope_refs
from business_workbench.http_types import ContentDigest, Uuid7
from business_workbench.management_contracts import (
    KnowledgeManagementError,
    KnowledgeManagementPort,
    OperationView,
)
from business_workbench.management_identity import management_access_context
from knowledge_base.evaluation.preparation import (
    DEFAULT_DRAFT_SAMPLES_PER_SOURCE_V1,
    EvaluationPreparationRequestV1,
    EvaluationPreparationResultV1,
)
from knowledge_base.ports.evaluation_preparation import EvaluationPreparationRepositoryPortV1


class EvaluationPreparationRequest(StrictSchema):
    """每次为一个文件版本生成评测草稿。"""

    operation_ref: Uuid7
    dataset_ref: Uuid7
    predecessor_digest: ContentDigest | None
    source_version_refs: list[Uuid7] = Field(min_length=1, max_length=1)
    maximum_samples_per_source: int = Field(default=DEFAULT_DRAFT_SAMPLES_PER_SOURCE_V1, ge=1, le=50)
    data_basis: Literal["real", "synthetic"] = "real"


class EvaluationPreparationView(StrictSchema):
    """准备结果只含范围、定义身份和计数，实际成功由原操作状态决定。"""

    operation: OperationView
    dataset_ref: Uuid7
    source_version_count: int
    prepared: EvaluationPreparationResultV1 | None


class EvaluationPreparationUseCases:
    """协调当前账户来源、拟稿仓储与后台唤醒，不在HTTP内执行持久操作。"""

    def __init__(
        self,
        accounts: AccountStore,
        management: KnowledgeManagementPort,
        preparations: EvaluationPreparationRepositoryPortV1,
        caller_uid: int | None,
    ) -> None:
        """组合根提供宿主身份与领域端口；组织只取当前认证账号。"""
        self._accounts, self._management, self._repository = accounts, management, preparations
        self._caller_uid = caller_uid

    async def prepare(self, space_ref: str, body: EvaluationPreparationRequest, actor: AccountSession) -> OperationView:
        """按当前账号及其组织受理原拟稿操作。"""
        if self._caller_uid is None:
            raise KnowledgeManagementError("knowledge_environment_unavailable")
        try:
            accepted = EvaluationPreparationRequestV1(
                operation_ref=body.operation_ref,
                space_ref=space_ref,
                dataset_ref=body.dataset_ref,
                organization_context_ref=actor.organization_context_ref,
                created_by=actor.account_ref,
                created_by_identity_source="workbench",
                predecessor_digest=body.predecessor_digest,
                source_version_refs=tuple(sorted(body.source_version_refs)),
                maximum_samples_per_source=body.maximum_samples_per_source,
                data_basis=body.data_basis,
            )
        except KnowledgeContractError:
            raise KnowledgeManagementError("evaluation_preparation_input_invalid", 422) from None
        await self._accounts.bind_operation_origin(
            operation_ref=accepted.operation_ref,
            request_digest=accepted.request_digest,
            session=actor,
            organization_context_ref=actor.organization_context_ref,
            scope_refs=workbench_scope_refs(actor.role),
        )
        await self._repository.accept(accepted, caller_uid=self._caller_uid, authority=management_access_context(actor))
        status = await self._management.status(accepted.operation_ref, authority=management_access_context(actor))
        if status.status_detail.progress.needs_refresh:
            try:
                await self._management.resume(status)
            except KnowledgeManagementError:
                logging.getLogger("business_workbench.knowledge").warning(
                    "management_followup_unavailable operation_ref=%s", accepted.operation_ref
                )
        return OperationView.from_status(status)

    async def state(self, space_ref: str, operation_ref: str, actor: AccountSession) -> EvaluationPreparationView:
        """当前主体先核对操作可见范围，再读取原组织内的拟稿结果。"""
        status = await self._management.status(operation_ref, authority=management_access_context(actor))
        original, result = await self._repository.read(
            operation_ref, organization_context_ref=actor.organization_context_ref,
            effective_scope_refs=tuple(sorted(workbench_scope_refs(actor.role))),
        )
        if original.space_ref != space_ref:
            raise KnowledgeManagementError("knowledge_operation_unavailable", 404)
        return EvaluationPreparationView(
            operation=OperationView.from_status(status),
            dataset_ref=original.dataset_ref,
            source_version_count=len(original.source_version_refs),
            prepared=result,
        )
