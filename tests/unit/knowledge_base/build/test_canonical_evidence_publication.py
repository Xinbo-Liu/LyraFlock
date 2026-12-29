"""在真实 Linux 文件描述符上核验规范正文封存、重放和失败边界。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import stat
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock

import pytest

from agent_contracts.knowledge.evidence import ByteRangeV1, KnowledgeContentBindingV1
from agent_contracts.knowledge.query_request import KnowledgeQueryPlan
from knowledge_base.adapters.execution.deployment_paths import DeploymentPathsV1, bind_isolated_deployment_paths_v1
from knowledge_base.adapters.filesystem import content_addressed_store as content_store_module
from knowledge_base.adapters.filesystem.build_content import (
    PosixBuildMaterialContentReaderV1,
    PosixEvidenceContentCasV1,
)
from knowledge_base.adapters.filesystem.canonical_evidence import (
    CanonicalEvidenceError,
    publish_canonical_evidence_v1,
    verify_canonical_evidence_v1,
)
from knowledge_base.adapters.filesystem.content_addressed_store import (
    PosixContentAddressedStore,
    Sha256TwoLevelContentAddressedPathPolicyV1,
)
from knowledge_base.domain.build.build_broker import KnowledgeBuildIdentityContextBindingV1
from knowledge_base.domain.build.vector_build import AbsoluteBuildDeadlineV1
from knowledge_base.domain.execution.storage_capacity import StorageCapacityProfileV1, StorageCapacitySnapshotV1
from knowledge_base.domain.query.models import KnowledgeQueryFailure
from tests.unit.deployment._instance_test_support import WORKBENCH_RESOURCES
from tests.unit.knowledge_base.build._build_content_storage_test_support import (
    _material,
    _StableSource,
    _target,
)

pytestmark = pytest.mark.skipif(
    os.name != "posix" or getattr(os, "geteuid", lambda: -1)() != 0, reason="requires Linux root inode ownership"
)


def _ref(value: int) -> str:
    return f"01900000-0000-7000-8000-{value:012x}"


@contextmanager
def _publication() -> Iterator[
    tuple[DeploymentPathsV1, KnowledgeBuildIdentityContextBindingV1, Path, dict[str, int], tuple[int, int]]
]:
    candidate_path = Path(__file__).resolve().parents[4] / "docs/knowledge_base/contract/candidate-lock.json"
    candidate = json.loads(candidate_path.read_text(encoding="utf-8"))
    worker = candidate["fixed_policies"]["deployment"]["services"]["kb-import-build-worker"]
    worker_owner = (worker["uid"], worker["gid"])
    staging_mount = next(mount for mount in worker["mounts"] if mount["mount_code"] == "build_attempt_staging")
    host_staging = Path(staging_mount["host_source"].replace("<attempt_ref>", _ref(4)))
    assert staging_mount["host_source"] != staging_mount["container_target"]
    approved = Path(tempfile.mkdtemp(prefix="lyraflock-kb-canonical-", dir="/tmp"))
    previous_umask = os.umask(0o077)
    try:
        run = approved / "runs" / _ref(1)
        stage_parent = run / "data/lyraflock-kb" / host_staging.relative_to("/srv/lyraflock-kb")
        stage_parent.mkdir(parents=True, mode=0o700)
        (run / "data/lyraflock-kb/canonical").mkdir(mode=0o755)
        os.chown(stage_parent, *worker_owner)
        binding = KnowledgeBuildIdentityContextBindingV1(
            operation_ref=_ref(2),
            space_ref=_ref(3),
            knowledge_version_ref=_ref(5),
            attempt_ref=_ref(4),
            source_snapshot_ref="sha256:" + "11" * 32,
            build_input_digest="sha256:" + "22" * 32,
            built_access_revision=1,
            collection_ref="kb_" + _ref(3).replace("-", "") + "_" + _ref(4).replace("-", ""),
            writer_credential_ref=_ref(6),
            credential_expires_at=datetime.now(UTC) + timedelta(hours=1),
            qdrant_setup_tasks={"build_collection_create": _ref(7), "writer_credential_issue": _ref(8)},
        )
        expected: dict[str, int] = {}
        for payload in ("规范正文甲".encode(), "规范正文乙".encode()):
            digest = hashlib.sha256(payload).hexdigest()
            leaf = stage_parent / "canonical" / binding.attempt_ref / "sha256" / digest[:2] / digest[2:4] / digest
            leaf.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            leaf.write_bytes(payload)
            leaf.chmod(0o400)
            expected["sha256:" + digest] = len(payload)
        for path in stage_parent.rglob("*"):
            os.chown(path, *worker_owner)
        with bind_isolated_deployment_paths_v1(
            approved_test_root=approved, run_ref=_ref(1),
            instance_resources=WORKBENCH_RESOURCES,
        ) as paths:
            assert stage_parent == paths.host_path(host_staging)
            yield paths, binding, stage_parent, expected, worker_owner
    finally:
        os.umask(previous_umask)
        shutil.rmtree(approved)


@pytest.mark.parametrize("reader_uid", (10041, 10030, 10031, 10042))
@pytest.mark.requires_root
def test_published_content_reader_needs_only_registered_traversal_acl(
    monkeypatch: pytest.MonkeyPatch, reader_uid: int,
) -> None:
    """真实非 root 身份可核验封存正文，但不能枚举根目录或写入；未登记身份完全拒绝。"""
    from knowledge_base.adapters.filesystem import canonical_evidence as canonical
    from knowledge_base.adapters.filesystem import query_content
    from knowledge_base.application.query.authorization import QueryAuthorizationContextV1

    with _publication() as (paths, binding, _stage, expected, worker_owner):
        publish_canonical_evidence_v1(binding=binding, worker_owner=worker_owner, deployment_paths=paths)
        # /run 的 root 祖先符合生产路径合同；这里只创建本测试独占且最终删除的子树。
        with tempfile.TemporaryDirectory(prefix="lyraflock-kb-reader-acl-", dir="/run") as temporary:
            root = Path(temporary)
            root.chmod(0o755)
            content_root = root / "canonical"
            shutil.copytree(paths.host_path(Path("/srv/lyraflock-kb/canonical")), content_root)
            canonical.install_canonical_root_reader_acl_v1(content_root, application_uid=10041)
            monkeypatch.setattr(canonical, "_CANONICAL", content_root)

            reader, writer = os.pipe()
            child = os.fork()
            if child == 0:
                try:
                    os.close(reader)
                    os.setgroups([])
                    os.setgid(reader_uid)
                    os.setuid(reader_uid)
                    content_ref, size = next(iter(expected.items()))
                    # 授权替身只隔离业务 ACL 裁决；正文读取、内核权限、摘要和关闭均执行正式实现。
                    authorization = Mock(spec=QueryAuthorizationContextV1)
                    authorization.require_content.return_value = (
                        binding.space_ref, binding.knowledge_version_ref, binding.attempt_ref,
                    )
                    try:
                        text = query_content.PosixQueryContentReaderV1().read(
                            authorization=authorization, plan=Mock(spec=KnowledgeQueryPlan),
                            binding=KnowledgeContentBindingV1(_ref(80), _ref(81), content_ref, ByteRangeV1(0, size)),
                        )
                    except KnowledgeQueryFailure as error:
                        assert reader_uid == 10042 and isinstance(error.__cause__, PermissionError)
                    else:
                        assert reader_uid != 10042
                        assert "sha256:" + hashlib.sha256(text.encode()).hexdigest() == content_ref
                    verifier = canonical.PosixCanonicalEvidenceVerifierV1()
                    identity = dict(space_ref=binding.space_ref, knowledge_version_ref=binding.knowledge_version_ref,
                                    attempt_ref=binding.attempt_ref)
                    try:
                        verifier.verify(**identity, expected_objects=expected)
                    except PermissionError:
                        assert reader_uid == 10042
                    else:
                        assert reader_uid != 10042
                        with verifier.open_materials(**identity) as read_material:
                            raw = read_material(content_ref, size)
                        with pytest.raises(canonical.CanonicalEvidenceError, match="canonical_material_reader_closed"):
                            read_material(content_ref, size)
                        assert "sha256:" + hashlib.sha256(raw).hexdigest() == content_ref
                        with pytest.raises(PermissionError):
                            os.listdir(content_root)
                        with pytest.raises(PermissionError):
                            (content_root / "unauthorized-write").write_bytes(b"forbidden")
                    os.write(writer, b"passed")
                except BaseException as error:
                    os.write(writer, type(error).__name__.encode())
                    os._exit(1)
                os._exit(0)
            os.close(writer)
            observed = os.read(reader, 128)
            os.close(reader)
            assert os.waitpid(child, 0)[1] == 0, observed
            assert observed == b"passed"


@pytest.mark.requires_root
def test_root_publication_with_umask_077_and_idempotent_readback() -> None:
    """077 不得使新空间目录失去共享只读权限，重放仍回读同一版本树。"""
    with _publication() as (paths, binding, stage, expected, worker_owner):
        publish_canonical_evidence_v1(binding=binding, worker_owner=worker_owner, deployment_paths=paths)
        assert not (stage / "canonical").exists()
        version = (
            paths.host_path(Path("/srv/lyraflock-kb/canonical")) / binding.space_ref / binding.knowledge_version_ref
        )
        for path in (version.parent, version, *version.rglob("*")):
            identity = path.stat()
            assert (identity.st_uid, identity.st_gid) == (0, 0)
            assert stat.S_IMODE(identity.st_mode) == (0o555 if path.is_dir() else 0o444)
            if path.is_file():
                assert identity.st_nlink == 1
        publish_canonical_evidence_v1(binding=binding, worker_owner=worker_owner, deployment_paths=paths)
        verify_canonical_evidence_v1(
            space_ref=binding.space_ref,
            knowledge_version_ref=binding.knowledge_version_ref,
            attempt_ref=binding.attempt_ref,
            expected_objects=expected,
            deployment_paths=paths,
        )


@pytest.mark.requires_root
def test_published_tree_rejects_permission_change_and_foreign_attempt() -> None:
    """已有目标不能因摘要相同而接受额外尝试，封存权限变化也必须被回读发现。"""
    with _publication() as (paths, binding, _stage, expected, worker_owner):
        publish_canonical_evidence_v1(binding=binding, worker_owner=worker_owner, deployment_paths=paths)
        version = (
            paths.host_path(Path("/srv/lyraflock-kb/canonical")) / binding.space_ref / binding.knowledge_version_ref
        )
        leaf = next(path for path in version.rglob("*") if path.is_file())
        leaf.chmod(0o400)
        with pytest.raises(CanonicalEvidenceError, match="canonical_file_identity_invalid"):
            verify_canonical_evidence_v1(
                space_ref=binding.space_ref,
                knowledge_version_ref=binding.knowledge_version_ref,
                attempt_ref=binding.attempt_ref,
                expected_objects=expected,
                deployment_paths=paths,
            )
        leaf.chmod(0o444)
        (version / _ref(99)).mkdir(mode=0o555)
        with pytest.raises(CanonicalEvidenceError, match="canonical_attempt_identity_mismatch"):
            publish_canonical_evidence_v1(binding=binding, worker_owner=worker_owner, deployment_paths=paths)


@pytest.mark.requires_root
def test_staged_hardlink_is_not_published() -> None:
    """CAS 外链会让旧内容可变；封存必须在发布前拒绝，并保留原待清理目录。"""
    with _publication() as (paths, binding, stage, _expected, worker_owner):
        leaf = next(path for path in (stage / "canonical").rglob("*") if path.is_file())
        os.link(leaf, stage / "forbidden-link")
        with pytest.raises(CanonicalEvidenceError, match="canonical_file_identity_invalid"):
            publish_canonical_evidence_v1(binding=binding, worker_owner=worker_owner, deployment_paths=paths)
        assert (stage / "canonical").exists()
        assert not (
            paths.host_path(Path("/srv/lyraflock-kb/canonical")) / binding.space_ref / binding.knowledge_version_ref
        ).exists()


@pytest.mark.requires_root
def test_full_material_copy_is_independent_then_root_published(monkeypatch: pytest.MonkeyPatch) -> None:
    """完整材料原字节经真实 CAS 复制到同尝试树，封存后保留单链接与精确摘要。

    参数:
        monkeypatch（pytest.MonkeyPatch）表示只替换无关剩余容量观察的固定足量夹具。
    """
    monkeypatch.setattr(
        content_store_module, "observe_directory_capacity_v1",
        lambda _descriptor, *, profile: StorageCapacitySnapshotV1(100 * 1_073_741_824, 4_000_000, profile),
    )
    with _publication() as (paths, binding, stage, expected, worker_owner):
        root = stage.parent / "material-cas"
        root.mkdir(mode=0o700)
        source = root.parent / "source.bin"
        payload = ("完整材料含不可检索结构\n" * 50).encode()
        source.write_bytes(payload)
        digest = "sha256:" + hashlib.sha256(payload).hexdigest()
        store = PosixContentAddressedStore(root=root, path_policy=Sha256TwoLevelContentAddressedPathPolicyV1())
        reader = _StableSource(source)
        try:
            store.write(reader=reader, expected_digest=digest, expected_size_bytes=len(payload))
        finally:
            reader.close()
        material = replace(_material(payload), material_content_digest=hashlib.sha256(payload).digest())
        # CAS 按执行进程核当前 UID；本夹具在 root 进程完成复制后再恢复正式 worker 归属。
        for path in (stage, stage / "canonical", *(stage / "canonical").rglob("*")):
            os.chown(path, 0, 0)
        with PosixBuildMaterialContentReaderV1(store).open_content(material=material) as opened:
            asyncio.run(PosixEvidenceContentCasV1(
                store=store, capacity_profile=StorageCapacityProfileV1.PRODUCTION,
                staging_root=stage, monotonic_ns=time.monotonic_ns,
            ).stage_material(attempt_ref=binding.attempt_ref, material=material, content=opened,
                             deadline=AbsoluteBuildDeadlineV1(time.monotonic_ns() + 10_000_000_000)))
        staged = _target(stage / "canonical" / binding.attempt_ref, digest, len(payload))
        assert staged.read_bytes() == payload
        assert staged.stat().st_ino != _target(root, digest, len(payload)).stat().st_ino
        assert staged.stat().st_nlink == 1
        # 本测试进程以 root 执行复制；归属夹具恢复为实际 worker 的固定身份后测试封存。
        for path in (stage, stage / "canonical", *(stage / "canonical").rglob("*")):
            os.chown(path, *worker_owner)
        expected[digest] = len(payload)
        publish_canonical_evidence_v1(binding=binding, worker_owner=worker_owner, deployment_paths=paths)
        verify_canonical_evidence_v1(
            space_ref=binding.space_ref, knowledge_version_ref=binding.knowledge_version_ref,
            attempt_ref=binding.attempt_ref, expected_objects=expected, deployment_paths=paths,
        )
