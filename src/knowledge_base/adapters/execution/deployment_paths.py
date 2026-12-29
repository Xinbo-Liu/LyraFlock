"""把部署方预先批准的隔离根绑定到既有宿主路径；不改变容器目标或业务权限。"""

from __future__ import annotations

import hashlib
import os
import stat
from collections.abc import Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Final

from agent_contracts.deployment.knowledge_instance import KnowledgeInstanceResourcesV1
from agent_contracts.deployment.runtime_layout import (
    KNOWLEDGE_ISOLATED_HOST_PREFIX_MAPPINGS_V1,
    KNOWLEDGE_OPERATOR_GID_V1,
    KNOWLEDGE_OPERATOR_GROUP_NAME_V1,
)
from agent_contracts.foundation.strict_json import loads_strict_json
from agent_contracts.knowledge.primitives import canonical_json_bytes_v1, require_uuidv7_v1
from host_filesystem.trusted_posix_path import (
    ApprovedIsolatedRootV1,
    TrustedRootDirectoryV1,
    open_approved_isolated_root_v1,
    open_trusted_root_parent_v1,
    read_trusted_root_regular_v1,
    verify_approved_isolated_root_v1,
    verify_trusted_root_directory_v1,
)
from knowledge_base.domain.execution.service_endpoints import (
    KnowledgeServiceEndpointProfileV1,
    KnowledgeServiceEndpointsV1,
)
from knowledge_base.domain.foundation.canonical import is_sha256_v1


def bind_deployment_input_digest_v1(frozen_input_digest: str, identity: Mapping[str, object] | None) -> str:
    """复用宿主原有输入摘要算法；只核事实闭集，不从 JSON 恢复或授予根目录能力。

    参数:
        frozen_input_digest（str）表示原冻结输入的规范 SHA-256 文本。
        identity（Mapping[str, object] | None）表示从宿主目录能力导出的隔离身份；生产为 None。

    返回:
        str: 生产原摘要，或绑定精确隔离根事实与映射后的规范摘要。
    """
    if not is_sha256_v1(frozen_input_digest):
        raise ValueError("部署输入摘要无效")
    if identity is None:
        return frozen_input_digest
    if set(identity) != {
        "environment_code",
        "approved_test_root",
        "run_root",
        "approved_root_device",
        "approved_root_inode",
        "run_root_device",
        "run_root_inode",
        "host_prefix_mappings",
        "instance_resources",
    }:
        raise ValueError("部署身份字段无效")
    approved, run = identity["approved_test_root"], identity["run_root"]
    if not isinstance(approved, str) or not isinstance(run, str):
        raise ValueError("部署身份根无效")
    approved_path, run_path = PurePosixPath(approved), PurePosixPath(run)
    if (
        approved_path.as_posix() != approved
        or not approved_path.is_absolute() or len(approved_path.parts) < 2 or ".." in approved_path.parts
        or approved_path.parts[:2] == ("/", "tmp") and len(approved_path.parts) != 3
        or approved_path.name in {"", ".", ".."}
        or run_path.as_posix() != run
        or run_path.parent != approved_path / "runs"
        or identity["environment_code"] != "isolated_test"
    ):
        raise ValueError("部署身份根关系无效")
    require_uuidv7_v1(run_path.name, field_name="run_ref")
    resources = KnowledgeInstanceResourcesV1.from_object(identity["instance_resources"])
    for field in ("approved_root_device", "approved_root_inode", "run_root_device", "run_root_inode"):
        number = identity[field]
        if type(number) is not int or not 0 <= number <= 9_007_199_254_740_991:
            raise ValueError("部署身份 inode 无效")
    if identity["host_prefix_mappings"] != {
        str(prefix): target.as_posix() for prefix, target in resources.host_prefix_mappings(run_path).items()
    }:
        raise ValueError("部署前缀映射无效")
    return (
        "sha256:"
        + hashlib.sha256(
            canonical_json_bytes_v1(
                {
                    "frozen_input_digest": frozen_input_digest,
                    **identity,
                }
            )
        ).hexdigest()
    )


@dataclass(frozen=True, slots=True)
class DeploymentPathsV1:
    """生产保持固定路径；隔离实例必须持有仍然打开的批准根能力和本次运行引用。"""

    approved_root: ApprovedIsolatedRootV1 | None = None
    run_ref: str | None = None
    run_directory: TrustedRootDirectoryV1 | None = None
    instance_resources: KnowledgeInstanceResourcesV1 | None = None

    def __post_init__(self) -> None:
        """拒绝不完整绑定；任务参数不能构造新的任意目录映射。"""

        if self.approved_root is None:
            if self.run_ref is not None or self.run_directory is not None:
                raise ValueError("生产路径不接受测试运行引用")
            return
        if not isinstance(self.approved_root, ApprovedIsolatedRootV1) or not isinstance(
            self.run_directory,
            TrustedRootDirectoryV1,
        ):
            raise ValueError("隔离路径缺少已打开的批准根")
        if not isinstance(self.instance_resources, KnowledgeInstanceResourcesV1):
            raise ValueError("部署缺少已登记的实例资源")
        require_uuidv7_v1(self.run_ref, field_name="run_ref")
        approved_bindings = self.approved_root.directory.bindings
        run_bindings = self.run_directory.bindings
        if run_bindings[: len(approved_bindings)] != approved_bindings or tuple(
            binding.name for binding in run_bindings[len(approved_bindings) :]
        ) != ("runs", self.run_ref):
            raise ValueError("运行目录句柄不属于批准根下的本次运行")
        self.require_unchanged()

    @property
    def service_endpoints(self) -> KnowledgeServiceEndpointsV1:
        """从安装记录选择地址方案和物理网络；目录结构不决定端点。"""
        self.require_unchanged()
        resources = self.instance_resources
        if resources is None:
            return KnowledgeServiceEndpointsV1(KnowledgeServiceEndpointProfileV1.PRODUCTION)
        return KnowledgeServiceEndpointsV1.from_instance(resources)

    def systemd_unit(self, logical_unit: str) -> str:
        """任务、查询和维护从同一记录定位单元，禁止按全局前缀枚举其他实例。"""
        return self.instance_resources.unit(logical_unit) if self.instance_resources is not None else logical_unit

    @property
    def operator_group(self) -> str:
        """返回本实例受管操作者组，应用账号不能因另一实例的组成员关系取得授权。"""
        return self.instance_resources.operator_group if self.instance_resources else KNOWLEDGE_OPERATOR_GROUP_NAME_V1

    @property
    def operator_gid(self) -> int:
        """操作者组数字身份与安装记录共同核验，不能仅按可重命名的组名授权。"""
        return self.instance_resources.operator_gid if self.instance_resources else KNOWLEDGE_OPERATOR_GID_V1

    @property
    def run_root(self) -> Path | None:
        """返回本次隔离运行根；生产实例没有可选根。

        返回:
            Path | None: 批准根下的固定运行路径；生产为 None。
        """

        if self.approved_root is None:
            return None
        return self.approved_root.path / "runs" / str(self.run_ref)

    def require_unchanged(self) -> None:
        """复核批准目录仍绑定同一稳定父链和打开句柄。"""

        if self.approved_root is not None:
            verify_approved_isolated_root_v1(self.approved_root)
            assert self.run_directory is not None
            verify_trusted_root_directory_v1(self.run_directory)

    def host_path(self, path: Path) -> Path:
        """仅按完整组件前缀映射合同宿主路径；其他系统只读路径保持原值。

        参数:
            path（Path）表示部署提供的合同 POSIX 路径或原生绝对路径，不接受业务请求拼接路径。

        返回:
            Path: 按登记前缀映射的宿主来源，或未参与映射的原固定路径。
        """

        if not isinstance(path, Path):
            raise ValueError("部署路径必须是 Path")
        source = PurePosixPath(path.as_posix())
        if not (source.is_absolute() or path.is_absolute()) or ".." in source.parts or "\\" in path.as_posix():
            raise ValueError("部署路径必须是规范绝对路径")
        self.require_unchanged()
        root = self.run_root
        if self.instance_resources is not None and source.is_absolute():
            return Path(self.instance_resources.host_path(source) if root is None else
                        self.instance_resources.isolated_host_path(source, root))
        if root is None:
            return path
        for prefix, relative in KNOWLEDGE_ISOLATED_HOST_PREFIX_MAPPINGS_V1:
            if source.is_relative_to(prefix):
                return root / relative / source.relative_to(prefix)
        return path

    def bind_input_digest(self, frozen_input_digest: str) -> str:
        """把隔离根和实际映射并入既有 resolved_input_digest，生产输入摘要保持原值。

        参数:
            frozen_input_digest（str）表示原冻结输入的规范 SHA-256 文本。

        返回:
            str: 当前环境唯一解析输入摘要。
        """

        return bind_deployment_input_digest_v1(frozen_input_digest, self.input_identity())

    def input_identity(self) -> Mapping[str, object] | None:
        """从仍打开的根能力导出原摘要输入事实；数据对象不具备任何目录访问能力。

        返回:
            Mapping[str, object] | None: 隔离根的精确身份及路径映射；生产为 None。
        """
        self.require_unchanged()
        root = self.run_root
        if root is None:
            return None
        assert self.approved_root is not None and self.run_directory is not None
        assert self.instance_resources is not None
        mappings = self.instance_resources.host_prefix_mappings(root)
        return {
            "instance_resources": self.instance_resources.to_json_object(),
            "environment_code": "isolated_test",
            "approved_test_root": self.approved_root.path.as_posix(),
            "run_root": root.as_posix(),
            "approved_root_device": self.approved_root.directory.bindings[-1].snapshot.st_dev,
            "approved_root_inode": self.approved_root.directory.bindings[-1].snapshot.st_ino,
            "run_root_device": self.run_directory.bindings[-1].snapshot.st_dev,
            "run_root_inode": self.run_directory.bindings[-1].snapshot.st_ino,
            "host_prefix_mappings": {
                str(prefix): target.as_posix()
                for prefix, target in mappings.items()
            },
        }

    @contextmanager
    def open_host_parent(
        self,
        path: Path,
        *,
        parent_owner_pairs: frozenset[tuple[int, int]] | None = None,
    ) -> Iterator[tuple[int, str]]:
        """从本次运行根句柄逐层取得写入父目录，允许既有服务组但禁止组和其他用户写。

        参数:
            path（Path）表示固定 profile 已解析的本次运行文件或目录；不接受运行根外的路径。
            parent_owner_pairs（frozenset[tuple[int, int]] | None）仅允许最终父层使用 profile 已核定的 UID/GID；
                省略时全部父层必须属于 root。其他祖先始终受 root 管理，服务目录不会成为新批准根。

        产出:
            tuple[int, str]: 调用期间有效的父目录描述符和精确叶名，退出前复核全部名字绑定。
                父绑定缺失是完整性失败，叶缺失由调用者判定。
        """

        opened: list[tuple[int, str, int, os.stat_result]] = []
        try:
            try:
                self.require_unchanged()
                root = self.run_root
                if root is None or self.run_directory is None:
                    raise ValueError("稳定运行父目录只用于已批准隔离部署")
                relative = self.host_path(path).relative_to(root)
                if not relative.parts:
                    raise ValueError("部署文件不得指向运行根")
                descriptor = self.run_directory.descriptor
                parents = relative.parts[:-1]
                for index, part in enumerate(parents):
                    named = os.stat(part, dir_fd=descriptor, follow_symlinks=False)
                    child = os.open(
                        part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=descriptor,
                    )
                    try:
                        snapshot = os.fstat(child)
                    except BaseException:
                        os.close(child)
                        raise
                    opened.append((descriptor, part, child, snapshot))
                    if (
                        not os.path.samestat(named, snapshot)
                        or not stat.S_ISDIR(snapshot.st_mode)
                        or (
                            (snapshot.st_uid, snapshot.st_gid) not in parent_owner_pairs
                            if parent_owner_pairs is not None and index == len(parents) - 1
                            else snapshot.st_uid != 0
                        )
                        or snapshot.st_mode & 0o022
                    ):
                        raise OSError("隔离运行父目录身份无效")
                    descriptor = child
            except FileNotFoundError as error:
                raise OSError("隔离运行父目录在操作前缺失") from error
            try:
                yield descriptor, relative.name
            finally:
                try:
                    self.require_unchanged()
                    for parent, name, child, snapshot in opened:
                        current = os.fstat(child)
                        named = os.stat(name, dir_fd=parent, follow_symlinks=False)
                        if (
                            not os.path.samestat(snapshot, current)
                            or not os.path.samestat(current, named)
                            or (current.st_uid, current.st_gid, current.st_mode)
                            != (snapshot.st_uid, snapshot.st_gid, snapshot.st_mode)
                            or (named.st_uid, named.st_gid, named.st_mode)
                            != (snapshot.st_uid, snapshot.st_gid, snapshot.st_mode)
                        ):
                            raise OSError("隔离运行父目录在操作期间变化")
                except FileNotFoundError as error:
                    raise OSError("隔离运行父目录在操作期间缺失") from error
        finally:
            for _, _, child, _ in reversed(opened):
                with suppress(OSError):
                    os.close(child)


PRODUCTION_DEPLOYMENT_PATHS_V1: Final = DeploymentPathsV1()


@contextmanager
def bind_isolated_deployment_paths_v1(
    *, approved_test_root: Path, run_ref: str, instance_resources: KnowledgeInstanceResourcesV1 | None = None,
) -> Iterator[DeploymentPathsV1]:
    """在部署装配生命周期内持续持有批准根与本次运行目录，退出后能力不再可用。

    参数:
        approved_test_root（Path）表示启动前明确批准的持久目录，或 `/tmp` 直接子目录；实际祖先均按原权限读取。
        run_ref（str）表示已有运行身份；目录必须已经存在且归 root 管理，函数不创建部署状态。

    产出:
        DeploymentPathsV1: 只在上下文内交付持有有效稳定目录句柄的部署能力。
    """

    with open_approved_isolated_root_v1(approved_test_root) as approved:
        require_uuidv7_v1(run_ref, field_name="run_ref")
        if instance_resources is None:
            raw = read_trusted_root_regular_v1(
                approved_test_root / "service-installation.json",
                mode=0o600,
                maximum_bytes=32768,
                approved_root=approved,
            )
            record = loads_strict_json(raw.decode("utf-8"))
            if (not isinstance(record, dict) or record.get("isolated_root") != str(approved_test_root)
                    or record.get("run_ref") != run_ref):
                raise ValueError("knowledge_instance_installation_binding_invalid")
            instance_resources = KnowledgeInstanceResourcesV1.from_object(record.get("instance_resources"))
        run_root = approved.path / "runs" / run_ref
        with open_trusted_root_parent_v1(run_root / "sentinel", approved_root=approved) as (directory, _):
            paths = DeploymentPathsV1(
                approved_root=approved, run_ref=run_ref, run_directory=directory, instance_resources=instance_resources,
            )
            yield paths
            paths.require_unchanged()
