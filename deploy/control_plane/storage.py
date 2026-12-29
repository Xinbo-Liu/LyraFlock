"""已登记 PostgreSQL 实例的宿主命令、候选代次准备与发布前容量核验。"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from agent_contracts.deployment.configuration import deployment_input_specs_by_derived_value_kind
from agent_contracts.deployment.storage.backup import (
    PostgresBackupCommand,
    parse_postgres_backup_document,
    validate_postgres_backup_document,
)
from agent_contracts.deployment.storage.generation import (
    StorageGenerationCommand,
    parse_storage_generation_json_document,
    validate_storage_generation_command_document,
)
from deploy.application_postgres import (
    application_postgres_binding_path,
    load_application_postgres_binding,
    managed_capacity_start_commands,
    managed_generation_command,
    managed_initialization_command,
)
from deploy.bounded_subprocess import RegisteredPythonExecutable
from deploy.control_plane.contracts import CommandRunner, CompletedCommand, DeploymentPlanContext
from deploy.control_plane.diagnostics import (
    control_error,
)
from deploy.control_plane.local_io import (
    isolated_host_python_environment,
)
from deploy.postgres_backup import managed_backup_command
from scripts.common.python_layout import repository_python_module_command


def _run_registered_postgres_python(runner: CommandRunner, arguments: Sequence[str], *,
                                    model_environment: Mapping[str, str] | None = None) -> CompletedCommand:
    """直接以有界进程原语执行已登记解释器，保留同一组输出及超时边界。

    调用方只可传入由受管 PG 或备份绑定校验并构造的命令；不从外部输入拼接源码或 shell。
    """

    if not arguments or not Path(arguments[0]).is_absolute():
        raise ValueError("postgres_registered_python_path_invalid")
    command = (RegisteredPythonExecutable(arguments[0]), *arguments[1:])
    environment = isolated_host_python_environment()
    if model_environment:
        environment.update(model_environment)
    return runner.run(command, env=environment)


def _ensure_application_postgres_initialized(
    instance_root: Path,
    runner: CommandRunner,
    *,
    expected_instance: str | None = None,
    expected_generation: str | None = None,
) -> None:
    """首装只由冻结身份消费显式安装请求；已有实例只核验登记，不重建角色或容器。"""
    path = application_postgres_binding_path(instance_root)
    if not path.exists():
        if expected_instance is None or expected_generation is None:
            raise ValueError("postgres_existing_application_binding_missing")
        _run_registered_postgres_python(
            runner, managed_initialization_command(
                instance_root, expected_instance=expected_instance, expected_generation=expected_generation
            ),
        )
    binding = load_application_postgres_binding(path)
    if expected_instance is not None and (binding.instance_id, binding.storage_generation) != (
        expected_instance,
        expected_generation,
    ):
        raise ValueError("postgres_initialized_application_identity_mismatch")


def _storage_command(
    context: DeploymentPlanContext,
    runner: CommandRunner,
    command: StorageGenerationCommand | PostgresBackupCommand,
    *arguments: str,
) -> dict[str, Any]:
    """按候选实例的资源登记执行宿主存储命令，返回已验证的脱敏证据。"""

    return _run_storage_command(
        instance=context.candidate_instance_root,
        environment=context.candidate_environment,
        runner=runner,
        command=command,
        arguments=arguments,
    )


def _run_storage_command(
    *,
    instance: Path,
    environment: Mapping[str, str],
    runner: CommandRunner,
    command: StorageGenerationCommand | PostgresBackupCommand,
    arguments: Sequence[str] = (),
) -> dict[str, Any]:
    """使用实例登记的解释器与代码执行 PG 管理命令。

    运行环境只用于核对冻结 generation；角色 Secret、命令入口与资源路径均由私密绑定提供。
    备份回执还须匹配本次引用、catalog 摘要及完整数据库身份。
    """

    try:
        binding = load_application_postgres_binding(application_postgres_binding_path(instance))
        generation_name = deployment_input_specs_by_derived_value_kind()["storage_generation"].name
        if environment.get(generation_name) != binding.storage_generation:
            raise ValueError("postgres_generation_environment_mismatch")
        if isinstance(command, PostgresBackupCommand):
            allowed = {"--backup-set-ref", "--catalog-digest"}
            if len(arguments) % 2 or any(flag not in allowed for flag in arguments[::2]):
                raise ValueError("postgres_backup_arguments_invalid")
            if len(set(arguments[::2])) != len(arguments[::2]):
                raise ValueError("postgres_backup_arguments_duplicate")
            options = dict(zip(arguments[::2], arguments[1::2], strict=True))
            expected_ref = options.get("--backup-set-ref")
            expected_catalog = options.get("--catalog-digest")
            arguments_tuple = managed_backup_command(
                binding.backup_binding,
                command.value,
                backup_set_ref=expected_ref,
                catalog_digest=expected_catalog,
                expected_instance_id=binding.instance_id,
                expected_profile_file=binding.profiles["backup"],
            )
            result = _run_registered_postgres_python(runner, arguments_tuple)
            value = parse_postgres_backup_document(result.stdout)
            verified = validate_postgres_backup_document(
                command,
                value,
                expected_backup_set_ref=expected_ref,
                expected_catalog_digest=expected_catalog,
            )
            if command in {PostgresBackupCommand.CREATE, PostgresBackupCommand.VERIFY} and (
                verified.get("instance_id") != binding.instance_id
                or verified.get("database_id") != binding.database_id
                or verified.get("storage_generation") != binding.storage_generation
            ):
                raise ValueError("postgres_backup_identity_mismatch")
            return verified
        if command is StorageGenerationCommand.PROMOTE:
            for capacity_command in managed_capacity_start_commands(binding):
                runner.run(capacity_command)
        if command is StorageGenerationCommand.PREPARE_EMPTY and environment.get("PLUGIN_CONFIGURATION_HOST_FILE"):
            arguments = (*arguments, "--plugin-deployment-file", environment["PLUGIN_CONFIGURATION_HOST_FILE"])
        model_environment = ({key: value for key, value in environment.items()
                              if key.startswith("LYRAFLOCK_AI_MODEL_GATEWAY_")}
                             if command is StorageGenerationCommand.PREPARE_EMPTY else None)
        result = _run_registered_postgres_python(runner, managed_generation_command(binding, command, arguments),
                                                 model_environment=model_environment)
        return validate_storage_generation_command_document(
            command,
            parse_storage_generation_json_document(result.stdout),
        )
    except (OSError, TypeError, KeyError, ValueError) as exc:
        raise control_error(
            "STORAGE_EVIDENCE_INVALID",
            "PostgreSQL storage",
            "受管 PostgreSQL 绑定或命令证据与冻结实例不一致",
            "补齐该实例独立资源登记并核对宿主解释器、角色 Secret 和数据库身份",
        ) from exc


def _prepare_candidate_storage(
    context: DeploymentPlanContext,
    runner: CommandRunner,
) -> dict[str, Any]:
    """创建并 CAS 激活一组来源为空的候选应用 PG 数据库。

    参数:
        context（DeploymentPlanContext）表示冻结的 generation 与 instance 引用。
        runner（CommandRunner）表示执行存储代次 CLI 的命令边界。

    返回:
        dict[str, Any]: 已进入 active 阶段的候选存储证据。

    异常:
        DeploymentControlError: prepare 证据缺少 revision 或 promote 未进入 active 时抛出。
    """

    prepared = _storage_command(
        context,
        runner,
        StorageGenerationCommand.PREPARE_EMPTY,
        "--expected-revision",
        "0",
    )
    active = _storage_command(
        context,
        runner,
        StorageGenerationCommand.PROMOTE,
        "--expected-revision",
        str(prepared["revision"]),
    )
    if active.get("phase") != "active":
        raise control_error(
            "CANDIDATE_STORAGE_NOT_ACTIVE",
            "candidate storage",
            "隔离候选应用 PG 数据库没有进入 active 阶段",
            "保留原 plan/run 和存储绑定，核对候选代次状态；需要取消时使用原计划的 candidate-abort",
        )
    return active


def require_production_backup_capacity(
    *,
    environment: Mapping[str, str],
    instance_root: Path,
    runner: CommandRunner,
) -> None:
    """停服前沿当前事务执行器核验已登记 PG 实例的备份与恢复容量；明确关闭备份时跳过。"""

    try:
        binding = load_application_postgres_binding(application_postgres_binding_path(instance_root))
        generation = environment[deployment_input_specs_by_derived_value_kind()["storage_generation"].name]
        if binding.storage_generation != generation:
            raise ValueError("postgres_backup_generation_mismatch")
        if binding.backup_binding is None:
            return
        result = _run_registered_postgres_python(
            runner,
            repository_python_module_command(
                binding.python_executable,
                binding.code_root,
                "scripts.operations.runtime.application_postgres",
                "--binding",
                str(binding.path),
                "inspect-capacity",
            ),
        )
        document = json.loads(result.stdout)
        if (
            not isinstance(document, dict)
            or document.get("schema") != "lyraflockPostgresBackupCapacity/v1"
            or document.get("instance_id") != binding.instance_id
            or document.get("database_id") != binding.database_id
            or document.get("storage_generation") != binding.storage_generation
            or document.get("sufficient") is not True
        ):
            raise ValueError("postgres_backup_capacity_evidence_invalid")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise control_error(
            "BACKUP_CAPACITY_UNAVAILABLE",
            "production backup",
            "已登记 PostgreSQL 实例、备份上限或备份/恢复卷容量未通过核验",
            "不停止服务；修复显式实例资源、只读角色与异机备份登记后重试",
        ) from exc
