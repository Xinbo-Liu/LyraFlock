"""提供面向维护者的发布前置检查、运行态查询、诊断和受控运维操作。

本模块只沿活动指针、登记 release、Compose 项目和服务角色解析运行对象。容器、镜像、宿主路径、
端点和 CIDR 作为排障事实完整保留；仅凭据在中央边界替换。支持包写入和备份 catalog 清理仍必须
经过不覆盖、精确确认及漂移失败关闭边界。
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import math
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import time
from collections.abc import Callable, Generator, Iterable, Mapping, Sequence
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from agent_contracts.deployment.configuration import (
    DEPLOYMENT_SECRET_BINDINGS,
    deployment_input_specs_by_derived_value_kind,
    deployment_input_specs_by_role,
    deployment_tls_bindings_by_role,
    parse_runtime_config_integer_text,
    runtime_config_environment_name,
)
from agent_contracts.deployment.container import (
    DEPLOYMENT_SERVICE_ROLES,
    DeploymentServiceRole,
    deployment_image_specs_by_role,
)
from agent_contracts.deployment.layout import DeploymentLayout, DeploymentReleaseLayout
from agent_contracts.deployment.release import (
    DEPLOYMENT_QUERY_EXTERNAL_COMMAND_TIMEOUT_SECONDS,
)
from agent_contracts.deployment.runtime_layout import (
    LOCAL_STATE_PATH,
    compose_application_root_path,
)
from agent_contracts.deployment.storage.backup import (
    POSTGRES_BACKUP_RETAIN_COUNT,
    PostgresBackupCommand,
    parse_postgres_backup_document,
    validate_postgres_backup_document,
)
from agent_contracts.deployment.storage.schema import STORAGE_DATABASE_SPECS, SchemaIdentity
from agent_contracts.foundation.safety import is_full_object_id
from agent_contracts.observability.audit import AUDIT_RETENTION_SECONDS
from agent_contracts.observability.diagnostics import sanitize_diagnostic_value
from agent_contracts.plugins.management import PluginControlAction
from agent_contracts.runtime.timezone import PROJECT_DISPLAY_TIMEZONE
from agent_contracts.tls_material_status import TLS_MATERIAL_STATUS_SCHEMA
from deploy import log_streams
from deploy.application_postgres import application_postgres_binding_path, load_application_postgres_binding
from deploy.buildkit_transport import verify_project_builder_nested_mtu
from deploy.buildx_identity import (
    BuildkitRegistryConfigError,
    BuildxIdentityError,
    buildx_version_matches,
    project_builder_registry_config_matches,
    resolve_engine_buildkit_registry_config,
    resolve_project_builder_identity,
)
from deploy.control_plane.build import plan_builder
from deploy.control_plane.contracts import (
    DEFAULT_HISTORY_LIMIT as DEFAULT_HISTORY_LIMIT,
)
from deploy.control_plane.contracts import (
    DEFAULT_LOG_TAIL as DEFAULT_LOG_TAIL,
)
from deploy.control_plane.contracts import (
    DOCTOR_SCHEMA as DOCTOR_SCHEMA,
)
from deploy.control_plane.contracts import (
    HISTORY_SCHEMA as HISTORY_SCHEMA,
)
from deploy.control_plane.contracts import (
    LOG_EVENT_SCHEMA as LOG_EVENT_SCHEMA,
)
from deploy.control_plane.contracts import (
    QUICK_STATUS_SCHEMA,
    CommandExecutionPolicy,
    CommandRunner,
    CompletedCommand,
    DeploymentControlError,
    DeploymentRunStatus,
    OperationalWarningCode,
    plan_package_input,
    validate_persisted_operational_warning_fields,
)
from deploy.control_plane.contracts import (
    ROTATION_STATUS_SCHEMA as ROTATION_STATUS_SCHEMA,
)
from deploy.control_plane.contracts import (
    STATUS_SCHEMA as STATUS_SCHEMA,
)
from deploy.control_plane.contracts import (
    STORAGE_SCHEMA_STATUS_SCHEMA as STORAGE_SCHEMA_STATUS_SCHEMA,
)
from deploy.control_plane.contracts import (
    SUPPORT_BUNDLE_SCHEMA as SUPPORT_BUNDLE_SCHEMA,
)
from deploy.control_plane.diagnostics import (
    control_error,
)
from deploy.control_plane.instance import project_instance
from deploy.control_plane.knowledge_application import verify_published_knowledge_application_v2
from deploy.control_plane.local_io import (
    isolated_host_python_environment,
    load_json_file,
    parse_env_file,
    single_inspect_document,
)
from deploy.control_plane.planning import (
    load_profile,
    load_release_runtime_policy,
    profile_contract,
    release_input_path,
)
from deploy.control_plane.runtime_evidence import (
    RegisteredReleaseQuery,
    capture_install_network_evidence,
    registered_service_runtime_evidence,
    unit_states,
)
from deploy.control_plane.state_store import (
    DeploymentIndexSnapshot,
    active_release_path,
    load_deployment_index,
    load_registered_audit_run,
)
from deploy.edge_public_identity import (
    EdgePublicIdentityError,
    load_edge_public_identity,
)
from deploy.evidence_contracts import (
    DEFAULT_EVIDENCE_LIMIT,
    DEFAULT_EVIDENCE_SINCE,
    EVIDENCE_EMISSION_GUARANTEE,
    EVIDENCE_QUERY_SCHEMA,
    EVIDENCE_SUMMARY_SCHEMA,
    MAX_EVIDENCE_DETAIL_BYTES,
    ActiveEvidenceRuntimeConfig,
    EvidenceRequest,
    EvidenceRequestError,
    build_evidence_request,
    is_evidence_safe_reference,
    normalize_evidence_rfc3339_timestamp,
)
from deploy.evidence_control import (
    EVIDENCE_COLLECTION_TIMEOUT_SECONDS,
    collect_evidence_document,
    project_evidence_summary,
)
from deploy.host_file_security import read_storage_generation_state_projection
from deploy.host_file_security import (
    validate_root_exclusive_directory_chain as _validate_root_exclusive_directory_chain,
)
from deploy.json_contract import (
    canonical_json_bytes,
    newest_json_items_within,
    newest_json_suffix_lengths,
)
from deploy.release_log_history import ReleaseLogReader, ReleaseLogSource
from deploy.runtime_module_authorization import authorized_python_module_args
from deploy.support_evidence import support_evidence
from deploy.temporary_container import TemporaryContainerCleanupError, run_temporary_container
from scripts.operations.edge_security.runtime import (
    EdgeRuntimePolicyDocument,
)

_STATUS_DOCUMENT_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "schema",
        "deployment_kind",
        "deployment_status",
        "deployment_self_verified",
        "operational_warning_codes",
        "active_release",
        "registration",
        "services",
        "systemd",
        "acl",
        "storage",
        "disk",
        "certificate",
        "backup",
        "builder",
        "shared_network",
        "installation_assets",
        "issues",
    }
)
_FINITE_LOG_CLEANUP_RESERVE_SECONDS: Final[float] = 1.0
MAX_HISTORY_LIMIT: Final[int] = 200
_MAX_SUPPORT_BUNDLE_BYTES: Final[int] = 32 * 1024 * 1024
_MAX_SUPPORT_DOCUMENT_BYTES: Final[int] = 28 * 1024 * 1024
_MAX_SUPPORT_FAILURE_BYTES: Final[int] = 28 * 1024 * 1024
_DISK_WARNING_USED_PERCENT: Final[float] = 85.0
_DISK_FAILURE_USED_PERCENT: Final[float] = 95.0
_CERTIFICATE_NOTICE_DAYS: Final[int] = 60
_CERTIFICATE_WARNING_DAYS: Final[int] = 30
_CERTIFICATE_CRITICAL_DAYS: Final[int] = 7
_STATUS_CODE_PATTERN: Final[re.Pattern[str]] = re.compile(r"[A-Z][A-Z0-9_]{0,127}")
type DoctorSeverity = Literal["ok", "warning", "failed"]
type BackupCatalogCommand = Literal["create", "list", "verify", "prune-preview", "prune"]


@dataclass(frozen=True, slots=True)
class _CheckEvaluation:
    """状态问题与 doctor 共用的严重度和稳定分类。"""

    severity: DoctorSeverity
    code: str


def _backup_catalog_storage_command(command: BackupCatalogCommand) -> PostgresBackupCommand:
    """将公开备份命令映射到 PostgreSQL 备份控制面的命令类型。"""
    try:
        return PostgresBackupCommand(command)
    except ValueError:
        raise control_error(
            "BACKUP_CATALOG_COMMAND_INVALID",
            "backup catalog",
            "备份命令不在登记闭集",
            "使用create/list/verify/prune-preview/prune",
        ) from None


@dataclass(frozen=True, slots=True)
class OperatorContext:
    """绑定一次运维查询使用的精确 Profile、部署根和活动 release。"""

    source_root: Path
    profile_path: Path
    profile: Mapping[str, str]
    deployment_layout: DeploymentLayout
    instance_root: Path
    active_release: Path | None
    query: _StatusQuery | None = field(default=None, repr=False, compare=False)


@dataclass
class _StatusQuery:
    """单次状态采集的截止时间、只读材料及命令快照；不跨请求或事务共享。"""

    delegate: CommandRunner
    deadline: float
    index: DeploymentIndexSnapshot | None = None
    releases: dict[Path, RegisteredReleaseQuery] = field(default_factory=dict)
    policies: dict[Path, EdgeRuntimePolicyDocument] = field(default_factory=dict)
    containers: dict[DeploymentServiceRole, ResolvedContainer] = field(default_factory=dict)
    audit_runs: dict[str, tuple[dict[str, Any], DeploymentLayout, dict[str, Any]]] = field(default_factory=dict)
    commands: dict[tuple[tuple[str, ...], bool], CompletedCommand] = field(default_factory=dict)
    uncollected: set[str] = field(default_factory=set)
    component: str = "services"

    @property
    def control_environment(self) -> Mapping[str, str]:
        """透传执行器已经冻结的宿主环境，不继承进程额外变量。"""

        return self.delegate.control_environment

    def remaining(self) -> float:
        """预算耗尽后拒绝继续发起命令，并登记未完成组件。"""

        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            self.uncollected.add(self.component)
            raise control_error(
                "STATUS_BUDGET_EXHAUSTED", "status", "状态采集总预算已耗尽", "重新查询或按组件排查外部命令延迟"
            )
        return remaining

    def collect[T](self, component: str, action: Callable[..., T], *args: Any, **kwargs: Any) -> T:
        """在组件边界记录预算；超时结果不能被投影为健康。"""

        self.component = component
        self.remaining()
        result = action(*args, **kwargs)
        self.remaining()
        return result

    def release(self, root: Path) -> RegisteredReleaseQuery:
        """同一 release 的冻结材料在当前请求内只加载一次。"""

        if root not in self.releases:
            self.remaining()
            self.releases[root] = RegisteredReleaseQuery.read(root, policy=self.policy(root))
        return self.releases[root]

    def policy(self, root: Path) -> EdgeRuntimePolicyDocument:
        """策略读取不连带加载容器定位所需的其他材料。"""

        if root not in self.policies:
            self.remaining()
            self.policies[root] = load_release_runtime_policy(root)
        return self.policies[root]

    def run(
        self,
        args: Sequence[str],
        *,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        check: bool = True,
        execution_policy: CommandExecutionPolicy | None = None,
    ) -> CompletedCommand:
        """复用精确 Docker 只读结果；每条实际命令消费同一剩余预算。"""

        remaining = self.remaining()
        command = tuple(args)
        cacheable = (
            cwd is None
            and env is None
            and command[:3]
            in {
                ("docker", "container", "ls"),
                ("docker", "container", "inspect"),
                ("docker", "image", "inspect"),
                ("docker", "network", "inspect"),
            }
        )
        cache_key = command, check
        if cacheable and cache_key in self.commands:
            return self.commands[cache_key]
        limiter = getattr(self.delegate, "limit_command_timeout", None)
        scope = limiter(self.remaining) if callable(limiter) else nullcontext()
        bounded_policy = execution_policy
        if not callable(limiter):
            seconds = max(1, math.ceil(remaining))
            bounded_policy = (
                CommandExecutionPolicy(seconds)
                if execution_policy is None
                else replace(execution_policy, hard_timeout_seconds=min(seconds, execution_policy.hard_timeout_seconds))
            )
        try:
            with scope:
                result = self.delegate.run(command, cwd=cwd, env=env, check=check, execution_policy=bounded_policy)
        except DeploymentControlError:
            self.remaining()
            raise
        self.remaining()
        if cacheable:
            self.commands[cache_key] = result
        return result


def _query_index(context: OperatorContext) -> Mapping[str, Mapping[str, str]]:
    """状态查询复用不可变索引；独立操作仍重新校验索引。"""

    if context.query is None:
        indexed: Mapping[str, Mapping[str, str]] = load_deployment_index(context.deployment_layout)["deployments"]
        return indexed
    if context.query.index is None:
        context.query.index = DeploymentIndexSnapshot.read(context.deployment_layout)
    return context.query.index.deployments


def _query_audit_run(context: OperatorContext, plan_id: str) -> tuple[dict[str, Any], DeploymentLayout, dict[str, Any]]:
    """复用同次查询已验证的 plan/run，事务执行入口不使用此缓存。"""

    if context.query is None:
        return load_registered_audit_run(context.deployment_layout.plan_file(plan_id))
    query = context.query
    if plan_id not in query.audit_runs:
        _query_index(context)
        query.audit_runs[plan_id] = load_registered_audit_run(
            context.deployment_layout.plan_file(plan_id), index_snapshot=query.index
        )
    return query.audit_runs[plan_id]


@dataclass(frozen=True, slots=True)
class ResolvedContainer:
    """保存内部 Docker 查询所需身份及可公开运行状态。"""

    role: DeploymentServiceRole
    container_id: str
    public_runtime: Mapping[str, object]


def _restricted_operations_container_args(
    *,
    network: Literal["none", "host"],
    pids_limit: int,
    memory: str,
    cpus: str,
    tmpfs: str | None = None,
) -> list[str]:
    """生成临时运维容器的 ``docker create`` 前缀，固定只读根、去权和禁止提权。

    网络仅可关闭或使用宿主命名空间；调用方提供进程、内存、CPU 上限及可选 tmpfs。
    """

    arguments = [
        "docker",
        "create",
        "--rm",
        "--network",
        network,
        "--read-only",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges:true",
        "--pids-limit",
        str(pids_limit),
        "--memory",
        memory,
        "--cpus",
        cpus,
    ]
    if tmpfs is not None:
        arguments.extend(("--tmpfs", tmpfs))
    return arguments


def resolve_operator_selection(
    *,
    source_root: Path,
    profile_path: Path | None,
    deployment_root: Path | None = None,
) -> tuple[DeploymentLayout, Path | None, Mapping[str, str] | None]:
    """只按显式输入选择实例；入口占用查询也可选择尚未安装的根。"""

    source_root = source_root.resolve()
    if deployment_root is not None and not deployment_root.is_absolute():
        raise control_error(
            "DEPLOYMENT_ROOT_INVALID",
            "deployment root",
            "部署根必须是显式绝对路径",
            "使用 --deployment-root 指定实例根",
        )
    selected_root = deployment_root.resolve() if deployment_root is not None else None
    selected_profile = Path(os.path.abspath(profile_path)) if profile_path is not None else None
    profile = (
        load_profile(selected_profile, profile_contract(source_root)) if selected_profile is not None else None
    )
    roles = deployment_input_specs_by_role()
    if profile is not None:
        profile_root = Path(profile[roles["deployment_root"].name]).resolve()
        if selected_root is not None and selected_root != profile_root:
            raise control_error(
                "INSTANCE_TARGET_MISMATCH",
                "profile",
                "Profile 与入口绑定的部署根不一致",
                "使用目标实例自己的入口和 Profile",
            )
        selected_root = profile_root
    if selected_root is None:
        raise control_error(
            "INSTANCE_TARGET_REQUIRED",
            "deployment root",
            "源码查询缺少明确实例目标",
            "显式提供 --profile 或 --deployment-root；已安装入口自动绑定自身实例",
        )
    return DeploymentLayout(selected_root), selected_profile, profile


def resolve_operator_context(
    *,
    source_root: Path,
    profile_path: Path | None,
    deployment_root: Path | None = None,
) -> OperatorContext:
    """解析所选实例自己的活动指针及冻结 Profile，不回退宿主单例。"""

    deployment_layout, selected_profile, profile = resolve_operator_selection(
        source_root=source_root,
        profile_path=profile_path,
        deployment_root=deployment_root,
    )
    selected_root = deployment_layout.root
    roles = deployment_input_specs_by_role()
    active_release = active_release_path(deployment_layout)
    if active_release is not None and active_release != deployment_layout.release_layout(active_release.name).root:
        raise control_error(
            "ACTIVE_RELEASE_OUTSIDE_DEPLOYMENT_ROOT",
            "current release",
            "活动指针不属于指定部署根",
            "恢复该实例的原活动指针",
            human_locations=(
                active_release.as_posix(),
                deployment_layout.release_layout(active_release.name).root.as_posix(),
            ),
        )
    if active_release is not None:
        # 显式 Profile 只选择查询目标；活动运维的路径来自已发布材料，避免维护容器挂载另一实例的数据。
        selected_profile = DeploymentReleaseLayout(active_release).profile_snapshot
        profile = load_profile(selected_profile, profile_contract(source_root))
        if Path(profile[roles["deployment_root"].name]).resolve() != selected_root:
            raise control_error(
                "INSTANCE_TARGET_MISMATCH", "profile", "冻结 Profile 不属于目标实例", "恢复该 release 原始 Profile"
            )
    elif profile is None:
        raise control_error(
            "ACTIVE_PROFILE_UNAVAILABLE", "profile", "该实例没有活动 Profile", "首装时显式提供 --profile"
        )
    if selected_profile is None:
        raise AssertionError("实例选择缺少 Profile 路径")
    return OperatorContext(
        source_root=source_root,
        profile_path=selected_profile,
        profile=profile,
        deployment_layout=deployment_layout,
        instance_root=Path(profile[roles["instance_root"].name]),
        active_release=active_release,
    )


def entry_document(
    *,
    source_root: Path,
    profile_path: Path | None,
    deployment_root: Path | None,
    name: str | None,
) -> tuple[Mapping[str, object], Mapping[str, object]]:
    """查询已配置名称或显式名称的占用；机器文档与宿主定位信息分离。"""

    from agent_contracts.deployment.configuration import DEPLOYMENT_DEFAULT_COMMAND_NAME, parse_deployment_command_name
    from agent_contracts.deployment.instance import DeploymentInstanceIdentity
    from deploy.instance_entry import host_entry_path, inspect_entry

    layout, _, profile = resolve_operator_selection(
        source_root=source_root,
        profile_path=profile_path,
        deployment_root=deployment_root,
    )
    if profile is None:
        active = active_release_path(layout)
        if active is not None:
            profile = resolve_operator_context(
                source_root=source_root,
                profile_path=None,
                deployment_root=layout.root,
            ).profile
    configured = (profile or {}).get(
        deployment_input_specs_by_role()["command_name"].name, DEPLOYMENT_DEFAULT_COMMAND_NAME
    )
    try:
        command_name = parse_deployment_command_name(name if name is not None else configured)
    except ValueError as exc:
        raise control_error(
            "DEPLOYMENT_COMMAND_NAME_INVALID",
            "--name",
            "命令名不是安全可执行文件名",
            "使用 1–64 位字母、数字、点、下划线或连字符，首位为字母或数字",
        ) from exc
    document = inspect_entry(DeploymentInstanceIdentity(layout.root), command_name)
    document["configured_command_name"] = configured
    return document, {
        "host_entry": str(host_entry_path(command_name)),
        "instance_entry": str(layout.operator_entry(command_name)),
        "deployment_root": str(layout.root),
    }


def require_bound_instance_target(args: argparse.Namespace, *, bound_root: Path) -> None:
    """核对绑定入口与 Profile、plan 及显式根的归属；业务配置由具体操作验证。"""

    if not bound_root.is_absolute():
        raise control_error("INSTANCE_TARGET_MISMATCH", "entry", "安装入口未绑定绝对部署根", "恢复该实例原安装入口")
    expected = bound_root.resolve()
    selected = getattr(args, "deployment_root", None)
    profile_path = getattr(args, "profile", None)
    plan_path = getattr(args, "plan", None)
    roots: list[Path] = []
    if isinstance(selected, Path):
        roots.append(selected.resolve())
    if isinstance(profile_path, Path):
        profile = parse_env_file(profile_path, label="entry profile")
        root_value = profile.get(deployment_input_specs_by_role()["deployment_root"].name)
        if not root_value or not Path(root_value).is_absolute():
            raise control_error(
                "INSTANCE_TARGET_MISMATCH", "profile", "Profile 未声明可确认的绝对部署根", "指定本实例 Profile 或部署根"
            )
        roots.append(Path(root_value).resolve())
    if isinstance(plan_path, Path):
        try:
            roots.append(DeploymentLayout.from_plan_file(Path(os.path.abspath(plan_path))).root)
        except ValueError as exc:
            raise control_error(
                "INSTANCE_TARGET_MISMATCH", "plan", "计划路径不属于规范部署目录", "使用该实例登记的计划"
            ) from exc
    if any(root != expected for root in roots):
        raise control_error(
            "INSTANCE_TARGET_MISMATCH", "entry", "安装入口不允许重新指向其他实例", "使用目标实例自己的命令入口"
        )
    args.deployment_root = expected


def _load_registered_promoted_run(
    context: OperatorContext,
    *,
    plan_id: str,
    release_id: str,
) -> tuple[Mapping[str, Any], Mapping[str, Any]]:
    """读取部署索引指定的 plan 与 promoted journal，并核对同一 release 身份。

    plan 内容摘要、索引身份、plan/run Schema、部署根、release 归属或 promoted 状态不一致时
    抛出 ``DeploymentControlError``。
    """

    plan, loaded_layout, run = _query_audit_run(context, plan_id)
    release = plan.get("release")
    if (
        loaded_layout.root != context.deployment_layout.root
        or not isinstance(release, Mapping)
        or release.get("release_id") != release_id
        or run.get("status") != DeploymentRunStatus.PROMOTED.value
    ):
        raise control_error(
            "DEPLOYMENT_INDEX_IDENTITY_DRIFT",
            "deployment index",
            "索引 release 身份与登记 plan 不一致",
            "停止运维变更并核对部署索引、plan 与 run journal",
        )
    return plan, run


def _safe_public_timestamp(value: object) -> str:
    """将 journal 的合法 RFC3339 时刻规范为固定微秒精度 UTC，使文本排序与时刻一致。

    非法或不可表示的时刻返回空字符串。
    """

    try:
        parsed = normalize_evidence_rfc3339_timestamp(value)
    except ValueError:
        return ""
    return parsed.isoformat(timespec="microseconds").replace("+00:00", "Z")


def _history_entries(context: OperatorContext, *, limit: int) -> list[dict[str, object]]:
    """审计全部登记历史后按更新时间倒序截取，标记活动版本和重资产留存状态。

    只读取登记的 journal；``limit`` 必须介于 1 与 ``MAX_HISTORY_LIMIT``。
    """

    if type(limit) is not int or not 1 <= limit <= MAX_HISTORY_LIMIT:
        raise control_error(
            "HISTORY_LIMIT_INVALID",
            "limit",
            "历史条数必须位于 1 到 200",
            "使用有效的 --limit 参数",
        )
    snapshot = DeploymentIndexSnapshot.read(context.deployment_layout)
    indexed = snapshot.deployments
    active_release_id = context.active_release.name if context.active_release is not None else None
    entries: list[dict[str, object]] = []
    for plan_id, index_entry in indexed.items():
        plan, loaded_layout, run = load_registered_audit_run(
            context.deployment_layout.plan_file(plan_id), index_snapshot=snapshot
        )
        release = plan.get("release")
        if (
            loaded_layout.root != context.deployment_layout.root
            or not isinstance(release, Mapping)
            or release.get("release_id") != index_entry.get("release_id")
        ):
            raise control_error(
                "DEPLOYMENT_INDEX_IDENTITY_DRIFT",
                "deployment history",
                "索引与登记 plan/run 的 release 身份不一致",
                "停止运维变更并核对登记索引",
            )
        release_id = index_entry["release_id"]
        updated_at = _safe_public_timestamp(run.get("updated_at"))
        if not updated_at:
            raise control_error(
                "DEPLOYMENT_RUN_TIMESTAMP_INVALID",
                "deployment history",
                "历史 run 更新时间缺失、无时区或格式非法",
                "保留原文件并修复 journal 生成边界",
            )
        entries.append(
            {
                "plan_id": plan_id,
                "release_id": release_id,
                "status": run["status"],
                "updated_at": updated_at,
                "active": release_id == active_release_id,
            }
        )
    snapshot.require_unchanged()
    entries.sort(key=lambda item: (str(item["updated_at"]), str(item["plan_id"])), reverse=True)
    return entries[:limit]


def history_document(
    context: OperatorContext,
    *,
    limit: int = DEFAULT_HISTORY_LIMIT,
) -> Mapping[str, object]:
    """生成带 Schema、数量和倒序部署条目的历史文档。

    全部登记记录先参与审计，再按 ``limit`` 截取最近结果。
    """

    _require_active_release_unchanged(context)
    entries = _history_entries(context, limit=limit)
    _require_active_release_unchanged(context)
    return {
        "schema": HISTORY_SCHEMA,
        "count": len(entries),
        "deployments": entries,
    }


def tool_management_document(context: OperatorContext, operation: str, *, runner: CommandRunner) -> dict[str, Any]:
    """在活动 backend 的精确容器中查询工具装配；不执行模型工具或启动额外服务。"""
    from deploy.tool_management import runtime_document

    if operation not in {"validate", "status"}:
        raise ValueError("tool_management_operation_invalid")
    _require_active_release_unchanged(context)
    container = _resolve_container(context, "backend", runner)
    if context.active_release is None or container.public_runtime.get("running") is not True:
        raise control_error("TOOL_INSTANCE_UNAVAILABLE", "backend", "选定实例没有可验证的运行进程", "检查实例状态")
    module = authorized_python_module_args(
        context.active_release, "backend", "scripts.operations.runtime.tool_management"
    )
    result = runner.run(
        (
            "docker", "exec", container.container_id, "python", "-B", *module, operation,
            "--runtime-root", str(compose_application_root_path()),
        ),
        check=False,
    )
    _require_active_release_unchanged(context)
    return runtime_document(result.stdout, operation, result.returncode)


def managed_plugins(
    context: OperatorContext, action: PluginControlAction, *, runner: CommandRunner,
    plugin_id: str | None = None, operation_id: str | None = None, configuration_json: str | None = None,
) -> dict[str, object]:
    """在冻结 Profile 指定实例的精确 backend 内管理插件；派发后换代时保留原请求身份。"""
    from agent_contracts.plugins.management import PLUGIN_CONTROL_ACTIONS, PLUGIN_MANAGEMENT_SCHEMA
    from deploy.plugin_management import perform_plugin_action, query_plugin_container

    def request(operation: PluginControlAction, plugin: str | None, identity: str | None,
                revision: str | None) -> dict[str, object]:
        """每次读写都核对同一活动 release 与容器，派发后漂移只返回原身份与诊断。"""
        if operation not in PLUGIN_CONTROL_ACTIONS:
            raise ValueError("plugin_management_action_invalid")
        _require_active_release_unchanged(context)
        container = _resolve_container(context, "backend", runner)
        if context.active_release is None or container.public_runtime.get("running") is not True:
            raise control_error(
                "PLUGIN_INSTANCE_UNAVAILABLE", "backend", "选定实例没有可验证的运行进程", "检查实例状态"
            )
        result = query_plugin_container(context.active_release, container.container_id, operation, runner=runner,
            plugin_id=plugin, operation_id=identity, expected_revision=revision,
            configuration_json=configuration_json if operation in {"configure", "validate-draft", "probe"} else None)
        try:
            _require_active_release_unchanged(context)
        except DeploymentControlError as error:
            return {"schema": PLUGIN_MANAGEMENT_SCHEMA, "action": operation, "operation_id": identity,
                    "exit_code": 2, "error_code": error.diagnostics[0].code}
        return result

    if not context.profile.get("PLUGIN_CONFIGURATION_HOST_FILE"):
        return {"schema": PLUGIN_MANAGEMENT_SCHEMA, "action": action, "operation_id": operation_id,
                "exit_code": 2, "error_code": "plugin_configuration_missing"}
    return perform_plugin_action(request, action, plugin_id=plugin_id, operation_id=operation_id)


def _resolve_container(
    context: OperatorContext,
    role: DeploymentServiceRole,
    runner: CommandRunner,
) -> ResolvedContainer:
    """从活动 release 的精确 Compose 服务解析唯一容器。

    结果保留内部查询所需的完整容器 ID，并单独投影可公开的运行状态。
    """

    if context.active_release is None:
        raise control_error(
            "ACTIVE_RELEASE_UNAVAILABLE",
            role,
            "没有活动 release 可用于运行态查询",
            "先恢复活动指针",
        )
    if context.query is not None and role in context.query.containers:
        return context.query.containers[role]
    query_arguments = {"query": context.query.release(context.active_release)} if context.query is not None else {}
    evidence = registered_service_runtime_evidence(
        context.active_release,
        role,
        runner,
        **query_arguments,
    )
    if role == "backend":
        container_id = evidence.get("container_id")
        public_runtime: dict[str, object] = {
            "present": True,
            "running": evidence.get("running") is True,
            "health": evidence.get("health"),
            "restart_count": evidence.get("restart_count"),
        }
    elif role == "gateway":
        container_id = evidence.get("container_id")
        public_runtime = {
            "present": evidence.get("present") is True,
            "running": evidence.get("running") is True,
            "restart_count": evidence.get("restart_count", 0),
        }
    else:
        raise control_error(
            "DEPLOYMENT_SERVICE_ROLE_INVALID",
            "service role",
            "运行查询职责不在部署服务闭集",
            "使用登记的 backend 或 gateway 职责",
        )
    if not isinstance(container_id, str) or not container_id:
        raise control_error(
            "SERVICE_CONTAINER_UNAVAILABLE",
            role,
            "登记 release 没有唯一可查询容器",
            "核对该 release 的精确 Compose 项目",
        )
    container = ResolvedContainer(role=role, container_id=container_id, public_runtime=public_runtime)
    if context.query is not None:
        context.query.containers[role] = container
    return container


def _logging_status(container: ResolvedContainer, runner: CommandRunner, *,
                    registered_source: ReleaseLogSource | None = None) -> Mapping[str, object]:
    """查询已解析容器的日志驱动，对照中央合同返回期望值、实际值、合规标记和诊断码。"""

    inspected = runner.run(
        (
            "docker",
            "container",
            "inspect",
            container.container_id,
        )
    )
    try:
        document = single_inspect_document(inspected.stdout)
    except (TypeError, ValueError) as exc:
        raise control_error(
            "LOGGING_CONFIG_INVALID",
            container.role,
            "Docker 返回的日志配置不是合法 JSON",
            "不读取内部日志文件；修复 Docker 查询后重试",
        ) from exc
    if registered_source and (
        document.get("Id") != registered_source.container or document.get("Image") != registered_source.image
    ):
        raise ValueError("release_log_container_changed")
    host_config = document.get("HostConfig")
    value = host_config.get("LogConfig") if isinstance(host_config, Mapping) else None
    expected = _expected_logging_projection(container.role)
    actual_driver = value.get("Type") if isinstance(value, dict) else None
    actual_options = value.get("Config") if isinstance(value, dict) else None
    if not isinstance(actual_driver, str) or not isinstance(actual_options, dict):
        raise control_error(
            "LOGGING_CONFIG_INVALID",
            container.role,
            "容器日志配置字段不完整",
            "按部署契约重建该 release 容器",
        )
    expected_options = expected["options"]
    if not isinstance(expected_options, dict):
        raise RuntimeError("中央日志规格未返回 options object")
    projected_options: dict[str, object] = {}
    for key in expected_options:
        if key not in actual_options:
            continue
        raw_option = actual_options[key]
        projected_options[key] = (
            sanitize_diagnostic_value(raw_option)
            if isinstance(raw_option, str | int | float | bool) or raw_option is None
            else raw_option.__class__.__name__
        )
    compliant = actual_driver == expected["driver"] and actual_options == expected_options
    # 非 local 驱动可能把远端 endpoint 或凭据放在日志选项中。公开状态只投影中央
    # 合同登记的安全键，未知键仅计数，绝不返回其名称和值。
    actual = {
        "driver": sanitize_diagnostic_value(actual_driver),
        "options": projected_options,
        "unexpected_option_count": len(set(actual_options) - set(expected_options)),
    }
    code = None
    if actual_driver == "none":
        code = "LOGGING_UNAVAILABLE_DRIVER_NONE"
    elif not compliant:
        code = "LOGGING_POLICY_DRIFT"
    return {
        "expected": expected,
        "actual": actual,
        "compliant": compliant,
        "code": code,
    }


def _expected_logging_projection(role: DeploymentServiceRole) -> Mapping[str, object]:
    """返回指定服务职责在中央部署合同中登记的日志容量。"""

    image = deployment_image_specs_by_role()[role]
    if image.compose_runtime is None:
        raise RuntimeError(f"服务职责缺少 Compose 运行日志合同: {role}")
    return image.compose_runtime.logging.compose_projection()


def _storage_status(context: OperatorContext) -> Mapping[str, object]:
    """从共享持久状态核验活动存储，返回阶段、revision、活动标记及各 PostgreSQL 域的 Schema。

    结果不公开存储代次或实例引用。
    """

    projection = read_storage_generation_state_projection(context.instance_root)
    active = projection.active
    if active is not None:
        environment: Mapping[str, str] = {}
        if context.active_release is not None:
            environment = (
                context.query.release(context.active_release).environment
                if context.query is not None
                else parse_env_file(
                    DeploymentReleaseLayout(context.active_release).resolved_environment, label="active environment"
                )
            )
        derived = deployment_input_specs_by_derived_value_kind()
        try:
            database_binding = load_application_postgres_binding(
                application_postgres_binding_path(context.instance_root))
        except (OSError, ValueError) as error:
            raise control_error(
                "STORAGE_ACTIVE_BINDING_DRIFT", "storage", "活动 PostgreSQL 资源登记无法核验",
                "保持数据不变，核对独立应用数据库绑定和资源清单",
            ) from error
        if (
            environment.get(derived["storage_generation"].name) != active.generation_ref
            or (database_binding.instance_id, database_binding.database_id, database_binding.storage_generation)
            != (active.instance_ref, active.database_id, active.generation_ref)
            or Path(environment.get(derived["application_state"].name, ""))
            != context.instance_root / LOCAL_STATE_PATH
        ):
            raise control_error(
                "STORAGE_ACTIVE_BINDING_DRIFT",
                "storage",
                "活动存储与发布冻结的代次或物理实例绑定不一致",
                "保持数据不变，核对该实例活动 release 和存储控制状态",
            )
    return {
        "phase": projection.phase.value,
        "revision": projection.revision,
        "active": active is not None,
        "schemas": ({domain: dict(evidence) for domain, evidence in active.schemas.items()}
                    if active is not None else None),
    }


def _host_file_metadata_compliant(
    path: Path,
    *,
    owner_uid: int,
    owner_gid: int,
    mode: int,
    maximum_bytes: int,
    allow_empty: bool,
    validated_directories: set[Path],
    parent_owner_uid: int | None = None,
    parent_owner_gid: int | None = None,
    parent_mode: int | None = None,
) -> bool:
    """核验 root 独占父链及宿主材料的类型、链接数、大小、属主和精确权限。

    ``validated_directories`` 只复用同次检查的父链结果；三个直接父目录约束必须同时提供或省略。
    空文件由 ``allow_empty`` 决定是否接受；读取失败、非 POSIX 平台或任一约束不满足均返回假。
    """

    parent_contract = (parent_owner_uid, parent_owner_gid, parent_mode)
    if any(value is None for value in parent_contract) != all(value is None for value in parent_contract):
        return False

    try:
        _validate_root_exclusive_directory_chain(
            path.parent,
            validated_directories,
        )
        metadata = path.lstat()
        parent_metadata = path.parent.lstat()
        canonical = path.resolve(strict=True) == path
    except OSError:
        return False
    compliant = (
        canonical
        and stat.S_ISREG(metadata.st_mode)
        and not stat.S_ISLNK(metadata.st_mode)
        and metadata.st_nlink == 1
        and metadata.st_size <= maximum_bytes
        and (allow_empty or metadata.st_size > 0)
    )
    if os.name != "posix":
        return False
    compliant = compliant and (
        metadata.st_uid == owner_uid and metadata.st_gid == owner_gid and stat.S_IMODE(metadata.st_mode) == mode
    )
    if None not in parent_contract:
        compliant = compliant and (
            parent_metadata.st_uid == parent_owner_uid
            and parent_metadata.st_gid == parent_owner_gid
            and stat.S_IMODE(parent_metadata.st_mode) == parent_mode
        )
    return compliant


def _active_certificate_probe_image(
    context: OperatorContext,
    runner: CommandRunner,
) -> str:
    """返回活动 release 已登记 backend 容器的完整镜像内容 ID，供证书只读探针使用。

    宿主 TLS 检查不依赖索引是否保留 operations 镜像。backend 由精确 Compose 标签及容器 inspect
    确认身份，与 operations 共享 Python、``cryptography`` 运行基础，并由自身入口合同授权证书探针。
    活动 release、容器或内容寻址镜像身份无法证明时抛出 ``DeploymentControlError``。
    """

    if context.active_release is None:
        raise control_error(
            "ACTIVE_RELEASE_UNAVAILABLE",
            "certificate probe image",
            "没有活动 release 可定位证书探针运行镜像",
            "恢复活动指针后重试",
        )
    runtime = registered_service_runtime_evidence(
        context.active_release,
        "backend",
        runner,
    )
    image_id = runtime.get("image_id")
    if (
        not isinstance(image_id, str)
        or not image_id.startswith("sha256:")
        or not is_full_object_id(image_id.removeprefix("sha256:"))
    ):
        raise control_error(
            "ACTIVE_CERTIFICATE_PROBE_IMAGE_INVALID",
            "certificate probe image",
            "活动 backend 没有形成证书只读探针所需的完整镜像身份",
            "保持服务不变并核对活动 backend 容器与镜像",
        )
    return image_id


def _certificate_status(
    context: OperatorContext,
    runner: CommandRunner,
) -> Mapping[str, object]:
    """以无网络一次性 backend 容器和只读 DAC 权限核验 TLS 材料及独立登记的公共 IPv4。

    返回材料权限、证书有效性、密钥匹配及 60/30/7 天续期等级的脱敏状态。
    """

    roles = deployment_input_specs_by_role()
    tls_root = Path(context.profile[roles["edge_tls_root"].name])
    bindings = deployment_tls_bindings_by_role()
    certificate_binding = bindings["certificate"]
    key_binding = bindings["private_key"]
    certificate_path = tls_root / certificate_binding.canonical_file_name
    key_path = tls_root / key_binding.canonical_file_name
    try:
        public_identity = load_edge_public_identity(
            tls_root,
            require_host_contract=True,
        )
    except EdgePublicIdentityError:
        return {
            "valid": False,
            "metadata_compliant": False,
            "public_identity_valid": False,
            "identity_matches": None,
            "days_remaining": None,
            "level": "failed",
        }
    expected_ipv4 = public_identity.public_ipv4s
    validated_directories: set[Path] = set()
    metadata_ok = True
    for path, binding in (
        (certificate_path, certificate_binding),
        (key_path, key_binding),
    ):
        file_metadata_ok = _host_file_metadata_compliant(
            path,
            owner_uid=binding.host_owner_uid,
            owner_gid=binding.host_owner_gid,
            mode=binding.host_mode,
            maximum_bytes=binding.max_bytes,
            allow_empty=False,
            validated_directories=validated_directories,
        )
        metadata_ok = metadata_ok and file_metadata_ok
    try:
        if context.active_release is None:
            raise ValueError("active release is unavailable")
        module_arguments = authorized_python_module_args(
            context.active_release,
            "backend",
            "scripts.operations.runtime.tls_material_status",
        )
        image_id = _active_certificate_probe_image(context, runner)
        command = _restricted_operations_container_args(
            network="none",
            pids_limit=32,
            memory="128m",
            cpus="0.5",
        )
        command.extend(
            (
                "--user",
                "0:0",
                "--entrypoint",
                "python",
                "--cap-add",
                "DAC_READ_SEARCH",
            )
        )
        command.extend(
            (
                "--mount",
                f"type=bind,src={certificate_path},dst=/run/lyraflock-tls/server.crt,readonly",
                "--mount",
                f"type=bind,src={key_path},dst=/run/lyraflock-tls/server.key,readonly",
            )
        )
        command.extend(
            (
                image_id,
                *module_arguments,
                "--certificate-file",
                "/run/lyraflock-tls/server.crt",
                "--private-key-file",
                "/run/lyraflock-tls/server.key",
                *(argument for address in expected_ipv4 for argument in ("--expected-ipv4", address)),
            )
        )
        query = runner if isinstance(runner, _StatusQuery) else None
        container_runner = query.delegate if query is not None else runner
        timeout_seconds = DEPLOYMENT_QUERY_EXTERNAL_COMMAND_TIMEOUT_SECONDS
        if query is not None:
            timeout_seconds = min(timeout_seconds, math.ceil(query.remaining()))
        limiter = getattr(container_runner, "limit_command_timeout", None)
        scope = limiter(query.remaining) if query is not None and callable(limiter) else nullcontext()
        # 创建回执先交给容器所有者；查询预算耗尽后，仍须按本次完整 ID 完成清理。
        with scope:
            completed = run_temporary_container(
                tuple(command),
                runner=container_runner,
                check=False,
                execution_policy=CommandExecutionPolicy(timeout_seconds),
            )
        if query is not None:
            query.remaining()
        document = json.loads(completed.stdout)
        if (
            completed.returncode != 0
            or not isinstance(document, dict)
            or set(document)
            != {
                "schema",
                "effective",
                "key_matches",
                "identity_matches",
                "days_remaining",
            }
            or document.get("schema") != TLS_MATERIAL_STATUS_SCHEMA
            or type(document.get("effective")) is not bool
            or type(document.get("key_matches")) is not bool
            or type(document.get("identity_matches")) is not bool
            or type(document.get("days_remaining")) is not int
        ):
            raise ValueError("certificate status document is invalid")
        effective = document["effective"] is True
        key_matches = document["key_matches"] is True
        identity_matches = document["identity_matches"] is True
        days_remaining = max(0, int(document["days_remaining"]))
    except TemporaryContainerCleanupError:
        raise
    except (
        DeploymentControlError,
        OSError,
        TypeError,
        ValueError,
    ):
        return {
            "valid": None,
            "metadata_compliant": metadata_ok,
            "public_identity_valid": True,
            "identity_matches": None,
            "days_remaining": None,
            "level": "failed",
            "code": "CERTIFICATE_STATUS_UNAVAILABLE",
        }
    if not effective or not key_matches or not identity_matches or not metadata_ok:
        level = "failed"
    elif days_remaining <= _CERTIFICATE_CRITICAL_DAYS:
        level = "critical"
    elif days_remaining <= _CERTIFICATE_WARNING_DAYS:
        level = "warning"
    elif days_remaining <= _CERTIFICATE_NOTICE_DAYS:
        level = "notice"
    else:
        level = "ok"
    return {
        "valid": effective and key_matches and identity_matches and metadata_ok,
        "metadata_compliant": metadata_ok,
        "public_identity_valid": True,
        "identity_matches": identity_matches,
        "days_remaining": days_remaining,
        "level": level,
    }


def _append_status_issue(
    issues: list[dict[str, str]],
    *,
    code: str,
    component: str,
) -> None:
    """按组件和稳定原因码向状态问题清单追加去重项，不写入现场值。"""

    issue = {"code": code, "component": component}
    if issue not in issues:
        issues.append(issue)


def _append_status_evaluation(
    issues: list[dict[str, str]],
    evaluation: _CheckEvaluation,
    *,
    component: str,
) -> None:
    """组件尚无更具体失败时，追加与 doctor 共用的严重度和原因码判定。"""

    if evaluation.severity == "ok" or any(issue.get("component") == component for issue in issues):
        return
    _append_status_issue(issues, code=evaluation.code, component=component)


def _failure_code(value: object, default: str) -> str:
    """读取符合稳定原因码格式的组件 ``code``；缺失或格式非法时使用调用方默认值。"""

    code = value.get("code") if isinstance(value, Mapping) else None
    return code if isinstance(code, str) and _STATUS_CODE_PATTERN.fullmatch(code) is not None else default


def _compliance_evaluation(
    value: object,
    *,
    ok_code: str,
    failure_code: str,
    failure_severity: DoctorSeverity = "failed",
) -> _CheckEvaluation:
    """仅将 ``compliant=True`` 判为正常；其余按指定失败级别和组件原因码判定。

    组件没有合法原因码时使用 ``failure_code``。
    """

    if isinstance(value, Mapping) and value.get("compliant") is True:
        return _CheckEvaluation("ok", ok_code)
    return _CheckEvaluation(failure_severity, _failure_code(value, failure_code))


def _builder_evaluation(value: object) -> _CheckEvaluation:
    """预制包明确不适用构建器检查；源码部署继续核验已登记的专用构建器。"""

    if isinstance(value, Mapping) and value.get("status") == "not_applicable":
        return _CheckEvaluation("ok", "PROJECT_BUILDER_NOT_APPLICABLE")
    return _compliance_evaluation(
        value, ok_code="PROJECT_BUILDER_OK", failure_code="PROJECT_BUILDER_DRIFT", failure_severity="warning",
    )


def _registration_evaluation(value: object) -> _CheckEvaluation:
    """活动 release 的索引、plan 与 run 登记闭合且 run 已 promoted 时判为正常，否则失败。"""

    healthy = (
        isinstance(value, Mapping)
        and value.get("compliant") is True
        and value.get("run_status") == DeploymentRunStatus.PROMOTED.value
    )
    return _CheckEvaluation(
        "ok" if healthy else "failed",
        "ACTIVE_REGISTRATION_OK" if healthy else _failure_code(value, "ACTIVE_REGISTRATION_INVALID"),
    )


def _service_evaluation(role: DeploymentServiceRole, value: Mapping[str, object]) -> _CheckEvaluation:
    """登记容器必须运行，backend 还须健康；不满足时返回失败及组件原因码。"""

    healthy = value.get("running") is True and (role != "backend" or value.get("health") == "healthy")
    return _CheckEvaluation(
        "ok" if healthy else "failed",
        "SERVICE_HEALTHY" if healthy else _failure_code(value, "SERVICE_UNHEALTHY"),
    )


def _restart_evaluation(value: object) -> _CheckEvaluation:
    """将容器零次重启判为正常、正数判为警告；bool、负数和缺失计数均判为失败。"""

    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        return _CheckEvaluation("failed", "RESTART_COUNT_INVALID")
    if value > 0:
        return _CheckEvaluation("warning", "SERVICE_RESTART_DETECTED")
    return _CheckEvaluation("ok", "SERVICE_RESTART_COUNT_OK")


def _logging_evaluation(value: object) -> _CheckEvaluation:
    """日志策略一致时判为正常，已确认的 ``none`` 驱动为警告，其他漂移为失败。"""

    if isinstance(value, Mapping) and value.get("compliant") is True:
        return _CheckEvaluation("ok", "LOGGING_POLICY_OK")
    code = _failure_code(value, "LOGGING_POLICY_DRIFT")
    return _CheckEvaluation(
        "warning" if code == "LOGGING_UNAVAILABLE_DRIVER_NONE" else "failed",
        code,
    )


def _storage_evaluation(value: object) -> _CheckEvaluation:
    """仅在应用存储阶段为 active 且活动绑定已确认时判为正常，否则失败。"""

    active = isinstance(value, Mapping) and value.get("active") is True and value.get("phase") == "active"
    return _CheckEvaluation(
        "ok" if active else "failed",
        "STORAGE_ACTIVE" if active else _failure_code(value, "STORAGE_UNHEALTHY"),
    )


def _disk_evaluation(value: object) -> _CheckEvaluation:
    """判定部署卷与实例卷中的较高使用率：达到 85% 为警告，达到 95% 或证据非法为失败。"""

    raw = value.get("used_percent") if isinstance(value, Mapping) else None
    if not isinstance(raw, int | float) or isinstance(raw, bool) or not 0 <= raw <= 100:
        return _CheckEvaluation("failed", _failure_code(value, "DISK_STATUS_UNAVAILABLE"))
    if raw >= _DISK_FAILURE_USED_PERCENT:
        return _CheckEvaluation("failed", "DISK_WATERMARK_REACHED")
    if raw >= _DISK_WARNING_USED_PERCENT:
        return _CheckEvaluation("warning", "DISK_WATERMARK_REACHED")
    return _CheckEvaluation("ok", "DISK_OK")


def _certificate_evaluation(value: object) -> _CheckEvaluation:
    """证书公共身份、密钥匹配或有效性不合格时判为失败；有效材料按续期等级判为正常或警告。"""

    if isinstance(value, Mapping) and value.get("public_identity_valid") is False:
        return _CheckEvaluation("failed", "EDGE_PUBLIC_IDENTITY_INVALID")
    if isinstance(value, Mapping) and value.get("identity_matches") is False:
        return _CheckEvaluation("failed", "CERTIFICATE_IDENTITY_MISMATCH")
    if not isinstance(value, Mapping) or value.get("valid") is not True:
        return _CheckEvaluation("failed", _failure_code(value, "CERTIFICATE_ATTENTION_REQUIRED"))
    current = value.get("level") == "ok"
    return _CheckEvaluation(
        "ok" if current else "warning",
        "CERTIFICATE_OK" if current else "CERTIFICATE_ATTENTION_REQUIRED",
    )


def _backup_evaluation(value: object) -> _CheckEvaluation:
    """区分明确关闭的备份配置与启用后的 catalog 数量、异常计数。"""

    if isinstance(value, Mapping) and value.get("code") == "POSTGRES_BACKUP_DISABLED":
        return _CheckEvaluation("ok", "POSTGRES_BACKUP_DISABLED")

    count = value.get("set_count") if isinstance(value, Mapping) else None
    anomalies = value.get("anomaly_count") if isinstance(value, Mapping) else None
    healthy = (
        type(count) is int and 0 < count <= POSTGRES_BACKUP_RETAIN_COUNT and type(anomalies) is int and anomalies == 0
    )
    return _CheckEvaluation(
        "ok" if healthy else "warning",
        "BACKUP_CATALOG_OK" if healthy else _failure_code(value, "BACKUP_CATALOG_ATTENTION_REQUIRED"),
    )


def _disk_status(context: OperatorContext) -> Mapping[str, object]:
    """返回部署根与实例根所属卷中的较高使用率，以及该卷的可用字节数。

    尚未创建的路径使用最近已有祖先；权限、目录类型及其他读取错误保留。
    """

    usages = []
    for root in (context.deployment_layout.root, context.instance_root):
        while True:
            try:
                usages.append(shutil.disk_usage(root))
                break
            except FileNotFoundError:
                if root.parent == root:
                    raise
                root = root.parent
    selected = max(usages, key=lambda item: item.used / item.total if item.total else 1.0)
    used_percent = round(selected.used * 100 / selected.total, 1) if selected.total else 100.0
    return {"used_percent": used_percent, "free_bytes": selected.free}


def _service_statuses(
    context: OperatorContext,
    runner: CommandRunner,
) -> tuple[dict[str, object], list[dict[str, str]]]:
    """聚合 backend/gateway 的运行和日志策略状态，返回职责映射及对应的脱敏问题清单。"""

    services: dict[str, object] = {}
    issues: list[dict[str, str]] = []
    for role in DEPLOYMENT_SERVICE_ROLES:
        try:
            container = _resolve_container(context, role, runner)
        except DeploymentControlError as exc:
            diagnostic = exc.diagnostics[0]
            services[role] = {"present": None, "running": None, "code": diagnostic.code}
            issues.append({"code": diagnostic.code, "component": role})
            continue
        try:
            logging_status = _logging_status(container, runner)
        except DeploymentControlError as exc:
            diagnostic = exc.diagnostics[0]
            logging_status = {
                "expected": _expected_logging_projection(role),
                "actual": None,
                "compliant": None,
                "code": diagnostic.code,
            }
        runtime = dict(container.public_runtime)
        services[role] = {**runtime, "logging": logging_status}
        for evaluation in (
            _service_evaluation(role, runtime),
            _restart_evaluation(runtime.get("restart_count")),
            _logging_evaluation(logging_status),
        ):
            if evaluation.severity != "ok":
                _append_status_issue(issues, code=evaluation.code, component=role)
    return services, issues


def _registration_status(context: OperatorContext) -> Mapping[str, object]:
    """核验活动 release 在索引、plan 与 promoted run 中只有一个有效登记。

    返回活动 plan、run 状态及核验结果；无活动 release 或证据不完整时返回稳定失败码，
    不公开内部路径或原始登记内容。
    """

    if context.active_release is None:
        return {
            "compliant": False,
            "active_plan_id": None,
            "run_status": None,
            "code": "ACTIVE_RELEASE_UNAVAILABLE",
        }
    active_release_id = context.active_release.name
    try:
        indexed = _query_index(context)
        matches = [plan_id for plan_id, entry in indexed.items() if entry.get("release_id") == active_release_id]
        if len(matches) != 1:
            raise ValueError("active release registration is not unique")
        plan_id = matches[0]
        _plan, run = _load_registered_promoted_run(
            context,
            plan_id=plan_id,
            release_id=active_release_id,
        )
        run_status = run.get("status")
        if "knowledge_query_binding_digest" in _plan.get("inputs", {}):
            verify_published_knowledge_application_v2(
                context.active_release,
                deployment_root=context.deployment_layout.root,
                application_root=context.instance_root,
                backend_id=run["new_backend"]["container_id"],
                gateway_id=run["new_gateway"]["container_id"],
            )
    except (
        DeploymentControlError,
        KeyError,
        OSError,
        TypeError,
        ValueError,
    ):
        return {
            "compliant": False,
            "active_plan_id": None,
            "run_status": None,
            "code": "ACTIVE_REGISTRATION_INVALID",
        }
    return {
        "compliant": True,
        "active_plan_id": plan_id,
        "run_status": run_status,
        "code": None,
    }


def _deployment_governance_status(
    context: OperatorContext,
    registration: Mapping[str, object],
) -> Mapping[str, object]:
    """核对当前实例的安装计划、自检状态和操作告警。"""

    plan_id = registration.get("active_plan_id")
    if context.active_release is None or not isinstance(plan_id, str):
        return {
            "deployment_kind": None,
            "deployment_status": "not_deployed" if context.active_release is None else "unknown",
            "deployment_self_verified": False,
            "operational_warning_codes": [],
        }
    try:
        plan, loaded_layout, run = _query_audit_run(context, plan_id)
        release = plan.get("release")
        if (
            loaded_layout.root != context.deployment_layout.root
            or not isinstance(release, Mapping)
            or release.get("release_id") != context.active_release.name
            or plan.get("deployment_kind") != "install"
        ):
            raise ValueError("active deployment identity drift")
        warning_codes = sorted(warning.value for warning in validate_persisted_operational_warning_fields(run))
    except (DeploymentControlError, OSError, TypeError, ValueError):
        return {
            "deployment_kind": None,
            "deployment_status": "unknown",
            "deployment_self_verified": False,
            "operational_warning_codes": [OperationalWarningCode.ACTIVE_DEPLOYMENT_GOVERNANCE_UNAVAILABLE.value],
        }
    self_check = run.get("deployment_self_check")
    deployment_self_verified = (
        isinstance(self_check, Mapping)
        and self_check.get("schema") == "lyraflockDeploymentSelfCheckBinding/v1"
        and self_check.get("status") == "passed"
    )
    return {
        "deployment_kind": "install",
        "deployment_status": str(run.get("status", "unknown")),
        "deployment_self_verified": deployment_self_verified,
        "operational_warning_codes": sorted(set(warning_codes)),
    }


def _builder_status(
    context: OperatorContext,
    runner: CommandRunner,
) -> Mapping[str, object]:
    """核验活动 plan 的 Buildx/BuildKit、registry、嵌套 MTU 和容量策略。

    返回专用 builder 的合规项；非受管默认缓存只形成告警，不触发清理。
    """

    base: dict[str, object] = {}
    if context.active_release is None:
        return {
            **base,
            "available": False,
            "compliant": False,
            "code": "ACTIVE_RELEASE_UNAVAILABLE",
        }
    indexed = _query_index(context)
    matches = [plan_id for plan_id, entry in indexed.items() if entry.get("release_id") == context.active_release.name]
    if len(matches) != 1:
        return {
            **base,
            "available": False,
            "compliant": False,
            "code": "BUILDER_PLAN_UNAVAILABLE",
        }
    try:
        plan, _run = _load_registered_promoted_run(
            context,
            plan_id=matches[0],
            release_id=context.active_release.name,
        )
        if plan_package_input(plan) is not None:
            return {"status": "not_applicable", "input_kind": "prebuilt_package"}
        builder = plan_builder(plan)
        default_cache = runner.run(("docker", "buildx", "du", "--builder", "default"), check=False)
        base = {
            "unmanaged_default_cache_query_ok": default_cache.returncode == 0,
            "unmanaged_default_cache_warning": default_cache.returncode == 0 and re.search(
                r"(?m)^Total:\s+(?!0(?:\.0+)?\s*[kKmMgGtT]?[bB]?$)\S+", default_cache.stdout,
            ) is not None,
        }
        expected_version = str(builder["buildx_version"])
        version_ok = buildx_version_matches(
            runner,
            expected_version=expected_version,
        )
        registry_config = resolve_engine_buildkit_registry_config(runner)
        identity = resolve_project_builder_identity(
            runner,
            builder_name=str(builder["name"]),
            buildkit_image=str(builder["buildkit_image"]),
        )
        registry_config_ok = project_builder_registry_config_matches(
            runner,
            container_id=identity.container_id,
            expected=registry_config,
        )
        if registry_config_ok:
            verify_project_builder_nested_mtu(
                runner,
                container_id=identity.container_id,
            )
        cache = runner.run(
            ("docker", "buildx", "du", "--builder", str(builder["name"])),
            check=False,
        )
        cache_query_ok = cache.returncode == 0
        builder_ok = version_ok and registry_config_ok and cache_query_ok
        code = (
            None
            if builder_ok
            else (
                "PROJECT_BUILDER_CACHE_UNAVAILABLE"
                if version_ok and registry_config_ok and not cache_query_ok
                else "PROJECT_BUILDER_DRIFT"
            )
        )
        return {
            **base,
            "available": True,
            "compliant": builder_ok,
            "buildx_version_compliant": version_ok,
            "driver": "docker-container",
            "buildkit_identity_compliant": identity.worker_id_count > 0,
            "registry_mirror_count": registry_config.mirror_count,
            "registry_config_compliant": registry_config_ok,
            "public_ports_detected": False,
            "cache_query_ok": cache_query_ok,
            "max_used_space": builder["cache"]["max_used_space"],
            "reserved_space": builder["cache"]["reserved_space"],
            "code": code,
        }
    except (
        BuildkitRegistryConfigError,
        BuildxIdentityError,
        DeploymentControlError,
        KeyError,
        OSError,
        TypeError,
    ):
        return {
            **base,
            "available": False,
            "compliant": False,
            "code": "PROJECT_BUILDER_DRIFT",
        }


def _shared_network_status(
    context: OperatorContext,
    runner: CommandRunner,
) -> Mapping[str, object]:
    """按活动 backend/gateway 的精确登记核验共享网络，返回存在性、合规性、端点数和诊断码。

    不按名称前缀扫描网络。
    """

    if context.active_release is None:
        return {"present": False, "compliant": False, "code": "ACTIVE_RELEASE_UNAVAILABLE"}
    try:
        query_arguments = {"query": context.query.release(context.active_release)} if context.query is not None else {}
        backend = registered_service_runtime_evidence(
            context.active_release,
            "backend",
            runner,
            **query_arguments,
        )
        gateway = registered_service_runtime_evidence(
            context.active_release,
            "gateway",
            runner,
            **query_arguments,
        )
        capture_install_network_evidence(
            release_root=context.active_release,
            backend=backend,
            gateway=gateway,
            runner=runner,
        )
        return {
            "present": True,
            "compliant": True,
            "running_endpoint_count": 1 + int(gateway.get("running") is True),
            "code": None,
        }
    except DeploymentControlError as exc:
        return {
            "present": False,
            "compliant": False,
            "code": exc.diagnostics[0].code,
        }


def _release_runtime_materials_present(release_root: Path) -> bool:
    """确认登记 release 根未重定向，且四类生成运行材料均为单链接普通文件；否则返回假。"""

    try:
        root_stat = release_root.lstat()
        if (
            not stat.S_ISDIR(root_stat.st_mode)
            or stat.S_ISLNK(root_stat.st_mode)
            or release_root.resolve(strict=True) != release_root
        ):
            return False
        for path in DeploymentReleaseLayout(release_root).generated_files:
            value = path.lstat()
            if not stat.S_ISREG(value.st_mode) or stat.S_ISLNK(value.st_mode) or value.st_nlink != 1:
                return False
    except OSError:
        return False
    return True


def _registered_release_assets_complete(
    context: OperatorContext,
    *,
    plan_id: str,
    release_id: str,
    runner: CommandRunner,
) -> tuple[bool, str]:
    """核验保留版本的 plan/run、运行材料、三类镜像和两个容器身份。

        当前安装材料均可复核时返回真及完成码，任一证据缺失返回假及具体原因码。
    """

    try:
        _plan, run = _load_registered_promoted_run(
            context,
            plan_id=plan_id,
            release_id=release_id,
        )
        image_ids = run.get("image_ids")
        if (
            not isinstance(image_ids, dict)
            or set(image_ids) != set(deployment_image_specs_by_role())
        ):
            return False, "INSTALLATION_EVIDENCE_INCOMPLETE"
        release_root = context.deployment_layout.release_layout(release_id).root
        if not _release_runtime_materials_present(release_root):
            return False, "INSTALLATION_RUNTIME_MATERIALS_MISSING"
        for _role, image_id in image_ids.items():
            if not isinstance(image_id, str) or not image_id:
                return False, "INSTALLATION_IMAGE_IDENTITY_INVALID"
            inspected = runner.run(
                ("docker", "image", "inspect", image_id),
                check=False,
            )
            if inspected.returncode != 0:
                return False, "INSTALLATION_IMAGE_MISSING"
            document = single_inspect_document(inspected.stdout)
            if document.get("Id") != image_id:
                return False, "INSTALLATION_IMAGE_IDENTITY_INVALID"
        query_arguments = {"query": context.query.release(release_root)} if context.query is not None else {}
        backend = registered_service_runtime_evidence(
            release_root,
            "backend",
            runner,
            **query_arguments,
        )
        gateway = registered_service_runtime_evidence(
            release_root,
            "gateway",
            runner,
            **query_arguments,
        )
        if (
            backend.get("image_id") != image_ids.get("backend")
            or gateway.get("present") is not True
            or gateway.get("image_id") != image_ids.get("gateway")
        ):
            return False, "INSTALLATION_CONTAINER_IDENTITY_INVALID"
    except (
        DeploymentControlError,
        KeyError,
        OSError,
        TypeError,
        ValueError,
    ):
        return False, "INSTALLATION_ASSET_QUERY_FAILED"
    return True, "INSTALLATION_ASSETS_COMPLETE"


def _installation_assets_status(
    context: OperatorContext,
    registration: Mapping[str, object],
    *,
    runner: CommandRunner,
) -> Mapping[str, object]:
    """核对当前实例唯一登记的运行材料、镜像与实际容器。"""

    active = context.active_release
    plan_id = registration.get("active_plan_id")
    if active is None:
        return {"compliant": False, "code": "ACTIVE_RELEASE_UNAVAILABLE"}
    if not isinstance(plan_id, str):
        return {"compliant": False, "code": "INSTALLATION_REGISTRATION_INVALID"}
    ok, code = _registered_release_assets_complete(
        context, plan_id=plan_id, release_id=active.name, runner=runner,
    )
    return {"compliant": ok, "release_id": active.name, "code": code}


def _installation_assets_evaluation(value: object) -> _CheckEvaluation:
    """登记、容器、镜像或入口缺失时不认可安装材料完整。"""

    if not isinstance(value, Mapping) or value.get("compliant") is not True:
        return _CheckEvaluation("failed", _failure_code(value, "INSTALLATION_ASSETS_INCOMPLETE"))
    return _CheckEvaluation("ok", "INSTALLATION_ASSETS_COMPLETE")


def _backup_catalog_status(
    context: OperatorContext,
    runner: CommandRunner,
    issues: list[dict[str, str]],
) -> Mapping[str, object]:
    """通过受管 PostgreSQL 备份入口投影目录状态。

    明确关闭时不读取目录，组数与异常计数未知；其他失败保留原因码，不扫描宿主目录兜底。
    """

    try:
        catalog = run_backup_catalog_command(
            context,
            runner=runner,
            command="list",
        )
    except DeploymentControlError as exc:
        code = exc.diagnostics[0].code
        disabled = code == "POSTGRES_BACKUP_DISABLED"
        if not disabled:
            issues.append({"code": code, "component": "backup"})
        return {
            "available": False,
            "set_count": None,
            "retain_target": POSTGRES_BACKUP_RETAIN_COUNT,
            "anomaly_count": None,
            "code": code,
        }
    total_count = catalog.get("total_count")
    anomaly_count = catalog.get("anomaly_count")
    if type(total_count) is not int or total_count < 0 or type(anomaly_count) is not int or anomaly_count < 0:
        raise AssertionError("闭合 backup catalog 结果缺少有效计数")
    if anomaly_count:
        issues.append({"code": "BACKUP_CATALOG_INCOMPLETE", "component": "backup"})
    return {
        "available": True,
        "set_count": total_count,
        "retain_target": POSTGRES_BACKUP_RETAIN_COUNT,
        "anomaly_count": anomaly_count,
        "code": "BACKUP_CATALOG_INCOMPLETE" if anomaly_count else None,
    }


def _acl_status(
    context: OperatorContext,
    runner: CommandRunner,
) -> Mapping[str, object]:
    """通过活动 release 自身的 edge runtime 执行只读 ``acl-check``，返回合规标记和稳定结果码。"""

    if context.active_release is None:
        return {"compliant": False, "code": "ACTIVE_RELEASE_UNAVAILABLE"}
    policy = (
        context.query.policy(context.active_release)
        if context.query is not None
        else load_release_runtime_policy(context.active_release)
    )
    runtime_source = context.active_release / policy.policy.systemd.runtime_source
    completed = runner.run(
        (
            sys.executable,
            str(runtime_source),
            "--policy",
            str(release_input_path(context.active_release, "runtime_policy_digest")),
            "--release-root",
            str(context.active_release),
            "acl-check",
        ),
        cwd=context.active_release,
        env=isolated_host_python_environment(),
        check=False,
    )
    return {
        "compliant": completed.returncode == 0,
        "code": "ACL_OK" if completed.returncode == 0 else "ACL_DRIFT",
    }


def _quick_services(context: OperatorContext, runner: CommandRunner) -> Mapping[str, object]:
    """按登记服务职责读取容器运行状态及 backend 健康，不执行日志或临时容器探针。"""

    services: dict[str, object] = {}
    for role in DEPLOYMENT_SERVICE_ROLES:
        try:
            services[role] = dict(_resolve_container(context, role, runner).public_runtime)
        except DeploymentControlError as exc:
            code = exc.diagnostics[0].code
            if code == "REGISTERED_SERVICE_CONTAINER_UNAVAILABLE":
                services[role] = {"present": False, "running": False, "code": code}
                continue
            services[role] = {
                "running": None,
                "health": "unknown",
                "collection_status": "not_collected",
                "code": code,
            }
    return services


def _systemd_status(context: OperatorContext, runner: CommandRunner) -> Mapping[str, object]:
    """完整与快速状态共用实例策略及 unit 判定，首装前也只查询自身投影。"""

    if context.query is None:
        raise RuntimeError("systemd 采集缺少请求快照")
    if context.active_release is not None:
        policy = context.query.policy(context.active_release)
    else:
        _, policy, _ = project_instance(
            context.profile,
            load_release_runtime_policy(context.source_root),
            load_json_file(
                release_input_path(context.source_root, "runtime_topology_digest"), label="runtime topology"
            ),
        )
    units = unit_states(policy, runner)
    return {
        "expected": "active",
        "units": units,
        "compliant": bool(units) and all(value == "active" for value in units.values()),
    }


def _collect_quick_status(context: OperatorContext, query: _StatusQuery) -> dict[str, object]:
    """明确投影快速检查范围；未执行的完整诊断不参与健康结论。"""

    checks: dict[str, object] = {}
    issues: list[dict[str, str]] = []
    for component, action in (
        ("registration", lambda: _registration_status(context)),
        ("services", lambda: _quick_services(context, query)),
        ("systemd", lambda: _systemd_status(context, query)),
        ("storage", lambda: _storage_status(context)),
    ):
        try:
            checks[component] = query.collect(component, action)
        except (DeploymentControlError, OSError, KeyError, TypeError, ValueError) as exc:
            code = (
                exc.diagnostics[0].code if isinstance(exc, DeploymentControlError) else "STATUS_COMPONENT_UNAVAILABLE"
            )
            checks[component] = {"collection_status": "not_collected", "code": code}
            issues.append({"component": component, "code": code})
    collection_complete = not issues
    registration = checks.get("registration")
    if isinstance(registration, Mapping) and registration.get("collection_status") != "not_collected":
        _append_status_evaluation(issues, _registration_evaluation(registration), component="registration")
    services = checks.get("services")
    if isinstance(services, Mapping):
        for role in DEPLOYMENT_SERVICE_ROLES:
            value = services.get(role)
            if isinstance(value, Mapping):
                if value.get("collection_status") == "not_collected":
                    collection_complete = False
                _append_status_evaluation(issues, _service_evaluation(role, value), component=role)
    systemd = checks.get("systemd")
    if isinstance(systemd, Mapping) and systemd.get("collection_status") != "not_collected":
        _append_status_evaluation(
            issues,
            _compliance_evaluation(
                systemd,
                ok_code="SYSTEMD_OK",
                failure_code="SYSTEMD_UNHEALTHY",
            ),
            component="systemd",
        )
    storage = checks.get("storage")
    if isinstance(storage, Mapping) and storage.get("collection_status") != "not_collected":
        _append_status_evaluation(issues, _storage_evaluation(storage), component="storage")
    return {
        "schema": QUICK_STATUS_SCHEMA,
        "scope": "quick",
        "budget_seconds": 5,
        "collection_status": "complete" if collection_complete else "partial",
        "active_release": {"release_id": context.active_release.name} if context.active_release is not None else None,
        "checks": checks,
        "not_collected": ["acl", "backup", "builder", "certificate", "disk", "installation_assets", "shared_network"],
        "issues": issues,
    }


def status_document(context: OperatorContext, *, runner: CommandRunner, quick: bool = False) -> Mapping[str, object]:
    """在请求内复用快照采集状态；quick 选择快速范围，默认返回完整 v3 文档。

    快速和完整采集分别使用五秒、六十秒总预算，在组件边界检查截止时间，外部命令消费剩余预算。
    本地同步读取不被抢占，预算不构成整个 CLI 进程的强制终止时限；未完成检查明确标记为未采集。
    """

    _require_active_release_unchanged(context)
    query = _StatusQuery(runner, time.monotonic() + (5 if quick else 60))
    selected = replace(context, query=query)
    document = (
        _collect_quick_status(selected, query) if quick else dict(_collect_status_document(selected, runner=query))
    )
    if query.index is not None:
        query.index.require_unchanged()
    _require_active_release_unchanged(context)
    if not quick:
        issues = document["issues"]
        for component in sorted(query.uncollected):
            unknown = {"collection_status": "not_collected", "code": "STATUS_BUDGET_EXHAUSTED"}
            issue_components: tuple[str, ...] = (component,)
            if component == "services":
                document[component] = {role: {**unknown, "running": None} for role in DEPLOYMENT_SERVICE_ROLES}
                issue_components = (*DEPLOYMENT_SERVICE_ROLES, component)
            elif component in document:
                document[component] = unknown
            if isinstance(issues, list):
                issues[:] = [issue for issue in issues if issue.get("component") not in issue_components]
                for target in DEPLOYMENT_SERVICE_ROLES if component == "services" else (component,):
                    _append_status_issue(issues, code="STATUS_BUDGET_EXHAUSTED", component=target)
    return document


def _require_active_release_unchanged(context: OperatorContext) -> None:
    """指针与登记索引独立变更；拒绝把已有 release 的完整或快速结果作为当前状态。"""

    if active_release_path(context.deployment_layout) != context.active_release:
        raise control_error(
            "ACTIVE_RELEASE_CHANGED_DURING_QUERY",
            "current release",
            "活动 release 在查询期间发生变化",
            "保持服务不变并重新查询；本次结果不混用切换前后的状态",
        )


def _collect_status_document(
    context: OperatorContext,
    *,
    runner: CommandRunner,
) -> Mapping[str, object]:
    """采集登记容器、systemd、存储、网络、证书及 builder，生成含期望/实际差异的完整状态文档。"""

    query = context.query
    if query is None:
        raise RuntimeError("状态采集缺少请求快照")
    try:
        services, issues = query.collect("services", _service_statuses, context, runner)
    except DeploymentControlError as exc:
        services = {role: {"running": None, "code": exc.diagnostics[0].code} for role in DEPLOYMENT_SERVICE_ROLES}
        issues = [{"code": exc.diagnostics[0].code, "component": role} for role in DEPLOYMENT_SERVICE_ROLES]
    try:
        registration = query.collect("registration", _registration_status, context)
    except DeploymentControlError as exc:
        registration = {"compliant": None, "code": exc.diagnostics[0].code}
    _append_status_evaluation(
        issues,
        _registration_evaluation(registration),
        component="registration",
    )
    try:
        systemd = query.collect("systemd", _systemd_status, context, runner)
    except (DeploymentControlError, OSError, TypeError, ValueError) as exc:
        code = exc.diagnostics[0].code if isinstance(exc, DeploymentControlError) else "SYSTEMD_STATUS_UNAVAILABLE"
        systemd = {"expected": "active", "units": {}, "compliant": None, "code": code}
        issues.append({"code": code, "component": "systemd"})
    try:
        storage = query.collect("storage", _storage_status, context)
    except (DeploymentControlError, OSError, TypeError, ValueError) as exc:
        code = exc.diagnostics[0].code if isinstance(exc, DeploymentControlError) else "STORAGE_STATUS_INVALID"
        storage = {"phase": "unknown", "revision": None, "active": None, "schemas": None, "code": code}
        issues.append({"code": code, "component": "storage"})
    try:
        backup = query.collect("backup", _backup_catalog_status, context, runner, issues)
    except DeploymentControlError as exc:
        backup = {"available": None, "code": exc.diagnostics[0].code}
    try:
        certificate = query.collect("certificate", _certificate_status, context, runner)
    except TemporaryContainerCleanupError:
        raise
    except (DeploymentControlError, KeyError, OSError, TypeError, ValueError):
        certificate = {
            "valid": None,
            "metadata_compliant": None,
            "public_identity_valid": None,
            "identity_matches": None,
            "days_remaining": None,
            "level": "failed",
            "code": "CERTIFICATE_STATUS_UNAVAILABLE",
        }
        issues.append({"code": "CERTIFICATE_STATUS_UNAVAILABLE", "component": "certificate"})
    try:
        builder = query.collect("builder", _builder_status, context, runner)
    except (DeploymentControlError, KeyError, OSError, TypeError, ValueError):
        builder = {
            "available": False,
            "compliant": None,
            "unmanaged_default_cache_query_ok": None,
            "unmanaged_default_cache_warning": False,
            "code": "BUILDER_STATUS_UNAVAILABLE",
        }
    _append_status_evaluation(
        issues,
        _builder_evaluation(builder),
        component="builder",
    )
    if isinstance(builder, dict) and builder.get("unmanaged_default_cache_query_ok") is False:
        issues.append(
            {
                "code": "UNMANAGED_DEFAULT_BUILDER_CACHE_QUERY_FAILED",
                "component": "builder",
            }
        )
    try:
        shared_network = query.collect("shared_network", _shared_network_status, context, runner)
    except (DeploymentControlError, OSError, TypeError, ValueError):
        shared_network = {
            "present": None,
            "compliant": None,
            "code": "SHARED_NETWORK_STATUS_UNAVAILABLE",
        }
        issues.append(
            {
                "code": "SHARED_NETWORK_STATUS_UNAVAILABLE",
                "component": "shared_network",
            }
        )
    try:
        installation_assets = query.collect(
            "installation_assets", _installation_assets_status, context, registration, runner=runner,
        )
    except (
        DeploymentControlError,
        KeyError,
        OSError,
        TypeError,
        ValueError,
    ):
        installation_assets = {
            "compliant": None,
            "code": "INSTALLATION_ASSET_STATUS_UNAVAILABLE",
        }
        issues.append(
            {
                "code": "INSTALLATION_ASSET_STATUS_UNAVAILABLE",
                "component": "installation_assets",
            }
        )
    try:
        governance = query.collect(
            "governance", _deployment_governance_status, context, registration
        )
    except DeploymentControlError:
        governance = {
            "deployment_kind": None,
            "deployment_status": "unknown",
            "deployment_self_verified": False,
            "operational_warning_codes": [],
        }
    try:
        acl = query.collect("acl", _acl_status, context, runner)
    except DeploymentControlError as exc:
        acl = {"compliant": None, "code": exc.diagnostics[0].code}
        issues.append({"code": exc.diagnostics[0].code, "component": "acl"})
    try:
        disk = query.collect("disk", _disk_status, context)
    except (DeploymentControlError, OSError):
        disk = {"available": False, "used_percent": None, "free_bytes": None}
        issues.append({"code": "DISK_STATUS_UNAVAILABLE", "component": "disk"})
    component_evaluations = (
        (
            "systemd",
            _compliance_evaluation(
                systemd,
                ok_code="SYSTEMD_OK",
                failure_code="SYSTEMD_UNHEALTHY",
            ),
        ),
        ("storage", _storage_evaluation(storage)),
        ("certificate", _certificate_evaluation(certificate)),
        (
            "shared_network",
            _compliance_evaluation(
                shared_network,
                ok_code="SHARED_NETWORK_OK",
                failure_code="SHARED_NETWORK_INVALID",
            ),
        ),
        (
            "installation_assets",
            _installation_assets_evaluation(installation_assets),
        ),
        (
            "acl",
            _compliance_evaluation(
                acl,
                ok_code="ACL_OK",
                failure_code="ACL_DRIFT",
            ),
        ),
        ("disk", _disk_evaluation(disk)),
        ("backup", _backup_evaluation(backup)),
    )
    for component, evaluation in component_evaluations:
        _append_status_evaluation(issues, evaluation, component=component)
    if isinstance(builder, Mapping) and builder.get("unmanaged_default_cache_warning") is True:
        _append_status_issue(
            issues,
            code="UNMANAGED_DEFAULT_BUILDER_CACHE_PRESENT",
            component="builder",
        )
    return {
        "schema": STATUS_SCHEMA,
        **governance,
        "active_release": ({"release_id": context.active_release.name} if context.active_release is not None else None),
        "registration": registration,
        "services": services,
        "systemd": systemd,
        "acl": acl,
        "storage": storage,
        "disk": disk,
        "certificate": certificate,
        "backup": backup,
        "builder": builder,
        "shared_network": shared_network,
        "installation_assets": installation_assets,
        "issues": issues,
    }


def _open_registered_log_processes(
    context: OperatorContext,
    *,
    runner: CommandRunner,
    roles: Iterable[DeploymentServiceRole],
    tail: int | None,
    since: str | None,
    follow: bool,
    until: str | None = None,
    data_deadline: float | None = None, registered_source: ReleaseLogSource | None = None,
) -> Generator[tuple[subprocess.Popen[bytes], DeploymentServiceRole], None, None]:
    """按职责顺序核验容器与日志策略，并在迭代到该来源时启动日志进程。

    ``tail`` 限制每个服务的初始历史行数，起止时间须由调用方验证。有限预查询与启动共用
    ``data_deadline``；持续跟随不设该期限。产出合并二进制输出的进程及职责，接收方负责在
    同一清理边界内接管每个进程。
    """

    for role in roles:

        def remaining_data_budget(role: DeploymentServiceRole = role) -> float | None:
            """返回当前角色预查询的剩余数据预算，过期时停止读取和启动。"""

            if data_deadline is None:
                return None
            remaining = data_deadline - time.monotonic()
            if remaining <= 0:
                raise control_error(
                    "DOCKER_LOGS_TIMEOUT",
                    role,
                    "Docker 有限日志读取超过固定数据期限",
                    "缩短 --since 或 --tail 范围后重试",
                )
            return remaining

        limiter = getattr(runner, "limit_command_timeout", None)
        scope = limiter(remaining_data_budget) if data_deadline is not None and callable(limiter) else nullcontext()
        with scope:
            remaining_data_budget()
            if registered_source is None:
                container = _resolve_container(context, role, runner)
                logging_status = _logging_status(container, runner)
            else:
                if registered_source.role != role:
                    raise ValueError("release_log_role_invalid")
                container = ResolvedContainer(role, registered_source.container, {})
                logging_status = _logging_status(container, runner, registered_source=registered_source)
            actual_logging = logging_status.get("actual")
            if isinstance(actual_logging, dict) and actual_logging.get("driver") == "none":
                raise control_error(
                    "LOGGING_UNAVAILABLE_DRIVER_NONE",
                    role,
                    "目标容器使用 none 日志驱动，没有可读取的历史日志",
                    "发布使用 local 日志策略的新 release 后再读取",
                )
        remaining_data_budget()
        yield (
            log_streams._open_docker_log_process(
                role,
                log_streams._docker_log_arguments(
                    container.container_id,
                    tail=tail,
                    since=since,
                    follow=follow,
                    until=until,
                ),
                runner.control_environment,
            ),
            role,
        )


def operator_display_timezone(context: OperatorContext) -> str:
    """返回经运行时 tzdata 验证的项目固定 IANA 运维时区。

    活动 release 缺失或时区无法解析时抛出 ``DeploymentControlError``。
    """

    if context.active_release is None:
        raise control_error(
            "ACTIVE_RELEASE_UNAVAILABLE",
            "display timezone",
            "没有活动 release 可提供人工日志显示时区",
            "先恢复活动指针",
        )
    try:
        ZoneInfo(PROJECT_DISPLAY_TIMEZONE)
    except (OSError, ValueError, ZoneInfoNotFoundError) as exc:
        raise control_error(
            "OPERATOR_DISPLAY_TIMEZONE_INVALID",
            "display timezone",
            "项目固定的人工日志显示时区不可解析",
            "核对锁定 tzdata 是否已安装",
        ) from exc
    return PROJECT_DISPLAY_TIMEZONE


def log_events(
    context: OperatorContext,
    *,
    runner: CommandRunner,
    roles: Iterable[DeploymentServiceRole],
    tail: int | None = DEFAULT_LOG_TAIL,
    since: str | None = None,
    trace_id: str | None = None,
    until: str | None = None,
    timeout_seconds: float = log_streams.FINITE_LOG_TIMEOUT_SECONDS,
    absolute_deadline: float | None = None, registered_source: ReleaseLogSource | None = None,
) -> Generator[Mapping[str, object], None, None]:
    """并发读取登记容器的有限历史，按 Docker UTC 时间在线归并，同刻按职责稳定排序。

    ``tail`` 限制每个服务的最近行数。``since`` 接受非零 h/m/s 降序整数组合或带时区 RFC3339；
    ``until`` 固定查询终点。``trace_id`` 匹配后端或网关响应的 Trace，``log_ref`` 匹配前端诊断及网关回执。

    读取与清理共享 ``timeout_seconds``，普通日志为 60 秒；统一证据入口传入剩余预算和冻结的
    ``absolute_deadline``，取更早期限，避免重新起算。数据读取提前让出清理保留期。
    产出有界且凭据脱敏的事件；调用方关闭迭代器时立即收口全部 Docker 日志进程。
    """

    log_streams.validate_log_arguments(tail=tail, since=since, trace_id=trace_id, until=until)
    if (
        isinstance(timeout_seconds, bool)
        or not isinstance(timeout_seconds, int | float)
        or not math.isfinite(timeout_seconds)
        or timeout_seconds <= 0
    ):
        raise control_error(
            "LOG_TIMEOUT_INVALID",
            "timeout",
            "有限日志读取预算必须为有限正数",
            "使用控制面登记的正数读取预算",
        )
    if absolute_deadline is not None and (
        isinstance(absolute_deadline, bool)
        or not isinstance(absolute_deadline, int | float)
        or not math.isfinite(absolute_deadline)
    ):
        raise control_error(
            "LOG_TIMEOUT_INVALID",
            "timeout",
            "有限日志绝对期限必须是有限单调时钟值",
            "只由统一证据编排传入已经冻结的绝对期限",
        )
    now = time.monotonic()
    duration_deadline = now + float(timeout_seconds)
    cleanup_deadline = (
        duration_deadline if absolute_deadline is None else min(duration_deadline, float(absolute_deadline))
    )
    # 阶段 1：数据读取必须在总期限前结束；最后一秒只归本调用拥有的 kill/reap/pipe/thread 清理。
    data_deadline = cleanup_deadline - _FINITE_LOG_CLEANUP_RESERVE_SECONDS
    if data_deadline <= now:
        raise control_error(
            "DOCKER_LOGS_TIMEOUT",
            "timeout",
            "Docker 有限日志读取没有足够预算同时完成数据读取与固定清理",
            "缩短 --since 或 --tail 范围后重试",
        )
    selected_roles = log_streams._validated_log_roles(roles)
    release_id = _log_release_id(context, registered_source)
    canonical_role_order = {role: index for index, role in enumerate(DEPLOYMENT_SERVICE_ROLES)}
    shared_budget = log_streams._RawLogBudget(log_streams._MAX_RAW_LOG_TOTAL_BYTES)
    streams = tuple(
        _iter_finite_role_log_records(
            context,
            runner=runner,
            role=role,
            role_order=canonical_role_order[role],
            tail=tail,
            since=since,
            until=until,
            trace_id=trace_id,
            release_id=release_id, registered_source=registered_source,
            data_deadline=data_deadline,
            cleanup_deadline=cleanup_deadline,
            shared_budget=shared_budget,
        )
        for role in selected_roles
    )
    return log_streams._merge_finite_log_records(streams)


def _iter_finite_role_log_records(
    context: OperatorContext,
    *,
    runner: CommandRunner,
    role: DeploymentServiceRole,
    role_order: int,
    tail: int | None,
    since: str | None,
    until: str | None,
    trace_id: str | None,
    release_id: str, registered_source: ReleaseLogSource | None = None,
    data_deadline: float,
    cleanup_deadline: float,
    shared_budget: log_streams._RawLogBudget,
) -> Generator[tuple[str, int, int, Mapping[str, object]], None, None]:
    """为一个服务投影有序日志，以单元素前瞻参与多路在线归并。

    起止时间、Trace 过滤及 ``tail`` 限制作用于当前服务；所有服务共同消费 ``shared_budget``。
    ``data_deadline`` 与 ``cleanup_deadline`` 分别约束读取和资源收口。
    依次产出 Docker 时间、职责稳定顺序、流内行号及 v3 事件；关闭生成器即关闭日志进程和读取线程。
    """

    raw_stream = log_streams._iter_docker_log_lines(
        _open_registered_log_processes(
            context,
            runner=runner,
            roles=(role,),
            tail=tail,
            since=since,
            follow=False, registered_source=registered_source,
            until=until,
            data_deadline=data_deadline,
        ),
        data_deadline=data_deadline,
        cleanup_deadline=cleanup_deadline,
        maximum_total_bytes=None,
        shared_budget=shared_budget,
    )
    try:
        for line_count, (line_role, line) in enumerate(raw_stream):
            if tail is not None and line_count >= tail:
                raise control_error(
                    "DOCKER_LOG_RAW_LIMIT_EXCEEDED", role, "Docker 返回的日志行数超过请求的 --tail 上限",
                    "核对登记容器的日志驱动与 Docker 返回的行数",
                )
            docker_timestamp, message = log_streams._split_timestamped_docker_log_line(line, role=line_role)
            event = log_streams._redacted_log_event(
                line_role,
                message,
                docker_timestamp=docker_timestamp,
                release_id=release_id,
                trace_id=trace_id,
            )
            if event is not None:
                yield docker_timestamp, role_order, line_count, event
            if time.monotonic() >= data_deadline:
                raise control_error(
                    "DOCKER_LOGS_TIMEOUT",
                    role,
                    "Docker 有限日志读取超过固定数据期限",
                    "缩短 --since 或 --tail 范围后重试",
                )
    finally:
        with log_streams._preserve_log_failure():
            raw_stream.close()


def follow_log_events(
    context: OperatorContext,
    *,
    runner: CommandRunner,
    roles: Iterable[DeploymentServiceRole],
    tail: int = DEFAULT_LOG_TAIL,
    since: str | None = None,
    trace_id: str | None = None,
) -> Generator[Mapping[str, object], None, None]:
    """并行跟随登记容器日志，调用方中断时终止全部子进程。

    只执行字面量 ``docker logs``，容器 ID 来自活动 release 的精确服务解析，不使用 shell 或
    读取 Docker 内部日志文件。``tail`` 限制各服务初始行数，``since`` 接受非零 h/m/s 降序整数
    组合或带时区 RFC3339；Trace 过滤作用于 backend 及带相同响应 Trace 的 gateway，反馈号关联前端诊断及网关回执。
    产出经过脱敏、过滤和尺寸约束的日志事件。
    """

    log_streams.validate_log_arguments(tail=tail, since=since, trace_id=trace_id)
    selected_roles = log_streams._validated_log_roles(roles)
    release_id = _log_release_id(context)
    raw_lines = log_streams._iter_docker_log_lines(
        _open_registered_log_processes(
            context,
            runner=runner,
            roles=selected_roles,
            tail=tail,
            since=since,
            follow=True,
        ),
        data_deadline=None,
        cleanup_deadline=None,
        maximum_total_bytes=None,
    )
    try:
        for role, line in raw_lines:
            docker_timestamp, message = log_streams._split_timestamped_docker_log_line(
                line,
                role=role,
            )
            event = log_streams._redacted_log_event(
                role,
                message,
                docker_timestamp=docker_timestamp,
                release_id=release_id,
                trace_id=trace_id,
            )
            if event is not None:
                yield event
    finally:
        with log_streams._preserve_log_failure():
            raw_lines.close()


def _log_release_id(context: OperatorContext, source: ReleaseLogSource | None = None) -> str:
    """在打开日志流前核对发布引用；历史段使用登记的发布，实时流使用活动发布。"""
    if source is not None:
        if not is_evidence_safe_reference(source.release):
            raise ValueError("日志 release_id 不是安全引用")
        return source.release
    if context.active_release is None:
        raise control_error(
            "ACTIVE_RELEASE_UNAVAILABLE",
            "logs",
            "没有活动 release 可读取日志",
            "恢复活动指针后重试",
        )
    release_id = context.active_release.name
    if not is_evidence_safe_reference(release_id):
        raise control_error(
            "ACTIVE_RELEASE_INVALID",
            "logs",
            "活动 release 标识不符合日志安全引用合同",
            "修复活动 release 登记后重试",
        )
    return release_id


def run_backup_catalog_command(
    context: OperatorContext,
    *,
    runner: CommandRunner,
    command: BackupCatalogCommand,
    backup_set_ref: str | None = None,
    catalog_digest: str | None = None,
) -> Mapping[str, object]:
    """宿主只调用已启用且登记完整的 PG 备份配置；关闭时返回明确状态。"""
    from deploy.postgres_backup import managed_backup_command

    operation = _backup_catalog_storage_command(command)
    try:
        application = load_application_postgres_binding(application_postgres_binding_path(context.instance_root))
        if application.backup_binding is None:
            raise control_error(
                "POSTGRES_BACKUP_DISABLED", "backup binding", "当前实例未启用备份",
                "需要备份时先登记备份目的与受管配置",
            )
        arguments = managed_backup_command(
            application.backup_binding, operation.value, backup_set_ref=backup_set_ref, catalog_digest=catalog_digest,
            expected_instance_id=application.instance_id, expected_profile_file=application.profiles["backup"],
        )
    except (OSError, ValueError, KeyError, TypeError):
        raise control_error(
            "POSTGRES_BACKUP_BINDING_REQUIRED",
            "backup binding",
            "受管PostgreSQL备份配置缺失或登记不符",
            "先登记独立备份资源与异机目的",
        ) from None
    completed = runner.run(arguments, check=False)
    if completed.returncode != 0:
        failure_code = "BACKUP_CATALOG_OPERATION_FAILED"
        if not (completed.stdout_truncated or completed.stderr_truncated):
            try:
                failure = parse_postgres_backup_document(completed.stderr)
            except ValueError:
                pass
            else:
                code = failure.get("code")
                if (set(failure) == {"schema", "code"} and failure["schema"] == "lyraflockPostgresBackupFailure/v1"
                        and isinstance(code, str) and code.isascii() and code.startswith("postgres_")
                        and code == code.lower()):
                    failure_code = _failure_code({"code": code.upper()}, failure_code)
        raise control_error(
            failure_code,
            "backup catalog",
            "PostgreSQL 备份命令未成功返回",
            "保留备份制品，依据错误码核对同实例任务、备份目录和受管配置",
        )
    try:
        document = parse_postgres_backup_document(completed.stdout)
    except ValueError:
        raise control_error(
            "BACKUP_CATALOG_RESULT_INVALID", "backup catalog", "备份CLI未返回严格JSON", "核对宿主备份代码版本"
        ) from None
    try:
        validated = validate_postgres_backup_document(
            operation, document, expected_backup_set_ref=backup_set_ref, expected_catalog_digest=catalog_digest,
        )
    except ValueError:
        raise control_error(
            "BACKUP_CATALOG_RESULT_INVALID",
            "backup catalog",
            "PostgreSQL备份回执不符合闭合集合",
            "保留制品并核对宿主备份代码版本",
        ) from None
    if operation in {PostgresBackupCommand.CREATE, PostgresBackupCommand.VERIFY} and (
        validated.get("instance_id"), validated.get("database_id"), validated.get("storage_generation")
    ) != (application.instance_id, application.database_id, application.storage_generation):
        raise control_error(
            "BACKUP_CATALOG_RESULT_INVALID", "backup catalog", "备份回执不属于当前应用数据库身份",
            "保留制品并核对独立应用与备份绑定",
        )
    return validated


def _doctor_check(
    checks: list[dict[str, object]],
    *,
    name: str,
    severity: DoctorSeverity,
    code: str,
    summary: str,
) -> None:
    """追加检查身份、严重度、稳定原因码和中文结论，不记录现场值。"""

    checks.append({"name": name, "severity": severity, "code": code, "summary": summary})


def doctor_document(
    context: OperatorContext,
    *,
    runner: CommandRunner,
    status_snapshot: Mapping[str, object] | None = None,
) -> Mapping[str, object]:
    """按固定检查集合生成诊断、整体状态和 0/1/2 分级退出码。

    ``status_snapshot`` 仅复用同次完整状态查询的快照；省略时现场采集，快照合同不符时拒绝诊断。
    """

    checks: list[dict[str, object]] = []
    status = status_snapshot if status_snapshot is not None else status_document(context, runner=runner)
    if (
        not isinstance(status, Mapping)
        or status.get("schema") != STATUS_SCHEMA
        or set(status) != _STATUS_DOCUMENT_FIELDS
    ):
        raise control_error(
            "STATUS_DOCUMENT_INVALID",
            "status",
            "doctor 输入的运行态快照顶层字段或 Schema 不符合合同",
            "保持当前服务状态并重新获取完整状态",
        )
    services_value = status.get("services")
    if not isinstance(services_value, dict) or set(services_value) != set(DEPLOYMENT_SERVICE_ROLES):
        raise control_error(
            "STATUS_DOCUMENT_INVALID",
            "services",
            "运行态服务投影未覆盖精确登记职责闭集",
            "保持当前服务状态并核对状态投影实现",
        )
    services: dict[DeploymentServiceRole, dict[str, object]] = {}
    for role in DEPLOYMENT_SERVICE_ROLES:
        service_value = services_value[role]
        if not isinstance(service_value, dict):
            raise control_error(
                "STATUS_DOCUMENT_INVALID",
                "services",
                "运行态服务职责投影不是闭合对象",
                "保持当前服务状态并核对状态投影实现",
            )
        services[role] = service_value
    registration = status.get("registration")
    registration_evaluation = _registration_evaluation(registration)
    _doctor_check(
        checks,
        name="registration",
        severity=registration_evaluation.severity,
        code=registration_evaluation.code,
        summary=(
            "当前没有活动 release 登记"
            if registration_evaluation.code == "ACTIVE_RELEASE_UNAVAILABLE"
            else (
                "活动 release 登记未取得，当前不能核验索引与 plan/run"
                if isinstance(registration, Mapping) and registration.get("compliant") is None
                else (
                    "活动 release 的索引、plan 与 run 登记闭合"
                    if registration_evaluation.severity == "ok"
                    else "活动 release 登记缺失、歧义或证据漂移"
                )
            )
        ),
    )
    for role in DEPLOYMENT_SERVICE_ROLES:
        service = services[role]
        service_evaluation = _service_evaluation(role, service)
        _doctor_check(
            checks,
            name=f"container.{role}",
            severity=service_evaluation.severity,
            code=service_evaluation.code,
            summary=(
                "登记容器运行状态未取得，当前不能验证运行健康合同"
                if service.get("running") is None
                else (
                    "登记容器运行状态符合合同"
                    if service_evaluation.severity == "ok"
                    else "登记容器未达到运行健康合同"
                )
            ),
        )
        restart_evaluation = (
            service_evaluation if service.get("running") is None else _restart_evaluation(service.get("restart_count"))
        )
        _doctor_check(
            checks,
            name=f"restart-count.{role}",
            severity=restart_evaluation.severity,
            code=restart_evaluation.code,
            summary=(
                "登记容器未发生重启"
                if restart_evaluation.severity == "ok"
                else (
                    "登记容器存在重启记录" if restart_evaluation.severity == "warning" else "容器重启计数未取得或不合法"
                )
            ),
        )
        logging_value = service.get("logging")
        if not isinstance(logging_value, Mapping):
            logging_value = {"compliant": None, "code": _failure_code(service, "LOGGING_CONFIG_INVALID")}
        logging_evaluation = _logging_evaluation(logging_value)
        _doctor_check(
            checks,
            name=f"logging.{role}",
            severity=logging_evaluation.severity,
            code=logging_evaluation.code,
            summary=(
                "登记容器日志配置未取得，当前不能验证保留策略"
                if logging_value.get("compliant") is None
                else (
                    "日志保留策略符合合同"
                    if logging_evaluation.severity == "ok"
                    else (
                        "目标容器未安装记录日志"
                        if logging_evaluation.severity == "warning"
                        else "日志策略与中央运行合同不一致"
                    )
                )
            ),
        )
    systemd = status["systemd"]
    systemd_evaluation = _compliance_evaluation(
        systemd,
        ok_code="SYSTEMD_OK",
        failure_code="SYSTEMD_UNHEALTHY",
    )
    _doctor_check(
        checks,
        name="systemd",
        severity=systemd_evaluation.severity,
        code=systemd_evaluation.code,
        summary=(
            "无法取得登记 systemd 单元状态，当前不能证明单元活动或异常"
            if isinstance(systemd, Mapping) and systemd.get("compliant") is None
            else ("登记边缘单元均处于活动状态" if systemd_evaluation.severity == "ok" else "登记边缘单元未全部活动")
        ),
    )
    acl = status["acl"]
    acl_evaluation = _compliance_evaluation(
        acl,
        ok_code="ACL_OK",
        failure_code="ACL_DRIFT",
    )
    _doctor_check(
        checks,
        name="acl",
        severity=acl_evaluation.severity,
        code=acl_evaluation.code,
        summary=(
            "宿主来源 ACL 状态未取得，当前不能验证冻结策略"
            if isinstance(acl, Mapping) and acl.get("compliant") is None
            else (
                "宿主来源 ACL 与冻结策略一致"
                if acl_evaluation.severity == "ok"
                else "宿主来源 ACL 缺失或与冻结策略不一致"
            )
        ),
    )
    shared_network = status["shared_network"]
    network_evaluation = _compliance_evaluation(
        shared_network,
        ok_code="SHARED_NETWORK_OK",
        failure_code="SHARED_NETWORK_INVALID",
    )
    _doctor_check(
        checks,
        name="shared-network",
        severity=network_evaluation.severity,
        code=network_evaluation.code,
        summary=(
            "无法取得正式共享网络的身份与端点证据"
            if isinstance(shared_network, Mapping) and shared_network.get("compliant") is None
            else (
                "登记服务共享精确正式网络"
                if network_evaluation.severity == "ok"
                else "正式共享网络身份或端点闭集异常"
            )
        ),
    )
    storage = status["storage"]
    storage_evaluation = _storage_evaluation(storage)
    _doctor_check(
        checks,
        name="storage",
        severity=storage_evaluation.severity,
        code=storage_evaluation.code,
        summary=(
            "应用 PostgreSQL 存储代次状态无法核验，当前不能证明活动绑定有效"
            if isinstance(storage, Mapping) and storage.get("active") is None
            else (
                "应用 PostgreSQL 存储代次处于活动状态"
                if storage_evaluation.severity == "ok"
                else "应用 PostgreSQL 存储代次状态不可用于运行"
            )
        ),
    )
    disk = status["disk"]
    disk_evaluation = _disk_evaluation(disk)
    _doctor_check(
        checks,
        name="disk",
        severity=disk_evaluation.severity,
        code=disk_evaluation.code,
        summary=(
            "磁盘水位证据不可用"
            if disk_evaluation.code not in {"DISK_OK", "DISK_WATERMARK_REACHED"}
            else ("磁盘水位正常" if disk_evaluation.severity == "ok" else "磁盘水位达到运维告警阈值")
        ),
    )
    certificate = status["certificate"]
    certificate_evaluation = _certificate_evaluation(certificate)
    _doctor_check(
        checks,
        name="certificate",
        severity=certificate_evaluation.severity,
        code=certificate_evaluation.code,
        summary=(
            "TLS 材料状态采集失败，当前不能断言证书本身已失效"
            if isinstance(certificate, Mapping) and certificate.get("valid") is None
            else (
                "证书身份材料有效"
                if certificate_evaluation.severity == "ok"
                else (
                    "证书有效但已进入续期告警窗口"
                    if certificate_evaluation.severity == "warning"
                    else "证书、密钥或文件权限校验失败"
                )
            )
        ),
    )
    backup = status["backup"]
    backup_evaluation = _backup_evaluation(backup)
    _doctor_check(
        checks,
        name="backup",
        severity=backup_evaluation.severity,
        code=backup_evaluation.code,
        summary=(
            "备份按实例配置关闭，未验证备份目录或恢复点"
            if backup_evaluation.code == "POSTGRES_BACKUP_DISABLED"
            else (
                "备份 catalog 无法完整读取，当前不能确定组数或目录异常"
                if isinstance(backup, Mapping) and (
                    backup.get("set_count") is None or backup.get("anomaly_count") is None
                )
                else (
                    "备份目录数量与结构正常"
                    if backup_evaluation.severity == "ok"
                    else "备份为空、超过保留目标或目录存在异常"
                )
            )
        ),
    )
    assets = _installation_assets_evaluation(status["installation_assets"])
    _doctor_check(
        checks,
        name="installation-assets",
        severity=assets.severity,
        code=assets.code,
        summary={
            "ACTIVE_RELEASE_UNAVAILABLE": "尚无已安装应用",
            "INSTALLATION_REGISTRATION_INVALID": "当前安装登记与实际运行状态不一致",
            "INSTALLATION_ASSET_STATUS_UNAVAILABLE": "无法完整读取当前安装材料",
            "STATUS_BUDGET_EXHAUSTED": "查询超时，无法核验当前安装材料",
            "INSTALLATION_ASSETS_COMPLETE": "当前安装的运行材料、镜像和容器身份完整",
        }.get(assets.code, "请核对当前安装的运行材料、镜像和容器身份"),
    )
    builder = status["builder"]
    builder_evaluation = _builder_evaluation(builder)
    _doctor_check(
        checks,
        name="project-builder",
        severity=builder_evaluation.severity,
        code=builder_evaluation.code,
        summary=(
            "预制镜像部署不需要宿主构建器"
            if builder_evaluation.code == "PROJECT_BUILDER_NOT_APPLICABLE" else
            "项目专用 Buildx builder、registry、嵌套 MTU 边界与缓存状态符合合同"
            if builder_evaluation.severity == "ok"
            else "项目专用 builder 身份、registry、嵌套 MTU 边界或缓存状态不可验证"
        ),
    )
    if isinstance(builder, dict) and builder.get("unmanaged_default_cache_query_ok") is False:
        _doctor_check(
            checks,
            name="unmanaged-default-builder-cache-query",
            severity="warning",
            code="UNMANAGED_DEFAULT_BUILDER_CACHE_QUERY_FAILED",
            summary="默认 builder 缓存状态不可查询，仅告警且不执行清理",
        )
    if isinstance(builder, dict) and builder.get("unmanaged_default_cache_warning") is True:
        _doctor_check(
            checks,
            name="unmanaged-default-builder-cache",
            severity="warning",
            code="UNMANAGED_DEFAULT_BUILDER_CACHE_PRESENT",
            summary="默认 builder 存在无法证明归属本项目的非受管缓存，仅告警不清理",
        )
    if any(check["severity"] == "failed" for check in checks):
        exit_code = 2
        overall = "unhealthy"
    elif any(check["severity"] == "warning" for check in checks):
        exit_code = 1
        overall = "warning"
    else:
        exit_code = 0
        overall = "healthy"
    return {
        "schema": DOCTOR_SCHEMA,
        "status": overall,
        "exit_code": exit_code,
        "checks": checks,
    }


def rotation_status_document(
    context: OperatorContext,
    *,
    runner: CommandRunner,
    status_snapshot: Mapping[str, object] | None = None,
) -> Mapping[str, object]:
    """核验 TLS 材料及各类凭据的文件权限与身份，返回脱敏状态。

    同次支持包可通过 ``status_snapshot`` 复用已采集的证书事实，否则启动一次性容器核验证书与私钥。
    """

    roles = deployment_input_specs_by_role()
    secret_root = Path(context.profile[roles["secret_root"].name])
    credentials: list[dict[str, object]] = []
    validated_directories: set[Path] = set()
    if context.active_release is not None:
        # 既有发布环境仍须能安全解析。凭据清单由受信部署声明决定。
        parse_env_file(DeploymentReleaseLayout(context.active_release).resolved_environment, label="active environment")
    for binding in DEPLOYMENT_SECRET_BINDINGS:
        path = binding.host_path(instance_root=context.instance_root, shared_root=secret_root)
        compliant = _host_file_metadata_compliant(
            path,
            owner_uid=binding.owner_uid,
            owner_gid=binding.owner_gid,
            mode=binding.mode,
            maximum_bytes=binding.max_bytes,
            allow_empty=binding.allow_empty,
            validated_directories=validated_directories,
            parent_owner_uid=binding.parent_owner_uid,
            parent_owner_gid=binding.parent_owner_gid,
            parent_mode=binding.parent_mode,
        )
        credentials.append(
            {
                "role": binding.content_kind,
                "name": binding.compose_source_name,
                "compliant": compliant,
            }
        )
    certificate = (
        _certificate_status(context, runner) if status_snapshot is None else status_snapshot.get("certificate")
    )
    if not isinstance(certificate, Mapping):
        raise ValueError("certificate status snapshot invalid")
    return {
        "schema": ROTATION_STATUS_SCHEMA,
        "certificate": certificate,
        "credentials": credentials,
    }


def storage_schema_status_document(
    context: OperatorContext,
    *,
    status_snapshot: Mapping[str, object] | None = None,
) -> Mapping[str, object]:
    """展示全部登记域的版本与结构摘要，并比较发布清单明确声明的持久版本。

    同次支持包可通过 ``status_snapshot`` 复用存储事实。读取持久状态不会复核现场目录或授予发布资格。
    """

    storage: object
    if status_snapshot is None:
        try:
            storage = _storage_status(context)
        except (OSError, TypeError, ValueError):
            storage = {"schemas": None}
    else:
        storage = status_snapshot.get("storage")
    schema_evidence = storage.get("schemas") if isinstance(storage, Mapping) else None
    schemas = {domain: dict(entry) for domain, entry in schema_evidence.items()} if (
        isinstance(schema_evidence, Mapping) and all(
            isinstance(domain, str) and isinstance(entry, Mapping)
            and type(entry.get("schema_version")) is int and entry["schema_version"] > 0
            for domain, entry in schema_evidence.items()
        )
    ) else None
    try:
        release = load_json_file(
            release_input_path(context.source_root, "release_identity_digest"),
            label="release identity",
        )
        module_versions = release.get("module_versions")
        if not isinstance(module_versions, dict):
            raise ValueError("release module versions are unavailable")
        declared = SchemaIdentity.from_release_module_versions(module_versions).as_role_mapping()
        release_versions: Mapping[str, int] | None = {
            spec.schema_namespace: declared[spec.role] for spec in STORAGE_DATABASE_SPECS
        }
    except (DeploymentControlError, OSError, TypeError, ValueError):
        release_versions = None
    versions_match = schemas is not None and release_versions is not None and all(
        schemas.get(domain, {}).get("schema_version") == version for domain, version in release_versions.items()
    )
    failure_code = (
        None
        if versions_match
        else "STORAGE_SCHEMA_IDENTITY_UNAVAILABLE"
        if schemas is None or release_versions is None
        else "STORAGE_SCHEMA_MISMATCH"
    )
    return {
        "schema": STORAGE_SCHEMA_STATUS_SCHEMA,
        "current": schemas,
        "release_versions": release_versions,
        "release_versions_match": versions_match,
        "catalog_verification": "not_checked",
        "failure_code": failure_code,
    }


def _tar_add_json(archive: tarfile.TarFile, name: str, value: object) -> None:
    """将已收窄并脱敏的文档写为权限固定的规范 JSON 成员，名称使用登记闭集中的相对 POSIX 路径。"""

    payload = canonical_json_bytes(value) + b"\n"
    information = tarfile.TarInfo(name)
    information.size = len(payload)
    information.mode = 0o600
    information.mtime = 0
    information.uid = 0
    information.gid = 0
    information.uname = "root"
    information.gname = "root"
    archive.addfile(information, io.BytesIO(payload))


def _support_unavailable(code: str) -> Mapping[str, object]:
    """生成仅含不可用标记和稳定分类码的支持包降级文档，不携带异常原文。"""

    return {"unavailable": True, "code": code}


def _collect_support_section(
    collector: Callable[[], object],
    *,
    maximum_bytes: int = _MAX_SUPPORT_DOCUMENT_BYTES,
    redact: bool = True,
) -> object:
    """独立收集非日志支持包成员，并按规范 JSON 字节数限制输出。

    单节采集失败或超限时返回稳定降级文档；临时容器清理未完成时直接交付失败，不继续启动探针。
    ``redact=False`` 仅供已由来源合同投影的统一 evidence，保留 ``model_role``、事件名等允许的诊断字段。
    """

    try:
        collected = collector()
        value = sanitize_diagnostic_value(collected) if redact else collected
    except TemporaryContainerCleanupError:
        raise
    except DeploymentControlError as exc:
        return _support_unavailable(exc.diagnostics[0].code)
    except Exception:
        return _support_unavailable("SUPPORT_SECTION_INTERNAL_ERROR")
    if len(canonical_json_bytes(value)) > maximum_bytes:
        return _support_unavailable("SUPPORT_SECTION_TOO_LARGE")
    return value


def _bounded_trace_evidence_snapshot(
    snapshot: Mapping[str, object],
    *,
    maximum_bytes: int,
) -> object:
    """在 ``evidence/trace.json`` 字节预算内保留同次快照的最新完整事件，并声明裁剪。

    快照可完整容纳时原样返回，超限时返回 ``partial`` 文档；元数据无效或已超限时返回稳定
    unavailable 文档。
    """

    if type(maximum_bytes) is not int or maximum_bytes < 2:
        raise ValueError("trace evidence 字节上限必须至少容纳空对象")
    events = snapshot.get("events")
    completeness = snapshot.get("completeness")
    if not isinstance(events, list) or not isinstance(completeness, Mapping):
        return _support_unavailable("SUPPORT_TRACE_EVIDENCE_INVALID")
    reasons = completeness.get("reasons")
    if not isinstance(reasons, list) or not all(isinstance(reason, str) for reason in reasons):
        return _support_unavailable("SUPPORT_TRACE_EVIDENCE_INVALID")

    original_shape = dict(snapshot)
    original_shape["events"] = []
    original_metadata_bytes = len(canonical_json_bytes(original_shape))

    partial_completeness = dict(completeness)
    partial_completeness["collection_status"] = "partial"
    partial_completeness["reasons"] = sorted({*reasons, "EVIDENCE_RESULT_TRUNCATED"})
    partial_snapshot = dict(snapshot)
    partial_snapshot["completeness"] = partial_completeness
    partial_snapshot["events"] = []
    partial_metadata_bytes = len(canonical_json_bytes(partial_snapshot))

    budgets: list[int] = []
    original_budget_index: int | None = None
    partial_budget_index: int | None = None
    if original_metadata_bytes <= maximum_bytes:
        original_budget_index = len(budgets)
        budgets.append(maximum_bytes - original_metadata_bytes + 2)
    if partial_metadata_bytes <= maximum_bytes:
        partial_budget_index = len(budgets)
        budgets.append(maximum_bytes - partial_metadata_bytes + 2)
    suffix_lengths = newest_json_suffix_lengths(events, maximum_bytes=budgets) if budgets else ()
    if original_budget_index is not None and suffix_lengths[original_budget_index] == len(events):
        return snapshot
    if partial_budget_index is None:
        return _support_unavailable("SUPPORT_TRACE_EVIDENCE_METADATA_TOO_LARGE")
    selected_length = suffix_lengths[partial_budget_index]
    partial_snapshot["events"] = list(events[-selected_length:]) if selected_length else []
    return partial_snapshot


def _evidence_request_or_diagnostic(
    *,
    trace_id: str | None,
    since: str | None,
    until: str | None,
    limit: int,
    require_trace: bool,
) -> EvidenceRequest:
    """验证 Trace、时间窗口和明细数量，并将非法参数转为 ``DeploymentControlError`` 稳定诊断。

    详细查询由非空 Trace 锚定，汇总调用传空；起点可用相对时长或 RFC3339，终点省略时取当前 UTC。
    """

    try:
        return build_evidence_request(
            trace_id=trace_id,
            since=since,
            until=until,
            limit=limit,
            require_trace=require_trace,
        )
    except EvidenceRequestError as exc:
        raise control_error(
            exc.code,
            "evidence query",
            "证据查询的 trace、时间窗口或数量不符合闭合合同",
            "详细查询提供安全 trace_id，并使用不超过 7 天的 UTC 时间窗口与允许数量",
        ) from exc


def _active_evidence_runtime_config(
    context: OperatorContext,
) -> ActiveEvidenceRuntimeConfig:
    """沿稳定无链接边界读取一次活动 resolved env，投影两个 PostgreSQL 审计域的保留期。

    无法证明的字段分别标为 ``None``，不使用 Settings 默认值或 release manifest 兜底。
    """

    unknown = ActiveEvidenceRuntimeConfig(
        audit_retention_seconds=None,
    )
    if context.active_release is None:
        return unknown
    try:
        environment = parse_env_file(
            DeploymentReleaseLayout(context.active_release).resolved_environment,
            label="active release resolved env",
        )
    except DeploymentControlError:
        return unknown

    business_retention = _active_retention_seconds(
        environment.get(runtime_config_environment_name("audit_retention_seconds"))
    )
    return ActiveEvidenceRuntimeConfig(
        audit_retention_seconds=business_retention,
    )


def _active_retention_seconds(configured: str | None) -> int | None:
    """按 Settings 同源整数语法解析 resolved env 的保留秒数，且必须精确等于固定七天。

    输入缺失、语法非法或保留期不符时返回 ``None``，不抛出解析异常。
    """

    if not isinstance(configured, str):
        return None
    try:
        value = parse_runtime_config_integer_text(configured)
    except ValueError:
        return None
    return value if value == AUDIT_RETENTION_SECONDS else None


def evidence_query_document(
    context: OperatorContext,
    *,
    runner: CommandRunner,
    trace_id: str,
    since: str | None = DEFAULT_EVIDENCE_SINCE,
    until: str | None = None,
    limit: int = DEFAULT_EVIDENCE_LIMIT,
) -> Mapping[str, object]:
    """按唯一 Trace 查询安全事件，返回来源完整性、窗口聚合及最多 ``limit`` 条跨来源明细。

    ``since`` 接受相对时长或 RFC3339 起点，``until`` 省略时使用当前 UTC。
    """

    return _evidence_document(context, runner, trace_id=trace_id, since=since, until=until, limit=limit,
                              include_events=True)


def evidence_summary_document(
    context: OperatorContext,
    *,
    runner: CommandRunner,
    since: str | None = DEFAULT_EVIDENCE_SINCE,
    until: str | None = None,
) -> Mapping[str, object]:
    """汇总统一证据窗口，仅返回来源状态、完整性和聚合，不公开逐行业务事件。

    ``since`` 接受相对时长或 RFC3339 起点，``until`` 省略时使用当前 UTC。
    """

    return _evidence_document(context, runner, trace_id=None, since=since, until=until, limit=DEFAULT_EVIDENCE_LIMIT,
                              include_events=False)


def _evidence_document(
    context: OperatorContext, runner: CommandRunner, *, trace_id: str | None, since: str | None, until: str | None,
    limit: int, include_events: bool,
) -> Mapping[str, object]:
    """明细与汇总共用一次采集期限、来源登记和发布分段读取。"""
    deadline = time.monotonic() + EVIDENCE_COLLECTION_TIMEOUT_SECONDS
    request = _evidence_request_or_diagnostic(trace_id=trace_id, since=since, until=until, limit=limit,
                                              require_trace=include_events)
    history = ReleaseLogReader(request, log_events)
    return collect_evidence_document(
        context, runner=runner, request=request, registration=_registration_status(context),
        runtime_config=_active_evidence_runtime_config(context), collect_logs=history,
        release_segments=history.coverage,
        read_storage_state=read_storage_generation_state_projection, include_events=include_events,
        absolute_deadline=deadline,
    )


def support_bundle(
    context: OperatorContext,
    *,
    runner: CommandRunner,
    output: Path,
    trace_id: str | None = None,
    since: str | None = DEFAULT_EVIDENCE_SINCE,
    until: str | None = None,
) -> Mapping[str, object]:
    """在 root 独占目录创建不覆盖、权限 0600、最多 32 MiB 的凭据脱敏支持包。

    ``trace_id`` 指定单次执行链路，省略时仅收集聚合证据。窗口最多七天，起点可为相对时长或
    RFC3339，终点省略时取当前 UTC。返回包 Schema、字节数、SHA-256、权限及创建结果。
    """

    output = Path(os.path.abspath(output))
    if output.exists() or output.is_symlink():
        raise control_error(
            "SUPPORT_BUNDLE_OUTPUT_EXISTS",
            "output",
            "支持包输出已存在",
            "选择新的输出文件名；控制面不会覆盖",
        )
    try:
        _validate_root_exclusive_directory_chain(output.parent, set())
    except OSError as exc:
        raise control_error(
            "SUPPORT_BUNDLE_PARENT_INVALID",
            "output",
            "支持包父目录不存在、可被替换或不由 root 独占",
            "预先创建 root 控制的输出目录",
        ) from exc
    evidence_window = _evidence_request_or_diagnostic(
        trace_id=None,
        since=since,
        until=until,
        limit=DEFAULT_EVIDENCE_LIMIT,
        require_trace=False,
    )
    if trace_id is not None:
        _evidence_request_or_diagnostic(
            trace_id=trace_id,
            since=evidence_window.since_text,
            until=evidence_window.until_text,
            limit=DEFAULT_EVIDENCE_LIMIT,
            require_trace=True,
        )
    status = _collect_support_section(lambda: status_document(context, runner=runner))
    documents: dict[str, object] = {"status.json": status}
    status_snapshot = status if isinstance(status, dict) and status.get("schema") == STATUS_SCHEMA else None
    if status_snapshot is not None:
        documents["doctor.json"] = _collect_support_section(
            lambda: doctor_document(
                context,
                runner=runner,
                status_snapshot=status_snapshot,
            )
        )
    else:
        documents["doctor.json"] = _support_unavailable("SUPPORT_STATUS_UNAVAILABLE")
    history = _collect_support_section(lambda: history_document(context, limit=DEFAULT_HISTORY_LIMIT))
    documents["history.json"] = history
    documents["storage-schema-status.json"] = _collect_support_section(
        lambda: storage_schema_status_document(context, status_snapshot=status_snapshot)
    )
    documents["rotation.json"] = _collect_support_section(
        lambda: rotation_status_document(context, runner=runner, status_snapshot=status_snapshot)
    )
    if trace_id is None:
        documents["evidence/summary.json"] = _collect_support_section(
            lambda: support_evidence(evidence_summary_document(
                context,
                runner=runner,
                since=evidence_window.since_text,
                until=evidence_window.until_text,
            )),
            maximum_bytes=MAX_EVIDENCE_DETAIL_BYTES,
            redact=False,
        )
    else:
        # 详细 snapshot 只采集一次；summary 从同一内存文档派生，避免 Docker 轮转或应用存储切换使
        # 支持包的两份证据互相矛盾。来源先按固定成员预算约束大正文驻留，装配时再按完整文档
        # 开销保留最新事件，不能因一条超限把整份 trace 证据替换为 unavailable。
        try:
            evidence_snapshot: Mapping[str, object] = support_evidence(evidence_query_document(
                context,
                runner=runner,
                trace_id=trace_id,
                since=evidence_window.since_text,
                until=evidence_window.until_text,
                limit=DEFAULT_EVIDENCE_LIMIT,
            ))
        except DeploymentControlError as exc:
            evidence_snapshot = _support_unavailable(exc.diagnostics[0].code)
        except Exception:
            evidence_snapshot = _support_unavailable("SUPPORT_SECTION_INTERNAL_ERROR")
        documents["evidence/trace.json"] = (
            _bounded_trace_evidence_snapshot(
                evidence_snapshot,
                maximum_bytes=MAX_EVIDENCE_DETAIL_BYTES,
            )
            if evidence_snapshot.get("unavailable") is not True
            else evidence_snapshot
        )
        if evidence_snapshot.get("unavailable") is True:
            documents["evidence/summary.json"] = evidence_snapshot
        else:
            summary_snapshot = evidence_snapshot
            documents["evidence/summary.json"] = _collect_support_section(
                lambda: {**project_evidence_summary(summary_snapshot),
                         "support_projection": summary_snapshot["support_projection"]},
                maximum_bytes=MAX_EVIDENCE_DETAIL_BYTES,
                redact=False,
            )

    def collect_failures() -> object:
        """按历史登记归并当前与已归档尝试的失败；历史不可用时返回稳定降级文档。"""

        deployments = history.get("deployments") if isinstance(history, dict) else None
        if not isinstance(deployments, list):
            return _support_unavailable("SUPPORT_HISTORY_UNAVAILABLE")
        failures: list[dict[str, object]] = []
        for entry in deployments:
            plan_id = entry.get("plan_id") if isinstance(entry, dict) else None
            if not isinstance(plan_id, str):
                raise ValueError("history plan identity missing")
            _plan, loaded_layout, run = load_registered_audit_run(
                context.deployment_layout.plan_file(plan_id),
            )
            if loaded_layout.root != context.deployment_layout.root:
                raise ValueError("history deployment layout mismatch")
            evidence = run.get("failure_evidence")
            if not isinstance(evidence, list):
                continue
            for item in evidence[-20:]:
                if not isinstance(item, dict):
                    continue
                projected = {
                    key: item[key]
                    for key in (
                        "phase",
                        "recorded_at",
                        "error_codes",
                        "exit_code",
                        "summary_line_count",
                        "summary_truncated",
                        "timeout_kind",
                    )
                    if key in item
                }
                redacted = sanitize_diagnostic_value(projected)
                if isinstance(redacted, dict):
                    failures.append(redacted)
        failures.sort(key=lambda item: normalize_evidence_rfc3339_timestamp(item.get("recorded_at")))
        return newest_json_items_within(
            failures[-20:],
            maximum_bytes=_MAX_SUPPORT_FAILURE_BYTES,
        )

    documents["failure-summaries.json"] = _collect_support_section(
        collect_failures,
        maximum_bytes=_MAX_SUPPORT_FAILURE_BYTES,
    )
    support_partial = any(isinstance(value, dict) and value.get("unavailable") is True for value in documents.values())
    for name, value in documents.items():
        if not name.startswith("evidence/"):
            continue
        evidence_completeness = value.get("completeness") if isinstance(value, dict) else None
        if not isinstance(evidence_completeness, dict) or evidence_completeness.get("collection_status") != "complete":
            support_partial = True
    manifest = {
        "schema": SUPPORT_BUNDLE_SCHEMA,
        "created_at": datetime.now(UTC).isoformat(),
        "members": sorted(["manifest.json", *documents]),
        "redacted": True,
        "collection_status": "partial" if support_partial else "complete",
        "emission_guarantee": EVIDENCE_EMISSION_GUARANTEE,
    }
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz", compresslevel=6) as archive:
        _tar_add_json(archive, "manifest.json", manifest)
        for name in sorted(documents):
            _tar_add_json(archive, name, documents[name])
    payload = buffer.getvalue()
    if len(payload) > _MAX_SUPPORT_BUNDLE_BYTES:
        raise control_error(
            "SUPPORT_BUNDLE_TOO_LARGE",
            "support bundle",
            "凭据脱敏支持包超过 32 MiB 上限",
            "缩短证据时间窗口或取消详细 trace 成员后重试",
        )
    try:
        descriptor = os.open(
            output,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
    except FileExistsError as exc:
        raise control_error(
            "SUPPORT_BUNDLE_OUTPUT_EXISTS",
            "output",
            "支持包输出在发布前已经存在",
            "选择新的输出文件名；控制面不会覆盖",
        ) from exc
    except OSError as exc:
        raise control_error(
            "SUPPORT_BUNDLE_WRITE_FAILED",
            "output",
            "支持包输出文件无法独占创建",
            "核对 root 独占父目录和可用空间后重试",
        ) from exc
    try:
        if os.name == "posix":
            fchmod = getattr(os, "fchmod", None)
            if not callable(fchmod):
                raise RuntimeError("POSIX runtime does not expose fchmod")
            fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "wb") as stream:
            descriptor = -1
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
    except (OSError, RuntimeError) as exc:
        try:
            if descriptor >= 0:
                os.close(descriptor)
            output.unlink(missing_ok=True)
        finally:
            raise control_error(
                "SUPPORT_BUNDLE_WRITE_FAILED",
                "output",
                "支持包写入或同步失败",
                "核对 root 独占父目录和可用空间后重试",
            ) from exc
    except BaseException:
        if descriptor >= 0:
            os.close(descriptor)
        output.unlink(missing_ok=True)
        raise
    return {
        "schema": SUPPORT_BUNDLE_SCHEMA,
        "size_bytes": len(payload),
        "sha256": hashlib.sha256(payload).hexdigest(),
        "mode": "0600",
        "created": True,
        "collection_status": manifest["collection_status"],
        "emission_guarantee": EVIDENCE_EMISSION_GUARANTEE,
    }


def roles_for_log_target(target: str) -> tuple[DeploymentServiceRole, ...]:
    """将登记服务名或 ``all`` 转为按真源顺序读取的职责；未知目标抛出 ``LOG_SERVICE_INVALID``。"""

    for role in DEPLOYMENT_SERVICE_ROLES:
        if target == role:
            return (role,)
    if target == "all":
        return DEPLOYMENT_SERVICE_ROLES
    raise control_error(
        "LOG_SERVICE_INVALID",
        "service",
        "日志目标不属于登记服务职责或 all",
        "选择登记服务职责",
    )


__all__ = [
    "DEFAULT_HISTORY_LIMIT",
    "DEFAULT_LOG_TAIL",
    "DOCTOR_SCHEMA",
    "EVIDENCE_QUERY_SCHEMA",
    "EVIDENCE_SUMMARY_SCHEMA",
    "HISTORY_SCHEMA",
    "LOG_EVENT_SCHEMA",
    "MAX_HISTORY_LIMIT",
    "STORAGE_SCHEMA_STATUS_SCHEMA",
    "OperatorContext",
    "ROTATION_STATUS_SCHEMA",
    "STATUS_SCHEMA",
    "SUPPORT_BUNDLE_SCHEMA",
    "doctor_document",
    "evidence_query_document",
    "evidence_summary_document",
    "follow_log_events",
    "history_document",
    "log_events",
    "storage_schema_status_document",
    "operator_display_timezone",
    "resolve_operator_context",
    "roles_for_log_target",
    "rotation_status_document",
    "run_backup_catalog_command",
    "status_document",
    "support_bundle",
]
