"""安装非特权工作台、独立 HTTPS 服务和精确导入准备入口；不接触生产应用服务。"""

from __future__ import annotations

import asyncio
import grp
import hashlib
import importlib.util
import json
import os
import pwd
import re
import stat
import subprocess
import sys
import sysconfig
import tempfile
from collections.abc import Callable
from contextlib import ExitStack
from functools import partial
from pathlib import Path
from typing import NoReturn
from urllib.parse import urlsplit, urlunsplit

from agent_contracts.deployment.python_runtime import PythonRuntimeContractError, require_current_python_runtime
from agent_contracts.deployment.runtime_layout import (
    CONTAINER_SECRET_ROOT_PATH,
    HOST_GROUPADD_EXECUTABLE_PATH,
    HOST_NOLOGIN_SHELL_PATH,
    HOST_RUNUSER_EXECUTABLE_PATH,
    HOST_SYSTEMCTL_EXECUTABLE_PATH,
    HOST_SYSTEMD_ANALYZE_EXECUTABLE_PATH,
    HOST_USERADD_EXECUTABLE_PATH,
    HOST_VISUDO_EXECUTABLE_PATH,
    KNOWLEDGE_CONFIG_ROOT_PATH,
    KNOWLEDGE_EVALUATION_CONTROL_HELPER_PATH,
    KNOWLEDGE_HOST_PYTHON_ROOT_PATH,
    KNOWLEDGE_LIBEXEC_ROOT_PATH,
    KNOWLEDGE_OPERATION_AUTHORITY_HELPER_PATH,
    KNOWLEDGE_RUNTIME_SERVICE_UNIT_V1,
    KNOWLEDGE_SERVICE_GID_V1,
    KNOWLEDGE_VISUAL_BACKFILL_PATH,
    KNOWLEDGE_VISUAL_RECOGNITION_HELPER_PATH,
    SUDOERS_DROPIN_ROOT_PATH,
    SYSTEMD_CONFIG_ROOT_PATH,
    SYSTEMD_UNIT_ROOT_PATH,
    WORKBENCH_DIAGNOSTICS_HELPER_PATH,
    WORKBENCH_FRONTEND_ARTIFACT_ROOT_PATH,
    WORKBENCH_IMPORT_PREPARATION_HELPER_PATH,
    WORKBENCH_JOURNAL_CONFIG,
    WORKBENCH_LIBEXEC_ROOT_PATH,
    WORKBENCH_OPERATION_HELPER_PATH,
    WORKBENCH_PREVIEW_HELPER_PATH,
    workbench_frontend_artifact_path_v1,
)
from agent_contracts.deployment.runtime_layout import (
    WORKBENCH_MANAGED_FILE_HEADER as _MANAGED,
)
from app.composition.workbench.application_resources import workbench_host_environment
from app.composition.workbench.installation import (
    WorkbenchInstallation,
    installation_json,
    load_installation,
    require_installation_paths_without_redirects,
)
from app.infrastructure.postgres import PostgresProfile, parse_postgres_profile
from app.settings.formal_environment import (
    read_formal_environment_file,
    validate_formal_environment_access,
    validate_formal_secret_references,
)
from deploy.application_identity import ApplicationAccountPlan
from deploy.protected_instances import check_protected_instances
from deploy.workbench_host.database_channel import render_units
from deploy.workbench_host.install_source_layout import (
    WorkbenchInstallSourceLayout,
    read_workbench_install_source_layout,
)
from deploy.workbench_host.native_installation import (
    ensure_operation_lock,
    maintenance_helper,
    native_binding,
    native_binding_path,
    require_new_binding,
)
from deploy.workbench_host.runtime_settings import (
    application_capacity,
    application_plugin_file,
    require_layout_environment,
)
from deploy.workbench_host.tls_certificate import (
    installed_certificate_log_digest,
    verified_certificate_pem,
    verified_private_key_pem,
)
from host_filesystem.file_identity import read_exact_regular_file_v1, rename_noreplace_at_v1
from host_filesystem.trusted_posix_path import open_trusted_root_parent_v1
from runtime_control.identity import RuntimeAccountError
from scripts.common.candidate_wheel import CandidateWheel
from scripts.common.frontend_artifact import (
    FrontendArtifactError,
    FrontendBuildArtifact,
    materialize_frontend_artifact,
    read_frontend_artifact,
)
from scripts.common.install_arguments import parse_install_arguments
from scripts.common.repository_layout import REPOSITORY_ROOT
from scripts.operations.runtime.application_postgres_capacity import render_capacity_sampling_assets, sample_capacity

_WORKBENCH_HOST_EXECUTABLES = frozenset(
    {
        str(HOST_RUNUSER_EXECUTABLE_PATH),
        str(HOST_SYSTEMCTL_EXECUTABLE_PATH),
        str(HOST_SYSTEMD_ANALYZE_EXECUTABLE_PATH),
        str(HOST_USERADD_EXECUTABLE_PATH),
        str(HOST_GROUPADD_EXECUTABLE_PATH),
        str(HOST_VISUDO_EXECUTABLE_PATH),
    }
)


def _run_host(*arguments: str, input_text: str | None = None) -> str:
    """安装阶段只执行登记的本机管理程序，不经 shell 或 PATH 解析。"""
    if (
        not arguments
        or arguments[0] not in _WORKBENCH_HOST_EXECUTABLES
        or any(not isinstance(argument, str) or not argument or "\x00" in argument for argument in arguments)
    ):
        raise ValueError("workbench_install_command_not_registered")
    result = subprocess.run(
        arguments, check=True, capture_output=True, text=True, timeout=30, input=input_text,
        env=workbench_host_environment(),
    )
    return result.stdout.strip()


def _run_caddy(installation: WorkbenchInstallation, executable: Path, *arguments: str) -> str:
    """只执行 root 控制的 Caddy 二进制及固定安装期动作。"""
    if not isinstance(executable, Path) or executable.resolve(strict=True) != executable:
        raise ValueError("workbench_caddy_executable_invalid")
    for parent in executable.parents:
        parent_info = parent.lstat()
        if (
            not stat.S_ISDIR(parent_info.st_mode)
            or parent_info.st_uid != 0
            or stat.S_IMODE(parent_info.st_mode) & 0o022
        ):
            raise ValueError("workbench_caddy_executable_invalid")
    info = executable.lstat()
    allowed_arguments = {
        ("version",),
        ("build-info",),
        ("fmt", "--overwrite", str(installation.application_instance_resources.config_root / "Caddyfile")),
        (
            "validate",
            "--config",
            str(installation.application_instance_resources.config_root / "Caddyfile"),
            "--adapter",
            "caddyfile",
        ),
    }
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or info.st_uid != 0
        or info.st_gid != 0
        or stat.S_IMODE(info.st_mode) & 0o022
        or not stat.S_IMODE(info.st_mode) & 0o111
        or tuple(arguments) not in allowed_arguments
    ):
        raise ValueError("workbench_caddy_executable_invalid")
    result = subprocess.run(
        (str(executable), *arguments),
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
        env=workbench_host_environment(),
    )
    return result.stdout.strip()


def _require_caddy_identity(version_output: str, build_info: str, locked_version: str) -> None:
    """核对 Caddy 发行版 Go 元数据结构与版本输出绑定的模块摘要。"""
    version_fields = version_output.split()
    if (
        len(version_fields) != 2
        or version_fields[0] != f"v{locked_version}"
        or re.fullmatch(r"h1:[A-Za-z0-9+/]{43}=", version_fields[1]) is None
    ):
        raise ValueError("workbench_caddy_version_mismatch")
    lines = [line.split() for line in build_info.splitlines()]
    paths = [fields for fields in lines if fields and fields[0] == "path"]
    modules = [fields for fields in lines if fields and fields[0] == "mod"]
    core_module = "github.com/caddyserver/caddy/v2"
    core_lines = [fields for fields in lines if core_module in fields]
    expected_core = ["dep", core_module, f"v{locked_version}", version_fields[1]]
    if paths != [["path", "caddy"]] or modules != [["mod", "caddy", "(devel)"]] or core_lines != [expected_core]:
        raise ValueError("workbench_caddy_version_mismatch")
    core_index = lines.index(expected_core)
    next_line = next((fields for fields in lines[core_index + 1 :] if fields), [])
    if next_line[:1] == ["=>"]:
        raise ValueError("workbench_caddy_version_mismatch")


def _quote(value: str | Path) -> str:
    """按 systemd 命令参数和 Caddy 的双引号语法保护路径，不接受控制字符或百分号。"""
    text = str(value)
    if any(ord(character) < 32 for character in text) or "%" in text:
        raise ValueError("installation_value_invalid")
    return json.dumps(text, ensure_ascii=False)


def _systemd_environment_file_path(path: Path) -> str:
    """EnvironmentFile 只接收规范且无需 systemd 转义的绝对路径。"""
    value = str(path)
    if (
        not path.is_absolute()
        or path != Path(os.path.normpath(path))
        or re.fullmatch(r"/[A-Za-z0-9_./-]+", value) is None
    ):
        raise ValueError("workbench_formal_environment_path_invalid")
    return value


def _gateway_caddyfile(installation: WorkbenchInstallation) -> str:
    """生成只对工作台开放的 HTTPS 代理规则。"""
    certificate, private_key = installation.tls_certificate, installation.tls_private_key
    if certificate is None or private_key is None:
        raise ValueError("workbench_tls_installation_required")
    origin = urlsplit(installation.public_origin)
    listen = installation.https_listen_host or origin.hostname
    authority = origin.hostname or ""
    if ":" in authority:
        authority = f"[{authority}]"
    port = installation.https_listen_port or origin.port or 443
    listener_origin = urlunsplit(("https", f"{authority}:{port}", "", "", ""))
    from lyraflock_server.path_policy import (
        WORKBENCH_EXACT_PATHS,
        WORKBENCH_PATH_PREFIXES,
    )

    workbench_paths = " ".join((*WORKBENCH_EXACT_PATHS, *(path + "*" for path in WORKBENCH_PATH_PREFIXES)))
    workbench_routes = (
        f"""@workbench path {workbench_paths}
 handle @workbench {{
  reverse_proxy {installation.listen_host}:{installation.listen_port}
 }}
 handle {{
  respond "此地址没有对应的工作台入口" 404
 }}"""
    )
    return (
        _MANAGED
        + "{\n admin off\n auto_https off\n persist_config off\n"
        + " log {\n  format filter {\n   wrap json\n   fields {\n"
        + "    request delete\n    err_trace delete\n   }\n  }\n }\n"
        + f" default_sni {origin.hostname}\n"
        + " servers {\n  protocols h1 h2\n }\n}\n"
        + f"""{_quote(listener_origin)} {{
 bind {listen}
 tls {_quote(certificate)} {_quote(private_key)}
 request_body {{
  max_size 100MiB
 }}
 {workbench_routes}
}}
"""
    )


def _account(name: str, *, uid: int, gid: int, create: bool = True) -> pwd.struct_passwd:
    """按实例登记的精确数值身份创建账户；已有名称或数值冲突都失败。"""
    try:
        group = grp.getgrnam(name)
    except KeyError:
        if not create:
            raise ValueError("workbench_system_account_missing") from None
        try:
            grp.getgrgid(gid)
        except KeyError:
            _run_host(str(HOST_GROUPADD_EXECUTABLE_PATH), "--gid", str(gid), name)
        else:
            raise ValueError("workbench_system_account_conflict") from None
        group = grp.getgrnam(name)
    if group.gr_gid != gid:
        raise ValueError("workbench_system_account_conflict")
    try:
        account = pwd.getpwnam(name)
    except KeyError:
        if not create:
            raise ValueError("workbench_system_account_missing") from None
        try:
            pwd.getpwuid(uid)
        except KeyError:
            _run_host(
                str(HOST_USERADD_EXECUTABLE_PATH),
                "--uid",
                str(uid),
                "--gid",
                str(gid),
                "--no-create-home",
                "--home-dir",
                "/nonexistent",
                "--shell",
                str(HOST_NOLOGIN_SHELL_PATH),
                name,
            )
        else:
            raise ValueError("workbench_system_account_conflict") from None
        account = pwd.getpwnam(name)
    if (
        (account.pw_name, account.pw_uid, account.pw_gid) != (name, uid, gid)
        or account.pw_dir != "/nonexistent"
        or account.pw_shell != str(HOST_NOLOGIN_SHELL_PATH)
    ):
        raise ValueError("workbench_system_account_conflict")
    return account


def _service_account_plans(
    installation: WorkbenchInstallation,
) -> tuple[ApplicationAccountPlan, ApplicationAccountPlan]:
    """先核两侧完整身份，避免创建后端账号后才发现网关名称或数值已被占用。"""
    resources = installation.application_instance_resources
    plans = (
        ApplicationAccountPlan(resources.service("backend")[1], resources.backend_uid, resources.backend_gid),
        ApplicationAccountPlan(resources.service("gateway")[1], resources.gateway_uid, resources.gateway_gid),
    )
    if plans[0].uid == plans[1].uid or plans[0].gid == plans[1].gid:
        raise ValueError("workbench_system_accounts_not_isolated")
    try:
        for plan in plans:
            plan.preflight()
    except RuntimeAccountError as error:
        raise ValueError("workbench_system_account_conflict") from error
    return plans


def _create_service_accounts(installation: WorkbenchInstallation) -> tuple[pwd.struct_passwd, pwd.struct_passwd]:
    """唯一账号创建阶段，由工作台安装方按已预检的声明落地；不发布任何服务或数据。"""
    backend, gateway = _service_account_plans(installation)
    return (_account(backend.name, uid=backend.uid, gid=backend.gid),
            _account(gateway.name, uid=gateway.uid, gid=gateway.gid))


def _require_service_interpreter(backend: ApplicationAccountPlan) -> None:
    """按计划的服务身份核对基础环境实际链接到的解释器，不读取管理员的用户环境。"""
    try:
        subprocess.run(
            (str(Path(sys.executable).resolve(strict=True)), "-IBS", "-c", "import asyncio, ssl"),
            user=backend.uid, group=backend.gid, extra_groups=(), cwd="/", env=workbench_host_environment(),
            stdin=subprocess.DEVNULL, capture_output=True, check=True, timeout=15,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise ValueError("workbench_service_python_unavailable") from error


def _require_dedicated_python_environment(installation: WorkbenchInstallation) -> None:
    """核验专用解释器的安装根、Python 基座和目录所有权。"""
    root = installation.python_environment_root
    purelib = Path(sysconfig.get_path("purelib"))
    if (
        Path(sys.prefix) != root
        or (installation.knowledge_instance_resources is not None and
            Path(sys.base_prefix) != Path(installation.knowledge_resources.host_path(KNOWLEDGE_HOST_PYTHON_ROOT_PATH)))
        or Path(sys.executable) != root / "bin/python"
        or not purelib.is_relative_to(root)
    ):
        raise ValueError("workbench_python_environment_not_dedicated")
    for path in (purelib, *purelib.parents):
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or stat.S_IMODE(info.st_mode) & 0o022:
            raise ValueError("workbench_python_environment_not_dedicated")


def _check_workbench_protection(installation: WorkbenchInstallation) -> str:
    """按同机保护清单核对本实例写根、三类入口、知识管理端口和网络，不接管旧实例。"""
    resources = installation.application_instance_resources
    endpoints = installation.knowledge_service_endpoints
    network = endpoints.network_plan if endpoints is not None else None
    return check_protected_instances(
        installation.protected_instances_file,
        roots=tuple(str(path) for path in (resources.config_root, resources.runtime_root, resources.data_root,
            resources.postgres_data_root, resources.governance_root, installation.knowledge_root) if path is not None),
        ports=(resources.listen_port, resources.https_listen_port,
               *((resources.database_admin_port,) if network else ())),
        networks=(network.data_subnet, network.embedding_subnet, network.application_subnet) if network else (),
        expected_digest=installation.protected_instances_digest,
    )


def preflight_static(
    installation: WorkbenchInstallation,
    *,
    inputs_only: bool = False,
    frontend_artifact: FrontendBuildArtifact | None = None,
    candidate_wheel: CandidateWheel | None = None,
    projected_environment: bytes | None = None,
) -> tuple[str, str, dict[str, str], WorkbenchInstallSourceLayout]:
    """核对首装输入、资源和服务账户，拒绝已登记实例。"""
    if sys.platform != "linux" or os.geteuid() != 0:
        raise ValueError("workbench_install_requires_root_and_locked_linux_python")
    if installation.suspended_knowledge_digest is not None or os.path.lexists(installation.installation_path):
        raise ValueError("workbench_install_requires_new_instance")
    require_installation_paths_without_redirects(installation)
    try:
        require_current_python_runtime(installation.repository_root)
    except (OSError, PythonRuntimeContractError) as error:
        raise ValueError("workbench_install_requires_root_and_locked_linux_python") from error
    protected_digest = _check_workbench_protection(installation)
    _require_literal_resource_paths(installation)
    from deploy.workbench_host.application_database import require_postgres_installation_binding
    require_postgres_installation_binding(installation)
    postgres_port = _require_postgres_secrets(installation)
    check_protected_instances(installation.protected_instances_file, ports=(postgres_port,),
                              expected_digest=protected_digest)
    from deploy.workbench_host.application_database import require_maintenance_files
    require_maintenance_files(installation)
    backend, _gateway = _service_account_plans(installation)
    if not inputs_only:
        _require_dedicated_python_environment(installation)
        required = ("psycopg",) if installation.knowledge_instance_resources is None else ("psycopg", "tokenizers")
        if any(importlib.util.find_spec(name) is None for name in required):
            raise ValueError("workbench_knowledge_runtime_dependencies_missing")
    for runtime_path in (Path(sys.executable).resolve(), Path(sys.base_prefix).resolve()):
        for entry in (runtime_path, *runtime_path.parents):
            info = entry.stat()
            if info.st_uid != 0 or stat.S_IMODE(info.st_mode) & 0o022:
                raise ValueError("workbench_privileged_helper_requires_root_owned_python")
    if installation.knowledge_instance_resources is None:
        _require_service_interpreter(backend)
    if (
        installation.caddy_executable is None
        or installation.tls_certificate is None
        or installation.tls_private_key is None
    ):
        raise ValueError("workbench_tls_installation_required")
    certificate_pem = verified_certificate_pem(
        installation.tls_certificate,
        origins=(installation.public_origin,),
    )
    private_key_pem = verified_private_key_pem(certificate_pem, installation.tls_private_key)
    _systemd_environment_file_path(installation.formal_environment_file)
    if projected_environment is None:
        formal_environment = read_formal_environment_file(installation.formal_environment_file)
    else:
        from app.settings.formal_environment import parse_formal_environment_text
        formal_environment = parse_formal_environment_text(projected_environment.decode("utf-8"))
    require_layout_environment(formal_environment, installation)
    if projected_environment is None:
        application_capacity(formal_environment, application_plugin_file(formal_environment, installation.data_root))
    _preflight_data_root_parent(
        installation.data_root, account_uid=installation.application_instance_resources.backend_uid
    )
    source_layout = _verify_install_source(
        installation.repository_root,
        installation=installation,
        installed_root=None if inputs_only else Path(sysconfig.get_path("purelib")),
    )
    if (
        frontend_artifact is None
        or candidate_wheel is None
        or frontend_artifact.source_commit != candidate_wheel.source_commit
    ):
        raise ValueError("workbench_frontend_candidate_identity_required")
    lock = json.loads((installation.repository_root / "release/supply-chain.lock.json").read_text(encoding="utf-8"))
    _require_caddy_identity(
        _run_caddy(installation, installation.caddy_executable, "version"),
        _run_caddy(installation, installation.caddy_executable, "build-info"),
        lock["source_tools"]["caddy"],
    )
    if projected_environment is None:
        validate_formal_environment_access(
            installation.formal_environment_file, service_uid=backend.uid, service_gid=backend.gid,
        )
    validate_formal_secret_references(formal_environment, service_uid=backend.uid, service_gid=backend.gid)
    return certificate_pem, private_key_pem, formal_environment, source_layout


def _require_literal_resource_paths(installation: WorkbenchInstallation) -> None:
    """宿主规则只接受无需 sudoers、systemd 或环境文件转义的规范绝对资源根。"""
    resources = installation.application_instance_resources
    if any(
        re.fullmatch(r"/[A-Za-z0-9_./-]+", str(path)) is None
        for path in (
            resources.config_root,
            resources.runtime_root,
            resources.data_root,
            resources.postgres_data_root,
            resources.governance_root,
        )
    ):
        raise ValueError("workbench_instance_host_path_invalid")


def _require_postgres_secrets(installation: WorkbenchInstallation) -> int:
    """读取各职责独占 Secret，安装写入前核对职责、端点、实例及服务账户所有权。"""
    resources, secrets = installation.application_instance_resources, installation.application_postgres_secrets
    profiles: list[PostgresProfile] = []
    from agent_contracts.deployment.postgres_roles import application_role_contracts

    contracts = application_role_contracts("workbench")
    roles = tuple((name, *contracts[name]) for name in type(secrets).model_fields if name != "database_id")
    for name, domain, purpose in roles:
        path = getattr(secrets, name)
        uid, gid = (resources.backend_uid, resources.backend_gid) if purpose == "runtime" else (0, 0)
        try:
            with open_trusted_root_parent_v1(path) as (parent, _leaf):
                raw = read_exact_regular_file_v1(
                    path,
                    owner_uid=uid,
                    owner_gid=gid,
                    mode=0o600,
                    maximum_bytes=16_384,
                    parent_descriptor=parent.descriptor,
                )
            if purpose == "runtime":
                validate_formal_environment_access(path, service_uid=uid, service_gid=gid)
            profile = parse_postgres_profile(raw)
        except (OSError, ValueError):
            raise ValueError("workbench_postgres_secret_invalid") from None
        if (profile.instance_id, profile.database_id, profile.storage_generation, profile.domain, profile.purpose) != (
            installation.storage_instance_id,
            secrets.database_id,
            installation.storage_generation,
            domain,
            purpose,
        ):
            raise ValueError("workbench_postgres_secret_binding_mismatch")
        profiles.append(profile)
    if len({profile.user for profile in profiles}) != len(roles):
        raise ValueError("workbench_postgres_roles_not_isolated")
    if len({(p.host, p.hostaddr, p.port, p.dbname, p.sslmode) for p in profiles}) != 1:
        raise ValueError("workbench_postgres_endpoints_not_shared")
    return profiles[0].port


def _managed_directory(path: Path) -> None:
    """显式设置本应用受管目录的可遍历权限，不依赖安装者的 umask。"""
    if not path.parent.exists():
        _managed_directory(path.parent)
    path.mkdir(mode=0o755, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0:
        raise ValueError("workbench_install_directory_not_owned")
    os.chmod(path, 0o755)


def _preflight_data_root_parent(data_root: Path, *, account_uid: int) -> bool:
    """确认服务与知识维护均可进入数据根；仅专用私有父目录可修复。"""
    parent = data_root.parent
    try:
        root_info = data_root.lstat()
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISDIR(root_info.st_mode) or root_info.st_uid not in (0, account_uid):
            raise ValueError("workbench_data_root_untrusted")
        if root_info.st_uid == 0:
            # 仅接受安装中断留下的 root 独占空目录，不能接管其他服务数据。
            if root_info.st_gid != 0 or stat.S_IMODE(root_info.st_mode) != 0o700:
                raise ValueError("workbench_data_root_untrusted")
            with os.scandir(data_root) as entries:
                if next(entries, None) is not None:
                    raise ValueError("workbench_data_root_untrusted")
    for ancestor in parent.parents:
        info = ancestor.lstat()
        mode = stat.S_IMODE(info.st_mode)
        if not stat.S_ISDIR(info.st_mode) or (info.st_uid, info.st_gid) != (0, 0) or mode & 0o022 or not mode & 0o001:
            raise ValueError("workbench_data_ancestor_not_traversable")
    try:
        info = parent.lstat()
    except FileNotFoundError:
        return True
    mode = stat.S_IMODE(info.st_mode)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or mode & 0o022:
        raise ValueError("workbench_data_parent_untrusted")
    if (info.st_uid, info.st_gid) == (0, 0) and mode & 0o001:
        return False
    if mode not in (0o700, 0o710, 0o711) or any(child != data_root for child in parent.iterdir()):
        raise ValueError("workbench_data_parent_not_dedicated")
    return True


def _prepare_data_root(data_root: Path, *, account: pwd.struct_passwd) -> None:
    """仅修复专用父目录供服务及知识维护遍历，数据根保持账户独占。"""
    repair_parent = _preflight_data_root_parent(data_root, account_uid=account.pw_uid)
    parent = data_root.parent
    if not parent.exists():
        parent.mkdir(mode=0o700)
    if repair_parent:
        # 知识维护逐段只接受 root:root 或应用账户目录；父目录不能列举。
        os.chown(parent, 0, 0)
        os.chmod(parent, 0o711)
    data_root.mkdir(mode=0o700, exist_ok=True)
    info = data_root.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid not in (0, account.pw_uid):
        raise ValueError("workbench_data_root_untrusted")
    os.chown(data_root, account.pw_uid, account.pw_gid)
    os.chmod(data_root, 0o700)


def _write(
    path: Path, value: str, *, mode: int = 0o644, validate: Callable[[Path], object] | None = None,
    rollback: ExitStack | None = None,
) -> None:
    """原子替换本安装器拥有的配置；不覆盖其他用途的服务或 sudoers 文件。"""
    path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    if path.exists() and path.suffix not in {".json", ".pem"}:
        previous = path.read_text(encoding="utf-8")
        if _MANAGED.strip() not in previous:
            raise ValueError("workbench_install_target_not_owned")
    temporary = path.with_name(path.name + ".new")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(value)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, mode)
        if validate is not None:
            validate(temporary)
        if rollback is not None:
            # 实例切换仅涉及少量 root 管理的文本。校验旧文件后登记逆操作，不触碰数据库与用户内容。
            from host_filesystem.trusted_posix_path import read_trusted_root_regular_v1
            if os.path.lexists(path):
                before = read_trusted_root_regular_v1(path, mode=mode, maximum_bytes=1_048_576)
                rollback.callback(_write, path, before.decode("utf-8"), mode=mode)
            else:
                rollback.callback(path.unlink, missing_ok=True)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def install_capacity_sampling(
    installation: WorkbenchInstallation, *, source_layout: WorkbenchInstallSourceLayout,
) -> None:
    """先发布固定实例采样器并取得有效首采，再启动同名定时器。"""
    resources = installation.application_instance_resources
    assets = render_capacity_sampling_assets(
        {
            "format": "lyraflockPostgresCapacity/v1",
            "instance_id": installation.storage_instance_id,
            "database_id": installation.application_postgres_secrets.database_id,
            "storage_generation": installation.storage_generation,
            "profile_file": str(installation.application_postgres_secrets.core_maintenance),
            "pgdata": str(resources.postgres_data_root),
            "device": resources.postgres_data_device,
            "inode": resources.postgres_data_inode,
        },
        binding_file=resources.capacity_binding,
        helper_file=resources.capacity_helper,
        service_file=resources.capacity_service,
        timer_file=resources.capacity_timer,
        python=Path(sys.executable),
        code_root=source_layout.repository_root,
        import_roots=source_layout.import_roots,
        workbench_instance_id=resources.instance_id,
    )
    for path, raw in assets.items():
        content = raw.decode("utf-8")
        if path == resources.capacity_helper:
            first, body = content.split("\n", 1)
            content = first + "\n" + _MANAGED + body
            mode = 0o750
        elif path == resources.capacity_binding:
            mode = 0o600
        else:
            content = _MANAGED + content
            mode = 0o644
        _write(path, content, mode=mode)
        os.chown(path, 0, 0)
    _run_host(
        str(HOST_SYSTEMD_ANALYZE_EXECUTABLE_PATH), "verify",
        str(resources.capacity_service), str(resources.capacity_timer),
    )
    asyncio.run(sample_capacity(
        resources.capacity_binding,
        expected_digest=hashlib.sha256(assets[resources.capacity_binding]).hexdigest(),
    ))
    _run_host(str(HOST_SYSTEMCTL_EXECUTABLE_PATH), "daemon-reload")
    _run_host(str(HOST_SYSTEMCTL_EXECUTABLE_PATH), "enable", "--now", resources.capacity_timer.name)


def install_database_channel(installation: WorkbenchInstallation, *, rollback: ExitStack | None = None) -> None:
    """沿安装器唯一写入边界发布并验证通道单元，不主动切换已有连接。"""
    for unit, content in render_units(installation).items():
        _write(Path(SYSTEMD_UNIT_ROOT_PATH) / unit, content, rollback=rollback)
    _run_host(
        str(HOST_SYSTEMD_ANALYZE_EXECUTABLE_PATH),
        "verify",
        *(
            str(Path(SYSTEMD_UNIT_ROOT_PATH) / unit)
            for unit in installation.application_instance_resources.database_units
        ),
    )


def _runtime_source_account_exists(installation: WorkbenchInstallation) -> bool:
    """现有账户必须与 systemd 的同名 User/Group 保持同一身份。"""
    try:
        pwd.getpwnam(installation.application_instance_resources.service("backend")[1])
    except KeyError:
        return False
    account = _account(
        installation.application_instance_resources.service("backend")[1],
        uid=installation.application_instance_resources.backend_uid,
        gid=installation.application_instance_resources.backend_gid,
        create=False,
    )
    try:
        service_gid = grp.getgrnam(installation.application_instance_resources.service("backend")[1]).gr_gid
    except KeyError:
        raise ValueError("workbench_system_account_conflict") from None
    if service_gid != account.pw_gid:
        raise ValueError("workbench_system_account_conflict")
    return True


_RUNTIME_SOURCE_PROBE = (
    "import json,os,pwd,sys\n"
    "account=pwd.getpwnam(sys.argv[1])\n"
    "os.initgroups(account.pw_name,account.pw_gid)\n"
    "os.setgid(account.pw_gid); os.setuid(account.pw_uid)\n"
    "required={'t':os.X_OK,'d':os.R_OK|os.X_OK,'f':os.R_OK}\n"
    "for kind,path in json.load(sys.stdin):\n"
    " if kind not in required or not os.access(path,required[kind],effective_ids=True): raise SystemExit(1)\n"
    " if kind!='t':\n"
    "  flags=os.O_RDONLY|os.O_CLOEXEC|os.O_NOFOLLOW\n"
    "  if kind=='d': flags|=os.O_DIRECTORY\n"
    "  fd=os.open(path,flags); os.close(fd)\n"
)


def _probe_runtime_source_access(paths: dict[Path, str], *, installation: WorkbenchInstallation) -> None:
    """以现有服务 UID 分批核对执行目录、源码与已安装资源的访问；不导入应用或读取文件内容。"""
    entries = sorted((kind, str(path)) for path, kind in paths.items())
    batches: list[list[tuple[str, str]]] = [[]]
    size = 2
    for entry in entries:
        entry_size = len(json.dumps(entry, ensure_ascii=True, separators=(",", ":"))) + 1
        if entry_size > 2_097_150:
            raise ValueError("workbench_executable_source_unreadable")
        if len(batches[-1]) == 20_000 or size + entry_size > 2_097_152:
            batches.append([])
            size = 2
        batches[-1].append(entry)
        size += entry_size
    try:
        for batch in batches:
            # 候选解释器本身可位于 root 私有资产目录；先启动隔离解释器，再永久降为服务身份。
            # 源码访问仍由真实 UID/GID 和补充组裁决，不要求服务账户能启动安装器的解释器。
            subprocess.run(
                (
                    sys.executable,
                    "-I",
                    "-S",
                    "-B",
                    "-c",
                    _RUNTIME_SOURCE_PROBE,
                    installation.application_instance_resources.service("backend")[1],
                ),
                input=json.dumps(batch, ensure_ascii=True, separators=(",", ":")),
                check=True,
                capture_output=True,
                text=True,
                timeout=30,
                env=workbench_host_environment(),
            )
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
        raise ValueError("workbench_executable_source_unreadable") from error


def _read_frontend_candidate(root: Path, candidate_wheel: CandidateWheel) -> FrontendBuildArtifact:
    """绑定静态页面闭包到同一干净 wheel 提交，并拒绝可写输入树。"""
    if not isinstance(root, Path) or not root.is_absolute() or root.resolve() != root:
        raise ValueError("workbench_frontend_artifact_invalid")
    try:
        root_info = root.lstat()
        if not stat.S_ISDIR(root_info.st_mode) or root_info.st_uid != 0 or stat.S_IMODE(root_info.st_mode) & 0o022:
            raise ValueError("workbench_frontend_artifact_not_root_owned")
        for parent in (root, *root.parents):
            info = parent.lstat()
            if (
                not stat.S_ISDIR(info.st_mode)
                or info.st_uid != 0
                or stat.S_IMODE(info.st_mode) & 0o022
                or stat.S_ISLNK(info.st_mode)
            ):
                raise ValueError("workbench_frontend_artifact_not_root_owned")
        for directory, children, files in os.walk(root, followlinks=False):
            for name in (*children, *files):
                path = Path(directory) / name
                info = path.lstat()
                if info.st_uid != 0 or stat.S_IMODE(info.st_mode) & 0o022 or stat.S_ISLNK(info.st_mode):
                    raise ValueError("workbench_frontend_artifact_not_root_owned")
    except OSError as error:
        raise ValueError("workbench_frontend_artifact_unavailable") from error
    return read_frontend_artifact(root, expected_source_commit=candidate_wheel.source_commit)


def _verify_published_frontend_artifact(
    root: Path,
    *,
    installation: WorkbenchInstallation,
    source_commit: str,
    artifact_digest: str,
    require_fixed_path: bool = True,
) -> None:
    """校验固定运行目录的 manifest、文件闭集、属主与可读权限。"""
    expected = installation.application_instance_resources.host_path(
        workbench_frontend_artifact_path_v1(source_commit, artifact_digest)
    )
    if (require_fixed_path and root != expected) or root.resolve() != root:
        raise ValueError("workbench_frontend_published_identity_invalid")
    try:
        root_info = root.lstat()
        if not stat.S_ISDIR(root_info.st_mode) or root_info.st_uid != 0 or stat.S_IMODE(root_info.st_mode) != 0o755:
            raise ValueError("workbench_frontend_published_identity_invalid")
        if {entry.name for entry in root.iterdir()} != {"frontend-build-manifest.json", "site"}:
            raise ValueError("workbench_frontend_published_inventory_invalid")
        device = root_info.st_dev
        for directory, children, files in os.walk(root, followlinks=False):
            for name in children:
                path = Path(directory) / name
                info = path.lstat()
                if (
                    not stat.S_ISDIR(info.st_mode)
                    or info.st_dev != device
                    or info.st_uid != 0
                    or stat.S_IMODE(info.st_mode) != 0o755
                    or stat.S_ISLNK(info.st_mode)
                ):
                    raise ValueError("workbench_frontend_published_identity_invalid")
            for name in files:
                path = Path(directory) / name
                info = path.lstat()
                if (
                    not stat.S_ISREG(info.st_mode)
                    or info.st_dev != device
                    or info.st_uid != 0
                    or info.st_nlink != 1
                    or stat.S_IMODE(info.st_mode) != 0o644
                    or stat.S_ISLNK(info.st_mode)
                ):
                    raise ValueError("workbench_frontend_published_identity_invalid")
        artifact = read_frontend_artifact(
            root,
            expected_source_commit=source_commit,
            files_subdirectory="site",
        )
    except OSError as error:
        raise ValueError("workbench_frontend_published_unavailable") from error
    if artifact.artifact_digest != artifact_digest:
        raise ValueError("workbench_frontend_published_identity_mismatch")


def _publish_frontend_artifact(artifact: FrontendBuildArtifact, *, installation: WorkbenchInstallation) -> Path:
    """以候选摘要为不可变目录名发布完整页面闭包，不执行构建或联网。"""
    target = installation.application_instance_resources.host_path(
        workbench_frontend_artifact_path_v1(artifact.source_commit, artifact.artifact_digest)
    )
    root = installation.application_instance_resources.host_path(WORKBENCH_FRONTEND_ARTIFACT_ROOT_PATH)
    if not target.is_relative_to(root) or root.resolve() != root:
        raise ValueError("workbench_frontend_published_identity_invalid")
    _managed_directory(root)
    commit_root = root / artifact.source_commit
    _managed_directory(commit_root)
    if target.exists() or target.is_symlink():
        _verify_published_frontend_artifact(
            target,
            installation=installation,
            source_commit=artifact.source_commit,
            artifact_digest=artifact.artifact_digest,
        )
        return target
    try:
        with tempfile.TemporaryDirectory(prefix=".frontend-publish-", dir=commit_root) as temporary_name:
            temporary_root = Path(temporary_name)
            staging = temporary_root / "bundle"
            materialize_frontend_artifact(artifact, staging, files_subdirectory="site")
            for directory, _children, _files in os.walk(staging, topdown=False):
                os.chmod(directory, 0o755)
            _verify_staged_frontend_artifact(staging, artifact, installation=installation)
            with (
                open_trusted_root_parent_v1(staging) as (source_parent, source_leaf),
                open_trusted_root_parent_v1(target) as (target_parent, target_leaf),
            ):
                rename_noreplace_at_v1(
                    source_parent.descriptor,
                    source_leaf,
                    target_parent.descriptor,
                    target_leaf,
                )
                os.fsync(target_parent.descriptor)
    except FileExistsError:
        pass
    _verify_published_frontend_artifact(
        target,
        installation=installation,
        source_commit=artifact.source_commit,
        artifact_digest=artifact.artifact_digest,
    )
    return target


def _verify_staged_frontend_artifact(
    root: Path, artifact: FrontendBuildArtifact, *, installation: WorkbenchInstallation
) -> None:
    """发布前确认暂存目录已经具有运行期闭包和权限。"""
    _verify_published_frontend_artifact(
        root,
        installation=installation,
        source_commit=artifact.source_commit,
        artifact_digest=artifact.artifact_digest,
        require_fixed_path=False,
    )


def _verify_install_source(
    root: Path,
    *,
    installation: WorkbenchInstallation,
    installed_root: Path | None = None,
) -> WorkbenchInstallSourceLayout:
    """安装前核对 Python 导入闭包的身份和非 root 服务账户可读性。"""
    if root != REPOSITORY_ROOT:
        raise ValueError("workbench_source_checkout_mismatch")
    account_exists = _runtime_source_account_exists(installation)
    runtime_paths: dict[Path, str] = {}

    def require_runtime_access(path: Path, info: os.stat_result, required: int, kind: str) -> None:
        if runtime_paths.get(path) != "d" or kind != "t":
            runtime_paths[path] = kind
        if account_exists:
            return
        mode = stat.S_IMODE(info.st_mode)
        if mode & required != required:
            raise ValueError("workbench_executable_source_unreadable")

    for parent in (root, *root.parents):
        info = parent.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or stat.S_IMODE(info.st_mode) & 0o022:
            raise ValueError("workbench_source_parent_not_root_owned")
        # 源码目录须可列出，其外部父链只需可穿越；尚未创建账户时只接受 other 权限保证。
        required = 0o005 if parent == root else 0o001
        require_runtime_access(parent, info, required, "d" if parent == root else "t")

    def trusted_file(path: Path) -> None:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or stat.S_IMODE(info.st_mode) & 0o022:
            raise ValueError("workbench_executable_source_not_root_owned")
        require_runtime_access(path, info, 0o004, "f")

    # 先约束布局真源的持有者，再稳定读取同一快照；正式核心目录无需存在于该检出。
    trusted_file(root / "pyproject.toml")
    source_layout = read_workbench_install_source_layout(root)
    if Path(__file__).resolve() != source_layout.package_root("deploy") / "workbench_host/install_linux.py":
        raise ValueError("workbench_source_checkout_mismatch")
    source_directories, source_files = source_layout.source_directories, source_layout.source_files

    def trusted_directory(path: Path) -> None:
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or stat.S_IMODE(info.st_mode) & 0o022:
            raise ValueError("workbench_executable_source_directory_not_root_owned")
        require_runtime_access(path, info, 0o005, "d")

    def walk_failed(error: OSError) -> NoReturn:
        raise ValueError("workbench_executable_source_unreadable") from error

    for path in (*source_directories, *(file.parent for file in source_files)):
        for parent in (path, *path.parents):
            if parent == root:
                break
            trusted_directory(parent)
    for directory in source_directories:
        for current, children, filenames in os.walk(directory, onerror=walk_failed, followlinks=False):
            current_path = Path(current)
            trusted_directory(current_path)
            for name in children:
                trusted_directory(current_path / name)
            for name in filenames:
                path = current_path / name
                if path.suffix not in {".py", ".pyc", ".so"}:
                    continue
                trusted_file(path)
    for path in source_files:
        trusted_file(path)
    if installed_root is not None:
        # 同一次现有访问探针覆盖实际安装成员，不能用 root 的导入成功代替服务 UID 可读。
        trusted_directory(installed_root)
        for parent in installed_root.parents:
            info = parent.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or stat.S_IMODE(info.st_mode) & 0o022:
                raise ValueError("workbench_executable_source_directory_not_root_owned")
            require_runtime_access(parent, info, 0o001, "t")
        for current, children, filenames in os.walk(installed_root, onerror=walk_failed, followlinks=False):
            current_path = Path(current)
            trusted_directory(current_path)
            for name in children:
                trusted_directory(current_path / name)
            for name in filenames:
                path = current_path / name
                info = path.lstat()
                if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or stat.S_IMODE(info.st_mode) & 0o022:
                    raise ValueError("workbench_executable_source_not_root_owned")
                require_runtime_access(path, info, 0o004, "f")
    if account_exists:
        _probe_runtime_source_access(runtime_paths, installation=installation)
    return source_layout


def _query_reader_mounts(installation: WorkbenchInstallation) -> tuple[str, ...]:
    """消费知识库 adapter 核验的读取映射，保留工作台自身的挂载参数格式。"""
    from app.composition.workbench.installation import knowledge_host
    from knowledge_base.adapters.execution.deployment_paths import bind_isolated_deployment_paths_v1
    from knowledge_base.adapters.filesystem.query_installation import verify_query_reader_mount_sources_v1

    try:
        with bind_isolated_deployment_paths_v1(**knowledge_host(installation)) as paths:
            configured = verify_query_reader_mount_sources_v1(paths)
            return tuple(_query_mount(target, source) for target, source in configured.items())
    except FileNotFoundError:
        raise ValueError("workbench_query_runtime_not_installed") from None
    except (OSError, ValueError):
        raise ValueError("workbench_query_runtime_binding_invalid") from None


def _knowledge_mounts(
    installation: WorkbenchInstallation,
    account: pwd.struct_passwd,
    *,
    query_mounts: tuple[str, ...] | None = None,
) -> list[str]:
    """按后端声明准备查询凭据，并将工作台管理凭据及读取路径绑定到本服务。"""
    validated_query_mounts = query_mounts if query_mounts is not None else _query_reader_mounts(installation)
    source_root = Path(
        installation.knowledge_resources.isolated_host_path(
            KNOWLEDGE_CONFIG_ROOT_PATH,
            installation.knowledge_run_root,
        )
    )
    mounts = _knowledge_credential_mounts(
        source_root, account, installation=installation, candidate_path=installation.knowledge_candidate_path
    )
    from app.composition.workbench.installation import knowledge_host
    from knowledge_base.adapters.execution.deployment_paths import bind_isolated_deployment_paths_v1
    from knowledge_base.adapters.filesystem.query_installation import query_reader_configuration_sources_v1

    with bind_isolated_deployment_paths_v1(**knowledge_host(installation)) as paths:
        configuration_sources = query_reader_configuration_sources_v1(paths)
    for target, source_text in configuration_sources.items():
        source = Path(source_text)
        info = source.lstat()
        if (
            source.resolve() != source
            or not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) != (0, 0, 0o444)
        ):
            raise ValueError("workbench_knowledge_configuration_source_invalid")
        mounts.append(f"{_quote(source)}:{_quote(target)}")
    mounts.extend(validated_query_mounts)
    return mounts


def _knowledge_credential_mounts(
    source_root: Path,
    account: pwd.struct_passwd,
    *,
    installation: WorkbenchInstallation,
    candidate_path: Path,
) -> list[str]:
    """复用后端 Secret 登记及控制角色，为实际工作台 UID 原子复制完整私密文件。"""
    from agent_contracts.foundation.strict_json import loads_strict_json
    from host_filesystem.trusted_posix_path import read_trusted_root_regular_v1
    from knowledge_base.adapters.postgres.contract import PostgresCredentialProfileV1
    from knowledge_base.adapters.postgres.credentials import validate_postgres_credential_bytes_v1

    candidate = loads_strict_json(
        read_trusted_root_regular_v1(
            candidate_path,
            mode=0o444,
            maximum_bytes=4 * 1024 * 1024,
        ).decode("utf-8")
    )
    if not isinstance(candidate, dict):
        raise ValueError("workbench_knowledge_secret_declaration_invalid")
    fixed = candidate["fixed_policies"]
    backend = fixed["deployment"]["services"]["backend"]
    selected = backend["file_secret_ids"]
    if (
        not isinstance(selected, list)
        or not selected
        or any(not isinstance(name, str) for name in selected)
        or len(set(selected)) != len(selected)
    ):
        raise ValueError("workbench_knowledge_secret_declaration_invalid")
    control = f"postgres_{PostgresCredentialProfileV1.CONTROL_SERVICE.value}_credentials"
    entries = fixed["secret_files"]["entries"]
    destination_root = installation.installation_path.parent / "knowledge-secrets"
    _managed_directory(destination_root)
    mounts = []
    for name in dict.fromkeys((control, *selected)):
        specification = entries[name]
        if (
            specification["storage_class"] != "host_static"
            or specification["host_mode"] != "0400"
            or specification["container_mode"] != "0400"
            or (name != control and "backend" not in specification["consumers"])
        ):
            raise ValueError("workbench_knowledge_secret_declaration_invalid")
        source = source_root / Path(specification["host_path"]).relative_to(Path(KNOWLEDGE_CONFIG_ROOT_PATH))
        target = Path(specification["container_path"])
        if (
            source.parent != source_root / "secrets"
            or target.parent != Path(CONTAINER_SECRET_ROOT_PATH)
            or source.name != name
        ):
            raise ValueError("workbench_knowledge_secret_declaration_invalid")
        format_code = specification["format_code"]
        raw = read_trusted_root_regular_v1(source, mode=0o400, maximum_bytes=65536)
        if format_code == "postgres_connection_file":
            if specification["binding"]["kind"] != "postgres_login_role":
                raise ValueError("workbench_knowledge_credential_role_invalid")
            profile = PostgresCredentialProfileV1(name.removeprefix("postgres_").removesuffix("_credentials"))
            if specification["binding"]["role_id"] != f"kb_{profile.value}":
                raise ValueError("workbench_knowledge_credential_role_invalid")
            validate_postgres_credential_bytes_v1(raw, profile=profile)
        elif format_code == "qdrant_api_key_utf8_single_line":
            if any(ord(character) <= 32 or ord(character) >= 127 for character in raw.decode("utf-8")):
                raise ValueError("workbench_knowledge_credential_content_invalid")
        else:
            raise ValueError("workbench_knowledge_secret_format_invalid")
        destination = destination_root / name
        if destination.exists() or destination.is_symlink():
            previous = destination.lstat()
            if not stat.S_ISREG(previous.st_mode) or previous.st_nlink != 1 or previous.st_uid != account.pw_uid:
                raise ValueError("workbench_knowledge_credential_target_invalid")
            # 运行中 bind 挂载持有原 inode；相同凭据和权限不应换成新文件。
            if (
                previous.st_gid == account.pw_gid
                and stat.S_IMODE(previous.st_mode) == 0o400
                and previous.st_size == len(raw)
                and destination.read_bytes() == raw
            ):
                mounts.append(f"{_quote(destination)}:{_quote(target)}")
                continue
        descriptor, temporary_name = tempfile.mkstemp(prefix=".credential-", dir=destination_root)
        temporary = Path(temporary_name)
        try:
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
                os.fchown(stream.fileno(), account.pw_uid, account.pw_gid)
                os.fchmod(stream.fileno(), 0o400)
            os.replace(temporary, destination)
        finally:
            temporary.unlink(missing_ok=True)
        mounts.append(f"{_quote(destination)}:{_quote(target)}")
    return mounts


def _query_mount(target: str, source_path: object) -> str:
    """消费知识安装器的必需只读资源声明，核对真实路径及所有者。"""
    if not isinstance(source_path, str) or not Path(target).is_absolute() or not Path(source_path).is_absolute():
        raise ValueError("workbench_query_mount_invalid")
    source = Path(source_path)
    if source.resolve() != source or Path(target).resolve() != Path(target):
        raise ValueError("workbench_query_mount_source_invalid")
    try:
        identity = source.lstat()
    except FileNotFoundError:
        raise ValueError("workbench_query_mount_source_invalid") from None
    if not (stat.S_ISREG(identity.st_mode) or stat.S_ISDIR(identity.st_mode)):
        raise ValueError("workbench_query_mount_source_invalid")
    for entry in (source, *source.parents):
        info = entry.stat()
        if info.st_uid != 0 or stat.S_IMODE(info.st_mode) & 0o022:
            raise ValueError("workbench_query_mount_owner_invalid")
    return f"{_quote(source)}:{_quote(target)}"


def _helper_bootstrap(installation: WorkbenchInstallation, source_layout: WorkbenchInstallSourceLayout) -> str:
    """管理入口和按需接入的知识操作沿用同一份受信导入路径。"""
    bootstrap = source_layout.import_prelude()
    bootstrap += "installation_file = Path(" + repr(str(installation.installation_path)) + ")\n"
    return bootstrap


def _install_backend(
    installation: WorkbenchInstallation, account: pwd.struct_passwd, query_mounts: tuple[str, ...],
    *, rollback: ExitStack | None = None,
) -> None:
    """根据实际绑定生成工作台服务，停用时不挂载任何知识文件。"""
    knowledge = installation.knowledge_instance_resources is not None
    command = (
        f"{_quote(sys.executable)} -IB -m lyraflock_server.native --config {_quote(installation.installation_path)}"
    )
    write_paths = [_quote(installation.data_root)]
    knowledge_directives = ""
    if knowledge:
        knowledge_mounts = _knowledge_mounts(installation, account, query_mounts=query_mounts)
        inbox = installation.knowledge_inbox_root
        inbox.mkdir(parents=True, exist_ok=True, mode=0o750)
        os.chown(inbox, 0, KNOWLEDGE_SERVICE_GID_V1)
        write_paths.append(_quote(inbox))
        knowledge_directives = (
            f"TemporaryFileSystem={_quote(Path(KNOWLEDGE_LIBEXEC_ROOT_PATH))}:ro,mode=0755\n"
            f"BindReadOnlyPaths={' '.join(knowledge_mounts)}\n"
        )
    # 非 root 服务仍需调用精确 sudo 入口；seccomp 的地址族过滤会隐式设置
    # NoNewPrivs，使这些固定入口失效。文件隔离与 sudoers 继续分别约束读写和宿主操作。
    # 查询探针的固定目标父目录在私有挂载命名空间中创建，避免继承其他实例的宿主 ACL。
    service = (
        _MANAGED
        + f"""[Unit]
Description=LyraFlock workbench
After=network.target

[Service]
Type=exec
User={installation.application_instance_resources.service("backend")[1]}
Group={installation.application_instance_resources.service("backend")[1]}
ExecStart={command} serve
EnvironmentFile={_systemd_environment_file_path(installation.formal_environment_file)}
Restart=on-failure
RestartSec=5s
TimeoutStopSec=45s
UMask=0077
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
{knowledge_directives}ReadWritePaths={" ".join(write_paths)}
StandardOutput=journal
StandardError=journal
LogNamespace={installation.application_instance_resources.journal_namespace}
SyslogIdentifier=lyraflock-workbench

[Install]
WantedBy=multi-user.target
"""
    )
    _write(Path(SYSTEMD_UNIT_ROOT_PATH) / installation.application_instance_resources.service("backend")[0], service,
           rollback=rollback)


def _install_knowledge_access(
    installation: WorkbenchInstallation, bootstrap: str, *, rollback: ExitStack | None = None,
) -> None:
    """按当前绑定装配知识操作、诊断权限和运行身份。"""
    publish = partial(_write, rollback=rollback)
    knowledge = installation.knowledge_instance_resources is not None
    if knowledge:
        helper = f"#!{sys.executable} -IB\n" + _MANAGED + bootstrap
        helper += (
            "from deploy.workbench_host.import_preparation import prepare_main\n"
            "raise SystemExit(prepare_main(installation_file=installation_file))\n"
        )
        publish(
            installation.application_instance_resources.host_path(WORKBENCH_IMPORT_PREPARATION_HELPER_PATH),
            helper,
            mode=0o750,
        )
        wake_helper = f"#!{sys.executable} -IB\n" + _MANAGED + bootstrap
        wake_helper += (
            "from deploy.workbench_host.operation_entry import wake_main\n"
            "raise SystemExit(wake_main(installation_file=installation_file))\n"
        )
        publish(
            installation.application_instance_resources.host_path(WORKBENCH_OPERATION_HELPER_PATH),
            wake_helper, mode=0o750,
        )
        preview_helper = f"#!{sys.executable} -IB\n" + _MANAGED + bootstrap
        preview_helper += (
            "from deploy.workbench_host.preview_io import main\n"
            "raise SystemExit(main(installation_file=installation_file))\n"
        )
        publish(
            installation.application_instance_resources.host_path(WORKBENCH_PREVIEW_HELPER_PATH),
            preview_helper, mode=0o750,
        )
        maintenance_helper_path = maintenance_helper(installation)
        maintenance_script = f"#!{sys.executable} -IB\n" + _MANAGED + bootstrap
        maintenance_script += (
            "from deploy.workbench_host.native_maintenance import main\n"
            "raise SystemExit(main(installation_file=installation_file))\n"
        )
        publish(maintenance_helper_path, maintenance_script, mode=0o750)
        evaluation_helper = f"#!{sys.executable} -IB\n" + _MANAGED + bootstrap
        evaluation_helper += (
            "from deploy.workbench_host.evaluation_control import main\n"
            "raise SystemExit(main(installation_file=installation_file))\n"
        )
        publish(
            Path(installation.knowledge_resources.host_path(KNOWLEDGE_EVALUATION_CONTROL_HELPER_PATH)),
            evaluation_helper,
            mode=0o750,
        )
        for helper_path, module in (
            (KNOWLEDGE_OPERATION_AUTHORITY_HELPER_PATH, "operation_authority"),
            (KNOWLEDGE_VISUAL_RECOGNITION_HELPER_PATH, "visual_recognition"),
            (KNOWLEDGE_VISUAL_BACKFILL_PATH, "visual_backfill"),
        ):
            script = f"#!{sys.executable} -IB\n" + _MANAGED + bootstrap + (
                f"from deploy.workbench_host.{module} import main\n"
                "raise SystemExit(main(installation_file=installation_file))\n"
            )
            publish(Path(installation.knowledge_resources.host_path(helper_path)), script, mode=0o750)
        preparation_helper = f"#!{sys.executable} -IB\n" + _MANAGED + bootstrap
        preparation_helper += (
            "from deploy.workbench_host.evaluation_preparation_entry import main\n"
            "raise SystemExit(main(installation_file=installation_file))\n"
        )
        preparation_path = (
            installation.application_instance_resources.host_path(WORKBENCH_LIBEXEC_ROOT_PATH) / "prepare-evaluation"
        )
        publish(preparation_path, preparation_helper, mode=0o750)
        publish(
            Path(SYSTEMD_UNIT_ROOT_PATH)
            / (installation.application_instance_resources.evaluation_unit_prefix + ".service"),
            _MANAGED
            + (
                "[Unit]\nDescription=LyraFlock evaluation sample preparation\n"
                f"Requires={installation.knowledge_resources.unit(KNOWLEDGE_RUNTIME_SERVICE_UNIT_V1)}\n"
                f"After={installation.knowledge_resources.unit(KNOWLEDGE_RUNTIME_SERVICE_UNIT_V1)}\n"
                f"PartOf={installation.knowledge_resources.target_unit}\n\n[Service]\nType=oneshot\n"
                "User=root\nGroup=root\nNoNewPrivileges=true\nTimeoutStartSec=infinity\n"
                f"ExecStart={_quote(preparation_path)} %i\nStandardOutput=journal\nStandardError=journal\n"
                f"LogNamespace={installation.application_instance_resources.journal_namespace}\n"
            ),
        )
    # sudo 只授予固定程序；程序自己严格解析参数，不依赖不同 sudo 版本的正则支持。
    sudoers = _MANAGED + installation.application_instance_resources.render_sudo_rules(knowledge=knowledge)
    sudo_path = (
        Path(SUDOERS_DROPIN_ROOT_PATH)
        / f"lyraflock-{installation.application_instance_resources.instance_id}-workbench"
    )
    publish(
        sudo_path,
        sudoers,
        mode=0o440,
        validate=lambda path: _run_host(str(HOST_VISUDO_EXECUTABLE_PATH), "--check", "--file", str(path)),
    )
    _run_host(
        str(HOST_SYSTEMD_ANALYZE_EXECUTABLE_PATH),
        "verify",
        *(
            str(Path(SYSTEMD_UNIT_ROOT_PATH) / unit)
            for _, unit, _ in installation.application_instance_resources.services
        ),
    )
    if knowledge:
        install_database_channel(installation, rollback=rollback)
        binding = native_binding(
            installation, caddy_config=(installation.application_instance_resources.config_root / "Caddyfile")
        )
        publish(native_binding_path(installation), binding.canonical_bytes().decode("utf-8"), mode=0o444)
    _run_host(str(HOST_SYSTEMCTL_EXECUTABLE_PATH), "daemon-reload")


def install(
    installation: WorkbenchInstallation,
    *,
    frontend_artifact: FrontendBuildArtifact | None = None,
    candidate_wheel: CandidateWheel | None = None,
    frozen_model_projection: bool = False,
) -> None:
    """使用当前已锁定 Python 环境安装；证书、地址和数据目录取自独立安装配置。"""
    knowledge = installation.knowledge_instance_resources is not None
    query_mounts = _query_reader_mounts(installation) if knowledge else ()
    installation = installation.model_copy(update={
        "protected_instances_digest": _check_workbench_protection(installation),
    })
    certificate_pem, private_key_pem, formal_environment, source_layout = preflight_static(
        installation,
        frontend_artifact=frontend_artifact,
        candidate_wheel=candidate_wheel,
    )
    if knowledge:
        require_new_binding(installation)
    plugin_path = application_plugin_file(formal_environment, installation.data_root)
    if plugin_path is not None and not frozen_model_projection:
        from host_filesystem.model_projection import withdraw_model_projection
        withdraw_model_projection(plugin_path)
    assert installation.tls_certificate is not None and installation.tls_private_key is not None
    account, tls = _create_service_accounts(installation)
    validate_formal_environment_access(
        installation.formal_environment_file,
        service_uid=account.pw_uid,
        service_gid=account.pw_gid,
    )
    validate_formal_secret_references(
        formal_environment,
        service_uid=account.pw_uid,
        service_gid=account.pw_gid,
    )
    if not frozen_model_projection:
        from runtime_control.resource_files import enable_capacity
        from scripts.common.native_configuration import require_native_directory

        for ref, (directory, slots) in application_capacity(formal_environment, plugin_path).items():
            require_native_directory(directory, create=True)
            enable_capacity(directory, ref, slots)
    from deploy.workbench_host.application_database import ensure_initial_database

    asyncio.run(ensure_initial_database(installation, environment=formal_environment, plugins=plugin_path))
    installation = installation.model_copy(update={
        "certificate_log_digests": (installed_certificate_log_digest(certificate_pem),),
    })
    _prepare_data_root(installation.data_root, account=account)
    _managed_directory(installation.installation_path.parent)
    ensure_operation_lock(installation, account)
    tls_root = installation.installation_path.parent / "tls"
    _managed_directory(tls_root)
    _managed_directory(installation.application_instance_resources.host_path(WORKBENCH_LIBEXEC_ROOT_PATH))
    installed_certificates: list[Path] = []
    for content, filename in ((certificate_pem, "certificate.pem"), (private_key_pem, "private-key.pem")):
        destination = tls_root / filename
        _write(destination, content, mode=0o600)
        os.chown(destination, tls.pw_uid, tls.pw_gid)
        installed_certificates.append(destination)
    if frontend_artifact is None or candidate_wheel is None:
        raise ValueError("workbench_frontend_candidate_identity_required")
    _publish_frontend_artifact(frontend_artifact, installation=installation)
    installation = installation.model_copy(
        update={
            "frontend_source_commit": frontend_artifact.source_commit,
            "frontend_artifact_digest": frontend_artifact.artifact_digest,
        }
    )
    installation = installation.model_copy(
        update={
            "tls_certificate": installed_certificates[0],
            "tls_private_key": installed_certificates[1],
        }
    )
    assert installation.tls_certificate is not None and installation.tls_private_key is not None
    assert installation.caddy_executable is not None
    _write(installation.installation_path, installation_json(installation))
    _write(
        Path(SYSTEMD_CONFIG_ROOT_PATH)
        / f"journald@{installation.application_instance_resources.journal_namespace}.conf",
        _MANAGED + WORKBENCH_JOURNAL_CONFIG,
    )
    _install_backend(installation, account, query_mounts)
    caddy_path = installation.application_instance_resources.config_root / "Caddyfile"
    _write(caddy_path, _gateway_caddyfile(installation))
    _run_caddy(installation, installation.caddy_executable, "fmt", "--overwrite", str(caddy_path))
    _run_caddy(
        installation, installation.caddy_executable, "validate", "--config", str(caddy_path), "--adapter", "caddyfile"
    )
    _write(
        Path(SYSTEMD_UNIT_ROOT_PATH) / installation.application_instance_resources.service("gateway")[0],
        _MANAGED
        + f"""[Unit]
Description=LyraFlock internal workbench HTTPS
After=network.target {installation.application_instance_resources.service("backend")[0]}
Wants={installation.application_instance_resources.service("backend")[0]}

[Service]
Type=exec
User={installation.application_instance_resources.service("gateway")[1]}
Group={installation.application_instance_resources.service("gateway")[1]}
RuntimeDirectory={installation.application_instance_resources.tls_runtime_directory}
RuntimeDirectoryMode=0700
Environment=XDG_DATA_HOME=/run/{installation.application_instance_resources.tls_runtime_directory}
Environment=XDG_CONFIG_HOME=/run/{installation.application_instance_resources.tls_runtime_directory}
ExecStart={_quote(installation.caddy_executable)} run --config {_quote(caddy_path)} --adapter caddyfile
Restart=on-failure
RestartSec=5s
NoNewPrivileges=yes
CapabilityBoundingSet=
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
UMask=0077
StandardOutput=journal
StandardError=journal
LogNamespace={installation.application_instance_resources.journal_namespace}
SyslogIdentifier=lyraflock-workbench-https

[Install]
WantedBy=multi-user.target
""",
    )
    bootstrap = _helper_bootstrap(installation, source_layout)
    management = f"#!{sys.executable} -IB\n" + _MANAGED + bootstrap
    management += (
        "from deploy.workbench_host.manage_linux import main\n"
        "raise SystemExit(main(installation_file=installation_file))\n"
    )
    _write(
        installation.application_instance_resources.host_path(WORKBENCH_LIBEXEC_ROOT_PATH) / "manage-workbench",
        management,
        mode=0o750,
    )
    diagnostics_helper = f"#!{sys.executable} -IB\n" + _MANAGED + bootstrap
    diagnostics_helper += (
        "from deploy.workbench_host.runtime_diagnostics import main\n"
        "raise SystemExit(main(installation_file=installation_file))\n"
    )
    _write(
        installation.application_instance_resources.host_path(WORKBENCH_DIAGNOSTICS_HELPER_PATH),
        diagnostics_helper,
        mode=0o750,
    )
    _install_knowledge_access(installation, bootstrap)
    install_capacity_sampling(installation, source_layout=source_layout)
    print("工作台实例配置已安装。")
    print("首次管理员：以宿主 root 执行受管 bootstrap-admin，并将随机凭据交付至私有文件。")
    print("浏览器入口: " + installation.public_origin)


def main(
    argv: list[str] | None = None,
    *,
    preflight_inputs_only: bool = False,
    prepare_accounts_only: bool = False,
    candidate_wheel: CandidateWheel | None = None,
    configuration: dict[str, object] | None = None,
) -> int:
    """安装动作保持显式，普通服务启动不会创建系统账户或修改 systemd。"""
    arguments = parse_install_arguments("workbench", argv)
    generation = None
    if arguments.instance_generation is not None:
        from scripts.common.candidate_wheel import decode_candidate_object, read_stable_bytes
        from scripts.common.native_configuration import read_native_generation
        if configuration is None:
            configuration = decode_candidate_object(read_stable_bytes(arguments.config, maximum=2 * 1024 * 1024))
        generation = read_native_generation(arguments.instance_generation, configuration)
    if prepare_accounts_only and arguments.preflight_static:
        raise ValueError("workbench_account_preparation_requires_install_phase")
    if arguments.preflight_static:
        try:
            if arguments.admin_username is not None:
                from business_workbench.accounts import AccountError, validate_username

                try:
                    validate_username(arguments.admin_username)
                except AccountError as error:
                    raise ValueError("workbench_admin_username_invalid") from error
            installation = (
                load_installation(arguments.config, require_frontend_identity=False)
                if configuration is None else WorkbenchInstallation.model_validate(configuration)
            )
            frontend_artifact = None
            if arguments.frontend_artifact is not None:
                if candidate_wheel is None:
                    raise ValueError("workbench_frontend_candidate_identity_required")
                frontend_artifact = _read_frontend_candidate(arguments.frontend_artifact, candidate_wheel)
            preflight_static(
                installation,
                inputs_only=preflight_inputs_only,
                projected_environment=generation.environment if generation else None,
                frontend_artifact=frontend_artifact,
                candidate_wheel=candidate_wheel,
            )
        except (ValueError, OSError, KeyError, subprocess.SubprocessError) as error:
            reason = str(error)
            if isinstance(error, FrontendArtifactError):
                reason = "workbench_frontend_artifact_invalid"
            elif re.fullmatch(r"workbench_[a-z0-9_]{1,95}", reason) is None:
                reason = "workbench_static_preflight_invalid"
            message = {
                "workbench_install_requires_new_instance": "安装目标已被占用，请使用独立的新实例和空目录。",
                "workbench_upload_cleanup_lock_invalid": (
                    "请核对应用库首装在治理目录创建的 upload-cleanup.lock。须为 root 持有的 0640 空文件。"
                ),
                "workbench_frontend_artifact_invalid": (
                    "请把 --frontend-artifact 指向直接包含 frontend-build-manifest.json 和 index.html "
                    "的完整构建目录，并核对它与后端制品的源码提交。"
                ),
                "workbench_caddy_version_mismatch": (
                    "请使用供应链锁文件中指定的 Caddy 官方 Linux 发行包，核对版本及 Go 构建信息。"
                ),
                "workbench_admin_username_invalid": (
                    "新管理员账户名须为 1 至 64 个可显示字符，首尾不能有空格；尚未修改服务或数据。"
                ),
                "workbench_service_python_unavailable": (
                    "请用 UV_PYTHON_INSTALL_DIR 指定服务账号可执行的受管 Python 目录，"
                    "并将项目锁定的解释器安装到该目录后再试。无需开放管理员主目录。"
                ),
                "workbench_formal_environment_parent_not_accessible": (
                    "正式运行环境文件的上级目录无法由工作台服务账户遍历；请在安装前调整文件位置及目录权限。"
                ),
                "workbench_formal_environment_path_invalid": (
                    "正式运行环境文件路径须为无需 systemd 转义的规范绝对路径；请更换文件位置。"
                ),
                "workbench_tls_private_key_invalid": (
                    "HTTPS 私钥文件无法安全读取或解析；请核对文件类型、格式和访问路径。"
                ),
                "workbench_tls_key_mismatch": ("HTTPS 证书与私钥不配对；请在安装前更换为同一密钥对。"),
            }.get(reason, "工作台安装输入预检失败；请核对当前配置、运行资产与受管文件权限。")
            print(
                json.dumps({"status": "incomplete", "reason": reason, "message": message}, ensure_ascii=False),
                file=sys.stderr,
            )
            return 1
        print(
            json.dumps(
                {
                    "status": "verified",
                    "scope": "static_installation_inputs",
                    "message": ("工作台静态安装输入已核对。" if installation.knowledge_instance_resources is None
                                else "工作台静态安装输入已核对，查询绑定将在知识安装后核对。"),
                },
                ensure_ascii=False,
            )
        )
        return 0
    installation = (
        load_installation(arguments.config, require_frontend_identity=False)
        if configuration is None else WorkbenchInstallation.model_validate(configuration)
    )
    frontend_artifact = None
    if arguments.frontend_artifact is not None:
        if candidate_wheel is None:
            raise ValueError("workbench_frontend_candidate_identity_required")
        frontend_artifact = _read_frontend_candidate(arguments.frontend_artifact, candidate_wheel)
    if prepare_accounts_only:
        preflight_static(
            installation, inputs_only=True,
            frontend_artifact=frontend_artifact, candidate_wheel=candidate_wheel,
        )
        _create_service_accounts(installation)
    else:
        if generation is not None:
            from runtime_control.resource_files import enable_capacity
            from scripts.common.native_configuration import require_native_directory
            for ref, cap in generation.capacities.items():
                if cap["directory"]:
                    require_native_directory(Path(cap["directory"]), create=True)
                    enable_capacity(Path(cap["directory"]), ref, cap["slots"])
        install(installation, frontend_artifact=frontend_artifact, candidate_wheel=candidate_wheel,
                frozen_model_projection=generation is not None)
    return 0


if __name__ == "__main__":
    raise SystemExit("请使用 ./lyfk instance init 安装工作台")
