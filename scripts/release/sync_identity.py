"""读取 ``release/current.json``，以 ``--check`` 比对或用 ``--write`` 原子更新已登记派生文件。

输出覆盖 Python 发布常量、包版本、工具链入口和部署元数据；未登记
路径不能由本生成器写入。
"""

from __future__ import annotations

import argparse
import hashlib
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Final, Protocol

from agent_contracts.deployment.container import deployment_image_specs_by_role
from agent_contracts.deployment.storage.schema import (
    STORAGE_DATABASE_SPECS,
)
from scripts.common.console import print_detail, print_fail, print_pass
from scripts.common.generated_documents import (
    BUSINESS_WORKBENCH_PACKAGE_LOCK_PATH,
    BUSINESS_WORKBENCH_PACKAGE_PATH,
    PYPROJECT_PATH,
    RELEASE_IDENTITY_MARKER,
    RELEASE_IDENTITY_OUTPUT_PATHS,
    RELEASE_IDENTITY_PYTHON_PATH,
    RELEASE_MANIFEST_PATH,
)
from scripts.common.release_identity import ReleaseIdentity as _ReleaseIdentity
from scripts.common.release_identity import ReleaseIdentitySnapshot as _ReleaseIdentitySnapshot
from scripts.common.release_identity import snapshot_release_identity
from scripts.common.repository_files import (
    RepositoryInputSnapshot,
    snapshot_repository_inputs,
)
from scripts.common.repository_layout import REPOSITORY_ROOT
from scripts.common.repository_outputs import (
    read_repository_text_file,
    validate_repository_output_path,
    write_repository_text_files,
)
from scripts.release.supply_chain import SUPPLY_CHAIN_LOCK_PATH
from scripts.release.toolchain_identity import build_toolchain_outputs

_APPLICATION_RELEASE_IDENTITY_REF: Final[str] = "application.release"


class _StableInputSnapshot(Protocol):
    """发布同步组合快照中的最小稳定性复核合同。"""

    def require_unchanged(self) -> None:
        """复核该输入仍与构造派生结果时一致。"""


@dataclass(frozen=True, slots=True)
class _KnowledgeBaseReleaseInputSnapshot:
    """持续持有固定知识库合同及其目录父链。"""

    package: _StableInputSnapshot
    parent_chain_guard: Callable[[], None]

    def require_unchanged(self) -> None:
        """复核固定合同及其目录父链。"""

        self.package.require_unchanged()
        self.parent_chain_guard()


@dataclass(frozen=True, slots=True)
class _ToolchainReleaseInputSnapshot:
    """保存工具链只读输入和同步器会原子更新的标准元数据输入。"""

    repository_root: Path
    readonly_inputs: RepositoryInputSnapshot
    synchronized_inputs: RepositoryInputSnapshot
    synchronized_payloads: Mapping[Path, bytes] | None = None

    def bind_outputs(
        self,
        outputs: Mapping[Path, str],
    ) -> _ToolchainReleaseInputSnapshot:
        """把部分生成的标准元数据绑定到本次唯一预期输出字节。"""

        missing = tuple(
            relative_path
            for relative_path in self.synchronized_inputs.paths
            if relative_path not in outputs
        )
        if missing:
            raise RuntimeError(
                "工具链同步输入缺少对应输出: "
                + ", ".join(path.as_posix() for path in missing)
            )
        return _ToolchainReleaseInputSnapshot(
            repository_root=self.repository_root,
            readonly_inputs=self.readonly_inputs,
            synchronized_inputs=self.synchronized_inputs,
            synchronized_payloads=MappingProxyType(
                {
                    relative_path: outputs[relative_path].encode("utf-8")
                    for relative_path in self.synchronized_inputs.paths
                }
            ),
        )

    def require_unchanged(self) -> None:
        """复核只读输入不变，并只放行同步元数据的本次精确目标字节。

        标准元数据在发布前必须保持初始快照；发布后文件身份会因同步器自身的原子替换变化，
        此时只接受本快照的原字节或由同一构造结果绑定的目标字节，不接受第三种内容。
        """

        self.readonly_inputs.require_unchanged()
        try:
            self.synchronized_inputs.require_unchanged()
        except ValueError as initial_error:
            if self.synchronized_payloads is None:
                raise
            current = snapshot_repository_inputs(
                self.repository_root,
                self.synchronized_inputs.paths,
            )
            if current.paths != self.synchronized_inputs.paths:
                raise ValueError("工具链同步元数据在发布期间缺失") from initial_error
            for relative_path in self.synchronized_inputs.paths:
                current_payload = current.payloads[relative_path]
                if current_payload not in (
                    self.synchronized_inputs.payloads[relative_path],
                    self.synchronized_payloads[relative_path],
                ):
                    raise ValueError(
                        "工具链同步元数据出现非本次发布内容: "
                        f"{relative_path.as_posix()}"
                    ) from initial_error
            current.require_unchanged()
        self.readonly_inputs.require_unchanged()


@dataclass(frozen=True, slots=True)
class _ReleaseSyncInputSnapshot:
    """一次发布派生构造持续持有的完整输入组合快照。"""

    release: _ReleaseIdentitySnapshot
    knowledge_base: _KnowledgeBaseReleaseInputSnapshot
    toolchain: _ToolchainReleaseInputSnapshot

    def require_unchanged(self) -> None:
        """统一复核发布、知识库和工具链输入仍与构造结果闭合。"""

        snapshots: tuple[_StableInputSnapshot, ...] = (
            self.release,
            self.knowledge_base,
            self.toolchain,
        )
        for snapshot in snapshots:
            snapshot.require_unchanged()
        for snapshot in reversed(snapshots):
            snapshot.require_unchanged()


def _snapshot_toolchain_inputs(root: Path) -> _ToolchainReleaseInputSnapshot:
    """建立工具链渲染和容器工具链校验会读取的完整文件快照。"""

    toolchain_fields = frozenset({"go", "python"})
    image_specs = tuple(
        spec
        for spec in deployment_image_specs_by_role().values()
        if any(
            binding.toolchain_version_field in toolchain_fields
            for binding in spec.external_base_images
        )
    )
    readonly_paths = tuple(
        sorted(
            {
                SUPPLY_CHAIN_LOCK_PATH,
                *(Path(spec.dockerfile) for spec in image_specs),
                *(Path(spec.dockerignore) for spec in image_specs),
            },
            key=Path.as_posix,
        )
    )
    synchronized_paths = (
        PYPROJECT_PATH,
        BUSINESS_WORKBENCH_PACKAGE_PATH,
        BUSINESS_WORKBENCH_PACKAGE_LOCK_PATH,
    )
    readonly_inputs = snapshot_repository_inputs(root, readonly_paths)
    synchronized_inputs = snapshot_repository_inputs(root, synchronized_paths)
    if readonly_inputs.paths != readonly_paths or synchronized_inputs.paths != synchronized_paths:
        missing = tuple(
            relative_path
            for relative_path in (*readonly_paths, *synchronized_paths)
            if relative_path
            not in {*readonly_inputs.paths, *synchronized_inputs.paths}
        )
        raise FileNotFoundError(
            "工具链同步缺少普通文件输入: "
            + ", ".join(path.as_posix() for path in missing)
        )
    return _ToolchainReleaseInputSnapshot(
        repository_root=root,
        readonly_inputs=readonly_inputs,
        synchronized_inputs=synchronized_inputs,
    )


def _application_release_identity_digest(release_version: str) -> str:
    """按 canonical JSON 字符串摘要应用发布修订。

    参数:
        release_version（str）表示不带 ``v`` 前缀的当前应用版本。

    返回:
        str: 应用发布版本字符串主体的 SHA-256。
    """

    return hashlib.sha256(
        json.dumps(
            release_version,
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
    ).hexdigest()


def render_release_python(identity: _ReleaseIdentity) -> str:
    """生成运行包使用的中立 Python 版本常量。

    参数:
        identity（_ReleaseIdentity）表示当前发布身份。

    返回:
        str: 带完整中文模块说明、类型和稳定导出集合的 Python 源码。
    """

    schema_versions = {
        spec.role: getattr(identity.module_versions, spec.release_field_name) for spec in STORAGE_DATABASE_SPECS
    }
    database_lines = "\n".join(
        (
            f"{spec.schema_constant_name}: Final[int] = {schema_versions[spec.role]}\n"
            f"{spec.namespace_constant_name}: Final[str] = {spec.schema_namespace!r}"
        )
        for spec in STORAGE_DATABASE_SPECS
    )
    database_exports = "\n".join(
        f'    "{name}",'
        for spec in STORAGE_DATABASE_SPECS
        for name in (spec.namespace_constant_name, spec.schema_constant_name)
    )
    release_digest = _application_release_identity_digest(identity.release_version)
    return f'''"""当前制品与跨模块合同版本；{RELEASE_IDENTITY_MARKER}。"""

from typing import Final

APPLICATION_VERSION: Final[str] = {identity.release_version!r}
APPLICATION_RELEASE_IDENTITY_REF: Final[str] = {_APPLICATION_RELEASE_IDENTITY_REF!r}
APPLICATION_RELEASE_IDENTITY_DIGEST: Final[str] = {release_digest!r}
{database_lines}
KNOWLEDGE_BASE_CONTRACT_VERSION: Final[str] = {identity.module_versions.knowledge_base_contract!r}
TOOL_CATALOG_VERSION: Final[str] = {identity.module_versions.tool_catalog!r}

__all__ = [
    "APPLICATION_RELEASE_IDENTITY_DIGEST",
    "APPLICATION_RELEASE_IDENTITY_REF",
    "APPLICATION_VERSION",
{database_exports}
    "KNOWLEDGE_BASE_CONTRACT_VERSION",
    "TOOL_CATALOG_VERSION",
]
'''


def _build_release_outputs_with_snapshot(
    root: Path = REPOSITORY_ROOT,
) -> tuple[dict[Path, str], _ReleaseSyncInputSnapshot]:
    """从同一份可复核输入组合快照构造全部派生文件。

    参数:
        root（Path）表示仓库根；测试可注入隔离目录。

    返回:
        tuple[dict[Path, str], _ReleaseSyncInputSnapshot]: 仓库相对路径到完整期望文本的映射，
        以及必须持续保持闭合的发布、知识库与工具链输入组合快照。

    异常:
        OSError: 清单或现有元数据文件不可读取时原样传播。
        ValueError: 任一输入结构不符合发布身份合同。
        RuntimeError: 实际输出路径与统一生成文件集合不相等。
    """

    release_snapshot = snapshot_release_identity(
        root / RELEASE_MANIFEST_PATH,
        repository_root=root,
    )
    identity = release_snapshot.identity
    knowledge_base_snapshot = _validate_selected_knowledge_base_input(root, identity)
    toolchain_snapshot = _snapshot_toolchain_inputs(root)
    outputs = {
        RELEASE_IDENTITY_PYTHON_PATH: render_release_python(identity),
    }
    outputs.update(build_toolchain_outputs(identity, root))
    if frozenset(outputs) != RELEASE_IDENTITY_OUTPUT_PATHS:
        raise RuntimeError("发布同步器实际输出与统一生成文件集合不一致")
    input_snapshot = _ReleaseSyncInputSnapshot(
        release=release_snapshot,
        knowledge_base=knowledge_base_snapshot,
        toolchain=toolchain_snapshot.bind_outputs(outputs),
    )
    input_snapshot.require_unchanged()
    return outputs, input_snapshot


def _validate_selected_knowledge_base_input(
    root: Path,
    identity: _ReleaseIdentity,
) -> _KnowledgeBaseReleaseInputSnapshot:
    """确认固定知识库合同与发布身份一致，并返回可持续复核的输入快照。

    参数:
        root（Path）表示发布身份与知识库文档所在的可信仓库根。
        identity（_ReleaseIdentity）表示将要写入派生导航的当前发布身份。

    异常:
        ValueError: 固定合同目录不可信、版本不一致或包摘要不完整时抛出。
    """

    from scripts.docs.knowledge_base.documents.filesystem_snapshot import (
        bind_safe_directory_chain,
        require_unchanged_directory_identities,
        snapshot_contract,
    )
    from scripts.docs.knowledge_base.documents.paths import (
        CONTRACT_RELATIVE_PATH,
    )

    version = identity.module_versions.knowledge_base_contract
    contract_root = root / CONTRACT_RELATIVE_PATH
    try:
        parent_bindings = bind_safe_directory_chain(root, CONTRACT_RELATIVE_PATH)
        package = snapshot_contract(
            contract_root,
            strict_contract=True,
            expected_document_version=version,
        )

        def require_parent_chain_unchanged() -> None:
            """复核仓库根到固定合同目录的逐级真实目录身份。"""

            require_unchanged_directory_identities(parent_bindings)

        snapshot = _KnowledgeBaseReleaseInputSnapshot(
            package=package,
            parent_chain_guard=require_parent_chain_unchanged,
        )
        snapshot.require_unchanged()
        return snapshot
    except (OSError, ValueError) as exc:
        raise ValueError(f"固定知识库合同未通过发布身份验证: {version}") from exc


def main(argv: Sequence[str] | None = None) -> int:
    """执行发布身份派生文件写入或一致性检查。

    参数:
        argv（Sequence[str] | None）表示测试可注入参数；为空时读取进程命令行。

    返回:
        int: 全部同步或内容一致时返回零；输入无效、缺失、写入失败或内容不一致时返回一。

    副作用:
        ``--write`` 在同一可恢复多文件事务中发布全部登记产物，并在物化前、提交前和写后复核
        全部构造输入的安全文件身份与精确字节；任一复核失败会回滚全部已发布输出。
        两种模式均向标准输出登记通过、失败或不一致路径。
    """

    parser = argparse.ArgumentParser(description="同步或检查当前发布身份派生文件")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--write", action="store_true", help="写入发布身份派生文件")
    mode.add_argument("--check", action="store_true", help="检查发布身份派生文件一致性")
    arguments = parser.parse_args(argv)
    failures: list[str] = []
    try:
        if arguments.write:
            for relative_path in sorted(
                RELEASE_IDENTITY_OUTPUT_PATHS,
                key=Path.as_posix,
            ):
                validate_repository_output_path(
                    REPOSITORY_ROOT,
                    relative_path,
                )
        outputs, input_snapshot = _build_release_outputs_with_snapshot()
        if arguments.write:
            for relative_path in sorted(outputs, key=Path.as_posix):
                validate_repository_output_path(
                    REPOSITORY_ROOT,
                    relative_path,
                )
            write_repository_text_files(
                REPOSITORY_ROOT,
                tuple(sorted(outputs.items(), key=lambda item: item[0].as_posix())),
                input_guard=input_snapshot.require_unchanged,
            )
        else:
            input_snapshot.require_unchanged()
            failures = [
                relative_path.as_posix()
                for relative_path, expected in outputs.items()
                if read_repository_text_file(
                    REPOSITORY_ROOT,
                    relative_path,
                )
                != expected
            ]
            input_snapshot.require_unchanged()
    except (OSError, ValueError) as exc:
        print_fail("发布身份同步")
        print_detail(str(exc))
        return 1
    if arguments.write:
        print_pass("发布身份派生文件已同步")
        return 0
    if failures:
        print_fail("发布身份派生文件不一致")
        for failure in failures:
            print_detail(failure)
        return 1
    print_pass("发布身份派生文件一致")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
