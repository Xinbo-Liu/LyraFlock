"""安装知识任务的固定宿主入口、离线输入和 systemd 单元；不接受业务任务或任意命令。"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import subprocess
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from itertools import chain
from pathlib import Path, PurePosixPath
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from agent_contracts.deployment.knowledge_instance import KnowledgeInstanceResourcesV1
from agent_contracts.deployment.managed_sudo import render_managed_sudo_rules_v1
from agent_contracts.deployment.oci import (
    ContainerImageIdentityError,
    resolve_linux_amd64_oci_export_v1,
)
from agent_contracts.deployment.oci_artifact_files import (
    OciExportVerificationError,
    verify_linux_amd64_oci_export_files_v1,
)
from agent_contracts.deployment.python_runtime import (
    PythonRuntimeContractError,
    parse_python_runtime_requirement_document,
)
from agent_contracts.deployment.runtime_layout import (
    HOST_FINDMNT_EXECUTABLE_PATH,
    HOST_GROUPADD_EXECUTABLE_PATH,
    HOST_MOUNT_EXECUTABLE_PATH,
    HOST_MOUNTPOINT_EXECUTABLE_PATH,
    HOST_NOLOGIN_SHELL_PATH,
    HOST_PYTHON312_EXECUTABLE_PATH,
    HOST_SYSTEMCTL_EXECUTABLE_PATH,
    HOST_SYSTEMD_ESCAPE_EXECUTABLE_PATH,
    HOST_SYSTEMD_TMPFILES_EXECUTABLE_PATH,
    HOST_USERADD_EXECUTABLE_PATH,
    HOST_USERMOD_EXECUTABLE_PATH,
    HOST_VISUDO_EXECUTABLE_PATH,
    KNOWLEDGE_APPLICATION_READER_PATH,
    KNOWLEDGE_BINDING_RECORD_ROOT_PATH,
    KNOWLEDGE_HOST_PYTHON_ISOLATION_ARGUMENT_V1,
    KNOWLEDGE_HOST_PYTHON_ROOT_PATH,
    KNOWLEDGE_HOST_PYTHON_STDLIB_ARCHIVE_PATH,
    KNOWLEDGE_KBCTL_LAUNCH_PATH,
    KNOWLEDGE_KBCTL_SUDOERS_PATH,
    KNOWLEDGE_LIBEXEC_ROOT_PATH,
    KNOWLEDGE_MAINTENANCE_ACCOUNT_NAME_V1,
    KNOWLEDGE_MAINTENANCE_UID_V1,
    KNOWLEDGE_RUNTIME_ISOLATED_RELATIVE_ROOT,
    KNOWLEDGE_RUNTIME_SERVICE_UNIT_V1,
    KNOWLEDGE_SECRET_TMPFS_ROOT_PATH,
    KNOWLEDGE_SERVICE_GID_V1,
    KNOWLEDGE_SERVICE_GROUP_NAME_V1,
    KNOWLEDGE_SYSTEMD_TARGET_UNIT_V1,
    SYSTEMD_UNIT_ROOT_PATH,
    TMPFILES_CONFIG_ROOT_PATH,
)
from agent_contracts.deployment.runtime_layout import (
    WORKBENCH_MANAGED_FILE_HEADER as _MANAGED,
)

if TYPE_CHECKING:
    from deploy.knowledge_base.install_linux import LinuxKnowledgeInstaller
    from deploy.knowledge_base.install_query import KnowledgeQueryAssets
    from scripts.common.candidate_wheel import CandidateWheel

from agent_contracts.deployment.clamav import (
    CLAMAV_ENGINE_UNITS_V1,
    CLAMAV_SIGNATURE_MEMBER_NAMES_V1,
)
from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from deploy.application_identity import (
    ApplicationAccountPlan,
    application_identity,
    preflight_application_identity,
    validate_application_account_name,
)
from deploy.knowledge_base import KnowledgeInstallationError
from deploy.knowledge_base import installation_path as _path
from deploy.knowledge_base.binding_probe_artifact import (
    BindingProbeInstallArtifactV1,
    build_binding_probe_install_artifact_v1,
)
from deploy.knowledge_base.host_python_archive import build_host_python_archive_v1
from deploy.knowledge_base.install_support import (
    PYTHON_CAPABILITY_PROBE,
    RuntimeCandidateIdentity,
    ensure_directory,
    read_install_json,
    require_candidate_python_source,
    require_trusted_input,
    run_install_command,
    write_install_file,
)
from deploy.knowledge_base.kbctl_launch_artifact import (
    KbctlLaunchInstallArtifactV1,
    build_kbctl_launch_install_artifact_v1,
)
from deploy.knowledge_base.runtime_mounts import (
    persistent_task_mount_paths_v1,
    render_runtime_tmpfiles_v1,
    require_persistent_task_mounts_v1,
)
from deploy.knowledge_base.scan_engines import prepare_scan_engines, signature_lock, verified_signatures
from knowledge_base.adapters.execution.deployment_paths import bind_isolated_deployment_paths_v1
from knowledge_base.domain.governance.binding_identity import (
    KNOWLEDGE_DOCLING_WORKER_IMAGE_PROCEDURE_ID_V1,
    KNOWLEDGE_LOCAL_COMMAND_LAUNCHER_PROCEDURE_ID_V1,
    KNOWLEDGE_PROJECT_SERVICE_IMAGE_PROCEDURE_ID_V1,
)
from knowledge_base.domain.governance.control import (
    AdministrativeProcessingKindV1,
    InternalDueTaskSetV1,
    background_control_units_v1,
)
from runtime_control.identity import RuntimeAccountError
from scripts.common.candidate_wheel import (
    CandidateWheelError,
    decode_candidate_object,
    read_candidate_wheel,
    read_stable_bytes,
)

_LAUNCHER = str(KNOWLEDGE_KBCTL_LAUNCH_PATH)
_MAINTENANCE = " ".join(InternalDueTaskSetV1.QDRANT_CONTROL.arguments)


@dataclass(frozen=True, slots=True)
class KnowledgeTaskRuntimeArtifacts:
    """同一次预检得到的两个固定入口及宿主标准库字节。"""

    helpers: tuple[KbctlLaunchInstallArtifactV1, BindingProbeInstallArtifactV1]
    python_stdlib: bytes


@dataclass(frozen=True, slots=True)
class KnowledgeTaskAssets:
    """声明安装资产及可选原生应用操作者；容器实例使用固定应用数值身份。"""

    python_runtime_root: Path
    project_build_context: Path
    image_verification_root: Path
    project_oci_root: Path
    docling_oci_root: Path
    clamav_signature_files: Mapping[str, Path]
    operator_account: str | None
    query: KnowledgeQueryAssets | None = None

    @classmethod
    def read(cls, path: Path) -> KnowledgeTaskAssets:
        """拒绝额外配置、相对路径及非当前应用账号。"""
        return cls.from_object(read_install_json(path))

    @classmethod
    def from_object(cls, raw: Mapping[str, Any]) -> KnowledgeTaskAssets:
        """校验一份已经严格解码的资产快照，不重新打开输入或修改原对象。"""
        value = dict(raw)
        value.setdefault("query", None)
        if set(value) != set(cls.__dataclass_fields__):
            raise KnowledgeInstallationError("task_installation_fields_invalid")
        account = value.pop("operator_account")
        signatures = value.pop("clamav_signature_files")
        query = value.pop("query")
        from deploy.knowledge_base.install_query import KnowledgeQueryAssets
        if not isinstance(signatures, dict) or set(signatures) != set(CLAMAV_SIGNATURE_MEMBER_NAMES_V1):
            raise KnowledgeInstallationError("task_installation_signature_inventory_invalid")
        _validate_operator_account(account)
        return cls(
            **{name: _path(item) for name, item in value.items()},
            operator_account=account,
            clamav_signature_files=MappingProxyType({name: _path(path) for name, path in signatures.items()}),
            query=None if query is None else KnowledgeQueryAssets.read(query),
        )


def host_python_install_files(
    installer: LinuxKnowledgeInstaller, runtime_root: Path,
) -> tuple[str, list[tuple[Path, Path, int]]]:
    """按发布身份核对 Python 发行件并列出 3.12 ABI 安装成员，不触碰宿主解释器。"""

    require_trusted_input(runtime_root)
    release = read_install_json(installer.inputs.source_root / "release/current.json")
    try:
        requirement = parse_python_runtime_requirement_document(release).requirement
    except PythonRuntimeContractError as error:
        raise KnowledgeInstallationError("task_python_release_version_unsupported") from error
    if requirement.major_minor != "3.12":
        raise KnowledgeInstallationError("task_python_release_version_unsupported")
    expected_version = requirement.value
    stdlib = runtime_root / "lib/python3.12"
    required: tuple[Path, ...] = (
        runtime_root / "bin/python3.12",
        runtime_root / "lib/libpython3.12.so.1.0",
        stdlib / "encodings/__init__.py",
        stdlib / "importlib/__init__.py",
        stdlib / "os.py",
        stdlib / "json/__init__.py",
    )
    dynamic = stdlib / "lib-dynload"
    if not stdlib.is_dir() or not dynamic.is_dir():
        raise KnowledgeInstallationError("task_python_runtime_incomplete")
    require_trusted_input(stdlib)
    require_trusted_input(dynamic)
    # 宿主 ZIP 入口、socket、身份读取、密封内存、子进程和数据库扩展来自同一发行件。
    for module in ("fcntl", "_posixsubprocess", "_ssl", "_hashlib", "_socket", "array", "grp", "zlib"):
        matches = tuple(dynamic.glob(module + "*.so"))
        if len(matches) != 1:
            raise KnowledgeInstallationError("task_python_runtime_incomplete")
        required += matches
    selected = chain(required, stdlib.rglob("*"))
    files = []
    seen: set[Path] = set()
    for source in selected:
        if source in seen:
            continue
        seen.add(source)
        relative = source.relative_to(runtime_root)
        if "__pycache__" in relative.parts or "site-packages" in relative.parts:
            continue
        if source.suffix == ".pyc":
            # 候选能力探针尚未进入归档入口；无源码载荷必须在执行候选解释器前拒绝。
            if not source.with_suffix(".py").is_file():
                raise KnowledgeInstallationError("task_python_sourceless_bytecode_forbidden")
            continue
        try:
            require_trusted_input(source)
            info = source.lstat()
        except FileNotFoundError as error:
            raise KnowledgeInstallationError("task_python_runtime_incomplete") from error
        if stat.S_ISDIR(info.st_mode):
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise KnowledgeInstallationError("task_python_runtime_member_invalid")
        target = Path(installer.host_path(KNOWLEDGE_HOST_PYTHON_ROOT_PATH)) / relative
        files.append((source, target, 0o755 if relative.parts[0] == "bin" or ".so" in source.name else 0o644))
    if not all(path.is_file() for path in required):
        raise KnowledgeInstallationError("task_python_runtime_incomplete")
    return expected_version, files


def _remove_host_python_caches(target_root: Path) -> None:
    """更新专属标准库后删除旧缓存；root 独占父链和 fd 删除均不跟随目录链接。"""

    stdlib = target_root / "lib/python3.12"
    require_trusted_input(stdlib)
    caches = tuple(stdlib.rglob("__pycache__"))
    for cache in caches:
        require_trusted_input(cache)
        if not stat.S_ISDIR(cache.lstat().st_mode):
            raise KnowledgeInstallationError("task_python_cache_directory_invalid")
    for cache in caches:
        shutil.rmtree(cache)


def _require_unpacked_python_source(runtime_root: Path) -> None:
    """来源必须使用已核源码树，不能用优先加载的同名 ZIP 隐式替代安装输入。"""
    archive = runtime_root / KNOWLEDGE_HOST_PYTHON_STDLIB_ARCHIVE_PATH.relative_to(KNOWLEDGE_HOST_PYTHON_ROOT_PATH)
    try:
        archive.lstat()
    except FileNotFoundError:
        return
    raise KnowledgeInstallationError("task_python_source_archive_not_allowed")


def install_host_python(installer: LinuxKnowledgeInstaller, runtime_root: Path, *, standard_library: bytes) -> None:
    """将已预检 Python 安装到知识任务专属目录，并复核解释器与共享库身份。"""

    expected_version, files = host_python_install_files(installer, runtime_root)
    _require_unpacked_python_source(runtime_root)
    target_root = Path(installer.host_path(KNOWLEDGE_HOST_PYTHON_ROOT_PATH))
    ensure_directory(target_root.parent, mode=0o755)
    ensure_directory(target_root, mode=0o755)
    # 来源在安装时已由 root 接管；标准库和共享库先就位，解释器最后发布。
    executable = installer.host_path(HOST_PYTHON312_EXECUTABLE_PATH)
    for source, target, mode in sorted(files, key=lambda item: item[1] == executable):
        if target == Path(installer.host_path(HOST_PYTHON312_EXECUTABLE_PATH)):
            # 标准库与归档先完成发布；共享源码缓存不作为本次执行输入。
            _remove_host_python_caches(target_root)
            write_install_file(
                Path(installer.host_path(KNOWLEDGE_HOST_PYTHON_STDLIB_ARCHIVE_PATH)),
                standard_library, mode=0o644,
            )
        ensure_directory(target.parent, mode=0o755)
        write_install_file(target, source.read_bytes(), mode=mode)
    require_candidate_python_source(target_root)
    observed = run_install_command(
        str(installer.host_path(HOST_PYTHON312_EXECUTABLE_PATH)),
        KNOWLEDGE_HOST_PYTHON_ISOLATION_ARGUMENT_V1,
        "-c",
        PYTHON_CAPABILITY_PROBE, candidate_python_root=target_root,
    )
    if observed.splitlines() != [
        expected_version, str(target_root), str(target_root / "lib/libpython3.12.so.1.0"),
    ]:
        raise KnowledgeInstallationError("task_python_runtime_identity_mismatch")


def _probe_candidate_python(runtime_root: Path, expected_version: str) -> None:
    """源路径无写入运行候选解释器，先证明密封内存、pidfd 和所加载 libpython 身份。"""

    _require_unpacked_python_source(runtime_root)
    try:
        observed = run_install_command(
            str(runtime_root / "bin/python3.12"), KNOWLEDGE_HOST_PYTHON_ISOLATION_ARGUMENT_V1,
            "-c", PYTHON_CAPABILITY_PROBE,
            timeout=20, candidate_python_root=runtime_root,
        )
    except (OSError, UnicodeError, subprocess.TimeoutExpired) as error:
        raise KnowledgeInstallationError("task_python_candidate_probe_unavailable") from error
    except KnowledgeInstallationError as error:
        if str(error) == "task_python_candidate_source_invalid":
            raise
        raise KnowledgeInstallationError("task_python_candidate_capability_or_identity_invalid") from error
    if observed.splitlines() != [
        expected_version,
        str(runtime_root),
        str(runtime_root / "lib/libpython3.12.so.1.0"),
    ]:
        raise KnowledgeInstallationError("task_python_candidate_capability_or_identity_invalid")


def _accounts(installer: LinuxKnowledgeInstaller, operator_account: str | None) -> None:
    """固定服务身份与工作台应用账号分组；不授予 Docker 访问能力。"""
    import grp
    import pwd

    if operator_account is not None:
        _preflight_operator_account(operator_account)
    group_specs = (
        (KNOWLEDGE_SERVICE_GROUP_NAME_V1, KNOWLEDGE_SERVICE_GID_V1),
        (installer.resources.operator_group, installer.resources.operator_gid),
    )
    for name, gid in group_specs:
        try:
            group = grp.getgrnam(name)
        except KeyError:
            run_install_command(str(HOST_GROUPADD_EXECUTABLE_PATH), "--system", "--gid", str(gid), name)
            group = grp.getgrnam(name)
        if group.gr_gid != gid:
            raise KnowledgeInstallationError("task_group_identity_conflict")
    try:
        maintenance = pwd.getpwnam(KNOWLEDGE_MAINTENANCE_ACCOUNT_NAME_V1)
    except KeyError:
        run_install_command(
            str(HOST_USERADD_EXECUTABLE_PATH),
            "--system",
            "--uid",
            str(KNOWLEDGE_MAINTENANCE_UID_V1),
            "--gid",
            str(KNOWLEDGE_SERVICE_GID_V1),
            "--no-create-home",
            "--shell",
            str(HOST_NOLOGIN_SHELL_PATH),
            KNOWLEDGE_MAINTENANCE_ACCOUNT_NAME_V1,
        )
        maintenance = pwd.getpwnam(KNOWLEDGE_MAINTENANCE_ACCOUNT_NAME_V1)
    if (maintenance.pw_uid, maintenance.pw_gid, maintenance.pw_shell) != (
        KNOWLEDGE_MAINTENANCE_UID_V1, KNOWLEDGE_SERVICE_GID_V1, str(HOST_NOLOGIN_SHELL_PATH)
    ):
        raise KnowledgeInstallationError("task_maintenance_identity_conflict")
    if operator_account is None:
        # 未声明原生应用操作者时不添加工作台账户；维护身份仍不能经 Docker 越过实例边界。
        try:
            docker_gid = grp.getgrnam("docker").gr_gid
        except KeyError:
            return
        if docker_gid in os.getgrouplist(maintenance.pw_name, maintenance.pw_gid):
            raise KnowledgeInstallationError("task_operator_or_maintenance_has_docker_access")
        return
    operator = pwd.getpwnam(operator_account)
    operator_group_ids = os.getgrouplist(operator_account, operator.pw_gid)
    if KNOWLEDGE_SERVICE_GID_V1 in operator_group_ids:
        raise KnowledgeInstallationError("task_operator_identity_conflict")
    try:
        docker_gid = grp.getgrnam("docker").gr_gid
    except KeyError:
        docker_gid = -1
    if docker_gid in {*operator_group_ids, *os.getgrouplist(maintenance.pw_name, maintenance.pw_gid)}:
        raise KnowledgeInstallationError("task_operator_or_maintenance_has_docker_access")
    if installer.resources.operator_gid not in operator_group_ids:
        run_install_command(
            str(HOST_USERMOD_EXECUTABLE_PATH),
            "--append",
            "--groups",
            installer.resources.operator_group,
            operator_account,
        )


def _validate_operator_account(account: object) -> None:
    """在任何宿主操作前拒绝无效的账号名。"""
    try:
        validate_application_account_name(account)
    except RuntimeAccountError as error:
        raise KnowledgeInstallationError("task_installation_operator_invalid") from error


def _preflight_operator_account(account: str, plan: ApplicationAccountPlan | None = None) -> None:
    """知识预检核对既有非登录账号或应用方绑定的首装计划；此入口不创建账号。"""
    try:
        preflight_application_identity(account, plan)
    except RuntimeAccountError as error:
        raise KnowledgeInstallationError("task_operator_identity_conflict") from error


def _mount_unit(
    target: Path, *, source: Path | None = None, private_secrets: bool = False, persistent_write: bool = False,
    parent_unit: str | None = None,
    target_unit: str = KNOWLEDGE_SYSTEMD_TARGET_UNIT_V1,
) -> str:
    """使用系统原生 mount 单元保存挂载关系；重启后无需临时 namespace 或常驻辅助进程。"""
    if persistent_write and (source is None or private_secrets or not source.is_dir()):
        raise KnowledgeInstallationError("task_recovery_mount_source_invalid")
    if parent_unit is not None and (
        not parent_unit.endswith(".mount") or any(char.isspace() or char in '%"' for char in parent_unit)
    ):
        raise KnowledgeInstallationError("task_mount_parent_unit_invalid")
    for path in (target,) if source is None else (target, source):
        if any(char.isspace() or char in '%"\\' for char in str(path)):
            raise KnowledgeInstallationError("task_mount_path_contains_systemd_syntax")
    file_mount = source is not None and source.is_file()
    if not target.exists():
        if file_mount:
            ensure_directory(target.parent)
            write_install_file(target, b"")
        else:
            ensure_directory(target, mode=0o700 if persistent_write else 0o750)
    mounted = subprocess.run(
        (str(HOST_MOUNTPOINT_EXECUTABLE_PATH), "--quiet", str(target)),
        capture_output=True,
        timeout=10,
        check=False,
    )
    if mounted.returncode not in (0, 32):
        raise KnowledgeInstallationError("task_mount_inspection_failed")
    if mounted.returncode != 0:
        if file_mount:
            if not target.is_file() or target.is_symlink():
                raise KnowledgeInstallationError("task_file_mount_target_invalid")
        else:
            ensure_directory(target, mode=0o700 if persistent_write else 0o750)
            if any(target.iterdir()):
                raise KnowledgeInstallationError("task_mount_target_not_empty")
    name = run_install_command(str(HOST_SYSTEMD_ESCAPE_EXECUTABLE_PATH), "--path", "--suffix=mount", str(target))
    options = "bind,ro,nosuid,nodev,noexec" if source else (
        "mode=0700,size=64M,nodev,nosuid,noexec" if private_secrets else "mode=0700,size=2G,nodev,nosuid,noexec"
    )
    what = str(source) if source else "tmpfs"
    if source is not None:
        require_trusted_input(source)
        if persistent_write:
            info = source.lstat()
            if (not stat.S_ISDIR(info.st_mode) or (info.st_uid, info.st_gid) != (0, 0)
                    or stat.S_IMODE(info.st_mode) != 0o700):
                raise KnowledgeInstallationError("task_recovery_mount_source_invalid")
        if mounted.returncode == 0 and not os.path.samestat(source.stat(), target.stat()):
            raise KnowledgeInstallationError("task_mount_target_conflict")
    if mounted.returncode == 0:
        facts = _json_mount(target)
        required = {"rw" if persistent_write or source is None else "ro", "nosuid", "nodev", "noexec"}
        if not required.issubset(set(facts["options"].split(","))) or source is None and facts["fstype"] != "tmpfs":
            raise KnowledgeInstallationError("task_mount_options_conflict")
        if persistent_write and facts["fstype"] in {"tmpfs", "ramfs"}:
            raise KnowledgeInstallationError("task_recovery_mount_source_invalid")
        if source is None:
            # 内容代理需容纳锁定特征库、最多 500 MiB 解析结果及元数据；上限不预占内存。
            expected_bytes = (64 if private_secrets else 2048) * 1024 * 1024
            filesystem = os.statvfs(target)
            actual_bytes = filesystem.f_blocks * filesystem.f_frsize
            if actual_bytes > expected_bytes:
                raise KnowledgeInstallationError("task_mount_capacity_conflict")
            if actual_bytes < expected_bytes:
                run_install_command(str(HOST_MOUNT_EXECUTABLE_PATH), "--options", "remount," + options, str(target))
            os.chmod(target, 0o700)
    if persistent_write:
        options = "bind,rw,nosuid,nodev,noexec"
    parent_dependency = "" if parent_unit is None else f"Requires={parent_unit}\nAfter={parent_unit}\n"
    write_only = "ReadWriteOnly=yes\n" if persistent_write else ""
    raw = _MANAGED + (
        f"[Unit]\nDescription=LyraFlock knowledge task input\n{parent_dependency}"
        f"PartOf={target_unit}\n\n"
        f"[Mount]\nWhat={what}\nWhere={target}\nType={'none' if source else 'tmpfs'}\n"
        f"Options={options}\nDirectoryMode=0700\n{write_only}\n"
        f"[Install]\nWantedBy={target_unit}\n"
    )
    write_install_file(Path(SYSTEMD_UNIT_ROOT_PATH) / name, raw.encode(), mode=0o644, managed=True)
    return name


def _json_mount(target: Path) -> dict[str, str]:
    """读取精确挂载点，不把上层文件系统误认为已经挂载的任务输入。"""
    value = json.loads(
        run_install_command(str(HOST_FINDMNT_EXECUTABLE_PATH),
            "--json", "--mountpoint", str(target), "--output", "FSTYPE,OPTIONS")
    )
    rows = value.get("filesystems")
    if not isinstance(rows, list) or len(rows) != 1 or set(rows[0]) != {"fstype", "options"}:
        raise KnowledgeInstallationError("task_mount_inspection_invalid")
    return {name: str(item) for name, item in rows[0].items()}


def _freeze_input_tree(root: Path) -> None:
    """安装时接管只读构建输入的文件权限，内容摘要仍由已有独立绑定检查器验证。"""
    require_trusted_input(root)
    for entry in chain((root,), root.rglob("*")):
        info = entry.lstat()
        if (info.st_uid, info.st_gid) != (0, 0) or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
            raise KnowledgeInstallationError("task_input_tree_owner_or_type_invalid")
        if stat.S_ISREG(info.st_mode) and info.st_nlink != 1:
            raise KnowledgeInstallationError("task_input_tree_hardlink_invalid")
        entry.chmod(0o750 if stat.S_ISDIR(info.st_mode) else 0o444)


def _preflight_input_tree(root: Path) -> None:
    """在安装变更前只读检查挂载来源；不能先改权限再掩盖不可信成员。"""

    require_trusted_input(root)
    for entry in chain((root,), root.rglob("*")):
        info = entry.lstat()
        if (
            (info.st_uid, info.st_gid) != (0, 0)
            or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode))
            or stat.S_IMODE(info.st_mode) & 0o022
            or (stat.S_ISREG(info.st_mode) and info.st_nlink != 1)
        ):
            raise KnowledgeInstallationError("task_input_tree_owner_or_type_invalid")


def _verified_signatures(
    installer: LinuxKnowledgeInstaller, assets: KnowledgeTaskAssets,
) -> Iterator[tuple[str, bytes]]:
    return verified_signatures(
        assets.clamav_signature_files, signature_lock(installer.inputs.source_root), require_trusted_input,
    )


def _install_scan_engines(installer: LinuxKnowledgeInstaller, assets: KnowledgeTaskAssets) -> None:
    """将已验签的阶段服务交给此安装使用的宿主监督器。"""
    with bind_isolated_deployment_paths_v1(
        approved_test_root=installer.inputs.isolated_root, run_ref=installer.inputs.run_ref,
        instance_resources=installer.resources,
    ) as paths:
        component, inspection, engines = prepare_scan_engines(
            source_root=installer.inputs.source_root, sources=assets.clamav_signature_files,
            host_path=installer.host_path, approved_root=paths.approved_root,
            check_path=require_trusted_input, updating=False,
        )
        installer.images[component] = inspection
        for engine in engines:
            installer.service(engine.name, component, **engine.native_service())


def _require_task_recovery_sources(installer: LinuxKnowledgeInstaller) -> None:
    """新实例只接纳空任务目录，运行中的恢复记录由服务自身管理。"""
    for _target, source in persistent_task_mount_paths_v1(installer.run_root):
        try:
            if source.resolve() != source:
                raise KnowledgeInstallationError("task_recovery_source_invalid")
            info = source.lstat()
        except FileNotFoundError:
            continue
        except (OSError, RuntimeError) as error:
            raise KnowledgeInstallationError("task_recovery_source_invalid") from error
        if (not stat.S_ISDIR(info.st_mode) or (info.st_uid, info.st_gid) != (0, 0)
                or stat.S_IMODE(info.st_mode) != 0o700):
            raise KnowledgeInstallationError("task_recovery_source_invalid")
        try:
            if any(source.iterdir()):
                raise KnowledgeInstallationError("task_recovery_source_not_empty")
        except OSError as error:
            raise KnowledgeInstallationError("task_recovery_source_invalid") from error


def build_host_task_runtime_artifacts(
    repository_root: Path,
    *,
    source_commit: str,
    candidate_wheel: CandidateWheel,
    approved_test_root: PurePosixPath,
    run_ref: str,
    instance_resources: KnowledgeInstanceResourcesV1 | None = None,
) -> tuple[KbctlLaunchInstallArtifactV1, BindingProbeInstallArtifactV1]:
    """用同一 wheel 构建两个固定入口，探针摘要绑定 launcher 原字节。"""
    if candidate_wheel.source_commit != source_commit:
        raise KnowledgeInstallationError("task_candidate_source_commit_mismatch")
    launcher = build_kbctl_launch_install_artifact_v1(
        repository_root,
        candidate_wheel=candidate_wheel,
        approved_test_root=approved_test_root,
        run_ref=run_ref,
        instance_resources=instance_resources,
    )
    probe = build_binding_probe_install_artifact_v1(
        repository_root,
        source_commit=source_commit,
        candidate_wheel=candidate_wheel,
        launcher=launcher,
        approved_test_root=approved_test_root,
        run_ref=run_ref,
        instance_resources=instance_resources,
    )
    return launcher, probe


def publish_task_runtime_host_artifacts(
    host_artifacts: tuple[KbctlLaunchInstallArtifactV1, BindingProbeInstallArtifactV1],
) -> None:
    """仅原子发布两个固定 root helper，不装配知识数据、任务资源或服务。"""
    if (
        not isinstance(host_artifacts, tuple)
        or len(host_artifacts) != 2
        or not isinstance(host_artifacts[0], KbctlLaunchInstallArtifactV1)
        or not isinstance(host_artifacts[1], BindingProbeInstallArtifactV1)
    ):
        raise KnowledgeInstallationError("task_host_runtime_artifacts_invalid")
    for artifact in host_artifacts:
        write_install_file(
            Path(artifact.target),
            artifact.content,
            uid=artifact.owner_uid,
            gid=artifact.owner_gid,
            mode=artifact.mode,
        )


def preflight_task_runtime_assets(
    installer: LinuxKnowledgeInstaller, assets: KnowledgeTaskAssets, *,
    application_account_plan: ApplicationAccountPlan | None = None,
) -> KnowledgeTaskRuntimeArtifacts:
    """核验离线输入并构造配对宿主入口与原生标准库归档；此阶段不发布文件。"""
    _validate_operator_account(assets.operator_account)
    if application_account_plan is not None and application_account_plan.name != assets.operator_account:
        raise KnowledgeInstallationError("task_operator_identity_conflict")
    if assets.operator_account is not None:
        _preflight_operator_account(assets.operator_account, application_account_plan)
    _require_task_recovery_sources(installer)

    for root in (assets.project_build_context, assets.project_oci_root, assets.docling_oci_root):
        _preflight_input_tree(root)
    expected_version, python_files = host_python_install_files(installer, assets.python_runtime_root)
    _probe_candidate_python(assets.python_runtime_root, expected_version)
    require_trusted_input(assets.image_verification_root)
    for name in ("project-service-image.json", "docling-worker-image.json",
                 "docling-worker-runtime-check.json"):
        source = assets.image_verification_root / name
        require_trusted_input(source)
        if name == "docling-worker-runtime-check.json":
            read_install_json(source)

    # 核验项目镜像上下文及随镜像分发的清单副本，再与宿主候选交叉校验。
    image_manifest_path = assets.image_verification_root / "build-input-manifest.json"
    project_manifest_path = installer.inputs.project_build_manifest
    require_trusted_input(image_manifest_path)
    require_trusted_input(project_manifest_path)
    try:
        image_candidate = read_candidate_wheel(
            assets.project_build_context,
            manifest_path=project_manifest_path,
        )
        manifest_copy = read_stable_bytes(image_manifest_path, maximum=4 * 1024 * 1024)
    except KnowledgeInstallationError:
        raise
    except (CandidateWheelError, KeyError, OSError, RuntimeError, TypeError, ValueError) as error:
        raise KnowledgeInstallationError("task_build_input_manifest_mismatch") from error
    if (
        image_candidate.source_commit != installer.inputs.source_commit
        or "sha256:" + hashlib.sha256(manifest_copy).hexdigest() != image_candidate.manifest_digest
    ):
        raise KnowledgeInstallationError("task_build_input_manifest_mismatch")

    for code, root in (("project-service", assets.project_oci_root), ("docling-worker", assets.docling_oci_root)):
        record = assets.image_verification_root / (code + "-image.json")
        require_trusted_input(record)
        index_digest, manifest_digest = _image_record_digests(
            record,
            expected_source_commit=installer.inputs.source_commit if code == "project-service" else None,
        )
        # 生成器与安装器共用流式全闭包校验，转运后只核一次原始来源，不缓存可变文件。
        try:
            verified_index = verify_linux_amd64_oci_export_files_v1(
                root=root, expected_manifest_digest=manifest_digest,
            )
        except OciExportVerificationError as error:
            raise KnowledgeInstallationError("task_oci_export_invalid:" + str(error)) from error
        if verified_index != index_digest:
            raise KnowledgeInstallationError("task_oci_export_index_not_registered")

    candidate = installer.candidate_wheel or image_candidate
    if candidate.source_commit != installer.inputs.source_commit:
        raise KnowledgeInstallationError("task_candidate_source_commit_mismatch")
    if (image_candidate.context_root != assets.project_build_context
            or RuntimeCandidateIdentity.from_candidate(candidate) != RuntimeCandidateIdentity.from_candidate(
                image_candidate,
            )):
        raise KnowledgeInstallationError("task_candidate_snapshot_changed")
    if (installer.inputs.runtime_candidate_identity is not None
            and installer.inputs.runtime_candidate_identity != RuntimeCandidateIdentity.from_candidate(candidate)):
        raise KnowledgeInstallationError("task_candidate_snapshot_changed")
    for _name, _raw in _verified_signatures(installer, assets):
        pass
    if assets.query is not None:
        from deploy.knowledge_base.install_query import preflight_query_runtime_assets

        preflight_query_runtime_assets(
            installer, assets.query, application_account=assets.operator_account,
            application_account_plan=application_account_plan,
        )
    host_artifacts = build_host_task_runtime_artifacts(
        installer.inputs.source_root,
        source_commit=installer.inputs.source_commit,
        candidate_wheel=candidate,
        approved_test_root=PurePosixPath(installer.inputs.isolated_root),
        run_ref=installer.inputs.run_ref,
        instance_resources=installer.resources,
    )
    return KnowledgeTaskRuntimeArtifacts(
        helpers=host_artifacts,
        python_stdlib=build_host_python_archive_v1(
            assets.python_runtime_root, python_files, tuple(artifact.content for artifact in host_artifacts),
        ),
    )


def _image_record_digests(
    record: Path, *, expected_source_commit: str | None = None,
) -> tuple[str, str]:
    """从同一稳定字节快照核对构建记录身份及可选来源，返回选中索引和平台 manifest。"""

    try:
        raw = read_stable_bytes(record, maximum=4 * 1024 * 1024)
        binding = decode_candidate_object(raw)
    except (CandidateWheelError, KeyError, OSError, RuntimeError, TypeError, ValueError) as error:
        raise KnowledgeInstallationError("task_oci_record_identity_invalid") from error
    record_body = {name: value for name, value in binding.items() if name != "record_digest"}
    try:
        record_canonical = canonical_json_bytes_v1(binding)
        expected_record_digest = "sha256:" + hashlib.sha256(canonical_json_bytes_v1(record_body)).hexdigest()
    except (TypeError, ValueError) as error:
        raise KnowledgeInstallationError("task_oci_record_identity_invalid") from error
    if binding.get("record_digest") != expected_record_digest or raw != record_canonical:
        raise KnowledgeInstallationError("task_oci_record_identity_invalid")
    if expected_source_commit is not None and binding.get("source_commit") != expected_source_commit:
        raise KnowledgeInstallationError("task_build_input_manifest_mismatch")
    expected = binding.get("final_oci_index_digest")
    expected_manifest = binding.get("final_linux_amd64_manifest_digest")
    if (
        not isinstance(expected, str)
        or not expected.startswith("sha256:")
        or len(expected) != 71
        or any(char not in "0123456789abcdef" for char in expected[7:])
    ):
        raise KnowledgeInstallationError("task_oci_record_digest_invalid")
    if (not isinstance(expected_manifest, str) or not expected_manifest.startswith("sha256:")
            or len(expected_manifest) != 71
            or any(char not in "0123456789abcdef" for char in expected_manifest[7:])):
        raise KnowledgeInstallationError("task_oci_record_digest_invalid")
    return expected, expected_manifest


def _oci_index_overlay(root: Path, record: Path) -> Path | None:
    """复用共享 OCI 解析器，将构建记录选中的内层索引挂载到运行视图。"""

    expected, expected_manifest = _image_record_digests(record)
    outer_path = root / "index.json"
    require_trusted_input(outer_path)
    if outer_path.stat().st_size > 16 * 1024 * 1024:
        raise KnowledgeInstallationError("task_oci_export_index_invalid")
    outer = outer_path.read_bytes()

    def read_blob(digest: str, size: int) -> bytes:
        blob = root / "blobs/sha256" / digest.removeprefix("sha256:")
        require_trusted_input(blob)
        if blob.stat().st_size != size:
            raise KnowledgeInstallationError("task_oci_export_index_digest_mismatch")
        return blob.read_bytes()

    try:
        lock, _, _ = resolve_linux_amd64_oci_export_v1(outer, read_index_blob=read_blob)
    except ContainerImageIdentityError as error:
        raise KnowledgeInstallationError("task_oci_export_index_invalid") from error
    if lock.oci_index_digest != expected or lock.linux_amd64_manifest_digest != expected_manifest:
        raise KnowledgeInstallationError("task_oci_export_index_not_registered")
    if "sha256:" + hashlib.sha256(outer).hexdigest() == expected:
        return None
    return root / "blobs/sha256" / expected.removeprefix("sha256:")


def install_task_runtime(
    installer: LinuxKnowledgeInstaller, assets: KnowledgeTaskAssets, *,
    host_artifacts: KnowledgeTaskRuntimeArtifacts,
) -> None:
    """装配任务输入、固定单元与查询运行时并核验镜像；最终装配入口负责 launcher 核验与目标激活。"""
    target_unit = installer.resources.target_unit
    runtime_unit = installer.unit(KNOWLEDGE_RUNTIME_SERVICE_UNIT_V1)
    _validate_operator_account(assets.operator_account)
    _accounts(installer, assets.operator_account)
    install_host_python(installer, assets.python_runtime_root, standard_library=host_artifacts.python_stdlib)
    write_install_file(
        installer.host_path(KNOWLEDGE_APPLICATION_READER_PATH),
        canonical_json_bytes_v1(
            {
                "schema_version": 2,
                "network_plan": installer.resources.network_plan.to_json_object(),
                "application_uid": application_identity(assets.operator_account)[0],
            }
        ),
    )
    data = installer.run_root / "data/lyraflock-kb"
    for name in ("cas", "canonical", "snapshot-staging", "snapshot-staging/build"):
        ensure_directory(data / name, mode=0o700)
    ensure_directory(data / "inbox", gid=KNOWLEDGE_SERVICE_GID_V1)
    _install_scan_engines(installer, assets)
    ensure_directory(Path(installer.host_path(KNOWLEDGE_LIBEXEC_ROOT_PATH)))
    publish_task_runtime_host_artifacts(host_artifacts.helpers)
    policy = _MANAGED + render_managed_sudo_rules_v1(
        "knowledge_operator", denied_arguments=InternalDueTaskSetV1.QDRANT_CONTROL.arguments,
        instance_resources=installer.resources,
    )
    sudoers = Path(installer.host_path(KNOWLEDGE_KBCTL_SUDOERS_PATH))
    # 用临时同字节文件先检查语法，再发布。启动器仍独立拒绝 sudo 进入内部命令。
    pending = installer.config / "kbctl-sudoers-check"
    write_install_file(pending, policy.encode(), mode=0o440, managed=True)
    run_install_command(str(HOST_VISUDO_EXECUTABLE_PATH), "--check", "--file", str(pending))
    write_install_file(sudoers, policy.encode(), mode=0o440, managed=True)
    pending.unlink()
    state = ensure_directory(installer.run_root / "state/lyraflock-kb")
    ensure_directory(installer.host_path(KNOWLEDGE_BINDING_RECORD_ROOT_PATH))
    records = ensure_directory(state / "image-build-verification-records")
    require_trusted_input(assets.image_verification_root)
    for filename in (
        "project-service-image.json",
        "docling-worker-image.json",
        "docling-worker-runtime-check.json",
        "build-input-manifest.json",
    ):
        source = assets.image_verification_root / filename
        require_trusted_input(source)
        write_install_file(
            records / filename, source.read_bytes(), mode=0o440,
        )
    for input_root in (assets.project_build_context, assets.project_oci_root, assets.docling_oci_root):
        _freeze_input_tree(input_root)
    runtime = installer.run_root / Path(KNOWLEDGE_RUNTIME_ISOLATED_RELATIVE_ROOT)
    persistent_bindings = persistent_task_mount_paths_v1(installer.run_root)
    _require_task_recovery_sources(installer)
    for _target, source in persistent_bindings:
        ensure_directory(source, mode=0o700)
    parent_mount = _mount_unit(runtime, target_unit=target_unit)
    mounts = [
        _mount_unit(state / "build-inputs/project-service",
                    source=assets.project_build_context, target_unit=target_unit),
        _mount_unit(state / "oci/project-service", source=assets.project_oci_root, target_unit=target_unit),
        _mount_unit(state / "oci/docling-worker", source=assets.docling_oci_root, target_unit=target_unit),
        parent_mount,
        *(
            _mount_unit(target, source=source, persistent_write=True, parent_unit=parent_mount, target_unit=target_unit)
            for target, source in persistent_bindings
        ),
        _mount_unit(
            runtime / KNOWLEDGE_SECRET_TMPFS_ROOT_PATH.name,
            private_secrets=True,
            parent_unit=parent_mount,
            target_unit=target_unit,
        ),
    ]
    for code, oci_root in (("project-service", assets.project_oci_root), ("docling-worker", assets.docling_oci_root)):
        overlay = _oci_index_overlay(oci_root, records / (code + "-image.json"))
        if overlay is not None:
            mounts.append(_mount_unit(state / "oci" / code / "index.json", source=overlay, target_unit=target_unit))
    tmpfiles = render_runtime_tmpfiles_v1(installer.run_root)
    tmpfiles_path = Path(TMPFILES_CONFIG_ROOT_PATH) / f"lyraflock-{installer.resources.instance_id}-kb.conf"
    write_install_file(tmpfiles_path, tmpfiles.encode(), mode=0o644, managed=True)
    preparation = _MANAGED + (
        "[Unit]\nDescription=LyraFlock knowledge task runtime directories\n"
        f"Requires={' '.join(mounts)}\nAfter={' '.join(mounts)}\nPartOf={target_unit}\n\n"
        "[Service]\nType=oneshot\nRemainAfterExit=yes\nUser=root\nGroup=root\n"
        f"ExecStart={HOST_SYSTEMD_TMPFILES_EXECUTABLE_PATH} --create {tmpfiles_path}\n\n"
        f"[Install]\nWantedBy={target_unit}\n"
    )
    write_install_file(Path(SYSTEMD_UNIT_ROOT_PATH) / runtime_unit,
           preparation.encode(), mode=0o644, managed=True)
    processing_units = tuple(
        (
            kind.template_unit_code,
            " ".join(("internal", kind.internal_command.value, "--operation-ref", "%i")),
        )
        for kind in AdministrativeProcessingKindV1
    )
    for code, arguments in (
        *((item.unit_code, " ".join(item.arguments)) for item in background_control_units_v1()),
        *processing_units,
    ):
        unit_name = installer.resources.managed_unit_prefix + code + ".service"
        unit = _MANAGED + (
            f"[Unit]\nDescription=LyraFlock knowledge {code}\nAfter={runtime_unit} docker.service\n"
            f"Requires={runtime_unit} docker.service\n"
            f"PartOf={target_unit}\n\n"
            "[Service]\nType=oneshot\nRemainAfterExit=no\nUser=root\nGroup=root\nNoNewPrivileges=true\n"
            f"ExecStart={str(installer.host_path(KNOWLEDGE_KBCTL_LAUNCH_PATH))} {arguments}\n"
            "TimeoutStartSec=infinity\nSendSIGKILL=no\nStandardOutput=journal\nStandardError=journal\n"
            f"LogNamespace={installer.resources.journal_namespace}\n"
        )
        # 执行与收尾由原阶段期限负责；停机超时报错但不能强杀后伪装资源已经结清。
        write_install_file(Path(SYSTEMD_UNIT_ROOT_PATH) / unit_name, unit.encode(), mode=0o644, managed=True)
    for item in background_control_units_v1():
        code = item.unit_code
        service_unit = installer.resources.managed_unit_prefix + code + ".service"
        # 即时唤醒沿用原服务；恢复巡检从服务结束重新计时，避免整分钟补触发抢占下一阶段。
        timer = _MANAGED + (
            f"[Unit]\nDescription=LyraFlock knowledge {code} schedule\nPartOf={target_unit}\n\n"
            "[Timer]\nOnActiveSec=1s\nOnUnitInactiveSec=60s\nAccuracySec=1s\nRandomizedDelaySec=0\n"
            f"Unit={service_unit}\n\n[Install]\nWantedBy={target_unit}\n"
        )
        write_install_file(Path(SYSTEMD_UNIT_ROOT_PATH) / (installer.resources.managed_unit_prefix + code + ".timer"),
               timer.encode(), mode=0o644, managed=True)
    run_install_command(str(HOST_SYSTEMCTL_EXECUTABLE_PATH), "daemon-reload")
    run_install_command(str(HOST_SYSTEMCTL_EXECUTABLE_PATH), "enable", "--now", *mounts, runtime_unit)
    require_persistent_task_mounts_v1(installer.run_root)
    run_install_command(str(HOST_SYSTEMD_TMPFILES_EXECUTABLE_PATH), "--create", str(tmpfiles_path))
    _verify_installed_bindings(installer, procedures=(
        KNOWLEDGE_PROJECT_SERVICE_IMAGE_PROCEDURE_ID_V1, KNOWLEDGE_DOCLING_WORKER_IMAGE_PROCEDURE_ID_V1,
    ))
    if assets.query is not None:
        from deploy.knowledge_base.install_query import install_query_runtime

        install_query_runtime(installer, assets.query, application_account=assets.operator_account)
    print(json.dumps({"task_runtime": "installed", "maintenance_timer": "not_started"}))


def finalize_task_runtime(installer: LinuxKnowledgeInstaller) -> None:
    """完整核验已装配角色后激活固定目标；评测周期仍由显式启动的校准策略启用。"""
    # 在真实运行挂载就绪后发布基线，防止记录落入 tmpfs 下层。
    run_install_command(str(HOST_SYSTEMCTL_EXECUTABLE_PATH), "start", installer.unit(KNOWLEDGE_RUNTIME_SERVICE_UNIT_V1))
    require_persistent_task_mounts_v1(installer.run_root)
    _verify_installed_bindings(installer, procedures=(KNOWLEDGE_LOCAL_COMMAND_LAUNCHER_PROCEDURE_ID_V1,))
    # 安装过程中挂载准备单元会单独启动；常驻扫描引擎仅随核验完成的知识目标启动。
    run_install_command(str(HOST_SYSTEMCTL_EXECUTABLE_PATH),
        "enable", *(installer.unit(unit) for _, unit in CLAMAV_ENGINE_UNITS_V1))
    run_install_command(str(HOST_SYSTEMCTL_EXECUTABLE_PATH), "enable", "--now", installer.resources.target_unit)


def _verify_installed_bindings(
    installer: LinuxKnowledgeInstaller, *, procedures: tuple[str, ...] = (
        KNOWLEDGE_PROJECT_SERVICE_IMAGE_PROCEDURE_ID_V1,
        KNOWLEDGE_DOCLING_WORKER_IMAGE_PROCEDURE_ID_V1,
        KNOWLEDGE_LOCAL_COMMAND_LAUNCHER_PROCEDURE_ID_V1,
    ),
) -> None:
    """安装时完整核验镜像资产，随后检查宿主；日常任务只复核这些安装事实的当前身份。"""
    from knowledge_base.adapters.execution.linux_launcher_proofs import run_binding_probe_v1
    from knowledge_base.adapters.filesystem.version_baseline import KnowledgeContractBaselineResolverV1
    from knowledge_base.adapters.governance.binding_probe import _resolve_procedure_v1

    with bind_isolated_deployment_paths_v1(
        approved_test_root=installer.inputs.isolated_root, run_ref=installer.inputs.run_ref,
        instance_resources=installer.resources,
    ) as paths:
        resolver = KnowledgeContractBaselineResolverV1(deployment_paths=paths)
        resolver.resolve_and_publish()
        for procedure in procedures:
            selected = _resolve_procedure_v1(installer.candidate, procedure)
            request = {"procedure_id": procedure,
                       "frozen_input_digest": paths.bind_input_digest(selected.frozen_input_digest)}
            try:
                run_binding_probe_v1(canonical_json_bytes_v1(request), deployment_paths=paths, timeout_seconds=30)
            except (OSError, ValueError) as error:
                write_install_file(installer.run_root / "task-binding-installation.log", b"binding check failed\n",
                       mode=0o600, replace_existing=True)
                raise KnowledgeInstallationError("installation_task_binding_failed:" + selected.binding_id) from error
