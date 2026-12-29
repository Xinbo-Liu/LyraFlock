"""验证工作容器运行绑定只从稳定的单链接句柄读取。"""

from __future__ import annotations

import os
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_contracts.knowledge.primitives import KnowledgeContractError
from host_filesystem import trusted_posix_path as trusted_path
from knowledge_base.adapters.filesystem import worker_runtime_binding_file as runtime_file


@pytest.mark.skipif(os.name != "posix", reason="POSIX 状态变更时间参与稳定文件身份比较")
def test_reader_rejects_same_inode_changed_during_read(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同一 inode 在读取期间修改元数据时间也必须失败关闭。"""

    payload = b'{"schema_version":1}'
    before = SimpleNamespace(
        st_dev=7,
        st_ino=11,
        st_mode=stat.S_IFREG | 0o400,
        st_nlink=1,
        st_uid=10020,
        st_gid=10020,
        st_size=len(payload),
        st_mtime_ns=101,
        st_ctime_ns=202,
    )
    after = SimpleNamespace(**vars(before))
    after.st_ctime_ns += 1
    snapshots = iter((before, after))
    reads = iter((payload, b""))
    closed: list[int] = []
    fake_os = SimpleNamespace(
        name="posix",
        O_RDONLY=0,
        O_CLOEXEC=0x1,
        O_NOFOLLOW=0x2,
        O_NONBLOCK=0x4,
        path=SimpleNamespace(
            samestat=lambda left, right: (left.st_dev, left.st_ino) == (right.st_dev, right.st_ino)
        ),
        open=lambda *_args, **_kwargs: 73,
        fstat=lambda _descriptor: next(snapshots),
        stat=lambda *_args, **_kwargs: before,
        read=lambda _descriptor, _length: next(reads),
        close=closed.append,
    )
    monkeypatch.setattr(runtime_file, "os", fake_os)

    with pytest.raises(KnowledgeContractError, match="运行绑定不可用"):
        runtime_file.read_worker_runtime_binding_file_v1(tmp_path / "binding.json")

    assert closed == [73]


@pytest.mark.parametrize("error_type", (FileNotFoundError, PermissionError))
def test_reader_maps_open_failures_to_contract_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    error_type: type[OSError],
) -> None:
    """打开失败也必须通过运行绑定领域错误返回，不泄露原始系统异常。"""

    def fail_open(*_args: object, **_kwargs: object) -> int:
        """在句柄所有权取得之前模拟文件不可读。"""

        raise error_type("private binding path")

    fake_os = SimpleNamespace(
        name="posix",
        O_RDONLY=0,
        O_CLOEXEC=0x1,
        O_NOFOLLOW=0x2,
        O_NONBLOCK=0x4,
        open=fail_open,
    )
    monkeypatch.setattr(runtime_file, "os", fake_os)

    with pytest.raises(KnowledgeContractError, match="运行绑定不可用"):
        runtime_file.read_worker_runtime_binding_file_v1(tmp_path / "binding.json")


@pytest.mark.skipif(os.name != "posix", reason="FIFO 需要 POSIX 文件系统")
def test_reader_rejects_fifo_without_waiting_for_a_writer(tmp_path: Path) -> None:
    """真实 FIFO 不得在文件类型校验前阻塞；子进程超时保护测试本身。"""

    path = tmp_path / "binding.json"
    os.mkfifo(path, mode=0o400)
    completed = subprocess.run(
        [
            sys.executable,
            "-S",
            "-c",
            "import sys\n"
            "assert sys.flags.no_site\n"
            "from pathlib import Path\n"
            "from knowledge_base.adapters.filesystem.worker_runtime_binding_file "
            "import read_worker_runtime_binding_file_v1\n"
            "from agent_contracts.knowledge.primitives import KnowledgeContractError\n"
            "try:\n"
            "    read_worker_runtime_binding_file_v1(Path(sys.argv[1]))\n"
            "except KnowledgeContractError:\n"
            "    sys.exit(0)\n"
            "sys.exit(1)\n",
            str(path),
        ],
        env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr


@pytest.mark.parametrize(
    "mutation",
    ("none", "name", "mode", "owner", "links", "growth", "truncation"),
)
def test_reader_checks_complete_snapshot_and_name_before_returning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mutation: str,
) -> None:
    """仅稳定普通文件可返回；名字、权限、链接与内容漂移均失败并关闭句柄。"""

    payload = b'{"schema_version":1}'
    before = SimpleNamespace(
        st_dev=7,
        st_ino=11,
        st_mode=stat.S_IFREG | 0o400,
        st_nlink=1,
        st_uid=10020,
        st_gid=10020,
        st_size=len(payload),
        st_mtime_ns=101,
        st_ctime_ns=202,
    )
    after = SimpleNamespace(**vars(before))
    named_after = SimpleNamespace(**vars(before))
    if mutation == "name":
        named_after.st_ino += 1
    elif mutation == "mode":
        after.st_mode = stat.S_IFREG | 0o600
    elif mutation == "owner":
        after.st_uid += 1
    elif mutation == "links":
        after.st_nlink += 1
    snapshots = iter((before, after))
    names = iter((before, named_after))
    reads = iter((b"" if mutation == "truncation" else payload, b"!" if mutation == "growth" else b""))
    closed: list[int] = []
    flags_seen: list[int] = []

    def open_binding(_path: Path, flags: int) -> int:
        """记录唯一打开动作采用的安全标志。"""

        flags_seen.append(flags)
        return 73

    fake_os = SimpleNamespace(
        name="posix",
        O_RDONLY=0,
        O_CLOEXEC=0x1,
        O_NOFOLLOW=0x2,
        O_NONBLOCK=0x4,
        path=SimpleNamespace(
            samestat=lambda left, right: (left.st_dev, left.st_ino) == (right.st_dev, right.st_ino)
        ),
        open=open_binding,
        fstat=lambda _descriptor: next(snapshots),
        stat=lambda *_args, **_kwargs: next(names),
        read=lambda _descriptor, _length: next(reads),
        close=closed.append,
    )
    monkeypatch.setattr(runtime_file, "os", fake_os)

    if mutation == "none":
        assert runtime_file.read_worker_runtime_binding_file_v1(tmp_path / "binding.json") == payload
        assert flags_seen == [fake_os.O_CLOEXEC | fake_os.O_NOFOLLOW | fake_os.O_NONBLOCK]
    else:
        with pytest.raises(KnowledgeContractError, match="运行绑定不可用"):
            runtime_file.read_worker_runtime_binding_file_v1(tmp_path / "binding.json")
    assert closed == [73]


@pytest.mark.skipif(os.name != "posix", reason="FIFO 需要 POSIX 文件系统")
def test_trusted_root_binding_leaf_rejects_fifo_without_waiting_for_a_writer(tmp_path: Path) -> None:
    """root 绑定叶文件的共享打开原语同样必须在真实 FIFO 上立即拒绝。"""

    path = tmp_path / "root-binding.json"
    os.mkfifo(path, mode=0o400)
    completed = subprocess.run(
        [
            sys.executable,
            "-S",
            "-c",
            "import os, sys\n"
            "assert sys.flags.no_site\n"
            "from pathlib import Path\n"
            "from host_filesystem import trusted_posix_path as source\n"
            "path = Path(sys.argv[1])\n"
            "parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)\n"
            "try:\n"
            "    try:\n"
            "        descriptor, _ = source._open_regular_at_v1(\n"
            "            parent, path.name, mode=0o400, maximum_bytes=65536, exact_mode=True)\n"
            "    except OSError:\n"
            "        sys.exit(0)\n"
            "    os.close(descriptor)\n"
            "    sys.exit(1)\n"
            "finally:\n"
            "    os.close(parent)\n",
            str(path),
        ],
        env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr


@pytest.mark.parametrize("file_type", (stat.S_IFREG, stat.S_IFIFO, stat.S_IFLNK, stat.S_IFDIR))
def test_trusted_root_binding_leaf_preserves_type_and_descriptor_ownership(
    monkeypatch: pytest.MonkeyPatch,
    file_type: int,
) -> None:
    """非阻塞打开不放宽普通文件身份规则；失败回收句柄，成功才转交所有权。"""

    snapshot = os.stat_result((file_type | 0o400, 11, 7, 1, 0, 0, 3, 0, 0, 0))
    opened_flags: list[int] = []
    closed: list[int] = []

    def open_leaf(_leaf: str, flags: int, *, dir_fd: int) -> int:
        """记录受控父目录内唯一叶文件打开的标志和父句柄。"""

        assert dir_fd == 19
        opened_flags.append(flags)
        return 73

    fake_os = SimpleNamespace(
        O_RDONLY=0,
        O_CLOEXEC=0x1,
        O_NOFOLLOW=0x2,
        O_NONBLOCK=0x4,
        open=open_leaf,
        stat=lambda *_args, **_kwargs: snapshot,
        fstat=lambda _descriptor: snapshot,
        close=closed.append,
        path=SimpleNamespace(samestat=lambda left, right: (left.st_dev, left.st_ino) == (right.st_dev, right.st_ino)),
    )
    monkeypatch.setattr(trusted_path, "os", fake_os)

    if file_type == stat.S_IFREG:
        descriptor, observed = trusted_path._open_regular_at_v1(
            19, "binding.json", mode=0o400, maximum_bytes=65536, exact_mode=True
        )
        assert (descriptor, observed) == (73, snapshot)
        assert opened_flags == [fake_os.O_CLOEXEC | fake_os.O_NOFOLLOW | fake_os.O_NONBLOCK]
        assert closed == []
    else:
        with pytest.raises(OSError, match="固定 root 文件身份无效"):
            trusted_path._open_regular_at_v1(19, "binding.json", mode=0o400, maximum_bytes=65536, exact_mode=True)
        assert closed == [73]
