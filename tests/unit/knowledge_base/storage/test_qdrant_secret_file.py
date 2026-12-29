"""验证 Qdrant 固定凭据文件读取不会阻塞于特殊文件，且仍严格维护身份与句柄所有权。"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from knowledge_base.adapters.qdrant import protocol as qdrant_protocol
from knowledge_base.adapters.qdrant.protocol import (
    QdrantCredentialError,
)

pytestmark = pytest.mark.skipif(os.name != "posix", reason="固定凭据文件安全读取需要 POSIX")


def test_public_secret_loader_rejects_real_fifo_without_waiting_for_writer(tmp_path: Path) -> None:
    """公开凭据入口必须立即拒绝真实 FIFO；子进程超时限制阻塞用例的执行时间。"""

    path = tmp_path / "writer-credential"
    os.mkfifo(path, mode=0o400)
    completed = subprocess.run(
        [
            sys.executable,
            "-S",
            "-c",
            "import sys\n"
            "assert sys.flags.no_site\n"
            "from pathlib import Path\n"
            "from datetime import UTC, datetime\n"
            "from knowledge_base.adapters.qdrant import protocol\n"
            "from knowledge_base.adapters.qdrant.protocol import QdrantCredentialError\n"
            "protocol._FIXED_SECRET_PATH = Path(sys.argv[1])\n"
            "try:\n"
            "    protocol.load_fixed_qdrant_writer_jwt_v1(\n"
            "        attempt_ref='test-attempt', collection_ref='test-collection',\n"
            "        writer_credential_ref='test-credential', credential_collection_ref='test-control',\n"
            "        credential_expires_at=datetime(2026, 8, 31, tzinfo=UTC))\n"
            "except QdrantCredentialError:\n"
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


def test_stable_regular_secret_uses_nonblocking_open_and_preserves_exact_bytes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """正常文件仍按同一描述符完整读取，打开时防阻塞且返回前关闭所有自有句柄。"""

    path = tmp_path / "writer-credential"
    payload = b"test-nonsecret-" * 400
    path.write_bytes(payload)
    path.chmod(0o400)
    native_open = os.open
    opened: list[tuple[int, int]] = []

    def observe_open(target: Path, flags: int) -> int:
        """记录生产入口的真实内核打开动作，不替代 fstat 或文件内容。"""

        descriptor = native_open(target, flags)
        opened.append((descriptor, flags))
        return descriptor

    with monkeypatch.context() as patch:
        patch.setattr(os, "open", observe_open)
        assert qdrant_protocol.read_stable_secret(path) == payload
    assert len(opened) == 1
    descriptor, flags = opened[0]
    assert flags & os.O_NONBLOCK
    assert flags & os.O_NOFOLLOW
    assert flags & os.O_CLOEXEC
    with pytest.raises(OSError):
        os.fstat(descriptor)


@pytest.mark.parametrize("kind", ("symlink", "hardlink", "directory", "empty", "oversized", "writable"))
def test_secret_reader_keeps_existing_filesystem_rejections(tmp_path: Path, kind: str) -> None:
    """非阻塞打开不得放宽链接、类型、容量或权限约束。"""

    source = tmp_path / "source"
    source.write_bytes(b"test-nonsecret")
    source.chmod(0o400)
    path = tmp_path / "writer-credential"
    if kind == "symlink":
        path.symlink_to(source)
    elif kind == "hardlink":
        os.link(source, path)
    elif kind == "directory":
        path.mkdir(mode=0o400)
    else:
        payload = b"" if kind == "empty" else b"x" * (qdrant_protocol.MAXIMUM_SECRET_BYTES + 1)
        if kind == "writable":
            payload = b"test-nonsecret"
        path.write_bytes(payload)
        path.chmod(0o600 if kind == "writable" else 0o400)
    with pytest.raises(QdrantCredentialError):
        qdrant_protocol.read_stable_secret(path)


@pytest.mark.parametrize("mutation", ("permissions", "hardlink", "growth", "mtime"))
def test_secret_reader_rejects_final_name_metadata_drift(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mutation: str,
) -> None:
    """最终名字检查取得真实变更后的元数据时，不得仅因 inode 相同就返回旧凭据。"""

    path = tmp_path / "writer-credential"
    payload = b"test-nonsecret"
    path.write_bytes(payload)
    path.chmod(0o400)
    name_checks = 0
    opened: list[int] = []
    closed: list[int] = []

    def read_named_snapshot(target: Path, *, follow_symlinks: bool) -> os.stat_result:
        """在最后一次名字观察前实施真实文件变更，其他系统操作保持原样。"""

        nonlocal name_checks
        assert target == path and follow_symlinks is False
        name_checks += 1
        if name_checks == 2:
            if mutation == "permissions":
                path.chmod(0o600)
            elif mutation == "hardlink":
                os.link(path, tmp_path / "second-name")
            elif mutation == "growth":
                path.chmod(0o600)
                path.write_bytes(payload + b"-changed")
                path.chmod(0o400)
            else:
                snapshot = path.stat()
                os.utime(path, ns=(snapshot.st_atime_ns, snapshot.st_mtime_ns + 1_000_000))
        return os.stat(target, follow_symlinks=follow_symlinks)

    def open_file(target: Path, flags: int) -> int:
        """记录唯一真实打开的句柄，用于核对失败路径的所有权回收。"""

        descriptor = os.open(target, flags)
        opened.append(descriptor)
        return descriptor

    def close_file(descriptor: int) -> None:
        """关闭真实句柄且只记录本模块取得的所有权。"""

        closed.append(descriptor)
        os.close(descriptor)

    boundary = SimpleNamespace(**{**vars(os), "stat": read_named_snapshot, "open": open_file, "close": close_file})
    monkeypatch.setattr(qdrant_protocol, "os", boundary)
    try:
        with pytest.raises(QdrantCredentialError, match="文件在读取期间变化"):
            qdrant_protocol.read_stable_secret(path)
    finally:
        assert name_checks == 2
        assert len(opened) == 1 and closed == opened
