"""provider 凭证私密文件与组合根投影的安全契约测试。"""

from __future__ import annotations

import os
import stat
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import IO, Any

import pytest

import app.filesystem.private_files as private_files
from agent_contracts.foundation.strict_json import StrictJsonError
from app.filesystem.private_files import (
    PrivateFileConfigurationError,
    read_private_bytes,
    read_private_text,
)
from app.filesystem.windows_acl import WindowsAclValidationError
from app.infrastructure.json_files import load_strict_json_file
from app.infrastructure.model_deployment import read_upstream_credential
from app.infrastructure.model_registration import (
    credential_file_setting_binding,
    registered_model_bindings,
)
from app.settings.config import ConfigProjectionNamespace, ConfigProjectionSourceKind, Settings
from host_filesystem.file_identity import same_single_link_regular_file_v1
from tests.settings_test_support import build_test_settings

pytestmark = pytest.mark.platform_windows


@dataclass(frozen=True, slots=True)
class _FakePrivateFileStat:
    """Windows 身份比较分支所需的最小文件元数据。"""

    st_dev: int
    st_ino: int
    st_mode: int
    st_nlink: int
    st_uid: int
    st_gid: int
    st_size: int
    st_mtime_ns: int
    st_ctime_ns: int


def _private_text_file(path: Path, value: str) -> Path:
    """创建当前平台测试可读的最小权限 UTF-8 私密文件。

    参数:
        path（Path）表示要创建、收紧权限并写入文本的私密文件路径。
        value（str）表示写入私密 UTF-8 文件并供后续断言读取的文本。

    返回:
        Path: 创建当前平台测试可读的最小权限 UTF-8 私密文件。
    """

    path.write_text(value, encoding="utf-8")
    if os.name != "nt":
        path.chmod(0o600)
    return path


@pytest.mark.usefixtures("prevalidated_windows_private_acl")
def test_private_file_reader_accepts_bounded_text_and_optional_empty(tmp_path: Path) -> None:
    """私密读取保留值语义与显式空占位，只移除文件末尾换行，并拒绝超限内容。"""

    credential_file = _private_text_file(tmp_path / "credential", "credential-unit\r\n")
    empty_file = _private_text_file(tmp_path / "empty", "")
    empty_settings = build_test_settings(
        model_gateway_credential_file=str(empty_file),
    )
    credential_settings = empty_settings.model_copy(
        update={"model_gateway_credential_file": str(credential_file)}
    )

    assert read_private_text(credential_file, purpose="测试凭证") == "credential-unit"
    assert read_private_text(empty_file, purpose="测试占位", allow_empty=True) == ""
    assert (
        read_upstream_credential(
            registered_model_bindings(empty_settings)[0].credential_file, field_name="model_gateway_credential_file"
        )
        is None
    )
    credential = read_upstream_credential(
        registered_model_bindings(credential_settings)[0].credential_file, field_name="model_gateway_credential_file"
    )
    assert credential is not None
    assert credential.reveal() == "credential-unit"
    assert "credential-unit" not in repr(credential)
    oversized = _private_text_file(tmp_path / "oversized", "x" * 17)
    with pytest.raises(PrivateFileConfigurationError, match="超过安全上限"):
        read_private_text(oversized, purpose="测试凭证", max_bytes=16)


@pytest.mark.usefixtures("prevalidated_windows_private_acl")
def test_private_file_bytes_reader_preserves_exact_digest_input(tmp_path: Path) -> None:
    """原始字节入口必须保留 CR/LF，供同一稳定读取结果同时解析并计算文件摘要。"""

    binding_file = tmp_path / "candidate-binding"
    binding_file.write_bytes(b'{"binding":"value"}\r\n')
    if os.name != "nt":
        binding_file.chmod(0o600)

    assert read_private_bytes(binding_file, purpose="候选绑定") == b'{"binding":"value"}\r\n'
    assert read_private_text(binding_file, purpose="候选绑定") == '{"binding":"value"}'


@pytest.mark.usefixtures("prevalidated_windows_private_acl")
@pytest.mark.parametrize("reader", ("private", "json"))
def test_bounded_file_readers_reject_premature_eof_with_stable_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reader: str,
) -> None:
    """真实文件身份未变时，提前结束的合法前缀也不能冒充完整凭证或 JSON 内容。"""
    prefix = b'{"binding":"value"}'
    source = _private_text_file(tmp_path / "binding", prefix.decode() + "invalid-tail")
    before = source.stat()
    original_fdopen = os.fdopen
    opened: list[IO[bytes]] = []

    def truncated_stream(descriptor: int, mode: str, *, closefd: bool) -> IO[bytes]:
        """只缩短本次 read 交付，保留真实句柄、元数据和上下文关闭。"""
        stream = original_fdopen(descriptor, mode, closefd=closefd)
        original_read = stream.read
        monkeypatch.setattr(stream, "read", lambda maximum: original_read(min(maximum, len(prefix))))
        opened.append(stream)
        return stream

    monkeypatch.setattr(os, "fdopen", truncated_stream)
    error = PrivateFileConfigurationError if reader == "private" else StrictJsonError
    with pytest.raises(error, match="读取期间发生变化"):
        if reader == "private":
            read_private_bytes(source, purpose="候选绑定", max_bytes=before.st_size)
        else:
            load_strict_json_file(source, max_bytes=before.st_size)
    assert len(opened) == 1 and opened[0].closed
    assert same_single_link_regular_file_v1(before, source.stat())


@pytest.mark.usefixtures("prevalidated_windows_private_acl")
def test_private_file_reader_rejects_links(
    tmp_path: Path,
    symlink_path: Callable[[Path, Path], None],
) -> None:
    """私密文本读取器拒绝符号链接。"""

    target = _private_text_file(tmp_path / "target", "secret")
    link = tmp_path / "link"
    symlink_path(link, target)

    with pytest.raises(PrivateFileConfigurationError, match="链接"):
        read_private_text(link, purpose="测试凭证")


def test_credential_reader_rejects_same_suffix_field_without_unique_binding(
    monkeypatch: Any,
) -> None:
    """伪造同后缀字段不能借字段名形态获得凭证文件读取授权。"""

    settings = build_test_settings()
    fake_field = "attacker_controlled_credential_file"
    monkeypatch.setitem(
        Settings.model_fields,
        fake_field,
        Settings.model_fields["model_gateway_credential_file"],
    )
    with pytest.raises(RuntimeError, match="唯一"):
        registered_model_bindings(settings)


def test_credential_reader_rejects_projection_source_metadata_drift(monkeypatch: Any) -> None:
    """凭证字段若不再声明 CREDENTIAL_FILE 来源，读取授权必须在打开文件前失效。"""

    field_info = Settings.model_fields["model_gateway_credential_file"]
    raw_metadata = field_info.json_schema_extra
    assert isinstance(raw_metadata, dict)
    metadata = dict(raw_metadata)
    metadata["runtime_config_projection_source_kind"] = ConfigProjectionSourceKind.DIRECT.value
    monkeypatch.setattr(field_info, "json_schema_extra", metadata)
    with pytest.raises(RuntimeError, match="CREDENTIAL_FILE"):
        registered_model_bindings(build_test_settings())


def test_credential_projection_namespace_closure_is_derived_from_enum_and_metadata() -> None:
    """每个强类型投影命名空间必须由自身元数据唯一闭合到 credential，不维护平行支持名单。"""

    bindings = {
        namespace: credential_file_setting_binding(namespace)
        for namespace in ConfigProjectionNamespace
    }

    assert set(bindings) == set(ConfigProjectionNamespace)
    assert len({binding.settings_field for binding in bindings.values()}) == len(bindings)
    assert all(binding.provider_field == "credential" for binding in bindings.values())
    assert all(
        binding.source_kind is ConfigProjectionSourceKind.CREDENTIAL_FILE
        for binding in bindings.values()
    )


@pytest.mark.platform_linux
@pytest.mark.skipif(os.name == "nt", reason="POSIX mode 位只在 Linux/macOS 生效")
def test_private_file_reader_rejects_group_or_other_permissions(tmp_path: Path) -> None:
    """主机 Secret 向 group/other 开放时必须失败，禁止只检查文件存在性。"""

    credential_file = _private_text_file(tmp_path / "credential", "secret")
    credential_file.chmod(0o640)

    with pytest.raises(PrivateFileConfigurationError, match="仅属主可读"):
        read_private_text(credential_file, purpose="测试凭证")


def test_private_file_windows_acl_query_failure_is_fail_closed(tmp_path: Path, monkeypatch: Any) -> None:
    """Windows ACL 无法证明最小权限时不能因文件可读而放行 provider 凭证。"""

    credential_file = _private_text_file(tmp_path / "credential", "secret")
    file_stat = credential_file.stat(follow_symlinks=False)

    def reject_acl(_path: Path) -> None:
        """模拟 Windows ACL 查询失败或额外 trustee 获得 Allow 权限。"""

        raise WindowsAclValidationError("测试 ACL 失败")

    monkeypatch.setattr(os, "name", "nt")
    monkeypatch.setattr(private_files, "validate_windows_private_file_acl", reject_acl)

    with pytest.raises(PrivateFileConfigurationError, match="ACL 未通过"):
        private_files._validate_private_file_access(credential_file, file_stat, "测试凭证")


def test_windows_file_identity_ignores_only_unstable_creation_time(monkeypatch: Any) -> None:
    """Windows 路径 stat 与句柄 fstat 的 ctime 精度漂移不得误伤，稳定字段变化仍必须拒绝。"""

    before = _FakePrivateFileStat(
        st_dev=1,
        st_ino=2,
        st_mode=stat.S_IFREG | 0o600,
        st_nlink=1,
        st_uid=0,
        st_gid=0,
        st_size=16,
        st_mtime_ns=100,
        st_ctime_ns=200,
    )
    ctime_drift = replace(before, st_ctime_ns=201)
    content_drift = replace(before, st_mtime_ns=101)
    monkeypatch.setattr(os, "name", "nt")

    assert same_single_link_regular_file_v1(before, ctime_drift) is True
    assert same_single_link_regular_file_v1(before, content_drift) is False
