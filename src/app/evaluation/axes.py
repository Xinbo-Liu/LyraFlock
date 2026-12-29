"""按冻结的样本和评测项目逐项执行一次；标签只留在评阅侧，实际核心只收到问题和真实业务定位。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass

from agent_contracts.knowledge.context import KnowledgeCallerDeadlineV1
from agent_contracts.knowledge.primitives import KnowledgeContractError
from app.evaluation.flow import (
    EvaluationApplicationFlowV1,
    EvaluationEndToEndObservationV1,
    EvaluationGoldGenerationObservationV1,
    EvaluationGoldRejectionObservationV1,
    EvaluationQueryExecutionObservationV1,
)
from knowledge_base.domain.query.observation import QueryCandidateBusinessIdentityV1
from knowledge_base.evaluation.dataset import EvaluationSampleV1, FrozenEvaluationDatasetV1
from knowledge_base.evaluation.evidence import EvaluationEvidenceAtomV1
from knowledge_base.evaluation.policy import EVALUATION_AXES_V1

type EvaluationExecutedObservationV1 = (
    EvaluationQueryExecutionObservationV1 | EvaluationEndToEndObservationV1
    | EvaluationGoldGenerationObservationV1 | EvaluationGoldRejectionObservationV1
)


@dataclass(frozen=True, slots=True, repr=False)
class EvaluationExecutedAxisV1:
    """一项评测的实际观察或未执行原因；只在进程内交给独立评阅，不是结束结果。"""

    sample: EvaluationSampleV1
    axis_code: str
    observation: EvaluationExecutedObservationV1 | None
    missing_code: str | None = None


def _gold_targets(
    refs: tuple[str, ...], atoms: Mapping[str, EvaluationEvidenceAtomV1],
) -> tuple[QueryCandidateBusinessIdentityV1, ...]:
    """从已核原子只投影原业务身份，移除 atom UUID、标准声明与所有答案标签。"""
    result = []
    for ref in refs:
        atom = atoms.get(ref)
        if atom is None:
            raise KnowledgeContractError("evaluation_gold_fixture_invalid")
        value = atom.expected
        result.append(QueryCandidateBusinessIdentityV1(
            value.space_ref, value.source_ref, value.source_version_ref, value.material_ref, value.locator,
            value.content_identity_digest, value.business_time, value.acl_policy_digest,
        ))
    return tuple(result)


async def execute_evaluation_axes_v1(
    dataset: FrozenEvaluationDatasetV1, flow: EvaluationApplicationFlowV1,
    *, new_deadline: Callable[[], KnowledgeCallerDeadlineV1], record_started: Callable[[str, str], None],
    authorize_sample: Callable[[EvaluationSampleV1], Awaitable[None]],
    observe_retrieval_concurrency: Callable[[int], None] | None = None,
) -> AsyncIterator[EvaluationExecutedAxisV1]:
    """依次执行查询计划、检索与访问、依据标准证据生成回答及端到端问答评测；每项只执行一次并交付实际结果。

    参数:
        dataset（FrozenEvaluationDatasetV1）表示由唯一 loader 已核完整原字节的数据集。
        flow（EvaluationApplicationFlowV1）表示本容器固定候选、真实权威与原模型网关组成的单次资源。
        new_deadline（Callable[[], KnowledgeCallerDeadlineV1]）表示每项开始时从原应用预算建立双时钟截止。
        record_started（Callable[[str, str], None]）表示记录实际开始的原样本与评测项目，异常或取消后据此保留 partial。
        authorize_sample（Callable[[EvaluationSampleV1], Awaitable[None]]）表示本次资料会话逐项读取当前权限；
            不可用时不把内存样本继续送入模型。

    产出:
        EvaluationExecutedAxisV1: 逐次交付原观察；Gold 缺原 fixture 时明确未执行。
    """
    atoms = {atom.evidence_atom_ref: atom for atom in dataset.evidence_atoms}
    scopes = dataset.scenario_scopes()
    if (len(atoms) != len(dataset.evidence_atoms) or len(scopes) != len(dataset.user_access_scenarios)
            or len({item.sample_ref for item in dataset.samples}) != len(dataset.samples)):
        raise KnowledgeContractError("evaluation_execution_inventory_invalid")

    retrieval_in_flight = 0

    async def execute(sample: EvaluationSampleV1, axis: str) -> EvaluationExecutedAxisV1:
        """只从原样本拆取该评测项目必要输入，其他标签不进入调用参数。"""
        nonlocal retrieval_in_flight
        await authorize_sample(sample)
        scenario_ref = sample.user_access_scenario_ref
        scope = scopes.get(scenario_ref)
        if scope is None:
            raise KnowledgeContractError("evaluation_scope_binding_invalid")
        observation: EvaluationExecutedObservationV1
        if axis == "generation_with_gold_evidence":
            if not sample.gold_evidence_atom_refs:
                return EvaluationExecutedAxisV1(sample, axis, None, "gold_fixture_missing")
            targets = _gold_targets(sample.gold_evidence_atom_refs, atoms)
            record_started(sample.sample_ref, axis)
            observation = await flow.execute_gold(sample.query_text, scope, scenario_ref, new_deadline(), targets,
                                                  source_refs=sample.selected_source_refs)
        elif axis == "end_to_end":
            record_started(sample.sample_ref, axis)
            observation = await flow.execute_end_to_end(sample.query_text, scope, scenario_ref, new_deadline(),
                                                        source_refs=sample.selected_source_refs,
                                                        user_replies=sample.user_replies)
        else:
            record_started(sample.sample_ref, axis)
            observe = observe_retrieval_concurrency if axis == "retrieval_authorization_sufficiency" else None
            if observe is not None:
                retrieval_in_flight += 1
                observe(retrieval_in_flight)
            try:
                observation = await flow.execute_query(sample.query_text, scope, scenario_ref, new_deadline(),
                                                       source_refs=sample.selected_source_refs)
            finally:
                if observe is not None:
                    retrieval_in_flight -= 1
                    observe(retrieval_in_flight)
        return EvaluationExecutedAxisV1(sample, axis, observation)

    for axis in EVALUATION_AXES_V1:
        samples = tuple(sample for sample in dataset.samples if axis in sample.axis_codes)
        # KB-EVAL-002 的 p95 固定四个在途请求；其余评测项目顺序执行，不另做重复性能查询。
        batch_size = 4 if axis == "retrieval_authorization_sufficiency" else 1
        for offset in range(0, len(samples), batch_size):
            batch = samples[offset:offset + batch_size]
            if len(batch) == 1:
                yield await execute(batch[0], axis)
                continue
            async with asyncio.TaskGroup() as group:
                tasks = tuple(group.create_task(execute(sample, axis)) for sample in batch)
            for task in tasks:
                yield task.result()
