"""跨平台验证运行与维护租约的纯锁语义及失败关闭边界。"""

from __future__ import annotations

import os as host_os
import stat
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from typing import cast

import pytest
from pytest import MonkeyPatch

from app.filesystem import posix_directories as directories
from app.filesystem import runtime_volume_locks as security
from app.filesystem.posix_directories import RuntimeVolumeLayoutError
from scripts.operations.runtime import volume_layout

os = SimpleNamespace(**vars(host_os))
os.path = SimpleNamespace(**vars(host_os.path))


@pytest.fixture(autouse=True)
def _isolate_os_boundary(monkeypatch: MonkeyPatch) -> None:
    """只替换受测模块的 OS 边界，避免合成描述符干扰 pytest 捕获及临时目录管理。"""
    for module in (security, directories, volume_layout):
        monkeypatch.setattr(module, "os", os)


def _directory_metadata(
    *,
    mode: int = 0o700,
    uid: int = 7,
    gid: int = 8,
    device: int = 11,
    inode: int = 13,
) -> SimpleNamespace:
    """构造目录安全校验使用的最小元数据。

    参数:
        mode（int）表示目录权限位。
        uid（int）表示目录 owner UID。
        gid（int）表示目录 owner GID。
        device（int）表示文件系统设备号。
        inode（int）表示目录 inode。

    返回:
        SimpleNamespace: 含目录类型、owner 和物理身份的合成元数据。
    """

    return SimpleNamespace(
        st_mode=stat.S_IFDIR | mode,
        st_uid=uid,
        st_gid=gid,
        st_dev=device,
        st_ino=inode,
    )


class _RecordingFcntl:
    """记录 ``flock`` 调用，并可模拟操作系统报告的非阻塞锁竞争。

    属性:
        LOCK_EX（int）表示测试用排他锁位。
        LOCK_NB（int）表示测试用非阻塞位。
        LOCK_SH（int）表示测试用共享锁位。
        operations（list[tuple[int, int]]）记录描述符及最终操作位。
    """

    LOCK_EX = 0x01
    LOCK_NB = 0x02
    LOCK_SH = 0x04

    def __init__(self, *, contention: bool = False) -> None:
        """初始化可观察的最小 ``fcntl`` 替身。

        参数:
            contention（bool）表示每次 ``flock`` 是否模拟已有互斥租约；默认不竞争。
        """

        self._contention = contention
        self.operations: list[tuple[int, int]] = []

    def flock(self, descriptor: int, operation: int) -> None:
        """记录非阻塞锁调用，并按配置模拟竞争。

        参数:
            descriptor（int）表示被锁定的文件描述符。
            operation（int）表示共享或排他位与非阻塞位的组合。

        返回:
            None: 未配置竞争时表示操作系统已取得租约。

        异常:
            BlockingIOError: 配置竞争时模拟 ``flock`` 的立即失败。
        """

        self.operations.append((descriptor, operation))
        if self._contention:
            raise BlockingIOError("simulated operation-lock contention")


def test_fcntl_protocol_validation_accepts_only_the_required_lock_interface() -> None:
    """平台模块必须完整实现最小锁协议，普通对象不得被当成可用能力。"""

    fake_fcntl = _RecordingFcntl()

    assert security._validated_fcntl(object()) is None
    assert security._validated_fcntl(fake_fcntl) is fake_fcntl


@pytest.mark.parametrize(
    ("mode", "expected_lock_bit"),
    (
        (security.OperationLockMode.SHARED_RUNTIME, _RecordingFcntl.LOCK_SH),
        (security.OperationLockMode.EXCLUSIVE_MAINTENANCE, _RecordingFcntl.LOCK_EX),
    ),
)
def test_operation_lock_uses_direction_specific_nonblocking_flock(
    monkeypatch: MonkeyPatch,
    mode: security.OperationLockMode,
    expected_lock_bit: int,
) -> None:
    """共享与排他模式必须映射到不同锁位，且都不得进入阻塞等待。

    参数:
        monkeypatch（MonkeyPatch）用于注入跨平台可观察的 ``fcntl`` 实现。
        mode（OperationLockMode）表示待验证的运行或维护租约模式。
        expected_lock_bit（int）表示该模式应使用的底层锁位。
    """

    fake_fcntl = _RecordingFcntl()
    monkeypatch.setattr(security, "_FCNTL", fake_fcntl)

    security._acquire_operation_lock_fd(17, mode)

    assert fake_fcntl.operations == [
        (17, expected_lock_bit | _RecordingFcntl.LOCK_NB),
    ]


def test_operation_lock_rejects_unknown_mode_and_missing_platform_support(
    monkeypatch: MonkeyPatch,
) -> None:
    """非法模式与缺失锁模块必须在任何底层锁调用前失败关闭。

    参数:
        monkeypatch（MonkeyPatch）用于分别注入可观察实现和缺失平台能力。
    """

    fake_fcntl = _RecordingFcntl()
    monkeypatch.setattr(security, "_FCNTL", fake_fcntl)

    with pytest.raises(RuntimeVolumeLayoutError, match="模式非法"):
        security._acquire_operation_lock_fd(
            17,
            # 负向类型测试：历史自由字符串不能冒充当前文件锁模式枚举。
            cast(security.OperationLockMode, "shared_runtime"),
        )
    assert fake_fcntl.operations == []

    monkeypatch.setattr(security, "_FCNTL", None)
    with pytest.raises(RuntimeVolumeLayoutError, match="缺少文件锁模块"):
        security._acquire_operation_lock_fd(
            17,
            security.OperationLockMode.SHARED_RUNTIME,
        )


@pytest.mark.parametrize(
    ("mode", "expected_label"),
    (
        (security.OperationLockMode.SHARED_RUNTIME, "共享运行"),
        (security.OperationLockMode.EXCLUSIVE_MAINTENANCE, "排他维护"),
    ),
)
def test_operation_lock_contention_preserves_direction_in_sanitized_failure(
    monkeypatch: MonkeyPatch,
    mode: security.OperationLockMode,
    expected_label: str,
) -> None:
    """锁竞争必须立即失败，并保留足以定位冲突方向的固定公开语义。

    参数:
        monkeypatch（MonkeyPatch）用于注入始终报告竞争的 ``fcntl`` 实现。
        mode（OperationLockMode）表示发生竞争的运行或维护租约方向。
        expected_label（str）表示异常中允许公开的固定方向标签。
    """

    fake_fcntl = _RecordingFcntl(contention=True)
    monkeypatch.setattr(security, "_FCNTL", fake_fcntl)

    with pytest.raises(
        RuntimeVolumeLayoutError,
        match=rf"未实际取得{expected_label}租约",
    ) as captured:
        security._acquire_operation_lock_fd(17, mode)

    assert isinstance(captured.value.__cause__, BlockingIOError)
    assert len(fake_fcntl.operations) == 1


def test_operation_lock_content_must_remain_empty(tmp_path: Path) -> None:
    """运维锁只承担 flock；空内容通过，任意非空数据都失败关闭且不会被改写。

    参数:
        tmp_path（Path）表示 pytest 提供的隔离锁文件父目录。
    """

    lock_path = tmp_path / "operation.lock"
    descriptor = os.open(
        lock_path,
        os.O_RDWR | os.O_CREAT | os.O_EXCL | int(getattr(os, "O_BINARY", 0)),
        0o600,
    )
    try:
        security._require_operation_lock_empty(descriptor)
        os.write(descriptor, b"unexpected-state\n")
        with pytest.raises(RuntimeVolumeLayoutError, match="内容必须为空"):
            security._require_operation_lock_empty(descriptor)
        os.lseek(descriptor, 0, os.SEEK_SET)
        assert os.read(descriptor, 128) == b"unexpected-state\n"
    finally:
        os.close(descriptor)


@pytest.mark.parametrize(
    ("metadata", "expected_error"),
    (
        (SimpleNamespace(st_mode=stat.S_IFREG | 0o640, st_nlink=1, st_uid=7, st_gid=8), None),
        (SimpleNamespace(st_mode=stat.S_IFDIR | 0o640, st_nlink=1, st_uid=7, st_gid=8), "普通文件"),
        (SimpleNamespace(st_mode=stat.S_IFREG | 0o640, st_nlink=2, st_uid=7, st_gid=8), "单硬链接"),
        (SimpleNamespace(st_mode=stat.S_IFREG | 0o640, st_nlink=1, st_uid=9, st_gid=8), "所有权"),
        (SimpleNamespace(st_mode=stat.S_IFREG | 0o640, st_nlink=1, st_uid=7, st_gid=9), "所有权"),
        (SimpleNamespace(st_mode=stat.S_IFREG | 0o600, st_nlink=1, st_uid=7, st_gid=8), "0640"),
    ),
)
def test_operation_lock_file_attributes_are_a_closed_security_contract(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
    metadata: SimpleNamespace,
    expected_error: str | None,
) -> None:
    """锁文件类型、链接数、双 owner 字段与 mode 任一漂移都必须失败。

    参数:
        tmp_path（Path）表示 pytest 提供的空锁文件父目录。
        monkeypatch（MonkeyPatch）用于逐项注入跨平台文件元数据。
        metadata（SimpleNamespace）表示本次模拟的 ``fstat`` 安全属性。
        expected_error（str | None）表示预期固定错误片段；为空表示属性完整合法。
    """

    lock_path = tmp_path / "operation.lock"
    descriptor = os.open(
        lock_path,
        os.O_RDWR | os.O_CREAT | os.O_EXCL | int(getattr(os, "O_BINARY", 0)),
        0o600,
    )
    monkeypatch.setattr(os, "fstat", lambda _descriptor: metadata)
    try:
        if expected_error is None:
            security.validate_runtime_lock_descriptor(descriptor, owner_uid=7, owner_gid=8)
        else:
            with pytest.raises(RuntimeVolumeLayoutError, match=expected_error):
                security.validate_runtime_lock_descriptor(descriptor, owner_uid=7, owner_gid=8)
    finally:
        os.close(descriptor)


def test_directory_binding_rejects_invalid_descriptor_and_name_identity(
    monkeypatch: MonkeyPatch,
) -> None:
    """目录描述符必须持续绑定同一父级名称，类型或 inode 漂移都失败关闭。

    参数:
        monkeypatch（MonkeyPatch）表示注入跨平台目录元数据与失败。
    """

    root_binding = directories.DirectoryBinding(10, None, None, "根")
    child_binding = directories.DirectoryBinding(11, 10, "child", "子目录")
    descriptor_metadata = _directory_metadata()
    monkeypatch.setattr(os, "fstat", lambda _descriptor: descriptor_metadata)
    monkeypatch.setattr(
        os,
        "stat",
        lambda *_args, **_kwargs: _directory_metadata(),
    )

    directories.validate_directory_binding(root_binding)
    directories.validate_directory_binding(child_binding)

    def fail_fstat(_descriptor: int) -> SimpleNamespace:
        """模拟目录描述符失效。"""

        raise OSError("synthetic fstat failure")

    monkeypatch.setattr(os, "fstat", fail_fstat)
    with pytest.raises(RuntimeVolumeLayoutError, match="描述符已经失效"):
        directories.validate_directory_binding(child_binding)

    monkeypatch.setattr(
        os,
        "fstat",
        lambda _descriptor: SimpleNamespace(st_mode=stat.S_IFREG | 0o600),
    )
    with pytest.raises(RuntimeVolumeLayoutError, match="不是目录"):
        directories.validate_directory_binding(child_binding)

    monkeypatch.setattr(os, "fstat", lambda _descriptor: descriptor_metadata)

    def fail_stat(*_args: object, **_kwargs: object) -> SimpleNamespace:
        """模拟父目录中的名称在复核期间消失。"""

        raise OSError("synthetic stat failure")

    monkeypatch.setattr(os, "stat", fail_stat)
    with pytest.raises(RuntimeVolumeLayoutError, match="检查期间被删除或替换"):
        directories.validate_directory_binding(child_binding)

    for path_metadata in (
        SimpleNamespace(
            st_mode=stat.S_IFREG | 0o600,
            st_dev=descriptor_metadata.st_dev,
            st_ino=descriptor_metadata.st_ino,
        ),
        _directory_metadata(inode=descriptor_metadata.st_ino + 1),
    ):
        monkeypatch.setattr(
            os,
            "stat",
            lambda *_args, item=path_metadata, **_kwargs: item,
        )
        with pytest.raises(RuntimeVolumeLayoutError, match="改为链接"):
            directories.validate_directory_binding(child_binding)


def test_directory_metadata_validators_enforce_type_owner_and_mode(
    monkeypatch: MonkeyPatch,
) -> None:
    """实例目录、运行目录与锁挂载父级必须分别执行完整元数据合同。

    参数:
        monkeypatch（MonkeyPatch）表示逐项注入目录类型、owner 与 mode 漂移。
    """

    requirement = volume_layout.RuntimeDirectoryRequirement(
        PurePosixPath("runtime"),
        7,
        8,
        0o700,
    )
    valid = _directory_metadata()
    monkeypatch.setattr(os, "fstat", lambda _descriptor: valid)
    directories.validate_secure_directory_fd(
        17,
        public_ref="实例根",
        owner_uid=7,
        owner_gid=8,
    )
    directories.validate_directory_fd(
        17,
        public_ref="运行目录 runtime",
        owner_uid=requirement.owner_uid,
        owner_gid=requirement.owner_gid,
        mode=requirement.mode,
    )
    security._validate_lock_mount_parent(17, trusted_owner_uid=7)

    secure_directory_failures = (
        (SimpleNamespace(**{**valid.__dict__, "st_mode": stat.S_IFREG | 0o600}), "不是目录"),
        (_directory_metadata(uid=9), "所有权"),
        (_directory_metadata(gid=9), "所有权"),
        (_directory_metadata(mode=0o720), "不得允许"),
    )
    for metadata, expected_error in secure_directory_failures:
        monkeypatch.setattr(os, "fstat", lambda _descriptor, item=metadata: item)
        with pytest.raises(RuntimeVolumeLayoutError, match=expected_error):
            directories.validate_secure_directory_fd(
                17,
                public_ref="实例根",
                owner_uid=7,
                owner_gid=8,
            )

    directory_requirement_failures = (
        (SimpleNamespace(**{**valid.__dict__, "st_mode": stat.S_IFREG | 0o600}), "类型非法"),
        (_directory_metadata(uid=9), "所有权"),
        (_directory_metadata(gid=9), "所有权"),
        (_directory_metadata(mode=0o750), "权限"),
    )
    for metadata, expected_error in directory_requirement_failures:
        monkeypatch.setattr(os, "fstat", lambda _descriptor, item=metadata: item)
        with pytest.raises(RuntimeVolumeLayoutError, match=expected_error):
            directories.validate_directory_fd(
                17,
                public_ref="运行目录 runtime",
                owner_uid=requirement.owner_uid,
                owner_gid=requirement.owner_gid,
                mode=requirement.mode,
            )

    mount_parent_failures = (
        (SimpleNamespace(**{**valid.__dict__, "st_mode": stat.S_IFREG | 0o600}), "不是目录"),
        (_directory_metadata(uid=9), "所有者不受信任"),
        (_directory_metadata(mode=0o702), "不得允许"),
    )
    for metadata, expected_error in mount_parent_failures:
        monkeypatch.setattr(os, "fstat", lambda _descriptor, item=metadata: item)
        with pytest.raises(RuntimeVolumeLayoutError, match=expected_error):
            security._validate_lock_mount_parent(17, trusted_owner_uid=7)


def test_parent_directory_chain_allows_only_trusted_sticky_write_boundary(
    monkeypatch: MonkeyPatch,
) -> None:
    """父级只能由可信身份拥有，可写父级还必须是可信 owner 的 sticky 目录。

    参数:
        monkeypatch（MonkeyPatch）表示注入父级 owner、mode 与描述符失败。
    """

    parent = directories.DirectoryBinding(10, None, None, "父级")
    target = directories.DirectoryBinding(11, 10, "target", "目标")
    chain = directories.OpenedDirectoryChain([parent, target])

    for metadata in (
        _directory_metadata(mode=0o755, uid=0),
        _directory_metadata(mode=0o1777, uid=7),
    ):
        monkeypatch.setattr(os, "fstat", lambda _descriptor, item=metadata: item)
        directories.validate_parent_directory_chain(chain, trusted_owner_uid=7)

    for metadata, expected_error in (
        (_directory_metadata(mode=0o755, uid=9), "所有者不受信任"),
        (_directory_metadata(mode=0o777, uid=0), "非 sticky"),
    ):
        monkeypatch.setattr(os, "fstat", lambda _descriptor, item=metadata: item)
        with pytest.raises(RuntimeVolumeLayoutError, match=expected_error):
            directories.validate_parent_directory_chain(chain, trusted_owner_uid=7)

    def fail_fstat(_descriptor: int) -> SimpleNamespace:
        """模拟父级描述符在复核前失效。"""

        raise OSError("synthetic parent fstat failure")

    monkeypatch.setattr(os, "fstat", fail_fstat)
    with pytest.raises(RuntimeVolumeLayoutError, match="父级描述符已经失效"):
        directories.validate_parent_directory_chain(chain, trusted_owner_uid=7)


def test_directory_chain_revalidation_and_close_visit_each_unique_descriptor(
    monkeypatch: MonkeyPatch,
) -> None:
    """目录链复核全部绑定，关闭阶段对重复描述符只执行一次且忽略单点失败。

    参数:
        monkeypatch（MonkeyPatch）表示记录绑定复核与描述符关闭。
    """

    bindings = [
        directories.DirectoryBinding(10, None, None, "根"),
        directories.DirectoryBinding(11, 10, "child", "子目录"),
    ]
    visited: list[int] = []
    monkeypatch.setattr(
        directories,
        "validate_directory_binding",
        lambda binding: visited.append(binding.descriptor),
    )
    chain = directories.OpenedDirectoryChain(bindings)
    chain.revalidate()
    assert visited == [10, 11]

    closed: list[int] = []

    def close_descriptor(descriptor: int) -> None:
        """记录唯一描述符，并模拟其中一次关闭失败。"""

        closed.append(descriptor)
        if descriptor == 11:
            raise OSError("synthetic close failure")

    monkeypatch.setattr(os, "close", close_descriptor)
    directories.close_unique_fds((10, 11, 10))
    assert closed == [10, 11]


def test_posix_capability_helpers_fail_closed_when_primitives_are_missing(
    monkeypatch: MonkeyPatch,
) -> None:
    """POSIX 平台声明、有效 UID 及 fd owner/mode 原语必须成套可用。

    参数:
        monkeypatch（MonkeyPatch）表示跨平台注入完整能力与逐项缺失。
    """

    owner_calls: list[tuple[int, int, int]] = []
    mode_calls: list[tuple[int, int]] = []
    required_capabilities: dict[str, object] = {
        "O_DIRECTORY": 1,
        "O_NOFOLLOW": 2,
        "O_CLOEXEC": 4,
        "geteuid": lambda: 7,
        "fchown": lambda descriptor, uid, gid: owner_calls.append((descriptor, uid, gid)),
        "fchmod": lambda descriptor, mode: mode_calls.append((descriptor, mode)),
    }
    monkeypatch.setattr(os, "name", "posix")
    for name, value in required_capabilities.items():
        monkeypatch.setattr(os, name, value, raising=False)
    monkeypatch.setattr(os, "supports_dir_fd", {os.open, os.stat, os.mkdir})
    monkeypatch.setattr(os, "supports_follow_symlinks", {os.stat})

    directories.require_posix_directory_fd_support()
    volume_layout._require_runtime_volume_initialization_support()
    assert directories.effective_uid() == 7
    volume_layout._change_fd_owner(17, 7, 8)
    volume_layout._change_fd_mode(17, 0o640)
    assert owner_calls == [(17, 7, 8)]
    assert mode_calls == [(17, 0o640)]

    monkeypatch.delattr(os, "geteuid")
    with pytest.raises(RuntimeVolumeLayoutError, match="安全目录文件描述符"):
        directories.require_posix_directory_fd_support()
    with pytest.raises(RuntimeVolumeLayoutError, match="有效 UID"):
        directories.effective_uid()

    monkeypatch.setattr(os, "fchown", None)
    with pytest.raises(RuntimeVolumeLayoutError, match="所有权设置能力"):
        volume_layout._change_fd_owner(17, 7, 8)
    monkeypatch.setattr(os, "fchmod", None)
    with pytest.raises(RuntimeVolumeLayoutError, match="权限设置能力"):
        volume_layout._change_fd_mode(17, 0o640)


def test_absolute_directory_path_validation_is_platform_neutral(
    monkeypatch: MonkeyPatch,
) -> None:
    """绝对目录解析合同必须拒绝根、相对路径与非路径对象。

    参数:
        monkeypatch（MonkeyPatch）表示在 Windows 测试进程中注入 POSIX 路径语义。
    """

    monkeypatch.setattr(directories, "Path", PurePosixPath)
    monkeypatch.setattr(os, "sep", "/")
    monkeypatch.setattr(os.path, "normpath", lambda value: value)
    valid = PurePosixPath("/srv/lyraflock/instance")

    assert (
        os.fspath(
            directories.validate_absolute_directory_path(
                # 故障注入替身：在 Windows 进程中以 PurePosixPath 模拟生产 POSIX Path 实例。
                cast(Path, valid),
                field="实例根",
            )
        )
        == os.fspath(valid)
    )
    # 负向类型测试：聚合非路径对象、文件系统根和相对路径以验证闭集拒绝合同。
    invalid_paths = cast(
        tuple[Path, ...],
        (
            object(),
            PurePosixPath("/"),
            PurePosixPath("relative/path"),
        ),
    )
    for invalid in invalid_paths:
        with pytest.raises(RuntimeVolumeLayoutError, match="绝对规范路径"):
            directories.validate_absolute_directory_path(invalid, field="实例根")


def test_instance_operation_lock_revalidates_identity_and_closes_probe_fd(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
) -> None:
    """实例锁能力必须匹配当前实例 inode，并关闭只用于绑定复核的描述符。

    参数:
        tmp_path（Path）表示不触碰文件系统的合成实例根。
        monkeypatch（MonkeyPatch）表示注入 POSIX 身份、锁模块和描述符元数据。
    """

    held_metadata = SimpleNamespace(st_dev=11, st_ino=13)
    expected_metadata = SimpleNamespace(st_dev=11, st_ino=13)
    closed: list[int] = []
    acquired: list[tuple[int, security.OperationLockMode]] = []
    monkeypatch.setattr(security, "require_posix_directory_fd_support", lambda: None)
    monkeypatch.setattr(security, "effective_uid", lambda: 7)
    monkeypatch.setattr(security, "_FCNTL", _RecordingFcntl())
    monkeypatch.setattr(
        os,
        "fstat",
        lambda descriptor: held_metadata if descriptor == 17 else expected_metadata,
    )
    monkeypatch.setattr(security, "validate_runtime_lock_descriptor", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        security,
        "_open_existing_runtime_lock_file",
        lambda *_args, **_kwargs: 29,
    )
    monkeypatch.setattr(
        security,
        "_acquire_operation_lock_fd",
        lambda descriptor, mode: acquired.append((descriptor, mode)),
    )
    monkeypatch.setattr(os, "close", lambda descriptor: closed.append(descriptor))

    security._validate_instance_operation_lock_descriptor(
        tmp_path,
        17,
        expected_effective_uid=7,
        lock_owner_uid=7,
        lock_owner_gid=8,
    )

    assert acquired == [(17, security.OperationLockMode.EXCLUSIVE_MAINTENANCE)]
    assert closed == [29]

    mismatched = SimpleNamespace(st_dev=11, st_ino=14)
    monkeypatch.setattr(
        os,
        "fstat",
        lambda descriptor: held_metadata if descriptor == 17 else mismatched,
    )
    with pytest.raises(RuntimeVolumeLayoutError, match="未绑定当前稳定实例"):
        security._validate_instance_operation_lock_descriptor(
            tmp_path,
            17,
            expected_effective_uid=7,
        )

    def reject_held_lock(*_args: object, **_kwargs: object) -> None:
        """模拟主描述符在探测描述符打开前未通过安全属性校验。"""

        raise RuntimeVolumeLayoutError("synthetic held lock failure")

    monkeypatch.setattr(
        security,
        "validate_runtime_lock_descriptor",
        reject_held_lock,
    )
    with pytest.raises(RuntimeVolumeLayoutError, match="synthetic held lock"):
        security._validate_instance_operation_lock_descriptor(
            tmp_path,
            17,
            expected_effective_uid=7,
        )


def test_instance_operation_lock_rejects_each_precondition(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
) -> None:
    """实例锁在读取文件系统前拒绝身份、描述符、平台和锁模块缺失。

    参数:
        tmp_path（Path）表示不触碰文件系统的合成实例根。
        monkeypatch（MonkeyPatch）表示逐项注入前置条件。
    """

    monkeypatch.setattr(security, "require_posix_directory_fd_support", lambda: None)
    monkeypatch.setattr(security, "effective_uid", lambda: 9)
    with pytest.raises(RuntimeVolumeLayoutError, match="调用身份"):
        security._validate_instance_operation_lock_descriptor(
            tmp_path,
            17,
            expected_effective_uid=7,
        )

    monkeypatch.setattr(security, "effective_uid", lambda: 7)
    monkeypatch.setattr(security, "_FCNTL", _RecordingFcntl())
    for descriptor in (True, -1):
        with pytest.raises(RuntimeVolumeLayoutError, match="描述符非法"):
            security._validate_instance_operation_lock_descriptor(
                tmp_path,
                descriptor,
                expected_effective_uid=7,
            )

    def reject_platform() -> None:
        """模拟正式环境缺少安全 POSIX 目录描述符能力。"""

        raise RuntimeVolumeLayoutError("运行目录合同只支持 Linux/POSIX 平台")

    monkeypatch.setattr(security, "require_posix_directory_fd_support", reject_platform)
    with pytest.raises(RuntimeVolumeLayoutError, match="Linux/POSIX"):
        security._validate_instance_operation_lock_descriptor(
            tmp_path,
            17,
            expected_effective_uid=7,
        )

    monkeypatch.setattr(security, "require_posix_directory_fd_support", lambda: None)
    monkeypatch.setattr(security, "_FCNTL", None)
    with pytest.raises(RuntimeVolumeLayoutError, match="缺少文件锁模块"):
        security._validate_instance_operation_lock_descriptor(
            tmp_path,
            17,
            expected_effective_uid=7,
        )


def test_bound_operation_lock_revalidates_before_and_after_yield(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
) -> None:
    """容器 bind 锁必须在让出执行权前后复核父链、文件绑定和租约。

    参数:
        tmp_path（Path）表示合成的绝对锁路径。
        monkeypatch（MonkeyPatch）表示注入跨平台安全打开原语和调用记录。
    """

    lock_file = tmp_path / "operation.lock"
    events: list[str] = []
    parent_chain = SimpleNamespace(
        target_fd=11,
        revalidate=lambda: events.append("revalidate"),
        close=lambda: events.append("close-chain"),
    )
    monkeypatch.setattr(os, "O_NOFOLLOW", 0x100000, raising=False)
    monkeypatch.setattr(os, "O_CLOEXEC", 0x200000, raising=False)
    monkeypatch.setattr(os, "O_NONBLOCK", 0x400000, raising=False)
    monkeypatch.setattr(security, "require_posix_directory_fd_support", lambda: None)
    monkeypatch.setattr(security, "effective_uid", lambda: 7)
    monkeypatch.setattr(security, "_FCNTL", _RecordingFcntl())
    monkeypatch.setattr(
        security,
        "validate_absolute_directory_path",
        lambda path, **_kwargs: path,
    )
    monkeypatch.setattr(
        security,
        "open_absolute_directory_chain",
        lambda *_args, **_kwargs: parent_chain,
    )
    monkeypatch.setattr(
        security,
        "validate_parent_directory_chain",
        lambda *_args, **_kwargs: events.append("validate-parent"),
    )
    monkeypatch.setattr(
        security,
        "_validate_lock_mount_parent",
        lambda *_args, **_kwargs: events.append("validate-mount"),
    )
    monkeypatch.setattr(os, "open", lambda *_args, **_kwargs: 23)
    monkeypatch.setattr(
        security,
        "_validate_bound_operation_lock",
        lambda *_args, **_kwargs: events.append("validate-bound"),
    )
    monkeypatch.setattr(
        security,
        "_acquire_operation_lock_fd",
        lambda *_args, **_kwargs: events.append("acquire"),
    )
    monkeypatch.setattr(os, "close", lambda _descriptor: events.append("close-lock"))

    with security.hold_bound_operation_lock(
        lock_file,
        mode=security.OperationLockMode.SHARED_RUNTIME,
        expected_effective_uid=7,
    ):
        events.append("yield")

    assert events == [
        "validate-parent",
        "validate-mount",
        "validate-bound",
        "acquire",
        "yield",
        "revalidate",
        "validate-parent",
        "validate-mount",
        "validate-bound",
        "acquire",
        "close-lock",
        "close-chain",
    ]


def test_bound_operation_lock_rejects_identity_and_noncanonical_name(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
) -> None:
    """容器 bind 锁不得接受错误运行 UID 或父目录不一致的候选路径。

    参数:
        tmp_path（Path）表示合成锁路径与替代父目录。
        monkeypatch（MonkeyPatch）表示注入身份和规范路径结果。
    """

    lock_file = tmp_path / "operation.lock"
    monkeypatch.setattr(security, "require_posix_directory_fd_support", lambda: None)
    monkeypatch.setattr(security, "effective_uid", lambda: 9)
    monkeypatch.setattr(security, "_FCNTL", _RecordingFcntl())
    with (
        pytest.raises(RuntimeVolumeLayoutError, match="调用身份"),
        security.hold_bound_operation_lock(
            lock_file,
            mode=security.OperationLockMode.SHARED_RUNTIME,
            expected_effective_uid=7,
        ),
    ):
        raise AssertionError("错误身份不得进入持锁区")

    monkeypatch.setattr(security, "effective_uid", lambda: 7)
    monkeypatch.setattr(
        security,
        "validate_absolute_directory_path",
        lambda _path, **_kwargs: tmp_path / "different",
    )
    with (
        pytest.raises(RuntimeVolumeLayoutError, match="绝对规范路径"),
        security.hold_bound_operation_lock(
            lock_file,
            mode=security.OperationLockMode.SHARED_RUNTIME,
            expected_effective_uid=7,
        ),
    ):
        raise AssertionError("非规范锁路径不得进入持锁区")

    events: list[str] = []
    parent_chain = SimpleNamespace(
        target_fd=11,
        close=lambda: events.append("close-chain"),
    )
    monkeypatch.setattr(
        security,
        "validate_absolute_directory_path",
        lambda path, **_kwargs: path,
    )
    monkeypatch.setattr(
        security,
        "open_absolute_directory_chain",
        lambda *_args, **_kwargs: parent_chain,
    )

    def reject_parent(*_args: object, **_kwargs: object) -> None:
        """模拟锁文件打开前父目录安全校验失败。"""

        raise RuntimeVolumeLayoutError("synthetic parent failure")

    monkeypatch.setattr(
        security,
        "validate_parent_directory_chain",
        reject_parent,
    )
    with (
        pytest.raises(RuntimeVolumeLayoutError, match="synthetic parent"),
        security.hold_bound_operation_lock(
            lock_file,
            mode=security.OperationLockMode.SHARED_RUNTIME,
            expected_effective_uid=7,
        ),
    ):
        raise AssertionError("父目录失败不得进入持锁区")
    assert events == ["close-chain"]


def test_operation_lock_initializer_handles_created_existing_and_root_gate(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
) -> None:
    """锁初始化只修改本轮新建文件，既有文件只验证，生产路径强制 root。

    参数:
        tmp_path（Path）表示不触碰真实控制目录的实例根。
        monkeypatch（MonkeyPatch）表示注入文件打开、owner/mode 与关闭记录。
    """

    monkeypatch.setattr(volume_layout, "_require_runtime_volume_initialization_support", lambda: None)
    monkeypatch.setattr(volume_layout, "effective_uid", lambda: 7)
    with pytest.raises(RuntimeVolumeLayoutError, match="必须由 root"):
        volume_layout.initialize_operation_lock_file(tmp_path)

    events: list[str] = []
    monkeypatch.setattr(volume_layout, "effective_uid", lambda: 0)
    monkeypatch.setattr(
        volume_layout,
        "_open_or_create_runtime_lock_file",
        lambda *_args, **_kwargs: (17, True),
    )
    monkeypatch.setattr(
        volume_layout,
        "_change_fd_owner",
        lambda *_args: events.append("owner"),
    )
    monkeypatch.setattr(
        volume_layout,
        "_change_fd_mode",
        lambda *_args: events.append("mode"),
    )
    monkeypatch.setattr(os, "fsync", lambda _descriptor: events.append("fsync"))
    monkeypatch.setattr(
        security,
        "validate_runtime_lock_descriptor",
        lambda *_args, **_kwargs: events.append("validate"),
    )
    monkeypatch.setattr(os, "close", lambda _descriptor: events.append("close"))

    volume_layout.initialize_operation_lock_file(tmp_path)
    assert events == ["owner", "mode", "fsync", "validate", "close"]

    events.clear()
    monkeypatch.setattr(
        volume_layout,
        "_open_or_create_runtime_lock_file",
        lambda *_args, **_kwargs: (17, False),
    )
    volume_layout.initialize_operation_lock_file(tmp_path)
    assert events == ["validate", "close"]


def test_source_and_instance_roots_compare_physical_ancestor_identities(
    monkeypatch: MonkeyPatch,
) -> None:
    """源码根与实例根可共享文件系统根，但任一目标成为另一目标祖先时必须拒绝。

    参数:
        monkeypatch（MonkeyPatch）表示按描述符注入稳定设备号与 inode。
    """

    root = directories.DirectoryBinding(10, None, None, "文件系统根")
    source = directories.DirectoryBinding(11, 10, "source", "源码根")
    instance = directories.DirectoryBinding(12, 10, "instance", "实例根")
    metadata = {
        10: SimpleNamespace(st_dev=1, st_ino=1),
        11: SimpleNamespace(st_dev=1, st_ino=2),
        12: SimpleNamespace(st_dev=1, st_ino=3),
    }
    monkeypatch.setattr(os, "fstat", lambda descriptor: metadata[descriptor])
    source_chain = directories.OpenedDirectoryChain([root, source])
    independent_instance_chain = directories.OpenedDirectoryChain([root, instance])

    volume_layout._validate_independent_root_chains(
        source_chain,
        independent_instance_chain,
    )

    contained_instance_chain = directories.OpenedDirectoryChain(
        [root, source, instance]
    )
    with pytest.raises(RuntimeVolumeLayoutError, match="互不包含"):
        volume_layout._validate_independent_root_chains(
            source_chain,
            contained_instance_chain,
        )


def test_bound_operation_lock_compares_open_descriptor_with_mount_name(
    monkeypatch: MonkeyPatch,
) -> None:
    """bind 锁的开放描述符必须持续对应父目录中的同一普通文件 inode。

    参数:
        monkeypatch（MonkeyPatch）表示注入锁属性验证与路径元数据。
    """

    descriptor_metadata = SimpleNamespace(
        st_mode=stat.S_IFREG | 0o640,
        st_dev=1,
        st_ino=2,
    )
    monkeypatch.setattr(
        security,
        "validate_runtime_lock_descriptor",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(os, "fstat", lambda _descriptor: descriptor_metadata)
    monkeypatch.setattr(
        os,
        "stat",
        lambda *_args, **_kwargs: SimpleNamespace(
            st_mode=stat.S_IFREG | 0o640,
            st_dev=1,
            st_ino=2,
        ),
    )

    security._validate_bound_operation_lock(
        17,
        parent_descriptor=11,
        entry_name="operation.lock",
        owner_uid=0,
        owner_gid=8,
    )

    monkeypatch.setattr(
        os,
        "stat",
        lambda *_args, **_kwargs: SimpleNamespace(
            st_mode=stat.S_IFREG | 0o640,
            st_dev=1,
            st_ino=3,
        ),
    )
    with pytest.raises(RuntimeVolumeLayoutError, match="被替换或改为链接"):
        security._validate_bound_operation_lock(
            17,
            parent_descriptor=11,
            entry_name="operation.lock",
            owner_uid=0,
            owner_gid=8,
        )


def test_operation_lock_open_separates_root_creation_from_runtime_read_only(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
) -> None:
    """operations 独占创建与正式运行只读打开必须由两个能力边界分别承担。

    参数:
        tmp_path（Path）表示不触碰真实控制目录的实例根。
        monkeypatch（MonkeyPatch）表示注入目录链、打开结果和关闭记录。
    """

    events: list[str] = []
    chain = SimpleNamespace(
        target_fd=11,
        close=lambda: events.append("close-root"),
    )
    monkeypatch.setattr(os, "O_NOFOLLOW", 0x100000, raising=False)
    monkeypatch.setattr(os, "O_CLOEXEC", 0x200000, raising=False)
    monkeypatch.setattr(os, "O_NONBLOCK", 0x400000, raising=False)
    monkeypatch.setattr(volume_layout, "open_instance_root", lambda *_args, **_kwargs: chain)
    monkeypatch.setattr(volume_layout, "open_child_directory", lambda *_args: 12)
    monkeypatch.setattr(
        volume_layout,
        "validate_directory_fd",
        lambda *_args, **_kwargs: events.append("validate-control"),
    )
    monkeypatch.setattr(os, "fsync", lambda descriptor: events.append(f"fsync-{descriptor}"))
    monkeypatch.setattr(os, "close", lambda descriptor: events.append(f"close-{descriptor}"))

    monkeypatch.setattr(os, "open", lambda *_args, **_kwargs: 17)
    assert volume_layout._open_or_create_runtime_lock_file(
        tmp_path,
        control_owner_uid=0,
        control_owner_gid=0,
    ) == (17, True)
    assert "fsync-12" in events

    attempts = iter((FileExistsError("occupied"), 18))

    def open_existing(*_args: object, **_kwargs: object) -> int:
        """先模拟独占创建冲突，再打开既有锁文件。"""

        outcome = next(attempts)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    monkeypatch.setattr(os, "open", open_existing)
    assert volume_layout._open_or_create_runtime_lock_file(
        tmp_path,
        control_owner_uid=0,
        control_owner_gid=0,
    ) == (18, False)
    assert events.count("close-12") == 2
    assert events.count("close-root") == 2

    events.clear()
    monkeypatch.setattr(security, "open_instance_root", lambda *_args, **_kwargs: chain)
    monkeypatch.setattr(security, "open_child_directory", lambda *_args: 12)
    monkeypatch.setattr(security, "validate_directory_fd", lambda *_args, **_kwargs: None)
    open_flags: list[int] = []

    def open_read_only(_name: str, flags: int, **_kwargs: object) -> int:
        """记录正式运行打开锁文件使用的只读标志。"""

        open_flags.append(flags)
        return 19

    monkeypatch.setattr(os, "open", open_read_only)
    assert security._open_existing_runtime_lock_file(
        tmp_path,
        control_owner_uid=0,
        control_owner_gid=0,
    ) == 19
    assert open_flags == [os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK]
    assert open_flags[0] & (os.O_CREAT | os.O_EXCL | os.O_RDWR) == 0
    assert events == ["close-12", "close-root"]


def test_operation_lock_open_closes_no_unacquired_directory_on_root_failure(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
) -> None:
    """实例根打开失败时应转换为稳定错误，且不得关闭从未取得的目录描述符。

    参数:
        tmp_path（Path）表示合成实例根。
        monkeypatch（MonkeyPatch）表示在根链建立前注入操作系统失败。
    """

    closed: list[int] = []

    def fail_root(*_args: object, **_kwargs: object) -> directories.OpenedDirectoryChain:
        """模拟实例根安全打开失败。"""

        raise OSError("synthetic root failure")

    monkeypatch.setattr(security, "open_instance_root", fail_root)
    monkeypatch.setattr(os, "close", lambda descriptor: closed.append(descriptor))
    with pytest.raises(RuntimeVolumeLayoutError, match="缺失或无法安全打开"):
        security._open_existing_runtime_lock_file(
            tmp_path,
            control_owner_uid=0,
            control_owner_gid=0,
        )

    assert closed == []
