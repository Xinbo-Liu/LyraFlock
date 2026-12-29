"""按工作台目录、systemd 单元和文件摘要生成知识维护核验所需的应用绑定。"""

from __future__ import annotations

import hashlib
import os
import stat
from pathlib import Path
from typing import Protocol

from agent_contracts.deployment.application_data import ApplicationDataLayout
from agent_contracts.deployment.native_application import NativeApplicationRuntimeBindingV1, NativeApplicationServiceV1
from agent_contracts.deployment.runtime_layout import (
    KNOWLEDGE_APPLICATION_BINDING_PATH,
    KNOWLEDGE_PERSISTENT_SERVICE_UNITS_V1,
    KNOWLEDGE_PERSISTENT_TASK_RUNTIME_BINDINGS_V1,
    KNOWLEDGE_TASK_BROKER_STATE_ROOT_PATH,
    SYSTEMD_UNIT_ROOT_PATH,
    WORKBENCH_MAINTENANCE_HELPER_PATH,
)
from agent_contracts.plugins.paths import plugin_control_root
from app.composition.workbench.installation import WorkbenchInstallation, knowledge_host
from host_filesystem.trusted_posix_path import open_approved_isolated_root_v1
from knowledge_base.adapters.execution.deployment_paths import bind_isolated_deployment_paths_v1
from knowledge_base.adapters.governance.application_transition import require_application_reconciliation_complete_v1
from lyraflock_server.native.runtime_lease import operation_lock_path


def persistent_knowledge_units(installation: WorkbenchInstallation) -> tuple[str, ...]:
    """只管理本实例负责的常驻单元。绑定漂移时禁止启动另一实例的服务。"""
    from deploy.knowledge_base.install_linux import KnowledgeInstallation

    if installation.knowledge_root is None:
        return ()
    service = KnowledgeInstallation.read_installed(installation.knowledge_root / "service-installation.json")
    if (service.run_root != installation.knowledge_run_root
            or service.instance_resources != installation.knowledge_resources):
        raise ValueError("workbench_knowledge_endpoint_profile_mismatch")
    return tuple(unit for code, unit in KNOWLEDGE_PERSISTENT_SERVICE_UNITS_V1
                 if code != "tei" or service.external_embedding is None)


def maintenance_helper(installation: WorkbenchInstallation) -> Path:
    """由唯一实例清单派生固定维护入口。"""
    return installation.application_instance_resources.host_path(WORKBENCH_MAINTENANCE_HELPER_PATH)


class _PosixAccountV1(Protocol):
    """工作台原生安装只需要系统账户的只读数值 UID/GID。"""

    @property
    def pw_uid(self) -> int:
        """返回 POSIX UID。"""
        ...

    @property
    def pw_gid(self) -> int:
        """返回 POSIX GID。"""
        ...


def _posix_account_v1(username: str) -> _PosixAccountV1:
    """仅在真实 POSIX 安装/核验路径读取系统账户，允许其他平台导入静态合同。"""

    import pwd

    return pwd.getpwnam(username)


def _storage_instance(layout: ApplicationDataLayout) -> str:
    """数据目录自身的身份跨安装版本保持稳定，替换目录会形成不同实例。"""
    info = layout.durable_state_root.stat(follow_symlinks=False)
    identity = hashlib.sha256(f"{layout.durable_state_root}:{info.st_dev}:{info.st_ino}".encode()).hexdigest()
    return "storage_instance_" + identity


def require_new_binding(installation: WorkbenchInstallation) -> None:
    """拒绝已存在的知识维护绑定，防止安装覆盖另一实例。"""
    path = native_binding_path(installation)
    try:
        path.lstat()
    except FileNotFoundError:
        return
    raise ValueError("workbench_install_requires_new_instance")


def require_application_reconciliation_complete(installation: WorkbenchInstallation) -> None:
    """更新绑定或启动前检查原应用清理 owner；正常停服后仍读取持久账本。

    原任务的密封上下文绑定安装记录和服务配置。未完成对账时改写这些文件，
    会让原任务失去可验证的恢复身份。检查沿原安装的可信祖先链读取持久账本，
    不要求重新绑定已退役的运行目录，也不创建目录、删除 owner 或重新绑定原输入。
    """
    if installation.knowledge_instance_resources is None:
        return
    persistent = dict(KNOWLEDGE_PERSISTENT_TASK_RUNTIME_BINDINGS_V1)[KNOWLEDGE_TASK_BROKER_STATE_ROOT_PATH]
    binding = knowledge_host(installation)
    with open_approved_isolated_root_v1(binding["approved_test_root"]) as approved:
        run_root = approved.path / "runs" / binding["run_ref"]
        owners = installation.knowledge_resources.isolated_host_path(persistent, run_root)
        require_application_reconciliation_complete_v1(Path(owners), approved_root=approved)


def ensure_operation_lock(installation: WorkbenchInstallation, account: _PosixAccountV1) -> None:
    """保留原锁 inode；初始化实际应用自有目录，不改动已有业务文件。

    既有路径以非阻塞方式打开，再按原类型和所有权规则拒绝非法锁；
    取得句柄后，初始化、身份校验及其失败路径共用同一关闭边界。
    """
    layout = ApplicationDataLayout.from_root(installation.data_root)
    # 原生宿主没有容器状态卷；安装器先交付插件控制目录所需的私有父目录。
    directories = [layout.durable_state_root, plugin_control_root(installation.data_root).parent]
    directories.append(layout.upload_root)
    for directory in directories:
        try:
            directory.mkdir(mode=0o700)
        except FileExistsError:
            pass
        else:
            os.chown(directory, account.pw_uid, account.pw_gid)
        info = directory.stat(follow_symlinks=False)
        if not stat.S_ISDIR(info.st_mode) or (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) != (
            account.pw_uid,
            account.pw_gid,
            0o700,
        ):
            raise ValueError("workbench_state_directory_identity_invalid")
    lock = operation_lock_path(installation.installation_path)
    try:
        descriptor = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_WRONLY, 0o640)
    except FileExistsError:
        descriptor = os.open(lock, os.O_NOFOLLOW | os.O_CLOEXEC | os.O_RDONLY | os.O_NONBLOCK)
        created = False
    else:
        created = True
    try:
        if created:
            os.fchown(descriptor, 0, account.pw_gid)
            os.fchmod(descriptor, 0o640)
            os.fsync(descriptor)
        info = os.fstat(descriptor)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or info.st_size != 0
            or (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) != (0, account.pw_gid, 0o640)
        ):
            raise ValueError("workbench_operation_lock_identity_invalid")
    finally:
        os.close(descriptor)


def native_binding(installation: WorkbenchInstallation, *, caddy_config: Path) -> NativeApplicationRuntimeBindingV1:
    """仅从已安装文件、系统账户和实际状态目录生成身份，不接收业务请求字段。"""
    layout = ApplicationDataLayout.from_root(installation.data_root)

    def digest(path: Path) -> str:
        """摘要绑定当前安装文件；读取权限由安装器自身的受信目录约束。"""
        return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()

    services = []
    for role, unit, username in installation.application_instance_resources.services:
        account = _posix_account_v1(username)
        path = Path(SYSTEMD_UNIT_ROOT_PATH) / unit
        services.append(NativeApplicationServiceV1(role, unit, str(path), digest(path), account.pw_uid, account.pw_gid))
    return NativeApplicationRuntimeBindingV1(
        knowledge_host(installation)["run_ref"],
        installation.storage_generation,
        _storage_instance(layout),
        str(layout.durable_state_root),
        str(layout.upload_root),
        str(operation_lock_path(installation.installation_path)),
        layout.state_file_names,
        str(maintenance_helper(installation)),
        digest(maintenance_helper(installation)),
        tuple(
            (str(path), digest(path))
            for path in (
                installation.installation_path,
                installation.formal_environment_file,
                caddy_config,
                *(Path(command.executable) for command in installation.application_instance_resources.sudo_commands),
            )
        ),
        tuple(services),
    )


def native_binding_path(installation: WorkbenchInstallation) -> Path:
    """按知识安装根和运行引用解析应用绑定文件的宿主路径。"""
    with bind_isolated_deployment_paths_v1(**knowledge_host(installation)) as paths:
        if installation.knowledge_service_endpoints != paths.service_endpoints:
            raise ValueError("workbench_knowledge_endpoint_profile_mismatch")
        return paths.host_path(Path(KNOWLEDGE_APPLICATION_BINDING_PATH))
