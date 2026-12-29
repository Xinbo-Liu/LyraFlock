"""Qdrant 构建端口与读写共用的凭据、集合授权、有界 JSON 和错误协议；不建立网络连接。"""

from __future__ import annotations

import base64
import json
import math
import os
import re
import stat
from collections.abc import AsyncIterator, Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final, NoReturn, Protocol, runtime_checkable

from host_filesystem.file_identity import same_file_snapshot_v1
from knowledge_base.domain.foundation.collection_identity import RETRIEVAL_COLLECTION

__all__ = [
    "JsonObject",
    "MAXIMUM_SECRET_BYTES",
    "QdrantBuildClientPort",
    "QdrantCredentialError",
    "QdrantJsonObjectV1",
    "QdrantRequestRejected",
    "QdrantUpsertResultUnknown",
    "QdrantUpstreamUnavailable",
    "ValidatedQdrantWriterJwtV1",
    "consume_qdrant_writer_jwt_handoff_v1",
    "copy_json_object",
    "decode_json_object",
    "decode_jwt_object",
    "decode_jwt_segment",
    "encode_json_object",
    "load_fixed_qdrant_writer_jwt_v1",
    "qdrant_build_access_v1",
    "read_bounded_body",
    "read_stable_secret",
    "reject_json_number",
    "require_collection_ref",
    "require_json_media_type",
    "unique_json_object",
    "validate_json_tree",
]


class _ResponseBody(Protocol):
    """仅暴露已建立响应的头部与字节流，不能创建连接或发出请求。"""

    @property
    def headers(self) -> Mapping[str, str]:
        """返回当前响应的只读头部视图。

        返回:
            Mapping[str, str]: 仅用于媒体类型与内容编码检查的头部。
        """
        ...

    def aiter_bytes(self) -> AsyncIterator[bytes]:
        """迭代当前响应字节，不取得 URL、客户端或连接能力。

        返回:
            AsyncIterator[bytes]: 已发出请求的响应字节迭代器。
        """
        ...


type JsonObject = dict[str, object]


MAXIMUM_SECRET_BYTES: Final[int] = 8 * 1024
_FIXED_SECRET_PATH: Final[Path] = Path("/run/secrets/qdrant_writer_jwt")


# 十六点最坏 JSON 转义正文、1,024 维 float32 和固定字段仍小于 32 MiB。
_MAXIMUM_REQUEST_BYTES: Final[int] = 32 * 1024 * 1024


_MAXIMUM_JSON_DEPTH: Final[int] = 32


_MAXIMUM_JSON_NODES: Final[int] = 65_536


_BASE64URL_PATTERN: Final[re.Pattern[str]] = re.compile(r"[A-Za-z0-9_-]+")


class QdrantCredentialError(RuntimeError):
    """Qdrant 凭据文件或 JWT 声明不符合当前任务。"""


def qdrant_build_access_v1(collection_ref: str, reuse_collection_ref: str | None) -> list[JsonObject]:
    """签发、宿主交接与工作器共用同一最小集合授权，基准不得跨空间或等于目标。"""
    require_collection_ref(collection_ref)
    access: list[JsonObject] = [{"access": "rw", "collection": collection_ref}]
    if reuse_collection_ref is not None:
        require_collection_ref(reuse_collection_ref)
        if (reuse_collection_ref == collection_ref
                or reuse_collection_ref.rsplit("_", 1)[0] != collection_ref.rsplit("_", 1)[0]):
            raise QdrantCredentialError("Qdrant 复用集合必须是同空间其他尝试")
        access.append({"access": "r", "collection": reuse_collection_ref})
    return access


class QdrantUpstreamUnavailable(RuntimeError):
    """Qdrant 三项允许操作之一未返回可验证结果。"""

    def __init__(self, reason_code: str) -> None:
        """只保留固定原因码，不携带 token、URL 或响应正文。

        参数:
            reason_code（str）表示调用方可稳定分类且不含上游正文的内部原因码。
        """

        self.reason_code = reason_code
        super().__init__(f"qdrant_build_unavailable:{reason_code}")


class QdrantRequestRejected(QdrantUpstreamUnavailable):
    """Qdrant 已明确返回非成功状态，写结果不是网络未知。"""


class QdrantUpsertResultUnknown(QdrantUpstreamUnavailable):
    """批量写响应超时、中断或不完整，必须按稳定点标识重新读取并核对。"""


@dataclass(frozen=True, slots=True)
class QdrantJsonObjectV1:
    """Qdrant 字符串键响应容器；HTTP 状态、媒体类型、容量和结构限制由客户端读取路径核对。"""

    value: JsonObject

    def __post_init__(self) -> None:
        """检查并浅复制根字典；根及嵌套容器仍可变，构造本身不验证 HTTP 或业务语义。"""

        if not isinstance(self.value, dict) or any(not isinstance(key, str) for key in self.value):
            raise ValueError("Qdrant 响应必须为字符串键 JSON 对象")
        object.__setattr__(self, "value", dict(self.value))


@dataclass(frozen=True, slots=True)
class ValidatedQdrantWriterJwtV1:
    """承载交接入口核对后的 JWT 声明绑定；repr 隐去原值，服务端负责密码学验签。"""

    _raw: str = field(repr=False)
    attempt_ref: str
    collection_ref: str
    writer_credential_ref: str
    credential_collection_ref: str
    expires_at_unix: int
    reuse_collection_ref: str | None = None

    def __post_init__(self) -> None:
        """检查载体的基本字段格式；不限制直接构造，也不替代交接入口的声明核对或服务端验签。"""

        try:
            encoded = self._raw.encode("ascii", errors="strict")
        except (AttributeError, UnicodeEncodeError):
            raise QdrantCredentialError("Qdrant 写 JWT 必须为 ASCII 单行") from None
        if (
            not isinstance(self._raw, str)
            or not self._raw
            or len(encoded) > MAXIMUM_SECRET_BYTES
            or any(ord(character) <= 0x20 or ord(character) == 0x7F for character in self._raw)
        ):
            raise QdrantCredentialError("Qdrant 写 JWT 不是受控单行值")
        for field_name, value in (
            ("attempt_ref", self.attempt_ref),
            ("collection_ref", self.collection_ref),
            ("writer_credential_ref", self.writer_credential_ref),
            ("credential_collection_ref", self.credential_collection_ref),
        ):
            if not isinstance(value, str) or not value:
                raise QdrantCredentialError(f"Qdrant 写 JWT {field_name} 绑定为空")
        if type(self.expires_at_unix) is not int or self.expires_at_unix <= 0:
            raise QdrantCredentialError("Qdrant 写 JWT exp 绑定无效")
        qdrant_build_access_v1(self.collection_ref, self.reuse_collection_ref)

    def _authorization_header(self) -> str:
        """仅供固定 Qdrant 客户端构造 Authorization 请求头。"""

        return "Bearer " + self._raw


@runtime_checkable
class QdrantBuildClientPort(Protocol):
    """只暴露构建工作器允许的三个 Qdrant 操作。"""

    async def get_collection(
        self,
        *,
        collection_ref: str,
        credential: ValidatedQdrantWriterJwtV1,
        timeout_seconds: float,
    ) -> QdrantJsonObjectV1:
        """读取凭据绑定的目标或只读基准集合模式。

        参数:
            collection_ref（str）表示凭据绑定的目标集合或同空间只读基准集合标识。
            credential（ValidatedQdrantWriterJwtV1）表示本次构建已核对声明的写凭据。
            timeout_seconds（float）表示上层总预算内分配给该读取的剩余秒数。

        返回:
            QdrantJsonObjectV1: 通过状态、媒体类型和容量限制的集合对象。
        """

        ...

    async def upsert_points(
        self,
        *,
        collection_ref: str,
        points: tuple[JsonObject, ...],
        credential: ValidatedQdrantWriterJwtV1,
        timeout_seconds: float,
    ) -> QdrantJsonObjectV1:
        """以 wait=true、ordering=strong 写入最多十六个点。

        参数:
            collection_ref（str）表示本次构建独占集合标识。
            points（tuple[JsonObject, ...]）表示一次强顺序写入的一至十六个冻结点对象。
            credential（ValidatedQdrantWriterJwtV1）表示与集合及尝试身份绑定的写凭据。
            timeout_seconds（float）表示上层总预算内允许本次写入占用的秒数。

        返回:
            QdrantJsonObjectV1: 通过协议边界检查的响应对象；写入完成状态由上层适配器核对。
        """

        ...

    async def get_points(
        self,
        *,
        collection_ref: str,
        point_ids: tuple[str, ...],
        credential: ValidatedQdrantWriterJwtV1,
        timeout_seconds: float,
    ) -> QdrantJsonObjectV1:
        """只按调用方列出的稳定点标识读取向量和负载。

        参数:
            collection_ref（str）表示凭据绑定的目标集合或同空间只读基准集合标识。
            point_ids（tuple[str, ...]）表示不得重复的一至十六个稳定 UUIDv7 点标识。
            credential（ValidatedQdrantWriterJwtV1）表示本次尝试已核对声明的构建凭据。
            timeout_seconds（float）表示从上层预算扣出的读取时限。

        返回:
            QdrantJsonObjectV1: 有界 JSON 响应；请求限定投影，返回点及字段身份由上层逐项核对。
        """

        ...


def load_fixed_qdrant_writer_jwt_v1(
    *,
    attempt_ref: str,
    collection_ref: str,
    writer_credential_ref: str,
    credential_collection_ref: str,
    credential_expires_at: datetime,
    reuse_collection_ref: str | None = None,
) -> ValidatedQdrantWriterJwtV1:
    """稳定读取固定 Secret 文件并核对 JWT 与数据库任务身份。

    参数:
        attempt_ref（str）表示凭据必须绑定的索引构建尝试标识。
        collection_ref（str）表示凭据唯一允许写入的业务集合。
        writer_credential_ref（str）表示数据库登记的凭据版本标识。
        credential_collection_ref（str）表示保存凭据标记的内部集合。
        credential_expires_at（datetime）表示数据库登记的凭据失效时刻。
        reuse_collection_ref（str | None）表示同空间只读复用基准；为空时不授予基准读取权限。

    返回:
        ValidatedQdrantWriterJwtV1: 声明与期望任务及截止匹配、repr 不展示原值的凭据；不代表已验签。
    """

    raw = bytearray(read_stable_secret(_FIXED_SECRET_PATH))
    return consume_qdrant_writer_jwt_handoff_v1(
        raw,
        attempt_ref=attempt_ref,
        collection_ref=collection_ref,
        writer_credential_ref=writer_credential_ref,
        credential_collection_ref=credential_collection_ref,
        credential_expires_at=credential_expires_at,
        reuse_collection_ref=reuse_collection_ref,
    )


def consume_qdrant_writer_jwt_handoff_v1(
    raw: bytearray,
    *,
    attempt_ref: str,
    collection_ref: str,
    writer_credential_ref: str,
    credential_collection_ref: str,
    credential_expires_at: datetime,
    reuse_collection_ref: str | None = None,
) -> ValidatedQdrantWriterJwtV1:
    """消费一次私有字节交接；对合法 bytearray 输入，无论成功失败均原位清零。

    清零仅作用于调用方移交的可变缓冲区，不保证 Python 管理的临时 bytes 或 str 副本被擦除。
    本入口核对声明与预期身份，不执行签名验证、当前有效期判断或凭据撤销状态查询。

    参数:
        raw（bytearray）表示读取后无论成功失败都原位归零的 JWT 缓冲区。
        attempt_ref（str）表示 JWT ``sub`` 与 ``value_exists`` 中任务引用必须共同匹配的构建尝试。
        collection_ref（str）表示本次构建唯一允许写入的目标业务集合。
        writer_credential_ref（str）表示 JWT 必须携带的凭据版本标识。
        credential_collection_ref（str）表示 JWT 绑定的内部凭据集合。
        credential_expires_at（datetime）表示 JWT 到期声明必须对齐的数据库时刻。
        reuse_collection_ref（str | None）表示同空间只读复用基准；为空时不授予基准读取权限。

    返回:
        ValidatedQdrantWriterJwtV1: 完成声明核对的凭据载体；私有请求头方法可供客户端取用原值。
    """

    if not isinstance(raw, bytearray):
        raise QdrantCredentialError("Qdrant 写 JWT 交接必须使用可归零 bytearray")
    try:
        if not 0 < len(raw) <= MAXIMUM_SECRET_BYTES:
            raise QdrantCredentialError("Qdrant 写 JWT 大小无效")
        try:
            token = bytes(raw).decode("ascii", errors="strict")
        except UnicodeDecodeError:
            raise QdrantCredentialError("Qdrant 写 JWT 必须为 ASCII 单行") from None
        _validate_jwt_claims(
            token,
            attempt_ref=attempt_ref,
            collection_ref=collection_ref,
            writer_credential_ref=writer_credential_ref,
            credential_collection_ref=credential_collection_ref,
            credential_expires_at=credential_expires_at,
            reuse_collection_ref=reuse_collection_ref,
        )
        expires_at_unix = int(_require_utc(credential_expires_at).timestamp()) - 30
        return ValidatedQdrantWriterJwtV1(
            token,
            attempt_ref=attempt_ref,
            collection_ref=collection_ref,
            writer_credential_ref=writer_credential_ref,
            credential_collection_ref=credential_collection_ref,
            expires_at_unix=expires_at_unix,
            reuse_collection_ref=reuse_collection_ref,
        )
    finally:
        raw[:] = b"\x00" * len(raw)


def _validate_jwt_claims(
    token: str,
    *,
    attempt_ref: str,
    collection_ref: str,
    writer_credential_ref: str,
    credential_collection_ref: str,
    credential_expires_at: datetime,
    reuse_collection_ref: str | None = None,
) -> None:
    """检查 HS256 头、签名字节长度及声明与期望任务的精确匹配。

    不持有签名密钥，不验证签名或查询凭据控制集合；真实签名和 value_exists 条件由 Qdrant 验证。
    exp 仅与期望截止比较，当前任务是否仍有效由调用边界判断。
    """

    segments = token.split(".")
    if len(segments) != 3:
        raise QdrantCredentialError("Qdrant 写 JWT 结构无效")
    header = decode_jwt_object(segments[0], field_name="header")
    claims = decode_jwt_object(segments[1], field_name="claims")
    signature = decode_jwt_segment(segments[2], field_name="signature")
    if len(signature) != 32:
        raise QdrantCredentialError("Qdrant 写 JWT 不是 HS256 签名长度")
    if header != {"alg": "HS256", "typ": "JWT"}:
        raise QdrantCredentialError("Qdrant 写 JWT header 必须精确使用 HS256")
    if set(claims) != {"access", "exp", "sub", "value_exists"}:
        raise QdrantCredentialError("Qdrant 写 JWT 声明字段集合不一致")
    expires_at = _require_utc(credential_expires_at)
    expected_exp = int(expires_at.timestamp()) - 30
    if claims.get("sub") != attempt_ref or type(claims.get("exp")) is not int or claims["exp"] != expected_exp:
        raise QdrantCredentialError("Qdrant 写 JWT subject 或 exp 与构建任务不一致")
    if claims.get("access") != qdrant_build_access_v1(collection_ref, reuse_collection_ref):
        raise QdrantCredentialError("Qdrant JWT 必须精确绑定目标集合读写及指定基准集合只读")
    expected_value_exists = {
        "collection": credential_collection_ref,
        "matches": [
            {"key": "credential_ref", "value": writer_credential_ref},
            {"key": "attempt_ref", "value": attempt_ref},
            {"key": "state", "value": "active"},
        ],
    }
    if claims.get("value_exists") != expected_value_exists:
        raise QdrantCredentialError("Qdrant 写 JWT value_exists 与本次有效凭据不一致")


def _require_utc(value: datetime) -> datetime:
    """返回 UTC 时间并拒绝无时区输入。"""

    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() != timedelta(0):
        raise QdrantCredentialError("credential_expires_at 必须为 UTC")
    return value.astimezone(UTC)


def read_stable_secret(path: Path) -> bytes:
    """以稳定句柄读取当前进程所有的单链接 0400 固定 Secret。

    参数:
        path（Path）表示调用方固定的凭据路径，不从请求或环境推导。
    返回:
        bytes: 名字与句柄的读取前后身份均未变化的完整凭据字节。
    """

    nofollow = getattr(os, "O_NOFOLLOW", None)
    nonblock = getattr(os, "O_NONBLOCK", None)
    geteuid = getattr(os, "geteuid", None)
    if (
        not path.is_absolute()
        or not isinstance(nofollow, int)
        or not isinstance(nonblock, int)
        or not callable(geteuid)
    ):
        raise QdrantCredentialError("当前平台不支持安全 Qdrant 文件 Secret")
    try:
        # 类型尚未验证，不能在 FIFO 打开阶段等待写端而绕过后续拒绝。
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | nofollow | nonblock)
    except OSError:
        raise QdrantCredentialError("Qdrant 写 JWT 文件不可安全打开") from None
    try:
        before = os.fstat(descriptor)
        named_before = os.stat(path, follow_symlinks=False)
        _validate_secret_stat(before, effective_uid=geteuid())
        if not same_file_snapshot_v1(before, named_before):
            raise QdrantCredentialError("Qdrant 写 JWT 文件路径身份不稳定")
        remaining = before.st_size
        body = bytearray()
        while remaining:
            chunk = os.read(descriptor, min(remaining, 4096))
            if not chunk:
                raise QdrantCredentialError("Qdrant 写 JWT 文件读取提前结束")
            body.extend(chunk)
            remaining -= len(chunk)
        if os.read(descriptor, 1):
            raise QdrantCredentialError("Qdrant 写 JWT 文件在读取期间增长")
        after = os.fstat(descriptor)
        named_after = os.stat(path, follow_symlinks=False)
        if not same_file_snapshot_v1(before, after) or not same_file_snapshot_v1(after, named_after):
            raise QdrantCredentialError("Qdrant 写 JWT 文件在读取期间变化")
        return bytes(body)
    except QdrantCredentialError:
        raise
    except OSError:
        raise QdrantCredentialError("Qdrant 写 JWT 文件稳定读取失败") from None
    finally:
        with suppress(OSError):
            os.close(descriptor)


def _validate_secret_stat(value: os.stat_result, *, effective_uid: int) -> None:
    """要求 Secret 为当前有效 UID 所有、单链接且权限为 0400 的普通文件；不取得独占锁。"""

    if not stat.S_ISREG(value.st_mode) or value.st_nlink != 1:
        raise QdrantCredentialError("Qdrant 写 JWT 必须是单链接普通文件")
    if stat.S_IMODE(value.st_mode) != 0o400 or value.st_uid != effective_uid:
        raise QdrantCredentialError("Qdrant 写 JWT 必须由当前有效 UID 所有且权限为 0400")
    if not 0 < value.st_size <= MAXIMUM_SECRET_BYTES:
        raise QdrantCredentialError("Qdrant 写 JWT 文件大小无效")


def require_collection_ref(value: str) -> None:
    """拒绝不能由冻结空间和尝试 UUID 构成的路径片段。

    参数:
        value（str）表示已由上层任务或知识版本绑定的集合标识。
    """

    if not isinstance(value, str) or RETRIEVAL_COLLECTION.fullmatch(value) is None:
        raise ValueError("Qdrant collection_ref 不符合构建集合模板")


def encode_json_object(value: JsonObject) -> bytes:
    """编码有界请求，拒绝 NaN、不可序列化值和过深对象。

    参数:
        value（JsonObject）表示调用方已经选定字段的请求对象，不在此处决定操作权限。
    返回:
        bytes: 通过节点、深度、有限数及字节上限检查的 UTF-8 JSON。
    """

    validate_json_tree(value)
    try:
        raw = json.dumps(
            value,
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
        ).encode("utf-8", errors="strict")
    except (TypeError, ValueError, RecursionError):
        raise ValueError("Qdrant 请求不是严格有界 JSON 对象") from None
    if len(raw) > _MAXIMUM_REQUEST_BYTES:
        raise ValueError("Qdrant 请求超过固定字节上限")
    return raw


def require_json_media_type(response: _ResponseBody) -> None:
    """只接受未压缩的 JSON 响应。

    参数:
        response（_ResponseBody）表示调用方已发出的请求响应，仅消费其头部。
    """

    content_encoding = response.headers.get("Content-Encoding")
    if content_encoding not in {None, "", "identity"}:
        raise QdrantUpstreamUnavailable("content_encoding_rejected")
    media_type = response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
    if media_type != "application/json":
        raise QdrantUpstreamUnavailable("content_type_rejected")


async def read_bounded_body(response: _ResponseBody, maximum_bytes: int) -> bytes:
    """累计响应块字节，遇到超限块即失败并停止拉取；不把截断前缀当作成功响应返回。

    参数:
        response（_ResponseBody）表示调用方已经建立且负责关闭的响应字节流。
        maximum_bytes（int）表示当前操作合同允许的总响应字节上限。
    返回:
        bytes: 非空且未超过上限的完整响应正文。
    """

    body = bytearray()
    async for chunk in response.aiter_bytes():
        if len(body) + len(chunk) > maximum_bytes:
            raise QdrantUpstreamUnavailable("response_too_large")
        body.extend(chunk)
    if not body:
        raise QdrantUpstreamUnavailable("empty_response")
    return bytes(body)


def decode_json_object(raw: bytes) -> JsonObject:
    """严格解码 Qdrant 对象并限制树深与节点数。

    参数:
        raw（bytes）表示已由响应读取器限制总长度的原 UTF-8 JSON 字节。
    返回:
        JsonObject: 拒绝重复键、非有限数和过深结构后的字符串键根对象。
    """

    try:
        decoded: object = json.loads(
            raw.decode("utf-8", errors="strict"),
            object_pairs_hook=unique_json_object,
            parse_constant=reject_json_number,
        )
    except (ValueError, RecursionError):
        raise ValueError("Qdrant 响应不是严格 JSON") from None
    if not isinstance(decoded, dict):
        raise ValueError("Qdrant 响应根必须为对象")
    validate_json_tree(decoded)
    return copy_json_object(decoded)


def decode_jwt_object(segment: str, *, field_name: str) -> JsonObject:
    """解码规范 base64url JSON 对象并拒绝重复键和非整数数值。"""
    raw = decode_jwt_segment(segment, field_name=field_name)
    try:
        decoded: object = json.loads(
            raw.decode("utf-8", errors="strict"),
            object_pairs_hook=unique_json_object,
            parse_float=reject_json_number,
            parse_constant=reject_json_number,
        )
        if not isinstance(decoded, dict):
            raise QdrantCredentialError(f"Qdrant JWT {field_name} 必须为对象")
        validate_json_tree(decoded)
        return copy_json_object(decoded)
    except (ValueError, RecursionError):
        raise QdrantCredentialError(f"Qdrant JWT {field_name} 不是严格 JSON 对象") from None


def decode_jwt_segment(segment: str, *, field_name: str) -> bytes:
    """只接受无填充且可原样往返的 JWT base64url 段。"""
    if not segment or _BASE64URL_PATTERN.fullmatch(segment) is None:
        raise QdrantCredentialError(f"Qdrant JWT {field_name} 不是规范 base64url")
    padding = "=" * ((4 - len(segment) % 4) % 4)
    try:
        decoded = base64.urlsafe_b64decode(segment + padding)
    except ValueError:
        raise QdrantCredentialError(f"Qdrant JWT {field_name} 不是规范 base64url") from None
    encoded = base64.urlsafe_b64encode(decoded).rstrip(b"=").decode("ascii")
    if encoded != segment:
        raise QdrantCredentialError(f"Qdrant JWT {field_name} 不是规范 base64url")
    return decoded


def unique_json_object(pairs: list[tuple[str, object]]) -> JsonObject:
    """在响应或 JWT 的 JSON 解析阶段拒绝重复键。

    参数:
        pairs（list[tuple[str, object]]）表示解码器保留原顺序的对象键值对。
    返回:
        JsonObject: 键无重复的对象；重复时抛出 ValueError。
    """

    result: JsonObject = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate_json_key")
        result[key] = value
    return result


def copy_json_object(value: object) -> JsonObject:
    """复制已验证的根对象，并以逐键检查向静态类型暴露真实边界。

    参数:
        value（object）表示已经经过结构检查、仍需确认根与键类型的解码结果。
    返回:
        JsonObject: 字符串键根对象的浅复制，不重新验证嵌套业务字段。
    """

    if not isinstance(value, dict):
        raise ValueError("JSON 根必须为对象")
    result: JsonObject = {}
    for key, nested in value.items():
        if not isinstance(key, str):
            raise ValueError("JSON 对象键必须为字符串")
        result[key] = nested
    return result


def validate_json_tree(root: object) -> None:
    """迭代检查已有 JSON 树的深度、节点数及值类型；响应解析本身先由解码器执行。

    参数:
        root（object）表示请求或解码后响应的根对象，不承担字段授权或业务语义检查。
    """

    stack: list[tuple[object, int]] = [(root, 1)]
    nodes = 0
    while stack:
        value, depth = stack.pop()
        nodes += 1
        if nodes > _MAXIMUM_JSON_NODES or depth > _MAXIMUM_JSON_DEPTH:
            raise ValueError("JSON 树超过固定结构上限")
        if isinstance(value, dict):
            if any(not isinstance(key, str) for key in value):
                raise ValueError("JSON 对象键必须为字符串")
            stack.extend((nested, depth + 1) for nested in value.values())
        elif isinstance(value, list | tuple):
            stack.extend((nested, depth + 1) for nested in value)
        elif value is None or isinstance(value, str | bool):
            continue
        elif isinstance(value, int | float):
            # JSON 整数可能合法但超出浮点范围；拒绝仍须进入调用方既有错误分类。
            try:
                finite = math.isfinite(value)
            except OverflowError:
                raise ValueError("JSON 树包含超出有限数范围的整数") from None
            if not finite:
                raise ValueError("JSON 树包含非法值")
        else:
            raise ValueError("JSON 树包含非法值")


def reject_json_number(_value: str) -> NoReturn:
    """拒绝本回调收到的数字：JWT 解码用于浮点与非有限常量，响应解码仅用于非有限常量。

    参数:
        _value（str）表示解码器发现的数字原文本，本函数始终抛出 ValueError。
    """

    raise ValueError("invalid_jwt_number")
