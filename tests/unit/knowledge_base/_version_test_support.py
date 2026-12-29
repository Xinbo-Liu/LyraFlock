"""提供跨知识库通用测试复用的中性版本样本与基线构造器。"""

from __future__ import annotations

from typing import Final

from knowledge_base.domain.foundation.version import KnowledgeContractBaselineV1

GENERIC_DOCUMENT_VERSION: Final[str] = "v9.8.7"
ALTERNATE_DOCUMENT_VERSION: Final[str] = "v9.8.6"
FOREIGN_DOCUMENT_VERSION: Final[str] = "v9.9.9"


def make_knowledge_contract_baseline(
    candidate_lock_digest: str,
    version_manifest_digest: str,
    *,
    document_version: str = GENERIC_DOCUMENT_VERSION,
    vector_profile_digest: str = "sha256:" + "c" * 64,
) -> KnowledgeContractBaselineV1:
    """以显式发布摘要、中性版本和索引身份构造通用知识合同基线。"""

    return KnowledgeContractBaselineV1(
        document_version=document_version,
        candidate_lock_digest=candidate_lock_digest,
        version_manifest_digest=version_manifest_digest,
        vector_profile_digest=vector_profile_digest,
    )
