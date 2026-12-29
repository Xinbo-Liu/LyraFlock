"""固定宿主的工作台评测控制适配器：绑定原操作，读当前账户并保存观察，不调度任务。"""

from __future__ import annotations

import asyncio
import os
import sys
import time
from collections.abc import Mapping
from contextlib import AsyncExitStack
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path

from agent_contracts.deployment.runtime_layout import (
    KNOWLEDGE_CANDIDATE_LOCK_PATH,
    KNOWLEDGE_EVALUATION_POLICY_PATH,
)
from agent_contracts.foundation.strict_json import loads_strict_json
from agent_contracts.knowledge.context import (
    CurrentUserAccessSnapshotV1,
    KnowledgeAudienceKind,
    KnowledgeCallerDeadlineV1,
    KnowledgeScopeV1,
)
from agent_contracts.knowledge.primitives import (
    KnowledgeContractError,
    canonical_json_bytes_v1,
    new_uuidv7_v1,
)
from agent_contracts.knowledge.purpose import GENERAL_KNOWLEDGE_POLICY_V1
from agent_contracts.observability.failure_location import failure_location_record_v1
from agent_contracts.runtime.model_configuration import TaskModelBinding
from app.composition.workbench.installation import WorkbenchInstallation, knowledge_host, load_bound_installation
from business_workbench.accounts import OperationActor
from deploy.workbench_host.evaluation_authority import (
    WorkbenchEvaluationAuthorityV1,
    load_workbench_operation_actor_v1,
)
from host_filesystem.trusted_posix_path import read_trusted_root_regular_v1
from knowledge_base.adapters.evaluation.control_channel import (
    CalibrationControlEndpointV1,
    EvaluationControlEndpointV1,
    _read_frame,
    _write_frame,
)
from knowledge_base.adapters.execution.deployment_paths import DeploymentPathsV1, bind_isolated_deployment_paths_v1
from knowledge_base.adapters.filesystem.version_baseline import KnowledgeContractBaselineResolverV1
from knowledge_base.adapters.postgres.control import PostgresControlOperationRepository
from knowledge_base.adapters.postgres.credentials import PostgresHostControlBindingV1
from knowledge_base.adapters.postgres.evaluation_runs import PostgresEvaluationRunRepositoryV1
from knowledge_base.adapters.postgres.evaluation_storage import PostgresEvaluationDefinitionRepositoryV1
from knowledge_base.adapters.postgres.preview import PostgresMaterialPreviewCatalogV1
from knowledge_base.adapters.postgres.publication import PostgresPublicationRepositoryV1
from knowledge_base.application.evaluation.dataset_context import load_authorized_evaluation_dataset_v1
from knowledge_base.domain.evaluation.evaluation_policy import read_evaluation_policy_object_v1
from knowledge_base.domain.evaluation.evaluation_target import EvaluationExecutionPurposeV1
from knowledge_base.domain.execution.local_launcher import OneShotTaskInputV1, parse_one_shot_task_input_v1
from knowledge_base.domain.governance.control import OperationCommandTypeV1
from knowledge_base.domain.governance.outbox import OutboxTaskTypeV1
from knowledge_base.evaluation.calibration_execution import calibration_development_thresholds_v1
from knowledge_base.evaluation.dataset import read_evaluation_manifest_v1
from knowledge_base.evaluation.execution_input import (
    CalibrationSelectionV1,
    EvaluationAuthoritySourceV1,
    EvaluationRunDescriptorV1,
)
from knowledge_base.evaluation.policy import build_evaluation_policy_v1, require_frozen_evaluation_policy_v1
from knowledge_base.ports.evaluation_storage import EvaluationRunRecordV1
from lyraflock_server.native.application_database import open_account_reader


class WorkbenchEvaluationControlV1:
    """一次安装、一个原任务、一个真实账户；管道请求不能选择组织、凭据路径或替换任务。"""

    def __init__(
        self,
        *,
        paths: DeploymentPathsV1,
        task: OneShotTaskInputV1,
        descriptor: EvaluationRunDescriptorV1,
        endpoint: EvaluationControlEndpointV1,
        runs: PostgresEvaluationRunRepositoryV1,
        organization: str,
        dataset_identity_digest: str,
        policy_digest: str,
    ) -> None:
        self.paths, self.task, self.descriptor = paths, task, descriptor
        self.endpoint, self.runs, self.organization = endpoint, runs, organization
        self.dataset_identity_digest, self.policy_digest = dataset_identity_digest, policy_digest

    def require_active(self) -> None:
        """当前宿主启动和原领取截止不能改变；连接重建不会产生新的执行预算。"""
        self.paths.require_unchanged()
        if (
            Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip() != self.task.host_boot_id
            or time.clock_gettime_ns(time.CLOCK_BOOTTIME) >= self.task.profile_deadline_boottime_ns
        ):
            raise KnowledgeContractError("evaluation_original_execution_expired")

    async def status(self) -> dict[str, object]:
        """退出后仍可沿原引用对账，只返回运行元数据，不读取逐轴答案或提供继续执行能力。"""
        self.paths.require_unchanged()
        operations = PostgresControlOperationRepository(host_control=PostgresHostControlBindingV1(self.paths))
        return await _read_status(
            self.runs, operations, self.task, self.organization, self.descriptor.target.implementation_artifact_digest
        )


def _installed_paths(
    request: Mapping[str, object],
    stack: AsyncExitStack,
    *,
    installation_file: Path,
) -> tuple[WorkbenchInstallation, DeploymentPathsV1]:
    """校准、评测和结果读回共用唯一安装配置及隔离目录身份。"""
    installation = load_bound_installation(installation_file)
    paths = stack.enter_context(
        bind_isolated_deployment_paths_v1(**knowledge_host(installation))
    )
    if dict(paths.input_identity() or {}) != request["deployment_identity"]:
        raise KnowledgeContractError("evaluation_workbench_deployment_mismatch")
    return installation, paths


def _bind_installed_control(
    request: Mapping[str, object],
    stack: AsyncExitStack,
    *,
    installation_file: Path,
) -> tuple[WorkbenchInstallation, DeploymentPathsV1, OneShotTaskInputV1, PostgresEvaluationRunRepositoryV1]:
    """准备和恢复共用固定安装与原任务；恢复仅能读回或结束原空运行，不恢复资料访问会话。"""
    if (
        set(request) != {"action", "task_input", "implementation_artifact_digest", "deployment_identity"}
        or request["action"] not in {"prepare", "observe", "finish_unstarted", "read_finished"}
        or not isinstance(request["task_input"], dict)
        or not isinstance(request["implementation_artifact_digest"], str)
    ):
        raise KnowledgeContractError("evaluation_control_prepare_invalid")
    installation, paths = _installed_paths(request, stack, installation_file=installation_file)
    task = parse_one_shot_task_input_v1(canonical_json_bytes_v1(request["task_input"]))
    if task.task_code != OutboxTaskTypeV1.RELEASE_EVALUATION.value:
        raise KnowledgeContractError("evaluation_control_task_invalid")
    baseline = KnowledgeContractBaselineResolverV1(deployment_paths=paths).resolve()
    if request["action"] == "prepare" and (task.candidate_lock_digest, task.version_manifest_digest) != (
        baseline.candidate_lock_digest,
        baseline.version_manifest_digest,
    ):
        raise KnowledgeContractError("evaluation_control_baseline_changed")
    binding = PostgresHostControlBindingV1(paths)
    runs = PostgresEvaluationRunRepositoryV1(host_control=binding)
    return installation, paths, task, runs


class WorkbenchCalibrationControlV1:
    """单次校准阶段的真实账户、冻结开发集和原截止；结果只存活于控制进程。"""

    def __init__(
        self,
        paths: DeploymentPathsV1,
        descriptor: EvaluationRunDescriptorV1,
        endpoint: CalibrationControlEndpointV1,
        policy: bytes,
        dataset_digest: str,
    ) -> None:
        self.paths, self.descriptor, self.endpoint = paths, descriptor, endpoint
        self.policy, self.dataset_identity_digest = policy, dataset_digest
        self.policy_digest = str(require_frozen_evaluation_policy_v1(policy)["evaluation_policy_digest"])

    async def status(self) -> dict[str, object]:
        """返回已完整验证的本次阶段结果；未完成时不生成通过摘要。"""
        self.paths.require_unchanged()
        return {
            "completed": self.endpoint.result is not None,
            "result": None if self.endpoint.result is None else dict(self.endpoint.result),
            "report": None if self.endpoint.report is None else dict(self.endpoint.report),
        }


def _read_calibration_sufficiency(paths: DeploymentPathsV1, candidate_digest: str) -> Mapping[str, object]:
    """按原基线摘要读取配置；候选允许有限小数，业务报文的整数限制不适用于候选文件。"""
    raw = read_trusted_root_regular_v1(
        paths.host_path(Path(KNOWLEDGE_CANDIDATE_LOCK_PATH)),
        mode=0o444,
        maximum_bytes=1_048_576,
        approved_root=paths.approved_root,
    )
    if "sha256:" + sha256(raw).hexdigest() != candidate_digest:
        raise KnowledgeContractError("calibration_candidate_changed")
    document = loads_strict_json(raw.decode("utf-8", errors="strict"))
    if not isinstance(document, dict) or not isinstance(document.get("fixed_policies"), dict):
        raise KnowledgeContractError("calibration_candidate_invalid")
    sufficiency = document["fixed_policies"].get("sufficiency")
    if not isinstance(sufficiency, dict):
        raise KnowledgeContractError("calibration_candidate_invalid")
    return sufficiency


async def prepare_workbench_calibration_control_v1(
    request: Mapping[str, object],
    stack: AsyncExitStack,
    *,
    installation_file: Path,
) -> WorkbenchCalibrationControlV1:
    """从封存构建取得原责任账户；开发集和策略只用于受验证的私有容器执行。"""
    if (
        set(request)
        != {
            "action",
            "selection",
            "purpose",
            "implementation_artifact_digest",
            "deployment_identity",
            "policy",
            "deadline_boottime_ns",
        }
        or request["action"] != "prepare_calibration"
        or not isinstance(request["policy"], dict)
        or not isinstance(request["implementation_artifact_digest"], str)
        or request["purpose"]
        not in {
            EvaluationExecutionPurposeV1.CALIBRATION_COLLECT.value,
            EvaluationExecutionPurposeV1.CALIBRATION_REPLAY.value,
        }
        or not isinstance(request["deadline_boottime_ns"], str)
    ):
        raise KnowledgeContractError("calibration_control_prepare_invalid")
    installation, paths = _installed_paths(request, stack, installation_file=installation_file)
    selection = CalibrationSelectionV1.from_object(request["selection"])
    purpose = EvaluationExecutionPurposeV1(str(request["purpose"]))
    baseline = KnowledgeContractBaselineResolverV1(deployment_paths=paths).resolve()
    binding = PostgresHostControlBindingV1(paths)
    runs = PostgresEvaluationRunRepositoryV1(host_control=binding)
    artifact = request["implementation_artifact_digest"]
    target, operation, organization = await runs.read_calibration_target(
        selection, implementation_artifact_digest=artifact, implementation_lock_digest=baseline.candidate_lock_digest
    )
    descriptor = EvaluationRunDescriptorV1(
        new_uuidv7_v1(),
        target,
        selection.dataset_ref,
        selection.definition_digest,
        EvaluationAuthoritySourceV1.WORKBENCH,
        purpose,
        model_binding=None,
    )
    definitions = PostgresEvaluationDefinitionRepositoryV1(host_control=binding)
    definition = await definitions.read_definition(
        space_ref=selection.space_ref,
        organization_context_ref=organization,
        dataset_ref=selection.dataset_ref,
        definition_digest=selection.definition_digest,
    )
    descriptor.require_definition(definition)
    manifest = read_evaluation_manifest_v1(definition.manifest_canonical_bytes)
    if manifest["dataset_role"] != "internal_development":
        raise KnowledgeContractError("calibration_development_dataset_required")
    scenarios = manifest["user_access_scenarios"]
    assert isinstance(scenarios, list)
    scenario_refs = frozenset(str(row["user_access_scenario_ref"]) for row in scenarios if isinstance(row, dict))
    accounts = await stack.enter_async_context(open_account_reader(installation))
    actor = await load_workbench_operation_actor_v1(
        accounts,
        PostgresControlOperationRepository(host_control=binding),
        PostgresPublicationRepositoryV1(host_control=binding),
        operation_ref=operation,
    )
    authority = WorkbenchEvaluationAuthorityV1(
        accounts,
        operation_ref=operation,
        actor=actor,
        scenario_refs=scenario_refs,
    )
    from knowledge_base.domain.governance.outbox import task_profile_runtime_seconds_v1

    candidate_sufficiency = _read_calibration_sufficiency(paths, baseline.candidate_lock_digest)
    policy = canonical_json_bytes_v1(request["policy"])
    original = require_frozen_evaluation_policy_v1(policy)
    sufficiency = original["sufficiency"]
    assert isinstance(sufficiency, dict) and isinstance(sufficiency["threshold_values"], dict)
    environment = original["reference_environment"]
    assert isinstance(environment, dict)
    thresholds = sufficiency["threshold_values"]
    if (
        purpose is EvaluationExecutionPurposeV1.CALIBRATION_COLLECT
        and thresholds != calibration_development_thresholds_v1()
        or build_evaluation_policy_v1(
            candidate_sufficiency=candidate_sufficiency,
            threshold_values=thresholds,
            evaluator_artifact_digest=artifact,
            reference_environment=environment,
        )
        != policy
    ):
        raise KnowledgeContractError("calibration_policy_identity_invalid")
    boot_deadline = int(request["deadline_boottime_ns"])
    remaining = boot_deadline - time.clock_gettime_ns(time.CLOCK_BOOTTIME)
    if not 0 < remaining <= task_profile_runtime_seconds_v1(OutboxTaskTypeV1.RELEASE_EVALUATION) * 1_000_000_000:
        raise KnowledgeContractError("calibration_execution_deadline_invalid")
    deadline = KnowledgeCallerDeadlineV1(datetime.now(UTC) + timedelta(microseconds=remaining // 1000), boot_deadline)
    boot_id = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()

    def active() -> None:
        """校准各阶段不延长原截止，宿主重启后原控制连接失效。"""
        paths.require_unchanged()
        if (
            time.clock_gettime_ns(time.CLOCK_BOOTTIME) >= boot_deadline
            or Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip() != boot_id
        ):
            raise KnowledgeContractError("calibration_execution_expired")

    async def operator() -> CurrentUserAccessSnapshotV1:
        """每次资料读取仍以原责任账户当前权限为准。"""
        active()
        return await authority.current_snapshot(min(scenario_refs), caller_deadline=deadline)

    kind = KnowledgeAudienceKind(str(manifest["audience_kind"]))
    session = await load_authorized_evaluation_dataset_v1(
        definition,
        definitions,
        source_catalog=PostgresMaterialPreviewCatalogV1(host_control=binding),
        scope=KnowledgeScopeV1(kind, organization if kind is KnowledgeAudienceKind.ORGANIZATION_PRIVATE else None,
                              use_context=GENERAL_KNOWLEDGE_POLICY_V1.default_use_context),
        current_operator=operator,
        utc_now=lambda: datetime.now(UTC),
    )

    async def access(scenario: str, caller: KnowledgeCallerDeadlineV1) -> CurrentUserAccessSnapshotV1:
        """使用共用访问读取者，不接收调用者提供的权限快照。"""
        active()
        return await authority.current_snapshot(scenario, caller_deadline=caller)

    endpoint = CalibrationControlEndpointV1(
        session=session,
        purpose=purpose,
        caller_deadline=deadline,
        threshold_values=thresholds,
        current_operator=operator,
        current_access=access,
        require_active=active,
    )
    return WorkbenchCalibrationControlV1(paths, descriptor, endpoint, policy, session.dataset.dataset_identity_digest)


async def _read_bound_run(
    runs: PostgresEvaluationRunRepositoryV1,
    operations: PostgresControlOperationRepository,
    task: OneShotTaskInputV1,
    organization: str,
    artifact_digest: str,
) -> EvaluationRunRecordV1:
    """空间取原操作，运行及制品取原记录；恢复不依赖当前安装的制品或浏览器会话。"""
    payload = task.task_input_object()
    operation = await operations.read_operation_status(task.operation_ref)
    if (
        operation.operation_ref != task.operation_ref
        or operation.space_ref is None
        or operation.command_type is not OperationCommandTypeV1.KNOWLEDGE_VERSION_EVALUATE
    ):
        raise KnowledgeContractError("evaluation_run_identity_conflict")
    run = await runs.read_run(
        run_ref=task.outbox_ref, space_ref=operation.space_ref, organization_context_ref=organization
    )
    if (
        run.target.space_ref != operation.space_ref
        or run.target.knowledge_version_ref != payload.get("knowledge_version_ref")
        or run.target.built_access_revision != payload.get("built_access_revision")
        or run.definition_digest != payload.get("evaluation_definition_digest")
        or run.dataset_ref != payload.get("evaluation_dataset_ref")
        or run.authority_source != "workbench"
        or run.target.implementation_artifact_digest != artifact_digest
        or run.target.implementation_lock_digest != task.candidate_lock_digest
    ):
        raise KnowledgeContractError("evaluation_run_identity_conflict")
    return run


async def _task_organization(
    task: OneShotTaskInputV1,
    actor: OperationActor,
    operations: PostgresControlOperationRepository,
    binding: PostgresHostControlBindingV1,
) -> str:
    """从原操作解析实际空间归属；管理员跨组织执行不改变原责任主体。"""
    operation = await operations.read_operation_status(task.operation_ref)
    if (
        operation.operation_ref != task.operation_ref
        or operation.space_ref is None
        or operation.command_type is not OperationCommandTypeV1.KNOWLEDGE_VERSION_EVALUATE
    ):
        raise KnowledgeContractError("evaluation_run_identity_conflict")
    scope = await PostgresMaterialPreviewCatalogV1(host_control=binding).scope(
        space_ref=operation.space_ref,
        organization_context_ref=actor.organization_context_ref,
        effective_scope_refs=tuple(sorted(actor.scope_refs)),
    )
    return scope.organization_context_ref or actor.organization_context_ref


def _run_status(run: EvaluationRunRecordV1) -> dict[str, object]:
    """只输出受控运行元数据，不包含问题、答案或资料。"""
    return {
        "run_ref": run.run_ref,
        "target_identity_digest": run.target.evaluation_target_identity_digest,
        "definition_digest": run.definition_digest,
        "policy_digest": read_evaluation_policy_object_v1(run.policy_canonical_bytes)["evaluation_policy_digest"],
        "execution_finished_at": None if run.execution_finished_at is None else run.execution_finished_at.isoformat(),
        "failure_code": run.failure_code,
        "resources": None if run.resources is None else run.resources.to_object(),
    }


async def _read_status(
    runs: PostgresEvaluationRunRepositoryV1,
    operations: PostgresControlOperationRepository,
    task: OneShotTaskInputV1,
    organization: str,
    artifact_digest: str,
) -> dict[str, object]:
    """从控制库重新读取原运行元数据；回收、退出登录或到期不妨碍失败结果及清理对账。"""
    return _run_status(await _read_bound_run(runs, operations, task, organization, artifact_digest))


async def _finish_unstarted(
    runs: PostgresEvaluationRunRepositoryV1,
    operations: PostgresControlOperationRepository,
    task: OneShotTaskInputV1,
    organization: str,
    artifact_digest: str,
    definitions: PostgresEvaluationDefinitionRepositoryV1,
) -> dict[str, object]:
    """宿主已核定原容器从未启动后关闭空运行；含观察、资源或其他结束原因的记录拒绝改写。"""
    run = await _read_bound_run(runs, operations, task, organization, artifact_digest)
    identity = {"run_ref": run.run_ref, "space_ref": run.target.space_ref, "organization_context_ref": organization}
    rows, after = await runs.read_page(**identity, after=None)
    if (
        rows
        or after is not None
        or run.resources is not None
        or run.failure_code not in {None, "evaluation_preparation_failed"}
        or (run.execution_finished_at is not None and run.failure_code is None)
    ):
        raise KnowledgeContractError("evaluation_unstarted_run_conflict")
    if run.execution_finished_at is None:
        await runs.finish(**identity, failure_code="evaluation_preparation_failed", resources=None)
    final = await _read_bound_run(runs, operations, task, organization, artifact_digest)
    if final.failure_code != "evaluation_preparation_failed" or final.execution_finished_at is None:
        raise KnowledgeContractError("evaluation_unstarted_run_conflict")
    return await _finished_run_evidence(final, organization, definitions, task)


async def _finished_run_evidence(
    run: EvaluationRunRecordV1, organization: str, definitions: PostgresEvaluationDefinitionRepositoryV1,
    task: OneShotTaskInputV1,
) -> dict[str, object]:
    """只返回已结束原运行与不可变定义的摘要；不读取正文、不结束运行或重复执行评测轴。"""
    if run.execution_finished_at is None:
        raise KnowledgeContractError("evaluation_observations_not_finished")
    definition = await definitions.read_definition(
        space_ref=run.target.space_ref,
        organization_context_ref=organization,
        dataset_ref=run.dataset_ref,
        definition_digest=run.definition_digest,
    )
    descriptor = EvaluationRunDescriptorV1(
        run.run_ref,
        run.target,
        run.dataset_ref,
        run.definition_digest,
        EvaluationAuthoritySourceV1(run.authority_source),
        model_binding=TaskModelBinding.from_canonical_object(task.task_input_object().get("model_binding")),
    )
    descriptor.require_definition(definition)
    return {
        "descriptor": descriptor.to_object(),
        "metadata": _run_status(run),
        "dataset_identity_digest": read_evaluation_manifest_v1(definition.manifest_canonical_bytes)[
            "dataset_identity_digest"
        ],
    }


async def prepare_workbench_evaluation_control_v1(
    request: Mapping[str, object],
    stack: AsyncExitStack,
    *,
    installation_file: Path,
) -> WorkbenchEvaluationControlV1:
    """控制库核对已领取冻结输入，当前真实账户决定身份，正文与标准答案不进入准备应答。"""
    if request.get("action") != "prepare":
        raise KnowledgeContractError("evaluation_control_prepare_invalid")
    installation, paths, task, runs = _bind_installed_control(request, stack, installation_file=installation_file)
    binding = PostgresHostControlBindingV1(paths)
    accounts = await stack.enter_async_context(open_account_reader(installation))
    operations = PostgresControlOperationRepository(host_control=binding)
    actor = await load_workbench_operation_actor_v1(
        accounts,
        operations,
        PostgresPublicationRepositoryV1(host_control=binding),
        operation_ref=task.operation_ref,
    )
    organization = await _task_organization(task, actor, operations, binding)
    artifact = request["implementation_artifact_digest"]
    assert isinstance(artifact, str)
    descriptor = await runs.read_execution_descriptor(
        task,
        organization_context_ref=organization,
        implementation_artifact_digest=artifact,
        implementation_lock_digest=task.candidate_lock_digest,
        authority_source=EvaluationAuthoritySourceV1.WORKBENCH,
    )
    definitions = PostgresEvaluationDefinitionRepositoryV1(host_control=binding)
    definition = await definitions.read_definition(
        space_ref=descriptor.target.space_ref,
        organization_context_ref=organization,
        dataset_ref=descriptor.dataset_ref,
        definition_digest=descriptor.definition_digest,
    )
    descriptor.require_definition(definition)
    manifest = read_evaluation_manifest_v1(definition.manifest_canonical_bytes)
    scenarios = manifest["user_access_scenarios"]
    assert isinstance(scenarios, list)
    scenario_refs = frozenset(str(row["user_access_scenario_ref"]) for row in scenarios if isinstance(row, dict))
    authority = WorkbenchEvaluationAuthorityV1(
        accounts,
        actor=actor,
        operation_ref=task.operation_ref,
        scenario_refs=scenario_refs,
    )
    policy = read_trusted_root_regular_v1(
        paths.host_path(Path(KNOWLEDGE_EVALUATION_POLICY_PATH)),
        mode=0o440,
        maximum_bytes=65_536,
        approved_root=paths.approved_root,
    )
    policy_object = require_frozen_evaluation_policy_v1(policy)
    remaining = task.profile_deadline_boottime_ns - time.clock_gettime_ns(time.CLOCK_BOOTTIME)
    if remaining <= 0:
        raise KnowledgeContractError("evaluation_original_execution_expired")
    deadline = KnowledgeCallerDeadlineV1(
        datetime.now(UTC) + timedelta(microseconds=remaining // 1000), task.profile_deadline_boottime_ns
    )

    async def operator() -> CurrentUserAccessSnapshotV1:
        """原操作者不由样本预期答案或当前浏览器会话决定。"""
        return await authority.current_snapshot(min(scenario_refs), caller_deadline=deadline)

    async def access(scenario: str, caller: KnowledgeCallerDeadlineV1) -> CurrentUserAccessSnapshotV1:
        """单项读取允许缩短时限，不允许延长原任务预算。"""
        if caller.deadline_boottime_ns > deadline.deadline_boottime_ns or caller.expires_at > deadline.expires_at:
            raise KnowledgeContractError("evaluation_control_deadline_extended")
        return await authority.current_snapshot(scenario, caller_deadline=caller)

    endpoint = EvaluationControlEndpointV1(
        run_ref=descriptor.run_ref,
        definition=definition,
        target=descriptor.target,
        policy_canonical_bytes=policy,
        authority_source="workbench",
        runs=runs,
        organization_context_ref=organization,
        caller_deadline=deadline,
        current_operator=operator,
        current_access=access,
        require_active=lambda: prepared.require_active(),
    )
    prepared = WorkbenchEvaluationControlV1(
        paths=paths,
        task=task,
        descriptor=descriptor,
        endpoint=endpoint,
        runs=runs,
        organization=organization,
        dataset_identity_digest=str(manifest["dataset_identity_digest"]),
        policy_digest=str(policy_object["evaluation_policy_digest"]),
    )
    prepared.require_active()
    await endpoint.prepare_run()
    return prepared


async def run_workbench_evaluation_control_v1(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter, *, installation_file: Path
) -> None:
    """独占原管道至 EOF；每项失败只返回固定原因，结果未知不在适配器中重跑或新建任务。"""
    async with AsyncExitStack() as stack:
        async with asyncio.timeout(30):
            request = await _read_frame(reader)
            if request.get("action") in {"observe", "finish_unstarted", "read_finished"}:
                installation, paths, task, runs = _bind_installed_control(
                    request, stack, installation_file=installation_file
                )
                operations = PostgresControlOperationRepository(host_control=PostgresHostControlBindingV1(paths))
                accounts = await stack.enter_async_context(open_account_reader(installation))
                actor = await load_workbench_operation_actor_v1(
                    accounts,
                    operations,
                    PostgresPublicationRepositoryV1(host_control=PostgresHostControlBindingV1(paths)),
                    operation_ref=task.operation_ref,
                )
                organization = await _task_organization(task, actor, operations, PostgresHostControlBindingV1(paths))
                arguments = (runs, operations, task, organization, str(request["implementation_artifact_digest"]))
                if request["action"] == "observe":
                    result = await _read_status(*arguments)
                else:
                    definitions = PostgresEvaluationDefinitionRepositoryV1(
                        host_control=PostgresHostControlBindingV1(paths)
                    )
                    if request["action"] == "finish_unstarted":
                        result = await _finish_unstarted(*arguments, definitions)
                    else:
                        result = await _finished_run_evidence(
                            await _read_bound_run(*arguments), organization, definitions, task
                        )
                await _write_frame(writer, {"result": result})
                return
            prepared = (
                await prepare_workbench_calibration_control_v1(request, stack, installation_file=installation_file)
                if request.get("action") == "prepare_calibration"
                else await prepare_workbench_evaluation_control_v1(request, stack, installation_file=installation_file)
            )
            await _write_frame(
                writer,
                {
                    "result": {
                        "descriptor": prepared.descriptor.to_object(),
                        "deployment_identity": prepared.paths.input_identity(),
                        "dataset_identity_digest": prepared.dataset_identity_digest,
                        "policy_digest": prepared.policy_digest,
                    }
                },
            )
        while True:
            try:
                request = await _read_frame(reader)
            except asyncio.IncompleteReadError:
                return
            try:
                async with asyncio.timeout(30):
                    result = (
                        await prepared.status()
                        if request == {"action": "status"}
                        else (await prepared.endpoint.handle(request))
                    )
                response: dict[str, object] = {"result": result}
            except Exception as error:
                response = {
                    "error": "evaluation_control_action_failed",
                    "diagnostic": failure_location_record_v1(error),
                }
            async with asyncio.timeout(30):
                await _write_frame(writer, response)


async def _stdio(*, installation_file: Path) -> None:
    """stdout 仅连接受信宿主私有管道；排空写缓冲受原调用时限约束，不进入 journal。"""
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader()
    protocol = asyncio.StreamReaderProtocol(reader)
    incoming, _ = await loop.connect_read_pipe(lambda: protocol, sys.stdin.buffer)
    outgoing, flow = await loop.connect_write_pipe(asyncio.streams.FlowControlMixin, sys.stdout.buffer)
    writer = asyncio.StreamWriter(outgoing, flow, reader, loop)
    try:
        await run_workbench_evaluation_control_v1(reader, writer, installation_file=installation_file)
    except Exception as error:
        async with asyncio.timeout(5):
            await _write_frame(
                writer, {"error": "evaluation_control_action_failed", "diagnostic": failure_location_record_v1(error)}
            )
        raise
    finally:
        incoming.close()
        writer.close()


def main(*, installation_file: Path) -> int:
    """只有 root 固定宿主可启动；无任意参数、网络监听、重试或任务调度入口。"""
    if sys.platform != "linux" or os.geteuid() != 0 or len(sys.argv) != 1:
        return 2
    try:
        asyncio.run(_stdio(installation_file=installation_file))
    except Exception:
        return 1
    return 0
