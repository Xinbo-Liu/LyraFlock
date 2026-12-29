"""实例命令入口的固定绑定、归属证明与占用查询；不执行或接管未知入口。"""

from __future__ import annotations

import json
import os
import shlex
import stat
import sys
from collections.abc import Mapping
from pathlib import Path, PurePosixPath
from typing import Any, Final

from agent_contracts.deployment.configuration import parse_deployment_command_name
from agent_contracts.deployment.instance import DeploymentInstanceIdentity
from agent_contracts.deployment.layout import DeploymentLayout, DeploymentReleaseLayout
from agent_contracts.deployment.package import DEPLOYMENT_PACKAGE_DESCRIPTION, decode_deployment_package
from agent_contracts.deployment.python_runtime import isolated_python_environment
from deploy.bounded_subprocess import RegisteredPythonExecutable, run_bounded_process
from deploy.control_plane.contracts import (
    DEPLOYMENT_CONFIRMATION_ENVIRONMENT,
    ENTRY_SCHEMA,
    DeploymentControlError,
    plan_package_input,
)
from deploy.json_contract import canonical_json_bytes
from scripts.common.stable_file_input import StableFileReader, consume_stable_regular_file
from scripts.operations.edge_security.runtime import (
    EdgeSecurityError,
    resolve_release_pointer,
)

_MARKER: Final[bytes] = b"# LYRAFLOCK_INSTANCE_ENTRY="
_ENTRY_SCHEMA: Final[str] = "lyraflockDeploymentInstanceEntry/v1"
_MAX_ENTRY_BYTES: Final[int] = 16 * 1024
_RENDER_TIMEOUT_SECONDS: Final[float] = 10.0


def host_entry_path(command_name: str) -> Path:
    """返回显式命令名对应的唯一宿主入口。"""

    return Path("/usr/local/bin") / parse_deployment_command_name(command_name)


def render_instance_launcher(
    *,
    deployment_root: Path,
    release_root: Path,
    operator_source: Path,
    python_executable: PurePosixPath,
    command_name: str,
) -> bytes:
    """为实例内和宿主入口生成完全相同的根、release 与 Python 绑定字节。"""

    identity = DeploymentInstanceIdentity(deployment_root)
    layout = DeploymentLayout(identity.root)
    command_name = parse_deployment_command_name(command_name)
    if release_root != layout.release_layout(release_root.name).root or not operator_source.is_relative_to(
        release_root
    ):
        raise ValueError("入口 release 或源码不属于指定实例")
    executable = python_executable.as_posix()
    metadata = {
        "schema": _ENTRY_SCHEMA,
        "instance_id": identity.instance_id,
        "deployment_root": identity.root.as_posix(),
        "release_root": release_root.as_posix(),
        "python_executable": executable,
        "command_name": command_name,
    }
    environment = isolated_python_environment(import_root=release_root, include_utf8_locale=True)
    body = (
        "import os\nimport sys\n\n"
        f"_PYTHON = {executable!r}\n_SOURCE = {operator_source.as_posix()!r}\n"
        f"_ROOT = {identity.root.as_posix()!r}\n_ENVIRONMENT = {environment!r}\n"
        f"if {DEPLOYMENT_CONFIRMATION_ENVIRONMENT!r} in os.environ:\n"
        f"    _ENVIRONMENT[{DEPLOYMENT_CONFIRMATION_ENVIRONMENT!r}] = "
        f"os.environ[{DEPLOYMENT_CONFIRMATION_ENVIRONMENT!r}]\n"
        "for value in sys.argv[1:]:\n"
        "    if value == '--':\n"
        "        break\n"
        "    if value.split('=', 1)[0] in {'--bound-deployment-root', '--deployment-root'}:\n"
        "        try:\n"
        "            os.write(2, '参数错误：已安装入口固定绑定自身部署根，不能重新指定目标\\n'.encode('utf-8'))\n"
        "        except BrokenPipeError:\n"
        "            pass\n"
        "        raise SystemExit(2)\n"
        "os.execve(_PYTHON,\n"
        "          (_PYTHON, '-B', _SOURCE, '--operator', '--bound-deployment-root', _ROOT, *sys.argv[1:]),\n"
        "          _ENVIRONMENT)\n"
    )
    command = f"exec {shlex.quote(executable)} -IBS -c {shlex.quote(body)} \"$@\"\n"
    return b"#!/bin/sh\n" + _MARKER + canonical_json_bytes(metadata) + b"\n" + command.encode("utf-8")


def registered_management_python(release_root: Path, *, package_preflight: bool = False) -> Path:
    """核对本次安装的唯一管理解释器，只有首次包预检允许尚未生成宿主证据。"""

    from deploy.control_plane.diagnostics import (
        control_error,
    )
    from deploy.control_plane.local_io import (
        sha256_bytes,
    )
    from deploy.control_plane.state_store import DeploymentIndexSnapshot, load_registered_audit_run
    from deploy.host_file_security import validate_root_exclusive_directory_chain
    from scripts.common.deployment_package import description_bytes

    layout = DeploymentLayout.from_release_root(release_root)
    snapshot = DeploymentIndexSnapshot.read(layout)

    layout.release_id_from_root(release_root)
    matches = [key for key, row in snapshot.deployments.items() if row["release_id"] == release_root.name]
    if len(matches) != 1:
        raise ValueError("解释器目标没有唯一登记")
    plan, _, run = load_registered_audit_run(layout.plan_file(matches[0]), index_snapshot=snapshot)
    package_input = plan_package_input(plan)
    phases = run.get("phase_evidence")
    preflight = phases.get("host_preflight_passed") if isinstance(phases, Mapping) else None
    expected_digest = preflight.get("python_executable_digest") if isinstance(preflight, Mapping) else None
    if package_input is None:
        path = Path(sys.executable).resolve(strict=True)
    else:
        package = decode_deployment_package(description_bytes(release_root / DEPLOYMENT_PACKAGE_DESCRIPTION))
        if package.description_digest != package_input["description_sha256"]:
            raise ValueError("包解释器描述与登记身份不一致")
        path = release_root / package.management.python
    initial_probe = package_preflight and package_input is not None and preflight is None
    try:
        if not initial_probe and expected_digest != sha256_bytes(path.as_posix().encode("utf-8")):
            raise ValueError("管理解释器不符合本次安装的宿主证据")
        metadata = path.lstat()
        if (not path.is_absolute() or path.resolve(strict=True) != path or not stat.S_ISREG(metadata.st_mode)
                or (package_input is not None and metadata.st_nlink != 1)
                or metadata.st_uid != 0 or metadata.st_mode & 0o022 or not os.access(path, os.X_OK)):
            raise ValueError("解释器文件不受稳定控制")
        validate_root_exclusive_directory_chain(path.parent, set())
    except (OSError, ValueError) as exc:
        raise control_error(
            "REGISTERED_PYTHON_UNAVAILABLE", "management Python", "登记解释器路径、目录或所有权不可验证",
            "核对本次安装的管理解释器与预检证据",
        ) from exc
    snapshot.require_unchanged()
    return path


def render_registered_instance_launcher(*, release_root: Path, python_executable: PurePosixPath) -> bytes:
    """用材料 release 自身的冻结生成器重建双入口，验证已安装内容的字节身份。

    登记计划、原宿主 Python 证据和完整材料闭集必须一致。生成器在材料自身登记 Python 的隔离子进程内
    执行，限制时长与输出，且执行前后复核管理材料；镜像只核角色与文件元数据，不读取归档正文。
    不加载或执行宿主占用入口。
    """

    from deploy.control_plane.instance import load_release_instance_binding
    from deploy.control_plane.local_io import sha256_bytes
    from deploy.control_plane.state_store import (
        DeploymentIndexSnapshot,
        load_registered_audit_run,
        verify_registered_release,
    )

    layout = DeploymentLayout.from_release_root(release_root)
    snapshot = DeploymentIndexSnapshot.read(layout)
    matches = [plan_id for plan_id, row in snapshot.deployments.items() if row["release_id"] == release_root.name]
    if len(matches) != 1:
        raise ValueError("入口 release 没有唯一登记")
    plan, _, run = load_registered_audit_run(layout.plan_file(matches[0]), index_snapshot=snapshot)
    phases = run.get("phase_evidence")
    preflight = phases.get("host_preflight_passed") if isinstance(phases, Mapping) else None
    if not isinstance(preflight, Mapping) or preflight.get("python_executable_digest") != sha256_bytes(
        python_executable.as_posix().encode()
    ):
        raise ValueError("入口 Python 未匹配原安装宿主证据")
    verify_registered_release(plan, release_root, include_image_payload=False)
    binding = load_release_instance_binding(release_root)
    if binding is None or "instance" not in plan:
        raise ValueError("入口 release 缺少登记实例绑定")
    arguments = {
        "deployment_root": binding["deployment_root"],
        "release_root": release_root.as_posix(),
        "operator_source": (release_root / binding["runtime_policy"]["systemd"]["operator_source"]).as_posix(),
        "python_executable": python_executable.as_posix(),
        "command_name": binding["command_name"],
    }
    program = (
        "import json, runpy, sys\n"
        "from pathlib import Path, PurePosixPath\n"
        "arguments = json.loads(sys.argv[1])\n"
        "root = Path(arguments['release_root'])\n"
        "sys.path[:0] = [str(root / 'src'), str(root)]\n"
        "from agent_contracts.deployment.python_runtime import require_current_python_runtime\n"
        "require_current_python_runtime(root)\n"
        "renderer = runpy.run_path(str(root / 'deploy/instance_entry.py'))['render_instance_launcher']\n"
        "for name in ('deployment_root', 'release_root', 'operator_source'):\n"
        "    arguments[name] = Path(arguments[name])\n"
        "arguments['python_executable'] = PurePosixPath(arguments['python_executable'])\n"
        "sys.stdout.buffer.write(renderer(**arguments))\n"
    )
    result = run_bounded_process(
        RegisteredPythonExecutable(python_executable.as_posix()),
        ("-IBS", "-c", program, json.dumps(arguments)),
        cwd=release_root,
        env=isolated_python_environment(),
        timeout_seconds=_RENDER_TIMEOUT_SECONDS,
        maximum_stdout_bytes=_MAX_ENTRY_BYTES,
        maximum_stderr_bytes=_MAX_ENTRY_BYTES,
    )
    if (
        result.returncode != 0
        or result.stderr
        or result.timed_out
        or result.stdout_truncated
        or result.stderr_truncated
        or not result.capture_complete
    ):
        raise ValueError("冻结入口生成器未在有界隔离执行中返回完整字节")
    metadata = entry_metadata(result.stdout)
    if any(metadata[name] != value for name, value in arguments.items() if name != "operator_source"):
        raise ValueError("冻结入口生成器输出未绑定原 release 的实例、命令与 Python")
    verify_registered_release(plan, release_root, include_image_payload=False)
    snapshot.require_unchanged()
    return result.stdout


def entry_metadata(content: bytes) -> Mapping[str, str]:
    """只解析固定身份注释，未知文件、越界路径和任意字段均不形成归属证明。"""

    lines = content.splitlines()
    if len(lines) < 2 or not lines[0].startswith(b"#!/") or not lines[1].startswith(_MARKER):
        raise ValueError("命令入口缺少实例身份")
    value = json.loads(lines[1][len(_MARKER) :])
    fields = {"schema", "instance_id", "deployment_root", "release_root", "python_executable", "command_name"}
    if not isinstance(value, dict) or set(value) != fields or not all(isinstance(item, str) for item in value.values()):
        raise ValueError("命令入口身份结构非法")
    identity = DeploymentInstanceIdentity(Path(value["deployment_root"]))
    root = Path(value["release_root"])
    if (
        value["schema"] != _ENTRY_SCHEMA
        or value["instance_id"] != identity.instance_id
        or value["deployment_root"] != identity.root.as_posix()
        or root != DeploymentLayout(identity.root).release_layout(root.name).root
        or not PurePosixPath(value["python_executable"]).is_absolute()
    ):
        raise ValueError("命令入口身份未与部署根闭合")
    parse_deployment_command_name(value["command_name"])
    return value


def _read_entry(path: Path) -> bytes:
    """在同次稳定消费中核验入口正文与精确权限，拒绝链接、特殊权限和读取期间替换。"""

    def read_entry(reader: StableFileReader) -> bytes:
        metadata = reader.metadata
        if os.name == "posix" and (
            metadata.st_uid != 0 or metadata.st_gid != 0 or stat.S_IMODE(metadata.st_mode) != 0o755
        ):
            raise ValueError("入口不是原安装的 root:root 0755 文件")
        return reader.read_all()

    return consume_stable_regular_file(path, max_bytes=_MAX_ENTRY_BYTES, allow_empty=True, consumer=read_entry)


def verify_entry_owner(path: Path) -> Mapping[str, str]:
    """以原安装证据和完整冻结字节证明单个入口归属，同时校验当前指针。"""

    from deploy.control_plane.state_store import DeploymentIndexSnapshot

    content = _read_entry(path)
    metadata = entry_metadata(content)
    layout = DeploymentLayout(Path(metadata["deployment_root"]))
    release = DeploymentReleaseLayout(Path(metadata["release_root"]))
    if path not in {host_entry_path(metadata["command_name"]), layout.operator_entry(metadata["command_name"])}:
        raise ValueError("入口路径与登记名称不一致")
    if release.root != layout.release_layout(release.root.name).root:
        raise ValueError("入口未绑定本实例的发布目录")
    active = (
        resolve_release_pointer(layout.active_release_pointer)
        if os.path.lexists(layout.active_release_pointer)
        else None
    )
    if active != release.root:
        raise ValueError("活动指针与当前入口的安装身份不一致")
    snapshot = DeploymentIndexSnapshot.read(layout)
    if sum(row["release_id"] == active.name for row in snapshot.deployments.values()) != 1:
        raise ValueError("活动 release 没有唯一登记")
    expected = render_registered_instance_launcher(
        release_root=release.root,
        python_executable=PurePosixPath(metadata["python_executable"]),
    )
    if expected != content:
        raise ValueError("入口正文不是原实例安装材料")
    if _read_entry(path) != content:
        raise ValueError("实例入口在查询期间发生漂移")
    snapshot.require_unchanged()
    current = (
        resolve_release_pointer(layout.active_release_pointer)
        if os.path.lexists(layout.active_release_pointer)
        else None
    )
    if current != active:
        raise ValueError("实例活动指针在查询期间发生漂移")
    return {**metadata, "active_release_id": active.name}


def inspect_entry(identity: DeploymentInstanceIdentity, command_name: str) -> dict[str, Any]:
    """返回非敏感登记身份与占用状态；宿主路径由调用方单独展示。"""

    path = host_entry_path(command_name)
    document: dict[str, Any] = {
        "schema": ENTRY_SCHEMA,
        "command_name": command_name,
        "instance_id": identity.instance_id,
        "ownership": "free",
        "owner_instance_id": None,
        "active_release_id": None,
        "entry_release_id": None,
    }
    if not os.path.lexists(path):
        return document
    try:
        owner = verify_entry_owner(path)
    except (OSError, ValueError, KeyError, TypeError, EdgeSecurityError, DeploymentControlError):
        document["ownership"] = "unknown"
        return document
    document.update(
        {
            "ownership": "owned"
            if owner["instance_id"] == identity.instance_id and owner["deployment_root"] == identity.root.as_posix()
            else "other_instance",
            "owner_instance_id": owner["instance_id"],
            "active_release_id": owner["active_release_id"] or None,
            "entry_release_id": Path(owner["release_root"]).name,
        }
    )
    return document


def require_entry_available(identity: DeploymentInstanceIdentity, command_name: str) -> None:
    """只允许空闲名称或可证明属于同一实例的入口，绝不自动覆盖或追加名称。"""

    from deploy.control_plane.contracts import DeploymentControlError, Diagnostic

    if inspect_entry(identity, command_name)["ownership"] not in {"free", "owned"}:
        raise DeploymentControlError(
            Diagnostic(
                "DEPLOYMENT_COMMAND_OCCUPIED",
                "DEPLOY_COMMAND_NAME",
                "命令名称被其他实例或归属不明的程序占用",
                "保留原入口，为新实例显式配置独立 --command-name",
            )
        )
