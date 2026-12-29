"""验证 tokenizer 文件准入和句柄所有权；不加载第三方分词运行库。"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from knowledge_base.adapters.query import locked_tokenizer as tokenizer_module
from knowledge_base.domain.foundation.content import TokenizerModelFileV1

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(os.name != "posix", reason="需要 POSIX openat 和 FIFO"),
]


# 子进程导入完整产品模块并使用当前测试解释器的搜索路径；截止只负责终止有缺陷的阻塞读者。
_FIFO_READER = '''
import json
import os
import sys
from pathlib import Path

assert sys.flags.no_site
sys.path[:0] = json.loads(sys.argv[1])
from knowledge_base.adapters.query import locked_tokenizer
from knowledge_base.domain.foundation.content import TokenizerModelFileV1

path = Path(sys.argv[2])
model_file = TokenizerModelFileV1(
    semantic_code="tokenizer_model", relative_path=path.name, file_id="fixture-model",
    content_digest="sha256:" + "0" * 64, maximum_bytes=16,
)
parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
try:
    if sys.argv[3] == "replace":
        real_open = os.open
        def replace_before_open(value, flags, *, dir_fd):
            path.unlink()
            os.mkfifo(path, 0o600)
            return real_open(value, flags, dir_fd=dir_fd)
        os.open = replace_before_open
    try:
        locked_tokenizer._read_stable_model_file_v1(parent, model_file, retain_payload=True)
    except locked_tokenizer.LockedTokenizerIdentityError as error:
        assert str(error) == "locked_tokenizer_file_identity_invalid", str(error)
    else:
        raise AssertionError("FIFO accepted as a model file")
finally:
    os.close(parent)
'''


def _model_file(path: Path, payload: bytes, *, maximum_bytes: int) -> TokenizerModelFileV1:
    """使用真实文件字节形成冻结摘要；权限沿用 tokenizer 而不是 root 专属文件规则。"""
    path.write_bytes(payload)
    path.chmod(0o600)
    return TokenizerModelFileV1(
        semantic_code="tokenizer_model",
        relative_path=path.name,
        file_id="fixture-model",
        content_digest="sha256:" + hashlib.sha256(payload).hexdigest(),
        maximum_bytes=maximum_bytes,
    )


def _read(path: Path, model_file: TokenizerModelFileV1, *, retain_payload: bool = True) -> bytes | None:
    """以真实目录描述符执行产品文件边界，父句柄始终由测试调用方拥有。"""
    parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        result = tokenizer_module._read_stable_model_file_v1(parent, model_file, retain_payload=retain_payload)
        os.fstat(parent)
        return result
    finally:
        os.close(parent)


@pytest.mark.parametrize("replace_before_open", [False, True], ids=["existing-fifo", "replaced-at-open"])
def test_model_fifo_is_rejected_without_waiting_for_writer(tmp_path: Path, replace_before_open: bool) -> None:
    """打开前快照不能阻止 FIFO 阻塞；现存 FIFO 和打开瞬间换入 FIFO 都必须及时拒绝。"""
    path = tmp_path / "tokenizer.json"
    if replace_before_open:
        _model_file(path, b"{}", maximum_bytes=16)
    else:
        os.mkfifo(path, 0o600)
    subprocess.run(
        [sys.executable, "-S", "-c", _FIFO_READER, json.dumps(sys.path), str(path),
         "replace" if replace_before_open else "existing"],
        check=True,
        capture_output=True,
        timeout=3,
    )


@pytest.mark.parametrize("retain_payload", [False, True], ids=["digest-only", "retained-model"])
@pytest.mark.parametrize("size", [1, 65_536, 65_537])
def test_model_digest_and_payload_survive_nonblocking_open(
    tmp_path: Path, retain_payload: bool, size: int,
) -> None:
    """只算摘要与保留模型载荷两条消费路径均保持精确长度和完整字节。"""
    path = tmp_path / "tokenizer.json"
    payload = b"x" * size
    model_file = _model_file(path, payload, maximum_bytes=size)
    assert _read(path, model_file, retain_payload=retain_payload) == (payload if retain_payload else None)


@pytest.mark.parametrize("kind", ["directory", "symlink", "hardlink", "group-writable", "empty", "oversize", "digest"])
def test_model_file_identity_contract_is_preserved(tmp_path: Path, kind: str) -> None:
    """模型文件读取必须校验类型、链接、权限、大小和摘要。"""
    path = tmp_path / "tokenizer.json"
    model_file = _model_file(path, b"record", maximum_bytes=8)
    if kind == "directory":
        path.unlink()
        path.mkdir()
    elif kind == "symlink":
        target = tmp_path / "target"
        path.rename(target)
        path.symlink_to(target)
    elif kind == "hardlink":
        os.link(path, tmp_path / "target")
    elif kind == "group-writable":
        path.chmod(0o620)
    else:
        path.write_bytes({"empty": b"", "oversize": b"x" * 9, "digest": b"changed"}[kind])
    with pytest.raises(tokenizer_module.LockedTokenizerIdentityError):
        _read(path, model_file)


@pytest.mark.parametrize("mutation", ["replace", "truncate", "grow", "read-error"])
def test_model_read_failure_releases_only_owned_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mutation: str,
) -> None:
    """真实读中换档、缩短、增长与 I/O 故障均失败关闭，不泄露或误关父目录句柄。"""
    path = tmp_path / "tokenizer.json"
    model_file = _model_file(path, b"record", maximum_bytes=8)
    replacement = tmp_path / "replacement"
    if mutation == "replace":
        _model_file(replacement, b"record", maximum_bytes=8)
    original_read = os.read
    descriptors: set[int] = set()

    def changed_read(descriptor: int, size: int) -> bytes:
        if descriptor not in descriptors:
            descriptors.add(descriptor)
            if mutation == "read-error":
                raise OSError(errno.EIO, "injected read failure")
            if mutation == "replace":
                replacement.replace(path)
            else:
                path.write_bytes(b"" if mutation == "truncate" else b"record+")
        return original_read(descriptor, size)

    monkeypatch.setattr(os, "read", changed_read)
    parent = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with pytest.raises((tokenizer_module.LockedTokenizerIdentityError, OSError)):
            tokenizer_module._read_stable_model_file_v1(parent, model_file, retain_payload=True)
        os.fstat(parent)
        assert len(descriptors) == 1
        for descriptor in descriptors:
            with pytest.raises(OSError) as closed:
                os.fstat(descriptor)
            assert closed.value.errno == errno.EBADF
    finally:
        os.close(parent)
