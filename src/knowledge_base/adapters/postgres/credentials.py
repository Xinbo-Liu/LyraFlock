"""读取 PostgreSQL 固定文件 Secret 并形成宿主连接身份；不建立网络连接或解析 DNS。"""

from __future__ import annotations

import json
import os
import stat
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

from agent_contracts.deployment.runtime_layout import (
    CONTAINER_SECRET_ROOT_PATH,
    KNOWLEDGE_STATIC_SECRET_ROOT_PATH,
    POSTGRES_MIGRATOR_CREDENTIAL_PATH,
)
from agent_contracts.knowledge.primitives import KnowledgeContractError, require_scalar_unicode_v1
from host_filesystem.file_identity import same_file_snapshot_v1
from host_filesystem.trusted_posix_path import read_trusted_root_regular_v1
from knowledge_base.adapters.execution.deployment_paths import DeploymentPathsV1
from knowledge_base.adapters.postgres.contract import (
    POSTGRES_CONNECTION_POLICY_V1,
    PostgresConnectionError,
    PostgresCredentialError,
    PostgresCredentialProfileV1,
)
from knowledge_base.domain.execution.service_endpoints import KnowledgeServiceEndpointsV1

_MAX_SECRET_BYTES: Final[int] = 65_536
_ALLOWED_KEYS: Final[frozenset[str]] = frozenset(
    {"connect_timeout", "dbname", "host", "password", "port", "sslmode", "user"}
)


@dataclass(frozen=True, slots=True)
class _CredentialBindingV1:
    """一项不可由调用方修改的 profile 到 Secret/角色绑定。"""

    path: Path
    expected_user: str


@dataclass(frozen=True, slots=True)
class _PostgresConnectionFileV1:
    """通过严格 JSON 文件读取的内部连接值。"""

    user: str
    password: str = field(repr=False)
    host: str
    connect_timeout: int


_CREDENTIAL_BINDINGS: Final[Mapping[PostgresCredentialProfileV1, _CredentialBindingV1]] = {
    PostgresCredentialProfileV1.QUERY_READER: _CredentialBindingV1(
        path=Path(CONTAINER_SECRET_ROOT_PATH) / "postgres_query_reader_credentials",
        expected_user="kb_query_reader",
    ),
    PostgresCredentialProfileV1.CONTROL_SERVICE: _CredentialBindingV1(
        path=Path(CONTAINER_SECRET_ROOT_PATH) / "postgres_control_service_credentials",
        expected_user="kb_control_service",
    ),
    PostgresCredentialProfileV1.IMPORT_BUILD_SERVICE: _CredentialBindingV1(
        path=Path(CONTAINER_SECRET_ROOT_PATH) / "postgres_import_build_service_credentials",
        expected_user="kb_import_build_service",
    ),
    PostgresCredentialProfileV1.MIGRATOR: _CredentialBindingV1(
        path=Path(POSTGRES_MIGRATOR_CREDENTIAL_PATH),
        expected_user="kb_migrator",
    ),
}


@dataclass(frozen=True, slots=True)
class PostgresHostControlBindingV1:
    """固定宿主从已核安装读取控制或只读查询凭据，不借用 Web 挂载或开放任意连接。"""

    paths: DeploymentPathsV1

    def connection_identity(
        self,
        profile: PostgresCredentialProfileV1,
        endpoints: KnowledgeServiceEndpointsV1 | None,
    ) -> tuple[_CredentialBindingV1, _PostgresConnectionFileV1, str]:
        """读取宿主固定 Secret，并与同一部署端点身份绑定。

        参数:
            profile（PostgresCredentialProfileV1）表示只允许控制或查询读取者的固定凭据角色。
            endpoints（KnowledgeServiceEndpointsV1 | None）表示调用方已经认证的同一部署端点。

        返回:
            tuple[_CredentialBindingV1, _PostgresConnectionFileV1, str]: 固定角色、凭据和已认证 hostaddr。
        """

        if os.name != "posix" or os.geteuid() != 0 or profile not in {
            PostgresCredentialProfileV1.CONTROL_SERVICE,
            PostgresCredentialProfileV1.QUERY_READER,
        }:
            raise PostgresCredentialError("PostgreSQL 宿主连接只供固定控制适配器使用")
        self.paths.require_unchanged()
        selected = self.paths.service_endpoints
        if endpoints is not None and endpoints != selected:
            raise PostgresConnectionError("PostgreSQL 宿主目录与端点不属于同一部署")
        original = _CREDENTIAL_BINDINGS[profile]
        path = self.paths.host_path(Path(KNOWLEDGE_STATIC_SECRET_ROOT_PATH) / original.path.name)
        payload = read_trusted_root_regular_v1(
            path,
            mode=0o400,
            maximum_bytes=16_384,
            approved_root=self.paths.approved_root,
        )
        binding = _CredentialBindingV1(path=path, expected_user=original.expected_user)
        try:
            text = payload.decode("utf-8", errors="strict")
        except UnicodeError:
            raise PostgresCredentialError("PostgreSQL 连接文件不是严格 UTF-8 JSON") from None
        return binding, _decode_connection_file(text, expected_user=binding.expected_user), selected.postgres_hostaddr


def validate_postgres_credential_bytes_v1(payload: bytes, *, profile: PostgresCredentialProfileV1) -> None:
    """核验安装器持有的凭据字节和固定 profile，不返回秘密或承担文件安装。

    参数:
        payload（bytes）表示安装 owner 已按文件身份和权限读取的完整凭据。
        profile（PostgresCredentialProfileV1）表示唯一允许的固定消费者身份。

    返回:
        None: 凭据已通过与运行时相同的严格解析规则。
    """
    if not isinstance(profile, PostgresCredentialProfileV1):
        raise PostgresCredentialError("PostgreSQL 凭据 profile 不在冻结集合")
    if not isinstance(payload, bytes) or not 0 < len(payload) <= _MAX_SECRET_BYTES:
        raise PostgresCredentialError("PostgreSQL 连接文件长度不符合 Secret 约束")
    try:
        text = payload.decode("utf-8", errors="strict")
    except UnicodeError:
        raise PostgresCredentialError("PostgreSQL 连接文件不是严格 UTF-8 JSON") from None
    _decode_connection_file(text, expected_user=_CREDENTIAL_BINDINGS[profile].expected_user)


def _credentials_for_profile(
    profile: PostgresCredentialProfileV1,
) -> tuple[_CredentialBindingV1, _PostgresConnectionFileV1]:
    """读取容器内固定 profile 的 Secret，并拒绝字符串或任意路径替代。"""

    if not isinstance(profile, PostgresCredentialProfileV1):
        raise PostgresCredentialError("PostgreSQL 凭据 profile 不在冻结集合")
    binding = _CREDENTIAL_BINDINGS[profile]
    return binding, _load_connection_file(binding.path, expected_user=binding.expected_user)


def _load_connection_file(path: Path, *, expected_user: str) -> _PostgresConnectionFileV1:
    """以稳定句柄读取普通、单链接、当前进程所有的 0400 JSON Secret。"""

    return _decode_connection_file(_read_stable_secret(path), expected_user=expected_user)


def _decode_connection_file(payload: str, *, expected_user: str) -> _PostgresConnectionFileV1:
    """按固定连接身份解析容器与宿主共用的凭据文件。"""

    try:
        document = json.loads(payload, object_pairs_hook=_reject_duplicate_keys)
    except (ValueError, RecursionError):
        raise PostgresCredentialError("PostgreSQL 连接文件不是严格 UTF-8 JSON") from None
    if not isinstance(document, dict):
        raise PostgresCredentialError("PostgreSQL 连接文件根必须为对象")
    if set(document) != _ALLOWED_KEYS:
        raise PostgresCredentialError("PostgreSQL 连接文件字段集合不一致")
    user = _required_text(document, "user")
    password = _required_text(document, "password")
    host = _required_text(document, "host")
    dbname = _required_text(document, "dbname")
    sslmode = _required_text(document, "sslmode")
    port = _required_int(document, "port")
    connect_timeout = _required_int(document, "connect_timeout")
    policy = POSTGRES_CONNECTION_POLICY_V1
    if user != expected_user or dbname != policy.database_name:
        raise PostgresCredentialError("PostgreSQL 连接文件身份与固定消费者不一致")
    if host != policy.database_host:
        raise PostgresCredentialError("PostgreSQL 连接文件主机与固定上游不一致")
    if port != policy.database_port:
        raise PostgresCredentialError("PostgreSQL 连接端口与冻结拓扑不一致")
    if sslmode != policy.transport_sslmode:
        raise PostgresCredentialError("PostgreSQL 连接传输模式与隔离数据网不一致")
    if connect_timeout != policy.connect_timeout_seconds:
        raise PostgresCredentialError("PostgreSQL connect_timeout 与初始化身份不一致")
    if not 32 <= len(password.encode("utf-8")) <= 1024 or _contains_control(password):
        raise PostgresCredentialError("PostgreSQL 密码不符合文件 Secret 约束")
    return _PostgresConnectionFileV1(
        user=user,
        password=password,
        host=host,
        connect_timeout=connect_timeout,
    )


def _read_stable_secret(path: Path) -> str:
    """非阻塞打开无链接普通文件，完整读取并复核名字与句柄的稳定元数据。"""

    if not path.is_absolute():
        raise PostgresCredentialError("PostgreSQL 连接文件必须使用固定绝对路径")
    nofollow = getattr(os, "O_NOFOLLOW", None)
    nonblock = getattr(os, "O_NONBLOCK", None)
    get_effective_uid = getattr(os, "geteuid", None)
    if not isinstance(nofollow, int) or not isinstance(nonblock, int) or not callable(get_effective_uid):
        raise PostgresCredentialError("当前平台不支持安全 PostgreSQL 文件 Secret")
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | nofollow | nonblock
    try:
        descriptor = os.open(path, flags)
    except OSError:
        raise PostgresCredentialError("PostgreSQL 连接文件不可安全打开") from None
    chunks: list[bytes] = []
    try:
        before = os.fstat(descriptor)
        path_before = os.stat(path, follow_symlinks=False)
        _validate_secret_stat(before, effective_uid=get_effective_uid())
        if not same_file_snapshot_v1(before, path_before):
            raise PostgresCredentialError("PostgreSQL 连接文件路径身份不稳定")
        remaining = before.st_size
        while remaining:
            chunk = os.read(descriptor, min(remaining, 8192))
            if not chunk:
                raise PostgresCredentialError("PostgreSQL 连接文件读取提前结束")
            chunks.append(chunk)
            remaining -= len(chunk)
        if os.read(descriptor, 1):
            raise PostgresCredentialError("PostgreSQL 连接文件在读取期间增长")
        after = os.fstat(descriptor)
        path_after = os.stat(path, follow_symlinks=False)
        if not same_file_snapshot_v1(before, after):
            raise PostgresCredentialError("PostgreSQL 连接文件在读取期间变化")
        if not same_file_snapshot_v1(after, path_after):
            raise PostgresCredentialError("PostgreSQL 连接文件在读取期间被替换")
    except PostgresCredentialError:
        raise
    except OSError:
        raise PostgresCredentialError("PostgreSQL 连接文件稳定读取失败") from None
    finally:
        with suppress(OSError):
            os.close(descriptor)
    try:
        return b"".join(chunks).decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        raise PostgresCredentialError("PostgreSQL 连接文件不是严格 UTF-8 JSON") from None


def _validate_secret_stat(value: os.stat_result, *, effective_uid: int) -> None:
    """复核 Secret 是当前有效 UID 所有的单链接 0400 普通文件。"""

    if not stat.S_ISREG(value.st_mode) or value.st_nlink != 1:
        raise PostgresCredentialError("PostgreSQL 连接文件必须是单链接普通文件")
    if stat.S_IMODE(value.st_mode) != 0o400:
        raise PostgresCredentialError("PostgreSQL 连接文件权限必须为 0400")
    if value.st_uid != effective_uid:
        raise PostgresCredentialError("PostgreSQL 连接文件所有者必须是当前有效 UID")
    if not 0 < value.st_size <= _MAX_SECRET_BYTES:
        raise PostgresCredentialError("PostgreSQL 连接文件大小无效")


def _reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """拒绝 JSON 重复键，避免初始化器与运行时解析不同对象。"""

    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise PostgresCredentialError("PostgreSQL 连接文件包含重复字段")
        result[key] = value
    return result


def _required_text(document: Mapping[str, object], field: str) -> str:
    """读取非空、无 C0/C1 控制字符且可编码为严格 UTF-8 的文本。"""

    value = document.get(field)
    if not isinstance(value, str) or not value or _contains_control(value):
        raise PostgresCredentialError(f"PostgreSQL 连接字段 {field} 无效")
    try:
        require_scalar_unicode_v1(value, field_name=field)
    except KnowledgeContractError:
        raise PostgresCredentialError(f"PostgreSQL 连接字段 {field} 无效") from None
    return value


def _required_int(document: Mapping[str, object], field: str) -> int:
    """读取非布尔整数。"""

    value = document.get(field)
    if type(value) is not int:
        raise PostgresCredentialError(f"PostgreSQL 连接字段 {field} 无效")
    return value


def _contains_control(value: str) -> bool:
    """判断文本是否包含 Unicode C0/C1 控制字符。"""

    return any(ord(character) < 0x20 or 0x7F <= ord(character) <= 0x9F for character in value)


__all__ = ["PostgresHostControlBindingV1"]
