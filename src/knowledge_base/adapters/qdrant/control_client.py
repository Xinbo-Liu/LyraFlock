"""在已绑定数据网络内执行有界 Qdrant 控制请求，供控制任务和显式元数据维护共用。"""

from __future__ import annotations

import http.client
import json
from collections.abc import Mapping
from typing import Final

from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from knowledge_base.domain.execution.service_endpoints import KnowledgeServiceEndpointsV1

__all__ = ("QdrantControlClientV1", "QdrantControlError")

_MAXIMUM_JSON_BYTES: Final[int] = 8_388_608


class QdrantControlError(RuntimeError):
    """表示固定输入、Qdrant 响应或后置条件无法形成权威结果。"""


class QdrantControlClientV1:
    """只连接冻结数据网 IP，不读取代理、环境或自由 URL。"""

    def __init__(
        self,
        *,
        endpoints: KnowledgeServiceEndpointsV1,
        management_key: bytes | None = None,
        observer_bearer: str | None = None,
    ) -> None:
        if not isinstance(endpoints, KnowledgeServiceEndpointsV1) or (management_key is None) is (
            observer_bearer is None
        ):
            raise QdrantControlError("qdrant upstream binding invalid")
        self._host = endpoints.qdrant_host
        self._port = endpoints.qdrant_port
        self._authority = endpoints.qdrant_authority
        self._management_key = None if management_key is None else management_key.decode("ascii", errors="strict")
        self._observer_bearer = observer_bearer

    def request(
        self,
        method: str,
        path: str,
        *,
        body: Mapping[str, object] | None = None,
        bearer: str | None = None,
        allowed_statuses: frozenset[int] = frozenset({200}),
    ) -> tuple[int, Mapping[str, object] | None]:
        """发送有界 JSON 请求并拒绝跳转、超大响应和非对象响应。"""

        if method not in {"DELETE", "GET", "POST", "PUT", "PATCH"} or not path.startswith("/"):
            raise QdrantControlError("qdrant request invalid")
        encoded = None if body is None else canonical_json_bytes_v1(body)
        headers = {
            "Accept": "application/json",
            "Connection": "close",
            "Host": self._authority,
        }
        if encoded is not None:
            headers["Content-Type"] = "application/json"
            headers["Content-Length"] = str(len(encoded))
        effective_bearer = bearer or self._observer_bearer
        if effective_bearer is not None:
            headers["Authorization"] = "Bearer " + effective_bearer
        elif self._management_key is not None:
            headers["api-key"] = self._management_key
        else:
            raise QdrantControlError("qdrant credential unavailable")
        connection = http.client.HTTPConnection(self._host, self._port, timeout=10)
        try:
            connection.request(method, path, body=encoded, headers=headers)
            response = connection.getresponse()
            raw = response.read(_MAXIMUM_JSON_BYTES + 1)
            status_code = response.status
        except (OSError, http.client.HTTPException, UnicodeError):
            raise QdrantControlError("qdrant unavailable") from None
        finally:
            connection.close()
        if len(raw) > _MAXIMUM_JSON_BYTES or status_code not in allowed_statuses:
            raise QdrantControlError("qdrant response invalid")
        # 凭据负向探测只采用已允许的 HTTP 拒绝状态；Qdrant 认证失败正文可以是纯文本。
        if not raw or status_code in {401, 403}:
            return status_code, None
        try:
            document = json.loads(raw)
        except (UnicodeError, json.JSONDecodeError):
            raise QdrantControlError("qdrant response invalid") from None
        if not isinstance(document, Mapping):
            raise QdrantControlError("qdrant response invalid")
        return status_code, document
