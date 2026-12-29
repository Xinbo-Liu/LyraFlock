"""评测宿主在 created 和实际 stdin 等待进程间核验同一 OCI、容器与固定安装输入。"""

from __future__ import annotations

import hashlib
import json
import os
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from agent_contracts.deployment.oci import (
    LocalLinuxAmd64ImageLockV1,
    verify_local_linux_amd64_image_v1,
)
from agent_contracts.deployment.runtime_layout import (
    EVALUATION_EXECUTION_GID_V1,
    EVALUATION_EXECUTION_UID_V1,
    KNOWLEDGE_CANDIDATE_LOCK_PATH,
    KNOWLEDGE_EVALUATION_POLICY_PATH,
    KNOWLEDGE_STATE_ROOT_PATH,
    KNOWLEDGE_VERSION_MANIFEST_SOURCE_PATH,
    TASK_MODEL_CONFIGURATION_PATH,
)
from agent_contracts.knowledge.primitives import require_uuidv7_v1
from host_filesystem.file_identity import validate_exact_regular_stat_v1
from host_filesystem.trusted_posix_path import read_trusted_root_regular_v1
from knowledge_base.adapters.evaluation.control_channel import EVALUATION_CONTROL_DIRECTORY_V1
from knowledge_base.adapters.evaluation.execution_configuration import (
    EVALUATION_PURPOSE_LABEL_V1,
    evaluation_installed_configuration_v1,
    evaluation_policy_source_v1,
    evaluation_task_profile_v1,
)
from knowledge_base.adapters.evaluation.execution_identity import (
    EVALUATION_ENTRYPOINT_V1,
    _capture_files,
    _capture_mountinfo,
    _capture_process,
    _mount_identity,
    _read_kernel,
    _status,
)
from knowledge_base.adapters.execution.deployment_paths import DeploymentPathsV1
from knowledge_base.adapters.execution.linux_launcher_proofs import CandidateLockedLauncherProofsV1
from knowledge_base.adapters.execution.root_tmpfs import require_root_tmpfs_directory_v1
from knowledge_base.adapters.filesystem.version_baseline import KnowledgeContractBaselineResolverV1
from knowledge_base.adapters.governance.binding_record_verifier import RootRuntimeBindingRecordVerifierV1
from knowledge_base.adapters.query.locked_tzdb import locked_tzdb_wheel_path_v1
from knowledge_base.domain.evaluation.evaluation_target import EvaluationExecutionPurposeV1
from knowledge_base.domain.foundation.version import KnowledgeContractBaselineV1
from runtime_control.container_identity import is_full_docker_container_id_v1
from runtime_control.docker import (
    DockerContainerLifecycleV1,
    DockerContainerSpecV1,
    DockerExecutionGuardV1,
    PosixBoundedDockerExecutorV1,
)

_IMAGE_BINDING = "knowledge-project-service-image-digest"


class EvaluationProducerNotReadyV1(RuntimeError):
    """同一原截止内尚未观察到固定 Python 正阻塞读取 fd0；不允许发送输入。"""


def _mapping(value: object) -> Mapping[str, object]:
    """要求真实 JSON 对象，不替缺字段或错误形状推导默认值。"""
    if not isinstance(value, dict):
        raise ValueError("evaluation host object invalid")
    return value


def _read_original(paths: DeploymentPathsV1, logical: Path, maximum: int) -> bytes:
    """用原部署能力稳定读取固定 root:root 0444 文件，保留隔离根的真实父链校验。"""
    return read_trusted_root_regular_v1(
        paths.host_path(logical), mode=0o444, maximum_bytes=maximum, approved_root=paths.approved_root,
    )


def _inspect(
    executor: PosixBoundedDockerExecutorV1, guard: DockerExecutionGuardV1, *arguments: str,
) -> dict[str, object]:
    """固定本机 Docker 只读命令沿原生命周期 FD 和 BOOTTIME 截止执行。"""
    result = executor.run_guarded((str(executor.docker_binary_v1), *arguments), guard=guard, check=True)
    value = json.loads(result.stdout)
    if result.stderr or not isinstance(value, list) or len(value) != 1 or not isinstance(value[0], dict):
        raise ValueError("evaluation Docker inspection unavailable")
    return value[0]


def _container_configuration_v1(row: Mapping[str, object]) -> dict[str, object]:
    """按挂载目标比较完整配置；OOM 禁用的空值与 false 均表示保留内核 OOM 处理。"""
    host = dict(_mapping(row["HostConfig"]))
    if host.get("OomKillDisable") is None:
        host["OomKillDisable"] = False
    mounts = row["Mounts"]
    if not isinstance(mounts, list):
        raise ValueError("evaluation container mounts invalid")
    return {
        **{key: row[key] for key in ("Config", "Image", "Path", "Args")},
        "HostConfig": host,
        "Mounts": sorted(mounts, key=lambda item: str(_mapping(item)["Destination"])),
    }


def evaluation_create_command_v1(
    executor: PosixBoundedDockerExecutorV1, spec: DockerContainerSpecV1,
) -> tuple[str, ...]:
    """复用唯一安全 create 构造器，仅此固定评测入口额外打开原标准输入。

    参数:
        executor（PosixBoundedDockerExecutorV1）表示原本机有界 Docker 执行器。
        spec（DockerContainerSpecV1）表示由受信宿主从当前候选形成的固定评测容器规格。

    返回:
        tuple[str, ...]: 原 create argv 加唯一 --interactive；无自由 flags。
    """
    if spec.entrypoint != EVALUATION_ENTRYPOINT_V1 or (spec.uid, spec.gid) != (
        EVALUATION_EXECUTION_UID_V1,
        EVALUATION_EXECUTION_GID_V1,
    ):
        raise ValueError("evaluation fixed entrypoint required")
    command = executor.create_command(spec)
    return (*command[:2], "--interactive", *command[2:])


def _require_spec(spec: DockerContainerSpecV1, document: Mapping[str, object], paths: DeploymentPathsV1) -> None:
    """候选锁完整约束资源和挂载闭集；动态网络的真实地址由宿主受信规格及 inspect 双向核对。"""
    policies = _mapping(document["fixed_policies"])
    purpose = EvaluationExecutionPurposeV1(spec.labels.get(EVALUATION_PURPOSE_LABEL_V1, "version_evaluation"))
    profile = evaluation_task_profile_v1(document, purpose)
    if (
        profile["task_code"] != "kb-release-evaluation-once"
        or spec.entrypoint != EVALUATION_ENTRYPOINT_V1
        or (spec.uid, spec.gid) != (EVALUATION_EXECUTION_UID_V1, EVALUATION_EXECUTION_GID_V1)
        or profile["uid"] != spec.uid
        or profile["gid"] != spec.gid
        or spec.cpu_limit != profile["cpu_limit"]
        or spec.memory_limit != profile["memory_limit"]
        or spec.pids_limit != profile["pids_limit"]
        or spec.added_capabilities
    ):
        raise ValueError("evaluation candidate profile mismatch")
    installed = evaluation_installed_configuration_v1(document, paths, purpose)
    addresses = installed["network_addresses"]
    assert isinstance(addresses, list)
    expected_addresses = {(str(item).partition(":")[0], str(item).partition(":")[2]) for item in addresses}
    if set(spec.network_plan.network_addresses) != expected_addresses:
        raise ValueError("evaluation addresses differ from registered deployment")
    temporary = _mapping(profile["temporary_storage"])
    if (len(spec.tmpfs_mounts) != 1 or spec.tmpfs_mounts[0].target.value != temporary["path"]
            or spec.tmpfs_mounts[0].size_mib != temporary["size_mib"]
            or spec.tmpfs_mounts[0].create_option_v1
            != (
                "rw,nodev,noexec,nosuid,size=1024m,mode=0700,"
                f"uid={EVALUATION_EXECUTION_UID_V1},gid={EVALUATION_EXECUTION_GID_V1}"
            )):
        raise ValueError("evaluation temporary storage mismatch")
    read_only = tuple(_mapping(installed["read_only_sources"]))
    read_write = profile["read_write_mounts"]
    secret_ids = profile["file_secret_ids"]
    if (not isinstance(read_write, list) or not isinstance(secret_ids, list)
            or not all(isinstance(item, str) for item in (*read_only, *read_write, *secret_ids))):
        raise ValueError("evaluation mount contract invalid")
    expected = {target: False for target in read_only}
    expected.update({target: True for target in read_write})
    secrets = _mapping(_mapping(policies["secret_files"])["entries"])
    delivery = _mapping(profile["secret_delivery"])
    run_ref = spec.labels.get(str(delivery["run_ref_label"]))
    require_uuidv7_v1(run_ref, field_name="evaluation_run_ref")
    sources = {
        target: Path(str(source).replace("<outbox_ref>", str(run_ref)))
        for target, source in _mapping(installed["read_only_sources"]).items()
    }
    sources.update({target: paths.host_path(Path(target)) for target in read_write})
    sources[str(KNOWLEDGE_EVALUATION_POLICY_PATH)] = evaluation_policy_source_v1(document, paths, str(run_ref), purpose)
    consumer_root = paths.host_path(Path(str(delivery["directory_template"]).replace("<outbox_ref>", str(run_ref))))
    require_root_tmpfs_directory_v1(consumer_root)
    for secret_id in secret_ids:
        secret = _mapping(secrets[secret_id])
        target = str(secret["container_path"])
        expected[target] = False
        sources[target] = consumer_root / secret_id
        validate_exact_regular_stat_v1(os.lstat(sources[target]), owner_uid=spec.uid, owner_gid=spec.gid, mode=0o400)
    channel = _mapping(profile["control_channel"])
    if channel["directory"] != str(EVALUATION_CONTROL_DIRECTORY_V1) or channel["transport"] != "unix_stream":
        raise ValueError("evaluation control channel binding invalid")
    if purpose is EvaluationExecutionPurposeV1.VERSION_EVALUATION:
        model_configuration_target = str(TASK_MODEL_CONFIGURATION_PATH)
        validate_exact_regular_stat_v1(
            os.lstat(sources[model_configuration_target]), owner_uid=0, owner_gid=0, mode=0o444,
        )
    if {mount.target: mount.writable for mount in spec.mounts} != expected:
        raise ValueError("evaluation mount targets differ from candidate")
    wheel = _mapping(_mapping(policies["import_package_processing"])["tzdb"])
    wheel_target = str(locked_tzdb_wheel_path_v1(wheel))
    for mount in spec.mounts:
        if mount.target == wheel_target:
            # 已锁 wheel 允许复用原离线资产原文件，不复制资产或授予任意目录。
            raw = read_trusted_root_regular_v1(
                mount.source, mode=0o444, maximum_bytes=1_048_576, approved_root=paths.approved_root,
            )
            if hashlib.sha256(raw).hexdigest() != wheel["wheel_sha256"] or len(raw) != wheel["wheel_size_bytes"]:
                raise ValueError("evaluation original tzdb wheel mismatch")
        elif mount.source != sources[mount.target]:
            raise ValueError("evaluation mount host source differs from fixed deployment")


@dataclass(slots=True)
class PreparedEvaluationContainerIdentityV1:
    """宿主持有到输入发送结束的原 created 快照；它不能赋予子进程 Docker 权限。"""

    _executor: PosixBoundedDockerExecutorV1
    _spec: DockerContainerSpecV1
    _container_id: str
    _paths: DeploymentPathsV1
    _guard: DockerExecutionGuardV1
    _created: dict[str, object]
    _baseline: KnowledgeContractBaselineV1
    _source_commit: str
    _manifest: str
    _consumed: bool = False
    _producer_host_pid: int | None = None
    _producer_process: dict[str, object] | None = None

    def require_control_peer(self, pid: int) -> None:
        """只承认已经核定并收到原 stdin 的 Python；连接重建仍核启动时间和命名空间。"""
        if (not self._consumed or pid != self._producer_host_pid
                or _capture_process(Path("/proc") / str(pid)) != self._producer_process):
            raise ValueError("evaluation control peer differs from original producer")

    def execution_installation(self) -> dict[str, object]:
        """只对同一实际 Python 正在读取 stdin 的实例生成一次安装事实；不接受调用方摘要。

        返回:
            dict[str, object]: 放入原一次性输入 execution_installation 的实际事实；未形成新的证明记录。
        """
        if self._consumed:
            raise ValueError("evaluation installation input already issued")
        self._paths.require_unchanged()
        row = _inspect(self._executor, self._guard, "inspect", self._container_id)
        state = _mapping(row["State"])
        if state.get("Status") == "created":
            raise EvaluationProducerNotReadyV1("evaluation producer not started")
        if (row.get("Id") != self._container_id or state.get("Status") != "running"
                or state.get("Running") is not True or row.get("RestartCount") != 0
                or _container_configuration_v1(row) != _container_configuration_v1(self._created)
                or not self._spec.network_plan.matches_inspect_networks_v1(
                    _mapping(row["NetworkSettings"])["Networks"], lifecycle=DockerContainerLifecycleV1.RUNNING,
                )):
            raise ValueError("evaluation running container changed")
        init_pid = state.get("Pid")
        if type(init_pid) is not int or init_pid <= 0:
            raise ValueError("evaluation init process missing")
        init = Path("/proc") / str(init_pid)
        if _status(init).get("NSpid", ("",))[-1] != "1":
            raise ValueError("evaluation actual init namespace invalid")
        children_raw = (init / "task" / str(init_pid) / "children").read_text(encoding="ascii").split()
        if not children_raw:
            raise EvaluationProducerNotReadyV1("evaluation Python child not started")
        if len(children_raw) != 1 or not children_raw[0].isascii() or not children_raw[0].isdecimal():
            raise ValueError("evaluation init child not unique")
        proc = Path("/proc") / children_raw[0]
        # 仅 amd64、固定 read(0,...) 系统调用；不是由名字猜测正在读取本输入。
        syscall = _read_kernel(proc / "syscall", 4096).decode("ascii").split()
        if len(syscall) < 2 or syscall[:2] != ["0", "0x0"]:
            raise EvaluationProducerNotReadyV1("evaluation Python not waiting on original stdin")
        process = _capture_process(proc)
        root = proc / "root"
        mountinfo = _capture_mountinfo(proc)
        mounts = [
            _mount_identity(root, mount.target)
            for mount in sorted(self._spec.mounts, key=lambda item: item.target)
        ]
        files = _capture_files(root, proc)
        if (
            _mapping(files[str(KNOWLEDGE_CANDIDATE_LOCK_PATH)])["sha256"] != self._baseline.candidate_lock_digest
            or _mapping(files[str(KNOWLEDGE_VERSION_MANIFEST_SOURCE_PATH)])["sha256"]
            != self._baseline.version_manifest_digest
        ):
            raise ValueError("evaluation mounted baseline differs from host")
        if KnowledgeContractBaselineResolverV1(deployment_paths=self._paths).resolve() != self._baseline:
            raise ValueError("evaluation host baseline changed")
        if _capture_process(proc) != process or _capture_mountinfo(proc) != mountinfo:
            raise ValueError("evaluation producer changed before input")
        final = _inspect(self._executor, self._guard, "inspect", self._container_id)
        if (_container_configuration_v1(final) != _container_configuration_v1(row)
                or any(final.get(key) != row.get(key) for key in ("State", "RestartCount", "NetworkSettings"))):
            raise ValueError("evaluation container changed before input")
        self._paths.require_unchanged()
        self._producer_host_pid, self._producer_process = int(children_raw[0]), process
        self._consumed = True
        return {
            "schema_version": 1, "container_id": self._container_id, "image_reference": self._spec.image_reference,
            "image_id": row["Image"], "linux_amd64_manifest_digest": self._manifest,
            "source_commit": self._source_commit, "deployment_run_ref": self._paths.run_ref,
            "evaluation_run_ref": self._spec.labels["outbox_ref"],
            "execution_purpose": self._spec.labels.get(EVALUATION_PURPOSE_LABEL_V1, "version_evaluation"),
            "baseline": self._baseline.to_json_object(), "process": process, "mountinfo": mountinfo,
            "mounts": mounts, "files": files,
        }


def prepare_evaluation_container_identity_v1(
    executor: PosixBoundedDockerExecutorV1, spec: DockerContainerSpecV1, container_id: str,
    deployment_paths: DeploymentPathsV1, guard: DockerExecutionGuardV1,
) -> PreparedEvaluationContainerIdentityV1:
    """启动前沿既有完整 OCI probe/记录及原 Docker created verifier 绑定唯一实例。

    参数:
        executor（PosixBoundedDockerExecutorV1）表示固定本机 Docker 执行器，不给子进程 socket。
        spec（DockerContainerSpecV1）表示宿主从候选装配的原 create 规格；业务输入不能传入。
        container_id（str）表示实际 create 返回的完整 ID，不能用任务标签查找替代。
        deployment_paths（DeploymentPathsV1）表示宿主仍持有的实际批准目录能力。
        guard（DockerExecutionGuardV1）表示本次父生命周期和原 BOOTTIME 截止，不新增计时预算。

    返回:
        PreparedEvaluationContainerIdentityV1: 只可为同一容器生成一次安装投影的宿主边界。
    """
    if os.name != "posix" or os.getuid() != 0 or not is_full_docker_container_id_v1(container_id):
        raise ValueError("evaluation host requires root and full container identity")
    deployment_paths.require_unchanged()
    baseline = KnowledgeContractBaselineResolverV1(deployment_paths=deployment_paths).resolve()
    document = _mapping(json.loads(_read_original(
        deployment_paths, Path(KNOWLEDGE_CANDIDATE_LOCK_PATH), 1_048_576,
    )))
    _require_spec(spec, document, deployment_paths)
    executor.verify_created(container_id, spec, expected_network_plan=spec.network_plan, guard=guard)
    row = _inspect(executor, guard, "inspect", container_id)
    config = _mapping(row["Config"])
    host = _mapping(row["HostConfig"])
    # 单次 attach 断开即关闭 stdin，使原输入结束或宿主退出都能传递 EOF。
    if config.get("OpenStdin") is not True or config.get("Tty") is not False or config.get("StdinOnce") is not True:
        raise ValueError("evaluation original stdin configuration invalid")
    if (host.get("PidMode") != "" or host.get("IpcMode") != "private" or host.get("CgroupnsMode") != "private"
            or host.get("UTSMode") != "" or host.get("UsernsMode") != "" or host.get("GroupAdd")
            or host.get("VolumesFrom") or host.get("Links") or config.get("Healthcheck")):
        raise ValueError("evaluation namespace or extra process configuration invalid")
    proofs = CandidateLockedLauncherProofsV1(deployment_paths=deployment_paths)
    verifier = RootRuntimeBindingRecordVerifierV1(
        {_IMAGE_BINDING: proofs.prove_project_image}, deployment_paths=deployment_paths,
    )
    actual = verifier.verify(_IMAGE_BINDING, baseline=baseline, observed_at=datetime.now(UTC))
    manifest = actual.require_sha256_evidence("final_linux_amd64_manifest_digest")
    image = _inspect(executor, guard, "image", "inspect", spec.image_reference)
    verify_local_linux_amd64_image_v1(LocalLinuxAmd64ImageLockV1(spec.image_reference, manifest), json.dumps([image]))
    manifest_bytes = _read_original(
        deployment_paths,
        Path(KNOWLEDGE_STATE_ROOT_PATH / "oci/project-service/blobs/sha256") / manifest.removeprefix("sha256:"),
        16_777_216,
    )
    if "sha256:" + hashlib.sha256(manifest_bytes).hexdigest() != manifest:
        raise ValueError("evaluation OCI manifest changed after original probe")
    config_digest = _mapping(_mapping(json.loads(manifest_bytes))["config"])["digest"]
    if image.get("Id") != config_digest or row.get("Image") != config_digest:
        raise ValueError("evaluation actual container is not the verified OCI config")
    if time.clock_gettime_ns(time.CLOCK_BOOTTIME) >= guard.deadline_boottime_ns:
        raise TimeoutError("evaluation original execution deadline elapsed")
    return PreparedEvaluationContainerIdentityV1(
        executor, spec, container_id, deployment_paths, guard, row, baseline,
        str(actual.evidence["source_commit"]), manifest,
    )
