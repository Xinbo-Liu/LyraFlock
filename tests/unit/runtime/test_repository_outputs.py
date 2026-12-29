"""仓库生成输出无链接读取与原子写入边界测试。"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

import scripts.common.repository_outputs as repository_outputs
from scripts.common import stable_file_input
from scripts.common.file_identity import is_filesystem_link_or_reparse_point
from scripts.common.repository_outputs import (
    RepositoryOutputPathError,
    read_repository_text_file,
    validate_repository_output_path,
    write_repository_text_file,
    write_repository_text_files,
)
from scripts.common.stable_file_input import StableFileInputError


def test_post_rename_identity_allows_only_posix_ctime_change() -> None:
    """正式发布重命名只豁免 POSIX ctime，不放宽对象、大小或 mtime 身份。"""

    baseline_values = [0o100644, 11, 7, 1, 1000, 1000, 8, 1, 2, 3]
    baseline = os.stat_result(
        baseline_values,
        {"st_atime_ns": 1_000_000_000, "st_mtime_ns": 2_000_000_000, "st_ctime_ns": 3_000_000_000},
    )
    renamed_values = [*baseline_values]
    renamed_values[9] = 4
    assert repository_outputs._same_file_content_state_after_rename(
        baseline,
        os.stat_result(
            renamed_values,
            {"st_atime_ns": 1_000_000_000, "st_mtime_ns": 2_000_000_000, "st_ctime_ns": 4_000_000_000},
        ),
    )

    for changed_index in (1, 2, 6, 8):
        drifted_values = [*renamed_values]
        drifted_values[changed_index] += 1
        assert not repository_outputs._same_file_content_state_after_rename(
            baseline,
            os.stat_result(
                drifted_values,
                {
                    "st_atime_ns": 1_000_000_000,
                    "st_mtime_ns": 3_000_000_000 if changed_index == 8 else 2_000_000_000,
                    "st_ctime_ns": 4_000_000_000,
                },
            ),
        )


def test_repository_text_output_writes_reads_and_replaces_regular_file(
    tmp_path: Path,
) -> None:
    """普通输出可创建父目录、原子替换，并且不遗留临时文件。"""

    relative_path = Path("generated/result.txt")

    write_repository_text_file(tmp_path, relative_path, "first\n")
    write_repository_text_file(tmp_path, relative_path, "second\n")

    assert read_repository_text_file(tmp_path, relative_path) == "second\n"
    assert list((tmp_path / "generated").glob("*.tmp")) == []
    assert read_repository_text_file(tmp_path, Path("generated/missing.txt")) is None


@pytest.mark.parametrize(
    ("encoding", "content"),
    (("utf-8", "\ufeff中文\r\nsecond\rthird\n"), ("utf-16", "\ufeff中文\r\nsecond\rthird\n"), ("utf-8", "")),
)
def test_repository_text_reader_preserves_encoded_content(
    tmp_path: Path,
    encoding: str,
    content: str,
) -> None:
    """严格按指定编码解码，保留正文 BOM、CRLF、单独 CR 和空文件。"""

    (tmp_path / "result.txt").write_bytes(content.encode(encoding))

    assert read_repository_text_file(tmp_path, Path("result.txt"), encoding=encoding) == content


def test_repository_text_reader_preserves_unicode_error(tmp_path: Path) -> None:
    """非法文本字节保留解码异常，不误报为文件路径或身份错误。"""

    (tmp_path / "result.txt").write_bytes(b"\xff")

    with pytest.raises(UnicodeDecodeError):
        read_repository_text_file(tmp_path, Path("result.txt"))


def test_repository_text_reader_preserves_open_error(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """稳定读取器包装的底层打开错误仍按原异常交给调用方。"""

    (tmp_path / "result.txt").write_bytes(b"content\n")
    failure = PermissionError("file read denied")

    def deny_open(path: Path) -> int:
        """在文件打开边界注入权限错误。"""

        raise failure

    monkeypatch.setattr(stable_file_input, "open_stable_regular_file_descriptor", deny_open)
    with pytest.raises(PermissionError) as error:
        read_repository_text_file(tmp_path, Path("result.txt"))
    assert error.value is failure


@pytest.mark.skipif(os.name != "posix", reason="Windows 稳定读句柄禁止共享写入")
def test_repository_text_reader_rejects_same_inode_change_during_read(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """打开后原地等长改写文件时，不得把变化后的文本当作稳定读取结果。"""

    target = tmp_path / "result.txt"
    target.write_bytes(b"original\n")
    initial = target.stat()
    original_fstat = os.fstat
    changed = False

    def rewrite_after_open(descriptor: int) -> os.stat_result:
        """取得原打开状态后，在同一 inode 上写入等长的新内容。"""

        nonlocal changed
        status = original_fstat(descriptor)
        if not changed and os.path.samestat(status, initial):
            target.write_bytes(b"modified\n")
            os.utime(target, ns=(initial.st_atime_ns, initial.st_mtime_ns + 1_000_000_000))
            changed = True
        return status

    monkeypatch.setattr(os, "fstat", rewrite_after_open)

    with pytest.raises(RepositoryOutputPathError) as error:
        read_repository_text_file(tmp_path, Path("result.txt"))
    assert "result.txt" in str(error.value)
    assert isinstance(error.value.__cause__, StableFileInputError)
    assert changed
    assert os.path.samestat(initial, target.stat())


def test_repository_mutation_parent_blocks_or_detects_parent_rebinding(
    tmp_path: Path,
) -> None:
    """父目录重绑定在 Windows 必须被句柄阻止，在 POSIX 必须被 fd 锚检测。"""

    parent = tmp_path / "generated"
    moved_parent = tmp_path / "generated-moved"
    parent.mkdir()
    (parent / "candidate.tmp").write_text("candidate\n", encoding="utf-8")
    (parent / "result.txt").write_text("original\n", encoding="utf-8")
    original_replace = os.replace

    with repository_outputs._bind_repository_mutation_parent(
        tmp_path,
        Path("generated/result.txt"),
        expected_parent_identity=os.lstat(parent),
    ) as mutation_parent:
        if os.name == "nt":
            with pytest.raises(OSError):
                original_replace(parent, moved_parent)
        else:
            original_replace(parent, moved_parent)
            parent.mkdir()
            try:
                with pytest.raises(RepositoryOutputPathError, match="目录路径已被替换"):
                    mutation_parent.replace_entry("candidate.tmp", "result.txt")
                assert (moved_parent / "candidate.tmp").read_text(encoding="utf-8") == "candidate\n"
                assert not (parent / "result.txt").exists()
            finally:
                parent.rmdir()
                original_replace(moved_parent, parent)

        mutation_parent.replace_entry("candidate.tmp", "result.txt")

    assert (parent / "result.txt").read_text(encoding="utf-8") == "candidate\n"


def test_repository_mutation_parent_routes_all_mutations_through_its_anchor(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """创建、替换和删除必须共享同一个父目录锚，不得重新拼接未固定父链。"""

    parent = tmp_path / "generated"
    parent.mkdir()
    (parent / "candidate.tmp").write_bytes(b"candidate\n")
    open_calls: list[tuple[object, int | None]] = []
    replace_calls: list[tuple[object, object, int | None, int | None]] = []
    rename_calls: list[tuple[object, object, int | None, int | None]] = []
    unlink_calls: list[tuple[object, int | None]] = []
    original_open = os.open
    original_replace = os.replace
    original_rename = os.rename
    original_unlink = os.unlink

    with repository_outputs._bind_repository_mutation_parent(
        tmp_path,
        Path("generated/result.txt"),
        expected_parent_identity=os.lstat(parent),
    ) as mutation_parent:

        def record_open(
            path: str | bytes | os.PathLike[str] | os.PathLike[bytes],
            flags: int,
            mode: int = 0o777,
            *,
            dir_fd: int | None = None,
        ) -> int:
            """记录创建是否使用当前父目录 fd。"""

            open_calls.append((path, dir_fd))
            if dir_fd is None:
                return original_open(path, flags, mode)
            return original_open(path, flags, mode, dir_fd=dir_fd)

        def record_replace(
            source: str | bytes | os.PathLike[str] | os.PathLike[bytes],
            destination: str | bytes | os.PathLike[str] | os.PathLike[bytes],
            *,
            src_dir_fd: int | None = None,
            dst_dir_fd: int | None = None,
        ) -> None:
            """记录替换两端是否绑定同一父目录 fd。"""

            replace_calls.append((source, destination, src_dir_fd, dst_dir_fd))
            if src_dir_fd is None and dst_dir_fd is None:
                original_replace(source, destination)
            else:
                original_replace(
                    source,
                    destination,
                    src_dir_fd=src_dir_fd,
                    dst_dir_fd=dst_dir_fd,
                )

        def record_unlink(
            path: str | bytes | os.PathLike[str] | os.PathLike[bytes],
            *,
            dir_fd: int | None = None,
        ) -> None:
            """记录删除是否使用当前父目录 fd。"""

            unlink_calls.append((path, dir_fd))
            if dir_fd is None:
                original_unlink(path)
            else:
                original_unlink(path, dir_fd=dir_fd)

        def record_rename(
            source: str | bytes | os.PathLike[str] | os.PathLike[bytes],
            destination: str | bytes | os.PathLike[str] | os.PathLike[bytes],
            *,
            src_dir_fd: int | None = None,
            dst_dir_fd: int | None = None,
        ) -> None:
            """记录 POSIX 原子替换两端是否绑定同一父目录 fd。"""

            rename_calls.append((source, destination, src_dir_fd, dst_dir_fd))
            original_rename(
                source,
                destination,
                src_dir_fd=src_dir_fd,
                dst_dir_fd=dst_dir_fd,
            )

        monkeypatch.setattr(os, "open", record_open)
        monkeypatch.setattr(os, "replace", record_replace)
        monkeypatch.setattr(os, "rename", record_rename)
        monkeypatch.setattr(os, "unlink", record_unlink)
        descriptor = mutation_parent.open_entry(
            "created.tmp",
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
            0o644,
        )
        os.close(descriptor)
        mutation_parent.replace_entry("candidate.tmp", "result.txt")
        mutation_parent.unlink_entry("created.tmp")

        if mutation_parent.directory_fd is None:
            assert open_calls == [(parent / "created.tmp", None)]
            assert replace_calls == [(parent / "candidate.tmp", parent / "result.txt", None, None)]
            assert rename_calls == []
            assert unlink_calls == [(parent / "created.tmp", None)]
        else:
            assert open_calls == [("created.tmp", mutation_parent.directory_fd)]
            assert replace_calls == []
            assert rename_calls == [
                (
                    "candidate.tmp",
                    "result.txt",
                    mutation_parent.directory_fd,
                    mutation_parent.directory_fd,
                )
            ]
            assert unlink_calls == [("created.tmp", mutation_parent.directory_fd)]


def test_repository_mutation_parent_fails_closed_without_posix_dir_fd(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """缺少任一目录 fd 能力时不得退回按路径 mutation。"""

    monkeypatch.setattr(os, "supports_dir_fd", frozenset())
    with pytest.raises(RepositoryOutputPathError, match="目录描述符能力"):
        repository_outputs._require_posix_repository_mutation_support()


def test_repository_output_rejects_unsafe_or_resolved_escape(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """绝对路径、点段和解析越界均不能获得仓库输出身份。"""

    with pytest.raises(RepositoryOutputPathError, match="安全仓库相对路径"):
        validate_repository_output_path(tmp_path, Path("../escape.txt"))
    with pytest.raises(RepositoryOutputPathError, match="安全仓库相对路径"):
        validate_repository_output_path(tmp_path, tmp_path / "absolute.txt")

    target = tmp_path / "generated" / "result.txt"
    target.parent.mkdir()
    target.write_text("inside\n", encoding="utf-8")
    outside = tmp_path.parent / "outside.txt"
    original_resolve = Path.resolve

    def resolve_outside(path: Path, strict: bool = False) -> Path:
        """只把目标的解析结果模拟为仓库外路径。"""

        if path == target:
            return outside
        return original_resolve(path, strict=strict)

    monkeypatch.setattr(Path, "resolve", resolve_outside)
    with pytest.raises(RepositoryOutputPathError, match="逃逸仓库根"):
        validate_repository_output_path(
            tmp_path,
            Path("generated/result.txt"),
            require_existing=True,
        )


@pytest.mark.parametrize("link_target", ("parent", "target"))
def test_repository_output_rejects_parent_or_target_link(
    link_target: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """父目录或目标被替换为链接/reparse point 时，读写都失败关闭。"""

    parent = tmp_path / "generated"
    parent.mkdir()
    target = parent / "result.txt"
    target.write_text("original\n", encoding="utf-8")
    marked = parent if link_target == "parent" else target
    original_detector = is_filesystem_link_or_reparse_point

    def detect_marked_path(path: Path) -> bool:
        """只把指定候选模拟为链接，其余路径读取真实元数据。"""

        return path == marked or original_detector(path)

    monkeypatch.setattr(
        repository_outputs,
        "is_filesystem_link_or_reparse_point",
        detect_marked_path,
    )

    with pytest.raises(RepositoryOutputPathError, match="无链接|链接"):
        write_repository_text_file(
            tmp_path,
            Path("generated/result.txt"),
            "replacement\n",
        )
    with pytest.raises(RepositoryOutputPathError, match="无链接|链接"):
        read_repository_text_file(
            tmp_path,
            Path("generated/result.txt"),
        )
    assert target.read_text(encoding="utf-8") == "original\n"


def test_repository_output_rejects_hardlinked_target(tmp_path: Path) -> None:
    """既有目标出现第二硬链接时不得被生成器原地改写。"""

    target = tmp_path / "result.txt"
    alias = tmp_path / "alias.txt"
    target.write_text("original\n", encoding="utf-8")
    os.link(target, alias)

    with pytest.raises(RepositoryOutputPathError, match="单链接普通文件"):
        write_repository_text_file(tmp_path, Path("result.txt"), "replacement\n")
    assert alias.read_text(encoding="utf-8") == "original\n"


def test_repository_output_transaction_rolls_back_all_published_targets(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """后续目标在 effect 前失败时，既有和新增目标都必须恢复到事务前状态。"""

    first = tmp_path / "first.txt"
    second = tmp_path / "second.txt"
    first.write_text("first-old\n", encoding="utf-8")
    original_replace = repository_outputs._RepositoryMutationParent.replace_entry
    committed_targets = 0

    def fail_second_commit(
        mutation_parent: repository_outputs._RepositoryMutationParent,
        source_name: str,
        target_name: str,
    ) -> None:
        """只在第二个正式目标替换时注入持久化失败。"""

        nonlocal committed_targets
        if target_name in {"first.txt", "second.txt"}:
            committed_targets += 1
            if committed_targets == 2:
                raise OSError("synthetic second commit failure")
        original_replace(mutation_parent, source_name, target_name)

    monkeypatch.setattr(
        repository_outputs._RepositoryMutationParent,
        "replace_entry",
        fail_second_commit,
    )

    with pytest.raises(OSError, match="second commit"):
        write_repository_text_files(
            tmp_path,
            ((Path("first.txt"), "first-new\n"), (Path("second.txt"), "second-new\n")),
        )

    assert first.read_text(encoding="utf-8") == "first-old\n"
    assert not second.exists()
    assert list(tmp_path.glob("*.generated-*.tmp")) == []
    assert list(tmp_path.glob("*.generated-*.rollback")) == []


def test_repository_output_transaction_rolls_back_when_postwrite_input_guard_fails(
    tmp_path: Path,
) -> None:
    """外部真源写后复核失败时，多文件输出必须全部恢复到事务前字节。"""

    first = tmp_path / "first.txt"
    second = tmp_path / "second.txt"
    first.write_text("first-old\n", encoding="utf-8")
    second.write_text("second-old\n", encoding="utf-8")
    guard_calls = 0

    def reject_postwrite_input() -> None:
        """允许物化前和提交前复核，只在全部输出写后拒绝输入。"""

        nonlocal guard_calls
        guard_calls += 1
        if guard_calls == 3:
            raise ValueError("synthetic source drift")

    with pytest.raises(ValueError, match="source drift"):
        write_repository_text_files(
            tmp_path,
            ((Path("first.txt"), "first-new\n"), (Path("second.txt"), "second-new\n")),
            input_guard=reject_postwrite_input,
        )

    assert guard_calls == 3
    assert first.read_text(encoding="utf-8") == "first-old\n"
    assert second.read_text(encoding="utf-8") == "second-old\n"
    assert list(tmp_path.glob("*.generated-*.tmp")) == []
    assert list(tmp_path.glob("*.generated-*.rollback")) == []


@pytest.mark.parametrize("original", (None, "original\n"))
def test_repository_output_transaction_reconciles_replace_before_interrupt(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    original: str | None,
) -> None:
    """replace 已落地后到记账前的控制流中断仍须恢复原存在状态。"""

    target = tmp_path / "result.txt"
    if original is not None:
        target.write_text(original, encoding="utf-8")
    original_replace = repository_outputs._RepositoryMutationParent.replace_entry
    interruption = KeyboardInterrupt("synthetic post-replace interrupt")
    interrupted = False

    def replace_then_interrupt(
        mutation_parent: repository_outputs._RepositoryMutationParent,
        source_name: str,
        destination_name: str,
    ) -> None:
        """真实替换正式目标一次，再在返回调用方前注入控制流中断。"""

        nonlocal interrupted
        original_replace(mutation_parent, source_name, destination_name)
        destination = mutation_parent.parent_path / destination_name
        if not interrupted and destination == target and source_name.endswith(".tmp"):
            interrupted = True
            raise interruption

    monkeypatch.setattr(
        repository_outputs._RepositoryMutationParent,
        "replace_entry",
        replace_then_interrupt,
    )

    with pytest.raises(KeyboardInterrupt) as captured:
        write_repository_text_files(tmp_path, ((Path("result.txt"), "replacement\n"),))

    assert captured.value is interruption
    assert interrupted is True
    if original is None:
        assert not target.exists()
    else:
        assert target.read_text(encoding="utf-8") == original
    assert list(tmp_path.glob("*.generated-*.tmp")) == []
    assert list(tmp_path.glob("*.generated-*.rollback")) == []


def test_repository_output_transaction_reconciles_unlink_before_interrupt(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """unlink 已落地后到记账前的控制流中断仍须恢复被删目标。"""

    target = tmp_path / "stale.txt"
    target.write_text("stale-original\n", encoding="utf-8")
    original_unlink = repository_outputs._RepositoryMutationParent.unlink_entry
    interruption = KeyboardInterrupt("synthetic post-unlink interrupt")
    interrupted = False

    def unlink_then_interrupt(
        mutation_parent: repository_outputs._RepositoryMutationParent,
        name: str,
    ) -> None:
        """真实删除正式目标一次，再在返回调用方前注入控制流中断。"""

        nonlocal interrupted
        original_unlink(mutation_parent, name)
        path = mutation_parent.parent_path / name
        if not interrupted and path == target:
            interrupted = True
            raise interruption

    monkeypatch.setattr(
        repository_outputs._RepositoryMutationParent,
        "unlink_entry",
        unlink_then_interrupt,
    )

    with pytest.raises(KeyboardInterrupt) as captured:
        write_repository_text_files(tmp_path, (), remove_paths=(Path("stale.txt"),))

    assert captured.value is interruption
    assert interrupted is True
    assert target.read_text(encoding="utf-8") == "stale-original\n"
    assert list(tmp_path.glob("*.generated-*.tmp")) == []
    assert list(tmp_path.glob("*.generated-*.rollback")) == []


def test_repository_output_transaction_preserves_rollback_when_effect_is_ambiguous(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """正式目标不再匹配原件或候选时不得猜测回滚并销毁恢复副本。"""

    target = tmp_path / "result.txt"
    competitor = tmp_path / "competitor.txt"
    target.write_text("original\n", encoding="utf-8")
    competitor.write_text("competing\n", encoding="utf-8")
    original_replace = repository_outputs._RepositoryMutationParent.replace_entry
    injected = False

    def publish_then_replace_with_competitor(
        mutation_parent: repository_outputs._RepositoryMutationParent,
        source_name: str,
        destination_name: str,
    ) -> None:
        """发布候选后用第三方身份占据目标，形成不可安全猜测的提交状态。"""

        nonlocal injected
        original_replace(mutation_parent, source_name, destination_name)
        destination = mutation_parent.parent_path / destination_name
        if not injected and destination == target and source_name.endswith(".tmp"):
            injected = True
            os.replace(competitor, target)
            raise OSError("synthetic ambiguous commit")

    monkeypatch.setattr(
        repository_outputs._RepositoryMutationParent,
        "replace_entry",
        publish_then_replace_with_competitor,
    )

    with pytest.raises(OSError, match="ambiguous commit"):
        write_repository_text_files(tmp_path, ((Path("result.txt"), "replacement\n"),))

    rollback_materials = list(tmp_path.glob("*.generated-*.rollback"))
    assert target.read_text(encoding="utf-8") == "competing\n"
    assert len(rollback_materials) == 1
    assert rollback_materials[0].read_text(encoding="utf-8") == "original\n"


def test_repository_output_transaction_publishes_writes_and_removals(
    tmp_path: Path,
) -> None:
    """同一事务成功后应同时发布既有/新增文本，并移除登记的过时输出。"""

    existing = tmp_path / "existing.txt"
    stale = tmp_path / "stale.txt"
    existing.write_text("existing-old\n", encoding="utf-8")
    stale.write_text("stale-old\n", encoding="utf-8")

    write_repository_text_files(
        tmp_path,
        (
            (Path("existing.txt"), "existing-new\n"),
            (Path("created.txt"), "created-new\n"),
        ),
        remove_paths=(Path("stale.txt"),),
    )

    assert existing.read_text(encoding="utf-8") == "existing-new\n"
    assert (tmp_path / "created.txt").read_text(encoding="utf-8") == "created-new\n"
    assert not stale.exists()
    assert list(tmp_path.glob("*.generated-*.tmp")) == []
    assert list(tmp_path.glob("*.generated-*.rollback")) == []


def test_repository_output_transaction_cas_publishes_matching_targets(
    tmp_path: Path,
) -> None:
    """完整 CAS 映射匹配时可共同替换、创建和删除事务目标。"""

    existing_path = Path("existing.txt")
    created_path = Path("created.txt")
    stale_path = Path("stale.txt")
    (tmp_path / existing_path).write_bytes(b"existing-old\n")
    (tmp_path / stale_path).write_bytes(b"stale-old\n")

    write_repository_text_files(
        tmp_path,
        (
            (existing_path, "existing-new\n"),
            (created_path, "created-new\n"),
        ),
        remove_paths=(stale_path,),
        expected_current_bytes={
            existing_path: b"existing-old\n",
            created_path: None,
            stale_path: b"stale-old\n",
        },
    )

    assert (tmp_path / existing_path).read_bytes() == b"existing-new\n"
    assert (tmp_path / created_path).read_bytes() == b"created-new\n"
    assert not (tmp_path / stale_path).exists()
    assert list(tmp_path.glob("*.generated-*.tmp")) == []
    assert list(tmp_path.glob("*.generated-*.rollback")) == []


def test_repository_output_transaction_cas_rejects_unclosed_target_map(
    tmp_path: Path,
) -> None:
    """CAS 映射不得遗漏事务目标、登记额外目标或接受可变字节对象。"""

    target_path = Path("result.txt")
    target = tmp_path / target_path
    target.write_bytes(b"original\n")

    with pytest.raises(ValueError, match="键集合必须与事务目标完全一致"):
        write_repository_text_files(
            tmp_path,
            ((target_path, "replacement\n"),),
            expected_current_bytes={},
        )
    with pytest.raises(ValueError, match="键集合必须与事务目标完全一致"):
        write_repository_text_files(
            tmp_path,
            ((target_path, "replacement\n"),),
            expected_current_bytes={target_path: b"original\n", Path("extra.txt"): None},
        )
    with pytest.raises(ValueError, match="必须是 bytes 或 None"):
        write_repository_text_files(
            tmp_path,
            ((target_path, "replacement\n"),),
            # 负向类型测试：bytearray 故意违反只接受不可变 bytes 的 CAS 输入合同。
            expected_current_bytes={target_path: bytearray(b"original\n")},  # type: ignore[dict-item]
        )

    assert target.read_bytes() == b"original\n"
    assert list(tmp_path.glob("*.generated-*")) == []


def test_repository_output_transaction_cas_rejects_preparation_race(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """目标在身份冻结后、事务材料预物化期间原地变化时不得发布过期结果。"""

    relative_path = Path("result.txt")
    target = tmp_path / relative_path
    target.write_bytes(b"original\n")
    initial_identity = target.stat()
    original_write_temporary = repository_outputs._write_owned_temporary
    injected = False

    def mutate_before_temporary_write(
        root: Path,
        path: Path,
        payload: bytes,
        *,
        expected_parent_identity: os.stat_result,
    ) -> os.stat_result:
        """在候选临时文件物化前注入同目录项、同长度的原地内容变化。"""

        nonlocal injected
        if not injected:
            target.write_bytes(b"modified\n")
            changed = target.stat()
            assert (changed.st_dev, changed.st_ino) == (
                initial_identity.st_dev,
                initial_identity.st_ino,
            )
            injected = True
        return original_write_temporary(
            root,
            path,
            payload,
            expected_parent_identity=expected_parent_identity,
        )

    monkeypatch.setattr(
        repository_outputs,
        "_write_owned_temporary",
        mutate_before_temporary_write,
    )

    with pytest.raises(RepositoryOutputPathError, match="当前字节与 CAS 预期不一致|身份或内容状态变化"):
        write_repository_text_files(
            tmp_path,
            ((relative_path, "replacement\n"),),
            expected_current_bytes={relative_path: b"original\n"},
        )

    assert injected is True
    assert target.read_bytes() == b"modified\n"
    assert list(tmp_path.glob("*.generated-*.tmp")) == []
    assert list(tmp_path.glob("*.generated-*.rollback")) == []


def test_repository_output_transaction_cas_rejects_last_observed_content_state_drift(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """最后稳定字节比较返回后发生同 inode 改写时，mutation stamp 必须在替换前阻断。"""

    relative_path = Path("result.txt")
    target = tmp_path / relative_path
    target.write_bytes(b"original\n")
    original_identity = target.stat()
    require_current = repository_outputs._require_repository_current_bytes
    injected = False

    def compare_then_mutate(
        current: Path,
        path: Path,
        expected: bytes,
        *,
        expected_identity: os.stat_result | None = None,
    ) -> os.stat_result:
        """只在正式目标完成最后字节比较后注入同 inode、同长度写入。"""

        nonlocal injected
        observed = require_current(
            current,
            path,
            expected,
            expected_identity=expected_identity,
        )
        if path == relative_path and not injected:
            target.write_bytes(b"modified\n")
            os.utime(
                target,
                ns=(target.stat().st_atime_ns, original_identity.st_mtime_ns + 10_000_000),
            )
            assert (target.stat().st_dev, target.stat().st_ino) == (
                original_identity.st_dev,
                original_identity.st_ino,
            )
            injected = True
        return observed

    monkeypatch.setattr(
        repository_outputs,
        "_require_repository_current_bytes",
        compare_then_mutate,
    )

    with pytest.raises(RepositoryOutputPathError, match="身份或内容状态变化"):
        write_repository_text_files(
            tmp_path,
            ((relative_path, "replacement\n"),),
            expected_current_bytes={relative_path: b"original\n"},
        )

    assert injected is True
    assert target.read_bytes() == b"modified\n"
    assert list(tmp_path.glob("*.generated-*")) == []


def test_repository_output_transaction_cas_rejects_later_commit_race_and_rolls_back(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """较晚目标提交前发生同 inode 改写时，已发布目标必须回滚且竞态字节不得被覆盖。"""

    first_path = Path("first.txt")
    second_path = Path("second.txt")
    first = tmp_path / first_path
    second = tmp_path / second_path
    first.write_bytes(b"first-old\n")
    second.write_bytes(b"second-old\n")
    second_initial_identity = second.stat()
    original_commit = repository_outputs._commit_prepared_repository_output
    injected = False

    def mutate_before_second_commit(
        root: Path,
        item: repository_outputs._PreparedRepositoryOutput,
    ) -> None:
        """只在第二个目标进入正式提交边界前注入原地竞争写入。"""

        nonlocal injected
        if item.relative_path == second_path and not injected:
            second.write_bytes(b"second-raced\n")
            changed = second.stat()
            assert (changed.st_dev, changed.st_ino) == (
                second_initial_identity.st_dev,
                second_initial_identity.st_ino,
            )
            injected = True
        original_commit(root, item)

    monkeypatch.setattr(
        repository_outputs,
        "_commit_prepared_repository_output",
        mutate_before_second_commit,
    )

    with pytest.raises(RepositoryOutputPathError, match="当前字节与 CAS 预期不一致|身份或内容状态变化"):
        write_repository_text_files(
            tmp_path,
            ((first_path, "first-new\n"), (second_path, "second-new\n")),
            expected_current_bytes={
                first_path: b"first-old\n",
                second_path: b"second-old\n",
            },
        )

    assert injected is True
    assert first.read_bytes() == b"first-old\n"
    assert second.read_bytes() == b"second-raced\n"
    assert list(tmp_path.glob("*.generated-*.tmp")) == []
    assert list(tmp_path.glob("*.generated-*.rollback")) == []


def test_repository_output_transaction_default_mode_rejects_later_content_race(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """未显式传 CAS 字节时也必须以准备阶段摘要拒绝后项并发改写。"""

    first_path = Path("first.txt")
    second_path = Path("second.txt")
    first = tmp_path / first_path
    second = tmp_path / second_path
    first.write_bytes(b"first-old\n")
    second.write_bytes(b"second-old\n")
    second_initial_identity = second.stat()
    original_commit = repository_outputs._commit_prepared_repository_output
    injected = False

    def mutate_before_second_commit(
        root: Path,
        item: repository_outputs._PreparedRepositoryOutput,
    ) -> None:
        """只在第二项提交前写入同长度内容并恢复可设置的修改时间。"""

        nonlocal injected
        if item.relative_path == second_path and not injected:
            second.write_bytes(b"second-bad\n")
            os.utime(
                second,
                ns=(second.stat().st_atime_ns, second_initial_identity.st_mtime_ns),
            )
            injected = True
        original_commit(root, item)

    monkeypatch.setattr(
        repository_outputs,
        "_commit_prepared_repository_output",
        mutate_before_second_commit,
    )

    with pytest.raises(RepositoryOutputPathError, match="准备快照不一致|身份或内容状态变化"):
        write_repository_text_files(
            tmp_path,
            ((first_path, "first-new\n"), (second_path, "second-new\n")),
        )

    assert injected is True
    assert first.read_bytes() == b"first-old\n"
    assert second.read_bytes() == b"second-bad\n"
    assert list(tmp_path.glob("*.generated-*.tmp")) == []
    assert list(tmp_path.glob("*.generated-*.rollback")) == []


def test_repository_output_transaction_does_not_rollback_over_same_inode_external_edit(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """首项发布后被原地改写时，后项失败必须保留恢复材料且绝不覆盖外部字节。"""

    first_path = Path("first.txt")
    second_path = Path("second.txt")
    first = tmp_path / first_path
    second = tmp_path / second_path
    first.write_bytes(b"first-old\n")
    second.write_bytes(b"second-old\n")
    commit = repository_outputs._commit_prepared_repository_output

    def publish_first_then_fail_second(
        root: Path,
        item: repository_outputs._PreparedRepositoryOutput,
    ) -> None:
        """首项正常发布后原地写入外部字节，并在第二项 mutation 前失败。"""

        if item.relative_path == second_path:
            raise OSError("synthetic later commit failure")
        commit(root, item)
        published_identity = first.stat()
        first.write_bytes(b"external!\n")
        os.utime(
            first,
            ns=(first.stat().st_atime_ns, published_identity.st_mtime_ns + 10_000_000),
        )
        assert (first.stat().st_dev, first.stat().st_ino) == (
            published_identity.st_dev,
            published_identity.st_ino,
        )

    monkeypatch.setattr(
        repository_outputs,
        "_commit_prepared_repository_output",
        publish_first_then_fail_second,
    )

    with pytest.raises(BaseExceptionGroup, match="提交与回滚均失败") as captured:
        write_repository_text_files(
            tmp_path,
            ((first_path, "first-new\n"), (second_path, "second-new\n")),
            expected_current_bytes={
                first_path: b"first-old\n",
                second_path: b"second-old\n",
            },
        )

    assert any(
        isinstance(error, RepositoryOutputPathError)
        for error in captured.value.exceptions
    )
    assert first.read_bytes() == b"external!\n"
    assert second.read_bytes() == b"second-old\n"
    assert list(tmp_path.glob(".first.txt.generated-*.rollback"))


def test_repository_output_transaction_restores_writes_and_prior_removals(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """后续 stale 在 effect 前删除失败时，已写目标和先前删除项必须共同恢复。"""

    existing = tmp_path / "existing.txt"
    first_stale = tmp_path / "stale-a.txt"
    second_stale = tmp_path / "stale-b.txt"
    existing.write_text("existing-old\n", encoding="utf-8")
    first_stale.write_text("stale-a-old\n", encoding="utf-8")
    second_stale.write_text("stale-b-old\n", encoding="utf-8")
    before = {
        path.relative_to(tmp_path): path.read_bytes()
        for path in tmp_path.rglob("*")
        if path.is_file()
    }
    original_unlink = repository_outputs._RepositoryMutationParent.unlink_entry
    removal_attempts: list[Path] = []

    def fail_second_stale_removal(
        mutation_parent: repository_outputs._RepositoryMutationParent,
        name: str,
    ) -> None:
        """允许首个 stale 删除落地，并只阻断后续 stale 目标。"""

        path = mutation_parent.parent_path / name
        if path in {first_stale, second_stale}:
            removal_attempts.append(path)
        if path == second_stale:
            raise OSError("synthetic stale removal failure")
        original_unlink(mutation_parent, name)

    monkeypatch.setattr(
        repository_outputs._RepositoryMutationParent,
        "unlink_entry",
        fail_second_stale_removal,
    )

    with pytest.raises(OSError, match="stale removal"):
        write_repository_text_files(
            tmp_path,
            (
                (Path("existing.txt"), "existing-new\n"),
                (Path("created.txt"), "created-new\n"),
            ),
            remove_paths=(Path("stale-a.txt"), Path("stale-b.txt")),
        )

    after = {
        path.relative_to(tmp_path): path.read_bytes()
        for path in tmp_path.rglob("*")
        if path.is_file()
    }
    assert removal_attempts == [first_stale, second_stale]
    assert after == before
    assert list(tmp_path.rglob("*.generated-*.tmp")) == []
    assert list(tmp_path.rglob("*.generated-*.rollback")) == []


def test_repository_output_transaction_rejects_duplicate_paths(tmp_path: Path) -> None:
    """同一目标不得在写入项之间或写入与删除项之间获得重复提交语义。"""

    with pytest.raises(ValueError, match="重复路径"):
        write_repository_text_files(
            tmp_path,
            ((Path("result.txt"), "first\n"), (Path("result.txt"), "second\n")),
        )
    with pytest.raises(ValueError, match="重复路径"):
        write_repository_text_files(
            tmp_path,
            ((Path("result.txt"), "replacement\n"),),
            remove_paths=(Path("result.txt"),),
        )
    assert not (tmp_path / "result.txt").exists()


def test_repository_output_transaction_cleans_interrupted_new_payload(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """新字节写入中断时必须关闭并清理本事务临时文件。"""

    def fail_write(_descriptor: int, _payload: bytes) -> int:
        """模拟临时文件第一次写入即失败。"""

        raise OSError("synthetic payload write failure")

    monkeypatch.setattr(os, "write", fail_write)

    with pytest.raises(OSError, match="payload write"):
        write_repository_text_files(tmp_path, ((Path("result.txt"), "replacement\n"),))

    assert not (tmp_path / "result.txt").exists()
    assert list(tmp_path.glob("*.generated-*.tmp")) == []
    assert list(tmp_path.glob("*.generated-*.rollback")) == []


def test_repository_output_transaction_cleans_failed_rollback_snapshot(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """复制原目标失败时必须保留原文件并清理新字节和回滚副本。"""

    target = tmp_path / "result.txt"
    target.write_text("original\n", encoding="utf-8")
    original_write = os.write
    write_count = 0

    def fail_original_copy(descriptor: int, payload: bytes) -> int:
        """仅在原目标进入回滚副本时注入写入失败。"""

        nonlocal write_count
        write_count += 1
        if write_count == 2:
            raise OSError("synthetic rollback copy failure")
        return original_write(descriptor, payload)

    monkeypatch.setattr(os, "write", fail_original_copy)

    with pytest.raises(StableFileInputError, match="受控消费"):
        write_repository_text_files(tmp_path, ((Path("result.txt"), "replacement\n"),))

    assert target.read_text(encoding="utf-8") == "original\n"
    assert list(tmp_path.glob("*.generated-*.tmp")) == []
    assert list(tmp_path.glob("*.generated-*.rollback")) == []
