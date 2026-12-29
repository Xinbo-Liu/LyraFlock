"""应用存储代次状态文件的摘要、CAS、互斥与原子失败测试。"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Never
from unittest.mock import Mock

import pytest

from scripts.common.stable_file_input import StableFileInputError
from scripts.operations.storage_generation import persistence
from scripts.operations.storage_generation.models import StorageGenerationState, StoragePhase
from scripts.operations.storage_generation.persistence import (
    StorageStateConflict,
    StorageStateError,
    StorageStateRepository,
)


def _initialized_control_root(path: Path) -> Path:
    """建立由运行卷布局预建目录所对应的测试控制根。

    参数:
        path（Path）表示 pytest 临时目录内尚不存在的控制根。

    返回:
        Path: 已建立且权限收紧为 ``0700`` 的绝对控制根。

    副作用:
        仅创建当前用例独占目录；被测状态仓库本身仍保持只读构造语义。
    """

    path.mkdir(parents=True, exist_ok=False)
    os.chmod(path, 0o700)
    return path


def _next_empty_state(revision: int) -> StorageGenerationState:
    """构造指定 revision 的合法空状态。

    参数:
        revision（int）表示测试 CAS 目标版本。

    返回:
        StorageGenerationState: 不携带任何绑定的空阶段状态。
    """

    return StorageGenerationState(revision=revision, phase=StoragePhase.EMPTY)


def _publish_revision_one(repository: StorageStateRepository) -> StorageGenerationState:
    """通过真实 CAS 发布 revision 1 状态。

    参数:
        repository（StorageStateRepository）表示测试控制目录仓库。

    返回:
        StorageGenerationState: 已写入并回读验证的 revision 1 状态。
    """

    return repository.compare_and_swap(expected_revision=0, next_state=_next_empty_state(1))


def _raise_replace(source: str | Path, destination: str | Path) -> Never:
    """模拟正式状态文件原子替换失败。

    参数:
        source（str | Path）表示已同步的临时状态文件。
        destination（str | Path）表示固定正式状态路径。

    异常:
        OSError: 固定抛出以验证临时文件和互斥锁清理。
    """

    _ = (source, destination)
    raise OSError("synthetic atomic replace failure")


def test_repository_rejects_relative_or_redirected_control_root(tmp_path: Path) -> None:
    """状态控制根必须是无重定向的绝对私有目录。

    参数:
        tmp_path（Path）表示 pytest 独占临时目录。
    """

    with pytest.raises(StorageStateError, match="控制目录不安全"):
        StorageStateRepository(Path("relative-control"))

    if not hasattr(os, "symlink"):
        return
    real_root = (tmp_path / "real-control").resolve()
    real_root.mkdir()
    redirected = (tmp_path / "redirected-control").resolve()
    try:
        redirected.symlink_to(real_root, target_is_directory=True)
    except OSError:
        return
    with pytest.raises(StorageStateError, match="控制目录不安全"):
        StorageStateRepository(redirected)


def test_cas_rejects_invalid_next_revision_stale_state_and_existing_writer(tmp_path: Path) -> None:
    """CAS 必须拒绝不连续版本、过期读取和已有互斥锁。

    参数:
        tmp_path（Path）表示 pytest 独占控制目录。
    """

    repository = StorageStateRepository(_initialized_control_root((tmp_path / "control").resolve()))
    with pytest.raises(StorageStateConflict, match="恰好递增一"):
        repository.compare_and_swap(expected_revision=True, next_state=_next_empty_state(2))
    with pytest.raises(StorageStateConflict, match="恰好递增一"):
        repository.compare_and_swap(expected_revision=-1, next_state=_next_empty_state(0))
    with pytest.raises(StorageStateConflict, match="恰好递增一"):
        repository.compare_and_swap(expected_revision=0, next_state=_next_empty_state(2))

    published = _publish_revision_one(repository)
    assert published.revision == 1
    with pytest.raises(StorageStateConflict, match="revision 已漂移"):
        repository.compare_and_swap(expected_revision=0, next_state=_next_empty_state(1))

    lock = repository.state_path.with_name(f".{repository.state_path.stem}.lock")
    lock.write_bytes(b"existing writer")
    os.chmod(lock, 0o600)
    with pytest.raises(StorageStateConflict, match="已有写者或遗留锁"):
        repository.compare_and_swap(expected_revision=1, next_state=_next_empty_state(2))


@pytest.mark.parametrize("corruption", [
    "malformed", "noncanonical", "digest", "oversized", "directory", "open-denied", "missing-current",
    pytest.param("fifo", marks=(
        pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="平台不提供 FIFO"),
        pytest.mark.timeout(5),
    )),
])
def test_state_reader_rejects_format_canonical_digest_and_file_identity_corruption(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    corruption: str,
) -> None:
    """状态格式、规范编码、摘要、大小或普通文件身份损坏时必须失败关闭。

    参数:
        tmp_path（Path）表示 pytest 独占控制目录。
        monkeypatch（pytest.MonkeyPatch）表示稳定句柄打开故障注入器。
        corruption（str）表示本次注入的一类状态文件损坏。
    """

    repository = StorageStateRepository(
        _initialized_control_root((tmp_path / corruption / "control").resolve())
    )
    _publish_revision_one(repository)
    state_path = repository.state_path
    if corruption == "malformed":
        state_path.write_bytes(b"{not-json")
    elif corruption == "noncanonical":
        document = json.loads(state_path.read_text(encoding="utf-8"))
        state_path.write_text(json.dumps(document, indent=2, ensure_ascii=False), encoding="utf-8")
    elif corruption == "digest":
        document = json.loads(state_path.read_text(encoding="utf-8"))
        assert isinstance(document, dict)
        document["payload_sha256"] = "0" * 64
        state_path.write_text(
            json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=False),
            encoding="utf-8",
        )
    elif corruption == "oversized":
        state_path.write_bytes(b"x" * (1024 * 1024 + 1))
    elif corruption == "open-denied":
        monkeypatch.setattr(persistence, "open_stable_regular_file_descriptor", Mock(side_effect=StableFileInputError))
    elif corruption == "missing-current":
        state_path.rename(repository.control_root / "previous-state.json")
    elif corruption == "fifo":
        state_path.unlink()
        os.mkfifo(state_path, 0o600)
    else:
        state_path.unlink()
        state_path.mkdir()
    if state_path.is_file():
        os.chmod(state_path, 0o600)

    with pytest.raises(StorageStateError):
        repository.read()


def test_state_reader_rejects_hard_linked_state_file(tmp_path: Path) -> None:
    """状态主文件出现第二个硬链接时必须拒绝读取，避免名称与 inode 解绑定。

    参数:
        tmp_path（Path）表示 pytest 独占控制目录。
    """

    repository = StorageStateRepository(_initialized_control_root((tmp_path / "control").resolve()))
    _publish_revision_one(repository)
    second_name = repository.control_root / "state-hardlink-copy.json"
    os.link(repository.state_path, second_name)

    with pytest.raises(StorageStateError, match="文件身份非法"):
        repository.read()


@pytest.mark.parametrize("mutation", (None, "same-size", "same-tick", "restored-mtime", "permissions"))
def test_state_reader_retries_short_os_reads(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mutation: str | None,
) -> None:
    """合法短读继续到完整长度；完整字节已读后仍须拒绝原位内容或权限漂移。

    参数:
        tmp_path（Path）表示 pytest 独占控制目录。
        monkeypatch（pytest.MonkeyPatch）表示把每次底层读取限制为最多五字节。
        mutation（str | None）表示读取最后一段字节后发生的真实文件变化；为空时保持稳定。
    """

    if mutation is not None and os.name != "posix":
        pytest.skip("POSIX 原位写入反例；Windows 读取句柄排斥同时写入")
    repository = StorageStateRepository(
        _initialized_control_root((tmp_path / "short-read" / "control").resolve())
    )
    published = _publish_revision_one(repository)
    before = repository.state_path.stat()
    real_read = os.read
    read_calls = 0
    total_read = 0

    def short_read(descriptor: int, count: int) -> bytes:
        """保留真实短读，在最后一段返回前修改同一 inode。"""

        nonlocal read_calls, total_read
        read_calls += 1
        chunk = real_read(descriptor, min(count, 5))
        total_read += len(chunk)
        if total_read == before.st_size and mutation is not None:
            if mutation == "permissions":
                repository.state_path.chmod(0o640)
            else:
                repository.state_path.write_bytes(b"X" * before.st_size)
                if mutation == "restored-mtime":
                    os.utime(repository.state_path, ns=(before.st_atime_ns, before.st_mtime_ns))
        return chunk

    if mutation == "same-tick":
        # 模拟文件系统在两次 stat 之间仍返回同一刻度，正文已在真实文件中改写。
        monkeypatch.setattr(persistence, "same_file_snapshot_v1", lambda _left, _right: True)
    monkeypatch.setattr(os, "read", short_read)

    if mutation is None:
        assert repository.read() == published
    else:
        with pytest.raises(StorageStateError, match="文件身份非法"):
            repository.read()
    assert read_calls > 1


def test_write_readback_mismatch_and_atomic_replace_failure_never_report_success(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """写后回读不一致或原子替换失败时不得返回成功，且不遗留锁或 partial。

    参数:
        tmp_path（Path）表示 pytest 独占控制目录。
        monkeypatch（pytest.MonkeyPatch）表示回读和文件替换故障注入器。
    """

    mismatch_repository = StorageStateRepository(
        _initialized_control_root((tmp_path / "mismatch").resolve())
    )
    initial = StorageGenerationState.initial()
    monkeypatch.setattr(mismatch_repository, "read", iter((initial, initial)).__next__)
    with pytest.raises(StorageStateError, match="写后回读不一致"):
        mismatch_repository.compare_and_swap(expected_revision=0, next_state=_next_empty_state(1))
    assert not mismatch_repository.state_path.with_name(
        f".{mismatch_repository.state_path.stem}.lock"
    ).exists()

    monkeypatch.undo()
    replace_repository = StorageStateRepository(
        _initialized_control_root((tmp_path / "replace").resolve())
    )
    monkeypatch.setattr(os, "replace", _raise_replace)
    with pytest.raises(StorageStateError, match="原子写入失败"):
        replace_repository.compare_and_swap(expected_revision=0, next_state=_next_empty_state(1))
    assert replace_repository.state_path.exists() is False
    assert not replace_repository.state_path.with_name(
        f".{replace_repository.state_path.stem}.lock"
    ).exists()
    assert tuple(replace_repository.control_root.glob("*.partial")) == ()


def test_failed_state_writes_preserve_existing_material_and_report_the_failed_operation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """目录清单不可读时保留读取错误，临时名已占用时保留原文件与已发布状态。"""
    repository = StorageStateRepository(_initialized_control_root((tmp_path / "control").resolve()))
    with monkeypatch.context() as failures:
        failures.setattr(Path, "iterdir", Mock(side_effect=PermissionError))
        with pytest.raises(StorageStateError, match="状态目录不可读取"):
            _publish_revision_one(repository)

    previous = _publish_revision_one(repository)
    candidate = repository.control_root / f".{repository.state_path.name}.existing.partial"
    candidate.write_bytes(b"previous partial")
    monkeypatch.setattr(persistence, "token_hex", lambda _: "existing")
    with pytest.raises(StorageStateError, match="原子写入失败"):
        repository.compare_and_swap(expected_revision=previous.revision, next_state=_next_empty_state(2))
    assert candidate.read_bytes() == b"previous partial"
    assert repository.read() == previous


def test_state_writer_retries_short_os_writes_before_atomic_publish(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """底层短写必须继续写完带版本与摘要的规范状态 JSON 对象，不能发布截断的正式状态。

    参数:
        tmp_path（Path）表示 pytest 独占控制目录。
        monkeypatch（pytest.MonkeyPatch）表示把每次底层写入限制为最多七字节。
    """

    repository = StorageStateRepository(
        _initialized_control_root((tmp_path / "short-write" / "control").resolve())
    )
    real_write = os.write
    write_calls = 0

    def short_write(descriptor: int, content: memoryview) -> int:
        """只写入当前剩余状态的前七字节，模拟合法短写。"""

        nonlocal write_calls
        write_calls += 1
        return real_write(descriptor, content[:7])

    monkeypatch.setattr(os, "write", short_write)

    published = _publish_revision_one(repository)

    assert published.revision == 1
    assert repository.read() == published
    assert write_calls > 1
