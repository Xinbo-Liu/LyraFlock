"""核对清理义务、真实文件身份和独立观察；不以工作器返回成功替代实际缺失。"""

from __future__ import annotations

import asyncio
import errno
import json
import os
import stat
import sys
import tempfile
import time
from collections.abc import Iterator
from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock

import pytest

from agent_contracts.deployment.runtime_layout import (
    KNOWLEDGE_CANONICAL_ROOT_PATH,
    KNOWLEDGE_CAS_ROOT_PATH,
    KNOWLEDGE_SECRET_TMPFS_ROOT_PATH,
    KNOWLEDGE_SNAPSHOT_STAGING_BUILD_ROOT_PATH,
    KNOWLEDGE_TASK_INPUT_ROOT_PATH,
)
from agent_contracts.knowledge.primitives import KnowledgeContractError, canonical_json_bytes_v1
from knowledge_base.adapters.execution import task_records as _records
from knowledge_base.adapters.execution.one_shot_runtime import (
    PosixOneShotTaskRuntimeV1,
    _ClientBrokerTicketV1,
    _ClientObservationV1,
)
from knowledge_base.adapters.filesystem.deletion_target import (
    GOVERNED_CONTENT_TARGET_BINDINGS_V1,
    LOCAL_DELETION_TARGET_BINDINGS_V1,
    LocalDeletionTargetError,
    LocalDeletionTargetSnapshotV1,
    observe_bound_local_target_absence_v1,
    remove_bound_local_target_v1,
    resolve_local_deletion_target_path_v1,
)
from knowledge_base.adapters.governance.application_interruption import verify_one_shot_terminal_task_v1
from knowledge_base.domain.execution.local_launcher import (
    OneShotContainerLifecycleV1,
    OneShotDeadlineStateV1,
    OneShotProducerResultStateV1,
    OneShotRuntimeObservationV1,
    OneShotTaskInputV1,
    one_shot_dispatch_ref_v1,
)
from knowledge_base.domain.execution.one_shot_observation import (
    task_result_field_names_digest_v1,
)
from knowledge_base.domain.execution.service_endpoints import (
    KnowledgeServiceEndpointProfileV1,
    KnowledgeServiceEndpointsV1,
)
from knowledge_base.domain.governance.deletion import (
    DELETION_RESULT_FIELDS_V1,
    BuildRetirementObservationV1,
    LocalDeletionBindingV1,
    deletion_profile_leaf_v1,
)
from knowledge_base.domain.governance.outbox import (
    OutboxTaskCompletionV1,
    OutboxTaskStateV1,
    OutboxTaskTypeV1,
    OutboxTaskV1,
)
from knowledge_base.workers import one_shot_files
from tests.unit.knowledge_base._version_test_support import make_knowledge_contract_baseline

_REFS = [f"018f0a12-345{i}-7abc-8123-456789abcdef" for i in range(8)]
_BOOT = "75d73d2f-7d57-4cb1-9afa-9c3be4bfbe1d"
_POSIX = pytest.mark.skipif(os.name != "posix", reason="需要真实 POSIX 目录描述符和文件操作")
_ROOT_POSIX = pytest.mark.skipif(
    os.name != "posix" or getattr(os, "geteuid", lambda: -1)() != 0,
    reason="真实删除需要 root:root 父目录及只读树清理权限",
)


def _input(
    kind: str = "build_workspace", *, task_payload: dict[str, object] | None = None,
    context_changes: dict[str, object] | None = None, **overrides: object
) -> OneShotTaskInputV1:
    """按真实 SQL 分别提供本地上下文、关系准备记录或依赖任务身份。"""
    target = (
        "sha256:" + "a" * 64
        if kind == "evidence_content"
        else _REFS[6]
        if kind == "writer_credential"
        else _REFS[3]
        if kind == "canonical_content"
        else _REFS[4]
    )
    context = {
        "schema_version": 1,
        "space_ref": _REFS[0],
        "obligation_ref": _REFS[1],
        "build_operation_ref": _REFS[2],
        "knowledge_version_ref": _REFS[3],
        "attempt_ref": _REFS[4],
        "accepted_attempt_ref": None,
        "version_state": "building",
        "attempt_state": "revoking",
        "target_kind": kind,
        "target_ref": target,
        "writer_credential_ref": _REFS[6],
        "writer_revoke_outbox_ref": _REFS[7],
        "writer_revoke_result_digest": "sha256:" + "b" * 64,
        **(context_changes or {}),
        **overrides,
    }
    payload: dict[str, object] = {
        "space_ref": _REFS[0],
        "obligation_ref": _REFS[1],
        "target_kind": kind,
        "target_ref": target,
        "due_at": "2026-09-08T00:00:00.000000Z",
    }
    if kind == "postgres_relation":
        payload["server_preparation"] = {
            "preparation_ref": _REFS[7],
            "deleted_relation_oids": [12345],
            "deleted_relation_names": ["kb_catalog.identifier_alias"],
            "deletion_lsn": "0/03000100",
            "old_relation_paths": ["base/16384/12345", "base/16384/12346"],
            "deletion_wal_file": "000000010000000000000003",
        }
    elif kind in {"postgres_wal", "identifier_alias"}:
        dependency = {"source_outbox_ref": _REFS[6], "preparation_ref": _REFS[7]}
        if kind == "postgres_wal":
            dependency["deletion_wal_file"] = "000000010000000000000003"
        payload["server_dependency"] = dependency
    else:
        payload.update(
            server_context=context,
            action_code="delete_target",
            attempt_ref=_REFS[4],
            terminal_reason_code=(
                "index_finalization_failed" if kind == "canonical_content" else "successful_index_finalization"
            ),
        )
    return OneShotTaskInputV1(
        outbox_ref=_REFS[5],
        operation_ref=_REFS[2],
        attempt_count=1,
        task_code="kb-deletion-once",
        candidate_lock_digest="sha256:" + "c" * 64,
        version_manifest_digest="sha256:" + "d" * 64,
        database_claimed_at=datetime(2026, 9, 7, tzinfo=UTC),
        host_boot_id=_BOOT,
        preclaim_boottime_ns=1,
        profile_deadline_boottime_ns=2,
        task_input=payload if task_payload is None else task_payload,
    )


@pytest.mark.parametrize("change", ("none", "attempt", "digest", "payload", "running", "governance",
                                  "deadline", "early_exit"))
def test_build_cache_terminal_recovery_uses_original_local_context(
    change: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """构建缓存终态可授权原清理；错配、未知状态及损坏治理上下文仍拒绝。"""
    original = _input("cache")
    assert deletion_profile_leaf_v1(original) == "local"
    result = {
        "obligation_ref": original.task_input_object()["obligation_ref"],
        "target_kind": "cache", "target_ref": original.task_input_object()["target_ref"],
        "target_absent": True, "absence_probe_digest": "sha256:" + "e" * 64,
    }
    payload = original.task_input_object()
    if change == "governance":
        payload["server_governance_context"] = None
        original = _input("cache", task_payload=payload)
    elif change == "payload":
        payload["target_ref"] = _REFS[3]
    payload.update(server_verified_result=result, reconciliation={
        "claimed_at": original.database_claimed_at.isoformat(), "reconcile_only": True,
    })
    running = change in {"running", "deadline", "early_exit"}
    task = OutboxTaskV1(
        outbox_ref=original.outbox_ref, operation_ref=original.operation_ref, space_ref=_REFS[0],
        task_type=OutboxTaskTypeV1.DELETION,
        state=OutboxTaskStateV1.RUNNING if running else OutboxTaskStateV1.SUCCEEDED,
        attempt_count=2 if change == "attempt" else original.attempt_count, payload=payload,
        payload_canonical_bytes=None, payload_digest=None, next_attempt_at=None,
        created_at=original.database_claimed_at,
        completed_at=None if running else original.database_claimed_at,
        external_result_digest=None if running else b"x" * 32 if change == "digest" else
        sha256(canonical_json_bytes_v1(result)).digest(),
    )
    if change in {"deadline", "early_exit"}:
        # 隔离分派边界：构建缓存失败交给原结果消费者，不索取应用治理终止证明。
        observation = OneShotRuntimeObservationV1(
            dispatch_ref=one_shot_dispatch_ref_v1(original.outbox_ref, original.attempt_count, "sha256:" + "f" * 64),
            task_code=original.task_code, outbox_ref=original.outbox_ref, attempt_count=original.attempt_count,
            container_id="a" * 64, producer_artifact_digest="sha256:" + "e" * 64,
            producer_profile_digest="sha256:" + "f" * 64, candidate_lock_digest=original.candidate_lock_digest,
            version_manifest_digest=original.version_manifest_digest, input_digest=original.input_digest,
            container_lifecycle_state=OneShotContainerLifecycleV1.EXITED,
            database_claimed_at=original.database_claimed_at, host_boot_id=original.host_boot_id,
            preclaim_boottime_ns=original.preclaim_boottime_ns, started_boottime_ns=1,
            profile_deadline_boottime_ns=original.profile_deadline_boottime_ns,
            deadline_state=OneShotDeadlineStateV1.REACHED if change == "deadline" else
            OneShotDeadlineStateV1.BEFORE_DEADLINE,
            started_at=original.database_claimed_at, completed_at=original.database_claimed_at,
            observed_at=original.database_claimed_at, exit_code=78,
            producer_result_state=OneShotProducerResultStateV1.ABSENT,
        )
        runtime = object.__new__(PosixOneShotTaskRuntimeV1)
        consumer = AsyncMock(return_value=OutboxTaskCompletionV1.still_unknown())
        monkeypatch.setattr(runtime, "_result_consumer", SimpleNamespace(consume=consumer), raising=False)
        monkeypatch.setattr(runtime, "_observe_application_interruption_v1",
                            lambda *_args, **_kwargs: pytest.fail("构建缓存不能索取应用治理证明"))
        completion = asyncio.run(runtime._consume_observation_v1(  # noqa: SLF001
            task, task_input=original, observed=_ClientObservationV1(observation, None),
            # 负向类型测试：本地构建清理不得读取应用 broker ticket，None 可揭示错误依赖。
            state=cast(_ClientBrokerTicketV1, None),
        ))
        assert completion.terminal_state is OutboxTaskStateV1.RESULT_UNKNOWN
        consumer.assert_awaited_once_with(task, task_input=original, observation=observation,
                                         producer_result_bytes=None, observation_broker=runtime)
    elif change == "none":
        verify_one_shot_terminal_task_v1(task, original)
    else:
        with pytest.raises(KnowledgeContractError):
            verify_one_shot_terminal_task_v1(task, original)


def test_deletion_profile_paths_have_one_filesystem_owner() -> None:
    """候选 profile 的物理映射只由 filesystem adapter 从中央路径合同投影。"""

    assert dict(LOCAL_DELETION_TARGET_BINDINGS_V1) == {
        "build_workspace": f"{KNOWLEDGE_SNAPSHOT_STAGING_BUILD_ROOT_PATH}/<attempt_ref>",
        "snapshot_staging": f"{KNOWLEDGE_SNAPSHOT_STAGING_BUILD_ROOT_PATH}/<attempt_ref>",
        "evidence_content": (
            f"{KNOWLEDGE_CANONICAL_ROOT_PATH}/<space_ref>/<knowledge_version_ref>"
            "/<attempt_ref>/sha256/<first2>/<next2>/<digest_hex>"
        ),
        "writer_credential": (
            f"{KNOWLEDGE_SECRET_TMPFS_ROOT_PATH}/<build_operation_ref>/qdrant_writer_jwt"
        ),
        "cache": "managed_build_parent_private_tmpfs",
        "task_workspace": f"{KNOWLEDGE_TASK_INPUT_ROOT_PATH}/<build_operation_ref>",
        "canonical_content": f"{KNOWLEDGE_CANONICAL_ROOT_PATH}/<space_ref>/<knowledge_version_ref>",
    }
    assert dict(GOVERNED_CONTENT_TARGET_BINDINGS_V1) == {
        "source_cas": f"{KNOWLEDGE_CAS_ROOT_PATH}/<space_ref_hex>/sha256/<first2>/<next2>/<digest_hex>",
        "canonical_content": f"{KNOWLEDGE_CAS_ROOT_PATH}/<space_ref_hex>/sha256/<first2>/<next2>/<digest_hex>",
        "evidence_content": (
            f"{KNOWLEDGE_CANONICAL_ROOT_PATH}/<space_ref>/<knowledge_version_ref>"
            "/<attempt_ref>/sha256/<first2>/<next2>/<digest_hex>"
        ),
    }


@pytest.mark.parametrize(
    "kind",
    [
        "build_workspace",
        "snapshot_staging",
        "writer_credential",
        "cache",
        "evidence_content",
        "task_workspace",
        "canonical_content",
    ],
)
def test_revoking_attempt_has_exact_target_and_proven_writer(kind: str) -> None:
    """成功清理先于 finalize，允许已撤权 revoking，保留其真实撤权结果绑定。"""
    binding = LocalDeletionBindingV1.from_task_input(_input(kind))
    assert binding.writer_revoke_outbox_ref == _REFS[7]
    if kind == "cache":
        with pytest.raises(KnowledgeContractError, match="no_host_path"):
            resolve_local_deletion_target_path_v1(binding)
    elif kind in {"build_workspace", "snapshot_staging"}:
        assert resolve_local_deletion_target_path_v1(binding) == (
            KNOWLEDGE_SNAPSHOT_STAGING_BUILD_ROOT_PATH / _REFS[4]
        )


@pytest.mark.parametrize(
    "changes", [{"attempt_state": "running"}, {"attempt_ref": _REFS[6]}, {"writer_revoke_result_digest": None}]
)
def test_live_or_mismatched_attempt_is_rejected(changes: dict[str, object]) -> None:
    """任何仍可写、目标不属于本尝试或缺撤权证据都不能形成删除位置。"""
    with pytest.raises(KnowledgeContractError):
        LocalDeletionBindingV1.from_task_input(_input(context_changes=changes))


def test_adopted_build_absence_requires_original_revoke_and_local_target() -> None:
    workspace = LocalDeletionBindingV1.from_task_input(_input())
    writer = LocalDeletionBindingV1.from_task_input(_input("writer_credential"))
    proof = BuildRetirementObservationV1(workspace.build_operation_ref, workspace.attempt_ref,
        workspace.writer_revoke_outbox_ref, workspace.writer_credential_ref, "sha256:" + "c" * 64, "sha256:" + "d" * 64)
    digest = bytes.fromhex("bb" * 32)
    assert BuildRetirementObservationV1.from_object(proof.to_object()) == proof
    outputs = [proof.result_for(item, digest) for item in (workspace, writer)]
    assert all(item["target_absent"] is True for item in outputs)
    assert outputs[0]["absence_probe_digest"] != outputs[1]["absence_probe_digest"]
    for other in (replace(workspace, writer_revoke_outbox_ref=_REFS[1]), replace(workspace, attempt_ref=_REFS[6]),
                  LocalDeletionBindingV1.from_task_input(_input("canonical_content"))):
        with pytest.raises(KnowledgeContractError, match="retirement_obligation_mismatch"):
            proof.result_for(other, digest)
    with pytest.raises(KnowledgeContractError, match="retirement_obligation_mismatch"):
        proof.result_for(workspace, bytes(32))


def test_evidence_cannot_delete_another_adopted_attempt() -> None:
    """即使版本处于删除态，也不得对其他已采用 attempt 的正文采取行动。"""
    with pytest.raises(KnowledgeContractError, match="adopted_attempt_protected"):
        LocalDeletionBindingV1.from_task_input(
            _input("evidence_content", accepted_attempt_ref=_REFS[7], version_state="deleting")
        )


@pytest.mark.parametrize("kind", ["postgres_relation", "postgres_wal", "identifier_alias"])
def test_postgres_targets_select_only_the_database_leaf(kind: str) -> None:
    """数据库目标不能进入本地 inode 删除解释器；未知类型亦不能取得任一配置。"""
    assert deletion_profile_leaf_v1(_input(kind)) == "postgres"
    with pytest.raises(KnowledgeContractError, match="binding_missing"):
        LocalDeletionBindingV1.from_task_input(_input(kind))
    with pytest.raises(KnowledgeContractError, match="unregistered"):
        deletion_profile_leaf_v1(_input("free_path"))


def test_original_governance_and_build_payloads_keep_their_source_fields() -> None:
    """普通治理五字段和构建终结八字段均按其真实领取补充对象解析。"""
    task = _input("evidence_content", version_state="deleting", accepted_attempt_ref=_REFS[4])
    assert deletion_profile_leaf_v1(task) == "local"
    payload = task.task_input_object()
    for name in ("action_code", "attempt_ref", "terminal_reason_code"):
        payload.pop(name)
    ordinary = _input(task_payload=payload)
    assert deletion_profile_leaf_v1(ordinary) == "local"
    assert LocalDeletionBindingV1.from_task_input(ordinary).attempt_ref == _REFS[4]


@pytest.mark.parametrize(
    "change",
    [
        {"server_context": {}},
        {"server_dependency": {}},
        {"action_code": "collection_delete"},
        {"attempt_ref": "not-a-uuid"},
        {"terminal_reason_code": ""},
        {"free_path": "/srv/lyraflock-kb"},
    ],
)
def test_postgres_leaf_rejects_mixed_server_capabilities_and_forged_origin(change: dict[str, object]) -> None:
    """真实关系准备载荷不能混入本地句柄、其他依赖对象或伪造原操作信息。"""
    task = _input("postgres_relation")
    with pytest.raises(KnowledgeContractError):
        deletion_profile_leaf_v1(_input(task_payload={**task.task_input_object(), **change}))


@pytest.mark.parametrize(
    "changes", [{"accepted_attempt_ref": _REFS[4]}, {"attempt_state": "succeeded"}, {"version_state": "active"}]
)
def test_failed_canonical_tree_requires_unadopted_failure(changes: dict[str, object]) -> None:
    """规范整树义务只清失败且未采用版本，不借用普通正文叶的删除权限。"""
    with pytest.raises(KnowledgeContractError, match="protected"):
        LocalDeletionBindingV1.from_task_input(_input("canonical_content", context_changes=changes))


@pytest.mark.parametrize("runtime_kind", ("docker", "systemd"))
def test_frozen_parent_profile_selects_disjoint_real_capabilities(
    monkeypatch: pytest.MonkeyPatch, runtime_kind: str,
) -> None:
    """实际候选三叶分别解析本地、PG 与已安装应用身份；应用 300 秒不能扩大父任务权限。"""
    from agent_contracts.deployment.application_data import APPLICATION_STATE_FILE_NAMES, APPLICATION_STORAGE_GENERATION
    from agent_contracts.deployment.native_application import (
        NativeApplicationRuntimeBindingV1,
        NativeApplicationServiceV1,
    )
    from knowledge_base.adapters.execution import linux_task_engine as engine_module
    from knowledge_base.adapters.execution.linux_launcher_proofs import CandidateLockedOneShotProducerRegistryV1
    from knowledge_base.adapters.execution.linux_task_engine import PosixDockerOneShotHostTaskEngineV1
    from knowledge_base.adapters.governance.application_binding import (
        BoundApplicationRuntimeV1,
        NativeApplicationStorageIdentityV1,
    )
    from tests.unit.host_runtime.knowledge_base.governance._application_runtime_binding_test_support import (
        _installation,
        _state_bytes,
    )

    installed = _installation()
    binding = BoundApplicationRuntimeV1(
        installed, installed.require_storage_state(_state_bytes()), Path("/fixture/state"),
        Path("/fixture/operation.lock"), 1, 2, 1, 3,
    )
    if runtime_kind == "systemd":
        native = NativeApplicationRuntimeBindingV1(
            _REFS[0], APPLICATION_STORAGE_GENERATION, "storage_instance_fixture", "/fixture/state", "/fixture/uploads",
            "/fixture/operation.lock", APPLICATION_STATE_FILE_NAMES, "/fixture/maintain", "sha256:" + "a" * 64,
            (("/fixture/config.json", "sha256:" + "b" * 64),),
            tuple(NativeApplicationServiceV1(role, role + ".service", "/fixture/" + role + ".service",
                                             "sha256:" + "c" * 64, uid, gid)
                  for role, uid, gid in (("backend", 1041, 2041), ("gateway", 1042, 2042))),
        )
        binding = BoundApplicationRuntimeV1(
            native, NativeApplicationStorageIdentityV1(native.storage_generation, native.storage_instance),
            Path(native.state_root), Path(native.operation_lock_path), 1, 2, 1, 3, Path(native.upload_root), 1, 4,
        )
    monkeypatch.setattr(engine_module, "open_application_runtime_binding_v1", lambda _paths: nullcontext(binding))

    root = Path(__file__).resolve().parents[4]
    candidate = json.loads((root / "docs/knowledge_base/contract/candidate-lock.json").read_bytes())
    registry = CandidateLockedOneShotProducerRegistryV1()
    monkeypatch.setattr(type(registry._candidate_cache), "load", lambda _self, _baseline: candidate)
    baseline = make_knowledge_contract_baseline("sha256:" + "c" * 64, "sha256:" + "d" * 64)
    profile = registry.resolve(OutboxTaskTypeV1.DELETION, baseline=baseline)
    engine = PosixDockerOneShotHostTaskEngineV1(
        launcher_invocation_ref=_REFS[0],
        version_baseline=baseline,
        project_image_reference="example.invalid/project@sha256:" + "e" * 64,
        project_image_manifest_digest="sha256:" + "e" * 64,
    )
    local = engine._resolve_task_profile_v1(profile, _input())
    postgres = engine._resolve_task_profile_v1(profile, _input("postgres_relation"))
    from tests.unit.host_runtime.knowledge_base.governance._application_deletion_result_test_support import (
        _task as application_task,
    )
    from tests.unit.knowledge_base.execution._producer_result_verification_test_support import _task_input

    application = engine._resolve_task_profile_v1(profile, _task_input(application_task()))
    assert (local.uid, local.gid, local.added_capabilities, local.network_addresses, local.secret_ids) == (
        0,
        0,
        ("DAC_OVERRIDE",),
        (),
        (),
    )
    assert (postgres.uid, postgres.gid, postgres.added_capabilities, postgres.secret_ids) == (
        10031,
        10100,
        (),
        ("postgres_control_service_credentials",),
    )
    assert postgres.network_addresses == (("knowledge_data", "172.30.1.82"),)
    assert postgres.read_write_mounts == local.read_write_mounts == ()
    expected_identity = (10001, 10001) if runtime_kind == "docker" else (1041, 2041)
    assert (application.uid, application.gid, application.added_capabilities,
            application.network_addresses, application.secret_ids) == (*expected_identity, (), (), ())
    assert application.maximum_runtime_seconds == 300 < profile.maximum_runtime_seconds
    assert application.read_only_mounts == application.read_write_mounts == ()

    from knowledge_base.adapters.execution.task_records import EngineTaskIdentityV1
    from knowledge_base.domain.execution.local_launcher import OneShotDispatchModeV1
    from knowledge_base.ports.local_launcher import OneShotHostObservationQueryV1

    # 三种真实删除输入写出的 owner 都必须能被同一 reader 接受，动作含义由对应叶校验。
    for task in (_input(), _input("postgres_relation"), _task_input(application_task())):
        resolved = engine._resolve_task_profile_v1(profile, task)
        # 独立核验沿用已验证的权限；本地 CAS 的 0700 父目录不能仅凭 UID 0 读取。
        observer = engine._authoritative_observer_docker_spec_v1(
            task_input=task, profile=profile, launcher_invocation_ref=_REFS[0],
            observer_ref="a" * 32, resolved=resolved, mounts=(),
        )
        assert observer.added_capabilities == resolved.added_capabilities
        assert (observer.uid, observer.gid) == (resolved.uid, resolved.gid)
        raw_action_code = task.task_input_object().get("action_code")
        assert raw_action_code is None or isinstance(raw_action_code, str)
        record = json.loads(_records.producer_recovery_record_bytes_v1(
            EngineTaskIdentityV1.from_task_input(task), profile, image_reference=resolved.image_reference,
            producer_uid=resolved.uid, producer_gid=resolved.gid,
            launcher_invocation_ref=_REFS[0], action_code=raw_action_code,
            secret_ids=resolved.secret_ids, produced_secret_ids=(),
            has_produced_secret_directory=False, has_request_file=False,
        ))
        query = OneShotHostObservationQueryV1(
            profile, _REFS[0], _REFS[1], OneShotDispatchModeV1.RECONCILE_ONLY,
            task.outbox_ref, task.attempt_count, None,
        )
        engine._require_producer_owner_record_v1(record, query)


def test_observer_keeps_distinct_artifact_and_oci_identities() -> None:
    """分别保存原 producer 与当前 observer 的规范 OCI 身份，不把 DTO 当作恢复授权。"""
    from knowledge_base.adapters.execution.task_records import (
        AuthoritativeObserverOwnerV1,
        _parse_authoritative_observer_owner_v1,
    )
    from knowledge_base.ports.local_launcher import OneShotProducerProfileV1, one_shot_server_labels_v1

    task = _input("cache")
    profile = OneShotProducerProfileV1(
        task_type=OutboxTaskTypeV1.DELETION,
        producer_artifact_digest="sha256:" + "e" * 64,
        producer_profile_digest="sha256:" + "f" * 64,
        task_result_profile_id="deletion",
        maximum_runtime_seconds=7200,
        locked_profile_canonical_bytes=b"{}",
    )
    labels = one_shot_server_labels_v1(task, profile=profile, launcher_invocation_ref=_REFS[0])
    observer_ref = "a" * 32
    reference = "example.invalid/project@sha256:" + "b" * 64
    raw_action_code = task.task_input_object().get("action_code", "")
    assert isinstance(raw_action_code, str)
    owner = AuthoritativeObserverOwnerV1(
        observer_ref=observer_ref,
        outbox_ref=task.outbox_ref,
        operation_ref=task.operation_ref,
        attempt_count=task.attempt_count,
        launcher_invocation_ref=_REFS[0],
        host_boot_id=task.host_boot_id,
        owner_pid=2,
        owner_starttime_ticks=1,
        action_code=raw_action_code,
        observer_uid=0,
        observer_gid=0,
        producer_container_id="c" * 64,
        producer_image_reference=reference,
        producer_labels=labels,
        observer_image_reference=reference,
        observer_labels={**labels, "com.lyraflock-kb.authoritative-observer-ref": observer_ref},
        network_addresses=(),
    )
    assert owner.producer_image_reference.rpartition("@")[2] != labels["producer_artifact_digest"]
    current_reference = "example.invalid/project@sha256:" + "d" * 64
    current = replace(owner, observer_image_reference=current_reference)
    assert current.observer_image_reference == current_reference
    assert current.producer_image_reference == reference
    assert current.producer_labels == labels
    assert _parse_authoritative_observer_owner_v1(owner.canonical_bytes) == owner
    ordinary = replace(owner, action_code="")
    assert _parse_authoritative_observer_owner_v1(ordinary.canonical_bytes) == ordinary
    with pytest.raises(ValueError, match="observer owner"):
        replace(owner, action_code="writer_credential_revoke")
    # 不同镜像恢复的真实账本、连续 CID 和原 image ID 校验由现有 engine 恢复节点覆盖。
    with pytest.raises(ValueError, match="observer owner"):
        replace(owner, observer_image_reference="example.invalid/project@sha256:" + "d" * 63)
    with pytest.raises(ValueError, match="observer owner"):
        replace(owner, observer_labels={**owner.observer_labels, "operation_ref": _REFS[0]})


@_ROOT_POSIX
@pytest.mark.parametrize("reason", [
    "successful_index_finalization", "build_three_way_inventory_mismatch",
    "build_collection_create", "writer_credential_issue",
])
@pytest.mark.requires_root
def test_build_wake_publication_failure_keeps_adopted_cleanup_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest, reason: str,
) -> None:
    """耐久事件发布失败保留原收据；恢复只补事件，不在单项清理中提前唤醒构建。"""
    import knowledge_base.adapters.execution.linux_task_engine as adapter
    from knowledge_base.adapters.build import build_wake
    from knowledge_base.adapters.execution.deployment_paths import DeploymentPathsV1
    from knowledge_base.adapters.execution.linux_launcher_proofs import CandidateLockedOneShotProducerRegistryV1
    from knowledge_base.domain.execution.local_launcher import LocalLauncherFailure, OneShotDispatchModeV1
    from knowledge_base.ports.local_launcher import OneShotHostObservationQueryV1

    maintenance_descriptor: int | None = None
    if reason == "successful_index_finalization":
        if sys.platform != "linux":
            pytest.skip("借用维护锁发布使用 Linux 可信父目录与原子文件发布能力")
        temporary = tempfile.TemporaryDirectory(prefix="lyraflock-cleanup-wake-", dir="/run")
        request.addfinalizer(temporary.cleanup)
        tmp_path = Path(temporary.name)
    candidate = json.loads((Path(__file__).resolve().parents[4]
                            / "docs/knowledge_base/contract/candidate-lock.json").read_bytes())
    registry = CandidateLockedOneShotProducerRegistryV1()
    monkeypatch.setattr(type(registry._candidate_cache), "load", lambda _self, _baseline: candidate)
    baseline = make_knowledge_contract_baseline("sha256:" + "c" * 64, "sha256:" + "d" * 64)
    setup_action = reason in {"build_collection_create", "writer_credential_issue"}
    task_type = OutboxTaskTypeV1.QDRANT_CONTROL if setup_action else OutboxTaskTypeV1.DELETION
    profile = registry.resolve(task_type, baseline=baseline)
    task = _input("cache")
    if setup_action:
        collection_ref = "kb_" + _REFS[0].replace("-", "") + "_" + _REFS[4].replace("-", "")
        setup_payload: dict[str, object] = {
            "action_code": reason, "attempt_ref": _REFS[4], "collection_ref": collection_ref,
            "target_ref": collection_ref if reason == "build_collection_create" else _REFS[6],
        }
        if reason == "writer_credential_issue":
            setup_payload.update(
                writer_credential_ref=_REFS[6], credential_expires_at="2026-09-08T00:00:00.000000Z",
            )
        task = OneShotTaskInputV1(
            outbox_ref=task.outbox_ref, operation_ref=task.operation_ref,
            attempt_count=task.attempt_count, task_code=task_type.value,
            candidate_lock_digest=task.candidate_lock_digest,
            version_manifest_digest=task.version_manifest_digest,
            database_claimed_at=task.database_claimed_at, host_boot_id=task.host_boot_id,
            preclaim_boottime_ns=task.preclaim_boottime_ns,
            profile_deadline_boottime_ns=task.profile_deadline_boottime_ns,
            task_input=setup_payload,
        )
    else:
        task = _input("cache", task_payload={**task.task_input_object(), "terminal_reason_code": reason})
    roots = [tmp_path / name for name in ("input", "result", "state", "secret")]
    for path in roots:
        path.mkdir(mode=0o700)
    input_root, result_root, state_root, secret_root = roots
    marker_path = state_root / f"{task.operation_ref}.build-wake.json"
    wake_attempts: list[str] = []
    publish = build_wake._publish_build_wake_marker_v1

    def publish_event(
        operation_ref: str, *, state_root: Path, deployment_paths: DeploymentPathsV1,
        locked_parent_descriptor: int | None = None,
    ) -> None:
        wake_attempts.append(operation_ref)
        assert not input_directory.exists()
        assert (state_root / f"{task.outbox_ref}.cleanup.json").exists()
        if len(wake_attempts) == 1:
            raise OSError("synthetic wake publication failure")
        # 使用真实部署绑定与文件发布，故障注入不伪造成功回执。
        publish(
            operation_ref, state_root=state_root, deployment_paths=deployment_paths,
            locked_parent_descriptor=locked_parent_descriptor,
        )
        assert locked_parent_descriptor == maintenance_descriptor

    monkeypatch.setattr(build_wake, "_publish_build_wake_marker_v1", publish_event)
    engine = adapter.PosixDockerOneShotHostTaskEngineV1(
        launcher_invocation_ref=_REFS[0], version_baseline=baseline,
        project_image_reference="example.invalid/project@sha256:" + "e" * 64,
        project_image_manifest_digest="sha256:" + "e" * 64,
        task_input_root=input_root, task_result_root=result_root, task_state_root=state_root,
        task_secret_root=secret_root,
    )
    identity = _records.EngineTaskIdentityV1.from_task_input(task)
    resolved = engine._resolve_task_profile_v1(profile, task)
    record = json.loads(_records.producer_recovery_record_bytes_v1(
        identity, profile, image_reference=resolved.image_reference,
        producer_uid=resolved.uid, producer_gid=resolved.gid, launcher_invocation_ref=_REFS[0],
        action_code=reason if setup_action else "delete_target",
        secret_ids=(), produced_secret_ids=(), has_produced_secret_directory=False, has_request_file=False,
    ))
    input_directory = input_root / task.outbox_ref
    input_directory.mkdir(mode=0o700)
    input_path, context_path = input_directory / "input.json", input_directory / "producer-context.json"
    context = {name: record[name] for name in (
        "producer_artifact_digest", "producer_profile_digest", "task_result_profile_id",
    )}
    input_path.write_bytes(task.canonical_bytes)
    context_path.write_bytes(canonical_json_bytes_v1(context))
    context_path.chmod(0o444)
    (state_root / f"{task.outbox_ref}.json").write_bytes(canonical_json_bytes_v1(record))
    (state_root / f"{task.outbox_ref}.json").chmod(0o400)
    instance = adapter._EngineInstanceV1(
        identity, profile, _REFS[0], "c" * 64, resolved.image_reference,
        1, datetime(2026, 9, 7, tzinfo=UTC), input_path, input_directory,
        result_root / task.outbox_ref, None, (), context_path,
        action_code=reason if setup_action else "delete_target",
    )
    engine._instances[task.outbox_ref] = instance
    query = OneShotHostObservationQueryV1(
        profile, _REFS[0], "A" * 43, OneShotDispatchModeV1.RECONCILE_ONLY,
        task.outbox_ref, 1, instance.container_id,
    )
    monkeypatch.setattr(engine, "_require_producer_recovery_owner_v1", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(engine, "_load_verified_instance_input_v1", lambda *_args: task)
    monkeypatch.setattr(engine, "_remove_container_and_require_absent_v1", lambda _container: True)
    monkeypatch.setattr(engine, "_instance_from_record_v1", lambda *_args, **_kwargs: instance)
    if reason == "successful_index_finalization":
        import fcntl

        assert resolved.deletion_leaf == "local"
        assert engine._try_acquire_application_lock_v1()
        request.addfinalizer(engine._release_application_lock_v1)
        held = engine._application_maintenance_lock
        assert held is not None and held.value is not None
        maintenance_descriptor = held.value
        original_lock = fcntl.flock

        def nonblocking_lock(descriptor: int, operation: int) -> None:
            # 保留真实内核竞争；重复取得不同 OFD 的回归立即失败，不挂住用例。
            original_lock(descriptor, operation | fcntl.LOCK_NB if operation == fcntl.LOCK_EX else operation)

        monkeypatch.setattr(fcntl, "flock", nonblocking_lock)
    with pytest.raises(LocalLauncherFailure, match="broker_cleanup_failed"):
        engine.cleanup(query, result_adopted=False)
    assert wake_attempts == []
    with pytest.raises(OSError, match="synthetic wake publication failure"):
        engine.cleanup(query, result_adopted=True)
    adopted = engine._read_adopted_cleanup_v1(task.outbox_ref)
    assert adopted is not None and adopted.task_input == task
    assert not marker_path.exists()
    engine.cleanup(query, result_adopted=True)
    assert wake_attempts == [task.operation_ref, task.operation_ref]
    assert list(state_root.iterdir()) == [marker_path]
    assert json.loads(marker_path.read_bytes())["generation"] == 1
    if maintenance_descriptor is not None:
        assert os.path.samestat(state_root.stat(), os.fstat(maintenance_descriptor))
        competing = os.open(state_root, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            with pytest.raises(BlockingIOError):
                fcntl.flock(competing, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(competing)
        engine._release_application_lock_v1()
    engine.ack_build_wake(
        task.operation_ref, expected_generation=engine.read_build_wake_generation(task.operation_ref),
    )
    assert not list(state_root.iterdir())
    assert engine._instances == {}


@pytest.mark.parametrize("observation_only", [False, True])
def test_database_leaf_uses_same_receipt_and_only_requested_observation_mode(
    monkeypatch: pytest.MonkeyPatch, observation_only: bool
) -> None:
    """唯一工作器按密封目标分派真实适配器，并在独立观察时禁止调用维护模式。"""
    import knowledge_base.adapters.postgres.deletion as postgres
    import knowledge_base.workers.deletion_once as worker

    task = _input("postgres_relation")
    endpoints = KnowledgeServiceEndpointsV1(KnowledgeServiceEndpointProfileV1.PRODUCTION)
    context = {
        "schema_version": 1,
        "producer_artifact_digest": "sha256:" + "e" * 64,
        "producer_profile_digest": "sha256:" + "f" * 64,
        "task_result_profile_id": "deletion",
        "postgres_endpoints": endpoints.to_json_object(),
    }
    identity = {
        "outbox_ref": task.outbox_ref,
        "operation_ref": task.operation_ref,
        "attempt_count": task.attempt_count,
        "task_code": task.task_code,
        "task_input_digest": task.input_digest,
        "producer_profile_digest": context["producer_profile_digest"],
        "task_result_profile_id": "deletion",
        "result_field_names_digest": task_result_field_names_digest_v1(DELETION_RESULT_FIELDS_V1),
    }
    files = {
        one_shot_files.ONE_SHOT_INPUT_PATH_V1: task.canonical_bytes,
        one_shot_files.ONE_SHOT_PRODUCER_CONTEXT_PATH_V1: canonical_json_bytes_v1(context),
    }
    if observation_only:
        files[one_shot_files.ONE_SHOT_OBSERVATION_REQUEST_PATH_V1] = canonical_json_bytes_v1(
            {"schema_version": 1, "broker_identity": identity, "result_field_names": list(DELETION_RESULT_FIELDS_V1)}
        )

    def read(path: Path, _limit: int) -> bytes:
        if path not in files:
            raise FileNotFoundError(path)
        return files[path]

    calls: list[bool] = []

    def postgres_adapter(
        actual: OneShotTaskInputV1, *, observation_only: bool, endpoints: KnowledgeServiceEndpointsV1
    ) -> dict[str, object]:
        assert actual == task and endpoints.profile is KnowledgeServiceEndpointProfileV1.PRODUCTION
        calls.append(observation_only)
        return {
            "absence_probe_digest": "sha256:" + "a" * 64,
            "obligation_ref": _REFS[1],
            "target_absent": True,
            "target_kind": "postgres_relation",
            "target_ref": _REFS[4],
        }

    published: list[tuple[str, bytes]] = []
    monkeypatch.setattr(worker, "read_fixed_worker_file_v1", read)
    monkeypatch.setattr(postgres, "run_postgres_deletion_once_v1", postgres_adapter)
    monkeypatch.setattr(one_shot_files, "write_fixed_worker_record_v1",
                        lambda data, *, observation: published.append((
                            "authoritative-observation.json" if observation else "result.json", data)))
    worker.run_deletion_once_v1()
    assert calls == [observation_only]
    assert published[0][0] == ("authoritative-observation.json" if observation_only else "result.json")
    document = json.loads(published[0][1])
    assert document["task_result_profile_id"] == "deletion"
    assert document["outbox_ref"] == task.outbox_ref


@pytest.fixture
def root_parent_fd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[int]:
    """真实父 FD 只投影 root 属主输入，类型、权限位、设备和 inode 保持内核原值。"""
    parent = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    original_fstat = os.fstat

    def parent_identity(descriptor: int) -> os.stat_result:
        observed = original_fstat(descriptor)
        if descriptor != parent:
            return observed
        fields = list(observed)
        fields[stat.ST_UID], fields[stat.ST_GID] = 0, 0
        attributes = {
            name: getattr(observed, name) for name in dir(observed)
            if name.startswith("st_") and name not in {"st_uid", "st_gid"}
        }
        return os.stat_result(fields, attributes)

    try:
        with monkeypatch.context() as patch:
            patch.setattr(os, "fstat", parent_identity)
            yield parent
    finally:
        os.close(parent)


@_POSIX
def test_failed_version_cannot_delete_another_attempt(tmp_path: Path, root_parent_fd: int) -> None:
    """版本根出现另一尝试时，在首个删除前拒绝；同尝试额外正文仍可清理。"""
    version = tmp_path / "version"
    own = version / _REFS[4]
    own.mkdir(parents=True)
    (own / "unregistered-extra").write_bytes(b"failed content")
    other = version / _REFS[7]
    other.mkdir()
    snapshot = _snapshot(root_parent_fd, "version")
    with pytest.raises(LocalDeletionTargetError, match="other_attempt_protected"):
        remove_bound_local_target_v1(
            root_parent_fd, snapshot, deadline=time.monotonic() + 1, only_directory_member=_REFS[4]
        )
    assert (own / "unregistered-extra").read_bytes() == b"failed content"
    other.rmdir()
    remove_bound_local_target_v1(
        root_parent_fd, snapshot, deadline=time.monotonic() + 1, only_directory_member=_REFS[4]
    )
    assert not version.exists()


def _snapshot(parent: int, leaf: str) -> LocalDeletionTargetSnapshotV1:
    """取得父 inode 和当前目标状态，不缓存删除后的结论。"""
    directory = os.fstat(parent)
    try:
        target = os.stat(leaf, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        target = None
    return LocalDeletionTargetSnapshotV1(
        directory.st_dev,
        directory.st_ino,
        leaf,
        None if target is None else target.st_dev,
        None if target is None else target.st_ino,
    )


@_POSIX
@pytest.mark.parametrize("initially_present", [False, True])
def test_real_tree_is_removed_and_durably_observed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, root_parent_fd: int, initially_present: bool,
) -> None:
    """真实树删除及初始缺失都先同步父目录再确认成功；兄弟对象保持原字节。"""
    target = tmp_path / "attempt"
    if initially_present:
        target.mkdir(mode=0o700)
        (target / "content").write_bytes(b"evidence")
        (target / "content").chmod(0o444)
    sibling = tmp_path / "sibling"
    sibling.write_bytes(b"retain")
    parent = root_parent_fd
    original_sync = os.fsync
    synchronized: list[int] = []

    def sync_parent(descriptor: int) -> None:
        assert descriptor == parent and not target.exists()
        original_sync(descriptor)
        synchronized.append(descriptor)

    monkeypatch.setattr(os, "fsync", sync_parent)
    snapshot = _snapshot(parent, "attempt")
    remove_bound_local_target_v1(parent, snapshot, deadline=time.monotonic() + 1)
    assert not target.exists()
    assert synchronized == []
    result = observe_bound_local_target_absence_v1(
        parent, snapshot, LocalDeletionBindingV1.from_task_input(_input()), host_lifecycle={}
    )
    assert synchronized == [parent]
    assert result["target_absent"] is True and sibling.read_bytes() == b"retain"


@_POSIX
@pytest.mark.parametrize("failure", ["sync", "rebound"])
def test_absence_is_not_confirmed_after_sync_failure_or_name_reappearance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, root_parent_fd: int, failure: str,
) -> None:
    """真实删除后的同步错误或同步时同名对象再现，均不得形成成功缺失证明。"""
    target = tmp_path / "attempt"
    target.write_bytes(b"old")
    parent = root_parent_fd
    original_sync = os.fsync
    synchronized: list[int] = []

    def sync_parent(descriptor: int) -> None:
        assert descriptor == parent and not target.exists()
        synchronized.append(descriptor)
        if failure == "sync":
            raise OSError(errno.EIO, "synthetic parent synchronization failure")
        original_sync(descriptor)
        target.write_bytes(b"replacement")

    snapshot = _snapshot(parent, "attempt")
    remove_bound_local_target_v1(parent, snapshot, deadline=time.monotonic() + 1)
    monkeypatch.setattr(os, "fsync", sync_parent)
    with pytest.raises(
        OSError if failure == "sync" else LocalDeletionTargetError,
        match="synthetic parent synchronization failure" if failure == "sync" else "still_present",
    ):
        observe_bound_local_target_absence_v1(
            parent, snapshot, LocalDeletionBindingV1.from_task_input(_input()), host_lifecycle={}
        )
    assert synchronized == [parent]
    if failure == "rebound":
        assert target.read_bytes() == b"replacement"


@_POSIX
@pytest.mark.parametrize("initially_present", [False, True])
def test_new_same_name_object_is_never_deleted(
    tmp_path: Path, root_parent_fd: int, initially_present: bool,
) -> None:
    """初始缺失及替换原 inode 两种情况都不得删除后来出现的同名文件。"""
    target = tmp_path / "attempt"
    if initially_present:
        target.write_bytes(b"old")
    snapshot = _snapshot(root_parent_fd, "attempt")
    if initially_present:
        target.rename(tmp_path / "held-old-inode")
    target.write_bytes(b"replacement")
    with pytest.raises(LocalDeletionTargetError, match="rebound"):
        remove_bound_local_target_v1(root_parent_fd, snapshot, deadline=time.monotonic() + 1)
    assert target.read_bytes() == b"replacement"
    with pytest.raises(LocalDeletionTargetError, match="still_present"):
        observe_bound_local_target_absence_v1(
            root_parent_fd, snapshot, LocalDeletionBindingV1.from_task_input(_input()), host_lifecycle={}
        )


@_POSIX
def test_symlink_and_expired_deadline_fail_without_touching_target(tmp_path: Path, root_parent_fd: int) -> None:
    """不跟随符号链接，超期时在首个写动作之前失败。"""
    target = tmp_path / "content"
    target.write_bytes(b"safe")
    (tmp_path / "link").symlink_to(target)
    with pytest.raises(LocalDeletionTargetError, match="special_file"):
        remove_bound_local_target_v1(
            root_parent_fd, _snapshot(root_parent_fd, "link"), deadline=time.monotonic() + 1
        )
    with pytest.raises(LocalDeletionTargetError, match="budget_exhausted"):
        remove_bound_local_target_v1(
            root_parent_fd, _snapshot(root_parent_fd, "content"), deadline=time.monotonic() - 1
        )
    assert target.read_bytes() == b"safe"


@_ROOT_POSIX
@pytest.mark.requires_root
def test_privileged_deletion_removes_nonempty_readonly_tree(tmp_path: Path) -> None:
    """真实清理非空只读目录，保留对内核写权限的实际要求。"""
    target = tmp_path / "attempt"
    target.mkdir()
    (target / "content").write_bytes(b"evidence")
    (target / "content").chmod(0o444)
    target.chmod(0o555)
    parent = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        remove_bound_local_target_v1(parent, _snapshot(parent, "attempt"), deadline=time.monotonic() + 1)
        assert not target.exists()
    finally:
        os.close(parent)
        if target.exists():
            target.chmod(0o700)
