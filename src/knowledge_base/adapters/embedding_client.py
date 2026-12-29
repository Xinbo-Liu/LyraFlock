"""嵌入协议装配边界。业务调用只传入已选定的网络和版本。"""

from knowledge_base.adapters.embedding_instance import installed_embedding_profile_v1
from knowledge_base.adapters.embedding_profile import EmbeddingProfileV1
from knowledge_base.domain.execution.service_endpoints import KnowledgeServiceEndpointsV1
from knowledge_base.ports.embedding import ManagedEmbeddingClientPort

__all__ = ("create_embedding_client_v1",)


def create_embedding_client_v1(*, endpoints: KnowledgeServiceEndpointsV1,
                               profile: EmbeddingProfileV1 | None = None) -> ManagedEmbeddingClientPort:
    """按已核验的协议选择客户端，不根据权重名称或调用方文本选择网络。"""
    active = profile or installed_embedding_profile_v1()
    if active.protocol == "tei_internal_http_v1":
        from knowledge_base.adapters.tei.client import FixedTeiEmbeddingClientV1

        return FixedTeiEmbeddingClientV1(endpoints=endpoints)
    raise ValueError("embedding_protocol_unsupported")
