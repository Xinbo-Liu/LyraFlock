"""随版管理解释器的有界启动核验与明确格式能力；不加载业务应用或调用容器运行时。"""

from __future__ import annotations

import os
import stat
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Final

from agent_contracts.deployment.container import (
    OPERATOR_CONTRACT_PROBE_ARGUMENT,
    OPERATOR_CONTRACT_PROBE_OUTPUT,
    OPERATOR_ENTRY_ARGUMENT,
)
from agent_contracts.deployment.package import (
    DEPLOYMENT_PACKAGE_DESCRIPTION,
    DeploymentPackage,
    decode_deployment_package,
)
from agent_contracts.deployment.python_runtime import (
    isolated_python_environment,
    require_current_python_runtime,
)
from agent_contracts.foundation.strict_json import loads_strict_json
from deploy.bounded_subprocess import RegisteredPythonExecutable, run_bounded_process
from deploy.control_plane.diagnostics import (
    control_error,
)
from deploy.control_plane.local_io import (
    validate_source_parent_chain,
)
from deploy.host_file_security import (
    canonical_directory_metadata as _canonical_directory_metadata,
)
from deploy.host_file_security import (
    is_root_exclusive_entry as _is_root_exclusive_entry,
)
from deploy.host_file_security import (
    validate_root_protected_directory_chain as _validate_root_protected_directory_chain,
)
from scripts.common.deployment_package import description_bytes, package_snapshot_files, verify_package_management

if TYPE_CHECKING:
    from deploy.control_plane.preparation import PackagePreparation

MANAGEMENT_CAPABILITIES_SCHEMA: Final[str] = "lyraflockDeploymentManagement/v1"


@dataclass(frozen=True)
class ManagementRuntime:
    """实际启动过的管理运行时及其明确接受的记录格式。"""

    python: Path
    python_version: str
    plan_schemas: frozenset[str]
    run_schemas: frozenset[str]
    instance_binding_schemas: frozenset[str]


def require_package_execution_ownership(root: Path, package: DeploymentPackage) -> None:
    """沿原源码信任边界核对包根、父链与普通成员；不重复读取任何载荷正文。"""

    if not _is_root_exclusive_entry(_canonical_directory_metadata(root)):
        raise ValueError("package_root_ownership_invalid")
    parents: set[Path] = set()
    _validate_root_protected_directory_chain(root.parent, parents)
    for relative in package_snapshot_files(package):
        path = root / relative
        validate_source_parent_chain(root, path, parents)
        metadata = path.lstat()
        if (not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1
                or not _is_root_exclusive_entry(metadata)):
            raise ValueError("package_member_ownership_invalid")


def probe_management_runtime(python: Path, release_root: Path, *, entry: Path | None = None) -> ManagementRuntime:
    """用指定解释器加载该 release 的管理入口和格式合同，不启动业务、安装依赖或取得部署锁。"""

    program = (
        "import json,sys\nfrom pathlib import Path\n"
        "root=Path(sys.argv[1])\nsys.path[:0]=[str(root/'src'),str(root)]\n"
        "from agent_contracts.deployment.python_runtime import require_current_python_runtime\n"
        "from agent_contracts.deployment.instance import DEPLOYMENT_INSTANCE_BINDING_SCHEMA\n"
        "from deploy.control_plane.contracts import SUPPORTED_PLAN_SCHEMAS,RUN_SCHEMA\n"
        "from deploy.cli_commands import build_operator_parser\n"
        "version=require_current_python_runtime(root)\nbuild_operator_parser()\n"
        f"print(json.dumps({{'schema':{MANAGEMENT_CAPABILITIES_SCHEMA!r},"
        "'python':str(Path(sys.executable).resolve()),'python_version':version.value,"
        "'plan_schemas':sorted(SUPPORTED_PLAN_SCHEMAS),'run_schemas':[RUN_SCHEMA],"
        "'instance_binding_schemas':[DEPLOYMENT_INSTANCE_BINDING_SCHEMA]},sort_keys=True))\n"
    )
    try:
        result = run_bounded_process(
            RegisteredPythonExecutable(str(python)), ("-IBS", "-c", program, str(release_root)),
            cwd=release_root, env=isolated_python_environment(), timeout_seconds=10.0,
            maximum_stdout_bytes=16 * 1024, maximum_stderr_bytes=16 * 1024,
        )
        if (result.returncode != 0 or result.stderr or result.timed_out or result.stdout_truncated
                or result.stderr_truncated or not result.capture_complete):
            raise ValueError("management_probe_failed")
        value = loads_strict_json(result.stdout.decode("utf-8"))
        if (not isinstance(value, dict) or set(value) != {
            "schema", "python", "python_version", "plan_schemas", "run_schemas", "instance_binding_schemas",
        } or value["schema"] != MANAGEMENT_CAPABILITIES_SCHEMA or value["python"] != str(python)
                or not isinstance(value["python_version"], str)):
            raise ValueError("management_probe_identity_invalid")
        schemas = []
        for name in ("plan_schemas", "run_schemas", "instance_binding_schemas"):
            values = value[name]
            if (not isinstance(values, list) or not values or any(not isinstance(item, str) for item in values)
                    or values != sorted(set(values))):
                raise ValueError("management_probe_capabilities_invalid")
            schemas.append(frozenset(values))
        if entry is not None:
            if not entry.is_relative_to(release_root):
                raise ValueError("management_entry_outside_release")
            route = run_bounded_process(
                RegisteredPythonExecutable(str(python)),
                ("-IBS", str(entry), OPERATOR_ENTRY_ARGUMENT, OPERATOR_CONTRACT_PROBE_ARGUMENT),
                cwd=release_root, env=isolated_python_environment(), timeout_seconds=10.0,
                maximum_stdout_bytes=16 * 1024, maximum_stderr_bytes=16 * 1024,
            )
            if (route.returncode != 0 or route.stdout != (OPERATOR_CONTRACT_PROBE_OUTPUT + "\n").encode()
                    or route.stderr or route.timed_out or route.stdout_truncated or route.stderr_truncated
                    or not route.capture_complete):
                raise ValueError("management_entry_probe_failed")
        return ManagementRuntime(python, value["python_version"], *schemas)
    except (OSError, ValueError) as exc:
        raise control_error(
            "MANAGEMENT_RUNTIME_INVALID", "management runtime", "固定解释器未能启动目标管理入口或返回明确格式能力",
            "恢复该包的完整管理载荷；现有活动入口保持不变",
        ) from exc


def verify_package_management_runtime(root: Path, package: DeploymentPackage) -> ManagementRuntime:
    """在最终受管位置验证描述声明的运行时及能力，不接受声明与实际返回不一致。"""

    require_package_execution_ownership(root, package)
    management = package.management
    runtime = _current_package_runtime(root, package)
    if runtime is None:
        runtime = probe_management_runtime(root / management.python, root, entry=root / management.entry)
    _require_package_capabilities(package, runtime)
    return runtime


def _current_package_runtime(root: Path, package: DeploymentPackage) -> ManagementRuntime | None:
    """读取当前已运行管理实现的明确能力，不启动子进程重复证明当前入口。"""

    from agent_contracts.deployment.instance import DEPLOYMENT_INSTANCE_BINDING_SCHEMA
    from deploy.control_plane.contracts import RUN_SCHEMA, SUPPORTED_PLAN_SCHEMAS
    from scripts.common.repository_layout import REPOSITORY_ROOT

    python = Path(sys.executable).resolve(strict=True)
    if root != REPOSITORY_ROOT or python != root / package.management.python:
        return None
    version = require_current_python_runtime(root)
    return ManagementRuntime(python, version.value, SUPPORTED_PLAN_SCHEMAS,
                             frozenset({RUN_SCHEMA}), frozenset({DEPLOYMENT_INSTANCE_BINDING_SCHEMA}))


def _require_package_capabilities(package: DeploymentPackage, runtime: ManagementRuntime) -> None:
    management = package.management
    if (runtime.python_version != management.python_version
            or runtime.plan_schemas != frozenset(management.plan_schemas)
            or runtime.run_schemas != frozenset(management.run_schemas)
            or runtime.instance_binding_schemas != frozenset(management.instance_binding_schemas)):
        raise control_error(
            "MANAGEMENT_CAPABILITIES_DRIFT", "package management", "包内描述与实际管理解释器的版本或能力不一致",
            "使用描述和管理代码对应的完整包，不改变现有入口",
        )


def _require_record_capabilities(preparation: PackagePreparation, runtime: ManagementRuntime) -> None:
    """只核明确格式名称；记录内容及应用 Schema 继续由目标管理实现沿原流程验证。"""

    from deploy.control_plane.state_store import DeploymentIndexSnapshot

    layout = preparation.deployment_layout
    snapshot = DeploymentIndexSnapshot.read(layout)
    for plan_id, row in snapshot.deployments.items():
        release = layout.release_layout(row["release_id"])
        records = [(layout.plan_file(plan_id), runtime.plan_schemas),
                   (layout.run_file(plan_id), runtime.run_schemas)]
        if release.instance_binding.exists() or release.instance_binding.is_symlink():
            records.append((release.instance_binding, runtime.instance_binding_schemas))
        for path, supported in records:
            try:
                value = loads_strict_json(description_bytes(path).decode("utf-8"))
            except (OSError, ValueError) as exc:
                raise control_error(
                    "MANAGEMENT_RECORD_INVALID", "registered management record",
                    "现有管理记录无法稳定读取", "恢复原记录后再执行目标管理交接",
                ) from exc
            if (not isinstance(value, dict) or not isinstance(value.get("schema"), str)
                    or value["schema"] not in supported):
                raise control_error(
                    "MANAGEMENT_FORMAT_UNSUPPORTED", "registered management record",
                    "目标管理器未声明读取现有记录格式的能力", "保持现有入口，选择明确支持这些原格式的目标包",
                )
    snapshot.require_unchanged()


def handoff_package_manager(source: PackagePreparation | Path, *, argv: Sequence[str]) -> None:
    """实例锁外替换当前进程；显式包路径只读，准备对象继续同一 ID 和原部署事务。"""

    from deploy.control_plane.contracts import DEPLOYMENT_CONFIRMATION_ENVIRONMENT

    root = source if isinstance(source, Path) else source.package_root
    try:
        raw = description_bytes(root / DEPLOYMENT_PACKAGE_DESCRIPTION)
        package = decode_deployment_package(raw)
        if raw != package.canonical_bytes() or (
            not isinstance(source, Path) and package.description_digest != source.package.description_digest
        ):
            raise ValueError("package_description_changed")
        require_package_execution_ownership(root, package)
        current = _current_package_runtime(root, package)
        if current is not None:
            _require_package_capabilities(package, current)
            if not isinstance(source, Path):
                _require_record_capabilities(source, current)
            return
        verify_package_management(root, expected_description_sha256=package.description_digest)
        runtime = verify_package_management_runtime(root, package)
    except (OSError, ValueError) as exc:
        raise control_error(
            "PACKAGE_INPUT_INVALID", "package management", "固定包描述或管理载荷无法核验", "恢复原管理材料后继续",
        ) from exc
    if not isinstance(source, Path):
        _require_record_capabilities(source, runtime)
    environment = isolated_python_environment()
    if DEPLOYMENT_CONFIRMATION_ENVIRONMENT in os.environ:
        environment[DEPLOYMENT_CONFIRMATION_ENVIRONMENT] = os.environ[DEPLOYMENT_CONFIRMATION_ENVIRONMENT]
    entry = root / package.management.entry
    try:
        os.execve(str(runtime.python), (str(runtime.python), "-IBS", str(entry), *argv), environment)
    except OSError as exc:
        raise control_error(
            "MANAGEMENT_HANDOFF_FAILED", "target manager", "目标管理进程无法接管调用，现有入口未改变",
            "恢复准备记录指向的管理载荷后使用原准备 ID 重试",
        ) from exc
