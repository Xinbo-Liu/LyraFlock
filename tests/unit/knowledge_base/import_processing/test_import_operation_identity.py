"""验证父操作身份只有一套领域编码、解析与摘要语义。"""

from __future__ import annotations

import subprocess
import sys
from hashlib import sha256
from pathlib import Path

import pytest

from agent_contracts.knowledge.primitives import (
    KnowledgeContractError,
    canonical_json_bytes_v1,
    decode_json_object_v1,
)
from knowledge_base.domain.import_processing.import_operation_identity import (
    ImportOperationIdentityV1,
    decode_import_operation_identity_v1,
)

_OPERATION_REF = "018f0a12-3456-7001-8000-000000000001"
_STARTED_NS = 1_000_000_000
_DEADLINE_NS = _STARTED_NS + 691_200 * 1_000_000_000


def test_operation_identity_round_trips_canonical_wire_and_digest() -> None:
    """验证操作身份规范编码可往返解析，且摘要覆盖同一字节。"""
    identity = ImportOperationIdentityV1(
        operation_ref=_OPERATION_REF,
        parent_started_boottime_ns=_STARTED_NS,
        parent_deadline_boottime_ns=_DEADLINE_NS,
    )

    assert decode_import_operation_identity_v1(identity.canonical_bytes) == identity
    assert b'"parent_started_boottime_ns":"1000000000"' in identity.canonical_bytes
    assert identity.digest == "sha256:" + sha256(identity.canonical_bytes).hexdigest()


@pytest.mark.parametrize(
    "raw",
    (
        canonical_json_bytes_v1(
            {
                "operation_ref": _OPERATION_REF,
                "parent_deadline_boottime_ns": str(_DEADLINE_NS),
                "parent_started_boottime_ns": _STARTED_NS,
                "schema_version": 1,
            }
        ),
        canonical_json_bytes_v1(
            {
                "operation_ref": _OPERATION_REF,
                "parent_deadline_boottime_ns": str(_DEADLINE_NS),
                "parent_started_boottime_ns": f"0{_STARTED_NS}",
                "schema_version": 1,
            }
        ),
        canonical_json_bytes_v1(
            {
                "extra": None,
                "operation_ref": _OPERATION_REF,
                "parent_deadline_boottime_ns": str(_DEADLINE_NS),
                "parent_started_boottime_ns": str(_STARTED_NS),
                "schema_version": 1,
            }
        ),
    ),
)
def test_operation_identity_rejects_noncanonical_or_nonclosed_wire(raw: bytes) -> None:
    """验证操作身份拒绝非规范数字与包含额外字段的传输对象。"""
    with pytest.raises(KnowledgeContractError):
        decode_import_operation_identity_v1(raw)


@pytest.mark.parametrize("shape", ("integer", "nested"))
def test_operation_identity_maps_interpreter_json_limits_to_contract_error(shape: str) -> None:
    """超长整数和超深 JSON 都必须在真实身份入口返回领域拒绝。"""

    if shape == "integer":
        digits = max(640, sys.get_int_max_str_digits()) + 1
        raw = b'{"schema_version":' + b"9" * digits + b"}"
    else:
        # 递归极限属于解释器；隔离测量，避免 coverage/pytest 的异常钩子占用同一极限栈。
        program = """
import sys
sys.path.insert(0, sys.argv[1])
from agent_contracts.knowledge.primitives import KnowledgeContractError
from knowledge_base.domain.import_processing.import_operation_identity import decode_import_operation_identity_v1
depth = sys.getrecursionlimit() + 10
raw = b'{"extra":' + b"[" * depth + b"0" + b"]" * depth + b"}"
try:
    decode_import_operation_identity_v1(raw)
except KnowledgeContractError as error:
    assert isinstance(error.__cause__, RecursionError)
else:
    raise AssertionError("超深 JSON 未被领域入口拒绝")
print("contract_error")
"""
        result = subprocess.run(
            [sys.executable, "-IBS", "-c", program, str(Path(__file__).resolve().parents[4] / "src")],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", timeout=10,
        )
        assert result.returncode == 0, result.stderr
        assert result.stderr == ""
        assert result.stdout == "contract_error\n"
        return
    with pytest.raises(KnowledgeContractError):
        decode_import_operation_identity_v1(raw)


def test_operation_identity_maps_canonical_reencoding_depth_to_contract_error() -> None:
    """JSON 解码可完成但规范化递归预算不足时，也不能泄漏 RecursionError。"""

    depth = sys.getrecursionlimit() // 2
    raw = b'{"extra":' + b"[" * depth + b"0" + b"]" * depth + b"}"
    assert "extra" in decode_json_object_v1(raw, field_name="identity")
    with pytest.raises(KnowledgeContractError):
        decode_import_operation_identity_v1(raw)


@pytest.mark.parametrize(
    ("raw", "reason"),
    (
        (b'{"x":1,"x":2}', "重复键"),
        (b'{"x":0.5}', "浮点数或非有限数"),
        (b'{"x":NaN}', "浮点数或非有限数"),
        (b'{"x":Infinity}', "浮点数或非有限数"),
        (b"\xef\xbb\xbf{}", "BOM"),
        (b"[]", "必须是 JSON 对象"),
        (b"{", "不是严格 UTF-8 JSON 对象"),
        (b'{"x":"\xff"}', "不是严格 UTF-8 JSON 对象"),
    ),
)
def test_operation_wire_preserves_specific_json_contract_failures(raw: bytes, reason: str) -> None:
    """异常收口不得吞掉重复键、数字、编码与根类型的既有明确分类。"""

    with pytest.raises(KnowledgeContractError, match=reason):
        decode_import_operation_identity_v1(raw)
