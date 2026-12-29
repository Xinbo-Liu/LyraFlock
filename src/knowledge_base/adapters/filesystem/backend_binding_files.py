"""后端固定 root 记录的稳定只读 ACL 文件、部署身份及不变输入检测；不执行 probe。"""
from __future__ import annotations

import ast
import hashlib
import io
import json
import os
import re
import stat
import struct
import zipfile
from collections.abc import Mapping
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

from agent_contracts.deployment.knowledge_instance import KnowledgeInstanceResourcesV1
from agent_contracts.deployment.knowledge_network import KnowledgeNetworkPlanV3
from agent_contracts.deployment.runtime_layout import (
    EVALUATION_EXECUTION_UID_V1,
    KNOWLEDGE_APPLICATION_READER_PATH,
    KNOWLEDGE_BINDING_PROBE_PATH,
    KNOWLEDGE_BINDING_RECORD_ROOT_PATH,
    KNOWLEDGE_CANDIDATE_LOCK_PATH,
    KNOWLEDGE_KBCTL_UID_V1,
    RUNTIME_UID,
)
from agent_contracts.knowledge.primitives import decode_canonical_json_object_v1
from host_filesystem.file_identity import same_file_snapshot_v1
from knowledge_base.adapters.embedding_instance import instance_digest_v1, pinned_instance_v1
from knowledge_base.adapters.execution.deployment_paths import (
    PRODUCTION_DEPLOYMENT_PATHS_V1,
    DeploymentPathsV1,
    bind_deployment_input_digest_v1,
)
from knowledge_base.adapters.filesystem.version_baseline import KnowledgeContractBaselineResolverV1
from knowledge_base.domain.foundation.version import KnowledgeContractBaselineV1
from knowledge_base.domain.governance.binding_identity import binding_candidate_input_digest_v1

_RECORDS = Path(KNOWLEDGE_BINDING_RECORD_ROOT_PATH)
_PROBE = Path(KNOWLEDGE_BINDING_PROBE_PATH)
QUERY_DEPLOYMENT_RECORD_FILENAME_V1 = "query-deployment-identity.json"
_CANDIDATE = Path(KNOWLEDGE_CANDIDATE_LOCK_PATH)
_APPLICATION_READER = Path(KNOWLEDGE_APPLICATION_READER_PATH)


@dataclass(frozen=True, slots=True)
class BindingProbeArtifactIdentityV1:
    """从已安装探针读取当前提交与实例标识。"""

    source_commit: str
    approved_test_root: str | None
    run_ref: str | None
    instance_resources: KnowledgeInstanceResourcesV1 | None = None


class BackendBindingInstallationV1(NamedTuple):
    """同一次读取的候选、宿主探针和安装证据。隔离部署同时绑定记录目录身份。"""

    baseline: KnowledgeContractBaselineV1
    document: Mapping[str, object]
    source_commit: str
    probe: bytes
    probe_digest: str
    deployment: Mapping[str, object] | None
    records_identity: Mapping[str, object] | None

    @property
    def runtime_identity(self) -> tuple[KnowledgeContractBaselineV1, str, str, str | None]:
        """标识查询与离线评测本次观察的安装和隔离部署。"""
        deployment_digest = binding_candidate_input_digest_v1(self.deployment) if self.deployment is not None else None
        return self.baseline, self.source_commit, self.probe_digest, deployment_digest


def backend_binding_metadata_v1(paths: tuple[Path, ...]) -> tuple[tuple[object, ...], ...]:
    """检测已经完整验证过的文件和祖先是否改变；没有初次字节核验时不能据此认定有效。

    文件 ctime 包含同长度写入与 ACL 变化；祖先只比较位置、类型和权限，避免无关兄弟文件使读取失效。
    固定路径来自安装读者，不接受业务请求，也不扫描目录。
    """
    result: list[tuple[object, ...]] = []
    parents: set[Path] = set()
    for path in paths:
        value = os.stat(path, follow_symlinks=False)
        result.append((str(path), value.st_dev, value.st_ino, value.st_mode, value.st_uid, value.st_gid,
                       value.st_nlink, value.st_size, value.st_mtime_ns, value.st_ctime_ns))
        parents.update(path.parents)
    for path in sorted(parents):
        value = os.stat(path, follow_symlinks=False)
        result.append((str(path), *_directory_identity_v1(value)))
    return tuple(result)


def _directory_identity_v1(value: os.stat_result) -> tuple[int, int, int, int, int]:
    """投影目录绑定的设备、inode、类型权限及所有者；兄弟项引起的大小、链接数和时间变化不属于身份。"""
    return value.st_dev, value.st_ino, value.st_mode, value.st_uid, value.st_gid


def _read_application_reader_v1(paths: DeploymentPathsV1) -> tuple[int, KnowledgeNetworkPlanV3]:
    """稳定读取读者 UID 和合法网络；用于 probe ACL 的初始检查不自行推定安装身份。"""
    if paths.approved_root is None:
        raw, _ = read_backend_binding_file_v1(_APPLICATION_READER, mode=0o444, maximum=1024)
    else:
        from host_filesystem.trusted_posix_path import read_trusted_root_regular_v1

        raw = read_trusted_root_regular_v1(paths.host_path(_APPLICATION_READER), mode=0o444,
                                         maximum_bytes=1024, approved_root=paths.approved_root)
    value = decode_canonical_json_object_v1(raw, field_name="application_reader")
    uid = value.get("application_uid")
    network_plan = KnowledgeNetworkPlanV3.from_object(value.get("network_plan"))
    registered_plan = paths.instance_resources.network_plan if paths.instance_resources is not None else None
    if (set(value) != {"schema_version", "network_plan", "application_uid"}
            or type(value["schema_version"]) is not int or value["schema_version"] != 2
            or type(uid) is not int or not 1000 <= uid <= 65533 or uid == EVALUATION_EXECUTION_UID_V1
            or (registered_plan is not None and network_plan != registered_plan)
            or os.geteuid() not in {0, EVALUATION_EXECUTION_UID_V1, uid}):
        raise ValueError("application reader installation invalid")
    return uid, network_plan


def read_application_reader_uid_v1(
    paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
    *,
    expected_network_plan: KnowledgeNetworkPlanV3 | None = None,
) -> int:
    """核已登记实例或显式预期网络后返回读者 UID；不以网络声明授予业务权限。"""
    uid, network_plan = _read_application_reader_v1(paths)
    expected = paths.service_endpoints.network_plan if expected_network_plan is None else expected_network_plan
    if network_plan != expected:
        raise ValueError("application reader installation invalid")
    return uid


def _mapping(value: object) -> Mapping[str, object]:
    """记录缺字段或类型不符一律中断，不能推导缺失的通过事实。"""
    if not isinstance(value, dict):
        raise ValueError("query verification object invalid")
    return value


def require_backend_binding_acl_v1(descriptor: int, *, access: int, application_uid: int | None = None) -> None:
    """核对应用读者和离线评测账户的精确 POSIX ACL。

    参数:
        descriptor（int）表示调用方已经打开并仍持有的实际文件句柄；不重新解析调用方路径。
        access（int）表示两类读者的有效权限；只允许 1 遍历或 4 只读，必须同时满足原 mode mask。
        application_uid（int | None）仅由已核安装配置提供；省略时读取当前固定挂载。
    """
    mode = stat.S_IMODE(os.fstat(descriptor).st_mode)
    if access not in {1, 4} or mode & 0o022 or access & ((mode >> 3) & 7) != access:
        raise ValueError("query verification ACL mode invalid")
    uid = _read_application_reader_v1(PRODUCTION_DEPLOYMENT_PATHS_V1)[0] if application_uid is None else application_uid
    if os.getxattr(descriptor, "system.posix_acl_access") != _backend_acl_bytes_v1(mode, access, application_uid=uid):
        raise ValueError("query verification ACL subject invalid")


def _backend_acl_bytes_v1(mode: int, access: int, *, application_uid: int = RUNTIME_UID) -> bytes:
    """保留 root/组/其他权限，只授安装时选定的应用读者与离线评测账户只读或遍历。"""
    if (type(application_uid) is not int or not 1000 <= application_uid <= 65533
            or application_uid == EVALUATION_EXECUTION_UID_V1):
        raise ValueError("application reader uid invalid")
    return _reader_acl_bytes_v1(mode, access, reader_uids=(application_uid, EVALUATION_EXECUTION_UID_V1))


def canonical_root_reader_acl_bytes_v1(*, application_uid: int = RUNTIME_UID) -> bytes:
    """正文根对应用、离线评测和控制账户授予遍历权限。"""
    readers = (application_uid, EVALUATION_EXECUTION_UID_V1, KNOWLEDGE_KBCTL_UID_V1)
    return _reader_acl_bytes_v1(0o750, 1, reader_uids=readers)


def _reader_acl_bytes_v1(mode: int, access: int, *, reader_uids: tuple[int, ...]) -> bytes:
    """编码安装方已明确选择的只读身份，不添加组、其他用户或写权限。"""
    if (access not in {1, 4} or not reader_uids or len(set(reader_uids)) != len(reader_uids)
            or any(type(uid) is not int or not 1000 <= uid <= 65533 for uid in reader_uids)):
        raise ValueError("reader ACL identity invalid")
    undefined = 0xFFFFFFFF
    entries = ((1, (mode >> 6) & 7, undefined),
               *((2, access, uid) for uid in sorted(reader_uids)),
               (4, (mode >> 3) & 7, undefined), (16, (mode >> 3) & 7, undefined), (32, mode & 7, undefined))
    return struct.pack("<I", 2) + b"".join(struct.pack("<HHI", *entry) for entry in entries)


def set_backend_record_acl_v1(descriptor: int, *, application_uid: int = RUNTIME_UID) -> None:
    """对发布前 root:root 0440 单链接原记录授予两个安装读者只读 ACL，并回读核对。

    参数:
        descriptor（int）表示调用方已经打开并仍持有的实际文件句柄；不重新解析调用方路径。
        application_uid（int）表示安装声明中的应用账户，默认使用容器应用 UID。
    """
    metadata = os.fstat(descriptor)
    if (not stat.S_ISREG(metadata.st_mode) or (metadata.st_uid, metadata.st_gid) != (0, 0)
            or stat.S_IMODE(metadata.st_mode) != 0o440 or metadata.st_nlink != 1):
        raise ValueError("backend binding record publication identity invalid")
    os.setxattr(descriptor, "system.posix_acl_access", _backend_acl_bytes_v1(0o440, 4, application_uid=application_uid))
    require_backend_binding_acl_v1(descriptor, access=4, application_uid=application_uid)


def read_backend_binding_file_v1(
    path: Path, *, mode: int, maximum: int, acl_access: int | None = None,
) -> tuple[bytes, os.stat_result]:
    """固定挂载内稳定 openat 读取；O_PATH 目录仅需已登记的遍历权限。

    祖先按与元数据检测相同的目录身份投影复核，不依赖无关兄弟项；叶文件仍比较完整稳定快照。

    参数:
        path（Path）表示组合根选定的固定绝对文件位置，禁止业务请求传入其他目录。
        mode（int）表示该类固定文件登记的精确权限位，任何不一致均拒绝。
        maximum（int）表示同次稳定读取允许的最大字节数，超限不会返回截断内容。
        acl_access（int | None）表示需要独立核对的固定 UID 权限；为空时只核原文件及目录身份，不推断 ACL 已安装。

    返回:
        tuple[bytes, os.stat_result]: 通过文件、祖先和挂载稳定性检查的原字节及父目录实际 stat 身份。
    """
    if os.name != "posix" or not path.is_absolute():
        raise ValueError("query verification requires Linux")
    with ExitStack() as cleanup:
        descriptor = os.open("/", os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        cleanup.callback(os.close, descriptor)
        directories: list[tuple[int, str, int, os.stat_result, int]] = []
        for part in path.parts[1:-1]:
            child = os.open(part, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=descriptor)
            cleanup.callback(os.close, child)
            snapshot = os.fstat(child)
            if (
                not stat.S_ISDIR(snapshot.st_mode)
                or snapshot.st_uid != 0
                or snapshot.st_gid != 0
                or stat.S_IMODE(snapshot.st_mode) & 0o022
            ):
                raise ValueError("query verification ancestor invalid")
            directories.append((descriptor, part, child, snapshot, _mount(child)))
            descriptor = child
        parent_snapshot = os.fstat(descriptor)
        # 先非阻塞取得叶句柄，避免 FIFO 在普通文件身份核验前等待写端。
        file = os.open(
            path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, dir_fd=descriptor,
        )
        cleanup.callback(os.close, file)
        before = os.fstat(file)
        if (
            not stat.S_ISREG(before.st_mode)
            or before.st_uid != 0
            or before.st_gid != 0
            or stat.S_IMODE(before.st_mode) != mode
            or before.st_nlink != 1
            or not 0 < before.st_size <= maximum
        ):
            raise ValueError("query verification file invalid")
        mount = _mount(file)
        if path.parent == _RECORDS and mount != _mount(descriptor):
            raise ValueError("query verification record mount jump")
        if acl_access is not None:
            require_backend_binding_acl_v1(file, access=acl_access)
        chunks: list[bytes] = []
        remaining = before.st_size + 1
        while remaining:
            block = os.read(file, min(remaining, 65_536))
            if not block:
                break
            chunks.append(block)
            remaining -= len(block)
        payload = b"".join(chunks)
        if (
            len(payload) != before.st_size
            or _mount(file) != mount
            or not same_file_snapshot_v1(before, os.fstat(file))
            or not same_file_snapshot_v1(before, os.stat(path.name, dir_fd=descriptor, follow_symlinks=False))
        ):
            raise ValueError("query verification file changed")
        for parent, name, child, snapshot, directory_mount in directories:
            identity = _directory_identity_v1(snapshot)
            if (
                _mount(child) != directory_mount
                or identity != _directory_identity_v1(os.fstat(child))
                or identity != _directory_identity_v1(os.stat(name, dir_fd=parent, follow_symlinks=False))
            ):
                raise ValueError("query verification directory changed")
        return payload, parent_snapshot


def _mount(descriptor: int) -> int:
    """复核当前已打开文件的实际挂载身份，不依赖可被重新解析的正文路径。"""
    with open(f"/proc/self/fdinfo/{descriptor}", encoding="ascii") as source:
        lines = source.read(4096).splitlines()
    matches = [line.split(":", 1)[1].strip() for line in lines if line.startswith("mnt_id:")]
    if len(matches) != 1 or not matches[0].isdigit():
        raise ValueError("query verification mount unavailable")
    return int(matches[0])


def probe_binding_artifact_identity_v1(payload: bytes) -> BindingProbeArtifactIdentityV1:
    """只静态读取冻结 zipapp 的字面常量，绝不 import 或执行宿主入口。

    参数:
        payload（bytes）表示稳定读取的实际 probe 单文件制品字节，只作静态身份解析，绝不执行。

    返回:
        BindingProbeArtifactIdentityV1: 源码提交与可选隔离参数，不授予目录能力。
    """
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        if len(archive.namelist()) != len(set(archive.namelist())):
            raise ValueError("query probe duplicate member")
        identity = ast.parse(archive.read("knowledge_base/adapters/governance/_binding_probe_build_identity.py"))
        constants = {
            node.targets[0].id: ast.literal_eval(node.value)
            for node in identity.body
            if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name)
        }
        source = constants.get("SOURCE_COMMIT")
        if not isinstance(source, str) or re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", source) is None:
            raise ValueError("query probe source identity missing")
        main = ast.parse(archive.read("__main__.py"))
        calls = [
            node
            for node in ast.walk(main)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "main"
        ]
        if len(calls) != 1 or calls[0].args:
            raise ValueError("query probe bootstrap invalid")
        values = {item.arg: ast.literal_eval(item.value) for item in calls[0].keywords}
        if not values:
            return BindingProbeArtifactIdentityV1(source, None, None)
        if (set(values) != {"approved_test_root", "run_ref", "instance_resources"}
                or any(not isinstance(values[key], str) for key in ("approved_test_root", "run_ref"))):
            raise ValueError("query probe bootstrap invalid")
        return BindingProbeArtifactIdentityV1(
            source,
            str(values["approved_test_root"]),
            str(values["run_ref"]),
            KnowledgeInstanceResourcesV1.from_object(values["instance_resources"]),
        )


def read_backend_binding_installation_v1(
    resolver: KnowledgeContractBaselineResolverV1,
) -> BackendBindingInstallationV1:
    """核对候选锁、宿主探针，以及隔离实例由 root 发布的安装与记录目录身份。"""
    baseline = resolver.resolve()
    raw, _ = read_backend_binding_file_v1(_CANDIDATE, mode=0o444, maximum=1_048_576)
    if "sha256:" + hashlib.sha256(raw).hexdigest() != baseline.candidate_lock_digest:
        raise ValueError("query candidate identity changed")
    document = _mapping(json.loads(raw))
    probe, _ = read_backend_binding_file_v1(_PROBE, mode=0o750, maximum=16_777_216, acl_access=4)
    probe_digest = "sha256:" + hashlib.sha256(probe).hexdigest()
    identity = probe_binding_artifact_identity_v1(probe)
    if identity.approved_test_root is not None:
        if identity.instance_resources is None:
            raise ValueError("query deployment bootstrap mismatch")
        expected_network_plan = identity.instance_resources.network_plan
    else:
        expected_network_plan = PRODUCTION_DEPLOYMENT_PATHS_V1.service_endpoints.network_plan
    # 探针可读后，再核对声明中的读者 UID 和网络是否属于同一安装。
    reader_uid = read_application_reader_uid_v1(expected_network_plan=expected_network_plan)
    deployment: Mapping[str, object] | None = None
    records_identity: Mapping[str, object] | None = None
    if identity.approved_test_root is not None:
        install_raw, observed = read_backend_binding_file_v1(
            _RECORDS / QUERY_DEPLOYMENT_RECORD_FILENAME_V1, mode=0o440, maximum=8192, acl_access=4,
        )
        install = decode_canonical_json_object_v1(install_raw, field_name="query_deployment_identity")
        if (
            set(install) != {
                "schema_version", "deployment_identity", "provider_entrypoint_sha256",
                "embedding_instance_digest", "binding_records_directory",
            }
            or install["embedding_instance_digest"] != instance_digest_v1(pinned_instance_v1())
            or type(install["schema_version"]) is not int
            or install["schema_version"] != 1
            or install["provider_entrypoint_sha256"] != probe_digest
        ):
            raise ValueError("query deployment installation replaced")
        deployment = _mapping(install["deployment_identity"])
        if (
            deployment.get("approved_test_root") != identity.approved_test_root
            or deployment.get("run_root") != f"{identity.approved_test_root}/runs/{identity.run_ref}"
            or identity.instance_resources is None
            or deployment.get("instance_resources") != identity.instance_resources.to_json_object()
        ):
            raise ValueError("query deployment bootstrap mismatch")
        records_identity = _mapping(install["binding_records_directory"])
        if records_identity != {"device": observed.st_dev, "inode": observed.st_ino}:
            raise ValueError("query record directory mismatch")
    if deployment is not None:
        # 只验摘要事实闭集，不能从该 JSON 构造 DeploymentPaths 的活目录能力。
        bind_deployment_input_digest_v1(baseline.candidate_lock_digest, deployment)
    elif reader_uid != RUNTIME_UID:
        raise ValueError("production application reader must use the fixed production role")
    return BackendBindingInstallationV1(
        baseline, document, identity.source_commit,
        probe, probe_digest, deployment, records_identity,
    )
