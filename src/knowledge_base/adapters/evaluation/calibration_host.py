"""受控校准宿主复用评测容器、私有控制通道与实际进程核验；成功退出并清理后才返回发布输入。"""

from __future__ import annotations

import asyncio
import json
import os
import stat
import sys
import time
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

from agent_contracts.deployment.runtime_layout import (
    KNOWLEDGE_EVALUATION_POLICY_PATH,
)
from agent_contracts.foundation.exceptions import await_owned_task, create_boundary_task, preserve_boundary_control_flow
from agent_contracts.knowledge.primitives import KnowledgeContractError
from host_filesystem.trusted_posix_path import open_trusted_root_parent_v1, read_trusted_root_regular_v1
from knowledge_base.adapters.evaluation.control_channel import (
    EVALUATION_CONTROL_DIRECTORY_V1,
    serve_evaluation_control_v1,
)
from knowledge_base.adapters.evaluation.execution_configuration import (
    EVALUATION_PURPOSE_LABEL_V1,
    evaluation_installed_configuration_v1,
    evaluation_policy_source_v1,
    evaluation_task_profile_v1,
)
from knowledge_base.adapters.evaluation.execution_host import (
    EvaluationProducerNotReadyV1,
    evaluation_create_command_v1,
    prepare_evaluation_container_identity_v1,
)
from knowledge_base.adapters.evaluation.execution_identity import EVALUATION_ENTRYPOINT_V1
from knowledge_base.adapters.evaluation.host_control import (
    EvaluationHostControlV1,
    open_evaluation_host_control_v1,
)
from knowledge_base.adapters.evaluation.host_execution import (
    read_evaluation_container_observation_v1,
    stop_evaluation_container_v1,
    write_evaluation_failure_location_v1,
)
from knowledge_base.adapters.execution._docker_attach import start_evaluation_docker_attach_v1
from knowledge_base.adapters.execution.container_policy import (
    LYRAFLOCK_KB_EXCLUSIVE_LABEL_NAMESPACES_V1,
    LYRAFLOCK_KB_IMMUTABLE_IMAGE_LABEL_FIELDS_V1,
)
from knowledge_base.adapters.execution.deployment_paths import DeploymentPathsV1
from knowledge_base.adapters.execution.root_tmpfs import require_root_tmpfs_directory_v1
from knowledge_base.adapters.filesystem.backend_binding_files import (
    read_application_reader_uid_v1,
    set_backend_record_acl_v1,
)
from knowledge_base.domain.evaluation.evaluation_target import EvaluationExecutionPurposeV1
from knowledge_base.domain.query.models import QuerySufficiencyThresholdsV1
from knowledge_base.evaluation.calibration_execution import calibration_development_thresholds_v1
from knowledge_base.evaluation.execution_input import CalibrationSelectionV1, EvaluationRunDescriptorV1
from knowledge_base.evaluation.policy import build_evaluation_policy_v1
from runtime_control.container_identity import is_full_docker_container_id_v1
from runtime_control.docker import (
    DockerBindMountV1,
    DockerContainerSpecV1,
    DockerExecutionGuardV1,
    DockerNetworkPlanV1,
    DockerTmpfsModeV1,
    DockerTmpfsMountV1,
    DockerTmpfsOptionV1,
    DockerTmpfsTargetV1,
    PosixBoundedDockerExecutorV1,
)


def _object(value: object) -> Mapping[str, object]:
    """宿主只解释候选中的完整对象，不以默认值补全部署能力。"""
    if not isinstance(value, dict):
        raise KnowledgeContractError("calibration_host_configuration_invalid")
    return value


def _inspect(executor: PosixBoundedDockerExecutorV1, *arguments: str) -> Mapping[str, object]:
    """读取一个本机 Docker 对象；不接受多个候选并猜测其中身份。"""
    result = executor.run((str(executor.docker_binary_v1), *arguments), 30, True)
    rows = json.loads(result.stdout)
    if result.stderr or not isinstance(rows, list) or len(rows) != 1:
        raise KnowledgeContractError("calibration_host_inspection_invalid")
    return _object(rows[0])


def _write_private(path: Path, raw: bytes, *, uid: int, gid: int, application_uid: int | None = None) -> None:
    """只在已创建的 root 私有目录内创建单链接文件；策略具有原安装读者 ACL。"""
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        os.fchown(descriptor, uid, gid)
        os.fchmod(descriptor, 0o440 if application_uid is not None else 0o400)
        if application_uid is not None:
            set_backend_record_acl_v1(descriptor, application_uid=application_uid)
        if os.write(descriptor, raw) != len(raw):
            raise OSError("calibration input short write")
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


@dataclass(frozen=True, slots=True)
class CalibrationPublicationInputV1:
    """两个实际容器完成且已清理后的最终策略与五字段证据；本对象不代表已经发布。"""

    policy_canonical_bytes: bytes
    evidence: Mapping[str, object]


def _prepare_spec(
    document: Mapping[str, object], paths: DeploymentPathsV1, descriptor: EvaluationRunDescriptorV1,
    policy: bytes, image_reference: str, directory: Path,
) -> DockerContainerSpecV1:
    """校准仅取得候选明确登记的查询权限；不挂载模型凭据或评测会话数据库。"""
    policies = _object(document["fixed_policies"])
    profile = evaluation_task_profile_v1(document, descriptor.purpose)
    configured = evaluation_installed_configuration_v1(document, paths, descriptor.purpose)
    sources = _object(configured["read_only_sources"])
    mounts = {
        target: Path(str(source).replace("<outbox_ref>", descriptor.run_ref)) for target, source in sources.items()
    }
    policy_source = evaluation_policy_source_v1(document, paths, descriptor.run_ref, descriptor.purpose)
    if policy_source.parent != directory:
        raise KnowledgeContractError("calibration_private_directory_mismatch")
    _write_private(policy_source, policy, uid=0, gid=0, application_uid=read_application_reader_uid_v1(paths))
    mounts[str(KNOWLEDGE_EVALUATION_POLICY_PATH)] = policy_source
    uid, gid = int(str(profile["uid"])), int(str(profile["gid"]))
    channel = str(_object(profile["control_channel"])["directory"])
    control_directory = mounts[channel]
    if control_directory.parent != directory:
        raise KnowledgeContractError("calibration_control_directory_mismatch")
    # 宿主创建 socket；容器只遍历只读挂载，连接权限由 socket 的原生产者身份限定。
    control_directory.mkdir(mode=0o755)
    control_directory.chmod(0o755)
    registry = _object(policies["secret_files"])
    entries = _object(registry["entries"])
    keys = profile["file_secret_ids"]
    if not isinstance(keys, list) or any(not isinstance(key, str) for key in keys):
        raise KnowledgeContractError("calibration_secret_registry_invalid")
    for key in keys:
        entry = _object(entries[str(key)])
        source = paths.host_path(Path(str(entry["host_path"])))
        if (entry["storage_class"] != "host_static" or source.name != key
                or source.parent != paths.host_path(Path(str(_object(registry["host_static"])["root_path"])))):
            raise KnowledgeContractError("calibration_secret_registry_invalid")
        raw = bytearray(read_trusted_root_regular_v1(source, mode=int(str(entry["host_mode"]), 8),
            maximum_bytes=8192, approved_root=paths.approved_root))
        try:
            target = directory / str(key)
            _write_private(target, bytes(raw), uid=uid, gid=gid)
            mounts[str(entry["container_path"])] = target
        finally:
            raw[:] = b"\x00" * len(raw)
    labels = {str(_object(profile["secret_delivery"])["run_ref_label"]): descriptor.run_ref,
              EVALUATION_PURPOSE_LABEL_V1: descriptor.purpose.value,
              "com.lyraflock-kb.binding-id": "first-release-sufficiency-thresholds"}
    if paths.run_ref is not None:
        labels["com.lyraflock-kb.run-ref"] = paths.run_ref
    temporary = _object(profile["temporary_storage"])
    options = temporary["mount_options"]
    networks = configured["network_addresses"]
    if not isinstance(options, list) or not isinstance(networks, list) or profile["read_write_mounts"] != []:
        raise KnowledgeContractError("calibration_profile_invalid")
    return DockerContainerSpecV1(
        image_reference=image_reference,
        entrypoint=EVALUATION_ENTRYPOINT_V1,
        uid=uid,
        gid=gid,
        cpu_limit=str(profile["cpu_limit"]),
        memory_limit=str(profile["memory_limit"]),
        pids_limit=int(str(profile["pids_limit"])),
        tmpfs_mounts=(
            DockerTmpfsMountV1(
                DockerTmpfsTargetV1(str(temporary["path"])),
                int(str(temporary["size_mib"])),
                uid,
                gid,
                DockerTmpfsModeV1(str(temporary["mode"])),
                tuple(DockerTmpfsOptionV1(str(item)) for item in options),
            ),
        ),
        labels=labels,
        managed_label_fields=frozenset(labels),
        mounts=tuple(DockerBindMountV1(source, target, False) for target, source in mounts.items()),
        environment=(("NVIDIA_VISIBLE_DEVICES", "void"),),
        single_environment_keys=frozenset({"NVIDIA_VISIBLE_DEVICES"}),
        forbidden_environment_keys=frozenset({"PYTHONPATH", "PYTHONHOME", "LD_PRELOAD", "LD_LIBRARY_PATH"}),
        network_plan=DockerNetworkPlanV1.static_addresses_v1(
            tuple((str(item).partition(":")[0], str(item).partition(":")[2]) for item in networks)
        ),
        exclusive_label_namespaces=LYRAFLOCK_KB_EXCLUSIVE_LABEL_NAMESPACES_V1,
        inherited_image_label_fields=LYRAFLOCK_KB_IMMUTABLE_IMAGE_LABEL_FIELDS_V1,
    )


async def _execute_phase(
    document: Mapping[str, object], paths: DeploymentPathsV1, control: EvaluationHostControlV1,
    descriptor: EvaluationRunDescriptorV1, policy: bytes, image_reference: str,
    executor: PosixBoundedDockerExecutorV1, deadline: int,
) -> Mapping[str, object]:
    """一个阶段占用一个新私有目录及容器；取消、失败和成功均核精确归属后回收。"""
    directory = evaluation_policy_source_v1(document, paths, descriptor.run_ref, descriptor.purpose).parent
    configuration = evaluation_installed_configuration_v1(document, paths, descriptor.purpose)
    control_directory = Path(str(_object(configuration["read_only_sources"])[str(EVALUATION_CONTROL_DIRECTORY_V1)])
                             .replace("<outbox_ref>", descriptor.run_ref))
    if control_directory.parent != directory:
        raise KnowledgeContractError("calibration_control_directory_mismatch")
    with open_trusted_root_parent_v1(directory, approved_root=paths.approved_root) as (parent, leaf):
        require_root_tmpfs_directory_v1(directory.parent)
        os.mkdir(leaf, mode=0o700, dir_fd=parent.descriptor)
    directory_identity = directory.stat()
    read_fd, lifetime_fd = os.pipe2(os.O_CLOEXEC)
    guard = DockerExecutionGuardV1(deadline, (read_fd,))
    container_id: str | None = None
    create_attempted = False
    attached: asyncio.subprocess.Process | None = None
    spec: DockerContainerSpecV1 | None = None
    failure: BaseException | None = None

    async def guarded[T](function: Callable[..., T], *arguments: object, **keywords: object) -> T:
        """取消时先撤销原 Docker 预算，再等待真实线程退出，之后才允许清理目录。"""
        nonlocal lifetime_fd
        pending = create_boundary_task(asyncio.to_thread(function, *arguments, **keywords))
        try:
            return await asyncio.shield(pending)
        except asyncio.CancelledError as cancellation:
            if lifetime_fd >= 0:
                os.close(lifetime_fd)
                lifetime_fd = -1
            try:
                await await_owned_task(pending)
            except BaseException:
                if not pending.done():
                    raise
            failure = None if pending.cancelled() else pending.exception()
            if failure is not None:
                raise BaseExceptionGroup("calibration_guarded_operation_failed", [cancellation, failure]) from None
            raise cancellation

    try:
        spec = await guarded(_prepare_spec, document, paths, descriptor, policy, image_reference, directory)
        executor.require_image_volume_targets_covered(spec)
        network_ids = {name: _inspect(executor, "network", "inspect", name)["Id"]
                       for name, _address in spec.network_plan.network_addresses}
        create_command = evaluation_create_command_v1(executor, spec)
        create_attempted = True
        created = await guarded(executor.run_guarded, create_command, guard=guard, check=True)
        container_id = created.stdout.strip()
        if not is_full_docker_container_id_v1(container_id):
            container_id = None
            raise KnowledgeContractError("calibration_container_identity_missing")
        await guarded(executor.connect_secondary_networks, container_id, spec.network_plan)
        prepared = await guarded(prepare_evaluation_container_identity_v1,
            executor, spec, container_id, paths, guard)
        for name, identity in network_ids.items():
            if _inspect(executor, "network", "inspect", name)["Id"] != identity:
                raise KnowledgeContractError("calibration_network_changed")
        async with asyncio.timeout(max(0, (deadline - time.clock_gettime_ns(time.CLOCK_BOOTTIME)) / 1e9)):
            async with serve_evaluation_control_v1(
                control_directory, control, require_peer=prepared.require_control_peer
            ):
                attached = await start_evaluation_docker_attach_v1(executor, container_id)
                while True:
                    if attached.returncode is not None:
                        raise KnowledgeContractError("calibration_producer_exited_before_input")
                    try:
                        installation = await guarded(prepared.execution_installation)
                        break
                    except EvaluationProducerNotReadyV1:
                        await asyncio.sleep(0.05)
                assert attached.stdin is not None
                attached.stdin.write(descriptor.canonical_bytes(execution_installation=installation))
                await attached.stdin.drain()
                attached.stdin.close()
                attach_exit_code = await attached.wait()
        actual = await asyncio.to_thread(read_evaluation_container_observation_v1, executor, container_id)
        if actual.exit_code != 0:
            await asyncio.to_thread(write_evaluation_failure_location_v1, executor, container_id)
        status = await control.handle({"action": "status"})
        if (attach_exit_code != 0 or actual.exit_code != 0 or actual.out_of_memory
                or status.get("completed") is not True or set(status) != {"completed", "result", "report"}):
            if isinstance(status.get("report"), dict):
                # 成功只返回发布输入，保持探针成功通道静默；失败保留无正文的样本观察供定位。
                print(json.dumps({"calibration_phase": descriptor.purpose.value,
                                  "execution_completed": status.get("completed") is True,
                                  "report": status["report"]}, ensure_ascii=False, sort_keys=True), file=sys.stderr)
            raise KnowledgeContractError("calibration_execution_failed")
        result = dict(_object(status["result"]))
        for name, identity in network_ids.items():
            if _inspect(executor, "network", "inspect", name)["Id"] != identity:
                raise KnowledgeContractError("calibration_network_changed")
    except BaseException as error:
        failure = error
        raise
    finally:
        if lifetime_fd >= 0:
            os.close(lifetime_fd)
        async def finish() -> None:
            """独立回收本进程 attach；容器归属或回收失败时保留私有输入供原实例对账。"""
            nonlocal container_id
            failures: list[BaseException] = []
            try:
                if create_attempted and container_id is None and spec is not None:
                    # create 应答中断时，先按原镜像与运行标签找回实例，再决定是否清理私有输入。
                    recovered = await asyncio.to_thread(executor.find_owned_container_ids,
                        image_reference=spec.image_reference, labels=spec.labels)
                    if len(recovered) != 1:
                        raise KnowledgeContractError("calibration_container_reconciliation_failed")
                    container_id = recovered[0]
                if container_id is not None and spec is not None:
                    await asyncio.to_thread(executor.verify_owned_container_identity, container_id,
                        image_reference=spec.image_reference, labels=spec.labels,
                        exclusive_label_namespaces=spec.exclusive_label_namespaces,
                        inherited_image_label_fields=spec.inherited_image_label_fields)
                    await asyncio.to_thread(stop_evaluation_container_v1, executor, container_id)
                    if not await asyncio.to_thread(executor.remove_and_require_absent, container_id):
                        raise KnowledgeContractError("calibration_container_cleanup_failed")
            except BaseException as error:
                failures.append(error)
            try:
                if attached is not None and attached.returncode is None:
                    if attached.stdin is not None:
                        attached.stdin.close()
                    with suppress(ProcessLookupError):
                        attached.kill()
                    async with asyncio.timeout(5):
                        await attached.wait()
            except BaseException as error:
                failures.append(error)
            try:
                if not failures:
                    if not os.path.samestat(directory_identity, directory.lstat()):
                        raise KnowledgeContractError("calibration_directory_changed")
                    # 私有根仅由本进程创建；按实际创建成员核类型后逐项移除，不递归删除未知目录。
                    for child in directory.iterdir():
                        metadata = child.lstat()
                        if stat.S_ISDIR(metadata.st_mode) and child == control_directory:
                            child.rmdir()
                        elif stat.S_ISREG(metadata.st_mode) and metadata.st_nlink == 1:
                            child.unlink()
                        else:
                            raise KnowledgeContractError("calibration_private_cleanup_unknown")
                    directory.rmdir()
            except BaseException as error:
                failures.append(error)
            try:
                os.close(read_fd)
            except BaseException as error:
                failures.append(error)
            if len(failures) == 1 and not isinstance(failures[0], asyncio.CancelledError):
                raise failures[0]
            if failures:
                raise BaseExceptionGroup("calibration_resource_cleanup_failed", failures) from None

        cleanup = create_boundary_task(finish())
        try:
            await await_owned_task(cleanup)
        except BaseException as cleanup_error:
            cleanup_failure = cleanup_error if cleanup.cancelled() else cleanup.exception()
            if cleanup_failure is not None:
                if failure is not None:
                    raise BaseExceptionGroup(
                        "calibration_finalization_failed", [failure, cleanup_error],
                    ) from (cleanup_failure if cleanup_failure is not cleanup_error else None)
                if cleanup_failure is not cleanup_error:
                    raise cleanup_error from cleanup_failure
                raise
            if failure is None or preserve_boundary_control_flow(failure) is None:
                raise
    return result


async def execute_calibration_in_project_v1(
    *, document: Mapping[str, object], paths: DeploymentPathsV1, selection: CalibrationSelectionV1,
    platform_digest: str, config_digest: str,
) -> CalibrationPublicationInputV1:
    """以同一候选和开发集完成采集、阈值计算及最终重放；不写策略或绑定记录。"""
    paths.require_unchanged()
    policies = _object(document["fixed_policies"])
    profile = evaluation_task_profile_v1(document, EvaluationExecutionPurposeV1.CALIBRATION_COLLECT)
    executor = PosixBoundedDockerExecutorV1(docker_binary=Path("/usr/bin/docker"))
    image = _inspect(executor, "image", "inspect", config_digest)
    references = image.get("RepoDigests")
    if not isinstance(references, list) or image.get("Id") != config_digest:
        raise KnowledgeContractError("calibration_image_unavailable")
    immutable = sorted(ref for ref in references if isinstance(ref, str) and ref.endswith("@" + platform_digest))
    if not immutable:
        raise KnowledgeContractError("calibration_image_unavailable")
    deadline = time.clock_gettime_ns(time.CLOCK_BOOTTIME) + int(str(profile["maximum_runtime_seconds"])) * 1_000_000_000
    environment = {"target_platform": "linux/amd64", "execution_profile": dict(profile),
                   "deployment_environment": "isolated_test" if paths.approved_root is not None else "production"}
    thresholds: Mapping[str, object] = calibration_development_thresholds_v1()
    previous: EvaluationRunDescriptorV1 | None = None
    dataset_digest: str | None = None
    final_policy = b""
    evidence: Mapping[str, object] = {}
    for purpose in (EvaluationExecutionPurposeV1.CALIBRATION_COLLECT, EvaluationExecutionPurposeV1.CALIBRATION_REPLAY):
        policy = build_evaluation_policy_v1(candidate_sufficiency=_object(policies["sufficiency"]),
            threshold_values=thresholds, evaluator_artifact_digest=platform_digest, reference_environment=environment)
        async with open_evaluation_host_control_v1(paths) as control:
            descriptor = await control.prepare_calibration(
                selection,
                paths=paths,
                purpose=purpose,
                policy=policy,
                artifact_digest=platform_digest,
                deadline_boottime_ns=deadline,
            )
            if previous is not None and (
                descriptor.target != previous.target
                or control.dataset_identity_digest != dataset_digest
            ):
                raise KnowledgeContractError("calibration_frozen_inputs_changed")
            previous, dataset_digest = descriptor, control.dataset_identity_digest
            result = await _execute_phase(
                document, paths, control, descriptor, policy, immutable[0], executor, deadline
            )
        if purpose is EvaluationExecutionPurposeV1.CALIBRATION_COLLECT:
            QuerySufficiencyThresholdsV1.from_verified_evidence(result)
            thresholds = result
        else:
            if (
                set(result) != {"calibration_dataset_digest", "cohort_results_digest", "safety_hard_failure_count"}
                or result["calibration_dataset_digest"] != dataset_digest
                or result["safety_hard_failure_count"] != 0
            ):
                raise KnowledgeContractError("calibration_replay_result_invalid")
            evidence = {**result, "evaluation_policy_digest": json.loads(policy)["evaluation_policy_digest"],
                        "threshold_values": dict(thresholds)}
            final_policy = policy
    paths.require_unchanged()
    return CalibrationPublicationInputV1(final_policy, evidence)
