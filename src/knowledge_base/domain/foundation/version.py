"""当前知识合同身份的纯值对象。"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Final

from agent_contracts import release_identity
from agent_contracts.knowledge.primitives import canonical_json_bytes_v1

_SHA256_TEXT: Final[re.Pattern[str]] = re.compile(r"sha256:[0-9a-f]{64}")
_DOCUMENT_VERSION: Final[re.Pattern[str]] = re.compile(r"v(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)")


@dataclass(frozen=True, slots=True)
class KnowledgeContractBaselineV1:
    """候选锁与摘要清单共同证明的当前知识合同唯一输出。"""

    document_version: str
    candidate_lock_digest: str
    version_manifest_digest: str
    # 运行记录必须携带文件索引身份；授权及回执只携带三个发布身份字段。
    vector_profile_digest: str | None = field(default=None, compare=False)

    def __post_init__(self) -> None:
        """拒绝把任意文本伪装成版本或 SHA-256 身份。"""

        if _DOCUMENT_VERSION.fullmatch(self.document_version) is None:
            raise ValueError("document_version 不符合知识合同版本格式")
        if _SHA256_TEXT.fullmatch(self.candidate_lock_digest) is None:
            raise ValueError("candidate_lock_digest 不符合 SHA-256 格式")
        if _SHA256_TEXT.fullmatch(self.version_manifest_digest) is None:
            raise ValueError("version_manifest_digest 不符合 SHA-256 格式")
        if self.vector_profile_digest is not None and _SHA256_TEXT.fullmatch(self.vector_profile_digest) is None:
            raise ValueError("vector_profile_digest 不符合 SHA-256 格式")

    def to_json_object(self) -> dict[str, str]:
        """返回发布身份在跨进程合同中使用的三个字段。

        返回:
            dict[str, str]: 文档版本、候选锁摘要和版本清单摘要组成的闭集对象。
        """

        return {
            "document_version": self.document_version,
            "candidate_lock_digest": self.candidate_lock_digest,
            "version_manifest_digest": self.version_manifest_digest,
        }

    @property
    def canonical_bytes(self) -> bytes:
        """返回三个字段的 RFC 8785 规范字节。

        返回:
            bytes: 当前知识合同基线对象的规范 UTF-8 JSON 身份字节。
        """

        return canonical_json_bytes_v1(self.to_json_object())

    @property
    def runtime_bytes(self) -> bytes:
        """宿主管理的只读运行记录另外携带已核实的索引配置。"""
        if self.vector_profile_digest is None:
            raise ValueError("运行版本记录缺少文件索引身份")
        record = self.to_json_object()
        record["vector_profile_digest"] = self.vector_profile_digest
        return canonical_json_bytes_v1(record)


def require_release_selected_knowledge_contract_baseline_v1(value: object) -> KnowledgeContractBaselineV1:
    """只允许发布身份当前选定的知识库合同基线进入运行边界。

    参数:
        value（object）表示调用方提供且需要与发布身份重新绑定的未知基线值。

    返回:
        KnowledgeContractBaselineV1: 类型与文档版本均匹配当前发布选择的原基线对象。
    """

    if (
        not isinstance(value, KnowledgeContractBaselineV1)
        or value.document_version != selected_knowledge_base_contract_version_v1()
    ):
        raise ValueError("知识合同基线与发布身份选定合同不一致")
    return value


def selected_knowledge_base_contract_version_v1() -> str:
    """从生成的发布身份读取并验证唯一知识库合同选择。

    返回:
        str: 生成发布身份中格式有效的唯一知识库合同版本。
    """

    value = release_identity.KNOWLEDGE_BASE_CONTRACT_VERSION
    if not isinstance(value, str) or _DOCUMENT_VERSION.fullmatch(value) is None:
        raise ValueError("发布身份中的知识库合同版本无效")
    return value


__all__ = (
    "KnowledgeContractBaselineV1",
    "require_release_selected_knowledge_contract_baseline_v1",
    "selected_knowledge_base_contract_version_v1",
)
