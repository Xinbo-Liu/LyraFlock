"""部署命令处理器；把参数和交互请求交给拥有事实与事务的控制模块。"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Mapping, Sequence
from contextlib import ExitStack
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from agent_contracts.deployment.configuration import DEPLOYMENT_PROFILE_SCHEMA
from agent_contracts.deployment.storage.backup import (
    POSTGRES_BACKUP_PREVIEW_SCHEMA,
    POSTGRES_BACKUP_PRUNE_RESULT_SCHEMA,
    POSTGRES_BACKUP_VERIFICATION_SCHEMA,
)
from agent_contracts.foundation.enumeration import parse_str_enum
from agent_contracts.runtime.tool_management import (
    TOOL_CATALOG_RELATIVE_PATH,
    TOOL_CATALOG_SCHEMA,
    TOOL_DESCRIPTION_SCHEMA,
    TOOL_DIFF_SCHEMA,
    TOOL_STATUS_SCHEMA,
    TOOL_VALIDATION_SCHEMA,
)
from deploy.cli_contract import (
    RELEASE_SUMMARY_SCHEMA,
    CliDocumentResult,
    CliExecutionContext,
    CliStreamColorMode,
    CliStreamResult,
    CommandHandler,
    DeploymentCommandSpec,
)
from deploy.control_plane.contracts import (
    CANDIDATE_CONFIRMATION_PREFIX,
    DEFAULT_LOG_TAIL,
    DEPLOYMENT_CONFIRMATION_ENVIRONMENT,
    DOCTOR_SCHEMA,
    ENTRY_SCHEMA,
    HISTORY_SCHEMA,
    LOG_EVENT_SCHEMA,
    PACKAGE_PLAN_SCHEMA,
    PROMOTION_READINESS_SCHEMA,
    QUICK_STATUS_SCHEMA,
    ROTATION_STATUS_SCHEMA,
    RUN_SCHEMA,
    STATUS_SCHEMA,
    STORAGE_SCHEMA_STATUS_SCHEMA,
    SUPPORT_BUNDLE_SCHEMA,
    WORKBENCH_LOG_EVENT_SCHEMA,
    DeploymentControlError,
    DeploymentRunStatus,
    Diagnostic,
    OperationalWarningCode,
)
from deploy.evidence_contracts import EVIDENCE_OTLP_SCHEMA, EVIDENCE_QUERY_SCHEMA, EVIDENCE_SUMMARY_SCHEMA
from deploy.json_contract import canonical_json_bytes
from scripts.common.repository_layout import REPOSITORY_ROOT

if TYPE_CHECKING:
    from deploy.operator_control import OperatorContext


def _handle_node_services(args: argparse.Namespace, context: CliExecutionContext) -> CliDocumentResult:
    from deploy.control_plane.configuration_activation import active_node
    from deploy.control_plane.contracts import NODE_SERVICES_SCHEMA
    from deploy.node_services import manage_node_services

    action = args.command_spec.name.removeprefix("node-")
    path = getattr(args, "node_plan", None)
    root = args.instance_root
    if (root is None) == (path is None) or path is not None and action != "status":
        raise DeploymentControlError(Diagnostic("NODE_PLAN_SELECTION_INVALID", "node", "节点计划选择无效",
            "变更使用实例活动配置，核对时可单独指定冻结分片"))
    with ExitStack() as locks:
        if action != "status":
            from agent_contracts.deployment.instance_spec import ConfigurationInputError
            from deploy.control_plane.configuration_transaction import deployment_lock, registered_lock_path

            try:
                locks.enter_context(deployment_lock(registered_lock_path(root)))
            except (ConfigurationInputError, OSError) as exc:
                reason = str(exc) if isinstance(exc, ConfigurationInputError) else "无法取得实例部署锁"
                raise DeploymentControlError(Diagnostic("NODE_DEPLOYMENT_LOCK_INVALID", "node", reason,
                    "核对本实例的部署锁登记及正在执行的发布操作")) from exc
        if root is not None:
            plan, expected = active_node(root)
        elif isinstance(path, Path):
            plan, expected = path, None
        else:
            raise ValueError("node_plan_path_invalid")
        result = manage_node_services(plan, action, runner=context.runner, expected_digest=expected)
    return CliDocumentResult(NODE_SERVICES_SCHEMA, result)


def _handle_configuration(args: argparse.Namespace, context: CliExecutionContext) -> CliDocumentResult:
    from agent_contracts.deployment.instance_spec import (
        CONFIGURATION_SCHEMA,
        ConfigurationInputError,
    )
    from deploy.control_plane.configuration_commands import compile_instance, initialize_instance
    from deploy.control_plane.configuration_status import configuration_status

    try:
        if args.command_spec.name == "config-status":
            result = configuration_status(args.instance_root, context.runner)
        elif args.command_spec.name == "config-restore-projections":
            from deploy.control_plane.configuration_release import restore_model_projections
            result = restore_model_projections(args.instance_root, args.expected, context.runner)
        elif args.command_spec.name == "config-init":
            result = initialize_instance(args.instance_root, args.desired, args.expected, args.deployment_lock)
        elif args.command_spec.name == "config-compile":
            result = compile_instance(args.desired, args.output)
        else:
            from deploy.control_plane.configuration_release import publish_release
            result = publish_release(
                args.instance_root,
                args.instance_root / "desired",
                args.receipts,
                args.expected,
                args.operation,
                args.window,
                context.runner,
                update_consumers=args.command_spec.name == "config-add-models",
            )
    except (KeyError, TypeError, ValueError, OSError, ImportError) as exc:
        message = str(exc) if isinstance(exc, ConfigurationInputError) else "配置、依赖或输入来源未通过校验"
        raise DeploymentControlError(Diagnostic("CONFIGURATION_INPUT_INVALID", "config",
            message, "根据本命令的输入和错误位置核对声明、文件或运行回执")) from exc
    return CliDocumentResult(CONFIGURATION_SCHEMA, result)


_DOCTOR_SINGLE_CHECK_COMPONENTS: Final[Mapping[str, str]] = {
    "acl": "acl",
    "backup": "backup",
    "certificate": "certificate",
    "disk": "disk",
    "project-builder": "builder",
    "registration": "registration",
    "installation-assets": "installation_assets",
    "shared-network": "shared_network",
    "storage": "storage",
    "systemd": "systemd",
    "unmanaged-default-builder-cache": "builder",
    "unmanaged-default-builder-cache-query": "builder",
}


def _command_confirmation(args: argparse.Namespace) -> tuple[str, str | None]:
    """从当前命令登记项取得确认前缀与进程显式提供的确认词。

    命令缺少确认契约时抛出 DeploymentControlError，不根据命令名补猜前缀。"""

    spec = getattr(args, "command_spec", None)
    if not isinstance(spec, DeploymentCommandSpec) or spec.confirmation_prefix is None:
        raise DeploymentControlError(
            Diagnostic(
                "COMMAND_CONFIRMATION_CONTRACT_INVALID",
                "command",
                "有副作用命令未绑定确认前缀与非交互输入",
                "修复 DeploymentCommandSpec catalog",
            )
        )
    return spec.confirmation_prefix, os.environ.get(DEPLOYMENT_CONFIRMATION_ENVIRONMENT)


def _handle_profile_import(
    args: argparse.Namespace,
    _context: CliExecutionContext,
) -> CliDocumentResult:
    """把完整 env 一次转换为稀疏 Profile，返回带合同身份的脱敏导入结果。

    输入包括输出位置、受保护实例清单、知识安装记录、命令名和子网；
    此操作只转换文件，不调用外部命令或终端交互。"""

    from deploy.control_plane.planning import import_profile

    return CliDocumentResult(
        DEPLOYMENT_PROFILE_SCHEMA,
        import_profile(
            env_file=args.env_file,
            output=args.output,
            protected_instances_file=args.protected_instances_file,
            source_root=REPOSITORY_ROOT,
            knowledge_installation=args.knowledge_installation,
            command_name=args.command_name,
            network_cidr=args.network_cidr,
        ),
    )


def _handle_plan(args: argparse.Namespace, context: CliExecutionContext) -> CliDocumentResult:
    """按 Profile、所选源码或标准包及计划模式生成可复现的只读计划。

    以只读查询核验输入与宿主运行状态，结果保留对应 lyraflockDeploymentPlan 合同身份。"""

    from deploy.control_plane.planning import build_plan

    source_root = args.source_root.resolve()
    if args.package_input:
        from deploy.control_plane.management_runtime import handoff_package_manager

        handoff_package_manager(source_root, argv=_package_handoff_arguments(
            args, context, "--profile", str(Path(os.path.abspath(args.profile))),
            "--source-root", str(source_root), "--package",
            *(("--mode", str(args.mode)) if not context.interaction.operator_mode else ()),
        ))
    plan = build_plan(
        profile_path=Path(os.path.abspath(args.profile)),
        source_root=source_root,
        mode=str(args.mode),
        runner=context.runner,
        package_input=args.package_input,
    ).plan
    return CliDocumentResult(str(plan["schema"]), plan)


def _handle_candidate(args: argparse.Namespace, context: CliExecutionContext) -> CliDocumentResult:
    """完成隔离候选、镜像内自检与精确清理，返回候选 journal 和验收摘要。

    预览和确认使用同一个已解析计划，执行阶段继续核对候选 Profile 与待发布源码。"""

    from deploy.control_plane.candidate import execute_candidate
    from deploy.control_plane.promotion import resolve_candidate_plan_context

    confirmation_prefix, confirmation = _command_confirmation(args)
    profile_path = Path(os.path.abspath(args.profile))
    source_root = args.source_root.resolve()
    if args.package_input:
        from deploy.control_plane.management_runtime import handoff_package_manager

        handoff_package_manager(source_root, argv=_package_handoff_arguments(
            args, context, "--profile", str(profile_path), "--source-root", str(source_root), "--package",
        ))
    planned = resolve_candidate_plan_context(
        profile_path=profile_path,
        source_root=source_root,
        runner=context.runner,
        package_input=args.package_input,
    )
    plan_id = str(planned.plan["plan_id"])
    if context.interaction.stdin_tty and confirmation is None:
        context.interaction.show_preview(CliDocumentResult(str(planned.plan["schema"]), planned.plan))
        confirmation = context.interaction.confirmation(
            f"{confirmation_prefix}{plan_id}",
            confirmation,
        )
    return CliDocumentResult(
        RUN_SCHEMA,
        _deployment_run_summary(
            execute_candidate(
                profile_path=profile_path,
                source_root=source_root,
                runner=context.runner,
                confirmation_prefix=confirmation_prefix,
                confirmation=confirmation,
                planned_context=planned,
            )
        ),
    )


def _handle_candidate_abort(args: argparse.Namespace, context: CliExecutionContext) -> CliDocumentResult:
    """清理尚未进入正式发布的候选，或续跑原 plan 已落盘的受管 abort intent。

    唯一登记计划的归属复核、确认和精确清理共用执行上下文；成功后返回
    cancelled_candidate_cleaned 的脱敏 journal 摘要。"""

    from deploy.control_plane.candidate import abort_candidate
    from deploy.control_plane.state_store import load_registered_run

    confirmation_prefix, confirmation = _command_confirmation(args)
    plan_path = Path(os.path.abspath(args.plan))
    plan, _layout, _run = load_registered_run(plan_path)
    plan_id = str(plan["plan_id"])
    confirmation = context.interaction.confirmation(
        f"{confirmation_prefix}{plan_id}",
        confirmation,
    )
    return CliDocumentResult(
        RUN_SCHEMA,
        _deployment_run_summary(
            abort_candidate(
                plan_path,
                runner=context.runner,
                confirmation_prefix=confirmation_prefix,
                confirmation=confirmation,
            )
        ),
    )


def _handle_promote(args: argparse.Namespace, context: CliExecutionContext) -> CliDocumentResult:
    """按已验收且无漂移的登记 plan 执行正式发布，返回阶段 journal 摘要。

    发布与确认共用执行上下文，由控制面调用 Docker/systemd 并核验原计划身份。"""

    from deploy.control_plane.promotion import prepare_registered_promotion, promote_registered_plan
    from deploy.control_plane.state_store import load_registered_run

    plan_path = Path(os.path.abspath(args.plan))
    plan, _layout, run = load_registered_run(plan_path)
    plan_id = str(plan["plan_id"])
    try:
        run_status = parse_str_enum(DeploymentRunStatus, run.get("status"))
    except (TypeError, ValueError):
        run_status = None
    resuming = (
        run_status is not None
        and run_status is not DeploymentRunStatus.CANDIDATE_PASSED
        and (
            run_status.allows_promotion
            or run_status.allows_install_inverse_recovery(
                deployment_kind=plan.get("deployment_kind"),
                install_commit_point=run.get("install_commit_point"),
            )
        )
    )
    confirmation_prefix, confirmation = _command_confirmation(args)
    if run_status is DeploymentRunStatus.CANDIDATE_PASSED:
        readiness = prepare_registered_promotion(
            plan_path,
            runner=context.runner,
        )
        if context.interaction.stdin_tty:
            context.interaction.show_preview(CliDocumentResult(PROMOTION_READINESS_SCHEMA, readiness))
    if not resuming:
        confirmation = context.interaction.confirmation(
            f"{confirmation_prefix}{plan_id}",
            confirmation,
        )
    return CliDocumentResult(
        RUN_SCHEMA,
        _deployment_run_summary(
            promote_registered_plan(
                plan_path,
                runner=context.runner,
                confirmation_prefix=confirmation_prefix,
                confirmation=confirmation,
            )
        ),
    )


def _deployment_run_summary(run: object) -> Mapping[str, object]:
    """将事务返回的 run journal 投影为公开字段闭集，不含路径和完整 Docker 身份。"""

    if not isinstance(run, Mapping):
        raise RuntimeError("部署执行结果不是公开文档")
    allowed = (
        "schema",
        "plan_id",
        "status",
        "updated_at",
        "promotion_completed_phases",
        "operational_warnings",
    )
    summary = {key: run[key] for key in allowed if key in run}
    return summary


def _package_handoff_arguments(
    args: argparse.Namespace, execution: CliExecutionContext, *arguments: str,
) -> tuple[str, ...]:
    """从同一命令登记形成精确交接参数，保留输出模式与已绑定实例限制。"""

    spec: DeploymentCommandSpec = args.command_spec
    if not execution.interaction.operator_mode:
        return (spec.name, *arguments)
    prefix = ["--operator"]
    bound_root = getattr(args, "bound_deployment_root", None)
    if isinstance(bound_root, Path):
        prefix.extend(("--bound-deployment-root", str(bound_root)))
    return (*prefix, *spec.operator_path, *arguments)


def _handle_package_prepare(args: argparse.Namespace, _execution: CliExecutionContext) -> CliDocumentResult:
    """把明确安装布局或已有实例交给同一准备职责，不调用业务服务或提前生成部署成功记录。

    已有实例省略 Profile 时沿用活动配置；显式 Profile 作为本次待准备配置。
    """

    from contextlib import ExitStack
    from tempfile import TemporaryDirectory

    from agent_contracts.deployment.configuration import DEPLOYMENT_DEFAULT_COMMAND_NAME
    from agent_contracts.deployment.layout import DeploymentLayout, InstallationLayout
    from deploy.control_plane.contracts import PREPARATION_SCHEMA
    from deploy.control_plane.planning import import_profile
    from deploy.control_plane.preparation import prepare_package_installation
    from deploy.operator_control import resolve_operator_selection

    try:
        package_root = args.package_root.resolve(strict=True)
    except OSError as exc:
        raise DeploymentControlError(Diagnostic(
            "PACKAGE_INPUT_INVALID", "package root", "标准包根不存在或无法读取", "明确选择完整解包目录",
        )) from exc
    installation_root = args.installation_root
    if args.env_file is not None:
        if (args.profile is not None or args.protected_instances_file is None
                or args.knowledge_installation is None or installation_root is None):
            raise DeploymentControlError(Diagnostic(
                "PREPARATION_INPUT_INVALID", "package prepare",
                "完整 env 导入需要新安装根、知识安装记录和同机保护清单，且不能与 Profile 并用",
                "同时选择 --env、--root、--directory-name、--knowledge-installation 和 --protected-instances-file",
            ))
    elif any(value is not None for value in (
        args.protected_instances_file, args.knowledge_installation, args.command_name, args.network_cidr,
    )):
        raise DeploymentControlError(Diagnostic(
            "PREPARATION_INPUT_INVALID", "package prepare", "配置导入参数必须与完整 env 一起使用",
            "使用 --env 导入，或保留 --profile 中的明确配置",
        ))
    if installation_root is not None or args.directory_name is not None:
        if (installation_root is None or args.directory_name is None
                or (args.profile is None and args.env_file is None)
                or args.deployment_root is not None):
            raise DeploymentControlError(Diagnostic(
                "PREPARATION_TARGET_INVALID", "package prepare", "新安装须同时提供根目录、稳定目录名和配置输入",
                "新安装从未绑定的源码或标准包入口提供 --root、--directory-name 及 --env 或 --profile；"
                "已有实例使用自身入口，未绑定入口另指定 --deployment-root",
            ))
        try:
            target: InstallationLayout | DeploymentLayout = InstallationLayout(installation_root, args.directory_name)
        except ValueError as exc:
            raise DeploymentControlError(Diagnostic(
                "PREPARATION_TARGET_INVALID", "installation root", "安装根或稳定目录名无效",
                "提供不含上级跳转的绝对根目录与单个稳定目录名",
            )) from exc
        profile = args.profile
    elif args.profile is None:
        context = _operator_context(args, source_root=package_root)
        target, profile = context.deployment_layout, context.profile_path
    else:
        target, profile, _values = resolve_operator_selection(
            source_root=package_root, profile_path=args.profile, deployment_root=args.deployment_root,
        )
    with ExitStack() as temporary_inputs:
        if args.env_file is not None:
            if not isinstance(target, InstallationLayout):
                raise RuntimeError("完整 env 导入缺少已解析的安装布局")
            temporary = temporary_inputs.enter_context(TemporaryDirectory(prefix="lyraflock-package-profile-"))
            profile = Path(temporary) / "profile.env"
            import_profile(
                env_file=args.env_file, output=profile, source_root=package_root,
                protected_instances_file=args.protected_instances_file,
                knowledge_installation=args.knowledge_installation,
                command_name=(args.command_name if args.command_name is not None else DEPLOYMENT_DEFAULT_COMMAND_NAME),
                network_cidr=args.network_cidr, installation=target,
            )
        result = prepare_package_installation(package_root=package_root, target=target, profile_source=profile)
    return CliDocumentResult(PREPARATION_SCHEMA, result.document)


def _handle_deploy(args: argparse.Namespace, execution: CliExecutionContext) -> CliDocumentResult:
    """以一次正式切换确认完成可恢复的候选、自检、资格检查和发布。

    显式 Profile 作为待发布配置；省略时沿用目标实例活动版本的配置，源码根由命令指定。
    各阶段共用执行上下文，结果包含部署摘要和正式事务 journal。"""

    from deploy.control_plane.candidate import _registered_candidate_context, execute_candidate
    from deploy.control_plane.planning import build_plan
    from deploy.control_plane.promotion import (
        find_resumable_deployment_plan,
        prepare_registered_promotion,
        promote_registered_plan,
        require_registered_terminal_run,
    )
    from deploy.control_plane.state_store import active_release_path, load_registered_run, require_layout_release_path
    from deploy.operator_control import resolve_operator_selection

    profile_path = args.profile
    source_root = (args.source_root or REPOSITORY_ROOT).resolve()
    package_input = args.package_input
    preparation_id = args.preparation_id
    if preparation_id is not None:
        from agent_contracts.deployment.layout import DeploymentLayout
        from deploy.control_plane.management_runtime import handoff_package_manager
        from deploy.control_plane.preparation import load_package_preparation, resume_package_preparation

        if (profile_path is not None or args.source_root is not None or package_input
                or not isinstance(args.deployment_root, Path)):
            raise DeploymentControlError(Diagnostic(
                "PREPARATION_SELECTION_CONFLICT", "preparation", "准备 ID 必须与自身部署根一起选择，不能混用另一组输入",
                "使用 --deployment-root 和 --preparation；新配置或新包应重新准备",
            ))
        prepared = load_package_preparation(DeploymentLayout(args.deployment_root), preparation_id)
        handoff_package_manager(prepared, argv=_package_handoff_arguments(
            args, execution, "--deployment-root", str(prepared.deployment_layout.root),
            "--preparation", preparation_id,
        ))
        profile_path, source_root, package_input = prepared.profile_path, prepared.package_root, True
    elif package_input:
        from deploy.control_plane.management_runtime import handoff_package_manager

        arguments = ["--source-root", str(source_root), "--package"]
        if profile_path is not None:
            arguments.extend(("--profile", str(Path(os.path.abspath(profile_path)))))
        if args.deployment_root is not None:
            arguments.extend(("--deployment-root", str(args.deployment_root)))
        handoff_package_manager(source_root, argv=_package_handoff_arguments(args, execution, *arguments))
    if isinstance(profile_path, Path):
        # 显式 Profile 同时确定目标实例和待发布配置；活动配置不参与此次输入解析。
        selected_layout, requested_profile_path, requested_profile = resolve_operator_selection(
            source_root=source_root,
            profile_path=profile_path,
            deployment_root=args.deployment_root,
        )
        if requested_profile_path is None or requested_profile is None:
            raise AssertionError("显式部署请求缺少已解析 Profile")
        active_release = active_release_path(selected_layout)
        if active_release is not None:
            require_layout_release_path(selected_layout, active_release, key="deployment target")
    else:
        # 省略 Profile 时，使用目标实例活动 release 的冻结配置。
        context = _operator_context(args, source_root=source_root)
        selected_layout = context.deployment_layout
        requested_profile_path, requested_profile = context.profile_path, context.profile
        active_release = context.active_release
    resumable_deployment = find_resumable_deployment_plan(
        selected_layout,
        source_root=source_root,
        profile=requested_profile,
        active_release=active_release,
        runner=execution.runner,
        package_input=package_input,
    )
    preview = None
    existing: dict[str, Any] | None = None
    if resumable_deployment is None:
        if preparation_id is not None:
            prepared = resume_package_preparation(selected_layout, preparation_id)
            if not prepared.resources_ready:
                raise DeploymentControlError(Diagnostic(
                    "PREPARATION_RESOURCES_INCOMPLETE", "preparation", "原准备意图的所选资源尚未齐备",
                    "按 deployment-export --preparation 显示的位置补齐同身份资源后续作",
                ))
        preview = build_plan(
            profile_path=requested_profile_path,
            source_root=source_root,
            mode="candidate",
            runner=execution.runner,
            package_input=package_input,
        )
        deployment_plan: Mapping[str, Any] = preview.plan
        deployment_layout = preview.deployment_layout
    else:
        deployment_plan, existing = resumable_deployment
        deployment_layout = selected_layout
    plan_id = str(deployment_plan["plan_id"])
    release = deployment_plan.get("release")
    release_id = release.get("release_id") if isinstance(release, dict) else None
    run_path = deployment_layout.run_file(plan_id)
    candidate_registered = False
    candidate_run: Mapping[str, Any] | None = None
    existing_status: DeploymentRunStatus | None = None
    resuming = False
    if existing is not None or run_path.exists() or run_path.is_symlink():
        registered_plan, registered_layout, loaded_existing = load_registered_run(deployment_layout.plan_file(plan_id))
        existing = loaded_existing
        if registered_layout.root != deployment_layout.root or canonical_json_bytes(
            registered_plan
        ) != canonical_json_bytes(deployment_plan):
            raise DeploymentControlError(
                Diagnostic(
                    "RELEASE_RESUME_IDENTITY_DRIFT",
                    "release",
                    "当前发布摘要与登记 plan 不一致",
                    "保持当前服务状态并核对精确 plan/run 与部署索引",
                )
            )
        try:
            existing_status = parse_str_enum(DeploymentRunStatus, existing.get("status"))
        except (TypeError, ValueError) as exc:
            raise DeploymentControlError(
                Diagnostic(
                    "RELEASE_RESUME_STATUS_INVALID",
                    "release",
                    "登记 run 状态不属于部署状态闭集",
                    "保持当前服务状态并核对原 journal",
                )
            ) from exc
        resuming = (
            existing_status is not DeploymentRunStatus.CANDIDATE_PASSED
            and (
                existing_status.allows_promotion
                or existing_status.allows_install_inverse_recovery(
                    deployment_kind=deployment_plan.get("deployment_kind"),
                    install_commit_point=existing.get("install_commit_point"),
                )
            )
        )
        if existing_status is DeploymentRunStatus.PROMOTED:
            require_registered_terminal_run(
                existing,
                registered_plan,
                expected_status=DeploymentRunStatus.PROMOTED,
            )
            candidate_registered = True
        elif existing_status is DeploymentRunStatus.CANDIDATE_PASSED or resuming:
            candidate_registered = True
    summary: dict[str, object] = {
        "schema": RELEASE_SUMMARY_SCHEMA,
        "plan_id": plan_id,
        "release_id": release_id,
        "deployment_kind": deployment_plan.get("deployment_kind"),
        "input_kind": "prebuilt_package" if deployment_plan.get("schema") == PACKAGE_PLAN_SCHEMA else "source",
        "candidate": {
            "isolated": True,
            "status": "previously_passed" if candidate_registered else "pending",
        },
        "prerequisites": {
            "status": "recovery" if resuming else "not_required",
            "warning_codes": [],
        },
        "promotion_readiness": {
            "status": (
                "promoted"
                if existing_status is DeploymentRunStatus.PROMOTED
                else ("recovery_required" if resuming else "pending")
            ),
            "warning_codes": [],
        },
        "observation": deployment_plan.get("observation"),
        "builder": {"status": "not_applicable"} if deployment_plan.get("schema") == PACKAGE_PLAN_SCHEMA else {
            "driver": deployment_plan.get("build", {}).get("builder", {}).get("driver"),
            "cache": deployment_plan.get("build", {}).get("builder", {}).get("cache"),
        },
    }
    execution.interaction.show_preview(CliDocumentResult(RELEASE_SUMMARY_SCHEMA, summary))
    if existing_status is DeploymentRunStatus.PROMOTED and existing is not None:
        result = _deployment_run_summary(existing)
        return CliDocumentResult(
            RUN_SCHEMA,
            {"release_summary": summary, **result},
        )
    if not candidate_registered:
        if preview is None:
            preview = _registered_candidate_context(deployment_plan, deployment_layout)
        candidate_run = execute_candidate(
            profile_path=requested_profile_path,
            source_root=source_root,
            runner=execution.runner,
            confirmation_prefix=CANDIDATE_CONFIRMATION_PREFIX,
            confirmation=None,
            planned_context=preview,
            require_confirmation=False,
        )
        if (
            not isinstance(candidate_run, Mapping)
            or candidate_run.get("status") != DeploymentRunStatus.CANDIDATE_PASSED.value
        ):
            raise DeploymentControlError(
                Diagnostic(
                    "CANDIDATE_EVIDENCE_REQUIRED",
                    "deploy",
                    "隔离 candidate 未形成自检通过终态",
                    "保持现网并核对 candidate journal",
                )
            )
        candidate_summary = summary["candidate"]
        if isinstance(candidate_summary, dict):
            candidate_summary["status"] = "passed"
        execution.interaction.show_preview(CliDocumentResult(RELEASE_SUMMARY_SCHEMA, summary))
    plan_path = deployment_layout.plan_file(plan_id)
    if not resuming:
        readiness = prepare_registered_promotion(
            plan_path,
            runner=execution.runner,
        )
        readiness_summary = summary["promotion_readiness"]
        if isinstance(readiness_summary, dict):
            readiness_summary["status"] = (
                "ready_for_explicit_promote" if readiness.get("status") == "ready" else readiness.get("status")
            )
            readiness_summary["warning_codes"] = readiness.get("warning_codes", [])
        execution.interaction.show_preview(CliDocumentResult(RELEASE_SUMMARY_SCHEMA, summary))
    confirmation_prefix, confirmation = _command_confirmation(args)
    if not resuming:
        confirmation = execution.interaction.confirmation(
            f"{confirmation_prefix}{plan_id}",
            confirmation,
        )
    promoted = promote_registered_plan(
        plan_path,
        runner=execution.runner,
        confirmation_prefix=confirmation_prefix,
        confirmation=confirmation,
    )
    result = _deployment_run_summary(promoted)
    return CliDocumentResult(
        RUN_SCHEMA,
        {"release_summary": summary, **result},
    )


def _doctor_check_component(check: Mapping[str, object]) -> str | None:
    """将同一快照的 doctor 检查关联到 status ``issues[].component``。

    未识别的检查身份返回 ``None``。
    """

    name = check.get("name")
    if not isinstance(name, str):
        return None
    for prefix in ("container.", "restart-count.", "logging."):
        if name.startswith(prefix):
            return name.split(".", 1)[1]
    return _DOCTOR_SINGLE_CHECK_COMPONENTS.get(name)


def _human_status_issue_remediation(*, component: str, code: str) -> str:
    """提供处置入口；事实、原因码和严重度由同次 doctor 检查给出。"""

    if component in {"registration", "installation_assets"} and code == "ACTIVE_RELEASE_UNAVAILABLE":
        return (
            "首次部署请查看当前入口的 deploy --help，选择配置及源码或标准包输入；已有准备记录按回执续作"
            if component == "registration"
            else "先完成首次部署，再用 lyfk status 核对安装材料"
        )
    if component == "backup":
        return "运行 lyfk backup list 核对备份绑定、真实 catalog 与异常项；不要手工制造备份登记"
    return {
        "INSTALLATION_ASSET_STATUS_UNAVAILABLE": "用 lyfk history 取得 plan/run 路径并核对登记资产",
        "UNMANAGED_DEFAULT_BUILDER_CACHE_PRESENT": "运行 docker buildx du --builder default 只读核对宿主共享缓存",
        "UNMANAGED_DEFAULT_BUILDER_CACHE_QUERY_FAILED": "运行 docker buildx du --builder default 核对查询能力",
    }.get(
        code,
        "保持服务不变；按真实 Profile 与 plan/run 路径核对证据来源后"
        "重新运行 lyfk status 和 lyfk doctor",
    )


def _human_status_issue_advisories(
    document: Mapping[str, object],
    diagnosis: Mapping[str, object],
) -> tuple[Mapping[str, object], ...]:
    """按 (component, code) 关联同一 status 快照的问题与 doctor 检查。

    返回的分级说明和处置入口仅供 Human Presenter 使用，不改变 canonical 文档。"""

    raw_checks = diagnosis.get("checks")
    checks = (
        tuple(item for item in raw_checks if isinstance(item, Mapping))
        if isinstance(raw_checks, Sequence) and not isinstance(raw_checks, str | bytes | bytearray)
        else ()
    )
    by_identity: dict[tuple[str, str], Mapping[str, object]] = {}
    for check in checks:
        component = _doctor_check_component(check)
        code = check.get("code")
        if component is None or not isinstance(code, str):
            continue
        by_identity.setdefault((component, code), check)
    raw_issues = document.get("issues")
    if not isinstance(raw_issues, Sequence) or isinstance(raw_issues, str | bytes | bytearray):
        return ()
    advisories: list[Mapping[str, object]] = []
    for issue in raw_issues:
        if not isinstance(issue, Mapping):
            continue
        component = issue.get("component")
        code = issue.get("code")
        if not isinstance(component, str) or not isinstance(code, str):
            continue
        matched_check = by_identity.get((component, code))
        severity = matched_check.get("severity") if matched_check is not None else "warning"
        summary = (
            matched_check.get("summary")
            if matched_check is not None
            else "当前状态报告该组件存在未闭合问题，但 doctor 没有同原因码证据，不能把它扩大为已确认故障"
        )
        advisories.append(
            {
                "component": component,
                "code": code,
                "severity": severity,
                "summary": summary,
                "remediation": _human_status_issue_remediation(component=component, code=code),
                **(
                    {
                        "check_name": matched_check["name"],
                        "check_code": matched_check["code"],
                    }
                    if matched_check is not None
                    and isinstance(matched_check.get("name"), str)
                    and isinstance(matched_check.get("code"), str)
                    else {}
                ),
            }
        )
    return tuple(advisories)


def _human_operational_warning_advisories(
    document: Mapping[str, object],
) -> tuple[Mapping[str, str], ...]:
    """将 status 的 ``operational_warning_codes`` 投影为仅供 Human 输出的来源、影响和处置。

    已知码使用共享类型定义，未知码保留身份并提供未分类说明。
    """

    raw_codes = document.get("operational_warning_codes")
    if not isinstance(raw_codes, Sequence) or isinstance(raw_codes, str | bytes | bytearray):
        return ()
    advisories: list[Mapping[str, str]] = []
    for raw_code in raw_codes:
        if not isinstance(raw_code, str):
            continue
        try:
            warning = OperationalWarningCode(raw_code)
        except ValueError:
            summary = "活动发布包含当前版本无法分类的运维告警"
            remediation = "保留原始 plan/run 和日志，使用 lyfk history 核对发布记录后重新运行 status"
            source = "unclassified"
        else:
            summary = warning.operator_summary
            remediation = warning.operator_action
            source = warning.source.value
        advisories.append(
            {
                "code": raw_code,
                "severity": "warning",
                "source": source,
                "summary": summary,
                "remediation": remediation,
            }
        )
    return tuple(advisories)


def _handle_entry_show(args: argparse.Namespace, _context: CliExecutionContext) -> CliDocumentResult:
    """通过统一实例选择读取入口归属，宿主路径只进入 Human sidecar。"""

    from deploy.operator_control import entry_document

    document, locations = entry_document(
        source_root=REPOSITORY_ROOT,
        profile_path=args.profile,
        deployment_root=args.deployment_root,
        name=args.name,
    )
    return CliDocumentResult(ENTRY_SCHEMA, document, locations)


def _handle_status(args: argparse.Namespace, context: CliExecutionContext) -> CliDocumentResult:
    """按实例选择与 quick 参数查询完整运行态或快速状态。

    只读执行上下文采集实际状态；完整模式返回 lyraflockDeploymentStatus/v4，
    快速模式返回 lyraflockDeploymentQuickStatus/v2 并明确未采集范围。"""

    from deploy.operator_control import doctor_document, status_document

    operator_context = _operator_context(args)
    quick = args.quick
    document = (
        status_document(operator_context, runner=context.runner, quick=True)
        if quick
        else status_document(operator_context, runner=context.runner)
    )
    human_context: Mapping[str, object] | None = None
    if context.interaction.operator_mode:
        registration = document.get("registration")
        active_plan_id = registration.get("active_plan_id") if isinstance(registration, Mapping) else None
        plan_paths = _human_plan_locations(
            operator_context,
            (active_plan_id,) if isinstance(active_plan_id, str) else (),
        )
        diagnosis = (
            doctor_document(
                operator_context,
                runner=context.runner,
                status_snapshot=document,
            )
            if not quick
            else {}
        )
        human_context = {
            "profile_path": str(operator_context.profile_path),
            "plan_paths": plan_paths,
            "issue_advisories": _human_status_issue_advisories(document, diagnosis),
            "warning_advisories": _human_operational_warning_advisories(document),
        }
    return CliDocumentResult(QUICK_STATUS_SCHEMA if quick else STATUS_SCHEMA, document, human_context)


def _handle_tools_list(args: argparse.Namespace, context: CliExecutionContext) -> CliDocumentResult:
    """读取当前软件生成的完整支持目录，不加载业务依赖。"""
    from deploy.tool_management import read_catalog

    return CliDocumentResult(TOOL_CATALOG_SCHEMA, read_catalog(REPOSITORY_ROOT / TOOL_CATALOG_RELATIVE_PATH))


def _handle_tools_describe(args: argparse.Namespace, context: CliExecutionContext) -> CliDocumentResult:
    """从同一目录展示单工具合同及全部操作策略。"""
    from deploy.tool_management import describe_catalog, read_catalog

    catalog = read_catalog(REPOSITORY_ROOT / TOOL_CATALOG_RELATIVE_PATH)
    return CliDocumentResult(TOOL_DESCRIPTION_SCHEMA, describe_catalog(catalog, args.tool_ref))


def _handle_tools_diff(args: argparse.Namespace, context: CliExecutionContext) -> CliDocumentResult:
    """比较两份合法目录；不比较实例噪声或调用业务能力。"""
    from deploy.tool_management import compare_catalog_files

    return CliDocumentResult(TOOL_DIFF_SCHEMA, compare_catalog_files(args.from_file, args.to_file))


def _handle_tools_query(args: argparse.Namespace, context: CliExecutionContext) -> CliDocumentResult:
    """按部署实例或本地运行根查询；未选目标的 validate 只验证源码软件定义。"""
    from deploy.operator_control import tool_management_document
    from deploy.tool_management import query_local

    operation = args.command_spec.name.removeprefix("tools-")
    runtime_root = args.runtime_root
    deployed = args.profile is not None or args.deployment_root is not None
    if runtime_root is not None and deployed:
        raise DeploymentControlError(
            Diagnostic(
                "TOOL_INSTANCE_TARGET_CONFLICT", "tools", "本地运行根与部署实例不能同时选择", "只使用一种实例选择参数"
            )
        )
    if operation == "status" and runtime_root is None and not deployed:
        raise DeploymentControlError(
            Diagnostic(
                "TOOL_INSTANCE_REQUIRED",
                "tools",
                "状态查询需要明确实例",
                "使用 --runtime-root、--profile、--deployment-root 或安装入口",
            )
        )
    document = (
        tool_management_document(_operator_context(args), operation, runner=context.runner)
        if deployed
        else query_local(REPOSITORY_ROOT, operation, runtime_root)
    )
    return CliDocumentResult(TOOL_STATUS_SCHEMA if operation == "status" else TOOL_VALIDATION_SCHEMA, document)


def _handle_model_configuration(args: argparse.Namespace, context: CliExecutionContext) -> CliDocumentResult:
    """文件、结构和游标错误在访问实例前返回输入失败，运行侧异常保留原分类。"""
    from agent_contracts.runtime.model_configuration import MODEL_CONFIGURATION_SCHEMA
    from deploy.model_configuration import execute_model_command, local_model_configuration, managed_model_configuration

    action = args.command_spec.name.removeprefix("model-")
    runtime_root = args.runtime_root
    deployed = args.profile is not None or args.deployment_root is not None
    if (runtime_root is None) == (not deployed):
        raise DeploymentControlError(Diagnostic("MODEL_INSTANCE_REQUIRED", "model",
            "模型管理必须且只能选择一个已绑定实例", "使用安装入口，或明确选择部署实例或本机应用运行根"))

    def execute(payload: str) -> dict[str, object]:
        """请求通过校验后才定位实例。"""
        if deployed:
            return managed_model_configuration(_operator_context(args), action, payload, runner=context.runner)
        return local_model_configuration(runtime_root, action, payload)

    return CliDocumentResult(MODEL_CONFIGURATION_SCHEMA, execute_model_command(action, args, execute))


def _handle_plugins(args: argparse.Namespace, context: CliExecutionContext) -> CliDocumentResult:
    """向选定实例提交插件策略或资源操作，由实例完成修订比较和持久化。"""
    from agent_contracts.deployment.configuration import (
        DEPLOYMENT_DEFAULT_COMMAND_NAME,
        deployment_input_specs_by_role,
    )
    from agent_contracts.deployment.container import OPERATOR_ENTRY_ARGUMENT
    from agent_contracts.plugins.management import (
        PLUGIN_MANAGEMENT_SCHEMA,
        invalid_plugin_configuration,
        parse_plugin_control_action,
    )
    from deploy.instance_entry import host_entry_path
    from deploy.plugin_management import local_plugins, plugin_configuration_payload

    action = parse_plugin_control_action(args.command_spec.name.removeprefix("plugins-"))
    runtime_root = args.runtime_root
    deployed = args.profile is not None or args.deployment_root is not None
    if (runtime_root is None) == (not deployed):
        raise DeploymentControlError(Diagnostic("PLUGIN_INSTANCE_REQUIRED", "plugins",
            "插件管理必须且只能选择一个已绑定实例", "使用安装入口，或明确选择部署实例或本机应用运行根"))
    try:
        payload = plugin_configuration_payload(getattr(args, "configuration_file", None))
    except (OSError, ValueError):
        return CliDocumentResult(PLUGIN_MANAGEMENT_SCHEMA,
                                 invalid_plugin_configuration(action, getattr(args, "operation_id", None)))
    arguments = {"plugin_id": getattr(args, "plugin_id", None),
                 "operation_id": getattr(args, "operation_id", None), "configuration_json": payload}
    machine_entry = [sys.executable, "-B", str(REPOSITORY_ROOT / "deploy/deploy.py")]
    query_entry = [*machine_entry, OPERATOR_ENTRY_ARGUMENT]
    query_target: list[str] = []
    if deployed:
        from deploy.operator_control import managed_plugins

        selected = _operator_context(args)
        machine_target = ["--deployment-root", str(selected.deployment_layout.root)]
        if isinstance(getattr(args, "bound_deployment_root", None), Path):
            command_name = selected.profile.get(
                deployment_input_specs_by_role()["command_name"].name, DEPLOYMENT_DEFAULT_COMMAND_NAME,
            )
            query_entry = [str(host_entry_path(command_name))]
        else:
            query_target = machine_target
        document = managed_plugins(selected, action, runner=context.runner, **arguments)
    else:
        machine_target = query_target = ["--runtime-root", str(runtime_root.absolute())]
        document = local_plugins(runtime_root, action, **arguments)
    human_context: dict[str, object] = {
        "operation_query_argv": [*query_entry, "plugins", "operation", *query_target],
    }
    if action == "configure":
        human_context["configuration_query_argv"] = [
            *query_entry, "plugins", "configuration", *query_target, "--", args.plugin_id,
        ]
        human_context["configuration_document_query_argv"] = [
            *machine_entry, "plugins-configuration", *machine_target, "--", args.plugin_id,
        ]
    return CliDocumentResult(PLUGIN_MANAGEMENT_SCHEMA, document, human_context=human_context)


def _handle_plugin_transition(args: argparse.Namespace, context: CliExecutionContext) -> CliDocumentResult:
    """在显式选择的正式实例上执行停服维护，不经在线配置 PUT 改变类型。"""
    from agent_contracts.deployment.container import OPERATOR_ENTRY_ARGUMENT
    from agent_contracts.plugins.management import PLUGIN_MANAGEMENT_SCHEMA
    from deploy.plugin_management import plugin_transition_arguments, transition_plugins

    if args.profile is None and args.deployment_root is None:
        raise DeploymentControlError(Diagnostic("PLUGIN_INSTANCE_REQUIRED", "plugins",
            "插件维护必须选择一个已绑定部署实例", "使用安装入口，或明确选择部署实例"))
    action = args.command_spec.name.removeprefix("plugins-")
    arguments = plugin_transition_arguments(args)
    try:
        selected = _operator_context(args)
        document = transition_plugins(action, runner=context.runner, arguments=arguments,
                                      preview=args.preview, context=selected)
    except (OSError, ValueError):
        document = {"schema": PLUGIN_MANAGEMENT_SCHEMA, "action": action,
                    "exit_code": 2, "error_code": "plugin_transition_binding_invalid"}
        return CliDocumentResult(PLUGIN_MANAGEMENT_SCHEMA, document)
    query_target = ["--deployment-root", str(selected.deployment_layout.root)]
    return CliDocumentResult(PLUGIN_MANAGEMENT_SCHEMA, document, human_context={
        "operation_query_argv": [sys.executable, "-B", str(REPOSITORY_ROOT / "deploy/deploy.py"),
                                 OPERATOR_ENTRY_ARGUMENT, "plugins", "resume", "--preview", *query_target],
    })


def _handle_network_show(args: argparse.Namespace, context: CliExecutionContext) -> CliDocumentResult:
    """唯一网络查询路由；目标选择沿用现有实例入口，不自动寻找其他实例。"""
    from deploy.network_control import local_network, managed_network

    deployed = args.profile is not None or args.deployment_root is not None
    if (args.runtime_root is None) == (not deployed):
        raise DeploymentControlError(Diagnostic("NETWORK_INSTANCE_REQUIRED", "network",
            "网络查询必须且只能选择一个实例", "使用安装入口、部署实例参数或 --runtime-root"))
    return (managed_network(_operator_context(args), runner=context.runner) if deployed
            else local_network(args.runtime_root))


def _operator_context(
    args: argparse.Namespace,
    *,
    source_root: Path = REPOSITORY_ROOT,
) -> OperatorContext:
    """从 Profile、显式部署根或安装入口绑定根构造目标实例的运维上下文。

    source_root 提供当前命令的契约与源码上下文；已有活动版本使用其冻结 Profile，
    尚未安装时使用显式 Profile。"""

    from deploy.operator_control import resolve_operator_context

    profile = getattr(args, "profile", None)
    root = getattr(args, "deployment_root", None)
    return resolve_operator_context(
        source_root=source_root,
        profile_path=profile if isinstance(profile, Path) else None,
        deployment_root=root if isinstance(root, Path) else None,
    )


def _human_plan_locations(
    context: OperatorContext,
    plan_ids: Sequence[str],
) -> tuple[Mapping[str, str], ...]:
    """从已登记计划身份形成仅供本机 Human 输出的真实 plan/run 路径。"""

    paths: list[Mapping[str, str]] = []
    for plan_id in dict.fromkeys(plan_ids):
        try:
            plan_path = context.deployment_layout.plan_file(plan_id)
            run_path = context.deployment_layout.run_file(plan_id)
        except ValueError:
            continue
        paths.append(
            {
                "plan_id": plan_id,
                "path": str(plan_path),
                "run_path": str(run_path),
            }
        )
    return tuple(paths)


def _handle_history(args: argparse.Namespace, execution: CliExecutionContext) -> CliDocumentResult:
    """按更新时间倒序查询目标实例的登记历史，并应用请求的条数上限。

    结果标记当前活动版本、收窄敏感字段，人工展示使用同次查询取得的真实位置。"""

    from deploy.operator_control import history_document

    operator_context = _operator_context(args)
    document = history_document(operator_context, limit=args.limit)
    human_context: Mapping[str, object] | None = None
    deployments = document.get("deployments")
    if execution.interaction.operator_mode and isinstance(deployments, Sequence):
        plan_ids = tuple(
            plan_id
            for item in deployments
            if isinstance(item, Mapping) and isinstance((plan_id := item.get("plan_id")), str)
        )
        human_context = {
            "profile_path": str(operator_context.profile_path),
            "plan_paths": _human_plan_locations(operator_context, plan_ids),
        }
    return CliDocumentResult(HISTORY_SCHEMA, document, human_context)


def _handle_doctor(args: argparse.Namespace, context: CliExecutionContext) -> CliDocumentResult:
    """查询登记容器、systemd 和网络证据，返回分级诊断与退出码。

    已有活动版本时按冻结 Profile 诊断；首装前按显式 Profile 核验。"""

    from deploy.operator_control import doctor_document, status_document

    operator_context = _operator_context(args)
    if not context.interaction.operator_mode:
        return CliDocumentResult(
            DOCTOR_SCHEMA,
            doctor_document(operator_context, runner=context.runner),
        )
    status_snapshot = status_document(operator_context, runner=context.runner)
    document = doctor_document(
        operator_context,
        runner=context.runner,
        status_snapshot=status_snapshot,
    )
    return CliDocumentResult(
        DOCTOR_SCHEMA,
        document,
        {
            "profile_path": str(operator_context.profile_path),
            "issue_advisories": _human_status_issue_advisories(status_snapshot, document),
        },
    )


def _handle_logs(args: argparse.Namespace, execution: CliExecutionContext) -> CliStreamResult:
    """按日志来源读取部署容器或本机工作台，返回可中断的脱敏事件流。"""


    window_search = bool(args.trace_id) and not args.follow and args.tail is None
    if args.after_cursor is not None and (args.service != "workbench" or not window_search):
        raise DeploymentControlError(Diagnostic(
            "WORKBENCH_LOG_CURSOR_INVALID", "after_cursor", "游标仅适用于工作台按号历史查询",
            "使用原查询参数和诊断给出的 --after-cursor",
        ))
    tail = args.tail
    if tail is None and not window_search:
        tail = DEFAULT_LOG_TAIL
    since = "24h" if window_search and args.since is None else args.since
    if args.follow and args.until is not None:
        raise DeploymentControlError(
            Diagnostic("LOG_UNTIL_INVALID", "until", "持续跟随不能固定终点", "使用有限历史查询")
        )
    empty_message = (f"所选来源最近 {tail} 条原始日志中无匹配事件。" if tail is not None
                     else "所选来源在查询时间窗内的保留日志中无匹配事件。")
    color = CliStreamColorMode(args.color)
    summarize = not (args.follow or args.trace_id or args.expand_success)
    if args.service == "workbench":
        if args.profile is not None or (
            args.deployment_root is not None and getattr(args, "bound_deployment_root", None) is None
        ):
            raise DeploymentControlError(Diagnostic(
                "WORKBENCH_LOG_TARGET_CONFLICT", "workbench", "工作台日志由本机服务配置定位",
                "移除 --profile 或 --deployment-root 后查询工作台日志",
            ))

        from agent_contracts.runtime.timezone import PROJECT_DISPLAY_TIMEZONE
        from deploy.workbench_journal import workbench_log_events

        events = workbench_log_events(execution.runner, follow=args.follow, tail=tail, since=since,
                                      until=args.until, trace_id=args.trace_id,
                                      after_cursor=args.after_cursor)
        schema = WORKBENCH_LOG_EVENT_SCHEMA
        display_timezone: str | None = PROJECT_DISPLAY_TIMEZONE if execution.interaction.operator_mode else None
    else:
        from deploy.operator_control import (
            follow_log_events,
            log_events,
            operator_display_timezone,
            roles_for_log_target,
        )

        context = _operator_context(args)
        roles = roles_for_log_target(args.service)
        if args.follow:
            assert tail is not None
            events = follow_log_events(context, runner=execution.runner, roles=roles, tail=tail,
                                       since=since, trace_id=args.trace_id)
        else:
            events = log_events(context, runner=execution.runner, roles=roles, tail=tail,
                                since=since, until=args.until, trace_id=args.trace_id)
        schema = LOG_EVENT_SCHEMA
        display_timezone = operator_display_timezone(context) if execution.interaction.operator_mode else None
    return CliStreamResult(schema, events, display_timezone=display_timezone, color_mode=color,
                           empty_message=empty_message, summarize_authorization=summarize)


def _handle_evidence_query(args: argparse.Namespace, context: CliExecutionContext) -> CliDocumentResult:
    """按 trace、时间窗口和明细上限查询统一证据。

    从活动现场与 Docker stdout 采集来源状态、事件和窗口聚合，返回统一证据文档，
    由入口选择人工或机器输出。"""

    from deploy.operator_control import evidence_query_document

    document = evidence_query_document(_operator_context(args), runner=context.runner, trace_id=args.trace_id,
                                       since=args.since, until=args.until, limit=args.limit)
    if args.otlp:
        from deploy.otlp_evidence import otlp_evidence

        output = {key: document[key] for key in ("collection_id", "completeness", "window_sources")}
        output.update(schema=EVIDENCE_OTLP_SCHEMA, otlp=otlp_evidence(document["events"]))
        return CliDocumentResult(EVIDENCE_OTLP_SCHEMA, output, structured_stdout=True)
    return CliDocumentResult(EVIDENCE_QUERY_SCHEMA, document)


def _handle_evidence_summary(args: argparse.Namespace, context: CliExecutionContext) -> CliDocumentResult:
    """汇总目标实例时间窗口内的统一证据，不返回逐行业务事件。

    采集使用活动现场与 Docker stdout，返回统一证据文档，由入口选择人工或机器输出。"""

    from deploy.operator_control import evidence_summary_document

    return CliDocumentResult(
        EVIDENCE_SUMMARY_SCHEMA,
        evidence_summary_document(
            _operator_context(args),
            runner=context.runner,
            since=args.since,
            until=args.until,
        ),
    )


def _handle_deployment_export(args: argparse.Namespace, context: CliExecutionContext) -> CliDocumentResult:
    """静态清单不构造完整业务上下文；显式观察才取得外部命令执行器。"""
    from deploy.control_plane.contracts import (
        DEPLOYMENT_EXPORT_RECEIPT_SCHEMA,
        DEPLOYMENT_EXPORT_SCHEMA,
    )
    from deploy.deployment_export import (
        collect_deployment_export,
        write_deployment_export,
    )

    if args.stdout and args.output is not None:
        raise DeploymentControlError(Diagnostic(
            "EXPORT_OUTPUT_CONFLICT", "output", "文件输出与标准输出不能同时选择", "选择一种明确输出方式",
        ))
    layout, report = collect_deployment_export(
        deployment_root=args.deployment_root,
        profile_path=args.profile,
        preparation_id=args.preparation_id,
        observe=args.observe,
        runner_factory=lambda: context.runner,
    )
    if args.stdout:
        return CliDocumentResult(DEPLOYMENT_EXPORT_SCHEMA, report, structured_stdout=True)
    return CliDocumentResult(DEPLOYMENT_EXPORT_RECEIPT_SCHEMA, write_deployment_export(layout, report, args.output))


def _handle_support_bundle(args: argparse.Namespace, context: CliExecutionContext) -> CliDocumentResult:
    """将登记对象状态和只读证据写入有界脱敏支持包，拒绝覆盖输出文件。

    返回大小、摘要、权限和创建状态的安全回执，不公开支持材料正文。"""

    from deploy.operator_control import support_bundle

    output_path = Path(os.path.abspath(args.output))
    document = support_bundle(
        _operator_context(args),
        runner=context.runner,
        output=output_path,
        trace_id=args.trace_id,
        since=args.since,
        until=args.until,
    )
    human_context = {"output_path": str(output_path)} if context.interaction.operator_mode else None
    return CliDocumentResult(SUPPORT_BUNDLE_SCHEMA, document, human_context)


def _handle_storage_schema_status(
    args: argparse.Namespace,
    _context: CliExecutionContext,
) -> CliDocumentResult:
    """只读查询完整登记域和发布清单声明的持久版本。

    投影不调用外部命令或终端交互；版本相符不代表本次完成现场目录核验或允许发布。"""

    from deploy.operator_control import storage_schema_status_document

    return CliDocumentResult(
        STORAGE_SCHEMA_STATUS_SCHEMA,
        storage_schema_status_document(_operator_context(args)),
    )


def _handle_rotation_status(args: argparse.Namespace, context: CliExecutionContext) -> CliDocumentResult:
    """查询证书与凭据状态，TLS 材料核验使用活动 backend 精确镜像的一次性容器。

    返回证书与凭据的脱敏检查状态，不包含文件路径或正文。"""

    from deploy.operator_control import rotation_status_document

    return CliDocumentResult(
        ROTATION_STATUS_SCHEMA,
        rotation_status_document(_operator_context(args), runner=context.runner),
    )


def _handle_backup_list(args: argparse.Namespace, context: CliExecutionContext) -> CliDocumentResult:
    """通过宿主备份入口列出目标实例的 catalog、保留预览和摘要。"""

    from deploy.operator_control import run_backup_catalog_command

    return CliDocumentResult(
        POSTGRES_BACKUP_PREVIEW_SCHEMA,
        run_backup_catalog_command(
            _operator_context(args),
            runner=context.runner,
            command="list",
        ),
    )


def _handle_backup_verify(args: argparse.Namespace, context: CliExecutionContext) -> CliDocumentResult:
    """在实例排他操作锁内验证密文、文件清单与 WAL，返回脱敏完整性回执。"""

    from deploy.operator_control import run_backup_catalog_command

    return CliDocumentResult(
        POSTGRES_BACKUP_VERIFICATION_SCHEMA,
        run_backup_catalog_command(
            _operator_context(args),
            runner=context.runner,
            command="verify",
            backup_set_ref=str(args.backup_set_ref),
        ),
    )


def _handle_backup_prune_preview(
    args: argparse.Namespace,
    context: CliExecutionContext,
) -> CliDocumentResult:
    """在实例排他操作锁内生成零删除预览、保留/删除引用与确认摘要。"""

    from deploy.operator_control import run_backup_catalog_command

    return CliDocumentResult(
        POSTGRES_BACKUP_PREVIEW_SCHEMA,
        run_backup_catalog_command(
            _operator_context(args),
            runner=context.runner,
            command="prune-preview",
        ),
    )


def _handle_backup_prune(args: argparse.Namespace, execution: CliExecutionContext) -> CliDocumentResult:
    """预览并精确确认，再在实例排他锁内核验 catalog 和最新保留制品后清理。"""

    from deploy.operator_control import run_backup_catalog_command

    context = _operator_context(args)
    preview = run_backup_catalog_command(
        context,
        runner=execution.runner,
        command="prune-preview",
    )
    digest = str(preview["catalog_digest"])
    if not preview["retain_refs"]:
        raise DeploymentControlError(
            Diagnostic(
                "BACKUP_CATALOG_RESULT_INVALID",
                "backup catalog",
                "备份清理预览没有可保留的备份组",
                "保留目录，先创建并验证至少一组备份",
            )
        )
    if preview["anomaly_count"] != 0:
        raise DeploymentControlError(
            Diagnostic(
                "BACKUP_CATALOG_INCOMPLETE",
                "backup catalog",
                "备份目录存在无法核验的条目，清理保持零删除",
                "保留现有制品，核对目录条目、文件身份及对应回执，再重新获取清理预览",
            )
        )
    confirmation_prefix, provided = _command_confirmation(args)
    expected = f"{confirmation_prefix}{digest}"
    actual = provided or ""
    if execution.interaction.stdin_tty and not actual:
        execution.interaction.show_preview(CliDocumentResult(POSTGRES_BACKUP_PREVIEW_SCHEMA, preview))
        actual = execution.interaction.confirmation(expected, provided) or ""
    if actual != expected:
        raise DeploymentControlError(
            Diagnostic(
                "CONFIRMATION_MISMATCH",
                "confirmation",
                "备份清理确认词不匹配",
                "重新获取预览并提供与 catalog digest 绑定的精确确认词",
            )
        )
    return CliDocumentResult(
        POSTGRES_BACKUP_PRUNE_RESULT_SCHEMA,
        run_backup_catalog_command(
            context,
            runner=execution.runner,
            command="prune",
            catalog_digest=digest,
        ),
    )


HANDLERS: Final[Mapping[str, CommandHandler]] = {
    "backup_list": _handle_backup_list,
    "backup_prune": _handle_backup_prune,
    "backup_prune_preview": _handle_backup_prune_preview,
    "backup_verify": _handle_backup_verify,
    "candidate": _handle_candidate,
    "candidate_abort": _handle_candidate_abort,
    "configuration": _handle_configuration,
    "deploy": _handle_deploy,
    "deployment_export": _handle_deployment_export,
    "doctor": _handle_doctor,
    "entry_show": _handle_entry_show,
    "evidence_query": _handle_evidence_query,
    "evidence_summary": _handle_evidence_summary,
    "history": _handle_history,
    "logs": _handle_logs,
    "model_configuration": _handle_model_configuration,
    "network_show": _handle_network_show,
    "node_services": _handle_node_services,
    "package_prepare": _handle_package_prepare,
    "plan": _handle_plan,
    "plugin_transition": _handle_plugin_transition,
    "plugins": _handle_plugins,
    "profile_import": _handle_profile_import,
    "promote": _handle_promote,
    "rotation_status": _handle_rotation_status,
    "status": _handle_status,
    "storage_schema_status": _handle_storage_schema_status,
    "support_bundle": _handle_support_bundle,
    "tools_describe": _handle_tools_describe,
    "tools_diff": _handle_tools_diff,
    "tools_list": _handle_tools_list,
    "tools_query": _handle_tools_query,
}
