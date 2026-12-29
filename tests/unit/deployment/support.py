"""集中提供部署控制测试共享的稳定构造器与无 shell 命令替身。"""

from __future__ import annotations

import contextlib
import functools
import hashlib
import ipaddress
import json
import os
import stat
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

import deploy.control_plane.candidate as candidate_control
import deploy.control_plane.local_io as local_io_control
import deploy.control_plane.management_runtime as management_runtime_control
import deploy.control_plane.planning as planning_control
import deploy.control_plane.promotion as promotion_control
import deploy.control_plane.state_store as state_store_control
import deploy.protected_instances as protected_instances_control
from agent_contracts.deployment.configuration import (
    DEPLOYMENT_EDGE_PUBLIC_IDENTITY_BINDING,
    DEPLOYMENT_INPUT_SPECS,
    DEPLOYMENT_PROFILE_SCHEMA,
    deployment_input_specs_by_role,
)
from agent_contracts.deployment.container import (
    DEPLOYMENT_BUILD_RECIPE_SPEC,
    DEPLOYMENT_IMAGE_SPECS,
    deployment_image_specs_by_role,
)
from agent_contracts.deployment.instance import DEPLOYMENT_INSTANCE_LABEL
from agent_contracts.deployment.knowledge_instance import KnowledgeInstanceResourcesV1
from agent_contracts.deployment.knowledge_query import KNOWLEDGE_QUERY_SECRET_NAMES, validate_knowledge_query_binding
from agent_contracts.deployment.layout import DeploymentLayout, DeploymentReleaseLayout
from agent_contracts.deployment.python_runtime import RELEASE_IDENTITY_PATH, load_python_runtime_requirement
from agent_contracts.deployment.release import DEPLOYMENT_RELEASE_INPUT_SPECS, deployment_file_tree_digest
from agent_contracts.deployment.runtime_layout import (
    KNOWLEDGE_APPLICATION_READER_PATH,
    KNOWLEDGE_BINDING_PROBE_PATH,
    KNOWLEDGE_BINDING_RECORD_ROOT_PATH,
    KNOWLEDGE_CANDIDATE_LOCK_PATH,
    KNOWLEDGE_CANONICAL_ROOT_PATH,
    KNOWLEDGE_STORAGE_CAPACITY_PATH,
    KNOWLEDGE_VERSION_MANIFEST_SOURCE_PATH,
)
from agent_contracts.edge_public_identity import (
    EdgePublicIdentityDocument,
    render_edge_public_identity,
)
from agent_contracts.release_identity import TOOL_CATALOG_VERSION
from deploy.control_plane.contracts import (
    PLAN_SCHEMA,
    CommandExecutionPolicy,
    CommandRunner,
    CompletedCommand,
    DeploymentControlError,
    DeploymentPlanContext,
)
from deploy.control_plane.local_io import PLAN_ID_HEX_LENGTH
from deploy.control_plane.planning import (
    _HOST_IPV4_ROUTE_QUERY,
    build_plan,
    load_release_runtime_policy,
)
from deploy.control_plane.promotion import PROMOTION_READINESS_SCHEMA, PromotionExecutor
from deploy.host_file_security import canonical_directory_metadata
from deploy.json_contract import canonical_json_bytes
from knowledge_base.domain.execution.service_endpoints import (
    KnowledgeServiceEndpointsV1,
)
from scripts.common.repository_layout import EDGE_RUNTIME_POLICY_PATH, REPOSITORY_ROOT
from scripts.operations.edge_security.runtime import (
    host_control_environment,
    load_edge_runtime_policy,
)
from tests.unit.deployment._instance_test_support import WORKBENCH_RESOURCES

SYNTHETIC_GIT_COMMIT = "a" * 40
SYNTHETIC_BUILD_TIME = "2026-07-28T00:00:00+00:00"
TEST_CONTROL_ENVIRONMENT: Mapping[str, str] = host_control_environment(
    load_edge_runtime_policy(EDGE_RUNTIME_POLICY_PATH).systemd.control_path
)


def runtime_release(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    """从当前模板生成冻结材料，容器和网络须携带同一登记实例的真实标识。"""
    from deploy.control_plane.instance import instance_materials, project_instance

    layout = DeploymentLayout(tmp_path / "deployment")
    release = layout.release_layout("runtime-check")
    path = planning_control.release_input_path(REPOSITORY_ROOT, "runtime_topology_digest")
    binding, _, _ = project_instance(
        {"DEPLOYMENT_ROOT": str(layout.root), "DEPLOY_COMMAND_NAME": "lyfk-test",
         "DEPLOY_NETWORK_CIDR": "172.29.44.0/24"},
        planning_control.load_release_runtime_policy(REPOSITORY_ROOT), json.loads(path.read_bytes()),
    )
    for target, content in instance_materials(binding, release).items():
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    target = release.root / RELEASE_IDENTITY_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes((REPOSITORY_ROOT / RELEASE_IDENTITY_PATH).read_bytes())
    return release.root, {DEPLOYMENT_INSTANCE_LABEL: binding["instance_id"]}


def synthetic_knowledge_query_binding(resources: KnowledgeInstanceResourcesV1 | None = None) -> dict[str, Any]:
    """为控制面单元测试提供完整受信安装前提；宿主真实性由独立 adapter 用例验证。"""
    root = Path("/opt/test-knowledge")
    run = root / "runs" / "0193d344-9a10-7000-8000-000000000001"
    targets = [str(target) for target in (
        KNOWLEDGE_APPLICATION_READER_PATH,
        KNOWLEDGE_BINDING_PROBE_PATH, KNOWLEDGE_BINDING_RECORD_ROOT_PATH, KNOWLEDGE_CANDIDATE_LOCK_PATH,
        KNOWLEDGE_CANONICAL_ROOT_PATH, KNOWLEDGE_STORAGE_CAPACITY_PATH, KNOWLEDGE_VERSION_MANIFEST_SOURCE_PATH,
    )] + ["/data/tokenizer", "/opt/lyraflock-kb/tzdb/tzdata-test.whl"]
    directory_targets = {str(KNOWLEDGE_CANONICAL_ROOT_PATH), str(KNOWLEDGE_BINDING_RECORD_ROOT_PATH), "/data/tokenizer"}

    def fact(source: str, *, directory: bool = False, raw: bytes = b"fixture", mode: int = 0o444) -> dict[str, Any]:
        return {"source": source, "kind": "directory" if directory else "file", "device": 1, "inode": 2,
                "uid": 0, "gid": 0, "mode": (stat.S_IFDIR | 0o750) if directory else stat.S_IFREG | mode,
                **({} if directory else {"size": len(raw), "sha256": hashlib.sha256(raw).hexdigest()})}

    mounts = {target: fact("/opt/test-knowledge/files/" + str(index), directory=target in directory_targets)
              for index, target in enumerate(targets)}
    tokenizer = mounts["/data/tokenizer"]
    tokenizer["files"] = {
        name: fact(tokenizer["source"] + "/" + name)
        for name in ("tokenizer.json", "tokenizer_config.json", "config.json", "special_tokens_map.json")
    }
    resources = resources or WORKBENCH_RESOURCES
    endpoints = KnowledgeServiceEndpointsV1.from_instance(resources)
    candidate = dict(endpoints.candidate_query_network_addresses_v1)
    production = dict(endpoints.application_network_addresses_v1)
    value = {
        "schema_version": 3, "instance_id": resources.instance_id,
        "network_plan": resources.network_plan.to_json_object(), "source_commit": "a" * 40,
        "candidate_lock_sha256": "b" * 64, "installation_record_sha256": "c" * 64,
        "deployment_identity": {"instance_resources": resources.to_json_object(),
                                "environment_code": "isolated_test", "approved_test_root": root.as_posix(),
                                "run_root": run.as_posix(), "approved_root_device": 1, "approved_root_inode": 2,
                                "run_root_device": 1, "run_root_inode": 3,
                                "host_prefix_mappings": {
                                    str(prefix): target.as_posix()
                                    for prefix, target in resources.host_prefix_mappings(run).items()}},
        "root_directories": {name: {"device": 1, "inode": inode, "mode": stat.S_IFDIR | 0o750, "uid": 0, "gid": 0}
                             for name, inode in (("approved", 2), ("run", 3))},
        "mounts": mounts,
        "query_secrets": {name: fact("/opt/test-knowledge/secrets/" + name, raw=name.encode(), mode=0o400)
                          for name in KNOWLEDGE_QUERY_SECRET_NAMES},
        "networks": {role: {"name": resources.network(role), "id": str(index) * 64,
                            "production_address": production[resources.network(role)],
                            "candidate_address": candidate[resources.network(role)]}
                     for index, role in enumerate(("knowledge_data", "knowledge_embedding"), start=1)},
    }
    validate_knowledge_query_binding(value)
    return value


@pytest.fixture
def isolated_knowledge_query_host(monkeypatch: pytest.MonkeyPatch) -> None:
    """隔离 KB 和保护文件的 root 宿主元数据；binding、保护正文、摘要及 release 闭包仍真实核验。"""
    import deploy.control_plane.knowledge_query as query_host

    materialized_secret_paths: set[Path] = set()
    monkeypatch.setattr(protected_instances_control, "read_trusted_root_regular_v1", read_test_protection_file)
    monkeypatch.setattr(planning_control, "capture_knowledge_query_binding",
                        lambda *_args: synthetic_knowledge_query_binding())

    def materialize(binding: Mapping[str, Any], release: Any) -> None:
        release.knowledge_query_secret_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        for name in KNOWLEDGE_QUERY_SECRET_NAMES:
            destination = release.knowledge_query_secret_root / name
            destination.write_bytes(name.encode())
            destination.chmod(0o400)
            materialized_secret_paths.add(destination)
        local_io_control.atomic_write(release.knowledge_query_binding,
                                     canonical_json_bytes(binding) + b"\n", mode=0o600)
        local_io_control.atomic_write(release.knowledge_compose, query_host.knowledge_compose_bytes(binding, release),
                                     mode=0o600)

    def verify_copies(binding: Mapping[str, Any], release: Any) -> None:
        for name in KNOWLEDGE_QUERY_SECRET_NAMES:
            raw = (release.knowledge_query_secret_root / name).read_bytes()
            if hashlib.sha256(raw).hexdigest() != binding["query_secrets"][name]["sha256"]:
                raise ValueError("synthetic_query_copy_changed")

    monkeypatch.setattr(query_host, "materialize_knowledge_query", materialize)
    monkeypatch.setattr(query_host, "verify_query_secret_copies", verify_copies)
    monkeypatch.setattr(query_host, "verify_knowledge_query_binding", lambda *_args: None)
    monkeypatch.setattr(query_host, "require_query_network_slot", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(query_host, "require_query_network_containers_absent", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(query_host, "verify_query_container_networks", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(query_host, "query_slot_owner_container_id", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(query_host, "load_release_query_binding", lambda *_args: synthetic_knowledge_query_binding())
    monkeypatch.setattr(promotion_control.PromotionExecutor, "_require_knowledge_slot_available",
                        lambda *_args, **_kwargs: None)
    monkeypatch.setattr(promotion_control.PromotionExecutor, "_verify_knowledge_backend",
                        lambda *_args, **_kwargs: None)
    original_lstat = Path.lstat
    attribute_names = tuple(
        name for name in dir(os.stat_result)
        if name.startswith("st_") and name not in {"st_mode", "st_uid", "st_gid"}
    )

    def query_leaf_lstat(path: Path, *args: Any, **kwargs: Any) -> os.stat_result:
        """仅投影本夹具登记叶的服务身份，其余文件事实由真实内核提供。"""
        metadata = original_lstat(path, *args, **kwargs)
        if path not in materialized_secret_paths:
            return metadata
        fields = list(metadata)
        fields[stat.ST_UID], fields[stat.ST_GID] = 10001, 10001
        if os.name != "posix":
            fields[stat.ST_MODE] = stat.S_IFREG | 0o400
        attributes = {name: getattr(metadata, name) for name in attribute_names}
        return os.stat_result(fields, attributes)

    monkeypatch.setattr(Path, "lstat", query_leaf_lstat)


def read_test_protection_file(path: Path, *, mode: int, maximum_bytes: int) -> bytes:
    """仅替换测试目录的 root 父链元数据要求，仍用正式有界稳定文件读取器取得真实正文。"""
    from scripts.operations.edge_security.runtime import read_stable_bounded_file

    assert path.name == "protected-instances.json" and mode == 0o644
    return read_stable_bounded_file(path, maximum_bytes=maximum_bytes, label="测试保护清单", allow_empty=False)


def materialize_runtime_module_contracts(release_root: Path) -> None:
    """把真实角色入口合同复制到一个合成冻结 release，避免测试维护第二张模块列表。

    参数:
        release_root（Path）表示测试独占且允许创建的合成 release 根。

    副作用:
        创建 release 根和合同父目录，并从仓库真源写入每个登记角色的现有合同文本。
    """

    release_root.mkdir(parents=True, exist_ok=True)
    for spec in deployment_image_specs_by_role().values():
        if spec.runtime_module_contract is None:
            continue
        relative_path = Path(spec.runtime_module_contract)
        destination = release_root / relative_path
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(
            (REPOSITORY_ROOT / relative_path).read_text(encoding="utf-8"),
            encoding="utf-8",
        )


def allow_executor_owned_deployment_layout(
    monkeypatch: pytest.MonkeyPatch,
) -> Callable[[Path, set[Path]], None]:
    """让指定测试以当前 executor 模拟生产 root 独占文件系统身份。

    本边界仍逐级执行 canonical/no-follow 校验，并继续拒绝非 sticky 的共享可写父级；它只把当前
    pytest 进程 owner 视为测试中的 root 等价身份，不改变生产代码或真实宿主权限判断。

    参数:
        monkeypatch（pytest.MonkeyPatch）表示当前测试独占、退出后自动恢复的替换作用域。

    返回:
        Callable[[Path, set[Path]], None]: 本作用域的父链验证器，供其他文件边界复用相同测试身份。
    """

    executor_uid = int(getattr(os, "geteuid", lambda: 0)())

    def is_executor_exclusive(metadata: os.stat_result) -> bool:
        if os.name != "posix":
            return True
        return metadata.st_uid in {0, executor_uid} and not metadata.st_mode & (stat.S_IWGRP | stat.S_IWOTH)

    def validate_executor_protected_chain(
        directory: Path,
        validated_directories: set[Path],
    ) -> None:
        if not directory.is_absolute():
            raise OSError
        for current in reversed((directory, *directory.parents)):
            if current in validated_directories:
                continue
            metadata = canonical_directory_metadata(current)
            if os.name == "posix":
                owner_allowed = metadata.st_uid in {0, executor_uid}
                shared_writable = bool(metadata.st_mode & (stat.S_IWGRP | stat.S_IWOTH))
                sticky = bool(metadata.st_mode & stat.S_ISVTX)
                if not owner_allowed or (shared_writable and not sticky):
                    raise OSError
            validated_directories.add(current)

    for module in (
        candidate_control,
        local_io_control,
        management_runtime_control,
        planning_control,
        state_store_control,
    ):
        monkeypatch.setattr(module, "_is_root_exclusive_entry", is_executor_exclusive)
    for module in (local_io_control, planning_control):
        monkeypatch.setattr(
            module,
            "_validate_root_exclusive_directory_chain",
            validate_executor_protected_chain,
        )
    for module in (planning_control, management_runtime_control):
        monkeypatch.setattr(module, "_validate_root_protected_directory_chain", validate_executor_protected_chain)
    return validate_executor_protected_chain


def diagnostic_code(
    error: pytest.ExceptionInfo[DeploymentControlError],
) -> str:
    """返回 pytest 捕获控制错误的首个稳定诊断码。

    参数:
        error（pytest.ExceptionInfo[DeploymentControlError]）表示捕获的部署控制异常。

    返回:
        str: 异常按顺序登记的首个稳定诊断码。
    """

    return error.value.diagnostics[0].code


def promotion_plan_fields(deployment_root: Path | None = None) -> dict[str, object]:
    """返回合成当前正式执行器必须冻结的运维字段闭集。

    返回:
        dict[str, object]: 首次安装与观察期的最小合同字段。
    """

    from agent_contracts.deployment.instance import DeploymentInstanceIdentity

    return {
        **({"instance": {"instance_id": DeploymentInstanceIdentity(deployment_root).instance_id,
                          "command_name": "lyfk-test", "network_cidr": "172.30.0.0/24"}}
           if deployment_root is not None else {}),
        "schema": PLAN_SCHEMA,
        "mode": "candidate",
        "deployment_kind": "install",
        "production_storage": {"generation_ref": "production-data", "instance_ref": "production-instance"},
        "inputs": {
            "public_surface_policy_digest": "0" * 64,
            "protected_instances_digest": "2" * 64,
            **({"instance_binding_digest": "1" * 64} if deployment_root is not None else {}),
        },
        "observation": {
            "duration_seconds": 900,
            "checkpoints_seconds": [300, 900],
        },
    }


def promotion_plan_document(plan_id: str | None = None) -> dict[str, object]:
    """构造供正式执行器单元测试使用的最小完整当前 plan。

    参数:
        plan_id（str | None）表示可选的安全计划引用；为空时使用固定合成值。

    返回:
        dict[str, object]: 包含计划身份与正式运维合同的独立文档。
    """

    return {
        **promotion_plan_fields(),
        "plan_id": plan_id or "a" * PLAN_ID_HEX_LENGTH,
    }


def promotion_readiness_receipt(
) -> dict[str, object]:
    """构造通过空库检查的合成安装资格回执。

    返回:
        dict[str, object]: 字段闭合且可按测试场景覆盖的 readiness 回执。
    """

    return {
        "schema": PROMOTION_READINESS_SCHEMA,
        "deployment_kind": "install",
        "status": "ready",
        "checked_at": "2026-07-28T00:00:00+00:00",
        "plan_digest": "0" * 64,
        "candidate_digest": "1" * 64,
        "candidate_verification": {
            "mode": "in_image_deterministic",
            "external_dependencies_contacted": False,
            "receipt_sha256": "5" * 64,
            "tool_catalog_version": TOOL_CATALOG_VERSION,
            "tool_catalog_hash": "6" * 64,
            "supported_tool_count": 11,
            "supported_sha256": "7" * 64,
            "active_tool_count": 11,
            "active_sha256": "8" * 64,
        },
        "storage": {"revision": 0, "phase": "absent"},
        "warning_codes": [],
    }


@functools.cache
def plan_source_files() -> tuple[str, ...]:
    """返回合成 Git 清单中的真实构建配方、发布契约和环境模板路径。"""

    files = set(DEPLOYMENT_BUILD_RECIPE_SPEC.input_paths(DEPLOYMENT_IMAGE_SPECS, DEPLOYMENT_RELEASE_INPUT_SPECS))
    files.update(spec.relative_path for spec in DEPLOYMENT_RELEASE_INPUT_SPECS)
    template = DeploymentReleaseLayout(REPOSITORY_ROOT).environment_template
    files.add(template.relative_to(REPOSITORY_ROOT).as_posix())
    return tuple(sorted(files))


class PlanRunner:
    """为只读 plan 提供冻结 Git、Docker 网络和宿主路由证据。"""

    def __init__(self, *, source_root: Path = REPOSITORY_ROOT) -> None:
        """将合成 Git 身份和发布输入清单绑定到指定源码根。"""

        self.source_root = source_root

    @property
    def control_environment(self) -> Mapping[str, str]:
        """返回测试固定的 PATH、UTF-8 locale 与本地 Docker context。"""

        return TEST_CONTROL_ENVIRONMENT

    def run(
        self,
        args: Sequence[str],
        *,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        check: bool = True,
        execution_policy: CommandExecutionPolicy | None = None,
    ) -> CompletedCommand:
        """按命令返回发布输入清单、镜像网络或宿主状态的合成证据。"""

        _ = (cwd, env, check, execution_policy)
        command = tuple(args)
        git_prefix = ("git", "--no-optional-locks", "-C", str(self.source_root))
        if command[:5] in {(*git_prefix, "status"), (*git_prefix, "config")}:
            stdout = ""
        elif command == (*git_prefix, "rev-parse", "--show-toplevel"):
            stdout = f"{self.source_root}\n"
        elif command[:5] == (*git_prefix, "rev-parse"):
            stdout = f"{SYNTHETIC_GIT_COMMIT}\n"
        elif command[:5] == (*git_prefix, "show"):
            stdout = f"{SYNTHETIC_BUILD_TIME}\n"
        elif command[:5] == (*git_prefix, "ls-files"):
            prefix = "H " if "-v" in command else ""
            stdout = "".join(f"{prefix}{name}\0" for name in plan_source_files())
        elif command[:3] in {
            ("docker", "network", "ls"),
            ("docker", "container", "ls"),
        }:
            stdout = ""
        elif command[:3] == ("systemctl", "show", "--property=LoadState"):
            stdout = "LoadState=not-found\n"
        elif command == _HOST_IPV4_ROUTE_QUERY:
            stdout = "[]"
        else:
            raise AssertionError(command)
        return CompletedCommand(command, 0, stdout, "")


class StaticCommandRunner:
    """按完整命令返回登记结果并记录全部无 shell 调用。"""

    def __init__(
        self,
        results: Mapping[tuple[str, ...], CompletedCommand],
        *,
        fallback: CompletedCommand | None = None,
    ) -> None:
        """保存完整命令的精确结果映射；只有显式提供 fallback 才接受未登记命令。"""

        self.results = dict(results)
        self.fallback = fallback
        self.commands: list[tuple[str, ...]] = []
        self.working_directories: list[Path | None] = []
        self.environments: list[Mapping[str, str] | None] = []
        self.execution_policies: list[CommandExecutionPolicy | None] = []

    @property
    def control_environment(self) -> Mapping[str, str]:
        """返回测试固定的 PATH、UTF-8 locale 与本地 Docker context。"""

        return TEST_CONTROL_ENVIRONMENT

    def run(
        self,
        args: Sequence[str],
        *,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        check: bool = True,
        execution_policy: CommandExecutionPolicy | None = None,
    ) -> CompletedCommand:
        """记录命令、目录、环境和执行策略，返回登记结果或绑定当前命令的显式回退；不按 check 抛错。"""

        del check
        command = tuple(args)
        self.commands.append(command)
        self.working_directories.append(cwd)
        self.environments.append(env)
        self.execution_policies.append(execution_policy)
        result = self.results.get(command)
        if result is not None:
            return result
        if self.fallback is not None:
            return CompletedCommand(
                command,
                self.fallback.returncode,
                self.fallback.stdout,
                self.fallback.stderr,
            )
        raise AssertionError(command)


@functools.cache
def plan_source_snapshot() -> tuple[str, str, str, tuple[str, ...]]:
    """使用真实发布输入的文件摘要与合成提交身份构造计划快照。"""

    files = plan_source_files()
    digest = deployment_file_tree_digest([
        (name, hashlib.sha256((REPOSITORY_ROOT / name).read_bytes()).hexdigest()) for name in files
    ])
    return SYNTHETIC_GIT_COMMIT, SYNTHETIC_BUILD_TIME, digest, files


@contextmanager
def synthetic_root_ownership() -> Iterator[None]:
    """在非 owner 专项测试内隔离 CI 检出目录的实际 POSIX 身份。

    返回:
        Iterator[None]: 同时替换各叶模块实际消费的源码根、受控目录链和端点绑定边界。
    """

    with ExitStack() as stack:
        for module in (
            candidate_control,
            local_io_control,
            planning_control,
            state_store_control,
        ):
            stack.enter_context(
                patch.object(module, "_is_root_exclusive_entry", lambda _metadata: True),
            )
        for module in (local_io_control, planning_control):
            stack.enter_context(
                patch.object(
                    module,
                    "_validate_root_exclusive_directory_chain",
                    lambda *_args: None,
                ),
            )
        stack.enter_context(
            patch.object(
                planning_control,
                "_validate_root_protected_directory_chain",
                lambda *_args: None,
            ),
        )
        for module in (planning_control, promotion_control):
            stack.enter_context(
                patch.object(
                    module,
                    "assert_public_endpoint_bindable",
                    lambda _exposure: None,
                ),
            )
        yield


def profile_values(tmp_path: Path) -> dict[str, str]:
    """构造目录互不嵌套的最小稀疏 Profile。

    参数:
        tmp_path（Path）表示当前测试独占的临时目录。

    返回:
        dict[str, str]: 从中央输入规格派生的最小必填 Profile。
    """

    roots_parent = tmp_path.parent
    suffix = tmp_path.name
    roles = deployment_input_specs_by_role()
    protected_instances_file = tmp_path / "protected-instances.json"
    protected_instances_file.parent.mkdir(parents=True, exist_ok=True)
    protected_instances_file.write_text('{"schema":"lyraflockProtectedInstances/v1","instances":[]}', encoding="utf-8")
    values = {
        roles["profile_schema"].name: DEPLOYMENT_PROFILE_SCHEMA,
        roles["deployment_root"].name: str(roots_parent / f"{suffix}-deployments"),
        roles["command_name"].name: "lyfk-test",
        roles["network_cidr"].name: "172.30.0.0/24",
        roles["instance_root"].name: str(roots_parent / f"{suffix}-instance"),
        roles["secret_root"].name: str(roots_parent / f"{suffix}-secrets"),
        roles["edge_tls_root"].name: str(roots_parent / f"{suffix}-tls"),
        roles["plugin_configuration_file"].name: str(roots_parent / f"{suffix}-plugins" / "plugins.json"),
        roles["protected_instances_file"].name: str(protected_instances_file),
        roles["knowledge_installation"].name: str(roots_parent / f"{suffix}-knowledge.json"),
    }
    examples = {
        "public_bindings": '[{"bind_ipv4":"192.0.2.10","port":19081}]',
        "ipv4": str(ipaddress.IPv4Address("192.0.2.10")),
        "port": "19081",
        "ipv4_networks": f"{ipaddress.IPv4Address('198.51.100.20')}/32",
    }
    for spec in DEPLOYMENT_INPUT_SPECS:
        if spec.exposure == "profile" and spec.required and spec.name not in values:
            values[spec.name] = examples[spec.value_kind]
    return values


def write_env(path: Path, values: Mapping[str, str]) -> None:
    """以稳定顺序写入测试专用 env 文件。

    参数:
        path（Path）表示 pytest 临时目录内的目标文件。
        values（Mapping[str, str]）表示不包含换行的测试环境映射。
    """

    path.write_text(
        "".join(f"{key}={value}\n" for key, value in sorted(values.items())),
        encoding="utf-8",
        newline="\n",
    )


def write_edge_public_identity(
    profile: Mapping[str, str],
    *,
    public_ipv4: str = "198.51.100.30",
) -> Path:
    """物化测试 Profile 引用、但不会注入业务环境的公共身份文档。

    参数:
        profile（Mapping[str, str]）表示包含 TLS 根的最小测试 Profile。
        public_ipv4（str）表示测试场景登记的外部调用 IPv4。

    返回:
        Path: 已按中央文件 mode 写入的身份文档路径。
    """

    roles = deployment_input_specs_by_role()
    root = Path(profile[roles["edge_tls_root"].name])
    root.mkdir(parents=True, exist_ok=True)
    binding = DEPLOYMENT_EDGE_PUBLIC_IDENTITY_BINDING
    path = root / binding.canonical_file_name
    if path.exists():
        path.chmod(0o600)
    path.write_bytes(render_edge_public_identity(EdgePublicIdentityDocument(public_ipv4s=(public_ipv4,))))
    path.chmod(binding.mode)
    return path


def create_managed_layout(layout: DeploymentLayout) -> None:
    """按 DeploymentLayout 当前投影建立测试控制目录。

    参数:
        layout（DeploymentLayout）表示 pytest 临时根下的受控目录投影。
    """

    for path in layout.managed_directories():
        path.mkdir(mode=0o700, parents=True, exist_ok=True)


def build_candidate_context(
    tmp_path: Path,
    *,
    materialize_layout: bool = False,
    materialize_release_contracts: bool = True,
) -> DeploymentPlanContext:
    """用发布输入快照构造候选上下文，并按需创建控制目录。

    构造器读取发布声明的解释器身份；宿主版本是否匹配由专门运行时用例断言。

    参数:
        tmp_path（Path）表示当前测试独占的临时目录。
        materialize_layout（bool）表示是否建立执行 journal 所需的控制目录。
        materialize_release_contracts（bool）表示是否为直接调用镜像命令的测试预置 release 合同；
            快照生命周期测试必须保持为假。

    返回:
        DeploymentPlanContext: 使用真实发布输入和合成 Git 身份的候选上下文。
    """

    profile_path = tmp_path / "profile.env"
    values = profile_values(tmp_path)
    write_env(profile_path, values)
    write_edge_public_identity(values)
    with (
        patch.object(planning_control, "validate_control_python_runtime", load_python_runtime_requirement),
        patch.object(protected_instances_control, "read_trusted_root_regular_v1", read_test_protection_file),
        patch.object(
            planning_control,
            "source_snapshot",
            return_value=plan_source_snapshot(),
        ),
        patch.object(planning_control, "active_release_path", return_value=None),
        patch.object(planning_control, "active_storage_binding", return_value=None),
        patch.object(planning_control, "require_install_baseline_absent", return_value=None),
        patch.object(planning_control, "assert_public_endpoint_bindable", return_value=None),
        patch.object(planning_control, "capture_knowledge_query_binding",
                     return_value=synthetic_knowledge_query_binding()),
    ):
        context = build_plan(
            profile_path=profile_path,
            source_root=REPOSITORY_ROOT,
            mode="candidate",
            runner=PlanRunner(),
        )
    if materialize_layout:
        create_managed_layout(context.deployment_layout)
    if materialize_release_contracts:
        materialize_runtime_module_contracts(context.release_root)
    return context


def promotion_executor(
    tmp_path: Path,
    run: dict[str, Any],
    *,
    layout: DeploymentLayout | None = None,
    plan: Mapping[str, Any] | None = None,
    plan_id: str | None = None,
    run_path: Path | None = None,
    runner: CommandRunner | None = None,
    monotonic: Callable[[], float] | None = None,
    sleep: Callable[[float], None] | None = None,
    stub_cleanup_verification: bool = True,
) -> PromotionExecutor:
    """以闭合默认对象构造正式执行器，让测试只声明差异输入。

    参数:
        tmp_path（Path）表示当前测试独占的临时目录。
        run（dict[str, Any]）表示测试直接观察的 run journal。
        layout（DeploymentLayout | None）表示可选的受控目录投影。
        plan（Mapping[str, Any] | None）表示可选的完整计划。
        plan_id（str | None）表示未传完整计划时使用的安全引用。
        run_path（Path | None）表示可选 journal 路径。
        runner（CommandRunner | None）表示可选命令替身。
        monotonic（Callable[[], float] | None）表示可选确定性单调时钟。
        sleep（Callable[[float], None] | None）表示可选无等待睡眠替身。
        stub_cleanup_verification（bool）表示是否禁用由专属恢复测试覆盖的真实边缘复核。

    返回:
        PromotionExecutor: 使用闭合默认依赖的正式执行器。
    """

    selected_layout = layout or DeploymentLayout(tmp_path / "deployment")
    selected_plan_id = plan_id or str(run.get("plan_id", "a" * PLAN_ID_HEX_LENGTH))
    selected_plan = plan if plan is not None else promotion_plan_document(selected_plan_id)
    policy = load_release_runtime_policy(REPOSITORY_ROOT)
    candidate_phase_names = [phase.name for phase in candidate_control.CANDIDATE_PHASES]
    run.setdefault("plan_id", selected_plan_id)
    run.setdefault("completed_phases", candidate_phase_names)
    run.setdefault("inflight_phase", None)
    run.setdefault(
        "phase_evidence",
        {name: {"synthetic": True} for name in candidate_phase_names},
    )
    run.setdefault(
        "image_ids",
        {
            role: f"sha256:{index:064x}"
            for index, role in enumerate(deployment_image_specs_by_role(), start=1)
        },
    )
    phase_names = tuple(phase.name for phase in promotion_control.PROMOTION_PHASES)
    completed = run.get("promotion_completed_phases")
    run.setdefault("promotion_completed_phases", [])
    run.setdefault("promotion_phase_evidence", {})
    run.setdefault("promotion_inflight_phase", None)
    run.setdefault("promotion_rollback_inflight_phase", None)
    inferred_attempted = len(completed) if isinstance(completed, list) else 0
    for cursor_key in ("promotion_inflight_phase", "promotion_rollback_inflight_phase"):
        cursor = run.get(cursor_key)
        if isinstance(cursor, str) and cursor in phase_names:
            inferred_attempted = max(inferred_attempted, phase_names.index(cursor) + 1)
    run.setdefault(
        "promotion_stage_deadlines_seconds",
        {
            phase.name: phase.timeout_seconds
            for phase in promotion_control.PROMOTION_PHASES[:inferred_attempted]
        },
    )
    executor = PromotionExecutor(
        plan=selected_plan,
        layout=selected_layout,
        run=run,
        run_path=run_path or selected_layout.run_file(selected_plan_id),
        new_release=tmp_path / "new",
        new_policy=policy,
        production_environment={},
        edge_public_identity_ipv4s=("198.51.100.30",),
        edge_public_identity_root=None,
        verified_image_ids={},
        runner=runner if runner is not None else PlanRunner(),
        monotonic=monotonic if monotonic is not None else time.monotonic,
        sleep=sleep if sleep is not None else time.sleep,
    )
    # 故障注入替身：合成阶段图没有知识安装或宿主锁；实际绑定与互斥由知识部署测试覆盖。
    executor._application_transition = contextlib.nullcontext  # type: ignore[method-assign,assignment]
    materialize_runtime_module_contracts(executor.new_release)
    if stub_cleanup_verification:
        # 故障注入替身：通用阶段图夹具不执行由专属 inverse 测试覆盖的真实边缘复核。
        executor._verify_install_cleanup = lambda: None  # type: ignore[method-assign]
    return executor
