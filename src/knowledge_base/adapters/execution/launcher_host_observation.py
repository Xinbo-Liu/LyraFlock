"""launcher 宿主权限观察和固定安装探针；日常不执行负向探针，证明由 binding provider 发布。"""

from __future__ import annotations

import errno
import hashlib
import os
import re
import selectors
import stat
import struct
import subprocess
import sys
import time
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath
from typing import BinaryIO

from agent_contracts.deployment.managed_sudo import (
    WORKBENCH_SUDO_COMMANDS_V1,
    ManagedSudoCommandV1,
    knowledge_operator_sudo_commands_v1,
    parse_effective_sudo_authorization_v1,
    require_managed_sudo_authorization_v1,
)
from agent_contracts.deployment.native_application import NativeApplicationRuntimeBindingV1
from agent_contracts.deployment.runtime_layout import (
    HOST_BUSCTL_EXECUTABLE_PATH,
    HOST_CONTROL_SECURE_PATH_V1,
    HOST_DOCKER_EXECUTABLE_PATH,
    HOST_PYTHON312_EXECUTABLE_PATH,
    HOST_SETPRIV_EXECUTABLE_PATH,
    HOST_SUDO_EXECUTABLE_PATH,
    HOST_SYSTEMCTL_EXECUTABLE_PATH,
    HOST_VISUDO_EXECUTABLE_PATH,
    KNOWLEDGE_APPLICATION_BINDING_PATH,
    KNOWLEDGE_HOST_PYTHON_ROOT_PATH,
    KNOWLEDGE_HOST_PYTHON_STDLIB_ARCHIVE_PATH,
    KNOWLEDGE_KBCTL_LAUNCH_PATH,
    KNOWLEDGE_KBCTL_SUDOERS_PATH,
    KNOWLEDGE_MAINTENANCE_ACCOUNT_NAME_V1,
    KNOWLEDGE_MAINTENANCE_UID_V1,
    KNOWLEDGE_MANAGED_UNIT_PREFIX_V1,
    KNOWLEDGE_SERVICE_GID_V1,
    SYSTEMD_UNIT_ROOT_PATH,
)
from agent_contracts.foundation.strict_json import loads_strict_json
from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from host_filesystem.trusted_posix_path import (
    digest_trusted_root_executable_v1,
    read_trusted_root_regular_v1,
)
from knowledge_base.adapters.execution.deployment_paths import PRODUCTION_DEPLOYMENT_PATHS_V1, DeploymentPathsV1
from knowledge_base.domain.governance.control import InternalDueTaskSetV1, background_control_units_v1
from knowledge_base.domain.governance.outbox import OutboxTaskTypeV1
from runtime_control.docker import DockerClientEnvironmentV1


@dataclass(frozen=True, slots=True)
class HostProbeCommandV1:
    """由固定查询或安装探针工厂核验的命令，不开放 shell 或自由执行入口。"""

    argv: tuple[str, ...]

    def __post_init__(self) -> None:
        """固化无控制字符的非空 argv；具体可执行入口及参数仍由各固定工厂裁决。"""
        if (type(self.argv) is not tuple or not self.argv or any(
            not isinstance(item, str) or not item or any(ord(char) < 32 or ord(char) == 127 for char in item)
            for item in self.argv
        )):
            raise ValueError("host_observation_command_invalid")

    @property
    def executable(self) -> str:
        """可执行文件仅取已封闭 argv 的首项。"""
        return self.argv[0]


_UNIT_FIELDS = ("Id", "LoadState", "FragmentPath", "DropInPaths", "User", "Group", "SupplementaryGroups",
                "NoNewPrivileges", "Environment", "Type", "RemainAfterExit")


def _sudo_observation_command_v1(
    argv: tuple[str, ...], *, observed_accounts: tuple[str, ...],
) -> HostProbeCommandV1:
    """只观察插件版本或已登记账户完整授权，不执行授权命令。"""
    # 查询范围消费原账户/组核验的同次快照；不复制操作者登记或从 sudo 输出自证角色。
    accounts = set(observed_accounts)
    if argv != (str(HOST_SUDO_EXECUTABLE_PATH), "-V") and not (
        len(argv) == 5 and argv[:3] == (str(HOST_SUDO_EXECUTABLE_PATH), "-n", "-U")
        and argv[3] in accounts and argv[4] == "-ll"
    ):
        raise ValueError("host_observation_command_invalid")
    return HostProbeCommandV1(argv)


def _systemctl_observation_command_v1(
    argv: tuple[str, ...], *, deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
) -> HostProbeCommandV1:
    """只读取固定后台服务的调用认证字段；组件目录来自任务 Owner。"""
    units = {deployment_paths.systemd_unit(KNOWLEDGE_MANAGED_UNIT_PREFIX_V1 + item.unit_code + ".service")
             for item in background_control_units_v1()}
    if (len(argv) < 5 or argv[:4] != (str(HOST_SYSTEMCTL_EXECUTABLE_PATH), "show", "--all",
                                     "--property=" + ",".join(_UNIT_FIELDS))
            or len(set(argv[4:])) != len(argv[4:]) or not set(argv[4:]) <= units):
        raise ValueError("host_observation_command_invalid")
    return HostProbeCommandV1(argv)


def _busctl_observation_command_v1(
    argv: tuple[str, ...], *, deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
) -> HostProbeCommandV1:
    """仅核固定服务的原生 ExecStart 与 EnvironmentFiles 数组。"""
    units = (deployment_paths.systemd_unit(KNOWLEDGE_MANAGED_UNIT_PREFIX_V1 + item.unit_code + ".service")
             for item in background_control_units_v1())
    objects = {"/org/freedesktop/systemd1/unit/" + "".join(
        char if char.isascii() and char.isalnum() else f"_{ord(char):02x}" for char in unit
    ) for unit in units}
    if (len(argv) != 8 or argv[:4] != (str(HOST_BUSCTL_EXECUTABLE_PATH), "--json=short", "get-property",
                                     "org.freedesktop.systemd1") or argv[4] not in objects
            or argv[5:] != ("org.freedesktop.systemd1.Service", "ExecStart", "EnvironmentFiles")):
        raise ValueError("host_observation_command_invalid")
    return HostProbeCommandV1(argv)


def installation_visudo_command_v1(
    *, deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
) -> HostProbeCommandV1:
    """完整安装核验使用唯一 sudoers 语法检查；日常观察不调用。"""
    return HostProbeCommandV1((str(HOST_VISUDO_EXECUTABLE_PATH), "-c", "-f",
                               str(deployment_paths.host_path(Path(KNOWLEDGE_KBCTL_SUDOERS_PATH)))))


def installation_maintenance_probe_command_v1(
    target: tuple[str, ...], *, deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
) -> HostProbeCommandV1:
    """安装阶段以固定无补充组维护身份执行两条负向探针，目标仍由原任务 Owner 派生。"""
    allowed = {(str(deployment_paths.host_path(Path(KNOWLEDGE_KBCTL_LAUNCH_PATH))),
                *InternalDueTaskSetV1.QDRANT_CONTROL.arguments),
               (str(HOST_DOCKER_EXECUTABLE_PATH), "version", "--format", "{{json .}}")}
    if target not in allowed:
        raise ValueError("host_observation_command_invalid")
    return HostProbeCommandV1((str(HOST_SETPRIV_EXECUTABLE_PATH), f"--reuid={KNOWLEDGE_MAINTENANCE_UID_V1}",
                               f"--regid={KNOWLEDGE_SERVICE_GID_V1}", "--clear-groups", "--", *target))


def read_host_query_v1(
    argv: tuple[str, ...], *, accepted_codes: frozenset[int], observed_accounts: tuple[str, ...] = (),
    deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
) -> subprocess.CompletedProcess[bytes]:
    """固定查询及安装探针共用 10 秒和 64 KiB 预算；终止后回收同一进程，不读取无限缓冲。"""
    if argv and argv[0] == str(HOST_SUDO_EXECUTABLE_PATH):
        command = _sudo_observation_command_v1(argv, observed_accounts=observed_accounts)
    elif argv and argv[0] == str(HOST_SYSTEMCTL_EXECUTABLE_PATH):
        command = _systemctl_observation_command_v1(argv, deployment_paths=deployment_paths)
    elif argv and argv[0] == str(HOST_VISUDO_EXECUTABLE_PATH):
        command = installation_visudo_command_v1(deployment_paths=deployment_paths)
        if command.argv != argv:
            raise ValueError("host_observation_command_invalid")
    elif argv and argv[0] == str(HOST_SETPRIV_EXECUTABLE_PATH):
        command = installation_maintenance_probe_command_v1(argv[5:], deployment_paths=deployment_paths)
        if command.argv != argv:
            raise ValueError("host_observation_command_invalid")
    else:
        command = _busctl_observation_command_v1(argv, deployment_paths=deployment_paths)
    with subprocess.Popen(
        command.argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        cwd="/", env={"PATH": HOST_CONTROL_SECURE_PATH_V1, "LANG": "C", "LC_ALL": "C", "TZ": "UTC"},
    ) as process:
        result = communicate_host_process_v1(process, timeout_seconds=10, maximum_output_bytes=65_536)
    if result.returncode not in accepted_codes:
        raise ValueError("host_query_exit_invalid")
    return result


def communicate_host_process_v1(
    process: subprocess.Popen[bytes], *, timeout_seconds: float, maximum_output_bytes: int,
    input_bytes: bytes = b"", input_tail: BinaryIO | None = None,
) -> subprocess.CompletedProcess[bytes]:
    """在原时限内读写已启动进程；输出共用容量，异常或取消均回收同一子进程。

    命令选择与可信路径校验由调用方承担。输入使用非阻塞管道，子进程不读取或提前关闭时仍能
    处理输出和超时；写完或对端提前关闭后关闭输入，交付与处理确认仍由响应协议裁决。
    """
    output = bytearray()
    errors = bytearray()
    deadline = time.monotonic() + timeout_seconds
    try:
        assert process.stdout is not None and process.stderr is not None
        with selectors.DefaultSelector() as selector:
            for stream, target in ((process.stdout, output), (process.stderr, errors)):
                os.set_blocking(stream.fileno(), False)
                selector.register(stream, selectors.EVENT_READ, target)
            pending = memoryview(input_bytes)
            if process.stdin is not None:
                if pending:
                    os.set_blocking(process.stdin.fileno(), False)
                    selector.register(process.stdin, selectors.EVENT_WRITE)
                else:
                    process.stdin.close()
            elif pending:
                raise ValueError("host_query_input_unavailable")
            while selector.get_map():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("host_query_deadline")
                for key, _mask in selector.select(remaining):
                    if key.fileobj is process.stdin:
                        try:
                            written = os.write(key.fd, pending[:8192])
                        except BrokenPipeError:
                            pending = pending[:0]
                        except BlockingIOError:
                            continue
                        else:
                            pending = pending[written:]
                            if not pending and input_tail is not None:
                                pending = memoryview(input_tail.read(65_536))
                        if not pending:
                            selector.unregister(key.fileobj)
                            process.stdin.close()
                        continue
                    try:
                        chunk = os.read(key.fd, 8192)
                    except BlockingIOError:
                        continue
                    if not chunk:
                        selector.unregister(key.fileobj)
                    else:
                        if len(output) + len(errors) + len(chunk) > maximum_output_bytes:
                            raise ValueError("host_query_output_limit")
                        key.data.extend(chunk)
            code = process.wait(timeout=max(0, deadline - time.monotonic()))
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
    return subprocess.CompletedProcess(process.args, code, bytes(output), bytes(errors))


def _digest(value: bytes) -> str:
    """固定安装成员与规范事实均使用带算法摘要。"""
    return "sha256:" + hashlib.sha256(value).hexdigest()


def _loaded_python_dependencies(deployment_paths: DeploymentPathsV1) -> Mapping[str, str]:
    """核实际执行的原生标准库归档、源码和扩展；共享源码缓存不参与执行。"""
    root = deployment_paths.host_path(Path(KNOWLEDGE_HOST_PYTHON_ROOT_PATH))
    archive = deployment_paths.host_path(Path(KNOWLEDGE_HOST_PYTHON_STDLIB_ARCHIVE_PATH))
    files = {root / "lib/libpython3.12.so.1.0", archive}
    for module in tuple(sys.modules.values()):
        spec = getattr(module, "__spec__", None)
        origin = getattr(spec, "origin", None)
        if isinstance(origin, str) and Path(origin).is_relative_to(root):
            path = Path(origin)
            if path.is_relative_to(archive) and getattr(getattr(spec, "loader", None), "archive", None) == str(archive):
                continue
            if path.suffix not in {".py", ".so"}:
                raise ValueError("host_python_dependency_kind_untrusted")
            files.add(path)
    return {str(path): _digest(read_trusted_root_regular_v1(
        path, mode=0o755 if ".so" in path.name else 0o644, maximum_bytes=33_554_432,
        allow_empty=path.suffix == ".py",
    )) for path in sorted(files)}


def _sudo_plugin_identity() -> Mapping[str, str]:
    """绑定实际 sudoers 插件及 root 配置；未知策略插件不能用相似长列表自证权限。"""
    raw = read_trusted_root_regular_v1(Path("/etc/sudo.conf"), mode=0o644, maximum_bytes=65_536)
    plugins: dict[str, str] = {}
    directory: str | None = None
    for line in raw.decode("utf-8").split("\n"):
        active = line.rstrip("\r").partition("#")[0].strip(" \t")
        # sudo.conf 不使用 shell 词法。未知引号、转义或续行不能被自动解码成另一个路径。
        if (any(char in active for char in "\\\"'")
                or any((ord(char) < 32 or char.isspace()) and char not in " \t" for char in active)):
            raise ValueError("sudo_configuration_lexical_unknown")
        parts = re.split(r"[ \t]+", active) if active else []
        if not parts:
            continue
        directive = parts[0].casefold()
        if directive == "plugin":
            if (len(parts) != 3 or parts[1] not in {"sudoers_policy", "sudoers_io", "sudoers_audit"}
                    or parts[1] in plugins or parts[2] != "sudoers.so"):
                raise ValueError("sudo_policy_plugin_unknown")
            plugins[parts[1]] = parts[2]
        elif directive == "path":
            if len(parts) != 3 or parts[1].casefold() not in {
                "plugin_dir", "askpass", "sesh", "noexec", "intercept", "devsearch",
            }:
                raise ValueError("sudo_configuration_path_unknown")
            if parts[1].casefold() == "plugin_dir":
                if directory is not None or not Path(parts[2]).is_absolute() or not parts[2].endswith("/"):
                    raise ValueError("sudo_policy_plugin_directory_unknown")
                directory = parts[2]
        elif directive not in {"set", "debug"}:
            raise ValueError("sudo_configuration_unknown")
    version = read_host_query_v1((str(HOST_SUDO_EXECUTABLE_PATH), "-V"), accepted_codes=frozenset({0}))
    lines = version.stdout.decode("utf-8").splitlines()
    if version.stderr:
        raise ValueError("sudo_policy_plugin_version_unknown")
    _require_sudo_plugins_v1(lines)
    if directory is None:
        directory = _compiled_sudo_plugin_directory_v1(lines)
    library = read_trusted_root_regular_v1(Path(directory + "sudoers.so"), mode=0o644, maximum_bytes=8_388_608)
    return {"configuration": _digest(raw), "plugin": _digest(library)}


def _require_sudo_plugins_v1(lines: list[str]) -> None:
    """前端与授权、审计和 I/O 插件必须逐项唯一，且为同一受支持的输出格式。"""
    versions = []
    for prefix in ("Sudo version ", "Sudoers policy plugin version ",
                   "Sudoers I/O plugin version ", "Sudoers audit plugin version "):
        matches = [line.removeprefix(prefix) for line in lines if line.startswith(prefix)]
        if len(matches) != 1:
            raise ValueError("sudo_policy_plugin_version_unknown")
        versions.extend(matches)
    if len(set(versions)) != 1 or versions[0] not in {"1.9.9", "1.9.15p5"}:
        raise ValueError("sudo_policy_plugin_version_unknown")


def _compiled_sudo_plugin_directory_v1(lines: list[str]) -> str:
    """按 sudo configure 的 prefix→exec_prefix→libexecdir→plugindir 展开实际编译目录。"""
    configuration = [line.removeprefix("Configure options: ") for line in lines
                     if line.startswith("Configure options: ")]
    if len(configuration) != 1:
        raise ValueError("sudo_policy_plugin_directory_unknown")
    if any((ord(char) < 32 or char.isspace()) and char not in " \t" for char in configuration[0]):
        raise ValueError("sudo_policy_plugin_directory_unknown")
    options = re.split(r"[ \t]+", configuration[0].strip(" \t"))
    values: dict[str, str] = {}
    free_text_seen = False
    canonical = {"--prefix", "--exec-prefix", "--libexecdir", "--with-plugindir"}
    linkage = {"disable_shared", "disable_dlopen", "enable_static_sudoers", "enable_shared", "enable_dlopen"}
    for option in options:
        # sudo 的 CONFIGURE_ARGS="$@" 丢失 argv 引用；-v 是 GNU configure 的无关开关。
        # 发行版可显式给出安装时的 mv 可执行文件，不参与加载路径展开。
        if option == "-v" or re.fullmatch(r"MVPROG=/(?:usr/)?bin/mv", option):
            continue
        name, separator, value = option.partition("=")
        normalized = name.lstrip("-").replace("-", "_").replace(".", "_").replace("+", "_")
        directory_alias = normalized in {"prefix", "exec_prefix", "libexecdir", "plugindir", "with_plugindir"} or (
            name.startswith("-") and any(key.startswith(name.lstrip("-"))
                                        for key in ("prefix", "exec-prefix", "libexecdir"))
        )
        # 自由提示或通知正文之后的控制项可能只是正文；不能将它们当作真实编译参数。
        if free_text_seen and (name in canonical or directory_alias or normalized in linkage):
            raise ValueError("sudo_policy_plugin_directory_unknown")
        if not option.startswith("--"):
            if not free_text_seen or separator or option.startswith("-"):
                raise ValueError("sudo_policy_plugin_directory_unknown")
            continue
        if normalized in {"with_passprompt", "with_mailsubject", "with_badpass_message"}:
            if not separator:
                raise ValueError("sudo_policy_plugin_directory_unknown")
            free_text_seen = True
            continue
        if normalized in linkage and not (
            normalized in {"enable_shared", "enable_dlopen"} and (not separator or value == "yes")
        ):
            raise ValueError("sudo_policy_plugin_linkage_unknown")
        if name not in canonical and directory_alias:
            raise ValueError("sudo_policy_plugin_directory_unknown")
        if name in canonical:
            if not separator or not value or name in values:
                raise ValueError("sudo_policy_plugin_directory_unknown")
            values[name] = value

    def expand(value: str, substitutions: Mapping[str, str]) -> str:
        result = value
        for name, replacement in substitutions.items():
            result = result.replace("${" + name + "}", replacement)
        if (re.fullmatch(r"/[A-Za-z0-9_./+-]+", result) is None or "//" in result
                or any(part in {".", ".."} for part in result.split("/"))):
            raise ValueError("sudo_policy_plugin_directory_unknown")
        return result.rstrip("/")

    # 这些缺省值和展开关系属于受支持版本的编译接口；不枚举发行版的候选目录。
    if "--prefix" not in values or "${libexecdir}" in values.get("--with-plugindir", ""):
        # 显式 libexecdir 引用涉及 configure 的前后赋值；没有明确 prefix 也不能按最终默认值猜中间展开。
        raise ValueError("sudo_policy_plugin_directory_unknown")
    prefix = expand(values["--prefix"], {})
    executable_prefix = expand(values.get("--exec-prefix", "${prefix}"), {"prefix": prefix})
    libexec = expand(values.get("--libexecdir", "${exec_prefix}/libexec"),
                     {"prefix": prefix, "exec_prefix": executable_prefix})
    plugin = expand(values.get("--with-plugindir", libexec + "/sudo"),
                    {"prefix": prefix, "exec_prefix": executable_prefix, "libexecdir": libexec})
    return plugin + "/"


@dataclass(frozen=True, slots=True)
class ManagedAuthorizationObservationV1:
    """本次只读核对的授权摘要、静态安装依赖及实际受管账号。"""

    authorization_digest: str
    installation_dependency_digest: str
    protected_accounts: tuple[str, ...]


def observe_managed_authorizations_v1(
    operator_users: tuple[str, ...], *, deployment_paths: DeploymentPathsV1,
) -> ManagedAuthorizationObservationV1:
    """角色来自受信安装声明，完整 sudo 授权只用于核对；不从授权反向生成角色。"""
    import pwd

    sudo_digest = digest_trusted_root_executable_v1(Path(HOST_SUDO_EXECUTABLE_PATH), maximum_bytes=268_435_456)
    python_digest = digest_trusted_root_executable_v1(
        deployment_paths.host_path(Path(HOST_PYTHON312_EXECUTABLE_PATH)), maximum_bytes=268_435_456,
    )
    helpers: dict[str, str] = {}
    native_accounts: dict[str, object] = {}
    workbench_account: str | None = None
    workbench_commands: tuple[ManagedSudoCommandV1, ...] = ()
    binding_path = deployment_paths.host_path(Path(KNOWLEDGE_APPLICATION_BINDING_PATH))
    try:
        raw = read_trusted_root_regular_v1(
            binding_path, mode=0o444, maximum_bytes=16_384, approved_root=deployment_paths.approved_root,
        )
    except FileNotFoundError:
        # KB 独立安装没有原生工作台角色；已声明但损坏的记录不能降级为独立安装。
        pass
    else:
        document = loads_strict_json(raw.decode("utf-8"))
        if isinstance(document, Mapping) and document.get("runtime_kind") == "systemd":
            native = NativeApplicationRuntimeBindingV1.from_object(document)
            if native.deployment_run_ref != deployment_paths.run_ref or raw != native.canonical_bytes():
                raise ValueError("managed_role_installation_invalid")
            service = next(item for item in native.services if item.service_code == "backend")
            account = pwd.getpwuid(service.uid)
            workbench_account = account.pw_name
            if (account.pw_uid, account.pw_gid) != (service.uid, service.gid):
                raise ValueError("managed_role_account_changed")
            for installed_service in native.services:
                name = pwd.getpwuid(installed_service.uid).pw_name
                current = pwd.getpwnam(name)
                if (current.pw_uid, current.pw_gid) != (installed_service.uid, installed_service.gid):
                    raise ValueError("managed_role_account_changed")
                native_accounts[name] = {"uid": current.pw_uid, "gid": current.pw_gid,
                                         "groups": sorted(os.getgrouplist(name, current.pw_gid))}
            files = dict(native.configuration_files)
            workbench_commands = tuple(ManagedSudoCommandV1(
                PurePosixPath(native.control_helper).parent / command.executable.name,
                command.arguments, command.denied,
            ) for command in WORKBENCH_SUDO_COMMANDS_V1)
            for command in workbench_commands:
                path = str(command.executable)
                helper_digest = digest_trusted_root_executable_v1(Path(path), maximum_bytes=16_777_216)
                if files.get(path) != helper_digest:
                    raise ValueError("managed_role_helper_changed")
                helpers[path] = helper_digest
            helpers["application_installation"] = _digest(raw)
    if workbench_account is not None and workbench_account not in operator_users:
        raise ValueError("managed_workbench_operator_missing")
    commands = knowledge_operator_sudo_commands_v1(
        InternalDueTaskSetV1.QDRANT_CONTROL.arguments, instance_resources=deployment_paths.instance_resources,
    )
    authorizations: dict[str, object] = {}
    accounts = tuple(dict.fromkeys((*operator_users, KNOWLEDGE_MAINTENANCE_ACCOUNT_NAME_V1, *native_accounts)))
    for name in accounts:
        completed = read_host_query_v1(
            (str(HOST_SUDO_EXECUTABLE_PATH), "-n", "-U", name, "-ll"), accepted_codes=frozenset({0, 1}),
            observed_accounts=accounts, deployment_paths=deployment_paths,
        )
        if completed.stderr:
            raise ValueError("sudo_authorization_query_failed")
        observed = parse_effective_sudo_authorization_v1(completed.stdout.decode("utf-8"), account=name)
        expected = (() if name not in operator_users else commands + (
            workbench_commands if name == workbench_account else ()
        ))
        security = require_managed_sudo_authorization_v1(observed, expected_commands=expected)
        if observed.entries and completed.returncode != 0:
            raise ValueError("sudo_authorization_exit_inconsistent")
        authorizations[name] = {"entries": [asdict(entry) for entry in observed.entries], "security_defaults": security}
    return ManagedAuthorizationObservationV1(
        _digest(canonical_json_bytes_v1(authorizations)), _digest(canonical_json_bytes_v1({
        "sudo": sudo_digest, "python": python_digest, "helpers": helpers, "native_accounts": native_accounts,
        "python_dependencies": _loaded_python_dependencies(deployment_paths),
        "sudo_plugin": _sudo_plugin_identity(),
        "tools": {str(path): digest_trusted_root_executable_v1(Path(path), maximum_bytes=268_435_456)
                  for path in (HOST_DOCKER_EXECUTABLE_PATH, HOST_VISUDO_EXECUTABLE_PATH,
                               HOST_SETPRIV_EXECUTABLE_PATH,
                               HOST_SYSTEMCTL_EXECUTABLE_PATH, HOST_BUSCTL_EXECUTABLE_PATH)},
    })), accounts)


def observe_loaded_control_units_v1(
    *, task_types: tuple[OutboxTaskTypeV1, ...] | None = None,
    deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
) -> str:
    """固定后台单元须已加载且满足调用认证，不要求它正在执行，也不启动 timer。"""
    fields = _UNIT_FIELDS
    units = {
        deployment_paths.systemd_unit(KNOWLEDGE_MANAGED_UNIT_PREFIX_V1 + item.unit_code + ".service"): item.arguments
        for item in background_control_units_v1()
        if task_types is None or item.task_type in task_types
    }
    if not units or task_types is not None and len(units) != len(set(task_types)):
        raise ValueError("loaded_unit_selection_invalid")
    digest_trusted_root_executable_v1(Path(HOST_SYSTEMCTL_EXECUTABLE_PATH), maximum_bytes=268_435_456)
    digest_trusted_root_executable_v1(Path(HOST_BUSCTL_EXECUTABLE_PATH), maximum_bytes=268_435_456)
    completed = read_host_query_v1(
        (str(HOST_SYSTEMCTL_EXECUTABLE_PATH), "show", "--all", "--property=" + ",".join(fields), *units),
        accepted_codes=frozenset({0}), deployment_paths=deployment_paths,
    )
    if completed.stderr:
        raise ValueError("loaded_unit_query_failed")
    seen: set[str] = set()
    configurations: dict[str, str] = {}
    for block in completed.stdout.decode("utf-8").strip().split("\n\n"):
        values: dict[str, str] = {}
        for line in block.splitlines():
            key, separator, value = line.partition("=")
            if separator != "=" or key not in fields or key in values:
                raise ValueError("loaded_unit_properties_invalid")
            values[key] = value
        unit = values.get("Id", "")
        if unit not in units or unit in seen or set(values) != set(fields):
            raise ValueError("loaded_unit_identity_invalid")
        seen.add(unit)
        for path in (Path(SYSTEMD_UNIT_ROOT_PATH / unit), Path(SYSTEMD_UNIT_ROOT_PATH / unit).with_suffix(".timer")):
            configurations[str(path)] = _digest(read_trusted_root_regular_v1(path, mode=0o644, maximum_bytes=65_536))
        expected = {
            "LoadState": "loaded", "FragmentPath": str(SYSTEMD_UNIT_ROOT_PATH / unit), "DropInPaths": "",
            "User": "root", "Group": "root", "SupplementaryGroups": "", "NoNewPrivileges": "yes",
            "Environment": "", "Type": "oneshot", "RemainAfterExit": "no",
        }
        if any(values[key] != value for key, value in expected.items()):
            raise ValueError("loaded_unit_authentication_changed")
        # 原生数组同时证明没有第二条 ExecStart，也证明被 systemctl 省略的 EnvironmentFiles 确实为空。
        escaped = "".join(char if char.isascii() and char.isalnum() else f"_{ord(char):02x}" for char in unit)
        native = read_host_query_v1(
            (str(HOST_BUSCTL_EXECUTABLE_PATH), "--json=short", "get-property", "org.freedesktop.systemd1",
             "/org/freedesktop/systemd1/unit/" + escaped, "org.freedesktop.systemd1.Service",
             "ExecStart", "EnvironmentFiles"), accepted_codes=frozenset({0}), deployment_paths=deployment_paths,
        )
        rows = native.stdout.decode("utf-8").splitlines()
        if native.stderr or len(rows) != 2:
            raise ValueError("loaded_unit_native_properties_invalid")
        execution, environment_files = (loads_strict_json(row) for row in rows)
        if (not isinstance(execution, dict) or set(execution) != {"type", "data"}
                or execution["type"] != "a(sasbttttuii)" or not isinstance(execution["data"], list)
                or len(execution["data"]) != 1
                or environment_files != {"type": "a(sb)", "data": []}):
            raise ValueError("loaded_unit_exec_changed")
        item = execution["data"][0]
        launcher = str(deployment_paths.host_path(Path(KNOWLEDGE_KBCTL_LAUNCH_PATH)))
        if (not isinstance(item, list) or len(item) != 10
                or item[:2] != [launcher, [launcher, *units[unit]]]
                or item[2] is not False or any(type(value) is not int for value in item[3:])):
            raise ValueError("loaded_unit_exec_changed")
    if seen != set(units):
        raise ValueError("loaded_unit_missing")
    return _digest(canonical_json_bytes_v1(configurations))


def _effective_permissions(snapshot: os.stat_result, acl: bytes | None, *, uid: int, gids: frozenset[int]) -> int:
    """按 POSIX ACL 的 user/group/mask 优先级裁决；未知编码不回退到 mode。"""
    mode = stat.S_IMODE(snapshot.st_mode)
    if acl is None:
        return (mode >> (6 if uid == snapshot.st_uid else 3 if snapshot.st_gid in gids else 0)) & 7
    if len(acl) < 28 or (len(acl) - 4) % 8 or struct.unpack_from("<I", acl)[0] != 2:
        raise ValueError("socket_acl_invalid")
    entries: dict[tuple[int, int], int] = {}
    for tag, perm, identity in struct.iter_unpack("<HHI", acl[4:]):
        if tag not in {1, 2, 4, 8, 16, 32} or perm > 7 or (tag, identity) in entries:
            raise ValueError("socket_acl_invalid")
        if (tag in {1, 4, 16, 32}) != (identity == 0xFFFFFFFF):
            raise ValueError("socket_acl_invalid")
        entries[tag, identity] = perm
    if any((tag, 0xFFFFFFFF) not in entries for tag in (1, 4, 32)):
        raise ValueError("socket_acl_invalid")
    mask = entries.get((16, 0xFFFFFFFF), 7)
    if any(tag in {2, 8} for tag, _ in entries) and (16, 0xFFFFFFFF) not in entries:
        raise ValueError("socket_acl_invalid")
    if uid == snapshot.st_uid:
        return entries[1, 0xFFFFFFFF]
    if (2, uid) in entries:
        return entries[2, uid] & mask
    group_permissions = [perm for (tag, identity), perm in entries.items()
                         if tag == 8 and identity in gids or tag == 4 and snapshot.st_gid in gids]
    if group_permissions:
        return sum({1 << bit for perm in group_permissions for bit in range(3) if perm & (1 << bit)}) & mask
    return entries[32, 0xFFFFFFFF]


def require_docker_socket_inaccessible_v1(account_names: tuple[str, ...]) -> None:
    """重启后的新 socket 重新核实际权限；仅同次观察核身份稳定，不跨调用冻结 inode。"""
    import pwd

    socket_path = DockerClientEnvironmentV1.LOCAL_UNIX_SOCKET.daemon_socket_path_v1
    alias_snapshot: os.stat_result | None = None
    if socket_path.parent == Path("/var/run") and Path("/var/run").is_symlink():
        alias_snapshot = os.lstat("/var/run")
        alias_parent = os.stat("/var", follow_symlinks=False)
        if (os.readlink("/var/run") != "/run" or alias_snapshot.st_uid != 0
                or not stat.S_ISDIR(alias_parent.st_mode) or alias_parent.st_uid != 0
                or stat.S_IMODE(alias_parent.st_mode) & 0o022):
            raise ValueError("docker_socket_alias_invalid")
        socket_path = Path("/run") / socket_path.name
        if str(socket_path) not in DockerClientEnvironmentV1.LOCAL_UNIX_SOCKET.daemon_socket_paths_v1:
            raise ValueError("docker_socket_alias_invalid")
    snapshots: list[tuple[Path, os.stat_result, bytes | None]] = []
    for path in (*reversed(socket_path.parents), socket_path):
        snapshot = os.stat(path, follow_symlinks=False)
        if not (stat.S_ISSOCK(snapshot.st_mode) if path == socket_path else stat.S_ISDIR(snapshot.st_mode)):
            raise ValueError("docker_socket_path_invalid")
        if snapshot.st_uid != 0 or path != socket_path and stat.S_IMODE(snapshot.st_mode) & 0o022:
            raise ValueError("docker_socket_path_untrusted")
        try:
            acl = os.getxattr(path, "system.posix_acl_access", follow_symlinks=False)
        except OSError as error:
            if error.errno != errno.ENODATA:
                raise
            acl = None
        snapshots.append((path, snapshot, acl))
    for name in account_names:
        account = pwd.getpwnam(name)
        gids = frozenset(os.getgrouplist(name, account.pw_gid))
        if account.pw_uid == 0:
            raise ValueError("managed_account_root_invalid")
        traversable = all(_effective_permissions(info, acl, uid=account.pw_uid, gids=gids) & 1
                          for _path, info, acl in snapshots[:-1])
        _, info, acl = snapshots[-1]
        if traversable and _effective_permissions(info, acl, uid=account.pw_uid, gids=gids) & 2:
            raise ValueError("managed_account_docker_socket_access")
    for path, previous, _acl in snapshots:
        current = os.stat(path, follow_symlinks=False)
        if (current.st_dev, current.st_ino, current.st_mode, current.st_uid, current.st_gid, current.st_ctime_ns) != (
            previous.st_dev, previous.st_ino, previous.st_mode, previous.st_uid, previous.st_gid, previous.st_ctime_ns,
        ):
            raise ValueError("docker_socket_observation_changed")
    if alias_snapshot is not None:
        current_alias = os.lstat("/var/run")
        if ((current_alias.st_dev, current_alias.st_ino, current_alias.st_ctime_ns)
                != (alias_snapshot.st_dev, alias_snapshot.st_ino, alias_snapshot.st_ctime_ns)
                or os.readlink("/var/run") != "/run"):
            raise ValueError("docker_socket_alias_changed")
