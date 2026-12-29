"""验证 ClamAV 固定特征源只有一条稳定观察路径。"""

from __future__ import annotations

import os
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_contracts.deployment.clamav import CLAMAV_SIGNATURE_MEMBER_NAMES_V1
from knowledge_base.adapters.document_processing import _clamav_signature_source as signature_source


def _stat_result(*, mode: int, inode: int, size: int = 0) -> os.stat_result:
    return os.stat_result((mode, inode, 7, 1, 0, 0, size, 0, 0, 0))


def test_observation_uses_one_stable_directory_handle_and_exact_members(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """固定目录前后身份与三成员句柄身份一致时才返回容量。"""

    directory = _stat_result(mode=stat.S_IFDIR | 0o755, inode=11)
    members = {
        name: _stat_result(mode=stat.S_IFREG | 0o444, inode=20 + index, size=index)
        for index, name in enumerate(CLAMAV_SIGNATURE_MEMBER_NAMES_V1, start=1)
    }
    descriptors = {100 + index: members[name] for index, name in enumerate(members, start=1)}
    opened_members: list[str] = []
    closed: list[int] = []
    # 故障注入替身：用可替换 OS 边界模拟签名源的主机状态。
    signature_os = SimpleNamespace(**vars(os))
    monkeypatch.setattr(signature_source, "os", signature_os)

    def open_file(
        path: str | bytes | Path,
        _flags: int,
        _mode: int = 0o777,
        *,
        dir_fd: int | None = None,
    ) -> int:
        if dir_fd is None:
            assert path == signature_source.CLAMAV_SIGNATURE_SOURCE_PATH_V1
            return 100
        assert dir_fd == 100 and isinstance(path, str) and path in members
        opened_members.append(path)
        return 101 + tuple(members).index(path)

    monkeypatch.setattr(signature_os, "O_DIRECTORY", 0, raising=False)
    monkeypatch.setattr(signature_os, "O_CLOEXEC", 0, raising=False)
    monkeypatch.setattr(signature_os, "O_NOFOLLOW", 0, raising=False)
    monkeypatch.setattr(signature_os, "O_NONBLOCK", 0, raising=False)
    monkeypatch.setattr(signature_os, "open", open_file)
    monkeypatch.setattr(
        signature_os,
        "fstat",
        lambda descriptor: directory if descriptor == 100 else descriptors[descriptor],
    )
    monkeypatch.setattr(
        signature_os,
        "listdir",
        lambda descriptor: list(CLAMAV_SIGNATURE_MEMBER_NAMES_V1) if descriptor == 100 else [],
    )
    monkeypatch.setattr(
        signature_os,
        "stat",
        lambda name, *, dir_fd=None, follow_symlinks: (
            directory
            if dir_fd is None and name == signature_source.CLAMAV_SIGNATURE_SOURCE_PATH_V1 and follow_symlinks is False
            else members[name] if dir_fd == 100 and follow_symlinks is False else None
        ),
    )
    monkeypatch.setattr(signature_os, "close", closed.append)

    observed = signature_source.observe_clamav_signature_source_v1()

    assert opened_members == list(CLAMAV_SIGNATURE_MEMBER_NAMES_V1)
    assert [info.st_size for _, info in observed.files] == [1, 2, 3]
    assert closed == [101, 102, 103, 100]


def test_unchanged_check_rejects_a_member_snapshot_change(monkeypatch: pytest.MonkeyPatch) -> None:
    """同名文件原地变化也不能通过二次稳定性检查。"""

    directory = _stat_result(mode=stat.S_IFDIR | 0o755, inode=11)
    first = _stat_result(mode=stat.S_IFREG | 0o444, inode=21, size=1)
    changed = _stat_result(mode=stat.S_IFREG | 0o444, inode=21, size=2)
    remaining = (
        ("daily.cvd", _stat_result(mode=stat.S_IFREG | 0o444, inode=22, size=2)),
        ("main.cvd", _stat_result(mode=stat.S_IFREG | 0o444, inode=23, size=3)),
    )
    expected = signature_source.ClamavSignatureSourceSnapshotV1(
        directory,
        (("bytecode.cvd", first), *remaining),
    )
    current = signature_source.ClamavSignatureSourceSnapshotV1(
        directory,
        (("bytecode.cvd", changed), *remaining),
    )
    monkeypatch.setattr(signature_source, "observe_clamav_signature_source_v1", lambda: current)

    with pytest.raises(OSError, match="signature source changed"):
        signature_source.require_clamav_signature_source_unchanged_v1(expected)


@pytest.mark.skipif(os.name != "posix", reason="FIFO 需要 POSIX 文件系统")
def test_signature_observation_rejects_fifo_without_waiting_for_a_writer(tmp_path: Path) -> None:
    """仅注入目录 owner 视图，使用真实 FIFO 验证观察入口不等待写端。"""

    completed = subprocess.run(
        [
            sys.executable,
            "-S",
            "-c",
            "import os, stat, sys\n"
            "assert sys.flags.no_site\n"
            "from pathlib import Path\n"
            "from types import SimpleNamespace\n"
            "import knowledge_base.adapters.document_processing._clamav_signature_source as source\n"
            "from agent_contracts.deployment.clamav import CLAMAV_SIGNATURE_MEMBER_NAMES_V1\n"
            "root = Path(sys.argv[1])\n"
            "for index, name in enumerate(CLAMAV_SIGNATURE_MEMBER_NAMES_V1):\n"
            "    path = root / name\n"
            "    if index == 0:\n"
            "        os.mkfifo(path, 0o444)\n"
            "    else:\n"
            "        path.write_bytes(b'signature')\n"
            "        path.chmod(0o444)\n"
            "native_fstat = os.fstat\n"
            "def directory_owner_view(fd):\n"
            "    value = native_fstat(fd)\n"
            "    if stat.S_ISDIR(value.st_mode):\n"
            "        fields = list(value)\n"
            "        fields[4:6] = [0, 0]\n"
            "        return os.stat_result(fields)\n"
            "    return value\n"
            "source.os = SimpleNamespace(**{**vars(os), 'fstat': directory_owner_view})\n"
            "source.CLAMAV_SIGNATURE_SOURCE_PATH_V1 = root\n"
            "try:\n"
            "    source.observe_clamav_signature_source_v1()\n"
            "except OSError:\n"
            "    sys.exit(0)\n"
            "sys.exit(1)\n",
            str(tmp_path),
        ],
        env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
