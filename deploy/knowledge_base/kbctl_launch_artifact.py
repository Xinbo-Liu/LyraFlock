"""从固定宿主入口及实际导入依赖生成知识库 launcher 的自包含安装制品。

制品自身登记唯一安装目标、所有者和权限。运行文件是隔离模式 Python zipapp，包含
宿主 composition 所需的选定 wheel 成员，不指向可变 virtualenv/site-packages。
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Final

from agent_contracts.deployment.knowledge_instance import KnowledgeInstanceResourcesV1
from agent_contracts.deployment.runtime_layout import (
    HOST_PYTHON312_EXECUTABLE_PATH,
    KNOWLEDGE_HOST_PYTHON_ISOLATION_ARGUMENT_V1,
    KNOWLEDGE_KBCTL_LAUNCH_PATH,
)
from agent_contracts.deployment.storage.descriptions import (
    DATABASE_DESCRIPTION_RESOURCES,
    POSTGRES_DESCRIPTION_QUERY_RESOURCE,
)
from deploy.knowledge_base.host_python_archive import (
    build_host_zipapp_archive_v1,
    python_module_members_v1,
    source_import_plan_v1,
)
from knowledge_base.adapters.postgres.baseline_resources import (
    BASELINE_DIRECTORY_NAME,
    BASELINE_MANIFEST_NAME,
    PostgresBaselineResourceError,
    parse_postgres_baseline_manifest_bytes_v2,
    require_postgres_baseline_part_bytes_v1,
)
from scripts.common.candidate_wheel import CandidateWheel, read_stable_bytes
from scripts.common.generated_documents import EMBEDDING_PROFILE_PATH
from scripts.common.python_layout import parse_repository_layout_declarations

KBCTL_LAUNCH_TARGET: Final[PurePosixPath] = KNOWLEDGE_KBCTL_LAUNCH_PATH
_MAIN_SOURCE: Final[bytes] = (
    b'"""Execute the frozen knowledge-base host launcher."""\n'
    b"from knowledge_base.cli.linux_launcher import host_zipapp_main_v1\n"
    b"raise SystemExit(host_zipapp_main_v1())\n"
)
# 只登记可执行入口；延迟装配依赖与普通导入均从同一源码关系派生。
_RUNTIME_MODULES: Final[tuple[str, ...]] = ("knowledge_base.cli.linux_launcher",)
_POSTGRES_BASELINE_ARCHIVE_ROOT: Final[str] = (
    PurePosixPath(*DATABASE_DESCRIPTION_RESOURCES["postgres"].package.split(".")) / BASELINE_DIRECTORY_NAME
).as_posix()


@dataclass(frozen=True, slots=True)
class KbctlLaunchInstallArtifactV1:
    """待由部署事务发布到固定宿主目标的不可变 launcher 制品。"""

    content: bytes
    target: PurePosixPath = KBCTL_LAUNCH_TARGET
    owner_uid: int = 0
    owner_gid: int = 0
    mode: int = 0o750
    instance_resources: KnowledgeInstanceResourcesV1 | None = None

    def __post_init__(self) -> None:
        """拒绝调用方借同名对象改写安装位置、身份、权限或制品格式。"""

        expected_target = (
            self.instance_resources.host_path(KBCTL_LAUNCH_TARGET) if self.instance_resources else KBCTL_LAUNCH_TARGET
        )
        interpreter = (self.instance_resources.host_path(HOST_PYTHON312_EXECUTABLE_PATH)
                       if self.instance_resources else HOST_PYTHON312_EXECUTABLE_PATH)
        if (
            self.target != expected_target
            or self.owner_uid != 0
            or self.owner_gid != 0
            or self.mode != 0o750
            or not isinstance(self.content, bytes)
            or not self.content.startswith(_host_zipapp_prefix_v1(interpreter) + b"PK")
        ):
            raise ValueError("kbctl launcher 安装制品无效")


def build_kbctl_launch_install_artifact_v1(
    repository_root: Path,
    *,
    candidate_wheel: CandidateWheel,
    approved_test_root: PurePosixPath | None = None,
    run_ref: str | None = None,
    instance_resources: KnowledgeInstanceResourcesV1 | None = None,
) -> KbctlLaunchInstallArtifactV1:
    """从选定 wheel 生成固定入口的确定性 zipapp。

    ``repository_root`` 仅属于离线制品构建边界，不进入 launcher argv、环境或安装
    内容。入口选择由本模块拥有，加载依赖由源码导入关系决定；调用者不能追加模块或改变目标路径。

    参数:
        repository_root（Path）表示仅提供受信仓库包布局声明的绝对 release 根。
        candidate_wheel（CandidateWheel）表示同轮核验、只读且不回退源码的候选快照。
        approved_test_root（PurePosixPath | None）表示仅写入离线制品的批准测试根；为空时构建生产固定路径入口。
        run_ref（str | None）必须与测试根同时指定，冻结唯一 UUIDv7 运行；运行参数不能覆盖。

    返回:
        KbctlLaunchInstallArtifactV1: 内容与固定安装目标、root owner 和权限绑定的启动器制品。
    """

    return _assemble_kbctl_launch_install_artifact_v1(
        _read_kbctl_launch_members_v1(repository_root, candidate_wheel=candidate_wheel),
        main_source=_frozen_deployment_main_v1(
            _MAIN_SOURCE, approved_test_root=approved_test_root, run_ref=run_ref, instance_resources=instance_resources,
        ),
        instance_resources=instance_resources,
    )


def _read_postgres_baseline_members_v1(
    candidate: CandidateWheel,
) -> tuple[tuple[str, bytes], ...]:
    """按 wheel 中的 manifest 核对基线目录，依声明顺序读取并校验每个 SQL 分片。"""
    prefix = _POSTGRES_BASELINE_ARCHIVE_ROOT + "/"
    manifest_name = prefix + BASELINE_MANIFEST_NAME
    manifest_payload = candidate.read_member(manifest_name)
    manifest = parse_postgres_baseline_manifest_bytes_v2(manifest_payload)
    actual_names = {name.removeprefix(prefix) for name in candidate.members if name.startswith(prefix)}
    if actual_names != manifest.resource_names:
        raise PostgresBaselineResourceError("PostgreSQL 基线资源目录闭集不一致")

    members: list[tuple[str, bytes]] = [(manifest_name, manifest_payload)]
    for part_name in manifest.part_names:
        member_name = prefix + part_name
        payload = require_postgres_baseline_part_bytes_v1(candidate.read_member(member_name), name=part_name)
        members.append((member_name, payload))
    return tuple(members)


def _wheel_source_reader_v1(root: Path, candidate: CandidateWheel) -> Callable[[str], bytes]:
    """从检出根读取包布局，从冻结 wheel 查找 Python 模块和随包资源。"""
    layout = read_stable_bytes(root / "pyproject.toml")

    def read_source(path: str) -> bytes:
        if path == "pyproject.toml":
            return layout
        try:
            return candidate.members[path]
        except KeyError as error:
            raise _ReleaseSourceNotFoundV1(path) from error

    return read_source


def _read_kbctl_launch_members_v1(
    root: Path, *, candidate_wheel: CandidateWheel,
) -> tuple[tuple[str, bytes], ...]:
    """从已核验 wheel 快照生成 launcher 成员，不重新扫描检出源码。"""
    read_source = _wheel_source_reader_v1(root, candidate_wheel)
    postgres_resource = DATABASE_DESCRIPTION_RESOURCES["postgres"]
    description_paths = (
        *(PurePosixPath(*resource.package.split("."), resource.filename).as_posix()
          for resource in (postgres_resource, DATABASE_DESCRIPTION_RESOURCES["qdrant"])),
        PurePosixPath(*postgres_resource.package.split("."), POSTGRES_DESCRIPTION_QUERY_RESOURCE).as_posix(),
    )
    return (
        *_read_postgres_baseline_members_v1(candidate_wheel),
        *_read_module_closure_v1(read_source, _RUNTIME_MODULES),
        *((path, read_source(path)) for path in description_paths),
    )


class _ReleaseSourceNotFoundV1(ValueError):
    """标记冻结 wheel 中缺失的成员，供模块闭包尝试另一合法成员路径。"""


def _read_module_closure_v1(
    read_source: Callable[[str], bytes], runtime_modules: Sequence[str],
) -> tuple[tuple[str, bytes], ...]:
    """构建时沿静态导入调用固定字节读取器；不执行源码，不遍历目录，也不接收运行时模块请求。"""
    cache: dict[str, tuple[str, bytes] | None] = {}
    members: dict[str, bytes] = {}
    pending = list(runtime_modules)
    seen: set[str] = set()
    packages = {
        package.import_name: package
        for package in parse_repository_layout_declarations(read_source("pyproject.toml").decode("utf-8"))
    }

    def locate(module: str) -> tuple[str, bytes] | None:
        if module not in cache:
            cache[module] = None
            package = packages.get(module.partition(".")[0])
            if (package is None or package.distribution != "wheel"
                    or package.import_name in {"business_workbench", "lyraflock_server"}):
                raise ValueError("宿主入口引用越界仓库包: " + module)
            path = module.replace(".", "/")
            for relative in python_module_members_v1(path):
                try:
                    cache[module] = relative, read_source(relative)
                    break
                except _ReleaseSourceNotFoundV1:
                    continue
        return cache[module]

    while pending:
        module = pending.pop()
        if module in seen:
            continue
        seen.add(module)
        if not all(part.isidentifier() for part in module.split(".")):
            raise ValueError("宿主依赖模块名无效")
        source = locate(module)
        if source is None:
            raise ValueError("宿主入口依赖不存在: " + module)
        relative, raw = source
        members[relative] = raw
        parts = module.split(".")
        pending.extend(".".join(parts[:length]) for length in range(1, len(parts)))
        for required, optional in source_import_plan_v1(module, relative, raw):
            # 仓库依赖必须是同一布局中的 wheel；外部库不被隐式打入宿主制品。
            for name in (*required, *optional):
                if name.partition(".")[0] not in packages:
                    continue
                if locate(name) is not None:
                    pending.append(name)
                elif name in required:
                    raise ValueError("宿主入口依赖不存在: " + name)
    # 两个隔离入口都在运行时通过 importlib.resources 校验同一份 wheel 内的嵌入基线。
    if "knowledge_base.adapters.embedding_profile" in seen:
        resource = EMBEDDING_PROFILE_PATH.relative_to("src").as_posix()
        members[resource] = read_source(resource)
    return tuple(sorted(members.items()))


def _assemble_kbctl_launch_install_artifact_v1(
    members: Sequence[tuple[str, bytes]],
    *,
    main_source: bytes = _MAIN_SOURCE,
    instance_resources: KnowledgeInstanceResourcesV1 | None = None,
) -> KbctlLaunchInstallArtifactV1:
    """从稳定源码同时生成源码与哈希字节码，避免每个短进程重新编译归档成员。"""

    interpreter = (instance_resources.host_path(HOST_PYTHON312_EXECUTABLE_PATH)
                   if instance_resources else HOST_PYTHON312_EXECUTABLE_PATH)
    return KbctlLaunchInstallArtifactV1(
        content=_host_zipapp_prefix_v1(interpreter) + build_host_zipapp_archive_v1(main_source, members),
        target=instance_resources.host_path(KBCTL_LAUNCH_TARGET) if instance_resources else KBCTL_LAUNCH_TARGET,
        instance_resources=instance_resources,
    )


def _host_zipapp_prefix_v1(interpreter: PurePosixPath) -> bytes:
    """在解释器加载标准库前排除可变缓存；归档字节码由整个制品摘要认证。"""
    return f"#!{interpreter} {KNOWLEDGE_HOST_PYTHON_ISOLATION_ARGUMENT_V1}\n".encode("ascii")


def _frozen_deployment_main_v1(
    source: bytes,
    *,
    approved_test_root: PurePosixPath | None,
    run_ref: str | None,
    instance_resources: KnowledgeInstanceResourcesV1 | None = None,
) -> bytes:
    """只在离线安装制品中冻结批准根与本次运行；运行 argv 和环境不能覆盖。"""

    if approved_test_root is None:
        if run_ref is not None or instance_resources is not None:
            raise ValueError("生产制品不得带运行引用")
        return source
    if (
        not isinstance(approved_test_root, PurePosixPath)
        or not approved_test_root.is_absolute()
        or len(approved_test_root.parts) < 3
        or any(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", part) is None
               for part in approved_test_root.parts[1:])
        or approved_test_root.parts[1] == "tmp" and len(approved_test_root.parts) != 3
        or not isinstance(run_ref, str)
        or re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}", run_ref) is None
    ):
        raise ValueError("隔离制品必须固定绝对安装根与 UUIDv7 run_ref；临时根只能是 /tmp 直接子目录")
    arguments = f"approved_test_root={str(approved_test_root)!r}, run_ref={run_ref!r}".encode("ascii")
    if instance_resources is not None:
        arguments += f", instance_resources={instance_resources.to_json_object()!r}".encode("ascii")
    return source.replace(b"())\n", b"(" + arguments + b"))\n")


__all__ = [
    "KBCTL_LAUNCH_TARGET",
    "KbctlLaunchInstallArtifactV1",
    "build_kbctl_launch_install_artifact_v1",
]
