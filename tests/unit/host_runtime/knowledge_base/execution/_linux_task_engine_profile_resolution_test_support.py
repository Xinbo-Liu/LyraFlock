"""共享 Linux 任务配置、恢复输入与临时挂载 fixture。"""

from __future__ import annotations

import json
import os
import stat
import subprocess
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

import pytest

from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from knowledge_base.adapters.execution import linux_task_engine as task_engine_adapter
from knowledge_base.adapters.execution import task_profiles as _profiles
from knowledge_base.adapters.execution import task_records as _records
from knowledge_base.adapters.execution.deployment_paths import DeploymentPathsV1
from knowledge_base.adapters.execution.linux_task_engine import (
    PosixDockerOneShotHostTaskEngineV1,
)
from knowledge_base.adapters.query.tokenizer_runtime_binding import (
    tokenizer_binding_from_candidate_v1,
)
from knowledge_base.domain.execution.local_launcher import (
    OneShotDispatchModeV1,
    OneShotTaskInputV1,
)
from knowledge_base.domain.governance.outbox import OutboxTaskTypeV1
from knowledge_base.ports.local_launcher import (
    OneShotHostObservationQueryV1,
    OneShotProducerProfileV1,
)
from runtime_control.docker import (
    DockerTmpfsModeV1,
    DockerTmpfsMountV1,
    DockerTmpfsOptionV1,
    DockerTmpfsTargetV1,
)
from tests.repository_test_support import REPOSITORY_ROOT
from tests.unit.knowledge_base._version_test_support import make_knowledge_contract_baseline

_DIGEST_A = "sha256:" + "a" * 64

_DIGEST_B = "sha256:" + "b" * 64

_INVOCATION_REF = "018f0a12-3457-7abc-8123-456789abcdef"

_OUTBOX_REF = "018f0a12-3458-7abc-8123-456789abcdef"

_OPERATION_REF = "018f0a12-3459-7abc-8123-456789abcdef"

_SPACE_REF = "018f0a12-345a-7abc-8123-456789abcdef"

_SPACE_LEAF = _SPACE_REF.replace("-", "")

_ATTEMPT_REF = "018f0a12-345d-7abc-8123-456789abcdef"

_IMAGE_REFERENCE = "example.invalid/worker@" + _DIGEST_A

_NETWORKS = (("knowledge_data", "172.30.1.90"), ("knowledge_aux", "172.30.2.90"))

_QDRANT_CONTROL_NETWORK = ("knowledge_data", "172.30.1.81")

_VERSION_BASELINE = make_knowledge_contract_baseline(_DIGEST_A, _DIGEST_B)

_TOKENIZER_BINDING = tokenizer_binding_from_candidate_v1(
    json.loads((REPOSITORY_ROOT / "docs/knowledge_base/contract/candidate-lock.json").read_bytes())
)


def _emulate_bound_parent_io(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> DeploymentPathsV1:
    """只替代内核目录句柄，真实文件删除和父层缺失仍由临时目录决定。"""
    parents: dict[int, Path] = {}
    original_stat, unlink, rmdir, sync = os.stat, os.unlink, os.rmdir, os.fsync

    class ParentBinding:
        approved_root = object()

        @contextmanager
        def open_host_parent(
            self, path: Path, *, parent_owner_pairs: frozenset[tuple[int, int]] | None = None,
        ) -> Iterator[tuple[int, str]]:
            assert path.is_relative_to(tmp_path)
            if not path.parent.is_dir():
                raise OSError("fixed parent unavailable")
            descriptor = os.open(os.devnull, os.O_RDONLY)
            parents[descriptor] = path.parent
            try:
                yield descriptor, path.name
            finally:
                del parents[descriptor]
                os.close(descriptor)

        def require_unchanged(self) -> None:
            pass

    def stat_at(path: str | os.PathLike[str], **kwargs: object) -> os.stat_result:
        descriptor = kwargs.get("dir_fd")
        if isinstance(descriptor, int) and descriptor in parents:
            details = os.lstat(parents[descriptor] / path)
            # 清理次序用例采用 root:root/0700，目录是否存在仍读临时文件系统。
            if isinstance(details, os.stat_result) and stat.S_ISDIR(details.st_mode):
                fields = list(details)
                fields[stat.ST_MODE], fields[stat.ST_UID], fields[stat.ST_GID] = stat.S_IFDIR | 0o700, 0, 0
                attributes = {
                    name: getattr(details, name)
                    for name in dir(details)
                    if name.startswith("st_") and name not in {"st_mode", "st_uid", "st_gid"}
                }
                return os.stat_result(fields, attributes)
            return details
        # 故障注入替身：仅解析本 fixture 借出的目录句柄，其余参数透传系统实现。
        return original_stat(path, **kwargs)  # type: ignore[arg-type]

    def unlink_at(path: str | os.PathLike[str], *, dir_fd: int | None = None) -> None:
        if dir_fd is not None and dir_fd in parents:
            unlink(parents[dir_fd] / path)
        else:
            unlink(path, dir_fd=dir_fd)

    def rmdir_at(path: str | os.PathLike[str], *, dir_fd: int | None = None) -> None:
        if dir_fd is not None and dir_fd in parents:
            rmdir(parents[dir_fd] / path)
        else:
            rmdir(path, dir_fd=dir_fd)

    monkeypatch.setattr(os, "stat", stat_at)
    monkeypatch.setattr(os, "unlink", unlink_at)
    monkeypatch.setattr(os, "rmdir", rmdir_at)
    monkeypatch.setattr(os, "fsync", lambda descriptor: None if descriptor in parents else sync(descriptor))
    # 目录能力替身只供流程断言；真实身份、flock 和持久化另由宿主边界用例核验。
    return cast(DeploymentPathsV1, ParentBinding())


def _hardened_temporary_tmpfs_v1(
    *,
    size_mib: int,
    uid: int,
    gid: int,
) -> tuple[DockerTmpfsMountV1, ...]:
    """构造测试规格所需的固定 `/tmp` 安全挂载。"""

    return (
        DockerTmpfsMountV1(
            target=DockerTmpfsTargetV1.TEMPORARY,
            size_mib=size_mib,
            uid=uid,
            gid=gid,
            mode=DockerTmpfsModeV1.OWNER_ONLY,
            options=(
                DockerTmpfsOptionV1.NODEV,
                DockerTmpfsOptionV1.NOEXEC,
                DockerTmpfsOptionV1.NOSUID,
            ),
        ),
    )

def _profile_v1() -> OneShotProducerProfileV1:
    """构造只由解析探针消费的冻结 producer profile。"""

    return OneShotProducerProfileV1(
        task_type=OutboxTaskTypeV1.QDRANT_CONTROL,
        producer_artifact_digest=_DIGEST_A,
        producer_profile_digest=_DIGEST_B,
        task_result_profile_id="qdrant-control",
        maximum_runtime_seconds=900,
        locked_profile_canonical_bytes=b"{}",
    )

def _resolved_profile_v1() -> _profiles.ResolvedProducerV1:  # noqa: SLF001
    """构造预检会实际消费的完整解析结果。"""

    return _profiles.ResolvedProducerV1(  # noqa: SLF001
        image_reference=_IMAGE_REFERENCE,
        entrypoint=("/usr/bin/worker",),
        uid=10032,
        gid=10100,
        cpu_limit="1",
        memory_limit="1GiB",
        pids_limit=64,
        maximum_runtime_seconds=900,
        network_addresses=_NETWORKS,
        read_only_mounts=(),
        read_write_mounts=(),
        secret_ids=(),
        request_mount=None,
        tmpfs_mounts=_hardened_temporary_tmpfs_v1(
            size_mib=256,
            uid=10032,
            gid=10100,
        ),
        environment=(),
    )

def _regular_task_input_v1(
    *, action_code: str = "collection_delete", writer_operation_ref: str | None = None,
) -> OneShotTaskInputV1:
    """构造可由新 launcher 从稳定文件完整恢复的 Qdrant 工作输入。"""

    collection_ref = "kb_" + _SPACE_LEAF + "_" + _ATTEMPT_REF.replace("-", "")
    return OneShotTaskInputV1(
        outbox_ref=_OUTBOX_REF,
        operation_ref=_OPERATION_REF,
        attempt_count=1,
        task_code=OutboxTaskTypeV1.QDRANT_CONTROL.value,
        candidate_lock_digest=_DIGEST_A,
        version_manifest_digest=_DIGEST_B,
        database_claimed_at=datetime(2026, 9, 2, tzinfo=UTC),
        host_boot_id="12345678-1234-4234-8234-123456789abc",
        preclaim_boottime_ns=100,
        profile_deadline_boottime_ns=1_200_000_000_100,
        task_input={
            **({"writer_operation_ref": writer_operation_ref or _OPERATION_REF}
               if action_code == "writer_credential_revoke" else {}),
            "action_code": action_code,
            "collection_ref": collection_ref,
            "target_ref": collection_ref,
        },
    )

def _regular_query_v1(*, container_id: str = "c" * 64) -> OneShotHostObservationQueryV1:
    """构造重启后只按稳定身份观察与清理的查询。"""

    return OneShotHostObservationQueryV1(
        profile=_profile_v1(),
        launcher_invocation_ref=_INVOCATION_REF,
        dispatch_ticket="A" * 43,
        dispatch_mode=OneShotDispatchModeV1.RECONCILE_ONLY,
        outbox_ref=_OUTBOX_REF,
        attempt_count=1,
        bound_container_id=container_id,
    )

@dataclass(frozen=True, slots=True)
class _RegularRecoveryFixtureV1:
    """测试独占的 regular producer 持久 owner、runtime 与查询身份。"""

    engine: PosixDockerOneShotHostTaskEngineV1
    task_input: OneShotTaskInputV1
    profile: OneShotProducerProfileV1
    resolved: _profiles.ResolvedProducerV1  # noqa: SLF001
    query: OneShotHostObservationQueryV1
    instance: task_engine_adapter._EngineInstanceV1  # noqa: SLF001
    input_root: Path
    result_root: Path
    state_root: Path
    secret_root: Path
    owner_path: Path
    intent_path: Path
    sidecar_path: Path

def _regular_recovery_fixture_v1(
    tmp_path: Path,
    *,
    command_runner: Callable[[Sequence[str], int, bool], subprocess.CompletedProcess[str]],
    action_code: str = "collection_delete",
    writer_operation_ref: str | None = None,
    publish_intent: bool,
    publish_sidecar: bool,
) -> _RegularRecoveryFixtureV1:
    """写入唯一 owner 协议可恢复的精确 regular 状态，不绕过 owner bytes 合同。"""

    input_root = tmp_path / "task-input"
    result_root = tmp_path / "task-result"
    state_root = tmp_path / "task-state"
    secret_root = tmp_path / "task-secret"
    for root in (input_root, result_root, state_root, secret_root):
        root.mkdir(mode=0o700)
    task_input = _regular_task_input_v1(action_code=action_code, writer_operation_ref=writer_operation_ref)
    profile = _profile_v1()
    resolved = replace(
        _resolved_profile_v1(),
        allowed_action_codes=frozenset({action_code}),
        # Qdrant control producer 只允许一个冻结上游；通用 profile 的两张网络
        # 只服务于预检测试，不能作为持久恢复夹具。
        network_addresses=(_QDRANT_CONTROL_NETWORK,),
    )
    engine = PosixDockerOneShotHostTaskEngineV1(
        launcher_invocation_ref=_INVOCATION_REF,
        version_baseline=_VERSION_BASELINE,
        project_image_reference=_IMAGE_REFERENCE,
        project_image_manifest_digest=_DIGEST_A,
        task_input_root=input_root.resolve(),
        task_result_root=result_root.resolve(),
        task_state_root=state_root.resolve(),
        task_secret_root=secret_root.resolve(),
        command_runner=command_runner,
        boottime_ns=lambda: 200,
        clock=lambda: datetime(2026, 9, 2, tzinfo=UTC),
    )
    task_identity = _records.EngineTaskIdentityV1.from_task_input(  # noqa: SLF001
        task_input
    )
    secret_ids = ("qdrant_writer_revocation_probe_jwt",) if action_code == "writer_credential_revoke" else ()
    owner_path = state_root / f"{_OUTBOX_REF}.json"
    owner_path.write_bytes(
        _records.producer_recovery_record_bytes_v1(  # noqa: SLF001
            task_identity,
            profile,
            image_reference=resolved.image_reference, producer_uid=resolved.uid, producer_gid=resolved.gid,
            launcher_invocation_ref=_INVOCATION_REF,
            action_code=action_code,
            secret_ids=secret_ids,
            produced_secret_ids=(),
            has_produced_secret_directory=False,
            has_request_file=False,
        )
    )
    intent_path = state_root / f"{_OUTBOX_REF}.create-intent"
    if publish_intent:
        intent_path.write_bytes(engine._producer_create_intent_bytes_v1(_OUTBOX_REF))  # noqa: SLF001
    sidecar_path = state_root / f"{_OUTBOX_REF}.container-id"
    if publish_sidecar:
        sidecar_path.write_bytes(("c" * 64 + "\n").encode("ascii"))
    input_directory = input_root / _OUTBOX_REF
    input_directory.mkdir(mode=0o700)
    input_path = input_directory / "input.json"
    input_path.write_bytes(task_input.canonical_bytes)
    producer_context_path = input_directory / "producer-context.json"
    producer_context_path.write_bytes(
        canonical_json_bytes_v1(
            {
                "schema_version": 1,
                "producer_artifact_digest": profile.producer_artifact_digest,
                "producer_profile_digest": profile.producer_profile_digest,
                "task_result_profile_id": profile.task_result_profile_id,
                "qdrant_upstream": task_engine_adapter._qdrant_upstream_binding_v1(resolved),  # noqa: SLF001
            }
        )
    )
    result_directory = result_root / _OUTBOX_REF
    result_directory.mkdir(mode=0o700)
    (result_directory / "result.json").write_bytes(b"{}")
    instance = task_engine_adapter._EngineInstanceV1(  # noqa: SLF001
        task_identity=task_identity,
        profile=profile,
        launcher_invocation_ref=_INVOCATION_REF,
        container_id="c" * 64,
        image_reference=resolved.image_reference,
        started_boottime_ns=200,
        started_at=datetime(2026, 9, 2, tzinfo=UTC),
        input_path=input_path,
        producer_context_path=producer_context_path,
        input_directory=input_directory,
        result_directory=result_directory,
        request_path=None,
        secret_ids=secret_ids,
        action_code=action_code,
    )
    return _RegularRecoveryFixtureV1(
        engine=engine,
        task_input=task_input,
        profile=profile,
        resolved=resolved,
        query=_regular_query_v1(),
        instance=instance,
        input_root=input_root,
        result_root=result_root,
        state_root=state_root,
        secret_root=secret_root,
        owner_path=owner_path,
        intent_path=intent_path,
        sidecar_path=sidecar_path,
    )
