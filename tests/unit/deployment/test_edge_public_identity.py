"""验证 TLS 公共身份文档与生产宿主文件边界。"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from agent_contracts.deployment.configuration import DEPLOYMENT_EDGE_PUBLIC_IDENTITY_BINDING
from agent_contracts.edge_public_identity import (
    EDGE_PUBLIC_IDENTITY_SCHEMA,
    EdgePublicIdentityContractError,
    EdgePublicIdentityDocument,
    parse_edge_public_identity_bytes,
    render_edge_public_identity,
)
from deploy import edge_public_identity as identity_file


def test_public_identity_round_trip_preserves_only_external_ipv4() -> None:
    """规范文档不得混入宿主监听地址、端口或调用来源。"""

    raw = render_edge_public_identity(
        EdgePublicIdentityDocument(public_ipv4s=("198.51.100.30",))
    )

    assert parse_edge_public_identity_bytes(raw).public_ipv4s == ("198.51.100.30",)
    assert json.loads(raw) == {
        "schema": EDGE_PUBLIC_IDENTITY_SCHEMA,
        "public_ipv4s": ["198.51.100.30"],
    }


def test_identity_covers_full_set_and_rejects_retired_single_identity() -> None:
    """身份集合顺序规范化；旧结构和重复身份直接拒绝。"""
    raw = b'{"public_ipv4":"198.51.100.30","schema":"lyraflockEdgePublicIdentity/v1"}\n'
    with pytest.raises(EdgePublicIdentityContractError):
        parse_edge_public_identity_bytes(raw)
    new = EdgePublicIdentityDocument(("198.51.100.31", "198.51.100.30"))
    assert parse_edge_public_identity_bytes(render_edge_public_identity(new)).public_ipv4s == (
        "198.51.100.30", "198.51.100.31")
    with pytest.raises(EdgePublicIdentityContractError):
        render_edge_public_identity(EdgePublicIdentityDocument(("198.51.100.30", "198.51.100.30")))


@pytest.mark.parametrize(
    "document",
    (
        {},
        {"schema": "other/v1", "public_ipv4s": ["198.51.100.30"]},
        {
            "schema": EDGE_PUBLIC_IDENTITY_SCHEMA,
            "public_ipv4s": ["127.0.0.1"],
        },
        {
            "schema": EDGE_PUBLIC_IDENTITY_SCHEMA,
            "public_ipv4s": ["198.51.100.030"],
        },
        {
            "schema": EDGE_PUBLIC_IDENTITY_SCHEMA,
            "public_ipv4s": ["198.51.100.30"],
            "port": 19081,
        },
    ),
)
def test_public_identity_rejects_open_or_unsafe_documents(
    document: object,
) -> None:
    """Schema、字段闭集和规范单播语义任一漂移均失败关闭。"""

    with pytest.raises(EdgePublicIdentityContractError):
        parse_edge_public_identity_bytes(json.dumps(document).encode())


@pytest.mark.parametrize(
    "raw",
    (
        b'{"schema":"lyraflockEdgePublicIdentity/v1","schema":"other/v1","public_ipv4":"198.51.100.30"}',
        b'{"schema":"lyraflockEdgePublicIdentity/v1","public_ipv4":NaN}',
    ),
)
def test_public_identity_rejects_ambiguous_json(raw: bytes) -> None:
    """重复键和非标准常量不得在字段校验前被解码器覆盖或接受。"""

    with pytest.raises(EdgePublicIdentityContractError):
        parse_edge_public_identity_bytes(raw)


def test_public_identity_loader_uses_canonical_digest_and_optional_host_check(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """plan 摘要只绑定身份语义，生产阶段另行强制宿主元数据。"""

    binding = DEPLOYMENT_EDGE_PUBLIC_IDENTITY_BINDING
    path = tmp_path / binding.canonical_file_name
    path.write_text(
        json.dumps(
            {
                "public_ipv4s": ["198.51.100.30"],
                "schema": EDGE_PUBLIC_IDENTITY_SCHEMA,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    unchecked = identity_file.load_edge_public_identity(
        tmp_path,
        require_host_contract=False,
    )
    calls: list[Path] = []
    monkeypatch.setattr(
        identity_file,
        "_require_host_contract",
        lambda candidate: calls.append(candidate),
    )
    checked = identity_file.load_edge_public_identity(
        tmp_path,
        require_host_contract=True,
    )

    canonical = render_edge_public_identity(
        EdgePublicIdentityDocument(public_ipv4s=("198.51.100.30",))
    )
    assert checked.digest == unchecked.digest == hashlib.sha256(canonical).hexdigest()
    assert checked.public_ipv4s == ("198.51.100.30",)
    assert calls == [path]
