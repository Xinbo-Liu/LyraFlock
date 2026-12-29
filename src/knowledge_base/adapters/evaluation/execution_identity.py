"""从唯一匿名标准输入绑定评测进程；安装事实不恢复宿主目录或 Docker 能力。"""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from agent_contracts.deployment.runtime_layout import (
    EVALUATION_EXECUTION_GID_V1,
    EVALUATION_EXECUTION_UID_V1,
    KNOWLEDGE_APPLICATION_READER_PATH,
    KNOWLEDGE_BINDING_PROBE_PATH,
    KNOWLEDGE_BINDING_RECORD_ROOT_PATH,
    KNOWLEDGE_CANDIDATE_LOCK_PATH,
    KNOWLEDGE_EMBEDDING_INSTANCE_PATH,
    KNOWLEDGE_VERSION_MANIFEST_SOURCE_PATH,
)
from agent_contracts.knowledge.primitives import decode_canonical_json_object_v1, require_uuidv7_v1
from host_filesystem.file_identity import same_file_snapshot_v1
from knowledge_base.adapters.evaluation.execution_configuration import (
    evaluation_read_only_targets_v1,
    evaluation_task_profile_v1,
)
from knowledge_base.adapters.filesystem.backend_binding_files import (
    QUERY_DEPLOYMENT_RECORD_FILENAME_V1,
    read_backend_binding_file_v1,
    read_backend_binding_installation_v1,
)
from knowledge_base.adapters.filesystem.query_verification import verify_backend_binding_record_v1
from knowledge_base.adapters.filesystem.version_baseline import KnowledgeContractBaselineResolverV1
from knowledge_base.domain.evaluation.evaluation_target import EvaluationExecutionPurposeV1
from knowledge_base.evaluation.execution_input import EVALUATION_INPUT_MAXIMUM_BYTES_V1

_BINDING_RECORD_ROOT = Path(KNOWLEDGE_BINDING_RECORD_ROOT_PATH)

EVALUATION_ENTRYPOINT_SOURCE_REF_V1 = "scripts/knowledge_base/evaluation/run_version_evaluation.py"
_EVALUATION_APPLICATION_ROOT_V1 = "/opt/lyraflock-kb/app"
EVALUATION_ENTRYPOINT_V1 = (
    "/opt/lyraflock-kb/venv/bin/python", "-I", "-B",
    f"{_EVALUATION_APPLICATION_ROOT_V1}/{EVALUATION_ENTRYPOINT_SOURCE_REF_V1}",
)
_FIXED_FILES = (
    (str(KNOWLEDGE_CANDIDATE_LOCK_PATH), 1_048_576),
    (str(KNOWLEDGE_VERSION_MANIFEST_SOURCE_PATH), 262_144),
    (str(KNOWLEDGE_APPLICATION_READER_PATH), 1024),
    (str(KNOWLEDGE_BINDING_PROBE_PATH), 16_777_216),
    (EVALUATION_ENTRYPOINT_V1[-1], 1_048_576),
)
EVALUATION_INSTALLATION_FIELDS_V1 = frozenset({
    "schema_version", "container_id", "image_reference", "image_id", "linux_amd64_manifest_digest",
    "source_commit", "deployment_run_ref", "evaluation_run_ref", "baseline", "process", "mountinfo", "mounts", "files",
    "execution_purpose",
})


def _read_kernel(path: Path, maximum: int = 65_536) -> bytes:
    """只读固定 proc 文件；累积内核短读直至 EOF，超过上限拒绝而不截断。"""
    with path.open("rb") as source:
        raw = source.read(maximum + 1)
    if not raw or len(raw) > maximum:
        raise ValueError("evaluation kernel observation unavailable")
    return raw


def _process_stat(proc: Path) -> tuple[int, int]:
    """从内核 stat 的右括号后解析父 PID 与原启动 tick，允许 comm 自带空格或括号。"""
    raw = _read_kernel(proc / "stat").decode("ascii")
    fields = raw.rsplit(")", 1)[1].split()
    if len(fields) < 20 or fields[0] in {"Z", "X", "x"}:
        raise ValueError("evaluation process unavailable")
    return int(fields[1]), int(fields[19])


def _status(proc: Path) -> dict[str, tuple[str, ...]]:
    """保留真实内核身份字段，不从容器名或安装 JSON 推断 UID 和命名空间 PID。"""
    return {
        key: tuple(value.split())
        for line in _read_kernel(proc / "status").decode("ascii").splitlines()
        for key, value in [line.split(":", 1)]
    }


def _capture_process(proc: Path) -> dict[str, object]:
    """宿主与子进程读取同一 proc 身份，输出命名空间内 PID 和不可复用的启动锚点。"""
    parent_pid, started = _process_stat(proc)
    status = _status(proc)
    if (
        status.get("Uid") != (str(EVALUATION_EXECUTION_UID_V1),) * 4
        or status.get("Gid") != (str(EVALUATION_EXECUTION_GID_V1),) * 4
        or status.get("NoNewPrivs") != ("1",)
        or status.get("Groups") != (str(EVALUATION_EXECUTION_GID_V1),) or status.get("TracerPid") != ("0",)
        or status.get("Seccomp") != ("2",)
        or any(status.get(key) != ("0000000000000000",) for key in ("CapEff", "CapPrm", "CapBnd", "CapAmb"))
    ):
        raise ValueError("evaluation process privileges invalid")
    parent = Path("/proc") / str(parent_pid)
    parent_status = _status(parent)
    if not status.get("NSpid") or not parent_status.get("NSpid") or parent_status["NSpid"][-1] != "1":
        raise ValueError("evaluation init parent invalid")
    if _read_kernel(proc / "cmdline") != b"\0".join(item.encode("ascii") for item in EVALUATION_ENTRYPOINT_V1) + b"\0":
        raise ValueError("evaluation entrypoint changed")
    stdin = os.stat(proc / "fd/0")
    if not stat.S_ISFIFO(stdin.st_mode):
        raise ValueError("evaluation input is not the original anonymous pipe")
    boot = _read_kernel(Path("/proc/sys/kernel/random/boot_id"), 64).decode("ascii").strip()
    if str(UUID(boot)) != boot:
        raise ValueError("evaluation boot identity invalid")
    result: dict[str, object] = {
        "host_boot_id": boot, "pid": status["NSpid"][-1], "parent_pid": "1",
        "starttime_ticks": str(started), "parent_starttime_ticks": str(_process_stat(parent)[1]),
        "mount_namespace_inode": str(os.stat(proc / "ns/mnt").st_ino),
        "pid_namespace_inode": str(os.stat(proc / "ns/pid").st_ino),
        "cgroup_namespace_inode": str(os.stat(proc / "ns/cgroup").st_ino),
        "stdin_device": str(stdin.st_dev), "stdin_inode": str(stdin.st_ino),
    }
    if _process_stat(proc) != (parent_pid, started):
        raise ValueError("evaluation process replaced during observation")
    return result


def _capture_mountinfo(proc: Path) -> str:
    """仅将已与本次 unified cgroup 路径相等的唯一挂载根换算到其命名空间根，其他字节原样保留。"""
    cgroup = _read_kernel(proc / "cgroup", 4096).decode("ascii").splitlines()
    if len(cgroup) != 1 or not cgroup[0].startswith("0::/"):
        raise ValueError("evaluation unified cgroup identity invalid")
    own_root = cgroup[0][3:]
    lines = _read_kernel(proc / "mountinfo", 262_144).decode("utf-8").splitlines(keepends=True)
    found = 0
    for index, line in enumerate(lines):
        fields = line.split()
        separator = fields.index("-")
        if fields[separator + 1] != "cgroup2":
            continue
        if fields[4] != "/sys/fs/cgroup" or fields[3] != own_root:
            raise ValueError("evaluation cgroup mount does not belong to current process")
        fields[3] = "/"
        lines[index] = " ".join(fields) + "\n"
        found += 1
    if found != 1:
        raise ValueError("evaluation cgroup mount not unique")
    return "".join(lines)


def _file_identity(path: Path, maximum: int, *, kernel_executable: bool = False) -> dict[str, object]:
    """稳定 FD 重算固定文件；仅内核 exe 魔术链接获准跟随，普通输入拒绝链接。"""
    flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NONBLOCK
    if not kernel_executable:
        flags |= os.O_NOFOLLOW
    descriptor = os.open(path, flags)
    try:
        before = os.fstat(descriptor)
        if (not stat.S_ISREG(before.st_mode) or before.st_uid != 0 or before.st_gid != 0
                or before.st_mode & 0o022 or before.st_nlink != 1 or not 0 < before.st_size <= maximum):
            raise ValueError("evaluation fixed file identity invalid")
        digest = hashlib.sha256()
        count = 0
        while block := os.read(descriptor, min(65_536, maximum + 1 - count)):
            count += len(block)
            if count > maximum:
                raise ValueError("evaluation fixed file too large")
            digest.update(block)
        if (count != before.st_size or not same_file_snapshot_v1(before, os.fstat(descriptor))
                or not same_file_snapshot_v1(before, os.stat(path, follow_symlinks=kernel_executable))):
            raise ValueError("evaluation fixed file changed")
        return {
            "device": str(before.st_dev), "inode": str(before.st_ino), "size": str(count),
            "mode": str(stat.S_IMODE(before.st_mode)), "sha256": "sha256:" + digest.hexdigest(),
        }
    finally:
        os.close(descriptor)


def _mount_identity(root: Path, target: str) -> dict[str, object]:
    """沿宿主已核容器 root 或本进程根取得原挂载根 inode；不遍历整个正文目录。"""
    if not target.startswith("/") or Path(target).as_posix() != target or ".." in Path(target).parts:
        raise ValueError("evaluation mount target invalid")
    path = root / target.lstrip("/")
    descriptor = os.open(path, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        value = os.fstat(descriptor)
        if not (stat.S_ISREG(value.st_mode) or stat.S_ISDIR(value.st_mode)):
            raise ValueError("evaluation mount root invalid")
        if not os.path.samestat(value, os.stat(path, follow_symlinks=False)):
            raise ValueError("evaluation mount root replaced")
        return {
            "target": target, "device": str(value.st_dev), "inode": str(value.st_ino),
            "mode": str(stat.S_IMODE(value.st_mode)), "uid": str(value.st_uid), "gid": str(value.st_gid),
        }
    finally:
        os.close(descriptor)


def _capture_files(root: Path, proc: Path) -> dict[str, object]:
    """完整原字节覆盖候选、摘要清单、probe、入口及实际解释器，不自行执行其中任何内容。"""
    files = {name: _file_identity(root / name.lstrip("/"), limit) for name, limit in _FIXED_FILES}
    selection = str(KNOWLEDGE_EMBEDDING_INSTANCE_PATH)
    path = root / selection.lstrip("/")
    try:
        path.lstat()
    except FileNotFoundError:
        pass
    else:
        files[selection] = _file_identity(path, 65536)
    return {
        **files,
        "interpreter": _file_identity(proc / "exe", 67_108_864, kernel_executable=True),
    }


def _validate_installation(value: object) -> dict[str, object]:
    """只接受原一次性输入的封闭安装事实，格式验证本身不证明宿主已授权。"""
    if (not isinstance(value, dict) or set(value) != EVALUATION_INSTALLATION_FIELDS_V1
            or type(value["schema_version"]) is not int):
        raise ValueError("evaluation execution installation fields invalid")
    if value["schema_version"] != 1:
        raise ValueError("evaluation execution installation version invalid")
    for key in ("linux_amd64_manifest_digest", "image_id"):
        if not isinstance(value[key], str) or re.fullmatch(r"sha256:[0-9a-f]{64}", value[key]) is None:
            raise ValueError("evaluation execution image identity invalid")
    for key, pattern in (("container_id", r"[0-9a-f]{64}"), ("source_commit", r"[0-9a-f]{40}|[0-9a-f]{64}")):
        if not isinstance(value[key], str) or re.fullmatch(pattern, value[key]) is None:
            raise ValueError("evaluation execution source identity invalid")
    reference = value["image_reference"]
    if not isinstance(reference, str) or reference.rpartition("@")[2] != value["linux_amd64_manifest_digest"]:
        raise ValueError("evaluation execution immutable reference invalid")
    if value["deployment_run_ref"] is not None and (
        not isinstance(value["deployment_run_ref"], str)
        or str(UUID(value["deployment_run_ref"])) != value["deployment_run_ref"]
    ):
        raise ValueError("evaluation execution run invalid")
    require_uuidv7_v1(value["evaluation_run_ref"], field_name="evaluation_run_ref")
    if (
        not isinstance(value["execution_purpose"], str)
        or value["execution_purpose"] not in EvaluationExecutionPurposeV1
    ):
        raise ValueError("evaluation execution purpose invalid")
    if (not isinstance(value["process"], dict) or not isinstance(value["baseline"], dict)
            or not isinstance(value["files"], dict) or not isinstance(value["mountinfo"], str)
            or not isinstance(value["mounts"], list) or not value["mounts"]):
        raise ValueError("evaluation execution observation invalid")
    return value


def _require_original_image(value: Mapping[str, object]) -> None:
    """核对运行镜像的构建来源、宿主探针、原始镜像记录和实际挂载。"""
    installation = read_backend_binding_installation_v1(KnowledgeContractBaselineResolverV1())
    if (installation.baseline.to_json_object() != value["baseline"]
            or installation.source_commit != value["source_commit"]):
        raise ValueError("evaluation original image source differs from execution")
    deployment = installation.deployment
    run_ref = None if deployment is None else Path(str(deployment["run_root"])).name
    if run_ref != value["deployment_run_ref"]:
        raise ValueError("evaluation original deployment differs from execution")
    binding = "knowledge-project-service-image-digest"
    raw, parent = read_backend_binding_file_v1(
        _BINDING_RECORD_ROOT / (binding + ".json"), mode=0o440, maximum=65_536, acl_access=4,
    )
    if installation.records_identity is not None and installation.records_identity != {
        "device": parent.st_dev, "inode": parent.st_ino,
    }:
        raise ValueError("evaluation original image record mount changed")
    document = installation.document
    evidence = verify_backend_binding_record_v1(
        document, installation.baseline, binding, raw, source=installation.source_commit,
        probe_digest=installation.probe_digest, deployment=deployment, prior={},
    )
    if evidence["final_linux_amd64_manifest_digest"] != value["linux_amd64_manifest_digest"]:
        raise ValueError("evaluation actual image differs from original verified image")
    policies = document["fixed_policies"]
    if not isinstance(policies, dict):
        raise ValueError("evaluation candidate policies invalid")
    policy = policies["version_evaluation"]
    secrets = policies["secret_files"]
    if not isinstance(policy, dict) or not isinstance(secrets, dict) or not isinstance(policy["execution"], dict):
        raise ValueError("evaluation candidate execution invalid")
    purpose = EvaluationExecutionPurposeV1(str(value["execution_purpose"]))
    profile, entries = evaluation_task_profile_v1(document, purpose), secrets["entries"]
    if not isinstance(entries, dict):
        raise ValueError("evaluation candidate mounts invalid")
    read_write, secret_ids = profile["read_write_mounts"], profile["file_secret_ids"]
    if (not isinstance(read_write, list) or not isinstance(secret_ids, list)
            or not all(isinstance(item, str) for item in (*read_write, *secret_ids))):
        raise ValueError("evaluation candidate mounts invalid")
    expected = {*evaluation_read_only_targets_v1(document, purpose), *read_write}
    expected.update(entries[key]["container_path"] for key in secret_ids)
    mounts = value["mounts"]
    if not isinstance(mounts, list) or any(not isinstance(mount, dict) for mount in mounts):
        raise ValueError("evaluation original mount facts invalid")
    targets = [mount["target"] for mount in mounts]
    if len(targets) != len(expected) or targets != sorted(expected):
        raise ValueError("evaluation original mount facts incomplete")


class _CurrentEvaluationExecutionIdentityV1:
    """仅由读取原 fd0 的工厂生成；任何漂移后永久失效，重新恢复文件不能复活会话。"""

    def __init__(self, installation: dict[str, object], stdin_identity: os.stat_result) -> None:
        self._installation = installation
        self._stdin = stdin_identity
        self._pid = os.getpid()
        self._invalidated = False
        self._assets: tuple[os.stat_result, ...] | None = None

    async def require_current_manifest_digest(self) -> str:
        """在线程中核当前进程、挂载和安装文件身份；完整字节只在原输入建立时核验。

        返回:
            str: 同次 root 原安装绑定的 linux/amd64 manifest；不接目标或 expected 摘要。
        """
        if self._invalidated:
            raise ValueError("evaluation execution session invalidated")
        try:
            await asyncio.to_thread(self._require_current)
        except (OSError, ValueError, KeyError, TypeError):
            self._invalidated = True
            raise ValueError("evaluation execution identity unavailable") from None
        if self._invalidated:
            raise ValueError("evaluation execution session invalidated")
        return str(self._installation["linux_amd64_manifest_digest"])

    def _asset_paths(self) -> tuple[tuple[Path, bool], ...]:
        """固定安装输入沿原读取器定义取得，路径或评测正文不由运行报文提供。"""
        files = self._installation["files"]
        if not isinstance(files, dict):
            raise ValueError("evaluation files invalid")
        return (
            *((Path(name), False) for name, _maximum in _FIXED_FILES),
            *(((Path(KNOWLEDGE_EMBEDDING_INSTANCE_PATH), False),)
              if str(KNOWLEDGE_EMBEDDING_INSTANCE_PATH) in files else ()),
            (Path("/proc/self/exe"), True),
            (_BINDING_RECORD_ROOT / "knowledge-project-service-image-digest.json", False),
            *(((_BINDING_RECORD_ROOT / QUERY_DEPLOYMENT_RECORD_FILENAME_V1, False),)
              if self._installation["deployment_run_ref"] is not None else ()),
        )

    def _asset_metadata(self) -> tuple[os.stat_result, ...]:
        """检查设备、inode、权限、链接数、长度及修改时间；权限或 ACL 修改同样改变 ctime。"""
        return tuple(os.stat(path, follow_symlinks=kernel_link) for path, kernel_link in self._asset_paths())

    def _require_current(self) -> None:
        """首次完整验真并绑定文件快照，后续发现任何漂移即失效，不重算后继续原运行。"""
        value = self._installation
        proc = Path("/proc/self")
        if (os.getpid() != self._pid or not os.path.samestat(self._stdin, os.fstat(0))
                or _capture_process(proc) != value["process"]):
            raise ValueError("evaluation execution process changed")
        if _capture_mountinfo(proc) != value["mountinfo"]:
            raise ValueError("evaluation execution mount namespace changed")
        mounts = value["mounts"]
        if not isinstance(mounts, list):
            raise ValueError("evaluation execution mounts invalid")
        observed: list[dict[str, object]] = []
        for mount in mounts:
            if not isinstance(mount, dict) or not isinstance(mount.get("target"), str):
                raise ValueError("evaluation execution mount invalid")
            observed.append(_mount_identity(Path("/"), mount["target"]))
        if observed != mounts:
            raise ValueError("evaluation execution fixed inputs changed")
        before = self._asset_metadata()
        if self._assets is None:
            if _capture_files(Path("/"), proc) != value["files"]:
                raise ValueError("evaluation execution fixed inputs changed")
            # 原 image 检查已核定基线、probe、安装记录及实际镜像，此处复用同一检查结果。
            _require_original_image(value)
            after = self._asset_metadata()
            if not all(same_file_snapshot_v1(left, right) for left, right in zip(before, after, strict=True)):
                raise ValueError("evaluation installation changed during binding")
            self._assets = before
        elif not all(same_file_snapshot_v1(left, right) for left, right in zip(before, self._assets, strict=True)):
            raise ValueError("evaluation execution fixed inputs changed")
        if _capture_process(proc) != value["process"]:
            raise ValueError("evaluation execution process changed during check")


@dataclass(frozen=True, slots=True)
class EvaluationExecutionInputV1:
    """唯一 stdin 原规范字节及同一读取授予的进程内能力；不持久化、不代表评测通过。"""

    canonical_bytes: bytes
    execution_identity: _CurrentEvaluationExecutionIdentityV1


def read_evaluation_execution_input_v1() -> EvaluationExecutionInputV1:
    """固定入口最先读 fd0，一次 EOF 后才交原输入解析和候选查询；无文件或任意 Mapping 入口。

    返回:
        EvaluationExecutionInputV1: 不超过 1MiB 的原输入和仅属于当前 stdin/进程的实际身份能力。
    """
    if (
        os.name != "posix"
        or os.getuid() != EVALUATION_EXECUTION_UID_V1
        or os.getgid() != EVALUATION_EXECUTION_GID_V1
    ):
        raise ValueError("evaluation execution requires the fixed Linux account")
    before = os.fstat(0)
    if not stat.S_ISFIFO(before.st_mode):
        raise ValueError("evaluation input must be the original anonymous pipe")
    raw = bytearray()
    while True:
        block = os.read(0, min(65_536, EVALUATION_INPUT_MAXIMUM_BYTES_V1 + 1 - len(raw)))
        if not block:
            break
        raw.extend(block)
        if len(raw) > EVALUATION_INPUT_MAXIMUM_BYTES_V1:
            raise ValueError("evaluation input exceeds the fixed envelope limit")
    if not os.path.samestat(before, os.fstat(0)):
        raise ValueError("evaluation input replaced while reading")
    document: Mapping[str, object] = decode_canonical_json_object_v1(bytes(raw), field_name="evaluation_execution")
    installation = _validate_installation(document.get("execution_installation"))
    _require_run_binding(document, installation)
    identity = _CurrentEvaluationExecutionIdentityV1(installation, before)
    identity._require_current()
    return EvaluationExecutionInputV1(bytes(raw), identity)


def _require_run_binding(document: Mapping[str, object], installation: Mapping[str, object]) -> None:
    """原 stdin 运行引用必须等于宿主从已核容器标签取得的单次 Secret 执行引用。"""
    require_uuidv7_v1(document.get("run_ref"), field_name="evaluation_run_ref")
    if (document["run_ref"] != installation["evaluation_run_ref"]
            or document.get("purpose") != installation["execution_purpose"]):
        raise ValueError("evaluation input run differs from original container label")
