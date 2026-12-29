"""隔离批准根只扩展显式持有句柄的访问，保留生产权限和真实路径绑定边界。"""

from __future__ import annotations

import os
import stat
import tempfile
from collections.abc import Iterator
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

from host_filesystem import trusted_posix_path as trusted

_ROOT_POSIX = os.name == "posix" and getattr(os, "geteuid", lambda: -1)() == 0
_requires_root_posix = pytest.mark.skipif(not _ROOT_POSIX, reason="真实 root:root 目录绑定需要 POSIX root")


@pytest.fixture
def approved_file() -> Iterator[Path]:
    """在真实 /tmp 的独占直接子目录中准备 root 只读来源。"""

    with tempfile.TemporaryDirectory(prefix="lyraflock-kb-trusted-root-", dir="/tmp") as temporary:
        root = Path(temporary)
        target = root / "runs" / "test-run" / "candidate-lock.json"
        target.parent.parent.mkdir(mode=0o755)
        target.parent.mkdir(mode=0o755)
        target.write_bytes(b"locked-contract")
        target.chmod(0o444)
        for path in (root, target.parent.parent, target.parent, target):
            os.chown(path, 0, 0)
        yield target


@pytest.mark.parametrize(("kind", "mode", "uid", "gid", "allowed"), (
    pytest.param("file", 0o600, 0, 0, True, id="file-root-owner"),
    pytest.param("file", 0o600, 1, 0, False, id="file-other-user"),
    pytest.param("file", 0o600, 0, 1, False, id="file-other-group"),
    pytest.param("directory", 0o755, 0, 0, True, id="directory-root-owner"),
    pytest.param("directory", 0o755, 1, 0, False, id="directory-other-user"),
    pytest.param("directory", 0o755, 0, 1, False, id="directory-other-group"),
    pytest.param("tmp", 0o1777, 0, 0, True, id="tmp-sticky-root"),
    pytest.param("tmp", 0o777, 0, 0, False, id="tmp-without-sticky"),
    pytest.param("tmp", 0o755, 0, 0, False, id="tmp-wrong-mode"),
    pytest.param("tmp", 0o1777, 1, 0, False, id="tmp-other-user"),
    pytest.param("tmp", 0o1777, 0, 1, False, id="tmp-other-group"),
))
def test_trusted_root_metadata_requires_fixed_owner_and_modes(
    kind: str, mode: int, uid: int, gid: int, allowed: bool,
) -> None:
    """普通文件和祖先目录要求 root:root；共享 /tmp 还须精确为 1777。"""

    file_type = stat.S_IFREG if kind == "file" else stat.S_IFDIR
    metadata = os.stat_result((file_type | mode, 1, 1, 1 if kind == "file" else 2, uid, gid, 1, 0, 0, 0))
    with nullcontext() if allowed else pytest.raises(OSError, match="身份无效"):
        if kind == "file":
            trusted._validate_regular_v1(metadata, mode=0o600, maximum_bytes=8, exact_mode=True)
        elif kind == "directory":
            trusted._validate_directory_metadata_v1(metadata)
        else:
            trusted._validate_approved_tmp_parent_metadata_v1(metadata)


@pytest.mark.parametrize("path", ["/tmp", "/tmp/approved/runs/run", "/tmp/../approved"])
def test_approval_rejects_invalid_tmp_depth_and_parent_segments(path: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """词法阶段拒绝 /tmp 本身、嵌套临时根和父目录片段，目录读取不能替代这项拒绝。"""

    def reject_directory_access(_parent_fd: int | None, _name: str) -> None:
        """非法词法输入必须在读取任何真实目录之前失败。"""
        raise AssertionError("非法词法路径不得读取目录")

    platform = SimpleNamespace(**vars(os))
    platform.name = "posix"
    for flag in ("O_DIRECTORY", "O_NOFOLLOW", "O_CLOEXEC", "O_NONBLOCK"):
        setattr(platform, flag, getattr(os, flag, 1))
    monkeypatch.setattr(trusted, "os", platform)
    monkeypatch.setattr(trusted, "_open_directory_v1", reject_directory_access)
    with pytest.raises(OSError), trusted.open_approved_isolated_root_v1(Path(path)):
        pytest.fail("不应接受未批准的根范围")


@pytest.mark.requires_root
@_requires_root_posix
def test_approved_read_preserves_production_scope_and_file_permissions(approved_file: Path) -> None:
    """同一真实文件默认拒绝 /tmp；显式能力仅允许根内且符合原文件权限的读取。"""

    root = approved_file.parents[2]
    with pytest.raises(OSError):
        trusted.read_trusted_root_regular_v1(approved_file, mode=0o444, maximum_bytes=1024)
    with trusted.open_approved_isolated_root_v1(root) as approved:
        assert trusted.read_trusted_root_regular_v1(
            approved_file, mode=0o444, maximum_bytes=1024, approved_root=approved
        ) == b"locked-contract"
        for outside in (root, root.with_name(root.name + "-other") / approved_file.name):
            with pytest.raises(OSError), trusted.open_trusted_root_parent_v1(outside, approved_root=approved):
                pytest.fail("不应越过批准根边界")
        approved_file.chmod(0o644)
        with pytest.raises(OSError, match="固定 root 文件身份无效"):
            trusted.read_trusted_root_regular_v1(approved_file, mode=0o444, maximum_bytes=1024, approved_root=approved)


@pytest.mark.requires_root
@_requires_root_posix
@pytest.mark.parametrize("mutation", ["writable", "symlink"])
def test_approved_root_still_rejects_writable_and_symlink_directories(approved_file: Path, mutation: str) -> None:
    """批准仅适用于可信真实目录，不接受可写根或解析到可信目录的链接根。"""

    root = approved_file.parents[2]
    detached = root.with_name(root.name + "-detached")
    if mutation == "writable":
        root.chmod(0o777)
    else:
        root.rename(detached)
        root.symlink_to(detached, target_is_directory=True)
    try:
        with pytest.raises(OSError), trusted.open_approved_isolated_root_v1(root):
            pytest.fail("不应打开不可信的批准根")
    finally:
        if mutation == "writable":
            root.chmod(0o700)
        else:
            root.unlink()
            detached.rename(root)


@pytest.mark.requires_root
@_requires_root_posix
def test_open_root_rejects_real_name_replacement_and_closed_capability(approved_file: Path) -> None:
    """保持句柄不掩盖根名字被替换；上下文关闭后即使目录恢复也不能复用旧能力。"""

    root = approved_file.parents[2]
    detached = root.with_name(root.name + "-detached")
    try:
        with (
            pytest.raises(OSError, match="固定祖先目录在操作期间变化"),
            trusted.open_approved_isolated_root_v1(root) as approved,
        ):
            root.rename(detached)
            root.mkdir()
            with pytest.raises(OSError, match="固定祖先目录在操作期间变化"):
                trusted.read_trusted_root_regular_v1(
                    approved_file, mode=0o444, maximum_bytes=1024, approved_root=approved
                )
    finally:
        if detached.exists():
            root.rmdir()
            detached.rename(root)
    with trusted.open_approved_isolated_root_v1(root), pytest.raises(OSError, match="上下文已经关闭"):
        trusted.verify_approved_isolated_root_v1(approved)


@pytest.mark.requires_root
@_requires_root_posix
def test_approved_executable_does_not_resolve_symlink_leaf(approved_file: Path) -> None:
    """隔离可执行物摘要仍经批准根 no-follow 读取，不借 realpath 消解符号链接。"""

    executable = approved_file.with_name("probe")
    executable.symlink_to(approved_file)
    approved_file.chmod(0o550)
    with trusted.open_approved_isolated_root_v1(approved_file.parents[2]) as approved, pytest.raises(OSError):
        trusted.digest_trusted_root_executable_v1(executable, maximum_bytes=1024, approved_root=approved)


@pytest.mark.requires_root
@_requires_root_posix
@pytest.mark.skipif(not hasattr(os, "O_PATH"), reason="仅在支持路径句柄的主机验证")
def test_intermediate_traversal_needs_no_directory_listing(approved_file: Path) -> None:
    """祖先只需定位，直接父目录保留同步能力，组可写祖先仍拒绝。"""
    directory = approved_file.parents[1]
    directory.chmod(0o711)
    with trusted.open_approved_isolated_root_v1(approved_file.parents[2]) as approved:
        with trusted.open_trusted_root_parent_v1(approved_file, approved_root=approved) as (parent, _):
            with pytest.raises(OSError):
                os.listdir(parent.bindings[-2].descriptor)
            os.fsync(parent.descriptor)
        directory.chmod(0o731)
        with pytest.raises(OSError):
            trusted.read_trusted_root_regular_v1(approved_file, mode=0o444, maximum_bytes=1024, approved_root=approved)
