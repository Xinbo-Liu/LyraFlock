"""受控私密文件禁止覆盖发布边界的单元测试。"""

from __future__ import annotations

import ctypes
import errno
import os
import stat
import sys
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import pytest

import app.filesystem.atomic_publish as atomic_publish
import host_filesystem.file_identity as file_identity
from app.filesystem.atomic_publish import (
    AtomicFileMoveCollisionError,
    AtomicFileMoveError,
    AtomicFilePublishCollisionError,
    AtomicFilePublishError,
    move_file_no_replace,
    publish_file_no_replace,
)

pytestmark = pytest.mark.platform_windows


@dataclass(frozen=True, slots=True)
class _FakeStat:
    """原子发布身份分支所需的最小结构化元数据。"""

    st_dev: int
    st_ino: int
    st_mode: int = stat.S_IFREG | 0o600
    st_nlink: int = 1
    st_size: int = 9


@pytest.mark.parametrize("layout", ("same", "separate", "relative"))
def test_move_file_no_replace_moves_entry_and_preserves_existing_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, layout: str,
) -> None:
    """同目录及跨目录的绝对或相对路径都原子移动，目标碰撞时保留双方内容。"""

    root = tmp_path
    if layout == "relative":
        monkeypatch.chdir(tmp_path)
        root = Path(".")
    source = root / "input" / "source.bin"
    target = (source.parent if layout == "same" else root / "output") / "target.bin"
    source.parent.mkdir()
    target.parent.mkdir(exist_ok=True)
    source.write_bytes(b"candidate")

    move_file_no_replace(source, target)

    assert not source.exists()
    assert target.read_bytes() == b"candidate"

    source.write_bytes(b"second")
    with pytest.raises(AtomicFileMoveCollisionError, match="目标"):
        move_file_no_replace(source, target)

    assert source.read_bytes() == b"second"
    assert target.read_bytes() == b"candidate"


@pytest.fixture
def move_directory_fd(monkeypatch: pytest.MonkeyPatch) -> int:
    """为 libc 调用约定测试固定父目录描述符，使各平台均能核对系统调用参数。"""
    descriptor = 23
    monkeypatch.setattr(atomic_publish, "_open_move_directory", lambda _parent: nullcontext(descriptor))
    return descriptor


def test_linux_move_file_no_replace_uses_exported_wrapper_and_caches_it(
    monkeypatch: pytest.MonkeyPatch, move_directory_fd: int,
) -> None:
    """glibc 导出的 renameat2 wrapper 须稳定分类碰撞并只加载一次。"""

    load_count = 0

    def collide(*_arguments: object) -> int:
        """模拟内核在原子移动时裁决目标已经存在。"""

        ctypes.set_errno(errno.EEXIST)
        return -1

    def load_collision_library(_name: str | None, *, use_errno: bool) -> SimpleNamespace:
        """返回只暴露碰撞 renameat2 符号的假 C 运行库。"""

        nonlocal load_count
        assert use_errno
        load_count += 1
        return SimpleNamespace(renameat2=collide)

    file_identity._linux_renameat2.cache_clear()
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(ctypes, "CDLL", load_collision_library)
    monkeypatch.setattr(
        file_identity,
        "_platform_machine",
        lambda: pytest.fail("libc wrapper 存在时不得探测 raw syscall 架构"),
    )
    with pytest.raises(AtomicFileMoveCollisionError, match="目标"):
        atomic_publish._move_linux_no_replace(Path("source"), Path("target"))
    with pytest.raises(AtomicFileMoveCollisionError, match="目标"):
        atomic_publish._move_linux_no_replace(Path("source"), Path("target"))
    assert load_count == 1

    file_identity._linux_renameat2.cache_clear()


@pytest.mark.parametrize(
    ("machine", "pointer_bits", "syscall_number"),
    [
        ("x86_64", 32, 353),
        ("i386", 32, 353),
        ("i486", 32, 353),
        ("i586", 32, 353),
        ("i686", 32, 353),
        ("aarch64", 32, 382),
        ("armv6l", 32, 382),
        ("armv7l", 32, 382),
        ("x86_64", 64, 316),
        ("aarch64", 64, 276),
        ("ppc64le", 64, 357),
        ("riscv64", 64, 276),
        ("s390x", 64, 347),
        ("i686", 64, None),
        ("armv7l", 64, None),
        ("ppc64le", 32, None),
        ("unknown", 64, None),
        ("x86_64", 16, None),
    ],
)
def test_linux_renameat2_syscall_number_binds_machine_to_process_abi(
    machine: str,
    pointer_bits: int,
    syscall_number: int | None,
) -> None:
    """静态映射必须覆盖正式 ABI，并拒绝不闭合的机器标签与用户态位数组合。"""

    assert file_identity._linux_renameat2_syscall_number(machine, pointer_bits) == syscall_number


def test_linux_move_file_no_replace_falls_back_to_supported_raw_syscall(
    monkeypatch: pytest.MonkeyPatch, move_directory_fd: int,
) -> None:
    """musl 缺少 wrapper 时须使用 ABI 裁决的 syscall 号执行并分类碰撞。"""

    calls: list[tuple[object, ...]] = []

    def syscall(*arguments: object) -> int:
        """记录原始 syscall 参数，并让第二次调用模拟目标碰撞。"""

        calls.append(arguments)
        if len(calls) == 2:
            ctypes.set_errno(errno.EEXIST)
            return -1
        return 0

    def load_musl_library(_name: str | None, *, use_errno: bool) -> SimpleNamespace:
        """返回仅导出通用 syscall 的合成 musl C 运行库。"""

        assert use_errno
        return SimpleNamespace(syscall=syscall)

    file_identity._linux_renameat2.cache_clear()
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(ctypes, "CDLL", load_musl_library)
    monkeypatch.setattr(ctypes, "sizeof", lambda _ctype: 8)
    monkeypatch.setattr(file_identity, "_platform_machine", lambda: "x86_64")

    atomic_publish._move_linux_no_replace(Path("source"), Path("target"))
    with pytest.raises(AtomicFileMoveCollisionError, match="目标"):
        atomic_publish._move_linux_no_replace(Path("source"), Path("target"))

    expected_tail = (
        move_directory_fd,
        os.fsencode(Path("source")),
        move_directory_fd,
        os.fsencode(Path("target")),
        1,
    )
    assert calls == [(316, *expected_tail), (316, *expected_tail)]
    file_identity._linux_renameat2.cache_clear()


def test_linux_move_file_no_replace_rejects_unknown_raw_syscall_architecture(
    monkeypatch: pytest.MonkeyPatch, move_directory_fd: int,
) -> None:
    """缺少 wrapper 且架构未登记时必须失败关闭，不猜测 syscall 号。"""

    def load_unsupported_library(_name: str | None, *, use_errno: bool) -> SimpleNamespace:
        """返回缺少 renameat2、但带通用 syscall 的假 C 运行库。"""

        assert use_errno
        return SimpleNamespace(syscall=lambda *_arguments: 0)

    file_identity._linux_renameat2.cache_clear()
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(ctypes, "CDLL", load_unsupported_library)
    monkeypatch.setattr(ctypes, "sizeof", lambda _ctype: 8)
    monkeypatch.setattr(file_identity, "_platform_machine", lambda: "unsupported")
    with pytest.raises(AtomicFileMoveError, match="架构"):
        atomic_publish._move_linux_no_replace(Path("source"), Path("target"))
    file_identity._linux_renameat2.cache_clear()


def test_publish_file_no_replace_moves_identity_without_changing_content(tmp_path: Path) -> None:
    """成功发布后最终名称应保留原文件身份与内容，临时名称消失。"""

    partial = tmp_path / ".artifact.partial"
    target = tmp_path / "artifact.bin"
    partial.write_bytes(b"verified-content")
    before = partial.stat(follow_symlinks=False)

    publish_file_no_replace(partial, target)

    after = target.stat(follow_symlinks=False)
    assert not partial.exists()
    assert target.read_bytes() == b"verified-content"
    assert (after.st_dev, after.st_ino) == (before.st_dev, before.st_ino)
    assert after.st_nlink == 1


def test_publish_file_no_replace_rejects_existing_target_without_overwrite(tmp_path: Path) -> None:
    """既有目标必须原样保留，禁止退化为先检查后覆盖。"""

    partial = tmp_path / ".artifact.partial"
    target = tmp_path / "artifact.bin"
    partial.write_bytes(b"candidate")
    target.write_bytes(b"existing")

    with pytest.raises(AtomicFilePublishCollisionError, match="目标已经存在"):
        publish_file_no_replace(partial, target)

    assert partial.read_bytes() == b"candidate"
    assert target.read_bytes() == b"existing"


def test_publish_file_no_replace_rejects_invalid_source_shape(tmp_path: Path) -> None:
    """跨目录、同名和多硬链接源均不得进入发布系统调用。"""

    partial = tmp_path / ".artifact.partial"
    partial.write_bytes(b"candidate")
    other = tmp_path / "other"
    other.mkdir()
    with pytest.raises(AtomicFilePublishError, match="同一目录"):
        publish_file_no_replace(partial, other / "artifact.bin")
    with pytest.raises(AtomicFilePublishError, match="名称不同"):
        publish_file_no_replace(partial, partial)

    alias = tmp_path / ".artifact.alias"
    os.link(partial, alias)
    with pytest.raises(AtomicFilePublishError, match="单链接普通文件"):
        publish_file_no_replace(partial, tmp_path / "artifact.bin")


def test_publish_file_no_replace_rejects_collision_created_inside_publish(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """目标在预检查后才出现时，文件系统级禁止覆盖裁决仍须保留竞争方内容。"""

    partial = tmp_path / ".artifact.partial"
    target = tmp_path / "artifact.bin"
    partial.write_bytes(b"candidate")
    if os.name == "nt":
        original_rename = os.rename

        def collide_before_rename(
            source: str | os.PathLike[str],
            destination: str | os.PathLike[str],
        ) -> None:
            """在真实重命名前建立竞争目标，模拟检查与发布之间的竞态。"""

            Path(destination).write_bytes(b"competitor")
            original_rename(source, destination)

        monkeypatch.setattr(os, "rename", collide_before_rename)
    else:
        original_link = os.link

        def collide_before_link(
            source: str | os.PathLike[str],
            destination: str | os.PathLike[str],
            *,
            src_dir_fd: int | None = None,
            dst_dir_fd: int | None = None,
            follow_symlinks: bool = True,
        ) -> None:
            """在真实链接前以目录描述符建立竞争目标，模拟同目录并发发布。"""

            if dst_dir_fd is None:
                raise AssertionError("POSIX 发布必须绑定目标目录描述符")
            descriptor = os.open(
                destination,
                os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                0o600,
                dir_fd=dst_dir_fd,
            )
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(b"competitor")
            original_link(
                source,
                destination,
                src_dir_fd=src_dir_fd,
                dst_dir_fd=dst_dir_fd,
                follow_symlinks=follow_symlinks,
            )

        monkeypatch.setattr(os, "link", collide_before_link)

    with pytest.raises(AtomicFilePublishCollisionError, match="并发碰撞"):
        publish_file_no_replace(partial, target)

    assert partial.read_bytes() == b"candidate"
    assert target.read_bytes() == b"competitor"


def test_windows_publish_rejects_post_rename_identity_drift(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """重命名后的最终名变为 replacement 时必须失败关闭并保留竞争者。"""

    partial = tmp_path / ".artifact.partial"
    target = tmp_path / "artifact.bin"
    partial.write_bytes(b"candidate")
    before = partial.stat(follow_symlinks=False)
    original_rename = os.rename

    def rename_then_replace(
        source: str | os.PathLike[str],
        destination: str | os.PathLike[str],
    ) -> None:
        """完成真实 rename 后以不同 inode 占据最终名。"""

        original_rename(source, destination)
        Path(destination).unlink()
        Path(destination).write_bytes(b"competitor")

    monkeypatch.setattr(os, "rename", rename_then_replace)

    with pytest.raises(AtomicFilePublishError, match="身份不一致"):
        atomic_publish._publish_windows_no_replace(partial, target, before)

    assert not partial.exists()
    assert target.read_bytes() == b"competitor"


def test_windows_publish_reconciles_rename_effect_before_propagating_control_flow(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """rename 已生效才抛控制流时须恢复临时名，并原样传播首次中断。"""

    partial = tmp_path / ".artifact.partial"
    target = tmp_path / "artifact.bin"
    partial.write_bytes(b"candidate")
    before = partial.stat(follow_symlinks=False)
    original_rename = os.rename
    rename_calls = 0
    interruption = KeyboardInterrupt("publish interrupted")

    def rename_then_fail(
        source: str | os.PathLike[str],
        destination: str | os.PathLike[str],
    ) -> None:
        """只在首次真实 rename 已生效后注入异常，允许调和使用第二次 rename。"""

        nonlocal rename_calls
        rename_calls += 1
        original_rename(source, destination)
        if rename_calls == 1:
            raise interruption

    monkeypatch.setattr(os, "rename", rename_then_fail)
    with pytest.raises(KeyboardInterrupt) as captured:
        atomic_publish._publish_windows_no_replace(partial, target, before)

    assert captured.value is interruption
    assert rename_calls == 2
    assert partial.read_bytes() == b"candidate"
    assert not target.exists()


def test_windows_publish_reconciles_post_rename_stat_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """最终名首次 stat 失败不能让已完成 rename 的目录项冒充失败后竞争目标。"""

    partial = tmp_path / ".artifact.partial"
    target = tmp_path / "artifact.bin"
    partial.write_bytes(b"candidate")
    before = partial.stat(follow_symlinks=False)
    original_stat = Path.stat
    target_stat_calls = 0

    def fail_first_target_stat(path: Path, *, follow_symlinks: bool = True) -> os.stat_result:
        """仅让 rename 后首次目标身份读取失败，调和复核可从真实文件重新取得身份。"""

        nonlocal target_stat_calls
        if path == target:
            target_stat_calls += 1
            if target_stat_calls == 1:
                raise OSError("raw target stat failure")
        return original_stat(path, follow_symlinks=follow_symlinks)

    monkeypatch.setattr(Path, "stat", fail_first_target_stat)
    with pytest.raises(AtomicFilePublishError, match="并发碰撞") as captured:
        atomic_publish._publish_windows_no_replace(partial, target, before)

    assert "raw target stat failure" not in str(captured.value)
    assert target_stat_calls == 2
    assert partial.read_bytes() == b"candidate"
    assert not target.exists()


@pytest.mark.parametrize(
    ("failure_stage", "failure"),
    [
        ("link", OSError("raw link failure")),
        ("unlink", KeyboardInterrupt("unlink interrupted")),
        ("fsync", OSError("raw fsync failure")),
        ("close", KeyboardInterrupt("close interrupted")),
    ],
)
def test_posix_publish_reconciles_effect_before_propagating(
    failure_stage: str,
    failure: BaseException,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """link、unlink、fsync 或 close 失败时，须撤销最终名并保持脱敏与控制流合同。"""

    source = _FakeStat(st_dev=1, st_ino=2)
    state = {"source": True, "target": False}
    opened: list[int] = []
    closed: list[int] = []

    def open_directory(*_args: object, **_kwargs: object) -> int:
        """首次返回发布描述符，close effect 后调和时返回新描述符。"""

        descriptor = 41 + len(opened)
        opened.append(descriptor)
        return descriptor

    def link_name(source_name: str, target_name: str, **_kwargs: object) -> None:
        """建立最终名或在调和阶段以禁止覆盖语义恢复临时名。"""

        if (source_name, target_name) == ("partial", "target"):
            state["target"] = True
            if failure_stage == "link":
                raise failure
            return
        assert (source_name, target_name) == ("target", "partial")
        if state["source"]:
            raise FileExistsError
        state["source"] = True

    def stat_name(name: str, **_kwargs: object) -> _FakeStat:
        """按指定合成名称及当前链接数量返回身份。"""

        if not state["source" if name == "partial" else "target"]:
            raise FileNotFoundError
        return _FakeStat(st_dev=1, st_ino=2, st_nlink=2 if all(state.values()) else 1)

    def unlink_name(name: str, **_kwargs: object) -> None:
        """移除指定合成名称。"""

        state["source" if name == "partial" else "target"] = False
        if failure_stage == "unlink" and name == "partial":
            raise failure

    def close_directory(descriptor: int) -> None:
        """记录描述符关闭，并按用例在首次 close effect 后注入异常。"""

        closed.append(descriptor)
        if failure_stage == "close" and descriptor == 41:
            raise failure

    fsync_calls = 0

    def sync_directory(_descriptor: int) -> None:
        """只在首次发布刷盘时注入失败，允许同一描述符完成回滚刷盘。"""

        nonlocal fsync_calls
        fsync_calls += 1
        if failure_stage == "fsync" and fsync_calls == 1:
            raise failure

    fake_os = SimpleNamespace(
        open=open_directory,
        link=link_name,
        stat=stat_name,
        unlink=unlink_name,
        fsync=sync_directory,
        close=close_directory,
    )
    monkeypatch.setattr(atomic_publish, "os", fake_os)

    if isinstance(failure, OSError):
        with pytest.raises(AtomicFilePublishError, match="并发碰撞") as ordinary_error:
            atomic_publish._publish_posix_no_replace(Path("partial"), Path("target"), source)
        assert "raw link failure" not in str(ordinary_error.value)
    else:
        with pytest.raises(KeyboardInterrupt) as control_error:
            atomic_publish._publish_posix_no_replace(Path("partial"), Path("target"), source)
        assert control_error.value is failure

    assert state == {"source": True, "target": False}
    assert opened == ([41, 42] if failure_stage == "close" else [41])
    assert closed == ([41, 42] if failure_stage == "close" else [41])


@pytest.mark.parametrize("failure_stage", ("linked", "final"))
def test_posix_publish_rejects_each_identity_drift_and_closes_directory(
    failure_stage: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """POSIX 链接建立后与移除临时名后的两次身份漂移都必须回滚并关闭目录描述符。"""

    source = _FakeStat(st_dev=1, st_ino=2)
    linked = _FakeStat(
        st_dev=1,
        st_ino=2 if failure_stage == "final" else 3,
        st_nlink=2,
    )
    final = _FakeStat(st_dev=1, st_ino=3)
    stat_results = iter((linked, final))
    closed: list[int] = []
    rolled_back: list[tuple[int, Path, str, bool]] = []
    fake_os = SimpleNamespace(
        O_RDONLY=0,
        O_DIRECTORY=0,
        O_NOFOLLOW=0,
        open=lambda *_args, **_kwargs: 41,
        link=lambda *_args, **_kwargs: None,
        stat=lambda *_args, **_kwargs: next(stat_results),
        unlink=lambda *_args, **_kwargs: None,
        fsync=lambda _descriptor: None,
        close=closed.append,
    )
    monkeypatch.setattr(atomic_publish, "os", fake_os)
    monkeypatch.setattr(
        atomic_publish,
        "_rollback_linked_target",
        lambda descriptor, directory, _source_name, target_name, _source, target_may_be_owned: rolled_back.append(
            (descriptor, directory, target_name, target_may_be_owned)
        ),
    )

    expected = "没有绑定" if failure_stage == "linked" else "身份不一致"
    with pytest.raises(AtomicFilePublishError, match=expected):
        atomic_publish._publish_posix_no_replace(Path("partial"), Path("target"), source)

    assert rolled_back == [(41, Path("."), "target", True)]
    assert closed == [41]


def test_rollback_only_unlinks_target_owned_by_current_publish(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """回滚须保留身份漂移目标或 source 竞争者，只撤销仍绑定源 inode 的双链接目标。"""

    source = _FakeStat(st_dev=1, st_ino=2)
    current = {
        "partial": _FakeStat(st_dev=1, st_ino=2),
        "target": _FakeStat(st_dev=1, st_ino=3),
    }
    calls: list[tuple[str, int]] = []
    fake_os = SimpleNamespace(
        stat=lambda name, **_kwargs: current[name],
        link=lambda *_args, **_kwargs: calls.append(("link", 41)),
        unlink=lambda name, *, dir_fd: calls.append((name, dir_fd)),
        fsync=lambda descriptor: calls.append(("fsync", descriptor)),
    )
    monkeypatch.setattr(atomic_publish, "os", fake_os)

    atomic_publish._rollback_linked_target(-1, Path("."), "partial", "target", source, False)
    atomic_publish._rollback_linked_target(41, Path("."), "partial", "target", source, False)
    atomic_publish._rollback_linked_target(41, Path("."), "partial", "target", source, True)
    assert calls == []

    current["partial"] = _FakeStat(st_dev=1, st_ino=3)
    current["target"] = _FakeStat(st_dev=1, st_ino=2)
    atomic_publish._rollback_linked_target(41, Path("."), "partial", "target", source, True)
    assert calls == []

    current["partial"] = _FakeStat(st_dev=1, st_ino=2, st_nlink=2)
    current["target"] = _FakeStat(st_dev=1, st_ino=2, st_nlink=2)
    atomic_publish._rollback_linked_target(41, Path("."), "partial", "target", source, True)
    assert calls == [("target", 41), ("fsync", 41)]
