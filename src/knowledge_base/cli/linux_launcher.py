"""root 本机启动器控制台入口。"""

from __future__ import annotations

import sys
from collections.abc import Sequence
from contextlib import AbstractContextManager, nullcontext
from pathlib import Path

from agent_contracts.deployment.knowledge_instance import KnowledgeInstanceResourcesV1
from agent_contracts.knowledge.primitives import KnowledgeContractError
from agent_contracts.observability.failure_location import write_failure_location_v1
from knowledge_base.adapters.execution.deployment_paths import (
    PRODUCTION_DEPLOYMENT_PATHS_V1,
    DeploymentPathsV1,
    bind_isolated_deployment_paths_v1,
)
from knowledge_base.adapters.execution.launcher_termination import hold_launcher_termination_v1
from knowledge_base.application.control.kbctl_runtime import (
    KBCTL_CONFIG_ERROR_EXIT_CODE_V1,
    KBCTL_UNAVAILABLE_EXIT_CODE_V1,
    render_kbctl_failure_v1,
)
from knowledge_base.application.control.local_launcher import (
    build_local_command_plan_v1,
    hold_launcher_resource_v1,
)
from knowledge_base.domain.execution.execution_output import AccessPublicationHintV1, LauncherExecutionResultV1
from knowledge_base.domain.execution.local_launcher import (
    ImportCapacityUnavailable,
    LauncherTerminationRequestedV1,
    LocalCommandPlanV1,
    LocalLauncherContractError,
    LocalLauncherFailure,
    ManagementFollowUpV1,
)
from knowledge_base.domain.governance.control import AdministrativeProcessingKindV1, InternalControlCommandV1
from knowledge_base.domain.governance.outbox import OutboxTaskTypeV1
from knowledge_base.ports.content_task_broker_host import CONTENT_TASK_BROKER_EXEC_SELECTOR_V1
from knowledge_base.ports.local_launcher import LauncherTerminationControlPort, LocalCallerAuthenticatorPort


def host_launcher_bootstrap_main_v1(
    arguments: Sequence[str] | None = None,
    *,
    authenticator: LocalCallerAuthenticatorPort | None = None,
    approved_test_root: str | None = None,
    run_ref: str | None = None,
    instance_resources: object = None,
) -> int:
    """认证宿主调用并把同一已解析计划交给生产组合。

    参数:
        arguments（Sequence[str] | None）表示显式启动参数；为空时读取进程 argv。
        authenticator（LocalCallerAuthenticatorPort | None）表示密封调用方认证端口；为空时装配正式实现。
        approved_test_root（str | None）表示仅来自安装制品的冻结测试根；为空时使用生产固定路径。
        run_ref（str | None）表示与测试根同时冻结的唯一运行引用；不进入公开 argv。
            可信根在 sealed caller 的 FD 验证全部完成后才打开。

    返回:
        int: 返回受控启动计划的退出码；本地合同无效时返回 ``78``。
    """

    selected_arguments = tuple(sys.argv[1:] if arguments is None else arguments)
    if (approved_test_root is None) != (instance_resources is None):
        return KBCTL_CONFIG_ERROR_EXIT_CODE_V1
    try:
        with hold_launcher_termination_v1() as termination:
            return _authenticated_launcher_bootstrap_v1(
                selected_arguments, authenticator=authenticator, approved_test_root=approved_test_root,
                run_ref=run_ref, termination=termination,
                instance_resources=(None if instance_resources is None
                                    else KnowledgeInstanceResourcesV1.from_object(instance_resources)),
            )
    except LauncherTerminationRequestedV1 as error:
        return 128 + error.signal_number
    except ImportCapacityUnavailable as error:
        sys.stderr.write(render_kbctl_failure_v1(error.failure_code))
        return KBCTL_UNAVAILABLE_EXIT_CODE_V1
    except LocalLauncherFailure as error:
        sys.stderr.write(render_kbctl_failure_v1(error.failure_code))
        if not error.failure_code.startswith("caller_"):
            write_failure_location_v1(error)
        return KBCTL_CONFIG_ERROR_EXIT_CODE_V1
    except (KnowledgeContractError, LocalLauncherContractError, OSError, ValueError) as error:
        sys.stderr.write(render_kbctl_failure_v1("launcher_contract_invalid"))
        write_failure_location_v1(error)
        return KBCTL_CONFIG_ERROR_EXIT_CODE_V1


def _authenticated_launcher_bootstrap_v1(
    selected_arguments: tuple[str, ...], *, authenticator: LocalCallerAuthenticatorPort | None,
    approved_test_root: str | None, run_ref: str | None, termination: LauncherTerminationControlPort,
    instance_resources: KnowledgeInstanceResourcesV1 | None,
) -> int:
    """认证及装配使用本次信号 owner，批准根和原控制槽关闭后才交还信号。"""
    plan = build_local_command_plan_v1(selected_arguments)
    selected_authenticator = authenticator
    if selected_authenticator is None:
        from knowledge_base.adapters.execution.linux_launcher import (
            PosixSealedCallerAuthenticatorV1,
        )

        selected_authenticator = PosixSealedCallerAuthenticatorV1(
            deployment_paths=DeploymentPathsV1(instance_resources=instance_resources),
        )
    caller = selected_authenticator.authenticate_or_exec(
        command_family=plan.command_family,
        arguments=selected_arguments,
    )
    termination.checkpoint()
    from knowledge_base.composition import run_host_launcher_plan_v1

    binding: AbstractContextManager[DeploymentPathsV1]
    if approved_test_root is None:
        if run_ref is not None:
            return KBCTL_CONFIG_ERROR_EXIT_CODE_V1
        binding = nullcontext(PRODUCTION_DEPLOYMENT_PATHS_V1)
    else:
        if run_ref is None:
            return KBCTL_CONFIG_ERROR_EXIT_CODE_V1
        # sealed caller 必须先消费 FD3 并完成额外 FD 清点，之后才打开部署根。
        binding = bind_isolated_deployment_paths_v1(
            approved_test_root=Path(approved_test_root), run_ref=run_ref, instance_resources=instance_resources,
        )
    with hold_launcher_resource_v1(binding, termination) as paths:
        primary_error: BaseException | None = None
        result_code: int | None = None
        try:
            result = (
                run_host_launcher_plan_v1(plan, authenticated_caller=caller, termination_control=termination)
                if approved_test_root is None
                else run_host_launcher_plan_v1(
                    plan, authenticated_caller=caller, deployment_paths=paths, termination_control=termination,
                )
            )
            termination.checkpoint()
            result_code = result.exit_code
            _follow_up_tasks_v1(plan, result=result, deployment_paths=paths)
            _follow_up_import_v1(plan, exit_code=result_code, deployment_paths=paths)
            return result_code
        except BaseException as error:
            primary_error = error
            raise
        finally:
            try:
                with termination.protect():
                    _recover_build_wakes_after_deletion_v1(plan, deployment_paths=paths)
            except (LocalLauncherFailure, OSError, ValueError) as error:
                if primary_error is None and result_code in {None, 0}:
                    raise
                sys.stderr.write(render_kbctl_failure_v1("management_followup_unavailable"))
                write_failure_location_v1(error)


def _follow_up_tasks_v1(
    plan: LocalCommandPlanV1, *, result: LauncherExecutionResultV1,
    deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
) -> None:
    """释放控制槽后消费数据库待办和宿主完成通知；固定服务回读权威任务，计时器恢复遗失通知。"""
    if result.exit_code != 0 or result.envelope is None:
        return
    from knowledge_base.domain.execution.local_launcher import LocalCommandFamilyV1

    if (plan.command_family in {
        LocalCommandFamilyV1.ADMINISTRATIVE_OBSERVATION, LocalCommandFamilyV1.DATABASE_MIGRATION,
    }
            or plan.internal_command is InternalControlCommandV1.ACCESS_CHANGE_PUBLISH_DUE):
        return
    from knowledge_base.adapters.execution.linux_launcher import start_processing_followup_v1, start_task_followup_v1

    if result.envelope.access_publication is AccessPublicationHintV1.UNAVAILABLE:
        sys.stderr.write(render_kbctl_failure_v1("task_followup_observation_unavailable"))
    task_types = set(result.envelope.task_types)
    if result.completed_build_operation_ref is not None:
        if (plan.command_family is not LocalCommandFamilyV1.KNOWLEDGE_VERSION_BUILD_PROCESSING
                or result.completed_build_operation_ref != plan.processing_operation_ref):
            raise LocalLauncherFailure("launcher_execution_output_invalid")
        # 工作器在控制容器退出后登记撤权；只唤醒已有维护入口，由它重新核对数据库待办。
        task_types.add(OutboxTaskTypeV1.QDRANT_CONTROL)
    for task_type in sorted(task_types, key=lambda item: item.value):
        try:
            start_task_followup_v1(task_type, deployment_paths=deployment_paths)
        except (LocalLauncherFailure, OSError, ValueError):
            # 已提交的业务结果不变；原服务 timer 恢复待办，不重放原状态变更。
            sys.stderr.write(render_kbctl_failure_v1("task_followup_unavailable"))
    for operation_ref in result.envelope.build_operation_refs:
        try:
            start_processing_followup_v1(
                ManagementFollowUpV1(operation_ref, AdministrativeProcessingKindV1.BUILD),
                deployment_paths=deployment_paths,
            )
        except (LocalLauncherFailure, OSError, ValueError):
            sys.stderr.write(render_kbctl_failure_v1("management_followup_unavailable"))


def _follow_up_import_v1(
    plan: LocalCommandPlanV1, *, exit_code: int,
    deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
) -> None:
    """导入受理直接唤醒；构建由同轮数据库后续事实驱动，不抢占前置任务的控制槽。"""
    if (exit_code != 0 or plan.management_follow_up is None
            or plan.management_follow_up.processing_kind is not AdministrativeProcessingKindV1.IMPORT):
        return
    from knowledge_base.adapters.execution.linux_launcher import start_processing_followup_v1

    try:
        start_processing_followup_v1(plan.management_follow_up, deployment_paths=deployment_paths)
    except LocalLauncherFailure:
        # 受理状态不因单元启动失败而改写；操作者可查询原操作后再次触发同一请求。
        sys.stderr.write(render_kbctl_failure_v1("management_followup_unavailable"))


def _recover_build_wakes_after_deletion_v1(
    plan: LocalCommandPlanV1, *, deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
) -> None:
    """deletion 轮次释放控制容器后轮转恢复被 systemd 合并的构建唤醒。"""

    from knowledge_base.domain.governance.control import InternalDueTaskSetV1

    if plan.internal_task_set is not InternalDueTaskSetV1.DELETION:
        return
    from knowledge_base.adapters.build.build_wake import recover_build_wake_markers_v1
    from knowledge_base.adapters.execution.linux_launcher import start_processing_followup_v1

    failures = recover_build_wake_markers_v1(
        lambda follow_up: start_processing_followup_v1(follow_up, deployment_paths=deployment_paths),
        deployment_paths=deployment_paths,
    )
    if failures:
        raise LocalLauncherFailure("management_followup_unavailable")


def host_zipapp_main_v1(
    arguments: Sequence[str] | None = None,
    *,
    approved_test_root: str | None = None,
    run_ref: str | None = None,
    instance_resources: object = None,
) -> int:
    """按安装制品冻结值选择生产或本次隔离运行，持续持根直至入口退出。

    参数:
        arguments（Sequence[str] | None）表示正式命令参数；为空时读取进程 argv，不接受路径覆盖。
        approved_test_root（str | None）表示仅由离线制品写入的测试根；普通命令先完成 sealed caller 认证。
        run_ref（str | None）表示与测试根同时为空或同时提供的运行引用；内部 broker 通过 FD3–FD6
            传递身份、控制、存活锁与当前权限。

    返回:
        int: 受控入口的退出码；入口合同或认证失败时返回 ``78``。
    """

    selected_arguments = tuple(sys.argv[1:] if arguments is None else arguments)
    if (approved_test_root is None) != (instance_resources is None):
        return KBCTL_CONFIG_ERROR_EXIT_CODE_V1
    if selected_arguments != (CONTENT_TASK_BROKER_EXEC_SELECTOR_V1,):
        if approved_test_root is None and run_ref is None:
            return host_launcher_bootstrap_main_v1(selected_arguments)
        return host_launcher_bootstrap_main_v1(
            selected_arguments,
            approved_test_root=approved_test_root,
            run_ref=run_ref,
            instance_resources=instance_resources,
        )
    if approved_test_root is None:
        if run_ref is not None:
            return KBCTL_CONFIG_ERROR_EXIT_CODE_V1
        return _run_content_task_broker_v1()
    try:
        if run_ref is None:
            return KBCTL_CONFIG_ERROR_EXIT_CODE_V1
        with bind_isolated_deployment_paths_v1(
            approved_test_root=Path(approved_test_root), run_ref=run_ref,
            instance_resources=(None if instance_resources is None
                                else KnowledgeInstanceResourcesV1.from_object(instance_resources)),
        ) as paths:
            return _run_content_task_broker_v1(deployment_paths=paths)
    except (OSError, ValueError):
        sys.stderr.write(render_kbctl_failure_v1("launcher_contract_invalid"))
        return KBCTL_CONFIG_ERROR_EXIT_CODE_V1


def _run_content_task_broker_v1(
    *,
    deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
) -> int:
    """运行已选中的内部 broker，并按稳定失败合同返回退出码。"""
    try:
        from knowledge_base.composition import build_production_content_task_broker_host_v1
        from knowledge_base.workers.content_task_broker_once import run_broker_v1

        if deployment_paths.approved_root is None:
            run_broker_v1(host_factory=build_production_content_task_broker_host_v1)
        else:
            run_broker_v1(
                host_factory=lambda: build_production_content_task_broker_host_v1(deployment_paths=deployment_paths)
            )
        return 0
    except Exception as error:
        failure_code = getattr(error, "failure_code", "content_task_broker_unavailable")
        if not isinstance(failure_code, str) or not failure_code.startswith("content_task_broker_"):
            failure_code = "content_task_broker_unavailable"
        sys.stderr.write(render_kbctl_failure_v1(failure_code))
        write_failure_location_v1(error)
        return KBCTL_CONFIG_ERROR_EXIT_CODE_V1


__all__ = [
    "host_launcher_bootstrap_main_v1",
    "host_zipapp_main_v1",
]
