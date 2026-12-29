"""准备原件和规范正文扫描共用的离线镜像、签名和阶段配置。"""

from __future__ import annotations

import hashlib
import json
import os
import stat
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from agent_contracts.deployment.clamav import (
    CLAMAV_CHANNEL_TARGET_V1,
    CLAMAV_ENGINE_CONFIG_TARGET_V1,
    CLAMAV_ENGINE_UNITS_V1,
    CLAMAV_GENERATION_ENV_V1,
    CLAMAV_SCANNER_GID_V1,
    CLAMAV_SCANNER_UID_V1,
    CLAMAV_SIGNATURE_MEMBER_NAMES_V1,
    clamav_engine_config_v1,
    clamav_engine_paths_v1,
)
from agent_contracts.deployment.instance_spec import decode_configuration_object
from agent_contracts.deployment.knowledge_instance import shared_knowledge_host_path
from agent_contracts.deployment.oci import (
    LocalLinuxAmd64ImageLockV1,
    select_local_immutable_reference_v1,
    verify_local_linux_amd64_image_v1,
)
from agent_contracts.deployment.runtime_layout import HOST_DOCKER_EXECUTABLE_PATH, ISOLATED_KNOWLEDGE_RUN_LABEL
from agent_contracts.knowledge.primitives import canonical_json_bytes_v1, require_uuidv7_v1
from deploy.knowledge_base import KnowledgeInstallationError
from deploy.knowledge_base.install_support import (
    ensure_directory,
    read_install_json,
    run_install_command,
    write_install_file,
)
from deploy.knowledge_base.instance_directory import knowledge_run
from host_filesystem.file_identity import same_file_snapshot_v1
from host_filesystem.trusted_posix_path import ApprovedIsolatedRootV1, open_trusted_root_parent_v1
from knowledge_base.adapters.document_processing._clamav_signature_source import (
    CLAMAV_SIGNATURE_SOURCE_PATH_V1,
    CLAMAV_VERIFICATION_RECORD_PATH_V1,
    observe_clamav_signature_directory_v1,
)

_DOCKER = str(HOST_DOCKER_EXECUTABLE_PATH)
_USER = f"{CLAMAV_SCANNER_UID_V1}:{CLAMAV_SCANNER_GID_V1}"
_ARGUMENT = "--config-file=" + CLAMAV_ENGINE_CONFIG_TARGET_V1
_ENTRYPOINT = "/usr/sbin/clamd"
_PING = f"/usr/bin/clamdscan {_ARGUMENT} --ping=1"
_TMPFS = f"/tmp:rw,nodev,nosuid,noexec,uid={CLAMAV_SCANNER_UID_V1},gid={CLAMAV_SCANNER_GID_V1},mode=0700,size=1024m"


@dataclass(frozen=True, slots=True)
class ScanEngine:
    """原件和规范正文的扫描服务共用只读特征库，各用独立的配置和通信目录。"""

    name: str
    image: str
    generation: str
    signatures: Path
    config: Path
    channel: Path
    cpu: str
    memory: str
    pids: int

    @property
    def mounts(self) -> list[tuple[Path, str, bool]]:
        """依次返回宿主路径、容器路径和只读标记。仅通信目录可写。"""
        return [(self.signatures, "/var/lib/clamav", True), (self.config, CLAMAV_ENGINE_CONFIG_TARGET_V1, True),
                (self.channel, CLAMAV_CHANNEL_TARGET_V1, False)]

    @property
    def environment(self) -> dict[str, str]:
        """禁用 GPU，并用验证记录的摘要标识本次加载的特征库。"""
        return {"NVIDIA_VISIBLE_DEVICES": "void", CLAMAV_GENERATION_ENV_V1: self.generation}

    def compose_service(self, *, instance: str, run_ref: str) -> dict[str, Any]:
        """生成 Compose 服务配置，用实例名和运行标识标注容器归属。"""
        return {
            "image": self.image, "pull_policy": "never", "entrypoint": [_ENTRYPOINT], "command": [_ARGUMENT],
            "user": _USER, "read_only": True, "cap_drop": ["ALL"], "security_opt": ["no-new-privileges:true"],
            "network_mode": "none", "cpus": self.cpu, "mem_limit": self.memory, "pids_limit": self.pids,
            "init": True, "restart": "unless-stopped", "tmpfs": [_TMPFS], "environment": self.environment,
            "healthcheck": {"test": ["CMD", "/usr/bin/clamdscan", _ARGUMENT, "--ping=1"]},
            "volumes": [{"type": "bind", "source": str(source), "target": target, "read_only": readonly,
                         "bind": {"create_host_path": False}} for source, target, readonly in self.mounts],
            "labels": {"com.lyraflock.instance": instance, ISOLATED_KNOWLEDGE_RUN_LABEL: run_ref},
            "logging": {"driver": "local", "options": {"max-size": "10m", "max-file": "3"}},
        }

    def native_service(self) -> dict[str, Any]:
        """为宿主服务管理器提供同一镜像、挂载、资源限制和健康检查参数。"""
        options = ["--entrypoint", _ENTRYPOINT, "--health-cmd", _PING, "--tmpfs", _TMPFS]
        for name, value in self.environment.items():
            options.extend(("--env", f"{name}={value}"))
        return dict(verified_scanner_reference=self.image, user=_USER, cpu=self.cpu, memory=self.memory,
                    pids=self.pids, network="none", address=None, mounts=self.mounts,
                    options=options, arguments=[_ARGUMENT])


def signature_lock(source_root: Path) -> dict[str, tuple[int, str]]:
    """从源码根目录的供应链锁读取各 CVD 文件的字节数和 SHA-256，缺项或格式错误时拒绝安装。"""
    databases = read_install_json(source_root / "release/supply-chain.lock.json").get("signature_databases")
    clamav = databases.get("clamav") if isinstance(databases, dict) else None
    if not isinstance(clamav, dict) or set(clamav) != set(CLAMAV_SIGNATURE_MEMBER_NAMES_V1):
        raise KnowledgeInstallationError("task_clamav_signature_lock_invalid")
    result = {}
    for name, record in clamav.items():
        if not isinstance(record, dict):
            raise KnowledgeInstallationError("task_clamav_signature_lock_invalid")
        size, digest = record.get("size"), record.get("sha256")
        if (type(size) is not int or not 0 < size <= 1 << 30 or not isinstance(digest, str)
                or len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest)):
            raise KnowledgeInstallationError("task_clamav_signature_lock_invalid")
        result[name] = size, digest
    return result


def verified_signatures(
    sources: Mapping[str, Path], lock: Mapping[str, tuple[int, str]], check_path: Callable[[Path], None],
) -> Iterator[tuple[str, bytes]]:
    """逐个核对特征库文件，产出文件名和已通过大小、摘要检查的原始字节。

    sources 的文件名必须与 lock 完全一致。每次先用 check_path 检查路径，
    再核对文件类型、链接数及读取前后的文件身份。此处供预检和安装共用，
    安装时还要对写入目标目录的文件执行官方签名验证。
    """
    if set(sources) != set(lock):
        raise KnowledgeInstallationError("task_installation_signature_inventory_invalid")
    for name, path in sources.items():
        check_path(path)
        size, digest = lock[name]
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(fd, "rb") as stream:
            before = os.fstat(stream.fileno())
            if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_size != size:
                raise KnowledgeInstallationError("task_clamav_signature_asset_mismatch")
            raw = stream.read(size + 1)
            if (not same_file_snapshot_v1(before, os.fstat(stream.fileno()))
                    or not os.path.samestat(before, path.lstat())):
                raise KnowledgeInstallationError("task_clamav_signature_asset_mismatch")
        if len(raw) != size or hashlib.sha256(raw).hexdigest() != digest:
            raise KnowledgeInstallationError("task_clamav_signature_asset_mismatch")
        yield name, raw


def prepare_scan_engines(
    *, source_root: Path, sources: Mapping[str, Path], host_path: Callable[[PurePosixPath], Path],
    check_path: Callable[[Path], None], approved_root: ApprovedIsolatedRootV1 | None, updating: bool,
) -> tuple[str, dict[str, Any], list[ScanEngine]]:
    """准备两阶段扫描服务，返回组件标识、本地镜像检查结果和两份服务配置。

    候选锁指定扫描镜像、运行账号和资源限制。供应链锁指定各特征库文件的大小和摘要。
    host_path 将安装路径映射到宿主，approved_root 限定隔离安装时的可信根目录。
    按 check_path 检查输入路径，写入特征库和阶段配置时由 updating 决定能否覆盖原文件。
    """
    raw_candidate = (source_root / "docs/knowledge_base/contract/candidate-lock.json").read_bytes()
    candidate = decode_configuration_object(raw_candidate.decode("utf-8"))
    policies = candidate["fixed_policies"]
    component = policies["content_safety"]["clamav_component_id"]
    limits = policies["deployment"]["operation_task_profiles"]["kb-clamav-once"]
    if (limits["component_id"] != component
            or (limits["uid"], limits["gid"]) != (CLAMAV_SCANNER_UID_V1, CLAMAV_SCANNER_GID_V1)):
        raise KnowledgeInstallationError("task_clamav_profile_invalid")
    manifest = candidate["components"][component]["artifact"]["linux_amd64_manifest_digest"]
    listing = run_install_command(_DOCKER, "image", "ls", "--all", "--digests", "--no-trunc", "--format", "{{json .}}")
    image = select_local_immutable_reference_v1(manifest, listing)
    image_inspect = run_install_command(_DOCKER, "image", "inspect", image)
    verify_local_linux_amd64_image_v1(LocalLinuxAmd64ImageLockV1(image, manifest), image_inspect)
    signatures = ensure_directory(host_path(PurePosixPath(CLAMAV_SIGNATURE_SOURCE_PATH_V1)), mode=0o555)
    lock = signature_lock(source_root)
    for name, raw in verified_signatures(sources, lock, check_path):
        write_install_file(signatures / name, raw, replace_existing=updating)
    candidate_digest = "sha256:" + hashlib.sha256(raw_candidate).hexdigest()
    cpu, memory, pids = limits["cpu_limit"], limits["memory_limit"].replace("GiB", "g"), limits["pids_limit"]
    with open_trusted_root_parent_v1(signatures / "daily.cvd", approved_root=approved_root) as (parent, _):
        snapshot = observe_clamav_signature_directory_v1(signatures, parent.descriptor)
        digests = {}
        for name, expected in snapshot.files:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent.descriptor)
            with os.fdopen(fd, "rb") as member:
                if not same_file_snapshot_v1(expected, os.fstat(member.fileno())):
                    raise KnowledgeInstallationError("task_clamav_signature_asset_mismatch")
                digest = hashlib.file_digest(member, "sha256").hexdigest()
            if (expected.st_size, digest) != lock[name]:
                raise KnowledgeInstallationError("task_clamav_signature_asset_mismatch")
            run_install_command(_DOCKER, "run",
                "--rm", "--pull=never", "--network=none", "--read-only", "--cap-drop=ALL",
                  "--security-opt=no-new-privileges", "--user", _USER, "--cpus=" + cpu, "--memory=" + memory,
                  "--pids-limit=" + str(pids), "--env", "NVIDIA_VISIBLE_DEVICES=void",
                  "--mount", f"type=bind,src={signatures},dst=/var/lib/clamav,readonly",
                  "--entrypoint", "/usr/bin/sigtool", image, "--quiet", "--info", f"/var/lib/clamav/{name}",
                  timeout=120)
            digests[name] = "sha256:" + digest
        # sigtool 通过路径打开文件。验签后再核对目录快照，防止记录与实际验签的文件不一致。
        record = snapshot.verification_record(candidate_digest, manifest, digests)
        current = observe_clamav_signature_directory_v1(signatures, parent.descriptor)
        if current.verification_record(candidate_digest, manifest, digests) != record:
            raise KnowledgeInstallationError("task_clamav_signature_asset_mismatch")
        sealed = canonical_json_bytes_v1(record)
    write_install_file(host_path(PurePosixPath(CLAMAV_VERIFICATION_RECORD_PATH_V1)), sealed, replace_existing=True)
    generation = "sha256:" + hashlib.sha256(sealed).hexdigest()
    engines = []
    for code, _ in CLAMAV_ENGINE_UNITS_V1:
        stage = code.removeprefix("clamav-")
        config, channel = map(host_path, clamav_engine_paths_v1(stage))
        ensure_directory(config.parent)
        write_install_file(config, clamav_engine_config_v1(stage), replace_existing=updating)
        ensure_directory(channel.parent, mode=0o700)
        ensure_directory(channel, uid=CLAMAV_SCANNER_UID_V1, gid=CLAMAV_SCANNER_GID_V1, mode=0o700)
        engines.append(ScanEngine(code, image, generation, signatures, config, channel, cpu, memory, pids))
    return component, json.loads(image_inspect)[0], engines


def prepare_scan_project(
    *, source_root: Path, instance: str, knowledge_root: Path, run_ref: str, sources: Mapping[str, Path],
    check_input: Callable[[Path], None],
) -> dict[str, Any]:
    """核实实例与运行标识后更新扫描文件，返回 Compose 项目配置。此处不启动容器。"""
    require_uuidv7_v1(run_ref, field_name="run_ref")
    with knowledge_run(knowledge_root, instance=instance, run_ref=run_ref) as (root, approved):
        _, _, engines = prepare_scan_engines(
            source_root=source_root, sources=sources,
            host_path=lambda path: Path(shared_knowledge_host_path(root, path)),
            check_path=check_input, approved_root=approved, updating=True,
        )
    return {"name": instance + "-scan", "services": {
        engine.name: engine.compose_service(instance=instance, run_ref=run_ref) for engine in engines
    }}
