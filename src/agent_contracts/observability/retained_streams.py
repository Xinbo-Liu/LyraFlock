"""保留日志的摘要与计数，以及容器观察的 JSON 和分帧读取。"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from json.encoder import encode_basestring
from typing import BinaryIO

from agent_contracts.foundation.strict_json import loads_strict_json
from agent_contracts.knowledge.primitives import canonical_json_bytes_v1, decode_canonical_json_object_v1

MAX_LOG_RECORD_BYTES = 4 * 1024 * 1024
MAX_RETAINED_BYTES = 1024 * 1024 * 1024
MAX_OBSERVATION_HEADER_BYTES = 4 * 1024 * 1024
_MAGIC = b"LFLOG1\n"
MAX_OBSERVATION_BYTES = MAX_RETAINED_BYTES + MAX_OBSERVATION_HEADER_BYTES + len(_MAGIC) + 1


@dataclass(frozen=True, slots=True)
class RetainedLogInventory:
    """单个服务保留日志的内容摘要、字节数和记录数。"""

    content_digest: str
    byte_count: int
    record_count: int


def measure_retained_streams(
    stderr: BinaryIO, stderr_size: int, stdout: BinaryIO, stdout_size: int, *,
    validate_record: Callable[[str], None] | None = None, copy_to: BinaryIO | None = None,
) -> RetainedLogInventory:
    """依次读取 stderr 和 stdout，按规范 JSON 计算内容摘要，可同时复制原文并逐行校验。"""
    if (any(type(n) is not int or n < 0 for n in (stderr_size, stdout_size))
            or stderr_size + stdout_size > MAX_RETAINED_BYTES):
        raise ValueError("application_retained_log_lengths_invalid")
    digest = hashlib.sha256(b'{"stderr":"')
    count = 0
    for stream, size, separator in ((stderr, stderr_size, b'","stdout":"'), (stdout, stdout_size, b'"}')):
        remaining = size
        while remaining:
            line = stream.readline(min(remaining, MAX_LOG_RECORD_BYTES + 1))
            if len(line) > MAX_LOG_RECORD_BYTES or not line.endswith(b"\n"):
                raise ValueError("application_log_record_incomplete_or_oversized")
            text = line.decode("utf-8")
            if validate_record is not None:
                validate_record(text)
            if copy_to is not None and copy_to.write(line) != len(line):
                raise OSError("application_log_short_write")
            digest.update(encode_basestring(text)[1:-1].encode("utf-8"))
            remaining -= len(line)
            count += 1
        digest.update(separator)
    return RetainedLogInventory("sha256:" + digest.hexdigest(), stderr_size + stdout_size, count)


def observation_header(document: Mapping[str, object]) -> bytes:
    """帧头只承载身份、流长度与维护结果，之后依序为两服务的 stderr 和 stdout。"""
    raw = canonical_json_bytes_v1(document)
    if len(raw) > MAX_OBSERVATION_HEADER_BYTES:
        raise ValueError("application_observation_header_oversized")
    return _MAGIC + raw + b"\n"


def read_observation_header(stream: BinaryIO, *, canonical_inline: bool = True) -> tuple[Mapping[str, object], bool]:
    """读取有界 JSON 对象或规范分帧头。内嵌对象默认核对规范编码，分帧时流停在原始日志起点。"""
    first = stream.read(1)
    if first == _MAGIC[:1]:
        if first + stream.read(len(_MAGIC) - 1) != _MAGIC:
            raise ValueError("application_observation_format_invalid")
        raw = stream.readline(MAX_OBSERVATION_HEADER_BYTES + 1)
        if not raw.endswith(b"\n"):
            raise ValueError("application_observation_header_invalid")
        return decode_canonical_json_object_v1(raw[:-1], field_name="retained log header"), True
    raw = first + stream.read(MAX_OBSERVATION_HEADER_BYTES)
    if len(raw) > MAX_OBSERVATION_HEADER_BYTES:
        raise ValueError("application_maintenance_request_too_large")
    if canonical_inline:
        return decode_canonical_json_object_v1(raw, field_name="application host observation"), False
    value = loads_strict_json(raw.decode("utf-8"))
    if not isinstance(value, Mapping):
        raise ValueError("application_maintenance_request_invalid")
    return value, False
