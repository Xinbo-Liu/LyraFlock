"""在受控 HTTP 边界验证大型发行附件的流传输、精确大小和源文件稳定性。"""

from __future__ import annotations

import hashlib
import io
import os
import urllib.request
from collections.abc import Buffer, Iterable
from pathlib import Path

import pytest

from scripts.assets.distribution import GitHub
from scripts.assets.package_inputs import DistributionError
from scripts.common.stable_file_input import StableFileReader


def test_release_binary_larger_than_old_memory_limit_is_streamed_both_directions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """65 MiB 稀疏原件超过旧上限；实际上传和下载只保留当前块并核对完整摘要。"""
    size = 65 * 1024**2
    source = tmp_path / "runtime.tar.gz"
    with source.open("wb") as stream:
        stream.truncate(size)
    digest = hashlib.sha256()
    block = bytes(64 * 1024)
    for _ in range(size // len(block)):
        digest.update(block)
    expected = digest.hexdigest()
    uploaded = 0

    class Download(io.RawIOBase):
        """模拟已存附件的 HTTP 正文，拒绝调用方无界读取。"""

        remaining = size

        def read(self, amount: int = -1, /) -> bytes:
            assert 0 < amount <= 64 * 1024
            count = min(amount, self.remaining)
            self.remaining -= count
            return bytes(count)

    def open_request(request: urllib.request.Request, *, timeout: int) -> io.IOBase:
        nonlocal uploaded
        assert timeout == 30
        if request.get_method() == "GET":
            assert request.get_header("Accept") == "application/octet-stream"
            return Download()
        assert request.get_header("Content-length") == str(size)
        content = request.data
        assert isinstance(content, Iterable) and not isinstance(content, Buffer)
        observed = hashlib.sha256()
        for chunk in content:
            assert isinstance(chunk, bytes)
            assert 0 < len(chunk) <= 64 * 1024
            uploaded += len(chunk)
            observed.update(chunk)
        assert observed.hexdigest() == expected
        return io.BytesIO(b"{}")

    client = GitHub("example/project", "synthetic")
    monkeypatch.setattr(client._opener, "open", open_request)
    client.upload_file("/releases/3/assets?name=runtime.tar.gz", source, size=size, digest=expected)
    assert uploaded == size
    assert client.download_digest("/releases/assets/9", expected_size=size) == expected


@pytest.mark.parametrize("payload", (b"abc", b"abcde"))
def test_download_requires_exact_declared_size(monkeypatch: pytest.MonkeyPatch, payload: bytes) -> None:
    client = GitHub("example/project", "synthetic")
    monkeypatch.setattr(client._opener, "open", lambda *_args, **_kwargs: io.BytesIO(payload))
    with pytest.raises(DistributionError, match="release_size_(mismatch|exceeded)"):
        client.download_digest("/releases/assets/9", expected_size=4)


@pytest.mark.parametrize("fault", (
    pytest.param("content", marks=pytest.mark.skipif(os.name != "posix", reason="验证 POSIX 句柄下同路径改写")),
    pytest.param("replace", marks=pytest.mark.skipif(os.name != "posix", reason="验证 POSIX 句柄下路径替换")),
    "short_send", "read_error", "partial_network",
))
def test_upload_rejects_source_drift_or_incomplete_transport(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str,
) -> None:
    source = tmp_path / "runtime.tar.gz"
    raw = b"original" * 16 * 1024
    source.write_bytes(raw)
    expected = hashlib.sha256(raw).hexdigest()

    def open_request(request: urllib.request.Request, *, timeout: int) -> io.BytesIO:
        content = request.data
        assert isinstance(content, Iterable) and not isinstance(content, Buffer)
        if fault == "content":
            source.write_bytes(b"injected" * 16 * 1024)
        elif fault == "replace":
            replacement = tmp_path / "replacement"
            replacement.write_bytes(raw)
            replacement.replace(source)
        elif fault == "read_error":
            def unreadable(_reader: StableFileReader, amount: int) -> bytes:
                raise OSError("synthetic local read failure")

            monkeypatch.setattr(StableFileReader, "read", unreadable)
        for chunk in content:
            assert isinstance(chunk, bytes)
            if fault == "short_send":
                break
            if fault == "partial_network":
                raise OSError("synthetic network reset")
        return io.BytesIO(b"{}")

    client = GitHub("example/project", "synthetic")
    monkeypatch.setattr(client._opener, "open", open_request)
    reason = "release_network_failed" if fault == "partial_network" else "release_attachment_changed"
    with pytest.raises(DistributionError, match=reason):
        client.upload_file("/releases/3/assets?name=runtime.tar.gz", source, size=len(raw), digest=expected)
