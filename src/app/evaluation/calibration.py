"""逐样本采集和重放检索；原查询的完整材料重授权不依赖模型回答或会话存储。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import datetime

from agent_contracts.knowledge.context import KnowledgeCallerDeadlineV1
from agent_contracts.knowledge.primitives import KnowledgeContractError
from agent_contracts.knowledge.query_request import KnowledgeQueryRequest
from agent_contracts.knowledge.reauthorization import FinalizationReauthorizationRequestV1
from app.application.conversation.knowledge_runtime import require_knowledge_deadline_v1
from app.application.knowledge_access import EvaluationKnowledgeAccessReaderPort
from knowledge_base.application.evaluation.dataset_context import EvaluationDatasetSessionV1
from knowledge_base.application.query.evaluation import EvaluationQuerySessionV1
from knowledge_base.evaluation.axis_result import EvaluationStageMeasurementV1
from knowledge_base.evaluation.calibration_execution import CalibrationSampleObservationV1
from knowledge_base.evaluation.evidence import EvaluationEvidenceMapperV1
from knowledge_base.evaluation.query_observation import project_query_axis_result_v1


async def execute_calibration_samples_v1(
    session: EvaluationDatasetSessionV1, query: EvaluationQuerySessionV1, *,
    space_ref: str, authority: EvaluationKnowledgeAccessReaderPort,
    deadline: KnowledgeCallerDeadlineV1,
    clock: Callable[[], tuple[datetime, int]], new_uuidv7: Callable[[], str],
    new_ref: Callable[[str], str],
    record_sample: Callable[[CalibrationSampleObservationV1], Awaitable[None]],
) -> None:
    """每个样本重取权限再采集或重放；保存观察不代表校准通过或运行资源已释放。

    参数:
        session（EvaluationDatasetSessionV1）表示当前定义加载的样本及逐次授权读取者。
        query（EvaluationQuerySessionV1）表示本次资源范围内的固定候选查询会话。
        space_ref（str）表示已验证定义的空间引用，供证据映射使用。
        authority（EvaluationKnowledgeAccessReaderPort）表示原运行绑定的当前权限读取者。
        deadline（KnowledgeCallerDeadlineV1）表示原调用截止，不生成新的等待预算。
        clock（Callable[[], tuple[datetime, int]]）表示实际 UTC 与 BOOTTIME 采样。
        new_uuidv7（Callable[[], str]）表示本次真实查询引用工厂。
        new_ref（Callable[[str], str]）表示本次内存会话与消息引用工厂。
        record_sample（Callable[[CalibrationSampleObservationV1], Awaitable[None]]）表示原运行存储通道的异步提交。
    """
    mapper = EvaluationEvidenceMapperV1(space_ref=space_ref, atoms=session.dataset.evidence_atoms)
    scopes = session.dataset.scenario_scopes()
    for sample in session.dataset.samples:
        await session.authorize_sample(sample)
        scenario_ref = sample.user_access_scenario_ref
        sample_scope = scopes.get(scenario_ref)
        if sample_scope is None:
            raise KnowledgeContractError("calibration_scope_binding_invalid")
        snapshot = await authority.current_snapshot(scenario_ref, caller_deadline=deadline)
        request = KnowledgeQueryRequest(new_uuidv7(), new_ref("conv"), new_ref("msg"), sample.query_text,
                                        sample_scope, snapshot, deadline, source_refs=sample.selected_source_refs)
        _, started_at = require_knowledge_deadline_v1(deadline, clock)
        observed = await query.evaluate_query(request)
        _, finished_at = clock()
        measurement = EvaluationStageMeasurementV1("query", started_at, finished_at)
        result = project_query_axis_result_v1(sample.sample_ref, "retrieval_authorization_sufficiency",
            request, observed, mapper, measurement)
        authorization_status = None
        basis = observed.envelope.finalization_basis
        if basis is not None:
            # 采用同次检索观察前核原完整材料，不能借第二次模型查询替代这次检索的授权。
            current = await authority.current_snapshot(scenario_ref, caller_deadline=deadline)
            check = FinalizationReauthorizationRequestV1(sample_scope, current, deadline, basis)
            allowed = await query.reauthorize_candidate(check)
            allowed.verify_for(check)
            authorization_status = allowed.status
        await record_sample(
            CalibrationSampleObservationV1(result, observed.sufficiency, authorization_status))
