"""固定一次性入口装配实际查询、模型与本机控制通道；不注册工作台或正式应用 HTTP 路由。"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import datetime
from pathlib import Path

from agent_contracts.deployment.runtime_layout import KNOWLEDGE_EVALUATION_POLICY_PATH
from agent_contracts.knowledge.context import (
    CurrentUserAccessSnapshotV1,
    KnowledgeAudienceKind,
    KnowledgeScopeV1,
)
from agent_contracts.knowledge.primitives import KnowledgeContractError, new_uuidv7_v1
from agent_contracts.knowledge.purpose import GENERAL_KNOWLEDGE_POLICY_V1
from app.application.conversation.commands import UuidReferenceFactory
from app.application.conversation.knowledge_runtime import require_knowledge_deadline_v1
from app.application.plugins.configuration import PluginConfigurationService
from app.application.request_governance import LocalRequestGovernor, default_local_request_governance_config
from app.composition.evaluation_model import production_evaluation_model_gateway_v1
from app.composition.knowledge import load_production_knowledge_dates_v1
from app.composition.knowledge_tools import build_knowledge_task_tools
from app.evaluation.calibration import execute_calibration_samples_v1
from app.evaluation.conversation import EvaluationConversationResources
from app.evaluation.execution import execute_persisted_evaluation_v1
from app.evaluation.flow import EvaluationApplicationFlowV1
from app.infrastructure.async_io import BoundedBlockingIoRunner
from app.infrastructure.conversation_store.request_governance import PostgresRequestGovernanceStore
from app.infrastructure.conversation_store.store import PostgresConversationStore
from app.infrastructure.knowledge_clock import sample_knowledge_clock
from app.infrastructure.plugins.policies import PostgresPluginPolicyStore
from app.infrastructure.postgres import PostgresDatabase, load_postgres_profile
from app.infrastructure.task_store.store import PostgresTaskStore
from app.observability.diagnostics import emit_diagnostic
from knowledge_base.adapters.evaluation.control_channel import open_evaluation_execution_channel_v1
from knowledge_base.adapters.evaluation.execution_identity import EvaluationExecutionInputV1
from knowledge_base.adapters.evaluation.resources import EvaluationProcessResourcesV1
from knowledge_base.adapters.filesystem.backend_binding_files import read_backend_binding_file_v1
from knowledge_base.adapters.filesystem.evaluation_verification import RootRecordedEvaluationVerificationV1
from knowledge_base.adapters.postgres.contract import PostgresCredentialProfileV1
from knowledge_base.adapters.postgres.evaluation_runs import PostgresEvaluationRunRepositoryV1
from knowledge_base.adapters.postgres.evaluation_storage import PostgresEvaluationDefinitionRepositoryV1
from knowledge_base.adapters.postgres.preview import PostgresMaterialPreviewCatalogV1
from knowledge_base.application.evaluation.dataset_context import load_authorized_evaluation_dataset_v1
from knowledge_base.composition import (
    build_calibration_query_session_v1,
    build_calibration_replay_session_v1,
    build_evaluation_query_session_v1,
)
from knowledge_base.domain.evaluation.evaluation_target import EvaluationExecutionPurposeV1
from knowledge_base.evaluation.dataset import read_evaluation_manifest_v1
from knowledge_base.evaluation.execution_input import parse_evaluation_run_descriptor_v1
from knowledge_base.ports.evaluation_storage import EvaluationRunRecordV1


@asynccontextmanager
async def open_evaluation_conversation_resources_v1(
    *, database: PostgresDatabase,
    clock: Callable[[], tuple[datetime, int]] = sample_knowledge_clock,
) -> AsyncIterator[EvaluationConversationResources]:
    """通过会话仓储核验评测专用的核心数据库，任务与限流共用这个连接池。"""
    store = PostgresConversationStore(
        database, storage_generation=database.profile.storage_generation,
    )
    tasks = PostgresTaskStore(database, clock=lambda: clock()[0], message_writer=store.commit_task_message)
    governor_store = PostgresRequestGovernanceStore(database)
    await store.astart()
    yield EvaluationConversationResources(
        conversations=store, tasks=tasks,
        governor=LocalRequestGovernor(default_local_request_governance_config(), governor_store),
    )


async def run_installed_evaluation_v1(
    execution: EvaluationExecutionInputV1, *, postgres_secret_file: Path,
) -> EvaluationRunRecordV1 | None:
    """原 stdin 核验后装配查询；仅版本业务评测打开独立会话数据库和模型资源。"""
    descriptor = parse_evaluation_run_descriptor_v1(execution.canonical_bytes)
    resources = EvaluationProcessResourcesV1()
    await execution.execution_identity.require_current_manifest_digest()
    policy, _ = await asyncio.to_thread(
        read_backend_binding_file_v1,
        Path(KNOWLEDGE_EVALUATION_POLICY_PATH),
        mode=0o440,
        maximum=65_536,
        acl_access=4,
    )
    verification = RootRecordedEvaluationVerificationV1(descriptor.target, policy, execution.execution_identity)
    inputs = await asyncio.to_thread(verification.load_runtime)
    definitions = PostgresEvaluationDefinitionRepositoryV1(
        endpoints=inputs.endpoints,
        profile=PostgresCredentialProfileV1.QUERY_READER,
    )
    reader = PostgresEvaluationRunRepositoryV1(
        endpoints=inputs.endpoints,
        profile=PostgresCredentialProfileV1.QUERY_READER,
    )
    async with open_evaluation_execution_channel_v1(
        run_ref=descriptor.run_ref,
        target=descriptor.target,
        read_run=reader.read_run,
        resource_observation=resources.finish,
    ) as channel:
        context = await channel.context()
        if context.authority_source != descriptor.authority_source.value:
            raise KnowledgeContractError("evaluation_installed_authority_changed")
        deadline = context.caller_deadline
        require_knowledge_deadline_v1(deadline, sample_knowledge_clock)

        async def operator() -> CurrentUserAccessSnapshotV1:
            """资料准备和结果保存都取真实原操作者；不把评测样本的主体标签用于登录。"""
            current = await channel.context()
            if (
                current.caller_deadline != deadline
                or current.authority_source != context.authority_source
                or not current.operator.has_same_subject_and_session(context.operator)
            ):
                raise KnowledgeContractError("evaluation_execution_context_changed")
            require_knowledge_deadline_v1(deadline, sample_knowledge_clock)
            return current.operator

        definition = await definitions.read_definition(
            space_ref=descriptor.target.space_ref,
            organization_context_ref=context.operator.organization_context_ref,
            dataset_ref=descriptor.dataset_ref,
            definition_digest=descriptor.definition_digest,
        )
        descriptor.require_definition(definition)
        manifest = read_evaluation_manifest_v1(definition.manifest_canonical_bytes)
        audience = KnowledgeAudienceKind(str(manifest["audience_kind"]))
        scope = KnowledgeScopeV1(
            audience,
            context.operator.organization_context_ref
            if audience is KnowledgeAudienceKind.ORGANIZATION_PRIVATE
            else None,
            use_context=GENERAL_KNOWLEDGE_POLICY_V1.default_use_context,
        )

        if descriptor.purpose is not EvaluationExecutionPurposeV1.VERSION_EVALUATION:
            if manifest["dataset_role"] != "internal_development":
                raise KnowledgeContractError("calibration_development_dataset_required")
            session = await load_authorized_evaluation_dataset_v1(
                definition,
                definitions,
                source_catalog=PostgresMaterialPreviewCatalogV1(endpoints=inputs.endpoints),
                scope=scope,
                current_operator=operator,
                utc_now=lambda: sample_knowledge_clock()[0],
            )
            open_query = (
                build_calibration_query_session_v1
                if descriptor.purpose is EvaluationExecutionPurposeV1.CALIBRATION_COLLECT
                else build_calibration_replay_session_v1
            )
            async with AsyncExitStack() as calibration_resources:
                canonical_reads = await calibration_resources.enter_async_context(
                    BoundedBlockingIoRunner(max_workers=1)
                )
                query = await calibration_resources.enter_async_context(
                    open_query(descriptor.target, policy, execution_identity=execution.execution_identity,
                               run_canonical_read=canonical_reads.run)
                )
                await execute_calibration_samples_v1(
                    session,
                    query,
                    space_ref=definition.space_ref,
                    authority=channel,
                    deadline=deadline,
                    clock=sample_knowledge_clock,
                    new_uuidv7=new_uuidv7_v1,
                    new_ref=UuidReferenceFactory.new_ref,
                    record_sample=channel.calibration_sample,
                )
            await execution.execution_identity.require_current_manifest_digest()
            await channel.calibration_finish()
            return None

        @asynccontextmanager
        async def flow() -> AsyncIterator[EvaluationApplicationFlowV1]:
            """查询与模型均使用正式共用核心，退出时按逆序关闭，不为待评阅保留连接。"""
            assert descriptor.model_binding is not None
            profile = await asyncio.to_thread(load_postgres_profile, postgres_secret_file)
            if (profile.purpose != "runtime" or profile.domain != "app_core"
                    or not profile.instance_id.endswith("-evaluation")):
                raise KnowledgeContractError("evaluation_postgres_instance_binding_invalid")
            dates = await asyncio.to_thread(load_production_knowledge_dates_v1)
            async with AsyncExitStack() as flow_resources:
                database = await flow_resources.enter_async_context(PostgresDatabase(profile))
                canonical_reads = await flow_resources.enter_async_context(BoundedBlockingIoRunner(max_workers=1))
                query = await flow_resources.enter_async_context(
                    build_evaluation_query_session_v1(
                        descriptor.target,
                        policy,
                        execution_identity=execution.execution_identity,
                        run_canonical_read=canonical_reads.run,
                    )
                )
                gateway = await flow_resources.enter_async_context(
                    production_evaluation_model_gateway_v1(execution.execution_identity, descriptor.model_binding)
                )
                yield EvaluationApplicationFlowV1(
                    query,
                    channel,
                    gateway.gateway,
                    space_ref=descriptor.target.space_ref,
                    runtime_configuration=gateway.runtime_configuration,
                    model_max_concurrency=gateway.model_max_concurrency,
                    model_timeout_seconds=gateway.model_timeout_seconds,
                    diagnostic_emitter=emit_diagnostic,
                    clock=sample_knowledge_clock,
                    time_configuration=PluginConfigurationService(PostgresPluginPolicyStore(database)).resolve_time,
                    new_uuidv7=new_uuidv7_v1,
                    new_ref=UuidReferenceFactory.new_ref,
                    as_of_label=dates,
                    knowledge_tool_factory=build_knowledge_task_tools,
                    open_conversations=lambda: open_evaluation_conversation_resources_v1(database=database),
                    model_identity=gateway.identity, model_binding=gateway.model_binding,
                    run_ref=descriptor.run_ref,
                    target_digest=descriptor.target.evaluation_target_identity_digest,
                    display_timezone=gateway.display_timezone,
                )

        def started(sample_ref: str, axis_code: str) -> None:
            """运行日志只包含操作、样本和阶段引用，观察正文只走受授权存储通道。"""
            print(
                json.dumps(
                    {
                        "run_ref": descriptor.run_ref,
                        "sample_ref": sample_ref,
                        "axis_code": axis_code,
                        "stage": "started",
                    }
                ),
                flush=True,
            )

        return await execute_persisted_evaluation_v1(
            descriptor,
            definition,
            policy_canonical_bytes=policy,
            definitions=definitions,
            runs=channel,
            source_catalog=PostgresMaterialPreviewCatalogV1(endpoints=inputs.endpoints),
            utc_now=lambda: sample_knowledge_clock()[0],
            scope=scope,
            current_operator=operator,
            open_flow=flow,
            new_deadline=lambda: deadline,
            record_started=started,
            observe_retrieval_concurrency=resources.observe_retrieval_concurrency,
        )
