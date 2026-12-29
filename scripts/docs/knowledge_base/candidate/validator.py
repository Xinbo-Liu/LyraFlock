"""依次校验候选锁的结构、版本、制品、策略、关系和所有权引用。"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from scripts.docs.knowledge_base.candidate.artifacts import validate_artifact_identities
from scripts.docs.knowledge_base.candidate.loader import load_candidate_lock
from scripts.docs.knowledge_base.candidate.policy_bindings import validate_policy_bindings
from scripts.docs.knowledge_base.candidate.references import validate_candidate_references
from scripts.docs.knowledge_base.candidate.relations import validate_candidate_relations
from scripts.docs.knowledge_base.candidate.structure import validate_candidate_structure
from scripts.docs.knowledge_base.schema.primitives import ContractOwnerRecord, KnowledgeContractError


def validate_candidate_lock(
    payload: bytes,
    *,
    expected_document_version: str,
    owners: Mapping[str, ContractOwnerRecord],
    owner_anchor_targets: Mapping[str, frozenset[str]],
) -> dict[str, Any]:
    """从当前候选自身证明结构、制品、策略、关系与引用全部成立。

    参数:
        payload（bytes）表示当前合同包中的候选锁原始字节。
        expected_document_version（str）表示受信发布快照选择的合同版本。
        owners（Mapping[str, ContractOwnerRecord]）表示当前合同 owner 注册表。
        owner_anchor_targets（Mapping[str, frozenset[str]]）表示当前文档实际可达的 owner 锚点。

    返回:
        dict[str, Any]: 已通过当前状态全部组合检查的候选对象。
    """

    root = load_candidate_lock(payload)
    validate_candidate_structure(root)
    if root.get("document_version") != expected_document_version:
        raise KnowledgeContractError("候选锁 document_version 必须逐字等于发布身份版本")
    validate_artifact_identities(root)
    validate_policy_bindings(root)
    validate_candidate_relations(root)
    validate_candidate_references(
        root,
        owners=owners,
        owner_anchor_targets=owner_anchor_targets,
    )
    return root
