"""一次性评测的资源与持久记录编排；内容评阅在本次模型进程退出后继续。"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from datetime import datetime

from agent_contracts.knowledge.context import (
    CurrentUserAccessSnapshotV1,
    KnowledgeCallerDeadlineV1,
    KnowledgeScopeV1,
)
from agent_contracts.knowledge.primitives import KnowledgeContractError
from app.evaluation.axes import execute_evaluation_axes_v1
from app.evaluation.flow import EvaluationApplicationFlowV1
from app.evaluation.projection import (
    evaluation_execution_review_material_v1,
    evaluation_execution_task_trace_v1,
    project_evaluation_execution_v1,
)
from knowledge_base.application.evaluation.dataset_context import load_authorized_evaluation_dataset_v1
from knowledge_base.evaluation.dataset import read_version_evaluation_manifest_v1
from knowledge_base.evaluation.dataset_assets import EvaluationDatasetDefinitionV1
from knowledge_base.evaluation.evidence import EvaluationEvidenceMapperV1
from knowledge_base.evaluation.execution_input import EvaluationAuthoritySourceV1, EvaluationRunDescriptorV1
from knowledge_base.evaluation.records import EvaluationRecordedAxisV1
from knowledge_base.ports.evaluation_storage import (
    EvaluationDefinitionRepositoryPortV1,
    EvaluationRunRecordV1,
    EvaluationRunWriterPortV1,
)
from knowledge_base.ports.preview import (
    MaterialPreviewCatalogPortV1,
)


async def execute_persisted_evaluation_v1(
    descriptor: EvaluationRunDescriptorV1, definition: EvaluationDatasetDefinitionV1, *,
    policy_canonical_bytes: bytes,
    definitions: EvaluationDefinitionRepositoryPortV1, runs: EvaluationRunWriterPortV1,
    source_catalog: MaterialPreviewCatalogPortV1,
    utc_now: Callable[[], datetime],
    scope: KnowledgeScopeV1,
    current_operator: Callable[[], Awaitable[CurrentUserAccessSnapshotV1]],
    open_flow: Callable[[], AbstractAsyncContextManager[EvaluationApplicationFlowV1]],
    new_deadline: Callable[[], KnowledgeCallerDeadlineV1], record_started: Callable[[str, str], None],
    observe_retrieval_concurrency: Callable[[int], None] | None = None,
) -> EvaluationRunRecordV1:
    """受信宿主传入已领取身份和固定装配，逐项保存观察，资源退出后才登记执行结束。

    相同运行重传只读原结果；执行中断或响应未知时交回原任务对账，不重新生成。
    open_flow 拥有查询、模型等本次资源，current_operator 来自安装环境的真实访问状态读取者。
    本函数不接收内容评阅，也不判断版本可启用；等待评阅期间没有模型或查询客户端需要保留。
    """
    descriptor.require_definition(definition)
    read_version_evaluation_manifest_v1(definition.manifest_canonical_bytes)
    initial = await current_operator()
    created = await runs.begin(
        run_ref=descriptor.run_ref, definition=definition, target=descriptor.target,
        policy_canonical_bytes=policy_canonical_bytes,
        authority_source="workbench" if descriptor.authority_source is EvaluationAuthoritySourceV1.WORKBENCH
        else "application", actor=initial,
    )
    identity = {"run_ref": descriptor.run_ref, "space_ref": descriptor.target.space_ref,
                "organization_context_ref": initial.organization_context_ref}
    if not created:
        previous = await runs.read_run(**identity)
        if previous.execution_finished_at is None:
            raise KnowledgeContractError("evaluation_run_requires_reconciliation")
        return previous

    async def actor() -> CurrentUserAccessSnapshotV1:
        """保存回答时重新取得当前操作者；运行期更换账户或任务身份必须停止。"""
        current = await current_operator()
        if not current.has_same_subject_and_session(initial):
            raise KnowledgeContractError("evaluation_dataset_actor_changed")
        return current

    async def finish(reason: str | None) -> None:
        """所有结束分支保存相同运行，不在异常路径替换身份或继续保留模型资源。"""
        await runs.finish(run_ref=descriptor.run_ref, space_ref=definition.space_ref,
                          organization_context_ref=initial.organization_context_ref, failure_code=reason)

    try:
        session = await load_authorized_evaluation_dataset_v1(definition, definitions,
            source_catalog=source_catalog, scope=scope, current_operator=actor, utc_now=utc_now)
        async with open_flow() as flow:
            mapper = EvaluationEvidenceMapperV1(space_ref=definition.space_ref, atoms=session.dataset.evidence_atoms)
            async for execution in execute_evaluation_axes_v1(
                session.dataset, flow, new_deadline=new_deadline, record_started=record_started,
                authorize_sample=session.authorize_sample,
                observe_retrieval_concurrency=observe_retrieval_concurrency,
            ):
                material = evaluation_execution_review_material_v1(execution)
                record = EvaluationRecordedAxisV1(project_evaluation_execution_v1(execution, mapper), material,
                                                  evaluation_execution_task_trace_v1(execution, material))
                await runs.save_axis(run_ref=descriptor.run_ref, space_ref=definition.space_ref,
                                     record=record, actor=await actor())
    except asyncio.CancelledError as error:
        try:
            await finish("evaluation_canceled")
        except (Exception, asyncio.CancelledError):
            error.add_note("evaluation_finish_requires_reconciliation")
        raise
    except Exception as error:
        try:
            await finish("evaluation_execution_failed")
        except (Exception, asyncio.CancelledError):
            error.add_note("evaluation_finish_requires_reconciliation")
        raise
    await finish(None)
    return await runs.read_run(**identity)
