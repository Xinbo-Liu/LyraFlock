"""安装隔离知识实例及运行制品；统一入口初始化或验证数据库目录。"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
import secrets
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlsplit

from agent_contracts.deployment.clamav import CLAMAV_ENGINE_UNITS_V1
from agent_contracts.deployment.knowledge_instance import KnowledgeInstanceResourcesV1
from agent_contracts.deployment.python_runtime import PythonRuntimeContractError, require_current_python_runtime
from agent_contracts.deployment.runtime_layout import (
    CONTAINER_SECRET_ROOT_PATH,
    HOST_CONTROL_SECURE_PATH_V1,
    HOST_DOCKER_EXECUTABLE_PATH,
    HOST_IP_EXECUTABLE_PATH,
    HOST_NVIDIA_CTK_EXECUTABLE_PATH,
    HOST_SYSTEMCTL_EXECUTABLE_PATH,
    ISOLATED_KNOWLEDGE_RUN_LABEL,
    KNOWLEDGE_CANDIDATE_LOCK_PATH,
    KNOWLEDGE_EMBEDDING_INSTANCE_PATH,
    KNOWLEDGE_HOST_PYTHON_ROOT_PATH,
    KNOWLEDGE_HOST_PYTHON_STDLIB_ARCHIVE_PATH,
    KNOWLEDGE_LIBEXEC_ROOT_PATH,
    KNOWLEDGE_MAINTENANCE_UID_V1,
    KNOWLEDGE_PERSISTENT_SERVICE_UNITS_V1,
    KNOWLEDGE_RUNTIME_ROOT_PATH,
    KNOWLEDGE_SERVICE_GID_V1,
    KNOWLEDGE_STORAGE_CAPACITY_PATH,
    KNOWLEDGE_VERSION_MANIFEST_SOURCE_PATH,
    SYSTEMD_CONFIG_ROOT_PATH,
    SYSTEMD_UNIT_ROOT_PATH,
    WORKBENCH_JOURNAL_CONFIG,
)
from agent_contracts.deployment.runtime_layout import (
    WORKBENCH_MANAGED_FILE_HEADER as _MANAGED,
)
from agent_contracts.foundation.strict_json import loads_strict_json
from agent_contracts.knowledge.primitives import canonical_json_bytes_v1, require_uuidv7_v1
from deploy.application_identity import ApplicationAccountPlan
from deploy.knowledge_base import KnowledgeInstallationError as KnowledgeInstallationError
from deploy.knowledge_base import installation_path as _path
from deploy.knowledge_base.embedding import CPU_COMPONENT, CPU_IMAGE, CPU_MANIFEST, bind_embedding
from deploy.knowledge_base.install_support import (
    RuntimeCandidateIdentity,
    ensure_directory,
    read_install_json,
    run_install_command,
    write_install_file,
)
from deploy.knowledge_base.postgres_init_profile_artifact import (
    install_postgres_init_profile_artifacts_v1,
    verify_postgres_init_profile_artifacts_v1,
)
from deploy.protected_instances import check_protected_instances
from host_filesystem.file_identity import same_single_link_regular_file_v1
from host_filesystem.trusted_posix_path import (
    open_trusted_root_parent_v1,
    read_trusted_root_regular_v1,
)
from knowledge_base.adapters.embedding_profile import EmbeddingProfileV1, packaged_embedding_profile_v1
from knowledge_base.adapters.execution.deployment_paths import bind_isolated_deployment_paths_v1
from knowledge_base.adapters.postgres.init_profile import postgres_hba_policy_bytes_v1
from knowledge_base.adapters.query.tokenizer_runtime_binding import tokenizer_binding_from_candidate_v1
from knowledge_base.domain.execution.service_endpoints import KnowledgeServiceEndpointsV1
from knowledge_base.domain.execution.storage_capacity import StorageCapacityProfileV1
from scripts.common.candidate_wheel import (
    CandidateWheel,
    decode_candidate_object,
    read_candidate_wheel,
    read_stable_bytes,
)
from scripts.common.install_arguments import parse_install_arguments
from scripts.common.install_source_identity import (
    git_hidden_entries_match_commit,
    verify_git_source_metadata,
    wheel_source_git_exclusions,
)
from scripts.common.python_layout import (
    RepositoryPackage,
    parse_repository_layout_declarations,
    repository_package_source_path,
)
from scripts.common.source_archive import is_source_archive, verify_source_archive

_LABEL = ISOLATED_KNOWLEDGE_RUN_LABEL
_PURPOSE = "lyraflock-workbench-kb-v010"
_EMBEDDING = packaged_embedding_profile_v1()
_IMAGE_COMPONENTS = ("postgresql-control-18.6", "qdrant-retrieval-1.20.0", _EMBEDDING.runtime_component)
_ROLES = ("backup_reader", "control_service", "import_build_service", "migrator", "query_reader")
_POSTGRES_DATA_TARGET = "/var/lib/postgresql/18/docker"
_POSTGRES_TMPFS = "/tmp:rw,nodev,nosuid,noexec,uid=999,gid=999,mode=0700,size=64m"
_PG_OPTIONS = (
    "max_connections",
    "superuser_reserved_connections",
    "reserved_connections",
    "max_wal_senders",
    "shared_buffers",
    "effective_cache_size",
    "work_mem",
    "maintenance_work_mem",
    "max_wal_size",
    "archive_mode",
    "wal_keep_size",
    "wal_recycle",
    "wal_init_zero",
    "timezone",
)


def _trusted_source_metadata(metadata: os.stat_result, *, directory: bool) -> bool:
    """只接受 root 独占写入的普通源码文件或目录。"""

    return (
        metadata.st_uid == 0
        and not metadata.st_mode & 0o022
        and (stat.S_ISDIR(metadata.st_mode) if directory else stat.S_ISREG(metadata.st_mode))
    )


def _verify_source_tree(root: Path) -> tuple[RepositoryPackage, ...]:
    """稳定读入布局并核其源码树及父链，拒绝非 root 可改写的角色代码。"""

    for directory in (root, *root.parents):
        try:
            metadata = directory.lstat()
        except OSError as error:
            raise KnowledgeInstallationError("installation_source_tree_untrusted") from error
        if not _trusted_source_metadata(metadata, directory=True):
            raise KnowledgeInstallationError("installation_source_tree_untrusted")

    # 根级对象可影响布局及 Python 导入，须在读取身份前受同一权限约束。
    try:
        with os.scandir(root) as children:
            for child in children:
                info = child.stat(follow_symlinks=False)
                if not (
                    _trusted_source_metadata(info, directory=True) or _trusted_source_metadata(info, directory=False)
                ):
                    raise KnowledgeInstallationError("installation_source_tree_untrusted")
    except OSError as error:
        raise KnowledgeInstallationError("installation_source_tree_untrusted") from error

    try:
        packages = parse_repository_layout_declarations(read_stable_bytes(root / "pyproject.toml").decode("utf-8"))
        source_directories = tuple(
            root / repository_package_source_path(name, packages) for name in ("deploy", "scripts")
        )
    except (OSError, ValueError) as error:
        raise KnowledgeInstallationError("installation_source_identity_unavailable") from error
    # 声明根可以位于深目录；导入经过的中间父目录同样不能被非 root 改写或替换。
    for source in source_directories:
        for directory in source.parents:
            if directory == root:
                break
            try:
                if not _trusted_source_metadata(directory.lstat(), directory=True):
                    raise KnowledgeInstallationError("installation_source_tree_untrusted")
            except OSError as error:
                raise KnowledgeInstallationError("installation_source_tree_untrusted") from error
    pending = list(source_directories)
    while pending:
        directory = pending.pop()
        try:
            metadata = directory.lstat()
            if not _trusted_source_metadata(metadata, directory=True):
                raise KnowledgeInstallationError("installation_source_tree_untrusted")
            with os.scandir(directory) as children:
                for child in children:
                    entry = Path(child.path)
                    info = child.stat(follow_symlinks=False)
                    if _trusted_source_metadata(info, directory=True):
                        pending.append(entry)
                    elif not _trusted_source_metadata(info, directory=False):
                        raise KnowledgeInstallationError("installation_source_tree_untrusted")
        except OSError as error:
            raise KnowledgeInstallationError("installation_source_tree_untrusted") from error
    return packages


def _verify_install_source(root: Path, source_commit: str) -> None:
    """在安装写入前核对当前检出的可执行源码身份与干净提交。"""

    packages = _verify_source_tree(root)
    expected_source = root / repository_package_source_path("deploy", packages) / "knowledge_base/install_linux.py"
    if Path(__file__).resolve() != expected_source:
        raise KnowledgeInstallationError("installation_source_checkout_mismatch")

    environment = {
        "PATH": HOST_CONTROL_SECURE_PATH_V1,
        "HOME": "/nonexistent",
        "LC_ALL": "C",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_TERMINAL_PROMPT": "0",
    }

    def read_git(arguments: tuple[str, ...]) -> str:
        """按 UTF-8 解码 Git 原始输出，保留配置路径中的 CR、TAB 与 NUL 分隔符。"""
        completed = subprocess.run(
            ("git", "-c", "core.fsmonitor=false", "-C", str(root), *arguments),
            env=environment, capture_output=True, timeout=20, check=False,
        )
        if completed.returncode:
            raise KnowledgeInstallationError("installation_source_identity_unavailable")
        return completed.stdout.decode("utf-8")

    validated_parents = {root, *root.parents}

    def require_git_path(path: Path) -> None:
        """Git 外部引用也遵循安装源码的 root 独占策略；同次检查复用已核父链。"""
        if not _trusted_source_metadata(path.lstat(), directory=path.is_dir()):
            raise KnowledgeInstallationError("installation_source_tree_untrusted")
        for parent in path.parents:
            if parent in validated_parents:
                break
            if not _trusted_source_metadata(parent.lstat(), directory=True):
                raise KnowledgeInstallationError("installation_source_tree_untrusted")
            validated_parents.add(parent)

    try:
        if is_source_archive(root):
            if verify_source_archive(root, require=require_git_path).commit != source_commit:
                raise KnowledgeInstallationError("installation_source_revision_mismatch")
            return
        source_exclusions = wheel_source_git_exclusions([
            {"source_path": package.source_path, "distribution": package.distribution} for package in packages
        ])
        verify_git_source_metadata(
            root, require_trusted_path=require_git_path, read_git=read_git, require_local_directory=True,
        )
        revision = read_git(("rev-parse", "HEAD")).strip()
        if revision != source_commit:
            raise KnowledgeInstallationError("installation_source_revision_mismatch")
        status = read_git(("status", "--porcelain=v1", "--untracked-files=all", "--", ".", *source_exclusions)).strip()
        if status or not git_hidden_entries_match_commit(
            root, revision, read_git=read_git, exclusions=source_exclusions,
        ):
            raise KnowledgeInstallationError("installation_source_checkout_dirty")
    except (OSError, ValueError, KeyError, subprocess.TimeoutExpired) as error:
        raise KnowledgeInstallationError("installation_source_identity_unavailable") from error


def _service_mounts_match(
    image: dict[str, Any], mounts: object, *, binds: set[tuple[str, str, bool]], tmpfs: set[str],
) -> bool:
    """核对精确 bind 和 tmpfs，并仅保留锁定镜像声明且未被显式挂载覆盖的本地匿名卷。"""
    if not isinstance(mounts, list) or not all(isinstance(mount, dict) for mount in mounts):
        return False
    destinations = [mount.get("Destination") for mount in mounts]
    if any(not isinstance(destination, str) for destination in destinations):
        return False
    if len(destinations) != len(set(destinations)):
        return False
    expected_volumes = set(image["Config"].get("Volumes") or {}) - {target for _, target, _ in binds} - tmpfs
    actual_binds = {
        (mount.get("Source"), mount.get("Destination"), mount.get("RW"))
        for mount in mounts if mount.get("Type") == "bind"
    }
    volumes = [mount for mount in mounts if mount.get("Type") == "volume"]
    return (
        actual_binds == binds
        and {mount["Destination"] for mount in volumes} == expected_volumes
        and all(mount.get("Driver") == "local" and mount.get("RW") is True for mount in volumes)
        and all(
            mount.get("Type") in {"bind", "volume"}
            or (mount.get("Type") == "tmpfs" and mount["Destination"] in tmpfs and mount.get("RW") is True)
            for mount in mounts
        )
    )


def _persistent_service_unit(code: str) -> str:
    """从中央部署登记解析持久服务 unit，未知 code 失败关闭。"""

    matches = tuple(
        unit for registered_code, unit in (*KNOWLEDGE_PERSISTENT_SERVICE_UNITS_V1, *CLAMAV_ENGINE_UNITS_V1)
        if registered_code == code
    )
    if len(matches) != 1:
        raise KnowledgeInstallationError("installation_service_code_invalid")
    return matches[0]


@dataclass(frozen=True, slots=True)
class KnowledgeInstallation:
    """环境输入只提供路径、实例和已构建镜像位置；版本、地址和资源限制仍取自既有定义。"""

    source_root: Path
    isolated_root: Path
    run_ref: str
    source_commit: str
    image_references: dict[str, str]
    project_build_manifest: Path
    embedding_model_root: Path
    embedding_gpu_uuid: str | None
    instance_resources: KnowledgeInstanceResourcesV1
    runtime_candidate_identity: RuntimeCandidateIdentity | None = None
    storage_capacity_profile: StorageCapacityProfileV1 = StorageCapacityProfileV1.PRODUCTION
    protected_instances_file: Path | None = None
    protected_instances_digest: str | None = None
    external_embedding: dict[str, Any] | None = None

    @property
    def embedding_image(self) -> str | None:
        """只有本机负责服务端时才选择和校验镜像。"""
        if self.external_embedding is not None:
            return None
        return CPU_COMPONENT if self.embedding_gpu_uuid is None else _EMBEDDING.runtime_component

    @classmethod
    def read(cls, path: Path) -> KnowledgeInstallation:
        """加载 root 安装文件，不接受 Web 请求指定目录、GPU 或镜像。"""
        return cls.from_object(read_install_json(path, 32768))

    @classmethod
    def from_object(cls, document: dict[str, Any]) -> KnowledgeInstallation:
        """严格校验首装输入和实例资源。"""
        value = dict(document)
        value.setdefault("storage_capacity_profile", StorageCapacityProfileV1.PRODUCTION.value)
        value.setdefault("protected_instances_digest", None)
        external = value.setdefault("external_embedding", None)
        if set(value) != set(cls.__dataclass_fields__):
            raise KnowledgeInstallationError("installation_fields_invalid")
        value["instance_resources"] = KnowledgeInstanceResourcesV1.from_object(value["instance_resources"])
        try:
            value["storage_capacity_profile"] = StorageCapacityProfileV1.from_installation_value(
                value["storage_capacity_profile"],
            )
        except (TypeError, ValueError):
            raise KnowledgeInstallationError("installation_storage_capacity_profile_invalid") from None
        for key in ("source_root", "isolated_root", "embedding_model_root", "project_build_manifest",
                    "protected_instances_file"):
            value[key] = _path(value[key])
        if value["protected_instances_digest"] is not None and (
            not isinstance(value["protected_instances_digest"], str)
            or re.fullmatch(r"[0-9a-f]{64}", value["protected_instances_digest"]) is None
        ):
            raise KnowledgeInstallationError("installation_protected_instances_digest_invalid")
        require_uuidv7_v1(value["run_ref"], field_name="run_ref")
        if (
            not isinstance(value["source_commit"], str)
            or re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", value["source_commit"]) is None
        ):
            raise KnowledgeInstallationError("installation_source_commit_invalid")
        identity = value["runtime_candidate_identity"]
        value["runtime_candidate_identity"] = (
            None if identity is None else RuntimeCandidateIdentity.from_object(identity)
        )
        if value["embedding_gpu_uuid"] is not None and (
            not isinstance(value["embedding_gpu_uuid"], str)
            or re.fullmatch(r"GPU-[0-9a-f-]{36}", value["embedding_gpu_uuid"]) is None
        ):
            raise KnowledgeInstallationError("installation_gpu_identity_invalid")
        images = value["image_references"]
        if external is not None and (not isinstance(external, dict) or value["embedding_gpu_uuid"] is not None):
            raise KnowledgeInstallationError("installation_embedding_external_invalid")
        inputs = cls(**value)
        expected = {*_IMAGE_COMPONENTS, "project-service"} - {_EMBEDDING.runtime_component}
        if inputs.embedding_image is not None:
            expected.add(inputs.embedding_image)
        if not isinstance(images, dict) or set(images) != expected:
            raise KnowledgeInstallationError("installation_image_inventory_invalid")
        if any(
            not isinstance(ref, str) or re.fullmatch(r"[A-Za-z0-9./:_-]+@sha256:[0-9a-f]{64}", ref) is None
            for ref in images.values()
        ):
            raise KnowledgeInstallationError("installation_image_reference_invalid")
        root, source, model = value["isolated_root"], value["source_root"], value["embedding_model_root"]
        if len(root.parts) < 3 or any(
            root.is_relative_to(other) or other.is_relative_to(root) for other in (source, model)
        ):
            raise KnowledgeInstallationError("installation_data_root_not_isolated")
        return inputs

    @classmethod
    def read_installed(cls, path: Path) -> KnowledgeInstallation:
        """读取含当前 wheel 身份的已安装记录。"""
        inputs = cls.read(path)
        if inputs.runtime_candidate_identity is None:
            raise KnowledgeInstallationError("installation_runtime_candidate_identity_required")
        return inputs

    @property
    def run_root(self) -> Path:
        """所有持久数据和安装记录由同一实例引用定位。"""
        return self.isolated_root / "runs" / self.run_ref


def _managed_job_creation_arguments(name: str, run_ref: str) -> tuple[str, ...]:
    """返回知识安装一次性作业共用的受管身份和容器最小权限参数。"""
    if (
        not isinstance(name, str)
        or not name
        or not isinstance(run_ref, str)
        or not run_ref
        or any(value in name + run_ref for value in ("\x00", "\n", "\r"))
    ):
        raise KnowledgeInstallationError("installation_job_identity_invalid")
    return (
        "--name",
        name,
        "--label",
        _LABEL + "=" + run_ref,
        "--read-only",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--init",
        "--cpus",
        "1",
        "--memory",
        "4g",
        "--pids-limit",
        "256",
    )


def prepare_data_service_inputs(
    config: Path, endpoints: KnowledgeServiceEndpointsV1, *, baseline: str,
) -> None:
    """建立此数据节点的认证材料并按实际网络生成 HBA，现有口令沿用原文件。"""
    init = ensure_directory(config / "postgres-init", mode=0o755)
    profiles = init / "endpoint-profiles"
    if not profiles.exists():
        with tempfile.TemporaryDirectory(dir=init) as staging:
            candidate_profiles = Path(staging) / profiles.name
            install_postgres_init_profile_artifacts_v1(candidate_profiles, candidate_baseline=baseline,
                                                      endpoints=endpoints)
            candidate_profiles.rename(profiles)
    else:
        verify_postgres_init_profile_artifacts_v1(profiles, endpoints=endpoints)
        if (profiles / "candidate-baseline").read_text().strip() != baseline:
            raise KnowledgeInstallationError("installation_postgres_profile_mismatch")
    for name in ("kb-postgres-init-once", "init_roles.sql"):
        write_install_file(init / name, (Path(__file__).parent / "postgres" / name).read_bytes())
    ensure_directory(config / "secrets", mode=0o700)
    for role in _ROLES:
        path = config / "secrets" / ("postgres_" + role + "_credentials")
        if not path.exists():
            value = {
                "connect_timeout": 5,
                "dbname": "knowledge_base",
                "host": "kb-postgres",
                "port": endpoints.postgres_port,
                "sslmode": "disable",
                "user": "kb_" + role,
                "password": secrets.token_urlsafe(48),
            }
            write_install_file(path, json.dumps(value, sort_keys=True, separators=(",", ":")).encode(), mode=0o400)
    for name in ("qdrant_management_api_key", "qdrant_read_only_api_key"):
        path = config / "secrets" / name
        if not path.exists():
            write_install_file(path, secrets.token_urlsafe(48).encode(), mode=0o400)


def prepare_qdrant_mounts(
    run_root: Path, config: Path, endpoints: KnowledgeServiceEndpointsV1,
) -> list[tuple[Path, str, bool]]:
    """生成数据节点独占的卷及只读 Qdrant 配置，管理和读取使用各自的凭据。"""
    qdrant = ensure_directory(run_root / "data/lyraflock-kb/qdrant", uid=1000, gid=1000, mode=0o700)
    mounts = [
        (ensure_directory(qdrant / name, uid=1000, gid=1000, mode=0o700), "/qdrant/" + name, False)
        for name in ("storage", "snapshots", "temp")
    ]
    private_config = ensure_directory(run_root / "config/qdrant", mode=0o700) / "config.yaml"
    management = (config / "secrets/qdrant_management_api_key").read_text()
    reader = (config / "secrets/qdrant_read_only_api_key").read_text()
    yaml = (
        "telemetry_disabled: true\nservice:\n  host: 0.0.0.0\n"
        f"  http_port: {endpoints.qdrant_port}\n"
        "  grpc_port: null\n  enable_tls: false\n"
        "  jwt_rbac: true\n  api_key: "
        + json.dumps(management)
        + "\n  read_only_api_key: "
        + json.dumps(reader)
        + "\nstorage:\n  storage_path: /qdrant/storage\n"
        "  snapshots_path: /qdrant/snapshots\n  temp_path: /qdrant/temp\n"
    )
    write_install_file(private_config, yaml.encode(), uid=1000, gid=1000, mode=0o400)
    return [*mounts, (private_config, str(KNOWLEDGE_RUNTIME_ROOT_PATH / "qdrant/config.yaml"), True)]


def run_knowledge_install_job(
    name: str, *, run_ref: str, run_root: Path, image_reference: str, image_id: str,
    options: list[str], arguments: list[str],
) -> dict[str, Any]:
    """凭实例、完整镜像身份和原作业回执接续数据库准备。"""
    container = _inspect("container", name)
    if container is None:
        run_install_command(
            str(HOST_DOCKER_EXECUTABLE_PATH),
            "create",
            *_managed_job_creation_arguments(name, run_ref),
            *options,
            image_reference,
            *arguments,
        )
        container = _inspect("container", name)
    if (
        container is None
        or container["Config"]["Labels"].get(_LABEL) != run_ref
        or container["Image"] != image_id
    ):
        raise KnowledgeInstallationError("installation_job_identity_conflict")
    if container["State"]["Status"] == "created":
        log = run_root / (name + ".log")
        descriptor = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(descriptor, "wb") as output:
            try:
                subprocess.run(
                    (str(HOST_DOCKER_EXECUTABLE_PATH), "start", "--attach", container["Id"]),
                    stdout=output,
                    stderr=subprocess.STDOUT,
                    timeout=120,
                    check=False,
                )
            except subprocess.TimeoutExpired:
                raise KnowledgeInstallationError("installation_job_result_unknown:" + name) from None
        container = _inspect("container", name)
    if container is None or container["State"]["Running"]:
        raise KnowledgeInstallationError("installation_job_result_unknown:" + name)
    if container["State"]["ExitCode"] != 0:
        raise KnowledgeInstallationError("installation_job_failed:" + name)
    return container

def initialize_knowledge_postgres(
    run_root: Path, config: Path, resources: KnowledgeInstanceResourcesV1, endpoints: KnowledgeServiceEndpointsV1,
    *, job: Callable[[str, str, list[str], list[str]], dict[str, Any]],
) -> None:
    """在空卷上运行官方初始化作业，重试按同一身份确认，跨安装形态共用。"""
    data = ensure_directory(run_root / "data/lyraflock-kb/postgres", uid=999, gid=999, mode=0o700)
    name = resources.persistent_unit_prefix + "postgres-init"
    previous = _inspect("container", name)
    if (data / "PG_VERSION").exists() and previous is None:
        if (data / "PG_VERSION").read_text().strip() != "18":
            raise KnowledgeInstallationError("installation_existing_postgres_incompatible")
        return
    if any(data.iterdir()) and previous is None:
        raise KnowledgeInstallationError("installation_nonempty_database_not_erased")
    credentials = ensure_directory(run_root / "runtime/bootstrap-postgres-credentials", uid=999, gid=999, mode=0o700)
    for role in _ROLES:
        filename = "postgres_" + role + "_credentials"
        write_install_file(
            credentials / filename, (config / "secrets" / filename).read_bytes(), uid=999, gid=999, mode=0o400
        )
    container = job(
        name,
        "postgresql-control-18.6",
        [
            "--network",
            "none",
            "--user",
            "999:999",
            "--env",
            "PGDATA=/var/lib/postgresql/18/docker",
            "--env",
            "KB_POSTGRES_OPERATION_SECRET_ROOT=/run/postgres-bootstrap",
            "--env",
            "KB_POSTGRES_INIT_SQL=/usr/local/libexec/lyraflock-kb/init_roles.sql",
            "--mount",
            f"type=bind,src={data},dst=/var/lib/postgresql/18/docker",
            "--mount",
            f"type=bind,src={config / 'postgres-init'},dst={KNOWLEDGE_LIBEXEC_ROOT_PATH},readonly",
            "--mount",
            f"type=bind,src={credentials},dst={CONTAINER_SECRET_ROOT_PATH},readonly",
            "--tmpfs",
            "/tmp:rw,nodev,nosuid,noexec,uid=999,gid=999,mode=0700,size=64m",
            "--tmpfs",
            "/run/postgres-bootstrap:rw,nodev,nosuid,noexec,uid=999,gid=999,mode=0700,size=1m",
            "--entrypoint",
            "/bin/sh",
        ],
        [str(KNOWLEDGE_LIBEXEC_ROOT_PATH / "kb-postgres-init-once"), endpoints.profile.value],
    )
    run_install_command(str(HOST_DOCKER_EXECUTABLE_PATH), "rm", container["Id"])
    for role in _ROLES:
        (credentials / ("postgres_" + role + "_credentials")).unlink()
    credentials.rmdir()

def ensure_knowledge_network(
    name: str, *, run_ref: str, subnet: str, gateway: str, internal: bool, create_if_missing: bool = True,
) -> None:
    """按同一隔离属性、子网及安装归属建立或复用 Docker 网络。"""
    value = _inspect("network", name)
    if value is None:
        if not create_if_missing:
            raise KnowledgeInstallationError("installation_network_missing:" + name)
        run_install_command(
            str(HOST_DOCKER_EXECUTABLE_PATH),
            "network",
            "create",
            *(("--internal",) if internal else ()),
            "--subnet",
            subnet,
            "--gateway",
            gateway,
            "--label",
            _LABEL + "=" + run_ref,
            name,
        )
        value = _inspect("network", name)
    _require_network_identity(
        value, name=name, run_ref=run_ref, subnet=subnet, gateway=gateway, internal=internal,
    )



def _inspect(kind: str, name: str) -> dict[str, Any] | None:
    """区分对象不存在与 Docker 不可用，不把读取失败解释为空白环境。"""
    result = subprocess.run(
        (str(HOST_DOCKER_EXECUTABLE_PATH), kind, "inspect", name), capture_output=True, text=True, timeout=30
    )
    if result.returncode:
        missing = {
            f"Error response from daemon: No such {kind}: {name}",
            f"Error: No such {kind}: {name}",
            f"Error response from daemon: {kind} {name} not found",
        }
        if result.returncode == 1 and result.stderr.strip() in missing:
            return None
        raise KnowledgeInstallationError("installation_docker_inspection_failed")
    value = json.loads(result.stdout)
    if not isinstance(value, list) or len(value) != 1 or not isinstance(value[0], dict):
        raise KnowledgeInstallationError("installation_docker_inspection_invalid")
    return value[0]


def _require_network_identity(
    value: Mapping[str, Any] | None, *, name: str, run_ref: str, subnet: str, gateway: str, internal: bool,
) -> None:
    """安装和独立维护核对同一网络归属与地址配置，不从名称认领其他实例。"""
    if (
        value is None
        or value["Internal"] is not internal
        or value["Driver"] != "bridge"
        or value["EnableIPv6"] is not False
        or value["Labels"].get(_LABEL) != run_ref
        or len(value["IPAM"]["Config"]) != 1
        or value["IPAM"]["Config"][0].get("Subnet") != subnet
        or value["IPAM"]["Config"][0].get("Gateway") != gateway
        or value["IPAM"]["Config"][0].get("IPRange")
        or value["IPAM"]["Config"][0].get("AuxiliaryAddresses")
    ):
        raise KnowledgeInstallationError("installation_network_conflict:" + name)


def _require_embedding_gpu(gpu_uuid: str) -> None:
    """只读核对安装声明中的 CDI 设备，工具不可用和设备缺失均阻止安装。"""
    try:
        devices = run_install_command(str(HOST_NVIDIA_CTK_EXECUTABLE_PATH), "cdi", "list")
    except (OSError, subprocess.TimeoutExpired, KnowledgeInstallationError) as error:
        raise KnowledgeInstallationError("installation_gpu_cdi_unavailable") from error
    if "nvidia.com/gpu=" + gpu_uuid not in devices.splitlines():
        raise KnowledgeInstallationError("installation_gpu_cdi_unavailable")


class LinuxKnowledgeInstaller:
    """依次核对安装输入、准备持久服务及运行现有建库事务；重复执行不重置资料。"""

    def __init__(self, inputs: KnowledgeInstallation) -> None:
        self.inputs = inputs
        self.run_root = inputs.run_root
        self.config = self.run_root / "config/lyraflock-kb"
        self.candidate = read_install_json(inputs.source_root / "docs/knowledge_base/contract/candidate-lock.json")
        if EmbeddingProfileV1.from_candidate(self.candidate) != _EMBEDDING:
            raise KnowledgeInstallationError("installation_embedding_profile_mismatch")
        self.resources = inputs.instance_resources
        self.endpoints = KnowledgeServiceEndpointsV1.from_instance(self.resources)
        self.embedding_candidate, self.embedding_record = bind_embedding(
            self.candidate, gpu_uuid=inputs.embedding_gpu_uuid, external=inputs.external_embedding,
            endpoint=self.endpoints.tei_url,
        )
        self.images: dict[str, dict[str, Any]] = {}
        self.candidate_wheel: CandidateWheel | None = None
        self.protected_instances_digest = inputs.protected_instances_digest

    def unit(self, logical: str) -> str:
        """安装和维护使用同一资源声明映射单元。"""
        return self.resources.unit(logical)

    def host_path(self, logical: PurePosixPath) -> Path:
        """按同一实例声明解析执行制品、版本输入与持久数据的宿主位置。"""
        return Path(self.resources.isolated_host_path(logical, self.run_root))

    def preflight(self) -> None:
        """核对受信输入和本机必需镜像。仅受管 GPU 实例要求 CDI 设备。"""
        if sys.platform != "linux" or os.geteuid() != 0:
            raise KnowledgeInstallationError("installation_requires_root_linux_python")
        try:
            require_current_python_runtime(self.inputs.source_root)
        except (OSError, PythonRuntimeContractError) as error:
            raise KnowledgeInstallationError("installation_requires_root_linux_python") from error
        _verify_install_source(self.inputs.source_root, self.inputs.source_commit)
        self.require_protected_instances_unchanged()
        # 受管单元显式依赖 docker.service。仅能通过套接字连接引擎不能保证开机或重启依赖。
        try:
            run_install_command(str(HOST_SYSTEMCTL_EXECUTABLE_PATH), "is-active", "--quiet", "docker.service")
        except (KnowledgeInstallationError, OSError, subprocess.TimeoutExpired) as error:
            raise KnowledgeInstallationError("installation_docker_service_unavailable") from error
        self.require_network_plan_available()
        for path in (self.inputs.embedding_model_root, self.inputs.isolated_root.parent):
            for parent in (path, *path.parents):
                info = parent.lstat()
                if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or stat.S_IMODE(info.st_mode) & 0o022:
                    raise KnowledgeInstallationError("installation_input_parent_not_root_owned")
        for code, reference in self.inputs.image_references.items():
            image = _inspect("image", reference)
            if (
                image is None
                or image["Os"] != "linux"
                or image["Architecture"] != "amd64"
                or reference not in image["RepoDigests"]
            ):
                raise KnowledgeInstallationError("installation_image_not_available:" + code)
            if code == CPU_COMPONENT:
                if reference.split("@", 1)[1] != CPU_MANIFEST or image["Id"] != CPU_IMAGE:
                    raise KnowledgeInstallationError("installation_image_digest_mismatch:" + code)
            elif code in _IMAGE_COMPONENTS:
                expected = self.candidate["components"][code]["artifact"]["linux_amd64_manifest_digest"]
                if reference.split("@", 1)[1] != expected:
                    raise KnowledgeInstallationError("installation_image_digest_mismatch:" + code)
            else:
                self._require_project_image_identity(image)
            self.images[code] = image
        if self.inputs.embedding_gpu_uuid is not None:
            _require_embedding_gpu(self.inputs.embedding_gpu_uuid)
        self._require_empty_root()

    def _require_empty_root(self) -> None:
        """仅允许在新目录或明确为空的隔离根进行安装。"""
        root = self.inputs.isolated_root
        if root.is_symlink() or root.resolve() != root or (
            root.exists() and (not root.is_dir() or any(root.iterdir()))
        ):
            raise KnowledgeInstallationError("installation_fresh_root_required")

    def require_protected_instances_unchanged(self) -> None:
        """核对知识安装独占根、网络与管理端口；同次执行复核时保护清单不得变化。"""
        if self.inputs.protected_instances_file is None:
            raise KnowledgeInstallationError("installation_protected_instances_file_required")
        network = self.resources.network_plan
        try:
            self.protected_instances_digest = check_protected_instances(
                self.inputs.protected_instances_file,
                roots=(self.inputs.isolated_root.as_posix(), self.resources.runtime_root.parent.as_posix()),
                ports=(() if network.postgres_admin_port is None else (network.postgres_admin_port,)),
                networks=(network.data_subnet, network.embedding_subnet, network.application_subnet),
                expected_digest=self.protected_instances_digest,
            )
        except (OSError, ValueError) as error:
            raise KnowledgeInstallationError("installation_protected_instance_conflict") from error

    def _require_project_image_identity(
        self, image: dict[str, Any], *, project_build_context: Path | None = None,
    ) -> None:
        """以相同提交核对镜像标签、构建清单、锁文件和实际 wheel。"""
        manifest_raw = read_stable_bytes(self.inputs.project_build_manifest, maximum=4 * 1024 * 1024)
        manifest = decode_candidate_object(manifest_raw)
        manifest_digest = "sha256:" + hashlib.sha256(manifest_raw).hexdigest()
        body = {key: value for key, value in manifest.items() if key != "record_digest"}
        digest = "sha256:" + hashlib.sha256(canonical_json_bytes_v1(body)).hexdigest()
        labels = image["Config"]["Labels"]
        if self.candidate_wheel is not None and self.candidate_wheel.source_commit != self.inputs.source_commit:
            raise KnowledgeInstallationError("installation_candidate_snapshot_changed")
        if project_build_context is None:
            lock_digest = "sha256:" + hashlib.sha256(read_stable_bytes(
                self.inputs.source_root / "docs/knowledge_base/contract/candidate-lock.json",
            )).hexdigest()
        else:
            image_candidate = read_candidate_wheel(
                project_build_context, manifest_path=self.inputs.project_build_manifest,
            )
            if (image_candidate.manifest_digest != manifest_digest
                    or image_candidate.source_commit != self.inputs.source_commit):
                raise KnowledgeInstallationError("installation_project_build_input_mismatch")
            lock_digest = image_candidate.candidate_lock_digest
        expected = RuntimeCandidateIdentity.from_object({
            "manifest_digest": manifest_digest, "wheel_digest": manifest["project_runtime_wheel_sha256"],
        })
        if (
            manifest["source_commit"] != self.inputs.source_commit
            or (self.candidate_wheel is not None
                and RuntimeCandidateIdentity.from_candidate(self.candidate_wheel) != expected)
            or self.inputs.runtime_candidate_identity not in (None, expected)
            or manifest["record_digest"] != digest
            or labels.get("com.lyraflock-kb.build-input-manifest-digest") != manifest_digest
            or labels.get("com.lyraflock-kb.project-runtime-wheel-sha256") != manifest["project_runtime_wheel_sha256"]
            or manifest["candidate_lock_digest"] != lock_digest
        ):
            raise KnowledgeInstallationError("installation_project_build_input_mismatch")

    def _gpu_budget(self) -> dict[str, int | str] | None:
        """与嵌入共享设备时才核验导入任务的显存预算。"""
        if self.inputs.embedding_gpu_uuid is None:
            return None
        gpu_policy = self.candidate["fixed_policies"]["gpu_profiles"]
        start_gib = gpu_policy["import_package_processing_start_free_memory_gib"]
        total_gib = self.candidate["target_platform"]["minimum_gpu_memory_gib"]
        if (gpu_policy["single_gpu_import_package_processing_mode"] != "online_when_capacity_available"
                or type(start_gib) is not int or type(total_gib) is not int or not 0 < start_gib <= total_gib):
            raise KnowledgeInstallationError("installation_import_gpu_policy_invalid")
        return {"uuid": self.inputs.embedding_gpu_uuid, "minimum_total_mib": total_gib * 1024,
                "minimum_free_mib": start_gib * 1024}

    def prepare(self) -> None:
        """复核空目录后生成本次安装标识、当前基线及独立凭据。"""
        self._require_empty_root()
        root = self.inputs.isolated_root
        identity = {"purpose": _PURPOSE, "run_ref": self.inputs.run_ref, "source_commit": self.inputs.source_commit}
        ensure_directory(root)
        write_install_file(root / "installation.json", (json.dumps(identity, indent=2) + "\n").encode(), mode=0o600)
        ensure_directory(self.run_root.parent, mode=0o700)
        ensure_directory(self.run_root, mode=0o700)
        ensure_directory(self.run_root / "runtime", mode=0o700)
        ensure_directory(self.config)
        write_install_file(
            Path(SYSTEMD_CONFIG_ROOT_PATH) / f"journald@{self.resources.journal_namespace}.conf",
            (_MANAGED + WORKBENCH_JOURNAL_CONFIG).encode(),
            mode=0o644,
            managed=True,
        )
        capacity = self.host_path(KNOWLEDGE_STORAGE_CAPACITY_PATH)
        ensure_directory(capacity.parent)
        if self.embedding_record is not None:
            write_install_file(self.host_path(KNOWLEDGE_EMBEDDING_INSTANCE_PATH),
                canonical_json_bytes_v1(self.embedding_record))
        write_install_file(
            capacity,
            canonical_json_bytes_v1({
                "storage_capacity_profile": self.inputs.storage_capacity_profile.value,
                "colocated_embedding_gpu": self._gpu_budget(),
            }),
        )
        for logical in (KNOWLEDGE_CANDIDATE_LOCK_PATH, KNOWLEDGE_VERSION_MANIFEST_SOURCE_PATH):
            write_install_file(
                self.host_path(logical),
                (self.inputs.source_root / "docs/knowledge_base/contract" / logical.name).read_bytes(),
            )
        baseline = self.candidate["document_version"] + ":sha256:" + hashlib.sha256(
            self.host_path(KNOWLEDGE_CANDIDATE_LOCK_PATH).read_bytes(),
        ).hexdigest()
        prepare_data_service_inputs(self.config, self.endpoints, baseline=baseline)

    def require_postgres_client_access(self) -> None:
        """核对当前实例的创建制品、容器配置与实际 PGDATA 中的精确客户端来源。"""
        verify_postgres_init_profile_artifacts_v1(
            self.config / "postgres-init/endpoint-profiles", endpoints=self.endpoints,
        )
        expected = postgres_hba_policy_bytes_v1(self.endpoints)
        data = self.run_root / "data/lyraflock-kb/postgres"
        name = self.unit(_persistent_service_unit("postgres")).removesuffix(".service")
        container = _inspect("container", name)
        container_id = self._require_postgres_access_container(container)
        self._require_postgres_configuration_paths(container_id)
        with (
            bind_isolated_deployment_paths_v1(
                approved_test_root=self.inputs.isolated_root,
                run_ref=self.inputs.run_ref,
                instance_resources=self.resources,
            ) as paths,
            paths.open_host_parent(data / "pg_hba.conf", parent_owner_pairs=frozenset({(999, 999)})) as (parent, leaf),
        ):
            if _read_postgres_hba_at(parent, leaf) != expected:
                raise KnowledgeInstallationError("installation_postgres_access_policy_changed")

    def _require_postgres_configuration_paths(self, container_id: str) -> None:
        """只读解析完整启动配置，确认数据与 HBA 均位于已核 PGDATA。"""
        for parameter, expected in (
            ("hba_file", _POSTGRES_DATA_TARGET + "/pg_hba.conf"),
            ("data_directory", _POSTGRES_DATA_TARGET),
        ):
            configured = run_install_command(
                str(HOST_DOCKER_EXECUTABLE_PATH),
                "exec",
                "--user",
                "999:999",
                container_id,
                "postgres",
                *_postgres_service_arguments(self.candidate),
                "-C",
                parameter,
            )
            if configured != expected:
                raise KnowledgeInstallationError("installation_postgres_access_configuration_path_invalid")

    def _require_postgres_access_container(self, container: object) -> str:
        """核对 PostgreSQL 容器命令和挂载，固定 PGDATA 与 HBA 的配置路径。"""
        image = self.images["postgresql-control-18.6"]
        if not isinstance(container, dict):
            raise KnowledgeInstallationError("installation_postgres_access_container_identity_invalid")
        config, host, mounts = container.get("Config"), container.get("HostConfig"), container.get("Mounts")
        if (
            not isinstance(config, dict)
            or not isinstance(host, dict)
            or not isinstance(mounts, list)
            or not all(isinstance(mount, dict) for mount in mounts)
        ):
            raise KnowledgeInstallationError("installation_postgres_access_container_identity_invalid")
        # 创建与访问核验共用挂载规则；-D 指向的 PGDATA 子目录始终由精确 bind 覆盖。
        labels = config.get("Labels")
        container_id = container.get("Id")
        if (
            not isinstance(container_id, str)
            or re.fullmatch(r"[0-9a-f]{64}", container_id) is None
            or container.get("Name") != "/" + self.unit(_persistent_service_unit("postgres")).removesuffix(".service")
            or container.get("Image") != image["Id"]
            or config.get("User") != "999:999"
            or not isinstance(labels, dict)
            or labels.get(_LABEL) != self.inputs.run_ref
            or config.get("Cmd") != _postgres_service_arguments(self.candidate)
            or config.get("Entrypoint") != ["postgres"]
            or config.get("Env") != image["Config"].get("Env")
            or host.get("ReadonlyRootfs") is not True
            or host.get("VolumesFrom") not in (None, [])
            or host.get("Tmpfs") != {"/tmp": _POSTGRES_TMPFS.split(":", 1)[1]}
            or not _service_mounts_match(
                image, mounts,
                binds={(str(self.run_root / "data/lyraflock-kb/postgres"), _POSTGRES_DATA_TARGET, True)},
                tmpfs={"/tmp"},
            )
        ):
            raise KnowledgeInstallationError("installation_postgres_access_container_identity_invalid")
        return container_id

    def model(self) -> Path:
        """外部服务只安装分词器实际消费的文件，受管服务另核验并安装权重。"""
        profile = EmbeddingProfileV1.from_candidate(self.embedding_candidate)
        component = self.embedding_candidate["components"][profile.model_component]
        target = ensure_directory(
            self.run_root / "data/lyraflock-kb/models" / profile.model_component / profile.revision, mode=0o555,
        )
        inventory = [
            item for item in self.embedding_candidate["model_files"].values()
            if item["component_id"] == profile.model_component
        ]
        if self.inputs.external_embedding is not None:
            binding = tokenizer_binding_from_candidate_v1(self.embedding_candidate)
            wanted = {item.file_id for item in binding.model_files}
            inventory = [item for item in inventory if item["model_file_id"] in wanted]
        for item in inventory:
            relative = PurePosixPath(item["repository_path"])
            if relative.is_absolute() or ".." in relative.parts:
                raise KnowledgeInstallationError("installation_model_path_invalid")
            original = self.inputs.embedding_model_root / relative
            destination = target / relative
            if original.resolve() != original or not stat.S_ISREG(original.lstat().st_mode):
                raise KnowledgeInstallationError("installation_model_file_invalid")
            ensure_directory(destination.parent, mode=0o555)
            if destination.exists():
                if destination.resolve() != destination or not stat.S_ISREG(destination.lstat().st_mode):
                    raise KnowledgeInstallationError("installation_model_file_invalid")
                with destination.open("rb") as stream:
                    if hashlib.file_digest(stream, "sha256").hexdigest() != item["sha256"]:
                        raise KnowledgeInstallationError("installation_model_digest_mismatch")
                continue
            descriptor, temporary = tempfile.mkstemp(prefix=".install-", dir=destination.parent)
            try:
                digest = hashlib.sha256()
                with os.fdopen(descriptor, "wb") as output, original.open("rb") as source:
                    while block := source.read(1024 * 1024):
                        digest.update(block)
                        output.write(block)
                    if digest.hexdigest() != item["sha256"]:
                        raise KnowledgeInstallationError("installation_model_digest_mismatch")
                    output.flush()
                    os.fsync(output.fileno())
                    os.fchmod(output.fileno(), 0o444)
                os.replace(temporary, destination)
            finally:
                Path(temporary).unlink(missing_ok=True)
        if self.inputs.external_embedding is not None:
            return target
        overlay = component["fixed_parameters"]["sentence_transformers_overlay"]
        raw = overlay["content"].encode("utf-8")
        if len(raw) != overlay["size_bytes"] or hashlib.sha256(raw).hexdigest() != overlay["sha256"]:
            raise KnowledgeInstallationError("installation_model_overlay_invalid")
        write_install_file(target / overlay["relative_path"], raw)
        return target

    def require_network_plan_available(self) -> None:
        """只读检查全部 Docker 网段和宿主路由，拒绝覆盖旧实例或物理网络。"""
        from deploy.knowledge_base.network_preflight import require_available_network_plan

        identifiers = run_install_command(str(HOST_DOCKER_EXECUTABLE_PATH), "network", "ls", "--quiet").splitlines()
        networks = []
        for identifier in identifiers:
            if re.fullmatch(r"[0-9a-f]{12,64}", identifier) is None:
                raise KnowledgeInstallationError("installation_network_inventory_invalid")
            record = _inspect("network", identifier)
            if record is None:
                raise KnowledgeInstallationError("installation_network_inventory_changed")
            networks.append(record)
        routes = json.loads(run_install_command(str(HOST_IP_EXECUTABLE_PATH),
            "-4", "-j", "route", "show", "table", "all"))
        if not isinstance(routes, list) or any(not isinstance(route, dict) for route in routes):
            raise KnowledgeInstallationError("installation_route_inventory_invalid")
        try:
            require_available_network_plan(
                self.resources, run_ref=self.inputs.run_ref, owner_label=_LABEL, networks=networks, routes=routes,
            )
        except ValueError as error:
            raise KnowledgeInstallationError(str(error)) from None

    def networks(self) -> None:
        """只建立当前隔离实例的两条既有网络；发现其他实例占用时不自动替换。"""
        for name, address in self.endpoints.parent_network_addresses:
            subnet = ipaddress.ip_network(address + "/24", strict=False)
            self.ensure_network(name, subnet=str(subnet), gateway=str(subnet.network_address + 1), internal=True)

    def ensure_network(
        self, name: str, *, subnet: str, gateway: str, internal: bool, create_if_missing: bool = True,
    ) -> None:
        """按安装定义创建精确网络；已有网络必须属于当前实例并保持全部地址和隔离属性。"""
        ensure_knowledge_network(name, run_ref=self.inputs.run_ref, subnet=subnet, gateway=gateway,
                                 internal=internal, create_if_missing=create_if_missing)

    def _job(self, name: str, image: str, options: list[str], arguments: list[str]) -> dict[str, Any]:
        """核验本次安装作业的实例和镜像身份。"""
        return run_knowledge_install_job(
            name, run_ref=self.inputs.run_ref, run_root=self.run_root,
            image_reference=self.inputs.image_references[image],
            image_id=self.images[image]["Id"], options=options, arguments=arguments,
        )

    def initialize_postgres(self) -> None:
        """只对空 PGDATA 调用固定初始化器；残留作业先核对退出状态，同版本数据直接保留。"""
        initialize_knowledge_postgres(self.run_root, self.config, self.resources, self.endpoints, job=self._job)

    def service(
        self,
        code: str,
        component: str,
        *,
        user: str,
        cpu: str,
        memory: str,
        pids: int,
        network: str,
        address: str | None,
        mounts: list[tuple[Path, str, bool]],
        options: list[str],
        arguments: list[str],
        verified_scanner_reference: str | None = None,
    ) -> None:
        """创建独立服务并逐项核对镜像、设备、权限、资源限制及网络。"""
        scanner = code in dict(CLAMAV_ENGINE_UNITS_V1)
        if (scanner != (verified_scanner_reference is not None) or scanner != (network == "none")
                or scanner != (address is None)):
            raise KnowledgeInstallationError("installation_service_network_invalid")
        image_reference = verified_scanner_reference or self.inputs.image_references[component]
        service_unit = self.unit(_persistent_service_unit(code))
        name = service_unit.removesuffix(".service")
        mount_flags = [
            flag
            for source, target, readonly in mounts
            for flag in ("--mount", f"type=bind,src={source},dst={target}" + (",readonly" if readonly else ""))
        ]
        if _inspect("container", name) is not None:
            raise KnowledgeInstallationError("installation_service_name_in_use:" + code)
        creation_id = run_install_command(
            str(HOST_DOCKER_EXECUTABLE_PATH),
            "create",
            "--name",
            name,
            "--label",
            _LABEL + "=" + self.inputs.run_ref,
            "--hostname",
            "kb-" + code,
            "--network",
            network,
            *(("--network-alias", "kb-" + code, "--ip", address) if address is not None else ()),
            "--user",
            user,
            "--read-only",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--init",
            "--cpus",
            cpu,
            "--memory",
            memory,
            "--pids-limit",
            str(pids),
            "--log-opt",
            "max-size=10m",
            "--log-opt",
            "max-file=3",
            *mount_flags,
            *options,
            image_reference,
            *arguments,
        )
        created = _inspect("container", name)
        if created is None:
            raise KnowledgeInstallationError("installation_service_result_unknown")
        host, config = created["HostConfig"], created["Config"]
        actual_network = created["NetworkSettings"]["Networks"].get(network, {})
        selected = dict(zip(options[::2], options[1::2], strict=True))
        entrypoint = (
            [selected["--entrypoint"]] if "--entrypoint" in selected
            else self.images[component]["Config"]["Entrypoint"]
        )
        expected_env = {
            item.split("=", 1)[0]: item.split("=", 1)[1]
            for flag, item in zip(options[::2], options[1::2], strict=True)
            if flag == "--env"
        }
        image_environment = dict(item.split("=", 1) for item in self.images[component]["Config"]["Env"])
        actual_env = dict(item.split("=", 1) for item in config["Env"])
        expected_tmpfs = dict(
            item.split(":", 1) for flag, item in zip(options[::2], options[1::2], strict=True) if flag == "--tmpfs"
        )
        expected_devices = (
            [{"Driver": "cdi", "Count": 0, "DeviceIDs": [selected["--device"]],
              "Capabilities": None, "Options": None}]
            if "--device" in selected
            else []
        )
        actual_devices = host["DeviceRequests"] or []
        expected_environment = image_environment | expected_env
        if scanner:
            inherited = self.images[component]["Config"].get("Healthcheck")
            expected = (inherited or {}) | {"Test": ["CMD-SHELL", selected["--health-cmd"]]}
            actual = config.get("Healthcheck")
            if actual != expected:
                raise KnowledgeInstallationError("installation_service_configuration_conflict:" + code)
        if (
            not creation_id
            or created.get("Id") != creation_id
            or (created.get("State") or {}).get("Running") is not False
            or (created.get("State") or {}).get("Status") != "created"
            or config["Labels"].get(_LABEL) != self.inputs.run_ref
            or created["Image"] != self.images[component]["Id"]
            or (scanner and config["Image"] != image_reference)
            or config["User"] != user
            or config["Cmd"] != arguments
            or host["NetworkMode"] != network
            or set(created["NetworkSettings"]["Networks"]) != {network}
            or config["Entrypoint"] != entrypoint
            or actual_env != expected_environment
            or host["Tmpfs"] != expected_tmpfs
            or (actual_network.get("IPAMConfig") or {}).get("IPv4Address") != address
            or not host["ReadonlyRootfs"]
            or host["CapDrop"] != ["ALL"]
            or host["CapAdd"]
            or host["Privileged"]
            or host["Devices"]
            or actual_devices != expected_devices
            or host["SecurityOpt"] != ["no-new-privileges"]
            or not host["Init"]
            or host["PortBindings"]
            or host["NanoCpus"] != int(float(cpu) * 1_000_000_000)
            or host["PidsLimit"] != pids
            or host["Memory"] != int(memory.removesuffix("g")) * 1024**3
            or host.get("VolumesFrom") not in (None, [])
            or not _service_mounts_match(
                self.images[component], created["Mounts"],
                binds={(str(source), target, not readonly) for source, target, readonly in mounts},
                tmpfs=set(expected_tmpfs),
            )
        ):
            raise KnowledgeInstallationError("installation_service_configuration_conflict:" + code)
        unit = (
            _MANAGED
            + f"[Unit]\nDescription=LyraFlock workbench knowledge {code}\n"
            "After=docker.service\nRequires=docker.service\n"
            f"PartOf={self.resources.target_unit}\nStartLimitIntervalSec=60s\nStartLimitBurst=3\n\n[Service]\nType=simple\n"
            f"ExecStart={HOST_DOCKER_EXECUTABLE_PATH} start --attach {name}\n"
            f"ExecStop={HOST_DOCKER_EXECUTABLE_PATH} stop --timeout 30 {name}\n"
            f"LogNamespace={self.resources.journal_namespace}\nStandardOutput=journal\nStandardError=journal\n"
            # docker start --attach 将容器正常响应 SIGTERM 映射为 143。
            # 主动停止允许该状态，未请求停服的同码退出仍由 systemd 重启。
            "SuccessExitStatus=143\nRestartForceExitStatus=143\n"
            f"Restart=on-failure\nRestartSec=5s\nTimeoutStopSec=45s\n\n[Install]\nWantedBy={self.resources.target_unit}\n"
        )
        write_install_file(Path(SYSTEMD_UNIT_ROOT_PATH) / service_unit, unit.encode(), mode=0o644, managed=True)

    def start_services(self, model: Path) -> None:
        """从固定资源定义装配三项持久服务，不向宿主发布知识端口。"""
        pg = self.candidate["components"]["postgresql-control-18.6"]["fixed_parameters"]
        self.service(
            "postgres",
            "postgresql-control-18.6",
            user="999:999",
            cpu=pg["cpu_limit"],
            memory="4g",
            pids=pg["pids_limit"],
            network=self.resources.data_network,
            address=self.endpoints.postgres_hostaddr,
            mounts=[(self.run_root / "data/lyraflock-kb/postgres", _POSTGRES_DATA_TARGET, False)],
            options=[
                "--tmpfs",
                _POSTGRES_TMPFS,
                "--entrypoint",
                "postgres",
            ],
            arguments=_postgres_service_arguments(self.candidate),
        )
        self.configure_qdrant_service()
        self.configure_tei_service(model)
        self._publish_service_target()

    def configure_tei_service(self, model: Path) -> None:
        """只为受管服务创建容器，在 GPU 模式下精确选择已批准设备。"""
        component = self.inputs.embedding_image
        if component is None:
            return
        active = self.candidate if self.inputs.embedding_gpu_uuid is not None else self.embedding_candidate
        tei = active["components"][component]["fixed_parameters"]
        arguments = list(tei["startup_argv"])
        runtime_options: list[str]
        if self.inputs.embedding_gpu_uuid is not None:
            runtime_options = ["--device", "nvidia.com/gpu=" + self.inputs.embedding_gpu_uuid]
        else:
            profile = EmbeddingProfileV1.from_candidate(active)
            arguments.append("--served-model-name=" + profile.vector_profile_digest)
            # CPU 配额不会限制运行库按宿主可见核数创建线程。各线程池均按容器预算约束。
            runtime_options = [
                option for key in ("OMP_NUM_THREADS", "MKL_NUM_THREADS", "RAYON_NUM_THREADS")
                for option in ("--env", f"{key}={tei['cpu_limit']}")
            ]
        self.service(
            "tei", component,
            user="10023:10023",
            cpu=tei["cpu_limit"],
            memory="8g",
            pids=tei["pids_limit"],
            network=self.resources.embedding_network,
            address=str(urlsplit(self.endpoints.tei_url).hostname),
            mounts=[(model, tei["model_id"], True)],
            options=[
                *runtime_options,
                "--env",
                "HF_HUB_OFFLINE=1",
                "--env",
                "TRANSFORMERS_OFFLINE=1",
                "--env",
                "HF_HOME=/tmp/huggingface",
                "--tmpfs",
                "/tmp:rw,nodev,nosuid,noexec,uid=10023,gid=10023,mode=0700,size=256m",
            ],
            arguments=arguments,
        )

    def _publish_service_target(self) -> None:
        """只注册和启动本实例拥有的持久服务。"""
        units = [self.unit(unit) for code, unit in KNOWLEDGE_PERSISTENT_SERVICE_UNITS_V1
                 if code != "tei" or self.inputs.external_embedding is None]
        target = (
            _MANAGED
            + "[Unit]\nDescription=LyraFlock workbench knowledge services\n"
            + "Wants="
            + " ".join(units)
            + "\n"
            + "After=docker.service\n\n[Install]\nWantedBy=multi-user.target\n"
        )
        write_install_file(
            Path(SYSTEMD_UNIT_ROOT_PATH) / self.resources.target_unit, target.encode(), mode=0o644, managed=True
        )
        run_install_command(str(HOST_SYSTEMCTL_EXECUTABLE_PATH), "daemon-reload")
        # 持久服务先就绪；知识目标待任务挂载和安装记录完成后再启用。
        run_install_command(
            str(HOST_SYSTEMCTL_EXECUTABLE_PATH),
            "start",
            *units,
        )

    def configure_qdrant_service(self) -> None:
        """启动标记使用易失 tmpfs；容器须符合当前完整运行身份。"""
        mounts = prepare_qdrant_mounts(self.run_root, self.config, self.endpoints)
        self.service(
            "qdrant",
            "qdrant-retrieval-1.20.0",
            user="1000:1000",
            cpu="2",
            memory="8g",
            pids=512,
            network=self.resources.data_network,
            address=self.endpoints.qdrant_host,
            mounts=mounts,
            options=[
                "--tmpfs",
                "/tmp:rw,nodev,nosuid,noexec,uid=1000,gid=1000,mode=0700,size=64m",
                "--env",
                "QDRANT_INIT_FILE_PATH=/tmp/.qdrant-initialized",
                "--entrypoint",
                "/qdrant/qdrant",
            ],
            arguments=["--config-path", str(KNOWLEDGE_RUNTIME_ROOT_PATH / "qdrant/config.yaml")],
        )

    def wait_postgres(self) -> None:
        """核当前 postmaster 的原生 ready 状态；后续数据库安装仍须通过真实认证。

        pg_isready 即使被 HBA 拒绝也返回成功，并在服务器制造认证错误。
        使用与 pg_ctl 相同的启动状态文件，同时核当前进程、容器启动时间、目录和端口。
        """
        deadline = time.monotonic() + 20
        while True:
            state = _inspect("container", self.unit(_persistent_service_unit("postgres")).removesuffix(".service"))
            running = state is not None and state["State"]["Running"]
            # systemctl start 返回时 ExecStart 内的 docker start 可能尚未完成；在原有预算内等待。
            result = (
                subprocess.run(
                    (
                        str(HOST_DOCKER_EXECUTABLE_PATH),
                        "exec",
                        state["Id"],
                        "sh",
                        "-c",
                        'pg_ctl -D "$1" status >/dev/null && cat "$1/postmaster.pid"',
                        "--",
                        _POSTGRES_DATA_TARGET,
                    ),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    timeout=3,
                )
                if state is not None and running
                else None
            )
            if (state is not None and result is not None and result.returncode == 0
                    and _postgres_ready_identity(result.stdout, state, self.endpoints.postgres_port)):
                return
            if time.monotonic() >= deadline:
                raise KnowledgeInstallationError(
                    "installation_postgres_not_ready" if running else "installation_postgres_not_running"
                )
            time.sleep(0.2)

    def install_database(self) -> None:
        """仅在独立空库作业中创建知识目录。"""
        def job(name: str, options: list[str], arguments: list[str]) -> dict[str, Any]:
            return self._job(name, "project-service", options, arguments)

        install_knowledge_catalog(self.run_root, self.config, self.resources, self.endpoints, job=job,
                                  python="/opt/lyraflock-kb/venv/bin/python", verifying=False)


def install_knowledge_catalog(
    run_root: Path, config: Path, resources: KnowledgeInstanceResourcesV1, endpoints: KnowledgeServiceEndpointsV1,
    *, job: Callable[[str, list[str], list[str]], dict[str, Any]], python: str, verifying: bool,
) -> None:
    """以单一迁移凭据在数据网络内运行正式 wheel 的结构与说明安装程序。"""
    job_name = "database-install"
    temporary = ensure_directory(run_root / "runtime" / job_name, mode=0o700)
    secret = temporary / "postgres_migrator_credentials"
    write_install_file(
        secret,
        (config / "secrets" / secret.name).read_bytes(),
        uid=KNOWLEDGE_MAINTENANCE_UID_V1,
        gid=KNOWLEDGE_SERVICE_GID_V1,
        mode=0o400,
    )
    script = temporary / "install.py"
    write_install_file(script, _DATABASE_PROGRAM.encode())
    network, address = endpoints.control_container_network_address
    container = job(
        resources.persistent_unit_prefix + job_name,
        [
            "--network",
            network,
            "--ip",
            address,
            "--user",
            f"{KNOWLEDGE_MAINTENANCE_UID_V1}:{KNOWLEDGE_SERVICE_GID_V1}",
            "--mount",
            f"type=bind,src={secret},dst={CONTAINER_SECRET_ROOT_PATH / 'postgres_migrator_credentials'},readonly",
            "--mount",
            f"type=bind,src={script},dst=/opt/lyraflock-kb/install-database.py,readonly",
            "--entrypoint",
            python,
        ],
        ["-I", "-B", "/opt/lyraflock-kb/install-database.py",
         "current" if verifying else "initial",
         json.dumps(endpoints.to_json_object(), separators=(",", ":"))],
    )
    run_install_command(str(HOST_DOCKER_EXECUTABLE_PATH), "rm", container["Id"])
    secret.unlink()
    script.unlink()
    temporary.rmdir()


_DATABASE_PROGRAM = '''"""通过唯一基线确认当前结构；正式包须同时包含服务端和工作台。"""
import importlib.util
import json
import sys
from knowledge_base.adapters.postgres.connection import (
    PostgresCredentialProfileV1, open_postgres_transaction_connection,
)
from knowledge_base.adapters.postgres.descriptions import sync_postgres_descriptions
from knowledge_base.adapters.postgres.migrations import migration_result_identity_digest
from knowledge_base.domain.execution.service_endpoints import KnowledgeServiceEndpointsV1
if any(importlib.util.find_spec(name) is None for name in ("business_workbench", "lyraflock_server")):
    raise RuntimeError("workbench_missing_from_distribution")
if len(sys.argv) != 3:
    raise RuntimeError("installation_database_arguments_invalid")
mode = sys.argv[1]
if mode not in {"initial", "current"}:
    raise RuntimeError("installation_database_mode_invalid")
endpoints = KnowledgeServiceEndpointsV1.from_json_object(json.loads(sys.argv[2]))

with open_postgres_transaction_connection(PostgresCredentialProfileV1.MIGRATOR, endpoints=endpoints) as connection:
    descriptions = sync_postgres_descriptions(connection, apply=True, allow_initial=mode == "initial")
    result = descriptions.structure
status, digest = result.status, migration_result_identity_digest(result)
print(json.dumps({
    "status": status,
    "catalog_identity_digest": "sha256:" + digest.hex(),
    "description_digest": descriptions.description_digest,
    "description_changed_count": descriptions.applied_count,
    "workbench_available": True,
}))
'''


def _postgres_ready_identity(raw: bytes, container: dict[str, Any], port: int) -> bool:
    """按锁定 PostgreSQL 18 的 pidfile 协议拒绝旧启动、残缺文件和非 ready 状态。"""
    try:
        if not isinstance(raw, bytes) or len(raw) > 4096:
            return False
        lines = raw.decode("ascii").splitlines()
        started = container["State"]["StartedAt"]
        if not isinstance(started, str):
            return False
        started_at = datetime.fromisoformat(started.replace("Z", "+00:00"))
        return (
            len(lines) == 8 and int(lines[0]) > 0 and lines[1] == _POSTGRES_DATA_TARGET
            and started_at.tzinfo is not None and int(lines[2]) >= int(started_at.timestamp())
            and lines[3] == str(port) and lines[7].strip() == "ready"
        )
    except (KeyError, TypeError, ValueError):
        return False


def run_database_description_job(
    installation: KnowledgeInstallation, request: Mapping[str, object],
) -> dict[str, object]:
    """宿主核原安装与镜像，在实例网络内运行随 wheel 交付的说明操作。"""
    from deploy.control_plane.contracts import CommandExecutionPolicy
    from deploy.control_plane.local_io import SubprocessCommandRunner, single_inspect_document
    from deploy.control_plane.planning import deployment_host_control_environment, load_release_runtime_policy
    from deploy.knowledge_base.install_tasks import KnowledgeTaskAssets
    from deploy.temporary_container import TemporaryContainerOwner, run_temporary_container
    from knowledge_base.cli import database_descriptions

    operation = database_descriptions.parse_description_request(dict(request))
    if sys.platform != "linux" or os.geteuid() != 0:
        raise KnowledgeInstallationError("installation_requires_root_linux_python")
    installer = LinuxKnowledgeInstaller(installation)
    environment = deployment_host_control_environment(load_release_runtime_policy(installation.source_root))
    runner = SubprocessCommandRunner(control_environment=environment)
    reference = installation.image_references["project-service"]
    image = single_inspect_document(runner.run(("docker", "image", "inspect", reference)).stdout)
    digests = image.get("RepoDigests")
    if (image.get("Os") != "linux" or image.get("Architecture") != "amd64"
            or not isinstance(digests, list) or reference not in digests):
        raise KnowledgeInstallationError("installation_image_not_available:project-service")
    assets = KnowledgeTaskAssets.read(installation.isolated_root / "task-assets.json")
    installer._require_project_image_identity(image, project_build_context=assets.project_build_context)
    network, address = installer.endpoints.control_container_network_address
    subnet = ipaddress.ip_network(installation.instance_resources.network_plan.data_subnet)
    _require_network_identity(
        single_inspect_document(runner.run(("docker", "network", "inspect", network)).stdout),
        name=network, run_ref=installation.run_ref, subnet=str(subnet),
        gateway=str(subnet.network_address + 1), internal=True,
    )
    name = installer.resources.persistent_unit_prefix + "descriptions-" + secrets.token_hex(6)
    temporary = installer.run_root / "runtime" / name
    with open_trusted_root_parent_v1(temporary):
        ensure_directory(temporary, mode=0o700)
    credentials = ["postgres_migrator_credentials"]
    if operation.store == "qdrant":
        credentials.append("qdrant_management_api_key")
    mounts: list[str] = []
    container_journal: dict[str, Any] = {}
    creation_attempted = False
    failure: BaseException | None = None
    try:
        for filename in credentials:
            secret = temporary / filename
            write_install_file(
                secret,
                read_trusted_root_regular_v1(installer.config / "secrets" / filename, mode=0o400, maximum_bytes=65536),
                uid=KNOWLEDGE_MAINTENANCE_UID_V1, gid=KNOWLEDGE_SERVICE_GID_V1, mode=0o400,
            )
            mounts.extend(("--mount", f"type=bind,src={secret},dst={CONTAINER_SECRET_ROOT_PATH / filename},readonly"))
        creation_attempted = True
        completed = run_temporary_container(
            ("docker", "create", "--pull=never", *_managed_job_creation_arguments(name, installation.run_ref),
             "--network", network, "--ip", address,
             "--user", f"{KNOWLEDGE_MAINTENANCE_UID_V1}:{KNOWLEDGE_SERVICE_GID_V1}", *mounts,
             "--entrypoint", "/opt/lyraflock-kb/venv/bin/python", reference,
             "-I", "-B", "-m", database_descriptions.__name__,
             json.dumps(installer.endpoints.to_json_object(), separators=(",", ":")),
             json.dumps(asdict(operation), ensure_ascii=False, separators=(",", ":"))),
            runner=runner, execution_policy=CommandExecutionPolicy(hard_timeout_seconds=360),
            owner=TemporaryContainerOwner(container_journal, lambda: None),
        )
    except BaseException as error:
        failure = error
        raise
    finally:
        # 未开始创建，或已按完整 ID 证明容器缺席时，副本不再由容器持有。
        if not creation_attempted or ("temporary_container_id" in container_journal
                                      and container_journal["temporary_container_id"] is None):
            try:
                for filename in credentials:
                    (temporary / filename).unlink(missing_ok=True)
                temporary.rmdir()
            except OSError as cleanup_error:
                if failure is not None:
                    raise failure from cleanup_error
                raise
    result = loads_strict_json(completed.stdout)
    if not isinstance(result, dict) or result.get("store") != operation.store:
        raise KnowledgeInstallationError("description_job_result_invalid")
    return {
        **result, "instance_id": installation.instance_resources.instance_id,
        "installed_source_commit": installation.source_commit,
    }


def _postgres_service_arguments(candidate: dict[str, Any]) -> list[str]:
    """由同一组件声明生成持久 PostgreSQL 的完整命令，供创建与访问核验共用。"""
    pg = candidate["components"]["postgresql-control-18.6"]["fixed_parameters"]
    arguments = [
        "-D",
        _POSTGRES_DATA_TARGET,
        "-c",
        "listen_addresses=*",
        "-c",
        "unix_socket_directories=",
        "-c",
        "log_min_error_statement=panic",
    ]
    for key in _PG_OPTIONS:
        value = pg[key]
        text = (
            ("on" if value else "off") if type(value) is bool else str(value).replace("GiB", "GB").replace("MiB", "MB")
        )
        arguments += ["-c", key + "=" + text]
    return arguments


def _read_postgres_hba_at(parent: int, leaf: str) -> bytes:
    """从已绑定 PGDATA 目录稳定读取单链接 999:999 0600 HBA，不接受数据库日志替代证据。"""
    descriptor = os.open(leaf, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    try:
        before = os.fstat(descriptor)
        if (
            not stat.S_ISREG(before.st_mode)
            or before.st_nlink != 1
            or (before.st_uid, before.st_gid, stat.S_IMODE(before.st_mode)) != (999, 999, 0o600)
            or not 1 <= before.st_size <= 65536
        ):
            raise KnowledgeInstallationError("installation_postgres_access_file_invalid")
        with os.fdopen(descriptor, "rb", closefd=False) as stream:
            raw = stream.read(65537)
        after = os.fstat(descriptor)
        named = os.stat(leaf, dir_fd=parent, follow_symlinks=False)
        if (
            len(raw) != before.st_size
            or not same_single_link_regular_file_v1(before, after)
            or not same_single_link_regular_file_v1(after, named)
        ):
            raise KnowledgeInstallationError("installation_postgres_access_policy_changed")
        return raw
    finally:
        os.close(descriptor)


def finalize_workbench_task_runtime(
    *,
    source_root: Path,
    knowledge_root: Path,
    run_ref: str,
    candidate_wheel: CandidateWheel,
    inputs: KnowledgeInstallation,
) -> None:
    """核对同轮工作台与知识制品身份，完整验证后激活知识目标。

    bootstrap 已完成工作台装配与 daemon-reload；此处不重装数据库或镜像，
    只核验已安装 helper 的候选字节，并由知识任务安装 Owner 完成最终验证。
    """
    from deploy.knowledge_base.host_python_archive import build_host_python_archive_v1
    from deploy.knowledge_base.install_tasks import (
        build_host_task_runtime_artifacts,
        finalize_task_runtime,
        host_python_install_files,
    )

    if (
        inputs.source_root != source_root
        or inputs.isolated_root != knowledge_root
        or inputs.run_ref != run_ref
        or inputs.source_commit != candidate_wheel.source_commit
        or inputs.runtime_candidate_identity != RuntimeCandidateIdentity.from_candidate(candidate_wheel)
    ):
        raise KnowledgeInstallationError("installation_workbench_candidate_mismatch")
    installer = LinuxKnowledgeInstaller(inputs)
    installer.candidate_wheel = candidate_wheel
    python_root = Path(installer.host_path(KNOWLEDGE_HOST_PYTHON_ROOT_PATH))
    _version, python_files = host_python_install_files(installer, python_root)
    host_artifacts = build_host_task_runtime_artifacts(
        inputs.source_root,
        source_commit=inputs.source_commit,
        candidate_wheel=candidate_wheel,
        approved_test_root=PurePosixPath(inputs.isolated_root),
        run_ref=inputs.run_ref,
        instance_resources=inputs.instance_resources,
    )
    for artifact in host_artifacts:
        path, content = artifact.target, artifact.content
        installed = read_trusted_root_regular_v1(Path(path), mode=0o750, maximum_bytes=16_777_216)
        if installed != content:
            raise KnowledgeInstallationError("installation_workbench_installed_candidate_mismatch")
    archive = read_trusted_root_regular_v1(
        Path(installer.host_path(KNOWLEDGE_HOST_PYTHON_STDLIB_ARCHIVE_PATH)), mode=0o644, maximum_bytes=33_554_432,
    )
    if archive != build_host_python_archive_v1(
        python_root, python_files, tuple(artifact.content for artifact in host_artifacts),
    ):
        raise KnowledgeInstallationError("installation_workbench_installed_candidate_mismatch")
    finalize_task_runtime(installer)


def main(
    argv: list[str] | None = None, *, candidate_wheel: CandidateWheel | None = None,
    configuration: dict[str, Any] | None = None, task_assets_document: dict[str, Any] | None = None,
    application_account_plan: ApplicationAccountPlan | None = None,
) -> int:
    """管理员显式安装时执行一次输入检查和资源准备，日常启停交给同一 systemd target。"""
    arguments = parse_install_arguments("knowledge", argv)
    try:
        if application_account_plan is not None and not arguments.preflight_static:
            raise KnowledgeInstallationError("installation_account_plan_only_for_preflight")
        configuration = read_install_json(arguments.config, 32768) if configuration is None else dict(configuration)
        installer = LinuxKnowledgeInstaller(KnowledgeInstallation.from_object(configuration))
        if candidate_wheel is None:
            raise KnowledgeInstallationError("installation_runtime_candidate_identity_required")
        runtime_identity = RuntimeCandidateIdentity.from_candidate(candidate_wheel)
        if (installer.inputs.source_commit != candidate_wheel.source_commit
                or installer.inputs.runtime_candidate_identity not in (None, runtime_identity)):
            raise KnowledgeInstallationError("installation_runtime_candidate_identity_mismatch")
        installer.candidate_wheel = candidate_wheel
        installer.preflight()
        from deploy.knowledge_base.install_tasks import KnowledgeTaskAssets, preflight_task_runtime_assets

        task_assets_document = (
            read_install_json(arguments.task_assets, 32768)
            if task_assets_document is None else dict(task_assets_document)
        )
        task_assets = KnowledgeTaskAssets.from_object(task_assets_document)
        # 可由离线输入判定的缺件和摘要错误必须早于知识实例数据写入及服务制品发布。
        host_artifacts = preflight_task_runtime_assets(
            installer,
            task_assets,
            application_account_plan=application_account_plan,
        )
        if arguments.preflight_static:
            print(json.dumps({"status": "verified", "scope": "static_installation_inputs"}))
            return 0
        # 安装锁由标准库 bootstrap 跨环境准备和全部制品发布持有。
        installer.require_protected_instances_unchanged()
        installer.prepare()
        model = installer.model()
        installer.networks()
        installer.initialize_postgres()
        installer.start_services(model)
        installer.wait_postgres()
        installer.require_postgres_client_access()
        installer.install_database()
        from deploy.knowledge_base.install_tasks import install_task_runtime

        install_task_runtime(installer, task_assets, host_artifacts=host_artifacts)
        service_installation = dict(configuration)
        service_installation["storage_capacity_profile"] = installer.inputs.storage_capacity_profile.value
        service_installation["protected_instances_digest"] = installer.protected_instances_digest
        service_installation["runtime_candidate_identity"] = runtime_identity.as_object()
        write_install_file(
            installer.inputs.isolated_root / "service-installation.json",
            canonical_json_bytes_v1(service_installation),
            mode=0o600,
        )
        write_install_file(
            installer.inputs.isolated_root / "task-assets.json",
            canonical_json_bytes_v1(task_assets_document),
            mode=0o600,
        )
        if not arguments.defer_finalization:
            from deploy.knowledge_base.install_tasks import finalize_task_runtime

            finalize_task_runtime(installer)
        print(
            json.dumps(
                {
                    "status": "installed",
                    "run_ref": installer.inputs.run_ref,
                    "knowledge_root": str(installer.inputs.isolated_root),
                    "knowledge_host_ports": [],
                }
            )
        )
        return 0
    except (KnowledgeInstallationError, ValueError, OSError, subprocess.TimeoutExpired) as error:
        reason = (
            str(error) if isinstance(error, KnowledgeInstallationError) else "installation_input_or_runtime_unavailable"
        )
        print(json.dumps({"status": "incomplete", "reason": reason}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit("请使用 scripts/install_knowledge_linux.py 标准库安装入口")
