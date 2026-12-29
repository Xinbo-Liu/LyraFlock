"""验证索引构建只按内容身份读取，并独立回读证据正文。"""

from __future__ import annotations

import asyncio
import os
import stat
import sys
import time
from collections.abc import AsyncIterator
from hashlib import sha256
from pathlib import Path

import pytest

from knowledge_base.adapters.filesystem import content_addressed_store as content_store_module
from knowledge_base.adapters.filesystem.build_content import (
    BuildContentStorageError,
    BuildContentStorageUnavailable,
    PosixBuildMaterialContentReaderV1,
    PosixEvidenceContentCasV1,
)
from knowledge_base.adapters.filesystem.content_addressed_store import (
    ContentAddressedStoreError,
    PosixContentAddressedStore,
    Sha256TwoLevelContentAddressedPathPolicyV1,
)
from knowledge_base.domain.build.build_execution import (
    BuildEvidenceContentCreateRequestV1,
    EvidenceContentWriteResultV1,
)
from knowledge_base.domain.build.vector_build import AbsoluteBuildDeadlineV1
from knowledge_base.domain.execution.storage_capacity import (
    StorageCapacityProfileV1,
    StorageCapacitySnapshotV1,
    StorageCapacityUnavailable,
)
from tests.unit.knowledge_base.build._build_content_storage_test_support import (
    _content_ref,
    _material,
    _StableSource,
    _target,
    _uuid7,
)

_LINUX_ONLY = pytest.mark.skipif(
    os.name != "posix" or not sys.platform.startswith("linux"),
    reason="稳定 dirfd 与 no-follow 文件身份只在锁定 Linux 运行环境验证",
)


@pytest.fixture(autouse=True)
def _available_storage(monkeypatch: pytest.MonkeyPatch) -> None:
    """正文身份与流式写测试使用固定足量容量，不依赖宿主剩余空间。"""

    monkeypatch.setattr(
        content_store_module,
        "observe_directory_capacity_v1",
        lambda _descriptor, *, profile: StorageCapacitySnapshotV1(100 * 1_073_741_824, 4_000_000, profile),
    )


def _request(payload: bytes, *, deadline_ns: int | None = None) -> BuildEvidenceContentCreateRequestV1:
    """建立一次证据正文写入身份。"""

    digest = sha256(payload).digest()
    return BuildEvidenceContentCreateRequestV1(
        space_ref=_uuid7(1),
        knowledge_version_ref=_uuid7(2),
        attempt_ref=_uuid7(3),
        worker_start_ref=_uuid7(4),
        source_snapshot_ref="sha256:" + "11" * 32,
        build_input_digest=b"b" * 32,
        material_ref=_uuid7(5),
        evidence_unit_ref=_uuid7(6),
        content_object_ref="sha256:" + digest.hex(),
        content_digest=digest,
        size_bytes=len(payload),
        deadline=AbsoluteBuildDeadlineV1(
            deadline_ns if deadline_ns is not None else time.monotonic_ns() + 60_000_000_000
        ),
    )


async def _chunks(payload: bytes, *, chunk_bytes: int = 7) -> AsyncIterator[bytes]:
    """按不规则小块输出正文，证明适配器不依赖一次性完整字节。"""

    for offset in range(0, len(payload), chunk_bytes):
        yield payload[offset : offset + chunk_bytes]
        await asyncio.sleep(0)








def test_evidence_store_rejects_non_posix_runtime_before_consuming_stream(
    tmp_path: Path,
) -> None:
    """当前 Windows 开发机不得伪装成已验证的稳定 POSIX 实现。"""

    if os.name == "posix" and sys.platform.startswith("linux"):
        pytest.skip("该断言只针对非 Linux 开发环境")
    root = tmp_path / "cas"
    staging = tmp_path / "staging"
    store = PosixContentAddressedStore(
        root=root,
        path_policy=Sha256TwoLevelContentAddressedPathPolicyV1(),
    )
    adapter = PosixEvidenceContentCasV1(
        store=store,
        capacity_profile=StorageCapacityProfileV1.PRODUCTION,
        staging_root=staging,
        monotonic_ns=time.monotonic_ns,
    )
    payload = b"evidence"

    with pytest.raises(
        BuildContentStorageUnavailable,
        match="evidence_content_posix_runtime_unavailable",
    ):
        asyncio.run(
            adapter.create_if_absent(
                request=_request(payload),
                content_chunks=_chunks(payload),
            )
        )


@_LINUX_ONLY
def test_evidence_content_is_streamed_published_and_independently_read_back(
    tmp_path: Path,
) -> None:
    """写入结果不替代独立稳定句柄的完整摘要与长度核对。"""

    root = tmp_path / "cas"
    staging = tmp_path / "claim-work"
    root.mkdir(mode=0o700)
    staging.mkdir(mode=0o700)
    payload = ("项目资料证据。" * 2_000).encode()
    request = _request(payload)
    store = PosixContentAddressedStore(
        root=root,
        path_policy=Sha256TwoLevelContentAddressedPathPolicyV1(),
    )
    adapter = PosixEvidenceContentCasV1(
        store=store,
        capacity_profile=StorageCapacityProfileV1.PRODUCTION,
        staging_root=staging,
        monotonic_ns=time.monotonic_ns,
    )

    async def run() -> tuple[EvidenceContentWriteResultV1, bytes]:
        write_result = await adapter.create_if_absent(
            request=request,
            content_chunks=_chunks(payload),
        )
        observed = bytearray()
        async with adapter.open_readback(
            request=request,
            write_result=write_result,
        ) as handle:
            handle.verify_unchanged()
            for chunk in handle.iter_chunks(chunk_size=113):
                observed.extend(chunk)
            handle.verify_unchanged()
        return write_result, bytes(observed)

    write_result, observed = asyncio.run(run())

    target = _target(root, request.content_object_ref, len(payload))
    assert write_result.created_or_verified is True
    assert observed == payload
    assert target.read_bytes() == payload
    assert stat.S_IMODE(target.stat(follow_symlinks=False).st_mode) == 0o400
    staged_target = _target(staging / "canonical" / request.attempt_ref, request.content_object_ref, len(payload))
    assert list(staging.iterdir()) == [staging / "canonical"]
    assert staged_target.read_bytes() == payload
    assert staged_target.stat().st_nlink == target.stat().st_nlink == 1
    assert not os.path.samestat(staged_target.stat(), target.stat())


@_LINUX_ONLY
def test_whole_material_evidence_rechecks_stream_and_both_staged_objects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """整份材料同时作为证据时不再写中转文件，输入流和两个独立对象仍逐字核对。"""
    root, staging = tmp_path / "cas", tmp_path / "work"
    root.mkdir(mode=0o700)
    staging.mkdir(mode=0o700)
    payload = b"whole material"
    wrong = b"x" * len(payload)
    source = tmp_path / "source"
    source.write_bytes(payload)
    store = PosixContentAddressedStore(root=root, path_policy=Sha256TwoLevelContentAddressedPathPolicyV1())
    request, material = _request(payload), _material(payload)
    reader = _StableSource(source)
    try:
        store.write(reader=reader, expected_digest=request.content_object_ref, expected_size_bytes=len(payload))
    finally:
        reader.close()
    adapter = PosixEvidenceContentCasV1(store=store, staging_root=staging,
        capacity_profile=StorageCapacityProfileV1.PRODUCTION, monotonic_ns=time.monotonic_ns)

    async def verify() -> None:
        with PosixBuildMaterialContentReaderV1(store).open_content(material=material) as opened:
            await adapter.stage_material(attempt_ref=request.attempt_ref, material=material,
                                         content=opened, deadline=request.deadline)
        def unexpected_write(_parent: int) -> None:
            pytest.fail("已耐久的完整材料不应产生第三份临时文件")

        monkeypatch.setattr("knowledge_base.adapters.filesystem.build_content._create_staging_file", unexpected_write)
        assert (await adapter.create_if_absent(request=request, content_chunks=_chunks(payload))).created_or_verified
        with pytest.raises(BuildContentStorageError, match="digest_mismatch"):
            await adapter.create_if_absent(request=request, content_chunks=_chunks(wrong))
        for parent in (root, staging / "canonical" / request.attempt_ref):
            obj = _target(parent, request.content_object_ref, len(payload))
            obj.unlink()
            obj.write_bytes(wrong)
            obj.chmod(0o400)
            with pytest.raises(BuildContentStorageError, match="digest_mismatch"):
                await adapter.create_if_absent(request=request, content_chunks=_chunks(payload))
            obj.unlink()
            obj.write_bytes(payload)
            obj.chmod(0o400)

    asyncio.run(verify())


@_LINUX_ONLY
def test_evidence_content_digest_failure_removes_only_owned_staging_file(
    tmp_path: Path,
) -> None:
    """流摘要不一致时不发布对象，也不遗留本轮临时文件。"""

    root = tmp_path / "cas"
    staging = tmp_path / "claim-work"
    root.mkdir(mode=0o700)
    staging.mkdir(mode=0o700)
    declared = b"declared evidence"
    supplied = b"supplied evidence"
    request = _request(declared)
    adapter = PosixEvidenceContentCasV1(
        store=PosixContentAddressedStore(
            root=root,
            path_policy=Sha256TwoLevelContentAddressedPathPolicyV1(),
        ),
        capacity_profile=StorageCapacityProfileV1.PRODUCTION,
        staging_root=staging,
        monotonic_ns=time.monotonic_ns,
    )

    with pytest.raises(BuildContentStorageError, match="digest_mismatch"):
        asyncio.run(
            adapter.create_if_absent(
                request=request,
                content_chunks=_chunks(supplied),
            )
        )

    assert not _target(root, request.content_object_ref, len(declared)).exists()
    assert list(staging.iterdir()) == []


@_LINUX_ONLY
def test_material_reader_reconstructs_exact_range_from_directory_identity(
    tmp_path: Path,
) -> None:
    """材料读取不接受路径，只按目录给出的摘要、长度和规范文档身份返回。"""

    root = tmp_path / "cas"
    root.mkdir(mode=0o700)
    payload = "前言\n精确证据范围\n结尾".encode()
    source = tmp_path / "source.bin"
    source.write_bytes(payload)
    store = PosixContentAddressedStore(
        root=root,
        path_policy=Sha256TwoLevelContentAddressedPathPolicyV1(),
    )
    reader = _StableSource(source)
    try:
        store.write(
            reader=reader,
            expected_digest=_content_ref(payload),
            expected_size_bytes=len(payload),
        )
    finally:
        reader.close()
    material = _material(payload)
    expected = "精确证据范围".encode()
    start = payload.index(expected)

    with PosixBuildMaterialContentReaderV1(store).open_content(material=material) as opened:
        actual = b"".join(
            opened.iter_range_chunks(
                start_byte=start,
                end_byte_exclusive=start + len(expected),
                chunk_size=3,
            )
        )
        assert opened.material_ref == material.material_ref
        assert opened.canonical_document_ref == material.canonical_document_ref
        assert opened.canonical_document_digest == material.canonical_digest
        assert actual == expected


@_LINUX_ONLY
def test_open_content_detects_name_rebinding_before_context_exit(
    tmp_path: Path,
) -> None:
    """打开后替换最终名字不能被稳定句柄掩盖。"""

    root = tmp_path / "cas"
    root.mkdir(mode=0o700)
    payload = b"stable object"
    source = tmp_path / "source.bin"
    source.write_bytes(payload)
    store = PosixContentAddressedStore(
        root=root,
        path_policy=Sha256TwoLevelContentAddressedPathPolicyV1(),
    )
    source_reader = _StableSource(source)
    try:
        store.write(
            reader=source_reader,
            expected_digest=_content_ref(payload),
            expected_size_bytes=len(payload),
        )
    finally:
        source_reader.close()
    target = _target(root, _content_ref(payload), len(payload))

    with (
        pytest.raises(ContentAddressedStoreError, match="identity_changed"),
        store.open(
            expected_digest=_content_ref(payload),
            expected_size_bytes=len(payload),
        ),
    ):
        target.unlink()
        target.write_bytes(payload)
        target.chmod(0o400)


def test_readback_rejects_write_result_from_another_evidence_unit(tmp_path: Path) -> None:
    """即使摘要相同，也不能用另一证据单元的写入结果重开对象。"""

    payload = b"same bytes"
    request = _request(payload)
    write_result = EvidenceContentWriteResultV1(
        evidence_unit_ref=_uuid7(99),
        content_object_ref=request.content_object_ref,
        content_digest=request.content_digest,
        size_bytes=request.size_bytes,
        created_or_verified=True,
    )
    adapter = PosixEvidenceContentCasV1(
        store=PosixContentAddressedStore(
            root=tmp_path / "cas",
            path_policy=Sha256TwoLevelContentAddressedPathPolicyV1(),
        ),
        capacity_profile=StorageCapacityProfileV1.PRODUCTION,
        staging_root=tmp_path / "staging",
        monotonic_ns=time.monotonic_ns,
    )

    async def open_mismatched() -> None:
        async with adapter.open_readback(request=request, write_result=write_result):
            raise AssertionError("不应进入不一致写入结果上下文")

    with pytest.raises(
        BuildContentStorageError,
        match="readback_identity_mismatch",
    ):
        asyncio.run(open_mismatched())

@_LINUX_ONLY
@pytest.mark.parametrize("profile", tuple(StorageCapacityProfileV1))
@pytest.mark.parametrize("publication_kind", ("full_material", "evidence_content"))
def test_build_publications_use_the_sealed_capacity_profile(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    profile: StorageCapacityProfileV1,
    publication_kind: str,
) -> None:
    """相同 50 GiB 空闲下，两条规范发布路径按密封开发或生产策略裁决。"""

    root, staging = tmp_path / "cas", tmp_path / "staging"
    root.mkdir(mode=0o700)
    staging.mkdir(mode=0o700)
    payload = "完整规范正文及证据片段。".encode()
    store = PosixContentAddressedStore(
        root=root, path_policy=Sha256TwoLevelContentAddressedPathPolicyV1(),
        capacity_profile=profile,
    )
    adapter = PosixEvidenceContentCasV1(
        store=store, capacity_profile=profile, staging_root=staging,
        monotonic_ns=time.monotonic_ns,
    )
    request = _request(payload)
    if publication_kind == "full_material":
        source = tmp_path / "source.bin"
        source.write_bytes(payload)
        reader = _StableSource(source)
        try:
            store.write(reader=reader, expected_digest=_content_ref(payload), expected_size_bytes=len(payload))
        finally:
            reader.close()
    monkeypatch.setattr(
        content_store_module, "observe_directory_capacity_v1",
        lambda _descriptor, *, profile: StorageCapacitySnapshotV1(50 * 1_073_741_824, 4_000_000, profile),
    )

    async def publish() -> None:
        if publication_kind == "full_material":
            material = _material(payload)
            with PosixBuildMaterialContentReaderV1(store).open_content(material=material) as opened:
                await adapter.stage_material(
                    attempt_ref=request.attempt_ref, material=material, content=opened,
                    deadline=request.deadline,
                )
        else:
            result = await adapter.create_if_absent(request=request, content_chunks=_chunks(payload))
            assert result.created_or_verified

    if profile is StorageCapacityProfileV1.PRODUCTION:
        with pytest.raises(
            (BuildContentStorageUnavailable, ContentAddressedStoreError, StorageCapacityUnavailable),
        ) as rejected:
            asyncio.run(publish())
        causes: list[str] = []
        error: BaseException | None = rejected.value
        while error is not None:
            causes.append(str(error))
            error = error.__cause__
        assert "knowledge_storage_persistent_writes_blocked" in causes
        assert not (staging / "canonical").exists()
    else:
        asyncio.run(publish())
        published = _target(staging / "canonical" / request.attempt_ref, _content_ref(payload), len(payload))
        original = _target(root, _content_ref(payload), len(payload))
        assert published.read_bytes() == original.read_bytes() == payload
        assert published.stat().st_nlink == original.stat().st_nlink == 1
        assert not os.path.samestat(published.stat(), original.stat())
        assert list(staging.iterdir()) == [staging / "canonical"]
