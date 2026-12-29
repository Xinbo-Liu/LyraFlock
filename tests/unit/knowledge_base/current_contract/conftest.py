"""为当前合同子树提供真实候选与 owner 的进程级只读快照。"""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping
from pathlib import Path
from types import MappingProxyType
from typing import Any

import pytest

from scripts.docs.knowledge_base.documents.filesystem_snapshot import (
    KnowledgeRootSnapshot,
    validate_knowledge_root,
)
from scripts.docs.knowledge_base.documents.markdown_syntax import _document_anchors
from scripts.docs.knowledge_base.documents.owner_registry import (
    build_owner_anchor_targets,
    parse_contract_owner_registry,
)
from scripts.docs.knowledge_base.documents.paths import (
    CANDIDATE_LOCK_PATH,
    KNOWLEDGE_ROOT_RELATIVE_PATH,
)
from scripts.docs.knowledge_base.schema.primitives import ContractOwnerRecord

_REPOSITORY_ROOT = Path(__file__).resolve().parents[4]


@pytest.fixture(scope="session")
def current_contract_root_snapshot() -> Iterator[KnowledgeRootSnapshot]:
    """从同一份已核验的合同快照取样，在会话结束时复核文件身份。"""

    snapshot = validate_knowledge_root(
        _REPOSITORY_ROOT / KNOWLEDGE_ROOT_RELATIVE_PATH,
        repository_root=_REPOSITORY_ROOT,
    )
    yield snapshot
    snapshot.require_unchanged()


@pytest.fixture(scope="session")
def candidate_payload(current_contract_root_snapshot: KnowledgeRootSnapshot) -> bytes:
    """返回合同快照中的候选锁原文。"""
    return current_contract_root_snapshot.selected_snapshot.payloads[CANDIDATE_LOCK_PATH]


@pytest.fixture
def candidate_document(candidate_payload: bytes) -> dict[str, Any]:
    """为会修改候选字段的用例解析独立的 JSON 对象。"""
    document = json.loads(candidate_payload)
    if not isinstance(document, dict):
        raise TypeError("候选锁根必须是 JSON 对象")
    return document


@pytest.fixture(scope="session")
def owner_sources_snapshot(current_contract_root_snapshot: KnowledgeRootSnapshot) -> Mapping[str, str]:
    """从候选锁所属快照读取 Markdown，按合同相对路径索引。"""
    return MappingProxyType({
        path.as_posix(): payload.decode("utf-8")
        for path, payload in current_contract_root_snapshot.selected_snapshot.payloads.items()
        if path.suffix == ".md"
    })


@pytest.fixture
def owner_sources(owner_sources_snapshot: Mapping[str, str]) -> dict[str, str]:
    """为固定合同 owner 文档单点变异返回独立浅拷贝。"""

    return dict(owner_sources_snapshot)


@pytest.fixture(scope="session")
def owner_context(
    owner_sources_snapshot: Mapping[str, str],
) -> tuple[Mapping[str, ContractOwnerRecord], Mapping[str, frozenset[str]]]:
    """用同一批 Markdown 生成 owner 注册表和可引用的锚点。"""
    source = owner_sources_snapshot["specifications/README.md"]
    records = parse_contract_owner_registry(source)
    anchors = {
        relative_path: _document_anchors(
            document_source,
            path=relative_path,
        )
        for relative_path, document_source in owner_sources_snapshot.items()
    }
    return (
        MappingProxyType({record.contract_id: record for record in records}),
        MappingProxyType(build_owner_anchor_targets(records, document_anchors=anchors)),
    )
