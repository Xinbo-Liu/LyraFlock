"""验证治理内容删除不能把复合内部引用扩为任意路径或另一个版本。"""

import os
import stat
import time
from dataclasses import replace
from pathlib import Path

import pytest

from agent_contracts.deployment.runtime_layout import KNOWLEDGE_CANONICAL_ROOT_PATH, KNOWLEDGE_CAS_ROOT_PATH
from agent_contracts.knowledge.primitives import KnowledgeContractError
from knowledge_base.adapters.filesystem.deletion_target import (
    LocalDeletionTargetError,
    LocalDeletionTargetSnapshotV1,
    observe_bound_local_target_absence_v1,
    remove_bound_local_target_v1,
    resolve_local_deletion_target_path_v1,
)
from knowledge_base.domain.build.build_broker import IMPORT_BUILD_WORKER_GID_V1, IMPORT_BUILD_WORKER_UID_V1
from knowledge_base.domain.governance.cas_reclaim import CasDeletionSlotV1
from knowledge_base.domain.governance.deletion import deletion_profile_leaf_v1, local_deletion_binding_v1
from knowledge_base.domain.governance.governed_deletion import (
    GovernedContentDeletionBindingV1,
    parse_governed_evidence_target_ref_v1,
)
from tests.unit.knowledge_base.governance._governed_deletion_test_support import (
    _ATTEMPT,
    _DIGEST,
    _SPACE,
    _VERSION,
    _binding,
    _task,
)


@pytest.fixture
def cas_binding() -> GovernedContentDeletionBindingV1:
    """治理 CAS 删除固定到同一登记内容和删除槽。"""
    return replace(
        _binding(),
        target_kind="canonical_content",
        target_ref=_DIGEST,
        cas_slot=CasDeletionSlotV1("01900000-0000-7000-8000-000000000006", _ATTEMPT, 1, 17),
    )


@pytest.mark.parametrize("target", [
    _DIGEST,
    f"{_VERSION}|{_ATTEMPT}|../../elsewhere",
    f"{_VERSION}|{_ATTEMPT}|{_DIGEST}|extra",
    f"{_VERSION.upper()}|{_ATTEMPT}|sha256:" + "AB" * 32,
    f"{_VERSION}|00000000-0000-0000-0000-000000000000|{_DIGEST}",
])
def test_governed_evidence_rejects_ambiguous_or_path_targets(target: str) -> None:
    """旧sha与任何路径、额外组件或非规范摘要都不能解析为可删除证据副本。

    参数:
        target（str）表示必须拒绝的未绑定或不规范目标引用。
    """
    with pytest.raises(KnowledgeContractError):
        parse_governed_evidence_target_ref_v1(target)


def test_governed_content_paths_keep_scope_and_publication_identity() -> None:
    """CAS使用无连字符空间根，证据使用原版本尝试根，不能沿kind名称删除整版。"""
    binding = _binding()
    assert resolve_local_deletion_target_path_v1(binding) == (
        KNOWLEDGE_CANONICAL_ROOT_PATH / _SPACE / _VERSION / _ATTEMPT / "sha256/ab/ab" / ("ab" * 32)
    )
    cas = replace(
        binding, trigger_object_kind="space", trigger_object_ref=_SPACE,
        target_kind="canonical_content", target_ref=_DIGEST, effect_kind="committed_access_change",
    )
    assert resolve_local_deletion_target_path_v1(cas) == (
        KNOWLEDGE_CAS_ROOT_PATH / _SPACE.replace("-", "") / "sha256/ab/ab" / ("ab" * 32)
    )
    with pytest.raises(KnowledgeContractError, match="version_mismatch"):
        replace(binding, target_ref=f"{_SPACE}|{_ATTEMPT}|{_DIGEST}")
    with pytest.raises(KnowledgeContractError, match="version_effect_invalid"):
        replace(binding, effect_ref=_SPACE)


def test_governed_task_cannot_mix_build_context_or_exchange_effect(
    cas_binding: GovernedContentDeletionBindingV1,
) -> None:
    """同一local能力可删除治理叶，但不能混用旧构建证明或跨操作换生效事实。"""
    binding = cas_binding
    task = _task(binding)
    assert deletion_profile_leaf_v1(task) == "local"
    assert local_deletion_binding_v1(task) == binding
    payload = task.task_input_object()
    payload["server_context"] = {"attempt_ref": _ATTEMPT}
    with pytest.raises(KnowledgeContractError, match="context_invalid"):
        local_deletion_binding_v1(_task(binding, task_payload=payload))
    with pytest.raises(KnowledgeContractError, match="context_mismatch"):
        local_deletion_binding_v1(_task(binding, operation_ref=_SPACE))


@pytest.mark.skipif(os.name != "posix", reason="需要真实 POSIX 目录描述符和文件操作")
def test_governed_cas_keeps_sibling_and_rejects_owner_or_name_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cas_binding: GovernedContentDeletionBindingV1,
) -> None:
    """固定父 FD 只控制属主输入；权限位、inode 与同名对象仍由删除适配器核验。"""
    binding = cas_binding
    parent = tmp_path / "cas-parent"
    parent.mkdir(mode=0o700)
    leaf = parent / ("ab" * 32)
    leaf.write_bytes(b"remove this exact CAS object")
    leaf.chmod(0o400)
    sibling = parent / ("cd" * 32)
    sibling.write_bytes(b"retain")
    descriptor = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
    original_fstat = os.fstat
    owner = (IMPORT_BUILD_WORKER_UID_V1, IMPORT_BUILD_WORKER_GID_V1)

    def parent_identity(actual: int) -> os.stat_result:
        observed = original_fstat(actual)
        if actual != descriptor:
            return observed
        fields = list(observed)
        fields[stat.ST_UID], fields[stat.ST_GID] = owner
        attributes = {
            name: getattr(observed, name) for name in dir(observed)
            if name.startswith("st_") and name not in {"st_uid", "st_gid"}
        }
        return os.stat_result(fields, attributes)

    try:
        directory, target = os.fstat(descriptor), os.stat(leaf)
        snapshot = LocalDeletionTargetSnapshotV1(
            directory.st_dev,
            directory.st_ino,
            leaf.name,
            target.st_dev,
            target.st_ino,
        )
        with monkeypatch.context() as patch:
            patch.setattr(os, "fstat", parent_identity)
            for mismatched_owner in (
                (IMPORT_BUILD_WORKER_UID_V1 + 1, IMPORT_BUILD_WORKER_GID_V1),
                (IMPORT_BUILD_WORKER_UID_V1, IMPORT_BUILD_WORKER_GID_V1 + 1),
            ):
                owner = mismatched_owner
                with pytest.raises(LocalDeletionTargetError, match="cas_parent_untrusted"):
                    remove_bound_local_target_v1(
                        descriptor, snapshot, deadline=time.monotonic() + 1, binding=binding
                    )
                assert leaf.read_bytes() == b"remove this exact CAS object"
            owner = (IMPORT_BUILD_WORKER_UID_V1, IMPORT_BUILD_WORKER_GID_V1)
            with pytest.raises(LocalDeletionTargetError, match="parent_changed"):
                remove_bound_local_target_v1(
                    descriptor, replace(snapshot, parent_inode=snapshot.parent_inode + 1),
                    deadline=time.monotonic() + 1, binding=binding,
                )
            parent.chmod(0o770)
            try:
                with pytest.raises(LocalDeletionTargetError, match="cas_parent_untrusted"):
                    remove_bound_local_target_v1(
                        descriptor, snapshot, deadline=time.monotonic() + 1, binding=binding
                    )
            finally:
                parent.chmod(0o700)
            assert leaf.read_bytes() == b"remove this exact CAS object"
            remove_bound_local_target_v1(descriptor, snapshot, deadline=time.monotonic() + 1, binding=binding)
            observed = observe_bound_local_target_absence_v1(descriptor, snapshot, binding, host_lifecycle={})
            assert observed["target_ref"] == _DIGEST and observed["target_absent"] is True
            assert sibling.read_bytes() == b"retain"
            leaf.write_bytes(b"new inode")
            with pytest.raises(LocalDeletionTargetError, match="still_present"):
                observe_bound_local_target_absence_v1(descriptor, snapshot, binding, host_lifecycle={})
            assert leaf.read_bytes() == b"new inode"
    finally:
        os.close(descriptor)


@pytest.mark.skipif(
    os.name != "posix" or getattr(os, "geteuid", lambda: -1)() != 0,
    reason="实际 CAS 跨 UID 删除需要隔离 Linux root 权限",
)
@pytest.mark.requires_root
def test_privileged_governed_cas_deletes_registered_worker_owned_leaf(
    tmp_path: Path, cas_binding: GovernedContentDeletionBindingV1,
) -> None:
    """真实工作器属主和只读叶由删除进程跨 UID 清理，不投影身份或目录权限。"""
    parent = tmp_path / "cas-parent"
    parent.mkdir(mode=0o700)
    leaf = parent / ("ab" * 32)
    leaf.write_bytes(b"remove this exact CAS object")
    leaf.chmod(0o400)
    descriptor = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
    parent_reowned = False
    try:
        directory, target = os.fstat(descriptor), leaf.stat()
        snapshot = LocalDeletionTargetSnapshotV1(
            directory.st_dev, directory.st_ino, leaf.name, target.st_dev, target.st_ino,
        )
        os.chown(parent, IMPORT_BUILD_WORKER_UID_V1, IMPORT_BUILD_WORKER_GID_V1)
        parent_reowned = True
        os.chown(leaf, IMPORT_BUILD_WORKER_UID_V1, IMPORT_BUILD_WORKER_GID_V1)
        remove_bound_local_target_v1(descriptor, snapshot, deadline=time.monotonic() + 1, binding=cas_binding)
        assert not leaf.exists()
    finally:
        os.close(descriptor)
        if parent_reowned:
            os.chown(parent, directory.st_uid, directory.st_gid)
