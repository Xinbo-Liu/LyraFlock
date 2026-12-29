"""核验知识库安装身份、查询挂载来源、读取 ACL 和当前数据库访问策略，形成可冻结的宿主事实。

查询映射只描述已有安装的读取能力；本模块不创建目录、不更改授权，也不装配查询资源。
"""

from __future__ import annotations

import hashlib
import os
import re
import stat
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from agent_contracts.deployment.container_application import ContainerApplicationRuntimeBindingV4
from agent_contracts.deployment.knowledge_instance import KnowledgeInstanceResourcesV1
from agent_contracts.deployment.knowledge_query import KNOWLEDGE_QUERY_SECRET_NAMES
from agent_contracts.deployment.runtime_layout import (
    KNOWLEDGE_APPLICATION_READER_PATH,
    KNOWLEDGE_BINDING_PROBE_PATH,
    KNOWLEDGE_BINDING_RECORD_ROOT_PATH,
    KNOWLEDGE_CANDIDATE_LOCK_PATH,
    KNOWLEDGE_CANONICAL_ROOT_PATH,
    KNOWLEDGE_CONFIG_ROOT_PATH,
    KNOWLEDGE_DATA_ROOT_PATH,
    KNOWLEDGE_EMBEDDING_INSTANCE_PATH,
    KNOWLEDGE_QUERY_READER_MOUNTS_PATH,
    KNOWLEDGE_STORAGE_CAPACITY_PATH,
    KNOWLEDGE_VERSION_MANIFEST_SOURCE_PATH,
    RUNTIME_UID,
)
from agent_contracts.foundation.strict_json import loads_strict_json
from agent_contracts.knowledge.primitives import decode_canonical_json_object_v1, require_uuidv7_v1
from host_filesystem.file_identity import read_posix_access_acl_v1, same_single_link_regular_file_v1
from host_filesystem.trusted_posix_path import (
    digest_trusted_root_executable_v1,
    open_trusted_root_parent_v1,
    read_trusted_root_regular_v1,
)
from knowledge_base.adapters.embedding_instance import deployment_record_v1, effective_candidate_v1
from knowledge_base.adapters.execution.deployment_paths import DeploymentPathsV1, bind_isolated_deployment_paths_v1
from knowledge_base.adapters.execution.storage_capacity import read_installed_capacity_profile_v1
from knowledge_base.adapters.filesystem.backend_binding_files import (
    _backend_acl_bytes_v1,
    canonical_root_reader_acl_bytes_v1,
    probe_binding_artifact_identity_v1,
    read_application_reader_uid_v1,
)
from knowledge_base.adapters.filesystem.query_verification import query_deployment_identity_bytes_v1
from knowledge_base.adapters.filesystem.version_baseline import KnowledgeContractBaselineResolverV1
from knowledge_base.adapters.postgres.credentials import _decode_connection_file
from knowledge_base.adapters.postgres.init_profile import postgres_hba_policy_bytes_v1
from knowledge_base.adapters.qdrant.protocol import MAXIMUM_SECRET_BYTES
from knowledge_base.adapters.query.tokenizer_runtime_binding import tokenizer_binding_from_candidate_v1


def query_reader_mount_sources_v1(candidate: object, paths: DeploymentPathsV1) -> dict[str, str]:
    """从候选推导资料查询所需映射，不把模型生成配置作为检索前置。"""
    try:
        if not isinstance(candidate, dict):
            raise ValueError
        fixed = effective_candidate_v1(candidate, paths=paths)["fixed_policies"]
        timezone_target = Path(fixed["import_package_processing"]["tzdb"]["runtime_wheel_path"])
        worker_mounts = fixed["deployment"]["services"]["kb-import-build-worker"]["mounts"]
        tokenizers = [item for item in worker_mounts if item["mount_code"] == "embedding_tokenizer_model"]
        if len(tokenizers) != 1:
            raise ValueError
        tokenizer = tokenizers[0]
        targets = (
            timezone_target, Path(KNOWLEDGE_BINDING_RECORD_ROOT_PATH),
            Path(KNOWLEDGE_CANONICAL_ROOT_PATH), Path(KNOWLEDGE_BINDING_PROBE_PATH),
        )
        mounts = {str(target): str(paths.host_path(target)) for target in targets}
        mounts[tokenizer["container_target"]] = str(paths.host_path(Path(tokenizer["host_source"])))
        if len(mounts) != 5:
            raise ValueError
        return mounts
    except (KeyError, TypeError, ValueError):
        raise ValueError("knowledge_query_mount_declaration_invalid") from None


def verify_query_reader_mount_sources_v1(paths: DeploymentPathsV1) -> Mapping[str, str]:
    """稳定读取候选、映射、原探针及部署记录，拒绝任一发布缺件或映射换绑。"""
    configured = decode_canonical_json_object_v1(read_trusted_root_regular_v1(
        paths.host_path(Path(KNOWLEDGE_QUERY_READER_MOUNTS_PATH)),
        mode=0o444, maximum_bytes=8192, approved_root=paths.approved_root,
    ), field_name="query_reader_mounts")
    candidate = loads_strict_json(read_trusted_root_regular_v1(
        paths.host_path(Path(KNOWLEDGE_CANDIDATE_LOCK_PATH)), mode=0o444, maximum_bytes=4 * 1024 * 1024,
        approved_root=paths.approved_root,
    ).decode("utf-8"))
    expected = query_reader_mount_sources_v1(candidate, paths)
    if configured != expected:
        raise ValueError("knowledge_query_mount_publication_invalid")
    probe_digest = digest_trusted_root_executable_v1(
        paths.host_path(Path(KNOWLEDGE_BINDING_PROBE_PATH)), maximum_bytes=16_777_216,
    )
    record = read_trusted_root_regular_v1(
        paths.host_path(Path(KNOWLEDGE_BINDING_RECORD_ROOT_PATH) / "query-deployment-identity.json"),
        mode=0o440, maximum_bytes=8192, approved_root=paths.approved_root,
    )
    if record != query_deployment_identity_bytes_v1(paths, provider_entrypoint_sha256=probe_digest):
        raise ValueError("knowledge_query_deployment_identity_invalid")
    return expected


def query_reader_configuration_sources_v1(paths: DeploymentPathsV1) -> dict[str, str]:
    """仅读入本代查询者所需的只读配置，不包含控制配置和凭据。"""
    targets = [
        KNOWLEDGE_CANDIDATE_LOCK_PATH, KNOWLEDGE_VERSION_MANIFEST_SOURCE_PATH,
        KNOWLEDGE_APPLICATION_READER_PATH, KNOWLEDGE_STORAGE_CAPACITY_PATH,
    ]
    if deployment_record_v1(paths) is not None:
        targets.append(KNOWLEDGE_EMBEDDING_INSTANCE_PATH)
    return {str(target): str(paths.host_path(Path(target))) for target in targets}


@contextmanager
def bind_query_installation_v1(installation_file: Path) -> Iterator[tuple[DeploymentPathsV1, Mapping[str, object]]]:
    """稳定读取 root 管理的隔离安装记录，持有真实根能力；不读取镜像或管理凭据。"""
    raw = read_trusted_root_regular_v1(installation_file, mode=0o600, maximum_bytes=32768)
    record = loads_strict_json(raw.decode("utf-8"))
    if not isinstance(record, dict) or not {"isolated_root", "run_ref", "source_commit"} <= record.keys():
        raise ValueError("knowledge_query_installation_record_invalid")
    root, run_ref, commit = record["isolated_root"], record["run_ref"], record["source_commit"]
    if (not isinstance(root, str) or not isinstance(commit, str)
            or re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", commit) is None):
        raise ValueError("knowledge_query_installation_record_invalid")
    require_uuidv7_v1(run_ref, field_name="run_ref")
    with bind_isolated_deployment_paths_v1(
        approved_test_root=Path(root), run_ref=run_ref,
        instance_resources=KnowledgeInstanceResourcesV1.from_object(record.get("instance_resources")),
    ) as paths:
        yield paths, {"source_commit": commit, "installation_record_sha256": hashlib.sha256(raw).hexdigest()}


def _identity(snapshot: os.stat_result) -> dict[str, int]:
    """目录只冻结位置、类型权限与所有者，允许正文和记录目录正常增长。"""
    return {"device": snapshot.st_dev, "inode": snapshot.st_ino, "mode": snapshot.st_mode,
            "uid": snapshot.st_uid, "gid": snapshot.st_gid}


def _query_instance_identity(paths: DeploymentPathsV1) -> dict[str, Any]:
    """从活目录能力取得实例事实，不读取随发布更换的查询制品。"""
    if paths.approved_root is None or paths.run_directory is None or paths.instance_resources is None:
        raise ValueError("knowledge_query_instance_required")
    return {
        "instance_id": paths.instance_resources.instance_id,
        "deployment_identity": paths.input_identity(),
        "root_directories": {
            "approved": _identity(os.fstat(paths.approved_root.directory.descriptor)),
            "run": _identity(os.fstat(paths.run_directory.descriptor)),
        },
        "network_plan": paths.instance_resources.network_plan.to_json_object(),
    }


def verify_frozen_query_instance_v1(paths: DeploymentPathsV1, frozen: Mapping[str, Any]) -> None:
    """维护只核同一实例及原目录身份，使旧运行制品恢复后仍能接续原发布 inverse。"""
    if any(frozen.get(field) != value for field, value in _query_instance_identity(paths).items()):
        raise ValueError("knowledge_query_instance_changed")


def _source_fact(
    source: Path, paths: DeploymentPathsV1, *, directory: bool = False, mode: int, maximum: int = 0,
    expected_acl: bytes | None = None,
) -> dict[str, Any]:
    """在可信父链与同一 FD 下核固定来源；只对普通文件求摘要，永不扫描业务目录。"""
    approved = paths.approved_root if paths.run_root is not None and source.is_relative_to(paths.run_root) else None
    with open_trusted_root_parent_v1(source, approved_root=approved) as (parent, leaf):
        descriptor = os.open(leaf, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
                             | (os.O_DIRECTORY if directory else 0), dir_fd=parent.descriptor)
        try:
            before = os.fstat(descriptor)
            named = os.stat(leaf, dir_fd=parent.descriptor, follow_symlinks=False)
            if (not os.path.samestat(before, named) or (before.st_uid, before.st_gid) != (0, 0)
                    or stat.S_IMODE(before.st_mode) != mode
                    or (not stat.S_ISDIR(before.st_mode) if directory else
                        not stat.S_ISREG(before.st_mode) or before.st_nlink != 1
                        or not 0 < before.st_size <= maximum)):
                raise ValueError("knowledge_query_source_identity_invalid")
            acl = read_posix_access_acl_v1(descriptor)
            if expected_acl is not None and acl != expected_acl:
                raise ValueError("knowledge_query_reader_acl_invalid")
            fact: dict[str, Any] = {"source": str(source), "kind": "directory" if directory else "file",
                                    **_identity(before)}
            if acl is not None:
                fact["acl_sha256"] = hashlib.sha256(acl).hexdigest()
            if not directory:
                digest = hashlib.sha256()
                remaining = before.st_size
                while remaining:
                    chunk = os.read(descriptor, min(remaining, 65536))
                    if not chunk:
                        raise ValueError("knowledge_query_source_changed")
                    digest.update(chunk)
                    remaining -= len(chunk)
                if os.read(descriptor, 1):
                    raise ValueError("knowledge_query_source_changed")
                fact.update(size=before.st_size, sha256=digest.hexdigest())
            after = os.fstat(descriptor)
            named = os.stat(leaf, dir_fd=parent.descriptor, follow_symlinks=False)
            if (not os.path.samestat(after, named) or _identity(before) != _identity(after)
                    or _identity(after) != _identity(named) or read_posix_access_acl_v1(descriptor) != acl
                    or not directory and (not same_single_link_regular_file_v1(before, after)
                                          or not same_single_link_regular_file_v1(after, named))):
                raise ValueError("knowledge_query_source_changed")
            paths.require_unchanged()
            return fact
        finally:
            os.close(descriptor)


def read_query_secret_sources_v1(paths: DeploymentPathsV1, candidate: Mapping[str, Any]) -> dict[str, bytes]:
    """仅稳定读取后端的两项 root 权威查询凭据；原文只交付调用方创建自身受管副本。"""
    fixed = candidate["fixed_policies"]
    if fixed["deployment"]["services"]["backend"]["file_secret_ids"] != list(KNOWLEDGE_QUERY_SECRET_NAMES):
        raise ValueError("knowledge_query_secret_declaration_invalid")
    result = {}
    for name in KNOWLEDGE_QUERY_SECRET_NAMES:
        item = fixed["secret_files"]["entries"][name]
        expected_source = Path(KNOWLEDGE_CONFIG_ROOT_PATH) / "secrets" / name
        if (item["storage_class"] != "host_static" or item["host_path"] != expected_source.as_posix()
                or item["container_path"] != "/run/secrets/" + name
                or item["host_mode"] != "0400" or item["container_mode"] != "0400"
                or "backend" not in item["consumers"]):
            raise ValueError("knowledge_query_secret_declaration_invalid")
        maximum = MAXIMUM_SECRET_BYTES if name == KNOWLEDGE_QUERY_SECRET_NAMES[1] else 65536
        raw = read_trusted_root_regular_v1(paths.host_path(expected_source), mode=0o400,
                                         maximum_bytes=maximum, approved_root=paths.approved_root)
        if name == KNOWLEDGE_QUERY_SECRET_NAMES[0]:
            if (item["format_code"] != "postgres_connection_file"
                    or item["binding"]["role_id"] != "kb_query_reader"):
                raise ValueError("knowledge_query_secret_role_invalid")
            _decode_connection_file(raw.decode("utf-8"), expected_user="kb_query_reader")
        elif (item["format_code"] != "qdrant_api_key_utf8_single_line"
              or any(value <= 32 or value >= 127 for value in raw)):
            raise ValueError("knowledge_query_secret_format_invalid")
        result[name] = raw
    return result


def _require_query_postgres_access(paths: DeploymentPathsV1) -> None:
    """按实例网络计划稳定核验实际 PGDATA 的查询授权。"""
    postgres = paths.host_path(Path(KNOWLEDGE_DATA_ROOT_PATH)) / "postgres"
    with open_trusted_root_parent_v1(postgres, approved_root=paths.approved_root) as (parent, leaf):
        directory = os.open(leaf, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                            dir_fd=parent.descriptor)
        try:
            before_directory = os.fstat(directory)
            if ((before_directory.st_uid, before_directory.st_gid) != (999, 999)
                    or stat.S_IMODE(before_directory.st_mode) != 0o700
                    or not stat.S_ISDIR(before_directory.st_mode)):
                raise ValueError("knowledge_query_postgres_directory_invalid")
            descriptor = os.open("pg_hba.conf", os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK,
                                 dir_fd=directory)
            try:
                before = os.fstat(descriptor)
                if (not stat.S_ISREG(before.st_mode) or before.st_nlink != 1
                        or (before.st_uid, before.st_gid, stat.S_IMODE(before.st_mode)) != (999, 999, 0o600)
                        or not 0 < before.st_size <= 16384):
                    raise ValueError("knowledge_query_postgres_access_invalid")
                raw = os.read(descriptor, before.st_size + 1)
                after = os.fstat(descriptor)
                named = os.stat("pg_hba.conf", dir_fd=directory, follow_symlinks=False)
                if (len(raw) != before.st_size or raw != postgres_hba_policy_bytes_v1(paths.service_endpoints)
                        or not same_single_link_regular_file_v1(before, after)
                        or not same_single_link_regular_file_v1(after, named)):
                    raise ValueError("knowledge_query_postgres_access_invalid")
            finally:
                os.close(descriptor)
            if (_identity(before_directory) != _identity(os.fstat(directory))
                    or _identity(before_directory) != _identity(os.stat(leaf, dir_fd=parent.descriptor,
                                                                       follow_symlinks=False))):
                raise ValueError("knowledge_query_postgres_directory_changed")
            paths.require_unchanged()
        finally:
            os.close(directory)


def _capture_query_mount_inputs(paths: DeploymentPathsV1) -> tuple[dict[str, Any], Mapping[str, Any]]:
    """核同源查询挂载；恢复阶段不读取现场权威凭据来替代已冻结副本。"""
    sources = {**verify_query_reader_mount_sources_v1(paths), **query_reader_configuration_sources_v1(paths)}
    if read_application_reader_uid_v1(paths) != RUNTIME_UID:
        raise ValueError("knowledge_query_application_uid_invalid")
    read_installed_capacity_profile_v1(paths)
    _require_query_postgres_access(paths)
    baseline = KnowledgeContractBaselineResolverV1(deployment_paths=paths).resolve()
    candidate_raw = read_trusted_root_regular_v1(paths.host_path(Path(KNOWLEDGE_CANDIDATE_LOCK_PATH)),
                                               mode=0o444, maximum_bytes=1_048_576,
                                               approved_root=paths.approved_root)
    candidate = loads_strict_json(candidate_raw.decode("utf-8"))
    if not isinstance(candidate, dict):
        raise ValueError("knowledge_query_candidate_invalid")
    ContainerApplicationRuntimeBindingV4.require_candidate_contract(candidate)
    tokenizer = tokenizer_binding_from_candidate_v1(effective_candidate_v1(candidate, paths=paths))
    timezone = candidate["fixed_policies"]["import_package_processing"]["tzdb"]
    specifications = {
        timezone["runtime_wheel_path"]: (0o444, timezone["wheel_size_bytes"]),
        str(KNOWLEDGE_BINDING_PROBE_PATH): (0o750, 16_777_216),
        str(KNOWLEDGE_CANDIDATE_LOCK_PATH): (0o444, 1_048_576),
        str(KNOWLEDGE_VERSION_MANIFEST_SOURCE_PATH): (0o444, 262_144),
        str(KNOWLEDGE_APPLICATION_READER_PATH): (0o444, 1024),
        str(KNOWLEDGE_STORAGE_CAPACITY_PATH): (0o444, 1024),
    }
    if str(KNOWLEDGE_EMBEDDING_INSTANCE_PATH) in sources:
        specifications[str(KNOWLEDGE_EMBEDDING_INSTANCE_PATH)] = (0o444, 65536)
    mounts = {
        target: _source_fact(
            Path(sources[target]), paths, mode=mode, maximum=maximum,
            expected_acl=_backend_acl_bytes_v1(mode, 4) if target == str(KNOWLEDGE_BINDING_PROBE_PATH) else None,
        )
        for target, (mode, maximum) in specifications.items()
    }
    candidate_digest = hashlib.sha256(candidate_raw).hexdigest()
    if (candidate_digest != mounts[str(KNOWLEDGE_CANDIDATE_LOCK_PATH)]["sha256"]
            or "sha256:" + candidate_digest != baseline.candidate_lock_digest
            or "sha256:" + mounts[str(KNOWLEDGE_VERSION_MANIFEST_SOURCE_PATH)]["sha256"]
            != baseline.version_manifest_digest):
        raise ValueError("knowledge_query_baseline_changed")
    if mounts[timezone["runtime_wheel_path"]]["sha256"] != timezone["wheel_sha256"]:
        raise ValueError("knowledge_query_timezone_identity_invalid")
    for target, mode, expected_acl in (
        (str(KNOWLEDGE_BINDING_RECORD_ROOT_PATH), 0o750, _backend_acl_bytes_v1(0o750, 1)),
        (str(KNOWLEDGE_CANONICAL_ROOT_PATH), 0o750, canonical_root_reader_acl_bytes_v1()),
        (tokenizer.container_root, 0o555, None),
    ):
        fact = _source_fact(Path(sources[target]), paths, directory=True, mode=mode, expected_acl=expected_acl)
        if target == tokenizer.container_root:
            fact["files"] = {item.relative_path: _source_fact(Path(sources[target]) / item.relative_path,
                                                             paths, mode=0o444, maximum=item.maximum_bytes)
                             for item in tokenizer.model_files}
            if any(fact["files"][item.relative_path]["sha256"] != item.content_digest.removeprefix("sha256:")
                   for item in tokenizer.model_files):
                raise ValueError("knowledge_query_tokenizer_identity_invalid")
        mounts[target] = fact
    probe_raw = read_trusted_root_regular_v1(Path(sources[str(KNOWLEDGE_BINDING_PROBE_PATH)]),
                                           mode=0o750, maximum_bytes=16_777_216)
    identity = probe_binding_artifact_identity_v1(probe_raw)
    if hashlib.sha256(probe_raw).hexdigest() != mounts[str(KNOWLEDGE_BINDING_PROBE_PATH)]["sha256"]:
        raise ValueError("knowledge_query_probe_changed")
    if (paths.approved_root is None or identity.approved_test_root != str(paths.approved_root.path)
            or identity.run_ref != paths.run_ref or identity.instance_resources != paths.instance_resources):
        raise ValueError("knowledge_query_probe_installation_invalid")
    return {"schema_version": 3, **_query_instance_identity(paths),
            "source_commit": identity.source_commit,
            "candidate_lock_sha256": baseline.candidate_lock_digest.removeprefix("sha256:"),
            "mounts": mounts}, candidate


def capture_query_reader_inputs_v1(paths: DeploymentPathsV1) -> dict[str, Any]:
    """核验查询文件、目录及权威凭据，返回不含 Secret 原文的冻结事实。"""
    inputs, candidate = _capture_query_mount_inputs(paths)
    credentials = read_query_secret_sources_v1(paths, candidate)
    secrets = {name: _source_fact(paths.host_path(Path(KNOWLEDGE_CONFIG_ROOT_PATH) / "secrets" / name),
                                 paths, mode=0o400, maximum=(MAXIMUM_SECRET_BYTES
                                     if name == KNOWLEDGE_QUERY_SECRET_NAMES[1] else 65536)) for name in credentials}
    if any(hashlib.sha256(credentials[name]).hexdigest() != secrets[name]["sha256"] for name in credentials):
        raise ValueError("knowledge_query_secret_changed")
    return {**inputs, "query_secrets": secrets}


def verify_frozen_query_reader_inputs_v1(paths: DeploymentPathsV1, frozen: Mapping[str, Any]) -> None:
    """核原内容与目录；同文件系统的等价文件还原允许新 inode，不改写冻结事实。

    文件的路径、设备、类型、权限、所有者、ACL、长度与摘要必须相同；读取期间仍核对
    同一单链接 inode。目录保留完整身份，权威 Secret 轮换不改写 release 的冻结副本。
    """
    observed, _candidate = _capture_query_mount_inputs(paths)
    for field, actual in observed.items():
        expected = frozen.get(field)
        if field == "mounts" and isinstance(expected, Mapping):
            actual = _restorable_mount_identities(actual)
            expected = _restorable_mount_identities(expected)
        if expected != actual:
            raise ValueError("knowledge_query_frozen_inputs_changed")


def _restorable_mount_identities(mounts: Mapping[str, Any]) -> dict[str, Any]:
    """文件 inode 只用于单次读取一致性；内容等价恢复不替换实例目录或设备身份。"""
    return {target: {key: value for key, value in fact.items() if key != "inode"}
            if isinstance(fact, Mapping) and fact.get("kind") == "file" else fact
            for target, fact in mounts.items()}


__all__ = ["bind_query_installation_v1", "capture_query_reader_inputs_v1", "query_reader_configuration_sources_v1",
           "query_reader_mount_sources_v1", "read_query_secret_sources_v1", "verify_frozen_query_reader_inputs_v1",
           "verify_frozen_query_instance_v1", "verify_query_reader_mount_sources_v1"]
