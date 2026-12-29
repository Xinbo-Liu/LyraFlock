"""内容寻址安全写入与固定正文分段的聚焦合同测试。"""

from __future__ import annotations

import errno
import hashlib
import multiprocessing
import os
import signal
import stat
import sys
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from host_filesystem.file_identity import link_unnamed_inode_at_v1
from knowledge_base.adapters.filesystem import (
    content_addressed_store as content_store_module,
)
from knowledge_base.adapters.filesystem.content_addressed_store import (
    ContentAddressedStoreError,
    ContentAddressedStoreUnavailable,
    PosixContentAddressedStore,
    Sha256TwoLevelContentAddressedPathPolicyV1,
)
from knowledge_base.application.build.evidence_segmentation import (
    CanonicalSafeBoundaryPolicyV1,
    FixedProseSegmentationV1,
    FixedSegmentationUnverifiable,
)
from knowledge_base.domain.execution.storage_capacity import StorageCapacitySnapshotV1
from knowledge_base.domain.foundation.content import (
    CANONICAL_SAFE_BOUNDARY_POLICY_ID_V1,
    FIXED_PROSE_MAXIMUM_TOKENS_V1,
    FIXED_PROSE_OVERLAP_TOKENS_V1,
    FIXED_PROSE_TARGET_TOKENS_V1,
    ContentAddressedObjectLocationV1,
    ContentContractError,
    ProseSegmentRangeV1,
    TokenizerEncodingV1,
)
from knowledge_base.domain.import_processing.document_parser import DOCUMENT_PARSER_UID_V1
from knowledge_base.ports.content import TokenizerPort
from knowledge_base.ports.imports import ContentAddressedWriteResultV1
from tests.unit.knowledge_base.build._segmentation_test_support import (
    _TOKENIZER_IDENTITY,
    _word_fixture,
    _WordTokenizer,
)

_LINUX_ONLY = pytest.mark.skipif(
    os.name != "posix" or not sys.platform.startswith("linux"),
    reason="稳定 dirfd 与匿名 inode 发布只在锁定 Linux 运行环境验证",
)



@pytest.fixture(autouse=True)
def _available_storage(monkeypatch: pytest.MonkeyPatch) -> None:
    """文件身份测试固定全局容量；原有单对象分配量仍由各测试独立验证。"""

    monkeypatch.setattr(
        content_store_module,
        "observe_directory_capacity_v1",
        lambda _descriptor, **_kwargs: StorageCapacitySnapshotV1(100 * 1_073_741_824, 4_000_000),
    )




class _RecordedBoundaryPolicy:
    """返回预定范围并记录应用层传入的全部冻结参数。"""

    def __init__(
        self,
        ranges: tuple[ProseSegmentRangeV1, ...],
        *,
        policy_id: str = CANONICAL_SAFE_BOUNDARY_POLICY_ID_V1,
    ) -> None:
        self._ranges = ranges
        self._policy_id = policy_id
        self.calls: list[tuple[int, int, int]] = []

    @property
    def policy_id(self) -> str:
        """返回测试指定的策略身份。"""

        return self._policy_id

    def plan_prose(
        self,
        *,
        text: str,
        tokenizer: TokenizerPort,
        target_tokens: int,
        maximum_tokens: int,
        overlap_tokens: int,
    ) -> tuple[ProseSegmentRangeV1, ...]:
        """记录参数，不在测试替身中重新实现生产边界算法。"""

        del text, tokenizer
        self.calls.append((target_tokens, maximum_tokens, overlap_tokens))
        return self._ranges


class _ContextMismatchTokenizer(_WordTokenizer):
    """保持数量不变但篡改切片首令牌，模拟未对齐的 BPE 上下文边界。"""

    def encode(self, text: str) -> TokenizerEncodingV1:
        """仅对从 w320 开始的切片改写首令牌 ID。"""

        result = super().encode(text)
        if not text.startswith("w320 "):
            return result
        first = replace(result.tokens[0], token_id=999_999)
        return replace(result, tokens=(first, *result.tokens[1:]))




def _valid_ranges() -> tuple[str, tuple[ProseSegmentRangeV1, ...], tuple[int, ...]]:
    """构造 384 token 首段和精确 64 token 重叠的第二段。"""

    text, starts = _word_fixture()
    # 测试 tokenizer 把分隔空格归入前一 token；首段端点必须保留该 token 的完整范围。
    first_end = starts[384]
    return (
        text,
        (
            ProseSegmentRangeV1(0, first_end),
            ProseSegmentRangeV1(starts[320], len(text)),
        ),
        starts,
    )


def test_recorded_word_ranges_match_the_real_safe_boundary_planner() -> None:
    """合法夹具必须与真实规划器和 tokenizer 原端点一致，包含归属前一 token 的空格。"""
    text, ranges, _starts = _valid_ranges()
    planned = CanonicalSafeBoundaryPolicyV1().plan_prose(
        text=text,
        tokenizer=_WordTokenizer(),
        target_tokens=FIXED_PROSE_TARGET_TOKENS_V1,
        maximum_tokens=FIXED_PROSE_MAXIMUM_TOKENS_V1,
        overlap_tokens=FIXED_PROSE_OVERLAP_TOKENS_V1,
    )
    assert ranges == planned


def test_same_word_ids_do_not_allow_trimming_the_token_owned_separator() -> None:
    """真实词 ID 和数量不变，也不能删除完整 token 所含的分隔空格后自称安全切点。"""
    text, ranges, _starts = _valid_ranges()
    trimmed = (replace(ranges[0], end_scalar=ranges[0].end_scalar - 1), *ranges[1:])
    service = FixedProseSegmentationV1(
        tokenizer=_WordTokenizer(),
        tokenizer_identity=_TOKENIZER_IDENTITY,
        boundary_policy=_RecordedBoundaryPolicy(trimmed),
    )
    with pytest.raises(FixedSegmentationUnverifiable, match="^canonical_boundary_token_offset_mismatch$"):
        service.segment_prose(canonical_text=text)


def test_fixed_prose_segmentation_passes_only_locked_parameters_and_recounts_ranges() -> None:
    """验证固定分段只传递锁定参数，并独立复核各区间计数。"""
    text, ranges, _starts = _valid_ranges()
    tokenizer = _WordTokenizer()
    boundary_policy = _RecordedBoundaryPolicy(ranges)

    result = FixedProseSegmentationV1(
        tokenizer=tokenizer,
        tokenizer_identity=_TOKENIZER_IDENTITY,
        boundary_policy=boundary_policy,
    ).segment_prose(canonical_text=text)

    assert boundary_policy.calls == [
        (
            FIXED_PROSE_TARGET_TOKENS_V1,
            FIXED_PROSE_MAXIMUM_TOKENS_V1,
            FIXED_PROSE_OVERLAP_TOKENS_V1,
        )
    ]
    assert [(item.ordinal, item.token_count) for item in result] == [(0, 384), (1, 280)]
    assert [(item.start_token, item.end_token_exclusive) for item in result] == [(0, 384), (320, 600)]
    assert [(item.start_byte, item.end_byte_exclusive) for item in result] == [
        (0, len(result[0].text.encode("utf-8"))),
        (len(text[: ranges[1].start_scalar].encode("utf-8")), len(text.encode("utf-8"))),
    ]
    assert result[0].text == text[ranges[0].start_scalar : ranges[0].end_scalar]
    assert result[1].text == text[ranges[1].start_scalar : ranges[1].end_scalar]


@pytest.mark.parametrize(
    ("tokenizer", "policy_id", "expected_code"),
    [
        (
            _WordTokenizer(
                identity=replace(
                    _TOKENIZER_IDENTITY,
                    revision="0" * 40,
                )
            ),
            CANONICAL_SAFE_BOUNDARY_POLICY_ID_V1,
            "tokenizer_identity_mismatch",
        ),
        (_WordTokenizer(), "unregistered_boundary_policy", "boundary_policy_identity_mismatch"),
        (_WordTokenizer(invalid_count=True), CANONICAL_SAFE_BOUNDARY_POLICY_ID_V1, "tokenizer_encoding_invalid"),
    ],
)
def test_fixed_prose_segmentation_rejects_identity_and_count_mismatch(
    tokenizer: _WordTokenizer,
    policy_id: str,
    expected_code: str,
) -> None:
    """验证分段结果的策略身份或计数不一致时失败关闭。"""
    text, ranges, _starts = _valid_ranges()
    service = FixedProseSegmentationV1(
        tokenizer=tokenizer,
        tokenizer_identity=_TOKENIZER_IDENTITY,
        boundary_policy=_RecordedBoundaryPolicy(ranges, policy_id=policy_id),
    )

    with pytest.raises(FixedSegmentationUnverifiable, match=expected_code):
        service.segment_prose(canonical_text=text)


@pytest.mark.parametrize(
    ("ranges_factory", "expected_code"),
    [
        (
            lambda text, starts: (
                ProseSegmentRangeV1(0, starts[384]),
                ProseSegmentRangeV1(starts[321], len(text)),
            ),
            "canonical_boundary_overlap_mismatch",
        ),
        (
            lambda text, starts: (
                ProseSegmentRangeV1(0, starts[513]),
                ProseSegmentRangeV1(starts[449], len(text)),
            ),
            "canonical_segment_token_limit_exceeded",
        ),
        (
            lambda text, starts: (
                ProseSegmentRangeV1(0, starts[300]),
                ProseSegmentRangeV1(starts[301], len(text)),
            ),
            "canonical_boundary_progression_invalid",
        ),
    ],
)
def test_fixed_prose_segmentation_rejects_malformed_boundary_plans(
    ranges_factory: Callable[[str, tuple[int, ...]], tuple[ProseSegmentRangeV1, ...]],
    expected_code: str,
) -> None:
    """验证固定分段拒绝交叠、缺口等非规范边界方案。"""
    text, starts = _word_fixture()
    ranges = ranges_factory(text, starts)
    service = FixedProseSegmentationV1(
        tokenizer=_WordTokenizer(),
        tokenizer_identity=_TOKENIZER_IDENTITY,
        boundary_policy=_RecordedBoundaryPolicy(ranges),
    )

    with pytest.raises(FixedSegmentationUnverifiable, match=expected_code):
        service.segment_prose(canonical_text=text)


def test_fixed_prose_segmentation_rejects_equal_count_but_noncontiguous_token_ids() -> None:
    """令牌数量和 64 重叠相同也不能冒充整篇编码中的连续子序列。"""

    text, ranges, _starts = _valid_ranges()
    service = FixedProseSegmentationV1(
        tokenizer=_ContextMismatchTokenizer(),
        tokenizer_identity=_TOKENIZER_IDENTITY,
        boundary_policy=_RecordedBoundaryPolicy(ranges),
    )

    with pytest.raises(
        FixedSegmentationUnverifiable,
        match="canonical_boundary_token_subsequence_mismatch",
    ):
        service.segment_prose(canonical_text=text)


def test_evidence_segmentation_preserves_small_tables_and_indexes_oversized_ranges() -> None:
    """表格只走完整材料单元，禁止猜测行列边界。"""

    text, ranges, _starts = _valid_ranges()
    service = FixedProseSegmentationV1(
        tokenizer=_WordTokenizer(),
        tokenizer_identity=_TOKENIZER_IDENTITY,
        boundary_policy=_RecordedBoundaryPolicy(ranges),
    )

    small_text = " ".join(text.split()[:512])
    result = service.segment_table_cells(canonical_table_text=small_text)
    assert len(result) == 1
    assert result[0].ordinal == 0
    assert result[0].text == small_text
    assert result[0].token_count == 512

    from knowledge_base.domain.foundation.content import TableFragmentSegmentV1

    degraded = service.segment_table_cells(canonical_table_text=text)
    assert len(degraded) == 2 and all(isinstance(item, TableFragmentSegmentV1) for item in degraded)
    assert degraded[0].start_scalar == 0 and degraded[-1].end_scalar == len(text)
    assert all(isinstance(item, TableFragmentSegmentV1) and item.token_count <= 512
               and item.retrieval_text == item.text for item in degraded)



@pytest.mark.parametrize(
    ("directory_names", "object_name"),
    [(("objects", ".."), "digest"), (("objects/escape",), "digest"), ((), "../digest")],
)
def test_content_location_rejects_path_escape(
    directory_names: tuple[str, ...],
    object_name: str,
) -> None:
    """验证内容位置类型拒绝可逃离对象根的路径组成。"""
    with pytest.raises(ContentContractError):
        ContentAddressedObjectLocationV1(
            content_ref="sha256:" + "a" * 64,
            directory_names=directory_names,
            object_name=object_name,
        )


def test_frozen_sha256_path_policy_returns_one_exact_relative_location() -> None:
    """验证冻结 SHA-256 路径策略稳定生成唯一相对位置。"""
    digest = "sha256:" + "0123456789abcdef" * 4
    policy = Sha256TwoLevelContentAddressedPathPolicyV1()

    first = policy.resolve(digest=digest, size_bytes=1)
    second = policy.resolve(digest=digest, size_bytes=8 * 1024**3)

    assert policy.policy_id == "sha256_two_level_full_digest_v1"
    assert first == second
    assert first.content_ref == digest
    assert first.directory_names == ("sha256", "01", "23")
    assert first.object_name == digest[7:]


@pytest.mark.parametrize(
    ("digest", "size_bytes", "expected_code"),
    [
        ("012345", 1, "cas_path_digest_invalid"),
        ("sha256:" + "a" * 64, 0, "cas_path_size_invalid"),
        ("sha256:" + "a" * 64, True, "cas_path_size_invalid"),
    ],
)
def test_frozen_sha256_path_policy_rejects_invalid_identity(
    digest: str,
    size_bytes: int,
    expected_code: str,
) -> None:
    """验证冻结路径策略拒绝非法摘要或对象大小。"""
    with pytest.raises(ContentAddressedStoreUnavailable, match=expected_code):
        Sha256TwoLevelContentAddressedPathPolicyV1().resolve(
            digest=digest,
            size_bytes=size_bytes,
        )


def test_content_store_rejects_filesystem_root_as_object_root() -> None:
    """验证内容存储不会把文件系统根目录接受为对象根。"""
    with pytest.raises(ContentAddressedStoreUnavailable, match="cas_root_path_invalid"):
        PosixContentAddressedStore(
            root=Path("/"),
            path_policy=Sha256TwoLevelContentAddressedPathPolicyV1(),
        )


@pytest.mark.parametrize(
    ("available_blocks", "should_pass"),
    [(262_145, False), (262_146, True)],
)
def test_content_capacity_rounds_new_allocation_and_preserves_one_gibibyte(
    monkeypatch: pytest.MonkeyPatch,
    available_blocks: int,
    should_pass: bool,
) -> None:
    """验证新增对象按块取整，并始终保留一 GiB 可用空间。"""
    monkeypatch.setattr(
        os,
        "fstatvfs",
        lambda _descriptor: SimpleNamespace(
            f_frsize=4096,
            f_bavail=available_blocks,
        ),
        raising=False,
    )

    if should_pass:
        content_store_module._require_new_object_capacity(  # noqa: SLF001
            17,
            expected_size_bytes=4097,
        )
    else:
        with pytest.raises(
            ContentAddressedStoreUnavailable,
            match="raw_cas_capacity_temporarily_unavailable",
        ):
            content_store_module._require_new_object_capacity(  # noqa: SLF001
                17,
                expected_size_bytes=4097,
            )


def test_content_directory_and_object_require_exact_owner_and_modes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CAS 目录和对象必须同时匹配有效 UID 与冻结权限位。"""

    monkeypatch.setattr(content_store_module, "_current_effective_uid", lambda: 10020)
    directory = content_store_module._DirectoryIdentityV1(  # noqa: SLF001
        device=1,
        inode=2,
        mode=stat.S_IFDIR | 0o700,
        owner_uid=DOCUMENT_PARSER_UID_V1,
        owner_gid=10020,
    )
    stored_file = content_store_module._FileIdentityV1(  # noqa: SLF001
        device=1,
        inode=3,
        mode=stat.S_IFREG | 0o400,
        owner_uid=DOCUMENT_PARSER_UID_V1,
        owner_gid=10020,
        link_count=1,
        size_bytes=1,
        modified_ns=1,
        changed_ns=1,
        allocated_blocks=1,
    )

    with pytest.raises(ContentAddressedStoreError, match="directory_owner_mismatch"):
        content_store_module._require_private_directory(  # noqa: SLF001
            directory,
            code="directory_owner_mismatch",
        )
    with pytest.raises(ContentAddressedStoreError, match="object_owner_mismatch"):
        content_store_module._require_stored_file(  # noqa: SLF001
            stored_file,
            expected_size_bytes=1,
            code="object_owner_mismatch",
        )

    wider_directory = replace(directory, owner_uid=10020, mode=stat.S_IFDIR | 0o755)
    wider_file = replace(stored_file, owner_uid=10020, mode=stat.S_IFREG | 0o444)
    with pytest.raises(ContentAddressedStoreError, match="directory_mode_mismatch"):
        content_store_module._require_private_directory(  # noqa: SLF001
            wider_directory,
            code="directory_mode_mismatch",
        )
    with pytest.raises(ContentAddressedStoreError, match="object_mode_mismatch"):
        content_store_module._require_stored_file(  # noqa: SLF001
            wider_file,
            expected_size_bytes=1,
            code="object_mode_mismatch",
        )


class _UnregisteredDigestPathPolicy:
    """提供不同身份和布局，证明存储适配器拒绝未登记策略。"""

    @property
    def policy_id(self) -> str:
        """返回不会冒充冻结生产布局的测试策略身份。"""

        return "test_digest_path_v1"

    def resolve(
        self,
        *,
        digest: str,
        size_bytes: int,
    ) -> ContentAddressedObjectLocationV1:
        """返回一个安全但未登记的相对位置。"""

        del size_bytes
        return ContentAddressedObjectLocationV1(
            content_ref=digest,
            directory_names=("objects", digest[7:9]),
            object_name=digest[9:],
        )


def test_content_store_rejects_unregistered_path_policy_identity() -> None:
    """安全相对路径也不能绕过候选锁登记的策略身份。"""

    with pytest.raises(ContentAddressedStoreUnavailable, match="cas_path_policy_identity_mismatch"):
        PosixContentAddressedStore(
            root=Path("/srv/lyraflock-kb/cas/018f0a12345670008000000000000001"),
            path_policy=_UnregisteredDigestPathPolicy(),
        )


def _frozen_target(root: Path, digest: str) -> Path:
    """返回冻结生产策略为摘要计算的断言路径。"""

    location = Sha256TwoLevelContentAddressedPathPolicyV1().resolve(
        digest=digest,
        size_bytes=1,
    )
    return root.joinpath(*location.directory_names, location.object_name)


class _StableFdReader:
    """围绕真实只读描述符实现测试所需稳定来源端口。"""

    def __init__(self, path: Path) -> None:
        self._descriptor = os.open(path, os.O_RDONLY)
        self._identity = os.fstat(self._descriptor)

    @property
    def descriptor(self) -> int:
        """返回测试持有的只读描述符。"""

        return self._descriptor

    @property
    def size_bytes(self) -> int:
        """返回打开时长度。"""

        return self._identity.st_size

    def iter_chunks(self, *, chunk_size: int = 1_048_576) -> Iterator[bytes]:
        """用 pread 分块读取且不共享偏移。"""

        offset = 0
        while offset < self._identity.st_size:
            chunk = os.pread(
                self._descriptor,
                min(chunk_size, self._identity.st_size - offset),
                offset,
            )
            if not chunk:
                break
            offset += len(chunk)
            yield chunk

    def verify_unchanged(self) -> None:
        """比较测试来源的全部关键身份字段。"""

        current = os.fstat(self._descriptor)
        fields = (
            "st_dev",
            "st_ino",
            "st_mode",
            "st_nlink",
            "st_size",
            "st_mtime_ns",
            "st_ctime_ns",
        )
        if any(getattr(current, field) != getattr(self._identity, field) for field in fields):
            raise OSError("test_source_changed")

    def close(self) -> None:
        """关闭测试描述符。"""

        os.close(self._descriptor)


def _write_with_reader(
    store: PosixContentAddressedStore,
    source: Path,
    digest: str,
) -> ContentAddressedWriteResultV1:
    """在一个明确的描述符生命周期内调用存储适配器。"""

    reader = _StableFdReader(source)
    try:
        return store.write(
            reader=reader,
            expected_digest=digest,
            expected_size_bytes=source.stat().st_size,
        )
    finally:
        reader.close()


@_LINUX_ONLY
@pytest.mark.parametrize("operation", ("read", "write"))
def test_posix_content_store_closes_rejected_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str,
) -> None:
    """读写拒绝子目录权限时，已经取得的真实目录句柄仍须关闭。"""

    root = tmp_path / "cas"
    root.mkdir(mode=0o700)
    invalid_directory = root / "sha256"
    invalid_directory.mkdir()
    invalid_directory.chmod(0o755)
    source = tmp_path / "source"
    source.write_bytes(b"content")
    digest = "sha256:" + hashlib.sha256(b"content").hexdigest()
    store = PosixContentAddressedStore(root=root, path_policy=Sha256TwoLevelContentAddressedPathPolicyV1())
    real_open = content_store_module._open_existing_directory  # noqa: SLF001
    opened: list[int] = []

    def record_directory(parent_descriptor: int, name: str) -> content_store_module._DirectoryBindingV1:  # noqa: SLF001
        """记录实际取得的句柄，不替换目录身份验证。"""

        binding = real_open(parent_descriptor, name)
        if name == "sha256":
            opened.append(binding.descriptor)
        return binding

    monkeypatch.setattr(content_store_module, "_open_existing_directory", record_directory)
    with pytest.raises(ContentAddressedStoreError, match="^cas_relative_directory_permissions_invalid$"):
        if operation == "write":
            _write_with_reader(store, source, digest)
        else:
            with store.open(expected_digest=digest, expected_size_bytes=7):
                pass

    assert len(opened) == 1
    try:
        os.fstat(opened[0])
    except OSError as error:
        assert error.errno == errno.EBADF
    else:
        os.close(opened[0])
        pytest.fail("权限拒绝后目录句柄仍打开")


@_LINUX_ONLY
def test_posix_content_store_atomically_publishes_and_deduplicates_exact_bytes(
    tmp_path: Path,
) -> None:
    """验证 POSIX 内容存储原子发布，并按精确字节安全去重。"""
    root = tmp_path / "cas"
    root.mkdir(mode=0o700)
    source = tmp_path / "source.bin"
    payload = b"canonical-content\n" * 70_000
    source.write_bytes(payload)
    digest = "sha256:" + hashlib.sha256(payload).hexdigest()
    policy = Sha256TwoLevelContentAddressedPathPolicyV1()
    store = PosixContentAddressedStore(root=root, path_policy=policy)

    first = _write_with_reader(store, source, digest)
    second = _write_with_reader(store, source, digest)

    target = _frozen_target(root, digest)
    identity = target.stat(follow_symlinks=False)
    assert first == second
    assert first.content_ref == digest
    assert target.read_bytes() == payload
    assert identity.st_nlink == 1
    assert stat.S_IMODE(identity.st_mode) & 0o222 == 0
    assert not list(target.parent.glob(".pending-*"))


@pytest.mark.parametrize("before_link", (True, False))
@_LINUX_ONLY
def test_posix_content_store_sigkill_retains_only_registered_final_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, before_link: bool,
) -> None:
    """真实进程在发布前后被 SIGKILL；未发布字节消失，已发布名称仍可按原摘要接续。"""

    root = tmp_path / "cas"
    root.mkdir(mode=0o700)
    source = tmp_path / "source.bin"
    payload = b"crash-recovery-content\n" * 50_000
    source.write_bytes(payload)
    digest = "sha256:" + hashlib.sha256(payload).hexdigest()
    store = PosixContentAddressedStore(root=root, path_policy=Sha256TwoLevelContentAddressedPathPolicyV1())
    original_link = link_unnamed_inode_at_v1

    def publish_and_crash() -> None:
        """在真实匿名 inode 完成写入与独立回读后截断发布，不运行 Python finally。"""

        def kill_at_link(descriptor: int, parent_descriptor: int, name: str) -> None:
            assert os.fstat(descriptor).st_nlink == 0
            if not before_link:
                original_link(descriptor, parent_descriptor, name)
            os.kill(os.getpid(), signal.SIGKILL)

        monkeypatch.setattr(content_store_module, "link_unnamed_inode_at_v1", kill_at_link)
        _write_with_reader(store, source, digest)

    process = multiprocessing.get_context("fork").Process(target=publish_and_crash)
    process.start()
    try:
        process.join(timeout=10)
        assert process.exitcode == -signal.SIGKILL
    finally:
        if process.is_alive():
            process.kill()
            process.join(timeout=5)
        process.close()
    target = _frozen_target(root, digest)
    assert [path for path in root.rglob("*") if path.is_file()] == ([] if before_link else [target])
    if not before_link:
        assert target.read_bytes() == payload and target.stat().st_nlink == 1
        previous_inode = target.stat().st_ino
    _write_with_reader(store, source, digest)
    assert target.read_bytes() == payload and target.stat().st_nlink == 1
    if not before_link:
        assert target.stat().st_ino == previous_inode


@_LINUX_ONLY
def test_posix_content_store_publish_collision_verifies_and_keeps_other_inode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """并发写者抢占最终名称时独立核对其对象，只关闭本轮匿名 inode。"""

    root = tmp_path / "cas"
    root.mkdir(mode=0o700)
    source = tmp_path / "source.bin"
    payload = b"same-digest-shared-content"
    source.write_bytes(payload)
    digest = "sha256:" + hashlib.sha256(payload).hexdigest()
    target = _frozen_target(root, digest)
    store = PosixContentAddressedStore(root=root, path_policy=Sha256TwoLevelContentAddressedPathPolicyV1())

    def concurrent_publish(descriptor: int, parent_descriptor: int, name: str) -> None:
        assert os.fstat(descriptor).st_nlink == 0
        target.write_bytes(payload)
        target.chmod(0o400)
        assert target.stat().st_ino != os.fstat(descriptor).st_ino
        raise FileExistsError("concurrent publication")

    monkeypatch.setattr(content_store_module, "link_unnamed_inode_at_v1", concurrent_publish)
    _write_with_reader(store, source, digest)
    assert target.read_bytes() == payload and target.stat().st_nlink == 1
    assert [path for path in root.rglob("*") if path.is_file()] == [target]


@pytest.mark.parametrize("existing", (True, False))
@_LINUX_ONLY
def test_posix_content_store_parent_sync_failure_never_reports_durable_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, existing: bool,
) -> None:
    """新发布与去重都须同步摘要父目录；失败保留最终叶，不授权报告成功。"""

    root = tmp_path / "cas"
    root.mkdir(mode=0o700)
    source = tmp_path / "source.bin"
    payload = b"publication-needs-directory-durability"
    source.write_bytes(payload)
    digest = "sha256:" + hashlib.sha256(payload).hexdigest()
    target = _frozen_target(root, digest)
    store = PosixContentAddressedStore(root=root, path_policy=Sha256TwoLevelContentAddressedPathPolicyV1())
    _write_with_reader(store, source, digest)
    if not existing:
        target.unlink()
    parent_identity = target.parent.stat()
    original_sync = os.fsync

    def reject_final_parent_sync(descriptor: int) -> None:
        if os.path.samestat(os.fstat(descriptor), parent_identity):
            raise OSError(errno.EIO, "directory synchronization failed")
        original_sync(descriptor)

    monkeypatch.setattr(os, "fsync", reject_final_parent_sync)
    with pytest.raises(ContentAddressedStoreError):
        _write_with_reader(store, source, digest)
    assert target.read_bytes() == payload and target.stat().st_nlink == 1


@_LINUX_ONLY
def test_posix_content_store_unsupported_anonymous_files_never_create_named_temporary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """文件系统不支持 O_TMPFILE 时安全拒绝，不转入无法由发布登记管理的临时名字。"""

    root = tmp_path / "cas"
    root.mkdir(mode=0o700)
    source = tmp_path / "source.bin"
    source.write_bytes(b"requires-anonymous-publishing")
    digest = "sha256:" + hashlib.sha256(source.read_bytes()).hexdigest()
    store = PosixContentAddressedStore(root=root, path_policy=Sha256TwoLevelContentAddressedPathPolicyV1())

    def unsupported(_parent_descriptor: int) -> int:
        raise ContentAddressedStoreUnavailable("cas_unnamed_temporary_unavailable")

    monkeypatch.setattr(content_store_module, "_create_unnamed_temporary", unsupported)
    with pytest.raises(ContentAddressedStoreUnavailable, match="cas_unnamed_temporary_unavailable"):
        _write_with_reader(store, source, digest)
    assert not [path for path in root.rglob("*") if path.is_file()]


@_LINUX_ONLY
def test_posix_existing_object_does_not_repeat_capacity_reservation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证已存在的同字节对象不会重复占用容量预算。"""
    root = tmp_path / "cas"
    root.mkdir(mode=0o700)
    source = tmp_path / "source.bin"
    source.write_bytes(b"already-allocated-content")
    digest = "sha256:" + hashlib.sha256(source.read_bytes()).hexdigest()
    store = PosixContentAddressedStore(
        root=root,
        path_policy=Sha256TwoLevelContentAddressedPathPolicyV1(),
    )
    _write_with_reader(store, source, digest)

    def reject_capacity_probe(_descriptor: int) -> None:
        """既有对象路径若错误重复预留，立即暴露调用。"""

        raise AssertionError("existing object must not probe free capacity")

    monkeypatch.setattr(os, "fstatvfs", reject_capacity_probe)
    _write_with_reader(store, source, digest)


@_LINUX_ONLY
def test_posix_capacity_failure_accepts_concurrently_published_exact_object(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证容量检查失败时仍可接纳并发发布的同字节对象。"""
    root = tmp_path / "cas"
    root.mkdir(mode=0o700)
    source = tmp_path / "source.bin"
    payload = b"concurrent-content"
    source.write_bytes(payload)
    digest = "sha256:" + hashlib.sha256(payload).hexdigest()
    policy = Sha256TwoLevelContentAddressedPathPolicyV1()
    target = _frozen_target(root, digest)
    store = PosixContentAddressedStore(root=root, path_policy=policy)

    def publish_then_report_no_capacity(_descriptor: int) -> SimpleNamespace:
        """模拟预检窗口中另一个同摘要写者先完成原子发布。"""

        target.write_bytes(payload)
        target.chmod(0o400)
        return SimpleNamespace(f_frsize=4096, f_bavail=0)

    monkeypatch.setattr(
        os,
        "fstatvfs",
        publish_then_report_no_capacity,
    )

    result = _write_with_reader(store, source, digest)

    assert result.content_ref == digest
    assert target.read_bytes() == payload
    assert not list(target.parent.glob(".pending-*"))


@pytest.mark.parametrize("replacement_kind", ["symlink", "hardlink", "fifo"])
@_LINUX_ONLY
def test_posix_content_store_rejects_link_and_special_destination(
    tmp_path: Path,
    replacement_kind: str,
) -> None:
    """验证 POSIX 内容存储拒绝链接或特殊文件占据目标位置。"""
    root = tmp_path / "cas"
    root.mkdir(mode=0o700)
    source = tmp_path / "source.bin"
    payload = b"fixed-content"
    source.write_bytes(payload)
    digest = "sha256:" + hashlib.sha256(payload).hexdigest()
    policy = Sha256TwoLevelContentAddressedPathPolicyV1()
    store = PosixContentAddressedStore(root=root, path_policy=policy)
    _write_with_reader(store, source, digest)
    target = _frozen_target(root, digest)
    target.unlink()
    external = tmp_path / "external.bin"
    external.write_bytes(payload)
    external.chmod(0o400)
    if replacement_kind == "symlink":
        target.symlink_to(external)
    elif replacement_kind == "hardlink":
        os.link(external, target)
    else:
        os.mkfifo(target, mode=0o400)

    with pytest.raises(ContentAddressedStoreError):
        _write_with_reader(store, source, digest)


@_LINUX_ONLY
def test_posix_content_store_rejects_corrupted_existing_bytes(tmp_path: Path) -> None:
    """验证已有对象字节损坏时不会被摘要路径误认为命中。"""
    root = tmp_path / "cas"
    root.mkdir(mode=0o700)
    source = tmp_path / "source.bin"
    source.write_bytes(b"expected-bytes")
    digest = "sha256:" + hashlib.sha256(source.read_bytes()).hexdigest()
    policy = Sha256TwoLevelContentAddressedPathPolicyV1()
    store = PosixContentAddressedStore(root=root, path_policy=policy)
    _write_with_reader(store, source, digest)
    target = _frozen_target(root, digest)
    target.chmod(0o600)
    target.write_bytes(b"corrupt-bytes!")
    target.chmod(0o400)

    with pytest.raises(ContentAddressedStoreError, match="cas_existing_object_bytes_mismatch"):
        _write_with_reader(store, source, digest)


@_LINUX_ONLY
def test_posix_content_store_rejects_hardlinked_source(tmp_path: Path) -> None:
    """验证具有第二硬链接名字的源文件不能进入内容存储。"""
    root = tmp_path / "cas"
    root.mkdir(mode=0o700)
    source = tmp_path / "source.bin"
    source.write_bytes(b"source-with-second-name")
    os.link(source, tmp_path / "source-copy.bin")
    digest = "sha256:" + hashlib.sha256(source.read_bytes()).hexdigest()
    store = PosixContentAddressedStore(
        root=root,
        path_policy=Sha256TwoLevelContentAddressedPathPolicyV1(),
    )

    with pytest.raises(ContentAddressedStoreError, match="cas_source_identity_invalid"):
        _write_with_reader(store, source, digest)
