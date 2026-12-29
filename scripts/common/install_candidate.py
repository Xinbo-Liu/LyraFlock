"""标准库候选安装协调：核验候选、离线安装，再由新解释器加载业务安装器。"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import tomllib
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

from scripts.common.candidate_wheel import (
    CandidateWheel,
    CandidateWheelError,
    decode_candidate_object,
    read_candidate_object,
    read_candidate_wheel,
    read_stable_bytes,
    verify_installed_candidate,
)
from scripts.common.install_arguments import parse_install_arguments
from scripts.common.install_source_identity import (
    git_hidden_entries_match_commit,
    verify_git_source_metadata,
    wheel_source_git_exclusions,
)
from scripts.common.source_archive import is_source_archive, verify_source_archive
from scripts.common.systemd_properties import systemd_property_value

_CGROUP_ROOT = Path("/sys/fs/cgroup")
_PYTHON_RUNTIME_UMASK = 0o022


@dataclass(frozen=True)
class _InstallationInput:
    """绑定本次参数、配置、候选和资源；实例锁及安装各阶段消费同一份输入。"""

    options: argparse.Namespace
    configuration: dict[str, Any]
    wheel: CandidateWheel
    resources: dict[str, Any]
    knowledge_configuration: dict[str, Any] | None = None


def _configuration_digest(configuration: dict[str, Any]) -> str:
    """为严格解码的安装配置生成内容身份，供新解释器核验同一输入。"""
    payload = json.dumps(configuration, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return "sha256:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _run_installation_command(
    arguments: list[str],
    *,
    check: bool = True,
    capture_output: bool = False,
    timeout: int | None = None,
    env: dict[str, str] | None = None,
    stdin: int | None = None,
    input: bytes | None = None,
    umask: int = -1,
) -> subprocess.CompletedProcess[bytes]:
    """执行受信候选的宿主命令并保留原始字节；调用方按所消费协议解码。"""
    return subprocess.run(
        arguments,
        check=check,
        capture_output=capture_output,
        timeout=timeout,
        env=env,
        stdin=stdin,
        input=input,
        umask=umask,
    )


def selected_candidate(
    role: str,
    configuration: Path,
    task_assets: Path | None,
    *,
    repository_root: Path | None = None,
    candidate_build_context: Path | None = None,
    configuration_document: dict[str, Any] | None = None,
    task_assets_document: dict[str, Any] | None = None,
) -> CandidateWheel:
    """从受管输入选择候选，核验执行文件及父链；静态预检可指定候选构建上下文。"""
    config = read_candidate_object(configuration) if configuration_document is None else configuration_document
    if repository_root is not None:
        _require_root_input(configuration)
        if config.get("repository_root" if role == "workbench" else "source_root") != str(repository_root):
            raise CandidateWheelError("candidate_installation_source_root_mismatch")
    basic = role == "workbench" and config.get("knowledge_instance_resources", False) is None
    if basic and (config.get("knowledge_root") is not None or config.get("knowledge_run_ref") is not None
                  or config.get("evaluation_required") or task_assets is not None):
        raise CandidateWheelError("candidate_combined_configuration_mismatch")
    if role == "workbench" and not basic:
        knowledge_root, run_ref = config.get("knowledge_root"), config.get("knowledge_run_ref")
        if not isinstance(knowledge_root, str) or not isinstance(run_ref, str):
            raise CandidateWheelError("candidate_installation_invalid")
    context: object = None
    if not basic:
        if task_assets is None:
            raise CandidateWheelError("candidate_task_assets_required")
        if repository_root is not None:
            _require_root_input(task_assets)
        assets = read_candidate_object(task_assets) if task_assets_document is None else task_assets_document
        context = assets.get("project_build_context")
    elif candidate_build_context is None:
        raise CandidateWheelError("candidate_build_context_required")
    if candidate_build_context is not None:
        if role != "workbench":
            raise CandidateWheelError("candidate_build_context_role_invalid")
        _require_root_input(candidate_build_context)
        selected_context = candidate_build_context
    elif isinstance(context, str):
        selected_context = Path(context)
    else:
        raise CandidateWheelError("candidate_task_assets_invalid")
    manifest_value = config.get("project_build_manifest") if role == "knowledge" else None
    manifest_path = Path(manifest_value) if isinstance(manifest_value, str) else None
    wheel = read_candidate_wheel(selected_context, manifest_path=manifest_path)
    _require_root_input(wheel.path)
    _require_root_input(wheel.manifest_path)
    if role == "knowledge" and config.get("source_commit") != wheel.source_commit:
        raise CandidateWheelError("candidate_installation_commit_mismatch")
    return wheel


_LAYOUT_PROJECTION = """
import json, sys, types
from pathlib import PurePosixPath
module = types.ModuleType('_lyraflock_candidate_runtime_layout')
sys.modules[module.__name__] = module
exec(compile(bytes.fromhex(sys.stdin.read()), '<verified-candidate-runtime-layout>', 'exec'), module.__dict__)
def project(value):
    if isinstance(value, PurePosixPath):
        return str(value)
    if type(value) in (str, int, float, bool, type(None)):
        return value
    if isinstance(value, tuple):
        return [project(item) for item in value]
    raise TypeError()
values = {}
for name in module.__annotations__:
    if name.isupper():
        try:
            values[name] = project(getattr(module, name))
        except TypeError:
            pass
print(json.dumps(values, allow_nan=False))
"""


@lru_cache(maxsize=1)
def _candidate_layout(source: bytes) -> dict[str, object]:
    """一次隔离解释已核 wheel 的标准库目录合同；按冻结字节复用，不重新解释 Python 表达式。"""
    result = _run_installation_command(
        [sys.executable, "-IBS", "-c", _LAYOUT_PROJECTION],
        input=source.hex().encode("ascii"),
        capture_output=True,
        timeout=15,
    )
    return decode_candidate_object(result.stdout)


def _layout_value(wheel: CandidateWheel, name: str) -> object:
    """消费选定候选的路径及值，不依赖检出、已安装包或父进程模块缓存。"""
    values = _candidate_layout(wheel.read_member("agent_contracts/deployment/runtime_layout.py"))
    if name not in values:
        raise CandidateWheelError("candidate_bootstrap_layout_invalid")

    def restore(value: object) -> object:
        """JSON 传输的序列恢复为目录合同的不可变 tuple。"""
        return tuple(restore(item) for item in value) if isinstance(value, list) else value

    return restore(values[name])


def _instance_resources(wheel: CandidateWheel, configuration: dict[str, Any], *, role: str) -> dict[str, Any]:
    """用选定 wheel 的标准库合同读取实例声明；bootstrap 不导入宿主遗留核心。"""
    if role == "workbench" and configuration.get("knowledge_instance_resources", False) is None:
        application = _application_resources(configuration)
        return {"application": application, "instance_id": application["instance_id"]}
    record = configuration.get("knowledge_instance_resources" if role == "workbench" else "instance_resources")
    program = (
        "import json,sys; sys.path.insert(0,sys.argv[1]); "
        "from agent_contracts.deployment.knowledge_instance import KnowledgeInstanceResourcesV1; "
        "print(json.dumps(KnowledgeInstanceResourcesV1.from_object(json.loads(sys.argv[2])).to_json_object()))"
    )
    result = _run_installation_command(
        [sys.executable, "-IBS", "-c", program, str(wheel.path), json.dumps(record)],
        capture_output=True,
        timeout=15,
    )
    resources = decode_candidate_object(result.stdout)
    if role == "workbench":
        resources["application"] = _application_resources(configuration)
    return resources


def _application_resources(document: dict[str, Any]) -> dict[str, Any]:
    """标准库启动边界验证显式应用资源；正式安装随后按完整模型复核，不回退全局资源。"""
    value = document.get("application_instance_resources")
    fields = {
        "schema_version",
        "instance_id",
        "config_root",
        "runtime_root",
        "data_root",
        "postgres_data_root",
        "postgres_data_device",
        "postgres_data_inode",
        "governance_root",
        "backend_uid",
        "backend_gid",
        "gateway_uid",
        "gateway_gid",
        "listen_port",
        "https_listen_port",
        "database_admin_port",
    }
    if (not isinstance(value, dict) or set(value) != fields
            or type(value["schema_version"]) is not int or value["schema_version"] != 1):
        raise CandidateWheelError("candidate_application_resources_required")
    instance_id = value["instance_id"]
    if (
        not isinstance(instance_id, str)
        or not 8 <= len(instance_id) <= 63
        or re.fullmatch(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*", instance_id) is None
    ):
        raise CandidateWheelError("candidate_application_resources_invalid")
    roots = []
    for field in ("config_root", "runtime_root", "data_root", "postgres_data_root", "governance_root"):
        text = value[field]
        if not isinstance(text, str) or any(ord(character) < 32 or ord(character) == 127 for character in text):
            raise CandidateWheelError("candidate_application_resources_invalid")
        path = Path(text)
        if not path.is_absolute() or path.resolve() != path or instance_id not in path.parts:
            raise CandidateWheelError("candidate_application_resources_invalid")
        roots.append(path)
    if len(set(roots)) != 5 or any(a.is_relative_to(b) for a in roots for b in roots if a != b):
        raise CandidateWheelError("candidate_application_resources_invalid")
    for field, minimum in (("postgres_data_device", 0), ("postgres_data_inode", 1)):
        if type(value[field]) is not int or value[field] < minimum:
            raise CandidateWheelError("candidate_application_resources_invalid")
    for field in ("backend_uid", "backend_gid", "gateway_uid", "gateway_gid"):
        if type(value[field]) is not int or not 1000 <= value[field] <= 2147483647:
            raise CandidateWheelError("candidate_application_resources_invalid")
    if value["backend_uid"] == value["gateway_uid"] or value["backend_gid"] == value["gateway_gid"]:
        raise CandidateWheelError("candidate_application_resources_invalid")
    ports = [
        value[field]
        for field in ("listen_port", "https_listen_port", "database_admin_port")
    ]
    if any(type(port) is not int or not 1024 <= port <= 65535 for port in ports) or len(set(ports)) != len(ports):
        raise CandidateWheelError("candidate_application_resources_invalid")
    return dict(value)


def _application_services(resources: dict[str, Any]) -> tuple[tuple[str, str, str], ...]:
    """与应用实例合同同一命名规则；实例声明缺失时在执行宿主命令前失败。"""
    application = resources.get("application")
    if not isinstance(application, dict):
        raise CandidateWheelError("candidate_application_resources_required")
    identity = application["instance_id"]
    principal = hashlib.sha256(identity.encode("ascii")).hexdigest()[:16]
    return (
        ("backend", f"lyraflock-{identity}-workbench.service", f"lyraflock_{principal}_app"),
        ("gateway", f"lyraflock-{identity}-https.service", f"lyraflock_{principal}_tls"),
    )


def _require_root_input(path: Path) -> None:
    """安装执行面与其父链必须由 root 独占，不能在核验后由普通用户换绑。"""
    if not path.is_absolute() or path.resolve() != path:
        raise CandidateWheelError("candidate_install_input_invalid")
    for entry in (path, *path.parents):
        info = entry.lstat()
        if info.st_uid != 0 or stat.S_IMODE(info.st_mode) & 0o022 or entry.is_symlink():
            raise CandidateWheelError("candidate_install_input_not_root_owned")


def _prepare_runtime_workspace(root: Path) -> None:
    """准备显式指定的公共代码目录，并补齐缺失父目录。

    root 只能来自已核候选的实例资源合同；已有祖先只核归属，权限保持不变。
    严格调用方掩码不影响公共代码读取，临时安装环境仍由 TemporaryDirectory 保持私有。
    """
    missing: list[Path] = []
    parent = root.parent
    while not parent.exists() and not parent.is_symlink():
        missing.append(parent)
        parent = parent.parent
    _require_root_input(parent)
    for directory in (*reversed(missing), root):
        directory.mkdir(mode=0o755, exist_ok=True)
        _require_root_input(directory)
        if not directory.is_dir():
            raise CandidateWheelError("candidate_install_workspace_invalid")
        directory.chmod(0o755)


def _verify_candidate_source(repository_root: Path, wheel: CandidateWheel) -> None:
    """核对受信角色源码与选定制品身份；正式核心由 wheel 提供。"""
    configuration = repository_root / "pyproject.toml"
    _require_root_input(configuration)
    layout = tomllib.loads(read_stable_bytes(configuration).decode("utf-8"))
    declarations = layout["tool"]["lyraflock"]["repository-layout"]
    def fail_walk(error: OSError) -> None:
        """读取不完整的源码树不能用于安装。"""
        raise CandidateWheelError("candidate_install_input_unreadable") from error

    for declaration in declarations:
        if declaration["distribution"] == "wheel":
            continue
        source = repository_root / declaration["source_path"]
        _require_root_input(source)
        if not stat.S_ISDIR(source.lstat().st_mode):
            raise CandidateWheelError("candidate_install_input_invalid")
        for directory, children, files in os.walk(source, followlinks=False, onerror=fail_walk):
            for child in children:
                _require_root_input(Path(directory) / child)
            for filename in files:
                path = Path(directory) / filename
                _require_root_input(path)
                if not stat.S_ISREG(path.lstat().st_mode):
                    raise CandidateWheelError("candidate_install_input_invalid")
    environment = {
        "PATH": "/usr/sbin:/usr/bin:/sbin:/bin",
        "HOME": "/nonexistent",
        "LC_ALL": "C",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_TERMINAL_PROMPT": "0",
    }
    prefix = ["git", "-c", "core.fsmonitor=false", "-C", str(repository_root)]

    def read_git(arguments: tuple[str, ...]) -> str:
        """按 UTF-8 解码 Git 原始输出，保留路径中的 CR、TAB 与 NUL 分隔符。"""
        return _run_installation_command(
            [*prefix, *arguments], env=environment, check=True, capture_output=True, timeout=20,
        ).stdout.decode("utf-8")

    if is_source_archive(repository_root):
        try:
            verified = verify_source_archive(repository_root, require=_require_root_input)
        except (OSError, ValueError) as exc:
            raise CandidateWheelError("candidate_archive_invalid") from exc
        if verified.commit != wheel.source_commit:
            raise CandidateWheelError("candidate_role_source_identity_mismatch")
    else:
        try:
            verify_git_source_metadata(
                repository_root,
                require_trusted_path=_require_root_input,
                read_git=read_git,
                require_local_directory=True,
            )
        except (OSError, ValueError) as exc:
            raise CandidateWheelError("candidate_install_git_metadata_untrusted") from exc
        source_exclusions = wheel_source_git_exclusions(declarations)
        revision = read_git(("rev-parse", "HEAD")).strip()
        status = read_git(("status", "--porcelain=v1", "--untracked-files=all", "--", ".", *source_exclusions)).strip()
        if revision != wheel.source_commit or status or not git_hidden_entries_match_commit(
            repository_root, revision, read_git=read_git, exclusions=source_exclusions,
        ):
            raise CandidateWheelError("candidate_role_source_identity_mismatch")
    for relative, expected in (
        ("docs/knowledge_base/contract/candidate-lock.json", wheel.candidate_lock_digest),
        ("docs/knowledge_base/contract/SHA256SUMS.txt", wheel.version_manifest_digest),
    ):
        _require_root_input(repository_root / relative)
        if "sha256:" + hashlib.sha256(read_stable_bytes(repository_root / relative)).hexdigest() != expected:
            raise CandidateWheelError("candidate_contract_identity_mismatch")


def _application_only(resources: dict[str, Any]) -> bool:
    """只接受装配器显式生成的独立工作台资源形状。"""
    return resources.keys() == {"application", "instance_id"}


def _withdraw_activation(wheel: CandidateWheel, *, resources: dict[str, Any], include_workbench: bool = True) -> None:
    """逐单元撤销本实例激活；普通失败不阻止其余停用尝试，完成后报告首个失败。"""
    services = _application_services(resources) if include_workbench else ()
    systemctl = _layout_value(wheel, "HOST_SYSTEMCTL_EXECUTABLE_PATH")
    if not isinstance(services, tuple) or not isinstance(systemctl, str):
        raise CandidateWheelError("candidate_bootstrap_layout_invalid")
    units: list[str] = []
    if not _application_only(resources):
        target = resources["target_unit"]
        if not isinstance(target, str):
            raise CandidateWheelError("candidate_bootstrap_layout_invalid")
        units.append(target)
    if include_workbench:
        instance_id = resources["application"]["instance_id"]
        sampler = "lyraflock-" + instance_id + "-postgres-capacity"
        # 本次装配未能完成时，一并撤销为新实例创建的容量采样器。
        units.extend((sampler + ".timer", sampler + ".service"))
    for row in services:
        if not isinstance(row, tuple) or len(row) != 3 or not isinstance(row[1], str):
            raise CandidateWheelError("candidate_bootstrap_layout_invalid")
        units.append(row[1])
    failure: Exception | None = None
    for unit in units:
        try:
            observed = _run_installation_command(
                [systemctl, "show", unit, "--property=LoadState"],
                check=True,
                capture_output=True,
                timeout=15,
            ).stdout.decode("utf-8")
            load_state = systemd_property_value(observed, "LoadState")
            if load_state == "not-found":
                continue
            if load_state != "loaded":
                raise CandidateWheelError("candidate_activation_state_unavailable")
            _run_installation_command([systemctl, "disable", "--now", unit], check=True, timeout=60)
        except Exception as error:
            if failure is None:
                failure = error
    if failure is not None:
        raise failure


def _require_instance_owner(
    wheel: CandidateWheel,
    configuration: dict[str, Any],
    *,
    role: str,
    resources: dict[str, Any],
) -> None:
    """声明的安装目标、容器与服务名必须空闲，发现已安装实例时不执行停服或覆盖。"""
    if role == "workbench":
        application = resources["application"]
        config = Path(application["config_root"])
        runtime = Path(application["runtime_root"])
        for path in (config / "installation.json", config / "tls", runtime / "python", runtime / "libexec"):
            if os.path.lexists(path):
                raise CandidateWheelError("candidate_fresh_workbench_required")
    unit_root_value = _layout_value(wheel, "SYSTEMD_UNIT_ROOT_PATH")
    if not isinstance(unit_root_value, str):
        raise CandidateWheelError("candidate_bootstrap_layout_invalid")
    unit_root = Path(unit_root_value)
    if role == "workbench":
        sampler = "lyraflock-" + resources["application"]["instance_id"] + "-postgres-capacity"
        units = [unit for _role, unit, _account in _application_services(resources)]
        units.extend((sampler + ".service", sampler + ".timer"))
        if any(os.path.lexists(unit_root / unit) for unit in units):
            raise CandidateWheelError("candidate_fresh_workbench_required")
        if _application_only(resources):
            return
    root = configuration["knowledge_root" if role == "workbench" else "isolated_root"]
    run_ref = configuration["knowledge_run_ref" if role == "workbench" else "run_ref"]
    if (
        not isinstance(root, str)
        or not Path(root).is_absolute()
        or ".." in Path(root).parts
        or not isinstance(run_ref, str)
        or re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}", run_ref) is None
    ):
        raise CandidateWheelError("candidate_instance_owner_input_invalid")
    isolated = Path(root)
    if isolated.is_symlink() or isolated.resolve() != isolated or (
        isolated.exists() and (not isolated.is_dir() or any(isolated.iterdir()))
    ):
        raise CandidateWheelError("candidate_fresh_knowledge_required")
    knowledge_runtime = Path(resources["runtime_root"])
    if any(os.path.lexists(knowledge_runtime / item) for item in ("python", "libexec")):
        raise CandidateWheelError("candidate_fresh_knowledge_required")
    docker = _layout_value(wheel, "HOST_DOCKER_EXECUTABLE_PATH")
    if not isinstance(docker, str):
        raise CandidateWheelError("candidate_bootstrap_layout_invalid")
    if (os.path.lexists(unit_root / resources["target_unit"])
            or any(unit_root.glob(resources["managed_unit_prefix"] + "*"))
            or any(unit_root.glob(resources["persistent_unit_prefix"] + "*"))):
        raise CandidateWheelError("candidate_instance_owner_mismatch")
    for service in ("postgres", "qdrant", "tei"):
        name = resources["persistent_unit_prefix"] + service
        result = _run_installation_command(
            [docker, "container", "inspect", name],
            check=False,
            capture_output=True,
            timeout=15,
        )
        if result.returncode:
            message = result.stderr.decode("utf-8").strip()
            if message not in {
                f"Error: No such container: {name}",
                f"Error response from daemon: No such container: {name}",
            }:
                raise CandidateWheelError("candidate_instance_owner_unavailable")
        else:
            raise CandidateWheelError("candidate_instance_owner_mismatch")


def _require_services_stopped(
    wheel: CandidateWheel, *, resources: dict[str, Any], include_workbench: bool = True
) -> None:
    """改动专用环境前核验原入口、任务状态与全部剩余执行者。"""
    services = _application_services(resources) if include_workbench else ()
    systemctl = _layout_value(wheel, "HOST_SYSTEMCTL_EXECUTABLE_PATH")
    if not isinstance(services, tuple) or not isinstance(systemctl, str):
        raise CandidateWheelError("candidate_bootstrap_layout_invalid")
    for row in services:
        if not isinstance(row, tuple) or len(row) != 3 or not isinstance(row[1], str):
            raise CandidateWheelError("candidate_bootstrap_layout_invalid")
        _require_unit_processes_stopped(systemctl, row[1], "candidate_install_requires_stopped_services")
    patterns: list[str] = []
    if include_workbench:
        sampler = "lyraflock-" + resources["application"]["instance_id"] + "-postgres-capacity"
        patterns.extend((sampler + ".timer", sampler + ".service"))
        if _application_only(resources):
            _require_tasks_stopped(systemctl, patterns, runtime_unit=None)
            return
        patterns.append("lyraflock-" + resources["application"]["instance_id"] + "-evaluation-prepare@*.service")
    target = resources["target_unit"]
    persistent_prefix = resources["persistent_unit_prefix"]
    runtime_unit = resources["managed_unit_prefix"] + "runtime.service"
    patterns.extend(resources["managed_unit_prefix"] + suffix for suffix in ("*.service", "*.timer"))
    if not isinstance(target, str) or not isinstance(persistent_prefix, str) or not isinstance(runtime_unit, str):
        raise CandidateWheelError("candidate_bootstrap_layout_invalid")
    result = _run_installation_command(
        [systemctl, "show", target, "--all", "--property=ConsistsOf"],
        check=True,
        capture_output=True,
        timeout=15,
    )
    target_members = systemd_property_value(result.stdout.decode("utf-8"), "ConsistsOf")
    if target_members is None:
        raise CandidateWheelError("candidate_activation_state_unavailable")
    dependents = [
        unit
        for unit in shlex.split(target_members)
        if unit.endswith((".service", ".timer")) and not unit.startswith(persistent_prefix)
    ]
    _require_tasks_stopped(systemctl, patterns + dependents, runtime_unit=runtime_unit)


def _require_tasks_stopped(systemctl: str, patterns: list[str], *, runtime_unit: str | None) -> None:
    """计时器只报告启停状态，服务还须核验控制进程、主进程和 cgroup。"""
    result = _run_installation_command(
        [systemctl, "list-units", "--all", "--plain", "--no-legend", "--no-pager", *patterns],
        check=True,
        capture_output=True,
        timeout=15,
    )
    for line in result.stdout.decode("utf-8").splitlines():
        fields = line.split()
        if len(fields) < 4:
            raise CandidateWheelError("candidate_install_requires_stopped_tasks")
        # 该 oneshot 只准备运行目录；完成后 active/exited 不代表仍有业务任务执行。
        if fields[0] == runtime_unit and fields[2:4] == ["active", "exited"]:
            _require_unit_processes_stopped(
                systemctl,
                fields[0],
                "candidate_install_requires_stopped_tasks",
                allow_completed_preparation=True,
            )
            continue
        if fields[2] not in {"inactive", "failed"}:
            raise CandidateWheelError("candidate_install_requires_stopped_tasks")
        if fields[0].endswith(".service"):
            _require_unit_processes_stopped(systemctl, fields[0], "candidate_install_requires_stopped_tasks")


def _require_unit_processes_stopped(
    systemctl: str,
    unit: str,
    failure_code: str,
    *,
    allow_completed_preparation: bool = False,
) -> None:
    """消费该单元实际 cgroup；failed 状态不能替代主进程、控制进程及子层级缺席。"""
    fields = {"Id", "LoadState", "ActiveState", "SubState", "MainPID", "ControlPID", "ControlGroup"}
    result = _run_installation_command(
        [systemctl, "show", unit, "--property=" + ",".join(sorted(fields))],
        check=True,
        capture_output=True,
        timeout=15,
    )
    try:
        lines = [line.split("=", 1) for line in result.stdout.decode("utf-8").splitlines()]
        observed = dict(lines)
        if (
            len(lines) != len(fields)
            or set(observed) != fields
            or observed["Id"] != unit
            or observed["LoadState"] not in {"loaded", "not-found"}
            or observed["MainPID"] != "0"
            or observed["ControlPID"] != "0"
        ):
            raise ValueError("unit_processes_remaining")
        state = observed["ActiveState"], observed["SubState"]
        if state not in {("inactive", "dead"), ("failed", "failed")} and not (
            allow_completed_preparation and state == ("active", "exited")
        ):
            raise ValueError("unit_transition_pending")
        group = observed["ControlGroup"]
        if not group:
            return
        parts = group.split("/")
        if (
            not group.startswith("/")
            or any(part in {"", ".", ".."} for part in parts[1:])
            or parts[-1] != unit
            or "\x00" in group
        ):
            raise ValueError("unit_cgroup_invalid")
        directory = _CGROUP_ROOT.joinpath(*parts[1:])
        try:
            mode = directory.stat(follow_symlinks=False).st_mode
        except FileNotFoundError:
            return
        if not stat.S_ISDIR(mode):
            raise ValueError("unit_cgroup_invalid")
        for member in directory.glob("**/cgroup.procs"):
            if member.read_text(encoding="ascii").strip():
                raise ValueError("unit_processes_remaining")
    except (OSError, ValueError):
        raise CandidateWheelError(failure_code) from None


def _locked_uv(repository_root: Path, wheel: CandidateWheel) -> Path:
    """按同一发布身份核对当前 Python 与 root 所有的 uv，不自动下载工具。"""
    uv = shutil.which("uv")
    if uv is None:
        raise CandidateWheelError("candidate_locked_uv_missing")
    uv_path = Path(uv).resolve()
    _require_root_input(uv_path)
    _require_root_input(repository_root / "release/current.json")
    release = read_candidate_object(repository_root / "release/current.json")
    toolchain = release.get("toolchain_versions")
    if not isinstance(toolchain, dict):
        raise CandidateWheelError("candidate_toolchain_invalid")
    if toolchain.get("python") != ".".join(str(part) for part in sys.version_info[:3]):
        raise CandidateWheelError("candidate_locked_python_mismatch")
    result = _run_installation_command(
        [str(uv_path), "--version"], check=True, capture_output=True, timeout=15
    )
    if result.stdout.decode("utf-8").strip().split()[:2] != ["uv", toolchain.get("uv")]:
        raise CandidateWheelError("candidate_locked_uv_mismatch")
    _require_root_input(wheel.context_root / "build-inputs/project-build-tool-identity.json")
    identity_raw = wheel.verify_context_file("build-inputs/project-build-tool-identity.json")
    identity = decode_candidate_object(identity_raw)
    if (
        "sha256:" + hashlib.sha256(identity_raw).hexdigest() != wheel.build_tool_identity_digest
        or identity.get("uv_binary_sha256")
        != "sha256:" + hashlib.sha256(read_stable_bytes(uv_path, maximum=128 * 1024 * 1024)).hexdigest()
        or identity.get("uv_version") != toolchain.get("uv")
    ):
        raise CandidateWheelError("candidate_locked_uv_identity_mismatch")
    return uv_path


def _verified_dependency_inputs(wheel: CandidateWheel) -> tuple[Path, Path]:
    """预检与安装共用离线依赖核验，在初始化前报告缺件和字节错误。"""
    requirement_name = "build-inputs/project-locked-requirements.txt"
    _require_root_input(wheel.context_root / requirement_name)
    requirements = wheel.verify_context_file(requirement_name)
    if "sha256:" + hashlib.sha256(requirements).hexdigest() != wheel.locked_requirements_digest:
        raise CandidateWheelError("candidate_locked_requirements_mismatch")
    inventory_name = "build-inputs/project-dependency-wheel-inventory.json"
    _require_root_input(wheel.context_root / inventory_name)
    inventory = decode_candidate_object(wheel.verify_context_file(inventory_name))
    rows = inventory.get("wheels")
    if (
        type(inventory.get("schema_version")) is not int or inventory.get("schema_version") != 1
        or not isinstance(rows, list)
        or not rows
        or type(inventory.get("wheel_count")) is not int
        or inventory.get("wheel_count") != len(rows)
    ):
        raise CandidateWheelError("candidate_dependency_inventory_invalid")
    expected: set[str] = set()
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"filename", "sha256"}:
            raise CandidateWheelError("candidate_dependency_inventory_invalid")
        filename = row["filename"]
        if not isinstance(filename, str) or Path(filename).name != filename or not filename.endswith(".whl"):
            raise CandidateWheelError("candidate_dependency_inventory_invalid")
        relative = "build-inputs/project-dependency-wheelhouse/" + filename
        _require_root_input(wheel.context_root / relative)
        raw = wheel.verify_context_file(relative)
        if hashlib.sha256(raw).hexdigest() != row["sha256"] or filename in expected:
            raise CandidateWheelError("candidate_dependency_inventory_mismatch")
        expected.add(filename)
    dependency_root = wheel.context_root / "build-inputs/project-dependency-wheelhouse"
    if {entry.name for entry in dependency_root.iterdir()} != expected:
        raise CandidateWheelError("candidate_dependency_inventory_mismatch")
    return wheel.context_root / requirement_name, dependency_root


def install_selected_wheel(wheel: CandidateWheel, *, uv_path: Path, python_executable: Path) -> None:
    """离线安装完整依赖及选定核心；子进程固定代码可读权限，私有输入不受影响。"""
    requirements_path, dependency_root = _verified_dependency_inputs(wheel)
    prefix = [
        str(uv_path),
        "pip",
        "install",
        "--offline",
        "--no-python-downloads",
        "--no-index",
        "--no-config",
        "--no-cache",
        "--link-mode",
        "copy",
        "--python",
        str(python_executable),
    ]
    _run_installation_command(
        [
            *prefix,
            "--reinstall",
            "--require-hashes",
            "--only-binary",
            ":all:",
            "--find-links",
            str(dependency_root),
            "-r",
            str(requirements_path),
        ],
        check=True,
        stdin=subprocess.DEVNULL,
        umask=_PYTHON_RUNTIME_UMASK,
    )
    _run_installation_command(
        [*prefix, "--no-deps", "--reinstall", str(wheel.path)],
        check=True,
        stdin=subprocess.DEVNULL,
        umask=_PYTHON_RUNTIME_UMASK,
    )


def _prepare_role_source_imports(repository_root: Path, *, candidate_core: Path | None = None) -> None:
    """精确候选通过核验后，按仓库布局声明装入非 wheel 角色源码，不加载仓库正式核心。"""
    from scripts.common.python_layout import (
        repository_layout_declarations,
        repository_python_import_paths,
    )

    layout = repository_layout_declarations(repository_root / "pyproject.toml", repository_root=repository_root)
    roots = [
        str(repository_root / path)
        for path in repository_python_import_paths(package for package in layout if package.distribution != "wheel")
    ]
    prefix = ([str(candidate_core)] if candidate_core is not None else []) + roots
    # 只读预检仍让选定 wheel 先于角色源码；移除 bootstrap 重复项而不改变其余解释器路径。
    sys.path[:] = prefix + [path for path in sys.path if path not in prefix]


def run_installed(
    role: str,
    repository_root: Path,
    arguments: list[str],
    *,
    manifest_digest: str,
    wheel_digest: str,
    configuration_digest: str,
    preflight_inputs_only: bool = False,
    prepare_accounts_only: bool = False,
    application_account_plan: dict[str, Any] | None = None,
) -> int:
    """在新进程加载受信角色源码的业务安装器。

    实际安装先核验 distribution 与选定 wheel 的字节一致性；只读预检消费选定 wheel，
    不要求现有环境已经安装同一 distribution。
    """
    options = parse_install_arguments(role, arguments)
    if ((prepare_accounts_only and (role != "workbench" or options.preflight_static))
            or (application_account_plan is not None and (role != "knowledge" or not options.preflight_static))):
        raise CandidateWheelError("candidate_installation_phase_invalid")
    configuration = decode_candidate_object(read_stable_bytes(options.config, maximum=32768))
    if _configuration_digest(configuration) != configuration_digest:
        raise CandidateWheelError("candidate_installation_configuration_changed")
    task_assets_document = (
        decode_candidate_object(read_stable_bytes(options.task_assets, maximum=32768))
        if options.task_assets is not None else None
    )
    wheel = selected_candidate(
        role,
        options.config,
        options.task_assets,
        candidate_build_context=options.candidate_build_context,
        configuration_document=configuration,
        task_assets_document=task_assets_document,
    )
    if (
        wheel.manifest_digest != manifest_digest
        or "sha256:" + hashlib.sha256(wheel.content).hexdigest() != wheel_digest
    ):
        raise CandidateWheelError("candidate_installation_snapshot_changed")
    if not options.preflight_static:
        verify_installed_candidate(wheel)
    _prepare_role_source_imports(repository_root, candidate_core=wheel.path if options.preflight_static else None)
    if role == "workbench":
        from deploy.workbench_host.install_linux import main as workbench_main

        if prepare_accounts_only:
            return workbench_main(
                arguments, prepare_accounts_only=True, candidate_wheel=wheel, configuration=configuration,
            )
        if options.preflight_static:
            return workbench_main(
                arguments,
                preflight_inputs_only=preflight_inputs_only,
                candidate_wheel=wheel,
                configuration=configuration,
            )
        if configuration.get("knowledge_instance_resources", False) is None:
            return workbench_main(arguments, candidate_wheel=wheel, configuration=configuration)
        from deploy.knowledge_base.install_linux import (
            KnowledgeInstallation,
            KnowledgeInstallationError,
            finalize_workbench_task_runtime,
        )

        source_root, knowledge_root, run_ref = (
            configuration.get("repository_root"),
            configuration.get("knowledge_root"),
            configuration.get("knowledge_run_ref"),
        )
        if source_root != str(repository_root) or not isinstance(knowledge_root, str) or not isinstance(run_ref, str):
            raise CandidateWheelError("candidate_installation_invalid")
        try:
            # 只使用同一次组合安装生成的知识记录，全部核验通过后才能激活。
            knowledge = KnowledgeInstallation.read_installed(Path(knowledge_root) / "service-installation.json")
            if (
                knowledge.source_root != repository_root or knowledge.isolated_root != Path(knowledge_root)
                or knowledge.run_ref != run_ref
                or knowledge.instance_resources.to_json_object() != configuration.get("knowledge_instance_resources")
            ):
                raise CandidateWheelError("candidate_combined_instance_mismatch")
            result = workbench_main(arguments, candidate_wheel=wheel, configuration=configuration)
            if result:
                return result
            finalize_workbench_task_runtime(
                source_root=repository_root,
                knowledge_root=Path(knowledge_root),
                run_ref=run_ref,
                candidate_wheel=wheel,
                inputs=knowledge,
            )
        except (KnowledgeInstallationError, ValueError, OSError, subprocess.SubprocessError) as error:
            cause = str(error)
            if (
                re.fullmatch(
                    r"(?:workbench|candidate|installation|task|query|maintenance)_[a-z0-9_]{1,95}(?::[a-z0-9_-]{1,64})?",
                    cause,
                )
                is None
            ):
                cause = "installation_step_failed"
            print(
                json.dumps(
                    {
                        "status": "incomplete",
                        "reason": "candidate_workbench_finalization_failed",
                        "cause": cause,
                        "message": "工作台与知识服务装配失败，请保留现场并核查日志和实例归属。",
                    },
                    ensure_ascii=False,
                ),
                file=sys.stderr,
            )
            return 1
        return 0
    else:
        from deploy.application_identity import ApplicationAccountPlan
        from deploy.knowledge_base.install_linux import main as knowledge_main

        return knowledge_main(
            arguments, candidate_wheel=wheel, configuration=configuration, task_assets_document=task_assets_document,
            application_account_plan=(
                None if application_account_plan is None
                else ApplicationAccountPlan.from_object(application_account_plan)
            ),
        )


@contextmanager
def _installation_lock(instance_id: str) -> Iterator[int]:
    """以实例安装锁覆盖该实例的制品发布，工作台应用另持有自己的停写锁。"""
    import fcntl

    if re.fullmatch(r"[a-z][a-z0-9-]{0,39}", instance_id) is None:
        raise CandidateWheelError("candidate_instance_id_invalid")
    path = Path("/run") / f"lyraflock-{instance_id}-knowledge-install.lock"
    _require_root_input(path.parent)
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        info = os.fstat(descriptor)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or info.st_size
            or (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) != (0, 0, 0o600)
        ):
            raise CandidateWheelError("candidate_installation_lock_invalid")
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise CandidateWheelError("candidate_installation_already_running") from error
        yield descriptor
        if not os.path.samestat(info, path.stat(follow_symlinks=False)):
            raise CandidateWheelError("candidate_installation_lock_changed")
    finally:
        os.close(descriptor)


def _select_installation(role: str, repository_root: Path, options: argparse.Namespace) -> _InstallationInput:
    """一次选择配置、候选和实例资源；组合安装先闭合两份配置的同实例身份。"""
    if role not in {"knowledge", "workbench"}:
        raise CandidateWheelError("candidate_install_role_invalid")
    configuration = decode_candidate_object(read_stable_bytes(options.config, maximum=32768))
    wheel = selected_candidate(
        role, options.config, options.task_assets, repository_root=repository_root,
        candidate_build_context=options.candidate_build_context, configuration_document=configuration,
    )
    knowledge_configuration = None
    if role == "workbench":
        knowledge_path = options.knowledge_config
        if configuration.get("knowledge_instance_resources", False) is None:
            if knowledge_path is not None:
                raise CandidateWheelError("candidate_combined_configuration_mismatch")
        else:
            if knowledge_path is None:
                raise CandidateWheelError("candidate_knowledge_configuration_required")
            knowledge_configuration = _require_combined_configuration(
                configuration, knowledge_path, repository_root, wheel,
            )
        if options.frontend_artifact is None:
            raise CandidateWheelError("candidate_frontend_artifact_required")
    resources = _instance_resources(wheel, configuration, role=role)
    return _InstallationInput(options, configuration, wheel, resources, knowledge_configuration)


def main(role: str, repository_root: Path, arguments: list[str] | None = None) -> int:
    """唯一安装入口；独立静态预检不取写锁，安装持有实例安装锁。"""
    argv = sys.argv[1:] if arguments is None else arguments
    try:
        options = parse_install_arguments(role, argv)
        if sys.platform != "linux" or os.geteuid() != 0:
            raise CandidateWheelError("candidate_install_requires_root_linux")
        selected = _select_installation(role, repository_root, options)
        if options.preflight_static:
            return _install(role, repository_root, argv, selected=selected)
        with _installation_lock(selected.resources["instance_id"]):
            return _install(role, repository_root, argv, selected=selected)
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        reason = (
            str(error)
            if re.fullmatch(r"(?:candidate|workbench)_[a-z0-9_]{1,95}", str(error))
            else "candidate_input_unavailable"
        )
        print(json.dumps({"status": "incomplete", "reason": reason}), file=sys.stderr)
        return 1


def _install(
    role: str,
    repository_root: Path,
    argv: list[str],
    *,
    selected: _InstallationInput | None = None,
) -> int:
    """安装唯一入口；静态预检不发布运行制品，正常安装必须在新进程进入业务装配。"""
    if sys.platform != "linux" or os.geteuid() != 0:
        raise CandidateWheelError("candidate_install_requires_root_linux")
    selected = selected or _select_installation(role, repository_root, parse_install_arguments(role, argv))
    options, wheel, resources = selected.options, selected.wheel, selected.resources
    paths = [repository_root, options.config, Path(sys.executable).resolve()]
    if options.frontend_artifact is not None:
        paths.append(options.frontend_artifact)
    for path in paths:
        _require_root_input(path)
    _verify_candidate_source(repository_root, wheel)
    uv_path = _locked_uv(repository_root, wheel)
    _require_instance_owner(wheel, selected.configuration, role=role, resources=resources)
    _verified_dependency_inputs(wheel)
    products = []
    if role == "workbench" and options.instance_generation is not None:
        from scripts.common.native_configuration import read_native_generation
        products = read_native_generation(options.instance_generation, selected.configuration).files
    if options.preflight_static:
        return _assemble(role, repository_root, argv, selected, uv_path)
    _require_services_stopped(wheel, resources=resources, include_workbench=role == "workbench")
    if products:
        from scripts.common.native_configuration import install_native_products
        install_native_products(products)
    try:
        result = _assemble(
            role,
            repository_root,
            argv,
            selected,
            uv_path,
        )
    except BaseException as assembly_error:
        # 收回可能部分启动的目标；普通撤销失败只追加固定诊断，保留装配异常的原始链。
        try:
            _withdraw_activation(wheel, resources=resources, include_workbench=role == "workbench")
        except Exception:
            assembly_error.add_note("candidate_activation_withdrawal_failed")
        raise
    if result:
        _withdraw_activation(wheel, resources=resources, include_workbench=role == "workbench")
    return result


def _assemble(
    role: str,
    repository_root: Path,
    argv: list[str],
    selected: _InstallationInput,
    uv_path: Path,
) -> int:
    """按角色装配同一候选；实际入口和失败后的激活收回由外层统一负责。"""
    options, wheel, resources = selected.options, selected.wheel, selected.resources
    if role == "knowledge":
        # 此进程的解释器是管理员已信任的锁定 bootstrap。待安装的宿主发行件仍由原业务
        # 预检完整核验后才首次运行，不能在 uv 建临时环境时提前执行其未核验共享库。
        runtime_python = Path(sys.executable).resolve()
        if not options.preflight_static:
            _require_services_stopped(wheel, resources=resources, include_workbench=False)
        workspace_root = Path(resources["runtime_root"])
        # 资源合同固定该父目录为本知识实例的代码根。
        _prepare_runtime_workspace(workspace_root.parent)
        _prepare_runtime_workspace(workspace_root)
        # 临时环境只属于本轮安装，任何持久 helper/systemd 路径仍由业务安装器固定发布。
        # /run 可采用 noexec；原生依赖从合同指定宿主 Python 的父目录加载。
        with tempfile.TemporaryDirectory(prefix="lyraflock-kb-install-", dir=workspace_root) as directory:
            target = Path(directory) / "venv"
            _create_environment(uv_path, runtime_python, target)
            python = target / "bin/python"
            install_selected_wheel(wheel, uv_path=uv_path, python_executable=python)
            if not options.preflight_static:
                _require_services_stopped(wheel, resources=resources, include_workbench=False)
            return _run_business_process(
                role, repository_root, argv, wheel=wheel, python=python, configuration=selected.configuration,
            )
    knowledge_arguments = [] if _application_only(resources) else [
        "--config",
        str(options.knowledge_config),
        "--task-assets",
        str(options.task_assets),
        "--defer-finalization",
    ]
    if options.preflight_static:
        # 首次组合预检尚无固定宿主 Python；同一临时候选环境核验两侧输入，不进入持久安装。
        return _preflight_workbench_inputs(
            selected,
            repository_root,
            argv,
            uv_path,
            knowledge_arguments=knowledge_arguments,
        )
    _require_services_stopped(wheel, resources=resources, include_workbench=True)
    # 同一候选先只读核两侧输入，再由工作台创建数值身份；知识库不越权代建应用账号。
    result = _preflight_workbench_inputs(
        selected, repository_root, argv, uv_path, knowledge_arguments=knowledge_arguments,
        prepare_accounts=True,
    )
    if result:
        return result
    if _application_only(resources):
        return _install_workbench(selected, repository_root, argv, uv_path)
    if selected.knowledge_configuration is None:
        raise CandidateWheelError("candidate_combined_configuration_mismatch")
    result = _install(
        "knowledge",
        repository_root,
        knowledge_arguments,
        selected=_InstallationInput(
            parse_install_arguments("knowledge", knowledge_arguments), selected.knowledge_configuration, wheel,
            {key: value for key, value in resources.items() if key != "application"},
        ),
    )
    if result:
        return result
    # 子进程核对同轮候选与配置摘要，再把已读配置交给业务安装器。
    return _install_workbench(selected, repository_root, argv, uv_path)


def _require_combined_configuration(
    workbench: dict[str, Any],
    knowledge_path: Path,
    repository_root: Path,
    wheel: CandidateWheel,
) -> dict[str, Any]:
    """在变更前核组合实例、同一源码提交和精确 wheel；镜像与宿主制品仍各自核验摘要。"""
    _require_root_input(knowledge_path)
    knowledge = decode_candidate_object(read_stable_bytes(knowledge_path, maximum=32768))
    pairs = (
        (workbench.get("repository_root"), knowledge.get("source_root"), str(repository_root)),
        (workbench.get("knowledge_root"), knowledge.get("isolated_root"), None),
        (workbench.get("knowledge_run_ref"), knowledge.get("run_ref"), None),
    )
    if (
        any(
            not isinstance(left, str) or not left or left != right or (expected is not None and left != expected)
            for left, right, expected in pairs
        )
        or knowledge.get("source_commit") != wheel.source_commit
    ):
        raise CandidateWheelError("candidate_combined_configuration_mismatch")
    if workbench.get("knowledge_instance_resources") != knowledge.get("instance_resources"):
        raise CandidateWheelError("candidate_combined_instance_mismatch")
    manifest = knowledge.get("project_build_manifest")
    if not isinstance(manifest, str):
        raise CandidateWheelError("candidate_combined_configuration_mismatch")
    manifest_path = Path(manifest)
    _require_root_input(manifest_path)
    project_manifest = read_candidate_object(manifest_path)
    if project_manifest.get("source_commit") != wheel.source_commit:
        raise CandidateWheelError("candidate_combined_configuration_mismatch")
    runtime_identity = knowledge.get("runtime_candidate_identity")
    if runtime_identity != {
        "manifest_digest": wheel.manifest_digest,
        "wheel_digest": "sha256:" + hashlib.sha256(wheel.content).hexdigest(),
    }:
        raise CandidateWheelError("candidate_combined_configuration_mismatch")
    return knowledge


def _install_workbench(
    selected: _InstallationInput,
    repository_root: Path,
    argv: list[str],
    uv_path: Path,
) -> int:
    """在实例安装锁内创建新的专用环境，由受信进程安装工作台并完成知识服务核验。"""
    options, wheel, resources = selected.options, selected.wheel, selected.resources
    target = Path(resources["application"]["runtime_root"]) / "python"
    runtime_python = (Path(sys.executable).resolve() if _application_only(resources)
                      else Path(resources["runtime_root"]) / "python/bin/python3.12")
    _require_root_input(runtime_python)
    if options.preflight_static or os.path.lexists(target):
        raise CandidateWheelError("candidate_fresh_workbench_required")
    _require_services_stopped(wheel, resources=resources, include_workbench=True)
    _prepare_runtime_workspace(target.parent)
    _create_environment(uv_path, runtime_python, target)
    _require_root_input(target)
    install_selected_wheel(wheel, uv_path=uv_path, python_executable=target / "bin/python")
    _require_services_stopped(wheel, resources=resources, include_workbench=True)
    return _run_business_process(
        "workbench", repository_root, argv, wheel=wheel, python=target / "bin/python",
        configuration=selected.configuration,
    )


def _preflight_workbench_inputs(
    selected: _InstallationInput,
    repository_root: Path,
    argv: list[str],
    uv: Path,
    *,
    knowledge_arguments: list[str],
    prepare_accounts: bool = False,
) -> int:
    """两侧输入共用一个私有临时环境，先完成核验再创建账户。"""
    if prepare_accounts and selected.options.preflight_static:
        raise CandidateWheelError("candidate_installation_phase_invalid")
    arguments = argv if selected.options.preflight_static else [*argv, "--preflight-static"]
    wheel = selected.wheel
    workspace = Path(selected.resources["application"]["runtime_root"])
    _prepare_runtime_workspace(workspace)
    with tempfile.TemporaryDirectory(prefix="lyraflock-workbench-preflight-", dir=workspace) as directory:
        target = Path(directory) / "venv"
        _create_environment(uv, Path(sys.executable).resolve(), target)
        candidate_python = target / "bin/python"
        install_selected_wheel(wheel, uv_path=uv, python_executable=candidate_python)
        result = _run_business_process(
            "workbench",
            repository_root,
            arguments,
            wheel=wheel,
            python=candidate_python,
            preflight_inputs_only=True,
            configuration=selected.configuration,
        )
        if result:
            return result
        if not _application_only(selected.resources):
            if selected.knowledge_configuration is None:
                raise CandidateWheelError("candidate_combined_configuration_mismatch")
            application = selected.resources["application"]
            operator = next(
                name for role, _unit, name in _application_services(selected.resources) if role == "backend"
            )
            result = _run_business_process(
                "knowledge",
                repository_root,
                [*knowledge_arguments, "--preflight-static"],
                wheel=wheel,
                python=candidate_python,
                configuration=selected.knowledge_configuration,
                application_account_plan={"name": operator, "uid": application["backend_uid"],
                                          "gid": application["backend_gid"]},
            )
        if result or not prepare_accounts:
            return result
        return _run_business_process(
            "workbench", repository_root, argv, wheel=wheel, python=candidate_python,
            configuration=selected.configuration, prepare_accounts_only=True,
        )


def _create_environment(
    uv_path: Path, runtime_python: Path, target: Path,
) -> None:
    """在尚未占用的位置创建锁定的独立环境，不接管已有解释器。"""
    if os.path.lexists(target):
        raise CandidateWheelError("candidate_fresh_environment_required")
    _run_installation_command(
        [
            str(uv_path),
            "venv",
            "--offline",
            "--no-python-downloads",
            "--no-config",
            "--python",
            str(runtime_python),
            str(target),
        ],
        check=True,
        stdin=subprocess.DEVNULL,
        umask=_PYTHON_RUNTIME_UMASK,
    )


def _run_business_process(
    role: str,
    repository_root: Path,
    argv: list[str],
    *,
    wheel: CandidateWheel,
    python: Path,
    configuration: dict[str, Any],
    preflight_inputs_only: bool = False,
    prepare_accounts_only: bool = False,
    application_account_plan: dict[str, Any] | None = None,
) -> int:
    """隔离启动唯一安装器；旧 .pth 和调用者已缓存的核心均不参与装配。"""
    options = parse_install_arguments(role, argv)
    candidate_core = [str(wheel.path)] if options.preflight_static else []
    bootstrap_roots = candidate_core + [str(repository_root)]
    # Python 3.12 的 -S 不初始化 venv prefix；显式装入专用 site-packages，但不执行任何 .pth。
    # 只读预检使用选定 wheel 的候选核心，既有环境无需先安装该候选版本。
    entrypoint = "run_installed"
    positional = repr(role) + ","
    extra = ",preflight_inputs_only=" + repr(preflight_inputs_only)
    extra += ",prepare_accounts_only=" + repr(prepare_accounts_only)
    extra += ",application_account_plan=" + repr(application_account_plan)
    source = (
        "import sys,sysconfig,pathlib;"
        "sys.prefix=sys.exec_prefix=str(pathlib.Path(sys.executable).parent.parent);"
        "sys.path[:0]=[sysconfig.get_path('purelib',vars={'base':sys.prefix,'platbase':sys.prefix})];"
        "sys.path[:0]=" + repr(bootstrap_roots) + ";"
        "from scripts.common.install_candidate import " + entrypoint + ";"
        "raise SystemExit("
        + entrypoint
        + "("
        + positional
        + "__import__('pathlib').Path("
        + repr(str(repository_root))
        + "),"
        + repr(argv)
        + ","
        "manifest_digest=" + repr(wheel.manifest_digest) + ","
        "wheel_digest=" + repr("sha256:" + hashlib.sha256(wheel.content).hexdigest()) + ","
        "configuration_digest=" + repr(_configuration_digest(configuration)) + extra + "))"
    )
    return _run_installation_command(
        [str(python), "-IBS", "-c", source], check=False, stdin=subprocess.DEVNULL
    ).returncode
