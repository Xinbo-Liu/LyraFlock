"""从版本化边缘策略预验证、原子安装并核验宿主运行材料。

本模块只负责宿主安装布局，不执行 ACL、启动 gateway、启用 unit 或修改发布环境。unit 内容由
``runtime-policy.json`` 的名称和路径字段渲染，避免策略、手写 unit 与外部复制脚本分别维护同一
安装事实。材料 release 提供策略和运行源码，安装器 release 提供精确 Python 身份与唯一安装实现；
两者均须显式传入。安装完成后 unit 仍保持原有 enable/active 状态，正式激活必须在允许的客户端来源 ``/32``
已配置且运行入口 ``validate`` 成功后由运维流程显式执行。
"""

from __future__ import annotations

import os
import secrets
import shlex
import stat
import subprocess
import sys
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path, PurePosixPath
from types import MappingProxyType
from typing import Final, Never

from agent_contracts.deployment.container import (
    OPERATOR_CONTRACT_PROBE_ARGUMENT,
    OPERATOR_CONTRACT_PROBE_OUTPUT,
    OPERATOR_ENTRY_ARGUMENT,
)
from agent_contracts.deployment.instance import DeploymentInstanceIdentity
from agent_contracts.deployment.layout import DeploymentLayout, DeploymentReleaseLayout
from agent_contracts.deployment.python_runtime import (
    RELEASE_IDENTITY_PATH,
    PythonRuntimeContractError,
    isolated_python_environment,
    require_current_python_runtime,
)
from deploy.bounded_subprocess import (
    RegisteredPythonExecutable,
    run_bounded_process,
)
from deploy.control_plane.contracts import DeploymentControlError
from host_filesystem.durability import fsync_directory as _fsync_directory
from scripts.common.cli_arguments import OperationsArgumentParser
from scripts.operations.edge_security.runtime import (
    EdgeRuntimePolicy,
    EdgeSecurityError,
    host_control_environment,
    host_mutation_lock,
    load_edge_runtime_policy,
    read_stable_bounded_file,
    resolve_host_control_executable,
    validate_root_controlled_directory,
)

_MAX_RUNTIME_BYTES: Final[int] = 2 * 1024 * 1024
_MAX_POLICY_BYTES: Final[int] = 64 * 1024
_OPERATOR_PROBE_TIMEOUT_SECONDS: Final[int] = 30
_OPERATOR_PROBE_OUTPUT_LIMIT_BYTES: Final[int] = 256
# 安装阶段外层还须容纳完整包材料验证；单次 systemd 调用仍限五秒，给文件回滚和 reload 留出预算。
_SYSTEMD_COMMAND_TIMEOUT_SECONDS: Final[float] = 5.0
_POSIX_HOST: Final[bool] = os.name == "posix"


class EdgeInstallCommand(StrEnum):
    """边缘安装原语公开的闭合命令集合。"""

    VALIDATE_MATERIALS = "validate-materials"
    INSTALL = "install"
    CHECK = "check"
    REMOVE_EXACT = "remove-exact"


@dataclass(frozen=True, slots=True)
class InstallArtifact:
    """保存一个宿主安装目标的完整内容与 POSIX 权限。

    属性:
        content（bytes）表示目标文件的完整不可变内容。
        mode（int）表示安装后必须精确匹配的权限位。
    """

    content: bytes
    mode: int


@dataclass(slots=True)
class _AtomicInstallEffect:
    """记录一次原子发布在 发布前冻结的独占候选身份。"""

    candidate_identity: os.stat_result | None = None


@dataclass(frozen=True, slots=True)
class _TargetState:
    """绑定受管目标的完整材料与同一次稳定读取所得文件身份。"""

    artifact: InstallArtifact | None
    identity: os.stat_result | None


def _install_target_has_valid_owner(metadata: os.stat_result) -> bool:
    """判断安装目标是否符合当前平台的 root 归属合同。

    参数:
        metadata（os.stat_result）表示安装目标的 no-follow 元数据。

    返回:
        bool: 非 POSIX 平台不声明 Unix owner；POSIX 上仅 ``root:root`` 返回真。
    """

    return os.name != "posix" or (metadata.st_uid == 0 and metadata.st_gid == 0)


def _systemd_path_argument(path: Path) -> str:
    """将已核对的路径作为单个 Exec 参数；路径合同已拒绝引号、转义和展开字符。"""

    text = path.as_posix()
    return f'"{text}"' if " " in text else text


def render_systemd_units(policy: EdgeRuntimePolicy) -> Mapping[Path, InstallArtifact]:
    """从边缘策略渲染 systemd unit 的唯一内容和目标。

    参数:
        policy（EdgeRuntimePolicy）表示 unit 名、安装目录、运行入口和已安装策略路径真源。

    返回:
        Mapping[Path, InstallArtifact]: 绝对 unit 目标到 UTF-8 内容和 ``0644`` 权限的只读映射。

    安全:
        gateway unit 同时使用 ``Requires``、``BindsTo`` 与 ``After`` 绑定 ACL unit；所有 Exec
        命令显式传入策略路径，运行脚本不保留第二个默认安装位置。
    """

    runtime = _systemd_path_argument(policy.systemd.runtime_executable)
    policy_path = _systemd_path_argument(policy.systemd.policy_path)
    acl_name, gateway_name = policy.systemd.start_order
    acl = f"""# 由 runtime-policy.json 经 edge_security.install 渲染；不要直接编辑。
[Unit]
Description=lyraflock edge Docker ACL
Requires=docker.service
After=docker.service network-online.target
Before={gateway_name}
PartOf=docker.service

[Service]
Type=oneshot
ExecStart={runtime} --policy {policy_path} acl-apply
ExecStartPost={runtime} --policy {policy_path} acl-check
ExecStop={runtime} --policy {policy_path} acl-remove
RemainAfterExit=yes
TimeoutStartSec=30
TimeoutStopSec=30

[Install]
WantedBy=multi-user.target
"""
    gateway = f"""# 由 runtime-policy.json 经 edge_security.install 渲染；不要直接编辑。
[Unit]
Description=lyraflock TLS gateway guarded by edge ACL
Requires=docker.service {acl_name}
BindsTo={acl_name}
After=docker.service {acl_name}
PartOf=docker.service
StartLimitIntervalSec=60
StartLimitBurst=5

[Service]
Type=exec
ExecStart={runtime} --policy {policy_path} gateway-start
ExecStartPost={runtime} --policy {policy_path} gateway-wait-ready
ExecStop={runtime} --policy {policy_path} gateway-stop
Restart=always
RestartSec=2
TimeoutStartSec=120
TimeoutStopSec=30

[Install]
WantedBy=multi-user.target
"""
    return MappingProxyType(
        {
            policy.systemd.unit_directory / acl_name: InstallArtifact(
                acl.encode("utf-8"),
                0o644,
            ),
            policy.systemd.unit_directory / gateway_name: InstallArtifact(
                gateway.encode("utf-8"),
                0o644,
            ),
        }
    )


def _read_regular_file(path: Path, *, maximum_bytes: int, label: str) -> bytes:
    """有界读取无链接且只有一个硬链接的安装真源。

    参数:
        path（Path）表示待读取的绝对文件。
        maximum_bytes（int）表示允许的最大字节数。
        label（str）表示脱敏错误定位名称。

    返回:
        bytes: 非空且未超过上限的原始内容。

    异常:
        EdgeSecurityError: 路径不是绝对单链接普通文件、不可读、为空或超过上限时抛出。
    """

    try:
        resolved = path.resolve(strict=True)
    except OSError as exc:
        raise EdgeSecurityError(f"{label}不可读取") from exc
    if not path.is_absolute() or resolved != path or path.is_symlink():
        raise EdgeSecurityError(f"{label}必须是绝对无链接文件")
    return read_stable_bounded_file(
        path,
        maximum_bytes=maximum_bytes,
        label=label,
        allow_empty=False,
    )


def _validated_source_root(path: Path, *, label: str) -> Path:
    """解析一个无链接的绝对源码根。

    参数:
        path（Path）表示调用方显式提供的源码目录。
        label（str）表示不包含实际路径值的诊断职责名称。

    返回:
        Path: 与真实路径完全相同的绝对目录。

    异常:
        EdgeSecurityError: 标签为空，或路径相对、缺失、不是目录或经过符号链接时抛出。
    """

    if not label or label != label.strip():
        raise EdgeSecurityError("源码根诊断职责必须是非空规范文本")
    if not path.is_absolute():
        raise EdgeSecurityError(f"{label}必须是绝对路径")
    try:
        resolved = path.resolve(strict=True)
    except OSError as exc:
        raise EdgeSecurityError(f"{label}不存在") from exc
    if resolved != path or not path.is_dir():
        raise EdgeSecurityError(f"{label}必须是无链接真实目录")
    return path


def require_host_python_executable(
    release_root: Path,
) -> PurePosixPath:
    """取得与发布身份精确匹配且由 root 稳定控制的宿主解释器路径。

    参数:
        release_root（Path）表示本次安装的登记目录。

    返回:
        PurePosixPath: 当前进程实际解释器的无链接规范绝对路径。

    异常:
        EdgeSecurityError: 平台不是 POSIX、版本与发布身份不一致，或解释器不受 root 稳定控制时抛出。
    """

    identity_path = release_root / RELEASE_IDENTITY_PATH
    executable = Path(sys.executable)
    try:
        require_current_python_runtime(release_root)
    except (OSError, PythonRuntimeContractError) as exc:
        raise EdgeSecurityError(
            "当前解释器与发布身份声明的精确 Python 版本不一致",
            diagnostic_paths=(identity_path.as_posix(), executable.as_posix()),
        ) from exc
    if os.name != "posix":
        raise EdgeSecurityError("边缘宿主解释器只允许 POSIX 运行环境")
    if not executable.is_absolute():
        raise EdgeSecurityError(
            "当前 Python 解释器必须具有绝对路径",
            diagnostic_paths=(executable.as_posix(),),
        )
    try:
        resolved = executable.resolve(strict=True)
        status = resolved.stat(follow_symlinks=False)
    except OSError as exc:
        raise EdgeSecurityError(
            "当前 Python 解释器不可稳定读取",
            diagnostic_paths=(executable.as_posix(),),
        ) from exc
    if (
        not stat.S_ISREG(status.st_mode)
        or not os.access(resolved, os.X_OK)
        or status.st_uid != 0
        or stat.S_IMODE(status.st_mode) & 0o022
    ):
        raise EdgeSecurityError(
            "当前 Python 解释器必须是 root 控制的可执行普通文件",
            diagnostic_paths=(resolved.as_posix(),),
        )
    current = resolved.parent
    while True:
        try:
            parent_status = current.stat(follow_symlinks=False)
        except OSError as exc:
            raise EdgeSecurityError(
                "当前 Python 解释器目录链不可稳定读取",
                diagnostic_paths=(current.as_posix(),),
            ) from exc
        if (
            not stat.S_ISDIR(parent_status.st_mode)
            or parent_status.st_uid != 0
            or stat.S_IMODE(parent_status.st_mode) & 0o022
        ):
            raise EdgeSecurityError(
                "当前 Python 解释器目录链必须由 root 控制",
                diagnostic_paths=(current.as_posix(),),
            )
        if current.parent == current:
            break
        current = current.parent
    return PurePosixPath(resolved.as_posix())


def _validated_material_source(
    path: Path,
    *,
    release_root: Path,
    label: str,
) -> Path:
    """要求一个材料文件以无链接规范路径位于 release 根内。

    参数:
        path（Path）表示待验证的绝对材料路径。
        release_root（Path）表示已经规范化的材料 release 根。
        label（str）表示不包含实际路径值的材料职责名称。

    返回:
        Path: 保持调用方规范字面值的材料路径。

    异常:
        EdgeSecurityError: 路径缺失、经过链接或逃逸 release 根时抛出。
    """

    try:
        resolved = path.resolve(strict=True)
    except OSError as exc:
        raise EdgeSecurityError(f"{label}不存在") from exc
    if resolved != path:
        raise EdgeSecurityError(f"{label}必须使用无链接规范路径")
    try:
        path.relative_to(release_root)
    except ValueError as exc:
        raise EdgeSecurityError(f"{label}必须位于材料 release 根内") from exc
    return path


def _render_runtime_content(
    policy: EdgeRuntimePolicy,
    runtime_source: bytes,
    *,
    python_executable: PurePosixPath,
) -> bytes:
    """把已验证解释器路径和隔离参数绑定到仅依赖标准库的运行模块。

    参数:
        policy（EdgeRuntimePolicy）表示运行模块源码格式所属的版本化策略。
        runtime_source（bytes）表示 release 中的标准库运行模块源码。
        python_executable（PurePosixPath）表示已通过发布身份校验的宿主解释器规范路径。

    返回:
        bytes: 不读取环境导入配置、不加载 site 且禁止字节码写入的宿主运行入口。

    异常:
        EdgeSecurityError: 解释器路径、源码前缀、UTF-8 编码或 Python 语法非法时抛出。
    """

    executable = python_executable.as_posix()
    if not python_executable.is_absolute():
        raise EdgeSecurityError("边缘运行解释器必须是规范绝对路径")
    if any(ord(character) < 0x20 or ord(character) == 0x7F for character in executable):
        raise EdgeSecurityError("边缘运行解释器路径不得包含控制字符")
    source = runtime_source
    if source.startswith(b"#!"):
        raise EdgeSecurityError("当前边缘运行模块源码不得保存解释器路径")
    _validate_python_module_source(
        source,
        source_path=policy.systemd.runtime_source,
        label="边缘运行模块",
    )
    # 固定 shell 启动行不携带长解释器路径；正文留在文件中，避免占用进程参数预算。
    loader = (
        "import sys;from pathlib import Path;sys.argv=sys.argv[1:];__file__=sys.argv[0];"
        "exec(compile(b'\\n\\n'+Path(__file__).read_bytes().split(b'\\n',2)[2],__file__,'exec'))"
    )
    wrapper = (
        f'#!/bin/sh\nexec {shlex.quote(executable)} -IBS -c {shlex.quote(loader)} "$0" "$@"\n'
    ).encode()
    content = wrapper + source
    if len(content) > _MAX_RUNTIME_BYTES:
        raise EdgeSecurityError("边缘运行入口内容超过安装上限")
    return content


def _validate_python_module_source(
    source: bytes,
    *,
    source_path: Path,
    label: str,
) -> None:
    """确认安装器消费的 Python 模块可由精确解释器语法编译。

    参数:
        source（bytes）表示已经通过普通文件和大小校验的模块内容。
        source_path（Path）表示编译诊断使用的 release 相对路径。
        label（str）表示不包含实际宿主路径的稳定材料职责。

    异常:
        EdgeSecurityError: 模块不是 UTF-8、路径不可作为编译文件名或语法非法时抛出。
    """

    try:
        source_text = source.decode("utf-8")
        compile(
            source_text,
            source_path.as_posix(),
            "exec",
            dont_inherit=True,
        )
    except (SyntaxError, ValueError) as exc:
        raise EdgeSecurityError(f"{label}无法由安装器解释器编译") from exc


def _operator_python_environment(release_root: Path) -> dict[str, str]:
    """构造稳定人工入口及其安装预检共享的隔离 Python 环境。

    参数:
        release_root（Path）表示已经验证的无链接材料 release 根。

    返回:
        dict[str, str]: 只含固定 locale、Python 安全开关和精确 release 导入根的完整环境。
    """

    return isolated_python_environment(
        import_root=release_root,
        include_utf8_locale=True,
    )


def _validate_operator_contract(
    policy: EdgeRuntimePolicy,
    *,
    release_root: Path,
    python_executable: PurePosixPath,
) -> None:
    """以精确解释器执行隐藏探针，证明登记源码真实提供稳定人工路由。

    语法编译只能证明语法有效，不能证明其实现 ``--operator``。本探针使用中央协议常量和有界进程
    执行器，不触发任何运维命令、Docker 查询或宿主写入。

    参数:
        policy（EdgeRuntimePolicy）表示待安装发布的已校验边缘策略。
        release_root（Path）表示包含登记人工入口源码的已验证发布根。
        python_executable（PurePosixPath）表示材料 release 自身已登记的精确解释器路径。

    异常:
        EdgeSecurityError: 当前策略登记入口但源码没有实现完全匹配的探针协议时抛出。
    """

    operator_source = release_root / policy.systemd.operator_source
    expected = (OPERATOR_CONTRACT_PROBE_OUTPUT + "\n").encode("utf-8")
    try:
        result = run_bounded_process(
            RegisteredPythonExecutable(python_executable.as_posix()),
            (
                "-B",
                operator_source.as_posix(),
                OPERATOR_ENTRY_ARGUMENT,
                OPERATOR_CONTRACT_PROBE_ARGUMENT,
            ),
            cwd=release_root,
            env=_operator_python_environment(release_root),
            timeout_seconds=_OPERATOR_PROBE_TIMEOUT_SECONDS,
            maximum_stdout_bytes=_OPERATOR_PROBE_OUTPUT_LIMIT_BYTES,
            maximum_stderr_bytes=_OPERATOR_PROBE_OUTPUT_LIMIT_BYTES,
        )
    except (OSError, ValueError) as exc:
        raise EdgeSecurityError("人工运维入口语义探针无法执行") from exc
    if (
        result.returncode != 0
        or result.stdout != expected
        or result.stderr
        or result.stdout_truncated
        or result.stderr_truncated
        or result.timed_out
        or not result.capture_complete
    ):
        raise EdgeSecurityError("人工运维入口没有实现登记的稳定路由协议")


def _bind_managed_operator_executable(
    policy: EdgeRuntimePolicy,
    target: Path,
) -> EdgeRuntimePolicy:
    """校验当前策略与安装器声明同一个稳定入口目标。

    参数:
        policy（EdgeRuntimePolicy）表示当前材料解析出的边缘策略。
        target（Path）表示由当前安装器策略显式登记的稳定人工入口绝对路径。

    返回:
        EdgeRuntimePolicy: 目标完全一致的原策略。

    异常:
        EdgeSecurityError: 当前策略目标不一致时抛出。
    """

    if policy.systemd.operator_executable != target:
        raise EdgeSecurityError("当前策略与安装器登记了不同的人工运维入口目标")
    return policy


def _registered_operator_artifacts(
    policy: EdgeRuntimePolicy,
    *,
    release: Path,
    policy_source: Path,
    python_executable: PurePosixPath,
) -> tuple[Path, bytes]:
    """按本次登记的实例身份核验策略、双入口目标及解释器并生成相同的启动文件。"""

    from deploy.control_plane.instance import load_release_instance_binding
    from deploy.instance_entry import render_registered_instance_launcher, require_entry_available

    binding = load_release_instance_binding(release)
    if binding is None:
        raise EdgeSecurityError("边缘材料缺少本次安装的实例登记")
    identity = DeploymentInstanceIdentity(Path(binding["deployment_root"]))
    layout = DeploymentLayout(identity.root)
    command_name = binding["command_name"]
    if (
        release != layout.release_layout(release.name).root
        or policy.systemd.operator_executable != Path("/usr/local/bin") / command_name
        or policy.systemd.release_pointer_path != layout.active_release_pointer
        or policy_source != DeploymentReleaseLayout(release).instance_runtime_policy
    ):
        raise EdgeSecurityError("宿主安装目标没有绑定冻结实例")
    require_entry_available(identity, command_name)
    return layout.operator_entry(command_name), render_registered_instance_launcher(
        release_root=release,
        python_executable=python_executable,
    )


def build_install_artifacts(
    policy: EdgeRuntimePolicy,
    *,
    policy_source: Path,
    release_root: Path,
    python_executable: PurePosixPath,
) -> Mapping[Path, InstallArtifact]:
    """构造运行入口、策略、发布指针和 unit 的完整安装闭集。

    运行入口、实例入口、策略与 unit 只取自本次安装的登记材料。

    参数:
        policy（EdgeRuntimePolicy）表示全部安装目标和运行入口真源。
        policy_source（Path）表示材料 release 内调用方显式选择的策略文件。
        release_root（Path）表示无链接的材料发布目录。
        python_executable（PurePosixPath）表示材料 release 自身已登记并通过身份校验的解释器规范路径。

    返回:
        Mapping[Path, InstallArtifact]: 由安装角色派生的稳定只读目标映射。

    异常:
        EdgeSecurityError: 策略或运行入口不属于材料 release，真源不是普通文件，目标重复或内容非法时
            抛出。
    """

    release = _validated_source_root(release_root, label="材料 release 根")
    policy_source = _validated_material_source(
        policy_source,
        release_root=release,
        label="边缘策略真源",
    )
    runtime_source = _validated_material_source(
        release / policy.systemd.runtime_source,
        release_root=release,
        label="边缘运行入口真源",
    )
    runtime_content = _read_regular_file(
        runtime_source,
        maximum_bytes=_MAX_RUNTIME_BYTES,
        label="边缘运行入口真源",
    )
    policy_content = _read_regular_file(
        policy_source,
        maximum_bytes=_MAX_POLICY_BYTES,
        label="边缘策略真源",
    )
    operator_source = _validated_material_source(
        release / policy.systemd.operator_source,
        release_root=release,
        label="人工运维入口真源",
    )
    operator_content = _read_regular_file(
        operator_source,
        maximum_bytes=_MAX_RUNTIME_BYTES,
        label="人工运维入口真源",
    )
    _validate_python_module_source(
        operator_content, source_path=policy.systemd.operator_source, label="人工运维入口模块",
    )
    installed_runtime_content = _render_runtime_content(
        policy, runtime_content, python_executable=python_executable,
    )
    units = render_systemd_units(policy)
    instance_entry, operator_launcher = _registered_operator_artifacts(
        policy, release=release, policy_source=policy_source, python_executable=python_executable,
    )
    artifact_entries: list[tuple[Path, InstallArtifact]] = [
        (policy.systemd.runtime_executable, InstallArtifact(installed_runtime_content, 0o755)),
    ]
    operator_artifact = (
        policy.systemd.operator_executable,
        InstallArtifact(operator_launcher, 0o755),
    )
    artifact_entries.extend(
        (
            (
                policy.systemd.policy_path,
                InstallArtifact(policy_content, 0o644),
            ),
            (
                policy.systemd.release_pointer_path,
                InstallArtifact(
                    (release.as_posix() + "\n").encode("utf-8"),
                    0o644,
                ),
            ),
            *units.items(),
        )
    )
    # 稳定公开入口是宿主材料事务的发布屏障；依赖的 runtime、策略、指针和 unit 全部先落盘。
    artifact_entries.append((instance_entry, InstallArtifact(operator_launcher, 0o755)))
    artifact_entries.append(operator_artifact)
    targets = tuple(path for path, _artifact in artifact_entries)
    if any(not path.is_absolute() for path in targets) or len(set(targets)) != len(
        targets
    ):
        raise EdgeSecurityError("边缘安装角色必须映射到唯一绝对目标")
    return MappingProxyType(dict(artifact_entries))


def _ensure_install_parent(path: Path) -> None:
    """在已证明 root 独占的祖先下逐级建立并复核安装父目录。

    参数:
        path（Path）表示绝对安装目标。

    副作用:
        父目录缺失时以 ``0755`` 逐级建立；已存在时不修改其权限。POSIX 上任何创建都只发生在
        最近既有祖先完成 root 所有、无链接和不可由 group/other 写入的证明之后。

    异常:
        EdgeSecurityError: 既有链无法证明受信、建立失败，或新目录复核失败时抛出。
    """

    parent = path.parent
    if not parent.is_absolute():
        raise EdgeSecurityError("边缘安装父目录必须是绝对路径")
    missing: list[Path] = []
    current = parent
    while True:
        try:
            metadata = current.lstat()
        except FileNotFoundError:
            if current == current.parent:
                raise EdgeSecurityError("边缘安装父目录链缺少文件系统根") from None
            missing.append(current)
            current = current.parent
            continue
        except OSError as exc:
            raise EdgeSecurityError("边缘安装父目录链不可检查") from exc
        if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISDIR(metadata.st_mode):
            raise EdgeSecurityError("边缘安装父目录链包含链接或非目录")
        break
    if _POSIX_HOST:
        validate_root_controlled_directory(current)
    for directory in reversed(missing):
        try:
            directory.mkdir(mode=0o755)
        except OSError as exc:
            raise EdgeSecurityError("边缘安装父目录不可建立") from exc
        if _POSIX_HOST:
            validate_root_controlled_directory(directory)
    if not _POSIX_HOST:
        try:
            resolved = parent.resolve(strict=True)
        except OSError as exc:
            raise EdgeSecurityError("边缘安装父目录不可用") from exc
        if resolved != parent or not parent.is_dir() or parent.is_symlink():
            raise EdgeSecurityError("边缘安装父目录必须是无链接真实目录")


def _snapshot_install_target(path: Path) -> InstallArtifact | None:
    """读取现有安装目标以支持失败后的精确回滚。

    参数:
        path（Path）表示尚未修改的绝对目标。

    返回:
        InstallArtifact | None: 已有 root 管理普通文件的内容与权限；目标不存在时返回 ``None``。

    异常:
        EdgeSecurityError: 目标是链接、非普通文件、非 root 所有或内容超过运行入口上限时抛出。
    """

    if path.is_symlink():
        raise EdgeSecurityError("拒绝快照链接形式的边缘安装目标")
    if not path.exists():
        return None
    content = _read_regular_file(
        path,
        maximum_bytes=_MAX_RUNTIME_BYTES,
        label="既有边缘安装目标",
    )
    status = path.stat(follow_symlinks=False)
    if not _install_target_has_valid_owner(status):
        raise EdgeSecurityError("既有边缘安装目标必须归 root:root")
    return InstallArtifact(content, stat.S_IMODE(status.st_mode))


def _snapshot_target_state(path: Path) -> _TargetState:
    """在内容读取前后冻结同一目标身份；稳定缺失返回空状态。"""

    try:
        before_identity = path.stat(follow_symlinks=False)
    except FileNotFoundError:
        try:
            path.stat(follow_symlinks=False)
        except FileNotFoundError:
            return _TargetState(None, None)
        raise EdgeSecurityError("边缘安装目标在身份快照期间出现") from None
    artifact = _snapshot_install_target(path)
    if artifact is None:
        raise EdgeSecurityError("边缘安装目标在身份快照期间消失")
    after_identity = path.stat(follow_symlinks=False)
    if not os.path.samestat(before_identity, after_identity):
        raise EdgeSecurityError("边缘安装目标在身份快照期间被替换")
    return _TargetState(artifact, after_identity)


def _target_state_matches(current: _TargetState, expected: _TargetState) -> bool:
    """判断当前材料及文件身份是否仍为同一个冻结目标状态。"""

    if current.artifact is None or expected.artifact is None:
        return (current.artifact is None and expected.artifact is None
                and current.identity is None and expected.identity is None)
    if current.artifact.content != expected.artifact.content or (
        os.name == "posix" and current.artifact.mode != expected.artifact.mode
    ):
        return False
    return (
        current.identity is not None
        and expected.identity is not None
        and os.path.samestat(current.identity, expected.identity)
    )


def _reconcile_artifact_effect(
    path: Path,
    *,
    before: _TargetState,
    after: _TargetState,
) -> bool | None:
    """把独占发布或移除后目标精确归属为后态、前态或未知状态。"""

    try:
        current = _snapshot_target_state(path)
    except (EdgeSecurityError, OSError):
        return None
    if _target_state_matches(current, after):
        return True
    if _target_state_matches(current, before):
        return False
    return None


def _raise_artifact_recovery_failure(
    message: str,
    original: BaseException,
    recovery_failures: Sequence[BaseException],
) -> Never:
    """聚合原失败与恢复失败，并只让含控制流的分组越过稳定 CLI 边界。"""

    grouped = BaseExceptionGroup(message, [original, *recovery_failures])
    if isinstance(grouped, ExceptionGroup):
        raise EdgeSecurityError(message) from grouped
    raise grouped


def _atomic_install(
    path: Path,
    artifact: InstallArtifact,
    *,
    effect: _AtomicInstallEffect | None = None,
) -> None:
    """用同目录临时文件独占发布单个受管目标，不覆盖任何既有文件。

    参数:
        path（Path）表示已经验证父目录的绝对目标。
        artifact（InstallArtifact）表示完整内容与精确权限。
        effect（_AtomicInstallEffect | None）表示可选事务 effect 句柄；存在时在 发布前绑定本次
            独占候选身份，供异常后的所有权调和使用。

    副作用:
        临时文件刷盘后以新硬链接独占创建目标，删除临时名称并同步父目录。

    异常:
        EdgeSecurityError: 目标形态、临时文件、权限、写入或替换失败时抛出。
    """

    if effect is not None and effect.candidate_identity is not None:
        raise EdgeSecurityError("原子安装 effect 句柄不得重复使用")
    if path.is_symlink():
        raise EdgeSecurityError("拒绝覆盖链接形式的边缘安装目标")
    if path.exists():
        try:
            existing = path.stat(follow_symlinks=False)
        except OSError as exc:
            raise EdgeSecurityError("边缘安装目标不可检查") from exc
        if not stat.S_ISREG(existing.st_mode) or existing.st_nlink != 1:
            raise EdgeSecurityError("边缘安装目标必须是单链接普通文件")
        raise EdgeSecurityError("边缘安装目标已存在，拒绝覆盖")
    temporary = path.parent / f".{path.name}.{secrets.token_hex(16)}.tmp"
    descriptor = -1
    candidate_identity: os.stat_result | None = None
    try:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        flags |= getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(temporary, flags, artifact.mode)
        candidate_identity = os.fstat(descriptor)
        if effect is not None:
            effect.candidate_identity = candidate_identity
        if hasattr(os, "fchmod"):
            os.fchmod(descriptor, artifact.mode)
        else:
            os.chmod(temporary, artifact.mode)
        with os.fdopen(descriptor, "wb", closefd=True) as stream:
            descriptor = -1
            stream.write(artifact.content)
            stream.flush()
            os.fsync(stream.fileno())
        if not os.path.samestat(candidate_identity, temporary.stat(follow_symlinks=False)):
            raise EdgeSecurityError("边缘安装临时文件在发布前被替换")
        os.link(temporary, path, follow_symlinks=False)
        if not os.path.samestat(candidate_identity, temporary.stat(follow_symlinks=False)):
            raise EdgeSecurityError("边缘安装临时文件在发布时被替换")
        temporary.unlink()
        _fsync_directory(path.parent)
    except OSError as exc:
        raise EdgeSecurityError("边缘安装文件无法原子发布") from exc
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        try:
            current_temporary = temporary.stat(follow_symlinks=False)
        except OSError:
            # 无法确认临时路径仍属于本轮候选时保留现场，不能用通用 finally 删除潜在竞争者。
            pass
        else:
            if candidate_identity is not None and os.path.samestat(candidate_identity, current_temporary):
                with suppress(FileNotFoundError):
                    temporary.unlink()


def _run_system_command(
    executable: str,
    arguments: Sequence[str],
    *,
    control_path: Sequence[Path],
    check: bool,
) -> subprocess.CompletedProcess[str]:
    """以固定环境和短于安装阶段的总期限调用已静态分类的 systemd 工具。

    参数:
        executable（str）表示内部调用方选择的 ``systemctl`` 或 ``systemd-analyze``。
        arguments（Sequence[str]）表示不含可执行文件的参数数组。
        control_path（Sequence[Path]）表示策略登记的受信可执行文件目录。
        check（bool）表示非零退出是否转换为边缘安装错误。

    返回:
        subprocess.CompletedProcess[str]: 不含 shell 展开的命令结果。

    异常:
        EdgeSecurityError: PATH 或实际 executable 不受信、命令超时、文件缺失，或 ``check`` 为真且
            命令失败时抛出。
    """

    environment = host_control_environment(control_path)
    if executable == "systemctl":
        executable_path = resolve_host_control_executable(environment, "systemctl")
    elif executable == "systemd-analyze":
        executable_path = resolve_host_control_executable(environment, "systemd-analyze")
    else:
        raise EdgeSecurityError("systemd 工具未进入静态允许集合")
    try:
        result = subprocess.run(
            (executable_path.as_posix(), *arguments),
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=environment,
            timeout=_SYSTEMD_COMMAND_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as exc:
        # 超时必须先回到安装器的事务栈；若依赖外层阶段强杀，已发布文件将绕过下方快照回滚。
        raise EdgeSecurityError("systemd 命令执行超时") from exc
    except OSError as exc:
        raise EdgeSecurityError("systemd 工具不可执行") from exc
    if check and result.returncode != 0:
        raise EdgeSecurityError("systemd 命令执行失败")
    return result


def _require_units_inactive(policy: EdgeRuntimePolicy) -> None:
    """只有明确证明每个边缘 unit 非活动时才允许替换运行材料。

    参数:
        policy（EdgeRuntimePolicy）表示 ACL 与 gateway unit 的策略名称。

    异常:
        EdgeSecurityError: 查询失败、返回空值/未登记状态，或任一 unit 仍活动或处于过渡态时抛出。
    """

    for unit in policy.systemd.unit_names:
        result = _run_system_command(
            "systemctl",
            ("is-active", unit),
            control_path=policy.systemd.control_path,
            check=False,
        )
        state = result.stdout.strip()
        if result.returncode <= 0 or state not in {"inactive", "failed", "unknown"}:
            raise EdgeSecurityError("边缘 unit 非活动状态无法证明，拒绝替换安装材料")


def _require_systemd_unit_directory(policy: EdgeRuntimePolicy) -> None:
    """确认策略目录属于当前 systemd manager 的真实 unit 搜索路径。

    参数:
        policy（EdgeRuntimePolicy）表示待安装 unit 的目录真源。

    异常:
        EdgeSecurityError: systemd 未返回规范绝对目录，或策略目录不在当前加载路径中时抛出。

    副作用:
        只执行 ``systemd-analyze unit-paths``；不加载、启用或启动 unit。
    """

    result = _run_system_command(
        "systemd-analyze",
        ("unit-paths",),
        control_path=policy.systemd.control_path,
        check=True,
    )
    paths: set[Path] = set()
    for line in result.stdout.splitlines():
        if not line or line != line.strip():
            raise EdgeSecurityError("systemd unit 搜索路径输出不规范")
        path = Path(line)
        if not path.is_absolute():
            raise EdgeSecurityError("systemd unit 搜索路径必须是绝对目录")
        paths.add(path)
    if policy.systemd.unit_directory not in paths:
        raise EdgeSecurityError("策略 unit 目录不在当前 systemd 搜索路径中")


def verify_installation(
    policy: EdgeRuntimePolicy,
    artifacts: Mapping[Path, InstallArtifact],
) -> None:
    """核验全部安装文件内容、权限、归属和 systemd 语义。

    参数:
        policy（EdgeRuntimePolicy）表示 ACL/gateway unit 名与安装目录真源。
        artifacts（Mapping[Path, InstallArtifact]）表示本次 release 应产生的完整目标闭集。

    异常:
        EdgeSecurityError: 文件闭集任一内容、形态、权限、root 归属或 unit 语法发生漂移时抛出。
    """

    _require_systemd_unit_directory(policy)
    for path, artifact in artifacts.items():
        content = _read_regular_file(
            path,
            maximum_bytes=max(len(artifact.content), 1),
            label="边缘安装目标",
        )
        status = path.stat(follow_symlinks=False)
        if content != artifact.content or stat.S_IMODE(status.st_mode) != artifact.mode:
            raise EdgeSecurityError("边缘安装目标内容或权限漂移")
        if not _install_target_has_valid_owner(status):
            raise EdgeSecurityError("边缘安装目标必须归 root:root")
    unit_paths = tuple(render_systemd_units(policy))
    _run_system_command(
        "systemd-analyze",
        ("verify", *(str(path) for path in unit_paths)),
        control_path=policy.systemd.control_path,
        check=True,
    )


def _install_artifact_transaction(
    policy: EdgeRuntimePolicy,
    artifacts: Mapping[Path, InstallArtifact],
) -> None:
    """宿主短锁保护占用复核、独占创建和失败清理。"""

    with host_mutation_lock():
        _install_artifact_transaction_locked(policy, artifacts)


def _install_artifact_transaction_locked(
    policy: EdgeRuntimePolicy,
    artifacts: Mapping[Path, InstallArtifact],
) -> None:
    """以失败回滚事务安装完整宿主材料并立即反向核验。

    参数:
        policy（EdgeRuntimePolicy）表示 unit 身份和安装布局。
        artifacts（Mapping[Path, InstallArtifact]）表示当前 release 的完整安装目标。

    副作用:
        只在所有目标均为空时创建入口、策略、指针和 unit，再执行 daemon-reload 和验证。

    异常:
        EdgeSecurityError: 普通文件发布、daemon reload 或核验失败时抛出；恢复成功时原样传播，恢复
            失败时作为稳定外层错误并以 ``ExceptionGroup`` 保存全部普通异常。
        BaseExceptionGroup: 原始失败或恢复失败含控制流且无法完整恢复时，同时保留全部叶子。
    """

    operator_target = policy.systemd.operator_executable
    if operator_target not in artifacts:
        raise EdgeSecurityError("边缘安装事务缺少人工运维入口制品")
    snapshots = {path: _snapshot_target_state(path) for path in artifacts}
    if any(item.artifact is not None for item in snapshots.values()):
        if not all(
            _target_state_matches(snapshots[path], _TargetState(artifact, snapshots[path].identity))
            for path, artifact in artifacts.items()
        ):
            raise EdgeSecurityError("首装目标已占用或不完整，拒绝覆盖")
        verify_installation(policy, artifacts)
        return
    for path in artifacts:
        _ensure_install_parent(path)
    changed: dict[Path, tuple[_TargetState, _TargetState]] = {}
    reconciliation_failure: BaseException | None = None
    try:
        for path, artifact in artifacts.items():
            effect = _AtomicInstallEffect()
            try:
                _atomic_install(path, artifact, effect=effect)
                candidate_identity = effect.candidate_identity
                if candidate_identity is None:
                    raise EdgeSecurityError("边缘安装成功后缺少候选身份")
                after = _TargetState(artifact, candidate_identity)
                if _reconcile_artifact_effect(path, before=snapshots[path], after=after) is not True:
                    raise EdgeSecurityError("边缘安装成功后候选身份未落到正式目标")
                changed[path] = (snapshots[path], after)
            except BaseException:
                candidate_identity = effect.candidate_identity
                if path not in changed and candidate_identity is not None:
                    after = _TargetState(artifact, candidate_identity)
                    try:
                        committed = _reconcile_artifact_effect(
                            path, before=snapshots[path], after=after
                        )
                    except BaseException as reconciliation_error:
                        reconciliation_failure = reconciliation_error
                    else:
                        if committed is True:
                            # 独占创建已生效但耐久化或记账被打断时，当前项也必须进入同一逆序恢复闭集。
                            changed[path] = (snapshots[path], after)
                        elif committed is None:
                            reconciliation_failure = EdgeSecurityError(
                                "边缘安装目标 mutation effect 无法安全调和"
                            )
                raise
        _run_system_command(
            "systemctl",
            ("daemon-reload",),
            control_path=policy.systemd.control_path,
            check=True,
        )
        verify_installation(policy, artifacts)
    except BaseException as exc:
        rollback_failures = [] if reconciliation_failure is None else [reconciliation_failure]
        for path, (previous, installed) in reversed(changed.items()):
            try:
                reconciled = _reconcile_artifact_effect(path, before=previous, after=installed)
                if reconciled is False:
                    continue
                if reconciled is not True:
                    raise EdgeSecurityError("回滚目标不再属于当前边缘安装事务")
                path.unlink()
                _fsync_directory(path.parent)
            except BaseException as rollback_error:
                rollback_failures.append(rollback_error)
        try:
            _run_system_command(
                "systemctl",
                ("daemon-reload",),
                control_path=policy.systemd.control_path,
                check=True,
            )
        except BaseException as rollback_error:
            rollback_failures.append(rollback_error)
        if rollback_failures:
            _raise_artifact_recovery_failure(
                "边缘宿主安装失败且回滚不完整",
                exc,
                rollback_failures,
            )
        raise


def install_edge_runtime(
    policy: EdgeRuntimePolicy,
    artifacts: Mapping[Path, InstallArtifact],
) -> None:
    """在边缘 unit 非活动时安装完整宿主材料。

    参数:
        policy（EdgeRuntimePolicy）表示 unit 身份和安装布局。
        artifacts（Mapping[Path, InstallArtifact]）表示当前 release 的完整安装目标。

    副作用:
        通过事务入口安装并核验运行材料；不启用或启动任何 unit。

    异常:
        EdgeSecurityError: 调用者非 Linux root、unit 活跃或安装事务失败时抛出。
    """

    effective_user_id = getattr(os, "geteuid", None)
    if os.name != "posix" or effective_user_id is None or effective_user_id() != 0:
        raise EdgeSecurityError("边缘宿主安装必须由 Linux root 执行")
    _require_units_inactive(policy)
    _require_systemd_unit_directory(policy)
    _install_artifact_transaction(policy, artifacts)


def _remove_exact_artifact_transaction(
    policy: EdgeRuntimePolicy,
    artifacts: Mapping[Path, InstallArtifact],
) -> None:
    """在同一宿主协调锁内回收精确安装闭集，失败时仅恢复该闭集。"""

    with host_mutation_lock():
        _remove_exact_artifact_transaction_locked(policy, artifacts)


def _remove_exact_artifact_transaction_locked(
    policy: EdgeRuntimePolicy,
    artifacts: Mapping[Path, InstallArtifact],
) -> None:
    """仅删除与当前材料逐字节一致的受管首装文件，失败时恢复已删除前缀。

    参数:
        policy（EdgeRuntimePolicy）表示 unit 和宿主安装目标真源。
        artifacts（Mapping[Path, InstallArtifact]）表示本 plan 安装时生成的完整文件闭集。

    安全:
        删除前先整体核对全部内容、权限、owner 和 systemd 语义；任一目标漂移时零删除。删除过程
        中断则用已冻结材料恢复已删除前缀。此入口不接收任意路径，也不处理数据库、容器或目录。

    异常:
        EdgeSecurityError: 普通删除失败后又无法调和或恢复时，以稳定错误包装全部异常。
        BaseExceptionGroup: 原始失败或恢复失败含控制流且无法完整恢复时，同时保留全部叶子。
    """

    snapshots = {path: _snapshot_target_state(path) for path in artifacts}
    _require_units_inactive(policy)
    if all(snapshot.artifact is None for snapshot in snapshots.values()):
        return
    if any(snapshot.artifact is None for snapshot in snapshots.values()):
        raise EdgeSecurityError("首装受管材料只剩部分目标，拒绝扩大删除范围")
    verify_installation(policy, artifacts)
    if any(
        not _target_state_matches(
            snapshots[path],
            _TargetState(artifact, snapshots[path].identity),
        )
        for path, artifact in artifacts.items()
    ):
        raise EdgeSecurityError("首装受管材料在删除前发生漂移")
    removed: dict[Path, _TargetState] = {}
    reconciliation_failure: BaseException | None = None
    missing = _TargetState(None, None)
    try:
        for path in artifacts:
            before = snapshots[path]
            if not _target_state_matches(_snapshot_target_state(path), before):
                raise EdgeSecurityError("首装受管材料在删除事务期间发生漂移")
            try:
                path.unlink()
                _fsync_directory(path.parent)
                removed[path] = before
            except BaseException:
                if path not in removed:
                    try:
                        effect = _reconcile_artifact_effect(
                            path, before=before, after=missing
                        )
                    except BaseException as reconciliation_error:
                        reconciliation_failure = reconciliation_error
                    else:
                        if effect is True:
                            # unlink 已生效但耐久化或记账被打断时，仍须恢复当前被冻结材料。
                            removed[path] = before
                        elif effect is None:
                            reconciliation_failure = EdgeSecurityError(
                                "边缘删除目标 mutation effect 无法安全调和"
                            )
                raise
        _run_system_command(
            "systemctl",
            ("daemon-reload",),
            control_path=policy.systemd.control_path,
            check=True,
        )
        if any(path.is_symlink() or path.exists() for path in artifacts):
            raise EdgeSecurityError("首装受管材料删除后仍有残留")
    except BaseException as exc:
        restore_failures = (
            [] if reconciliation_failure is None else [reconciliation_failure]
        )
        for path, snapshot in reversed(removed.items()):
            try:
                if snapshot.artifact is None:
                    raise EdgeSecurityError("删除事务缺少原材料快照")
                if _snapshot_target_state(path).artifact is not None:
                    raise EdgeSecurityError("删除恢复目标已被其他文件占用")
                _ensure_install_parent(path)
                _atomic_install(path, snapshot.artifact)
            except BaseException as restore_error:
                restore_failures.append(restore_error)
        try:
            _run_system_command(
                "systemctl",
                ("daemon-reload",),
                control_path=policy.systemd.control_path,
                check=True,
            )
        except BaseException as restore_error:
            restore_failures.append(restore_error)
        if restore_failures:
            _raise_artifact_recovery_failure(
                "首装受管材料删除失败且恢复不完整",
                exc,
                restore_failures,
            )
        raise


def remove_exact_edge_runtime(
    policy: EdgeRuntimePolicy,
    artifacts: Mapping[Path, InstallArtifact],
) -> None:
    """以当前 release 材料为所有权证明，精确移除尚未激活的首装 edge 文件。

    参数:
        policy（EdgeRuntimePolicy）表示限定 systemd 控制路径与受管目标的边缘策略。
        artifacts（Mapping[Path, InstallArtifact]）表示由当前 plan 精确创建且允许逆操作的文件闭集。
    """

    effective_user_id = getattr(os, "geteuid", None)
    if os.name != "posix" or effective_user_id is None or effective_user_id() != 0:
        raise EdgeSecurityError("边缘宿主精确移除必须由 Linux root 执行")
    _remove_exact_artifact_transaction(policy, artifacts)


def main(argv: Sequence[str] | None = None) -> int:
    """执行边缘宿主材料预验证、安装或一致性核验。

    参数:
        argv（Sequence[str] | None）表示测试可注入的命令行；为空时读取进程参数。

    返回:
        int: 全部完成返回 ``0``；策略、文件或 systemd 边界失败返回 ``2``。

    输出:
        只输出稳定状态，不回显 release、安装路径、网络值或文件内容。
    """

    parser = OperationsArgumentParser(description="安装或核验 lyraflock 边缘宿主运行材料")
    parser.add_argument("--policy", type=Path, required=True)
    parser.add_argument("--release-root", type=Path, required=True)
    parser.add_argument("--operator-executable", type=Path, required=True)
    parser.add_argument(
        "command",
        type=EdgeInstallCommand,
        choices=tuple(EdgeInstallCommand),
    )
    arguments = parser.parse_args(argv)
    try:
        release_root = _validated_source_root(
            arguments.release_root,
            label="材料 release 根",
        )
        python_executable = require_host_python_executable(release_root)
        policy_source = arguments.policy
        if not policy_source.is_absolute():
            raise EdgeSecurityError("边缘策略真源必须使用绝对路径")
        policy = load_edge_runtime_policy(policy_source)
        policy = _bind_managed_operator_executable(
            policy,
            arguments.operator_executable,
        )
        artifacts = build_install_artifacts(
            policy,
            policy_source=policy_source,
            release_root=release_root,
            python_executable=python_executable,
        )
        _validate_operator_contract(
            policy,
            release_root=release_root,
            python_executable=python_executable,
        )
        if arguments.command is EdgeInstallCommand.VALIDATE_MATERIALS:
            pass
        elif arguments.command is EdgeInstallCommand.INSTALL:
            install_edge_runtime(policy, artifacts)
        elif arguments.command is EdgeInstallCommand.CHECK:
            verify_installation(policy, artifacts)
        elif arguments.command is EdgeInstallCommand.REMOVE_EXACT:
            remove_exact_edge_runtime(policy, artifacts)
        else:
            raise EdgeSecurityError("边缘宿主安装命令未绑定处理语义")
    except (EdgeSecurityError, DeploymentControlError, OSError, ValueError) as exc:
        if isinstance(exc, EdgeSecurityError | DeploymentControlError):
            reason = str(exc)
        elif isinstance(exc, OSError):
            reason = "宿主文件操作失败"
        else:
            reason = "安装输入校验失败"
        print(f"[失败] 边缘宿主安装边界: {reason}", file=sys.stderr)
        return 2
    print(f"[通过] 边缘宿主安装命令: {arguments.command.value}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
