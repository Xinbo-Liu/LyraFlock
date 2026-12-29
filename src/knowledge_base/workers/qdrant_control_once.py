"""执行冻结的五种 Qdrant 单次控制动作及其独立权威读回。"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import sys
from collections.abc import Mapping
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Final
from uuid import UUID

from agent_contracts.deployment.runtime_layout import (
    CONTAINER_SECRET_ROOT_PATH,
    KNOWLEDGE_PRODUCED_SECRET_ROOT_PATH,
    KNOWLEDGE_REQUEST_TARGET_PATH,
)
from agent_contracts.knowledge.primitives import canonical_json_bytes_v1, decode_canonical_json_object_v1
from knowledge_base.adapters.qdrant.collection_schema import (
    QDRANT_CREDENTIAL_PAYLOAD_FIELDS_V1,
    QDRANT_PAYLOAD_INDEX_FIELDS_V1,
    QDRANT_POINT_PAYLOAD_FIELDS_V1,
    expected_collection_schema_v1,
    expected_credential_collection_schema_v1,
    read_collection_schema_v1,
)
from knowledge_base.adapters.qdrant.control_client import QdrantControlClientV1, QdrantControlError
from knowledge_base.adapters.qdrant.descriptions import collection_description_metadata
from knowledge_base.adapters.qdrant.point_protocol import qdrant_observed_point_write_digest_v1
from knowledge_base.adapters.qdrant.protocol import (
    QdrantCredentialError,
    decode_jwt_segment,
    qdrant_build_access_v1,
    read_stable_secret,
)
from knowledge_base.domain.build.build_inventory import VectorInventoryAccumulatorV1
from knowledge_base.domain.execution.local_launcher import parse_one_shot_task_input_v1
from knowledge_base.domain.execution.service_endpoints import (
    KnowledgeServiceEndpointsV1,
    resolve_knowledge_service_endpoints_from_qdrant_binding_v1,
)
from knowledge_base.domain.execution.task_diagnostic import TaskDiagnosticRequestV1
from knowledge_base.domain.execution.task_result import require_producer_result_profile_v1
from knowledge_base.domain.foundation.collection_identity import RETRIEVAL_COLLECTION, credential_collection_ref
from knowledge_base.domain.governance.outbox import (
    OutboxTaskTypeV1,
    QdrantControlActionV1,
    parse_outbox_utc_timestamp_v1,
)
from knowledge_base.workers.one_shot_files import (
    ONE_SHOT_INPUT_PATH_V1,
    ONE_SHOT_OBSERVATION_REQUEST_PATH_V1,
    ONE_SHOT_PRODUCER_CONTEXT_PATH_V1,
    read_fixed_worker_file_v1,
    require_worker_observation_request_v1,
    run_task_diagnostic_once_v1,
    worker_result_writer_v1,
)

_REQUEST: Final[Path] = Path(KNOWLEDGE_REQUEST_TARGET_PATH)
_MANAGEMENT_KEY: Final[Path] = Path(CONTAINER_SECRET_ROOT_PATH / "qdrant_management_api_key")
_OBSERVER_TOKEN: Final[Path] = Path(CONTAINER_SECRET_ROOT_PATH / "qdrant_authoritative_observer_jwt")
_WRITER_TOKEN: Final[Path] = Path(CONTAINER_SECRET_ROOT_PATH / "qdrant_writer_jwt")
_SNAPSHOT_TOKEN: Final[Path] = Path(CONTAINER_SECRET_ROOT_PATH / "qdrant_snapshot_jwt")
_PRODUCED_ROOT: Final[Path] = Path(KNOWLEDGE_PRODUCED_SECRET_ROOT_PATH)
_SHA256: Final[re.Pattern[str]] = re.compile(r"sha256:[0-9a-f]{64}")
_ACTIONS: Final[frozenset[str]] = frozenset(
    {action.value for action in QdrantControlActionV1}
)
def run_qdrant_control_once_v1() -> None:
    """从统一 one-shot 固定文件协议选择 producer 或独立 observer，不接受 argv payload。"""

    task_input = parse_one_shot_task_input_v1(read_fixed_worker_file_v1(ONE_SHOT_INPUT_PATH_V1, 1_048_576))
    if task_input.task_code != OutboxTaskTypeV1.QDRANT_CONTROL.value:
        raise QdrantControlError("task code invalid")
    payload = _read_request_v1(task_input.task_input_object())
    action = _required_text_v1(payload, "action_code")
    if action not in _ACTIONS:
        raise QdrantControlError("action invalid")
    context, upstream = _read_producer_context_v1()
    try:
        observation_request = read_fixed_worker_file_v1(ONE_SHOT_OBSERVATION_REQUEST_PATH_V1, 65_536)
    except FileNotFoundError:
        observation_request = None
    if observation_request is not None:
        observer_token = _read_secret_v1(_OBSERVER_TOKEN).decode("ascii")
        _require_observer_token_binding_v1(
            observer_token,
            payload=payload,
            outbox_ref=task_input.outbox_ref,
            observed_at=datetime.now(UTC),
        )
        client = QdrantControlClientV1(
            endpoints=upstream,
            observer_bearer=observer_token,
        )
        _run_observer_v1(
            client=client,
            task_input=task_input,
            payload=payload,
            context=context,
            observation_request=observation_request,
        )
        return
    with worker_result_writer_v1(
        task=task_input, artifact_digest=str(context["producer_artifact_digest"]),
        result_profile_id="qdrant-control", observation_identity=None,
    ) as report:
        management_key = bytearray(_read_secret_v1(_MANAGEMENT_KEY))
        try:
            client = QdrantControlClientV1(
                endpoints=upstream,
                management_key=bytes(management_key),
            )
            result = _apply_or_observe_action_v1(
                client=client,
                task_input=task_input,
                payload=payload,
                mutate=True,
            )
            report.succeed(result)
        finally:
            management_key[:] = b"\x00" * len(management_key)



def _run_observer_v1(
    *,
    client: QdrantControlClientV1,
    task_input: object,
    payload: Mapping[str, object],
    context: Mapping[str, object],
    observation_request: bytes,
) -> None:
    """复用统一 observer 身份与结果协议，只负责重新读取 Qdrant 业务后置条件。"""

    from knowledge_base.domain.execution.local_launcher import OneShotTaskInputV1

    if not isinstance(task_input, OneShotTaskInputV1):
        raise QdrantControlError("task input invalid")
    expected_names = require_producer_result_profile_v1(
        OutboxTaskTypeV1.QDRANT_CONTROL, task_input=payload,
    ).result_field_names
    observation_identity = require_worker_observation_request_v1(
        observation_request,
        task=task_input,
        profile_digest=str(context["producer_profile_digest"]),
        result_profile_id="qdrant-control",
        field_names=expected_names,
    )
    with worker_result_writer_v1(
        task=task_input, artifact_digest=str(context["producer_artifact_digest"]),
        result_profile_id="qdrant-control", observation_identity=observation_identity,
    ) as report:
        result = _apply_or_observe_action_v1(
            client=client,
            task_input=task_input,
            payload=payload,
            mutate=False,
        )
        report.succeed(result)



def _read_producer_context_v1() -> tuple[Mapping[str, object], KnowledgeServiceEndpointsV1]:
    """读取宿主按已验证 profile 写入的两套获准 Qdrant 上游之一。"""

    context = decode_canonical_json_object_v1(
        read_fixed_worker_file_v1(ONE_SHOT_PRODUCER_CONTEXT_PATH_V1, 65_536),
        field_name="producer context",
    )
    if (
        set(context)
        != {
            "schema_version",
            "producer_artifact_digest",
            "producer_profile_digest",
            "task_result_profile_id",
            "qdrant_upstream",
        }
        or type(context.get("schema_version")) is not int
        or context.get("schema_version") != 1
        or context.get("task_result_profile_id") != "qdrant-control"
        or any(
            not isinstance(context.get(field), str)
            or _SHA256.fullmatch(str(context[field])) is None
            for field in ("producer_artifact_digest", "producer_profile_digest")
        )
    ):
        raise QdrantControlError("producer context invalid")
    return context, _resolve_context_upstream_v1(context)


def _resolve_context_upstream_v1(context: Mapping[str, object]) -> KnowledgeServiceEndpointsV1:
    """生产和独立诊断共用经宿主冻结的 Qdrant 连接解释。"""
    upstream = context.get("qdrant_upstream")
    if not isinstance(upstream, Mapping) or set(upstream) != {"endpoints", "host", "port", "authority"}:
        raise QdrantControlError("qdrant upstream binding invalid")
    host = upstream.get("host")
    port = upstream.get("port")
    authority = upstream.get("authority")
    try:
        endpoints = resolve_knowledge_service_endpoints_from_qdrant_binding_v1(
            host=host,
            port=port,
            authority=authority,
            expected=KnowledgeServiceEndpointsV1.from_json_object(upstream["endpoints"]),
        )
    except ValueError:
        raise QdrantControlError("qdrant upstream binding invalid") from None
    return endpoints


def _require_observer_token_binding_v1(
    token: str,
    *,
    payload: Mapping[str, object],
    outbox_ref: str,
    observed_at: datetime,
) -> None:
    """先约束 observer JWT 权限声明，再由后续只读 GET 交给 Qdrant 验签。"""

    segments = token.split(".")
    if len(segments) != 3:
        raise QdrantControlError("observer credential invalid")
    try:
        header_bytes = decode_jwt_segment(segments[0], field_name="header")
        claims_bytes = decode_jwt_segment(segments[1], field_name="claims")
        signature = decode_jwt_segment(segments[2], field_name="signature")
        header = json.loads(header_bytes)
        claims = json.loads(claims_bytes)
    except (ValueError, QdrantCredentialError):
        raise QdrantControlError("observer credential invalid") from None
    if (
        header != {"alg": "HS256", "typ": "JWT"}
        or canonical_json_bytes_v1(header) != header_bytes
        or not isinstance(claims, Mapping)
        or canonical_json_bytes_v1(claims) != claims_bytes
        or len(signature) != hashlib.sha256().digest_size
    ):
        raise QdrantControlError("observer credential invalid")
    collection = _collection_v1(payload)
    expected_access: list[dict[str, str]] = [{"collection": collection, "access": "r"}]
    if payload.get("action_code") in {
        QdrantControlActionV1.WRITER_CREDENTIAL_ISSUE.value,
        QdrantControlActionV1.WRITER_CREDENTIAL_REVOKE.value,
    }:
        expected_access.append({"collection": _credential_collection_v1(collection), "access": "r"})
    expires = claims.get("exp")
    now = int(observed_at.astimezone(UTC).timestamp())
    if (
        set(claims) != {"sub", "exp", "access"}
        or claims.get("sub") != "authoritative-observer:" + outbox_ref
        or type(expires) is not int
        or expires <= now
        or expires > now + 60
        or claims.get("access") != expected_access
    ):
        raise QdrantControlError("observer credential scope invalid")


def _apply_or_observe_action_v1(
    *,
    client: QdrantControlClientV1,
    task_input: object,
    payload: Mapping[str, object],
    mutate: bool,
) -> Mapping[str, object]:
    """对五动作执行副作用或只读重建，并返回同一权威后置条件。"""

    from knowledge_base.domain.execution.local_launcher import OneShotTaskInputV1

    if not isinstance(task_input, OneShotTaskInputV1):
        raise QdrantControlError("task input invalid")
    action = _required_text_v1(payload, "action_code")
    target_ref = _required_text_v1(payload, "target_ref")
    if action == QdrantControlActionV1.BUILD_COLLECTION_CREATE.value:
        collection = _collection_v1(payload)
        if target_ref != collection:
            raise QdrantControlError("target invalid")
        if mutate:
            _create_collection_v1(client, collection)
        observed_schema = _read_collection_schema_v1(client, collection)
        matches = observed_schema == expected_collection_schema_v1()
        observed = {"collection_ref": collection, "schema": observed_schema}
        return _base_result_v1(action, target_ref, matches, observed)
    if action == QdrantControlActionV1.COLLECTION_DELETE.value:
        collection = _collection_v1(payload)
        if target_ref != collection:
            raise QdrantControlError("target invalid")
        if mutate:
            client.request(
                "DELETE",
                f"/collections/{collection}?timeout=60",
                allowed_statuses=frozenset({200, 404}),
            )
        absent = _collection_absent_v1(client, collection)
        return _base_result_v1(action, target_ref, absent, {"collection_absent": absent})
    if action == QdrantControlActionV1.SNAPSHOT_CREDENTIAL_ISSUE.value:
        collection = _collection_v1(payload)
        backup_ref = _required_uuidv7_v1(payload, "backup_set_ref")
        if target_ref != backup_ref:
            raise QdrantControlError("target invalid")
        if mutate:
            token = _snapshot_token_v1(payload, collection, backup_ref)
            _atomic_create_v1(_PRODUCED_ROOT / "qdrant_snapshot_jwt", token.encode("ascii"), mode=0o400)
        else:
            token = _read_secret_v1(_SNAPSHOT_TOKEN).decode("ascii")
        probe = _credential_collection_probe_v1(client, collection, token)
        return _base_result_v1(
            action,
            target_ref,
            probe,
            {"backup_set_ref": backup_ref, "collection_ref": collection, "read_probe": probe},
        )
    if action == QdrantControlActionV1.WRITER_CREDENTIAL_ISSUE.value:
        collection = _collection_v1(payload)
        attempt_ref = _required_uuidv7_v1(payload, "attempt_ref")
        credential_ref = _required_uuidv7_v1(payload, "writer_credential_ref")
        if target_ref != credential_ref:
            raise QdrantControlError("target invalid")
        marker_collection = _credential_collection_v1(collection)
        prepared_schema = None
        if "prepare_collection" in payload:
            if payload["prepare_collection"] is not True or not collection.endswith("_" + attempt_ref.replace("-", "")):
                raise QdrantControlError("build collection binding invalid")
            if mutate:
                _create_collection_v1(client, collection)
            prepared_schema = _read_collection_schema_v1(client, collection)
            if prepared_schema != expected_collection_schema_v1():
                raise QdrantControlError("build collection schema invalid")
        if mutate:
            _ensure_credential_collection_v1(client, marker_collection)
            _write_credential_marker_v1(
                client,
                marker_collection,
                credential_ref=credential_ref,
                attempt_ref=attempt_ref,
                state="active",
            )
            token = _writer_token_v1(
                payload,
                collection=collection,
                marker_collection=marker_collection,
                attempt_ref=attempt_ref,
                credential_ref=credential_ref,
            )
            _atomic_create_v1(_PRODUCED_ROOT / "qdrant_writer_jwt", token.encode("ascii"), mode=0o400)
        else:
            token = _read_secret_v1(_WRITER_TOKEN).decode("ascii")
        marker = _read_credential_marker_v1(client, marker_collection, credential_ref)
        probe = _credential_collection_probe_v1(client, collection, token)
        matches = (
            marker
            == {
                "credential_ref": credential_ref,
                "attempt_ref": attempt_ref,
                "state": "active",
            }
            and probe
        )
        credential_state: dict[str, object] = {"marker": marker, "token_probe": probe}
        if prepared_schema is not None:
            credential_state["schema"] = prepared_schema
        return _base_result_v1(action, target_ref, matches, credential_state)
    if action == QdrantControlActionV1.WRITER_CREDENTIAL_REVOKE.value:
        collection = _collection_v1(payload)
        attempt_ref = _required_uuidv7_v1(payload, "attempt_ref")
        credential_ref = _required_uuidv7_v1(payload, "writer_credential_ref")
        if target_ref != credential_ref:
            raise QdrantControlError("target invalid")
        old_token = _read_secret_v1(_WRITER_TOKEN).decode("ascii")
        marker_collection = _credential_collection_v1(collection)
        if mutate:
            _write_credential_marker_v1(
                client,
                marker_collection,
                credential_ref=credential_ref,
                attempt_ref=attempt_ref,
                state="revoked",
            )
        marker = _read_credential_marker_v1(client, marker_collection, credential_ref)
        negative = not _credential_collection_probe_v1(client, collection, old_token)
        inventory = _read_point_inventory_v1(client, collection)
        schema = _read_collection_schema_v1(client, collection)
        matches = (
            marker
            == {
                "credential_ref": credential_ref,
                "attempt_ref": attempt_ref,
                "state": "revoked",
            }
            and negative
        )
        result: dict[str, object] = {
            "action_code": action,
            "attempt_ref": attempt_ref,
            "collection_ref": collection,
            "collection_schema_digest": _digest_v1(schema),
            "point_evidence_inventory_digest": inventory[1],
            "qdrant_record_count": str(inventory[0]),
            "qdrant_record_inventory_digest": inventory[2],
            "requested_postcondition_matches": matches,
            "target_ref": target_ref,
            "writer_credential_negative_probe_verified": negative,
            "writer_credential_ref": credential_ref,
        }
        result["observed_postcondition_digest"] = _digest_v1(
            {
                "outbox_ref": task_input.outbox_ref,
                "attempt_count": task_input.attempt_count,
                **result,
            }
        )
        return result
    raise QdrantControlError("action invalid")


def _create_collection_v1(client: QdrantControlClientV1, collection: str) -> None:
    """创建固定 dense+sparse collection，并按统一定义建立材料和来源的 keyword 索引。"""

    schema = expected_collection_schema_v1()
    client.request(
        "PUT",
        f"/collections/{collection}?timeout=60",
        body={
            "vectors": schema["vectors"],
            "sparse_vectors": schema["sparse_vectors"],
            "hnsw_config": schema["hnsw_config"],
            "quantization_config": schema["quantization_config"],
            "metadata": collection_description_metadata("retrieval"),
        },
        allowed_statuses=frozenset({200, 409}),
    )
    for field_name in QDRANT_PAYLOAD_INDEX_FIELDS_V1:
        client.request(
            "PUT",
            f"/collections/{collection}/index?wait=true",
            body={"field_name": field_name, "field_schema": "keyword"},
            allowed_statuses=frozenset({200, 409}),
        )


def _read_collection_schema_v1(client: QdrantControlClientV1, collection: str) -> Mapping[str, object]:
    """只保留冻结 schema 字段，忽略运行计数和优化器波动。"""

    _status, document = client.request("GET", f"/collections/{collection}")
    try:
        return read_collection_schema_v1(document)
    except ValueError:
        raise QdrantControlError("collection schema invalid") from None


def _collection_absent_v1(client: QdrantControlClientV1, collection: str) -> bool:
    status, _document = client.request(
        "GET",
        f"/collections/{collection}",
        allowed_statuses=frozenset({200, 404}),
    )
    return status == 404


def _ensure_credential_collection_v1(client: QdrantControlClientV1, collection: str) -> None:
    schema = expected_credential_collection_schema_v1()
    client.request(
        "PUT",
        f"/collections/{collection}?timeout=60",
        body={"vectors": schema["vectors"], "sparse_vectors": schema["sparse_vectors"],
              "metadata": collection_description_metadata("credentials")},
        allowed_statuses=frozenset({200, 409}),
    )


def _write_credential_marker_v1(
    client: QdrantControlClientV1,
    collection: str,
    *,
    credential_ref: str,
    attempt_ref: str,
    state: str,
) -> None:
    client.request(
        "PUT",
        f"/collections/{collection}/points?wait=true&ordering=strong",
        body={
            "points": [
                {
                    "id": credential_ref,
                    "vector": {},
                    "payload": {
                        "credential_ref": credential_ref,
                        "attempt_ref": attempt_ref,
                        "state": state,
                    },
                }
            ]
        },
    )


def _read_credential_marker_v1(
    client: QdrantControlClientV1,
    collection: str,
    credential_ref: str,
) -> Mapping[str, object] | None:
    """明确空集合或空记录为不存在；拒绝鉴权失败及不完整响应。"""
    status, document = client.request(
        "POST",
        f"/collections/{collection}/points",
        body={"ids": [credential_ref], "with_payload": True, "with_vector": False},
        allowed_statuses=frozenset({200, 404}),
    )
    if status == 404:
        return None
    try:
        if document is None:
            raise KeyError("document")
        rows = document["result"]
        if rows == []:
            return None
        if not isinstance(rows, list) or len(rows) != 1 or rows[0]["id"] != credential_ref:
            raise KeyError("marker")
        payload = rows[0]["payload"]
    except (KeyError, TypeError):
        raise QdrantControlError("credential marker invalid") from None
    if not isinstance(payload, Mapping) or set(payload) != QDRANT_CREDENTIAL_PAYLOAD_FIELDS_V1:
        raise QdrantControlError("credential marker invalid")
    return dict(payload)


def _observe_missing_qdrant_producer_v1(
    request: TaskDiagnosticRequestV1, context: Mapping[str, object], _deadline: float,
) -> Mapping[str, object] | None:
    """只读核对原动作是否尚未生效；无法确证时保留未知，绝不重新执行原动作。"""
    payload = request.task_input_object()
    collection = _collection_v1(payload)
    action = QdrantControlActionV1(_required_text_v1(payload, "action_code"))
    token = _read_secret_v1(_OBSERVER_TOKEN).decode("ascii")
    _require_observer_token_binding_v1(
        token, payload=payload, outbox_ref=request.outbox_ref, observed_at=datetime.now(UTC),
    )
    client = QdrantControlClientV1(endpoints=_resolve_context_upstream_v1(context), observer_bearer=token)
    absent = False
    if action in {QdrantControlActionV1.BUILD_COLLECTION_CREATE, QdrantControlActionV1.COLLECTION_DELETE}:
        if payload.get("target_ref") != collection:
            raise QdrantControlError("target invalid")
        collection_absent = _collection_absent_v1(client, collection)
        absent = collection_absent if action is QdrantControlActionV1.BUILD_COLLECTION_CREATE else not collection_absent
    elif action in {QdrantControlActionV1.WRITER_CREDENTIAL_ISSUE, QdrantControlActionV1.WRITER_CREDENTIAL_REVOKE}:
        credential = _required_uuidv7_v1(payload, "writer_credential_ref")
        attempt = _required_uuidv7_v1(payload, "attempt_ref")
        if payload.get("target_ref") != credential:
            raise QdrantControlError("target invalid")
        marker = _read_credential_marker_v1(client, _credential_collection_v1(collection), credential)
        if action is QdrantControlActionV1.WRITER_CREDENTIAL_ISSUE:
            # 中断可能发生在建好集合、尚未签发凭据之间，两项都缺席才可证明没有副作用。
            absent = marker is None and (
                "prepare_collection" not in payload or (
                    payload["prepare_collection"] is True and collection.endswith("_" + attempt.replace("-", ""))
                    and _collection_absent_v1(client, collection)
                )
            )
        else:
            absent = marker == {"credential_ref": credential, "attempt_ref": attempt, "state": "active"}
    elif action is QdrantControlActionV1.SNAPSHOT_CREDENTIAL_ISSUE:
        expiry = parse_outbox_utc_timestamp_v1(payload.get("credential_expires_at"), field_name="credential_expires_at")
        if expiry.utcoffset() != UTC.utcoffset(None):
            raise QdrantControlError("credential expiry invalid")
        absent = datetime.now(UTC).timestamp() >= expiry.timestamp() - 30
    return None if absent else {"effect_absence_verified": False}


def _credential_collection_probe_v1(
    client: QdrantControlClientV1,
    collection: str,
    token: str,
) -> bool:
    status, _document = client.request(
        "GET",
        f"/collections/{collection}",
        bearer=token,
        allowed_statuses=frozenset({200, 401, 403}),
    )
    return status == 200


def _read_point_inventory_v1(
    client: QdrantControlClientV1,
    collection: str,
) -> tuple[int, str, str]:
    """分页回读实际向量与六字段身份，独立重算写入摘要后累计两条承诺链。"""

    inventory = VectorInventoryAccumulatorV1(collection)
    next_offset: object | None = None
    previous_id = ""
    while True:
        request: dict[str, object] = {
            "limit": 256,
            "with_payload": True,
            "with_vector": True,
        }
        if next_offset is not None:
            request["offset"] = next_offset
        _status, document = client.request(
            "POST",
            f"/collections/{collection}/points/scroll",
            body=request,
        )
        try:
            if document is None:
                raise KeyError("document")
            result = document["result"]
            if not isinstance(result, Mapping):
                raise KeyError("result")
            points = result["points"]
            next_value = result.get("next_page_offset")
        except (KeyError, TypeError):
            raise QdrantControlError("point inventory invalid") from None
        if not isinstance(points, list):
            raise QdrantControlError("point inventory invalid")
        for point in points:
            if not isinstance(point, Mapping):
                raise QdrantControlError("point inventory invalid")
            point_id = point.get("id")
            point_payload = point.get("payload")
            if not isinstance(point_id, str) or point_id <= previous_id or not isinstance(point_payload, Mapping):
                raise QdrantControlError("point inventory invalid")
            required = frozenset(QDRANT_POINT_PAYLOAD_FIELDS_V1)
            if set(point_payload) != required or any(not isinstance(point_payload[field], str) for field in required):
                raise QdrantControlError("point inventory invalid")
            try:
                observed_digest = qdrant_observed_point_write_digest_v1(point)
            except (TypeError, ValueError):
                raise QdrantControlError("point inventory digest mismatch") from None
            inventory.append(
                point_ref=point_id,
                material_ref=point_payload["material_ref"],
                source_ref=point_payload["source_ref"],
                unit_identity_digest=point_payload["unit_identity_digest"],
                dense_input_digest=point_payload["dense_input_digest"],
                lexical_input_digest=point_payload["lexical_input_digest"],
                required_relations_digest=point_payload["required_relations_digest"],
                point_write_digest=observed_digest,
            )
            previous_id = point_id
        if next_value is None:
            break
        if not isinstance(next_value, str | int) or next_value == next_offset:
            raise QdrantControlError("point inventory pagination invalid")
        next_offset = next_value
    return inventory.result()


def _writer_token_v1(
    payload: Mapping[str, object],
    *,
    collection: str,
    marker_collection: str,
    attempt_ref: str,
    credential_ref: str,
) -> str:
    expires = _required_expiry_v1(payload, maximum_lifetime_seconds=86_400)
    reuse_collection = payload.get("reuse_collection_ref")
    if reuse_collection is not None and not isinstance(reuse_collection, str):
        raise QdrantControlError("reuse collection invalid")
    return _sign_jwt_v1(
        {
            "sub": attempt_ref,
            "exp": expires - 30,
            "access": qdrant_build_access_v1(collection, reuse_collection),
            "value_exists": {
                "collection": marker_collection,
                "matches": [
                    {"key": "credential_ref", "value": credential_ref},
                    {"key": "attempt_ref", "value": attempt_ref},
                    {"key": "state", "value": "active"},
                ],
            },
        }
    )


def _snapshot_token_v1(
    payload: Mapping[str, object],
    collection: str,
    backup_ref: str,
) -> str:
    expires = _required_expiry_v1(payload, maximum_lifetime_seconds=7_200)
    return _sign_jwt_v1(
        {
            "sub": backup_ref,
            "exp": expires - 30,
            "access": [{"collection": collection, "access": "r"}],
        }
    )


def _sign_jwt_v1(claims: Mapping[str, object]) -> str:
    key = bytearray(_read_secret_v1(_MANAGEMENT_KEY))
    try:
        header = _base64url_v1(canonical_json_bytes_v1({"alg": "HS256", "typ": "JWT"}))
        payload = _base64url_v1(canonical_json_bytes_v1(claims))
        signing_input = (header + "." + payload).encode("ascii")
        signature = hmac.new(bytes(key), signing_input, hashlib.sha256).digest()
        return header + "." + payload + "." + _base64url_v1(signature)
    finally:
        key[:] = b"\x00" * len(key)


def _read_request_v1(expected: Mapping[str, object]) -> Mapping[str, object]:
    document = decode_canonical_json_object_v1(
        read_fixed_worker_file_v1(_REQUEST, 1_048_576),
        field_name="qdrant request",
    )
    if canonical_json_bytes_v1(document) != canonical_json_bytes_v1(expected):
        raise QdrantControlError("request does not match the accepted task input")
    return document


def _collection_v1(payload: Mapping[str, object]) -> str:
    collection = _required_text_v1(payload, "collection_ref")
    if RETRIEVAL_COLLECTION.fullmatch(collection) is None:
        raise QdrantControlError("collection invalid")
    return collection


def _credential_collection_v1(collection: str) -> str:
    return credential_collection_ref(collection.split("_", 2)[1])


def _required_text_v1(payload: Mapping[str, object], field: str) -> str:
    value = payload.get(field)
    if not isinstance(value, str) or not value or any(ord(character) < 0x20 for character in value):
        raise QdrantControlError("text field invalid")
    return value


def _required_uuidv7_v1(payload: Mapping[str, object], field: str) -> str:
    value = _required_text_v1(payload, field)
    try:
        parsed = UUID(value)
    except ValueError:
        raise QdrantControlError("uuid field invalid") from None
    if parsed.version != 7 or str(parsed) != value:
        raise QdrantControlError("uuid field invalid")
    return value


def _required_expiry_v1(payload: Mapping[str, object], *, maximum_lifetime_seconds: int) -> int:
    try:
        expiry = parse_outbox_utc_timestamp_v1(payload.get("credential_expires_at"), field_name="credential_expires_at")
    except ValueError:
        raise QdrantControlError("expiry invalid") from None
    now = int(datetime.now(UTC).timestamp())
    value = int(expiry.timestamp())
    if not now + 30 < value <= now + maximum_lifetime_seconds:
        raise QdrantControlError("expiry invalid")
    return value


def _base_result_v1(
    action: str,
    target_ref: str,
    matches: bool,
    observed: Mapping[str, object],
) -> Mapping[str, object]:
    return {
        "action_code": action,
        "observed_postcondition_digest": _digest_v1(observed),
        "requested_postcondition_matches": matches,
        "target_ref": target_ref,
    }


def _read_secret_v1(path: Path) -> bytes:
    try:
        raw = read_stable_secret(path)
    except QdrantCredentialError:
        raise QdrantControlError("secret unavailable") from None
    if raw.endswith(b"\n"):
        raw = raw[:-1]
    if not raw or b"\n" in raw or b"\r" in raw or b"\x00" in raw:
        raise QdrantControlError("secret invalid")
    try:
        raw.decode("ascii", errors="strict")
    except UnicodeDecodeError:
        raise QdrantControlError("secret invalid") from None
    return raw


def _atomic_create_v1(path: Path, payload: bytes, *, mode: int) -> None:
    """在唯一目录内 create-new 临时 inode，再以硬链接原子发布且禁止覆盖。"""

    temporary = path.with_name("." + path.name + ".tmp")
    descriptor: int | None = None
    temporary_snapshot: os.stat_result | None = None
    published = False
    try:
        descriptor = os.open(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC,
            mode,
        )
        temporary_snapshot = os.fstat(descriptor)
        offset = 0
        while offset < len(payload):
            written = os.write(descriptor, payload[offset:])
            if written <= 0:
                raise OSError("short write")
            offset += written
        os.fchmod(descriptor, mode)
        os.fsync(descriptor)
        os.close(descriptor)
        descriptor = None
        os.link(temporary, path, follow_symlinks=False)
        published = True
        temporary.unlink()
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    except BaseException:
        if descriptor is not None:
            with suppress(OSError):
                os.close(descriptor)
        if published and temporary_snapshot is not None:
            try:
                named = os.lstat(path)
            except FileNotFoundError:
                pass
            else:
                if (named.st_dev, named.st_ino) == (
                    temporary_snapshot.st_dev,
                    temporary_snapshot.st_ino,
                ):
                    path.unlink(missing_ok=True)
        temporary.unlink(missing_ok=True)
        raise


def _digest_v1(value: Mapping[str, object]) -> str:
    return "sha256:" + hashlib.sha256(canonical_json_bytes_v1(value)).hexdigest()


def _base64url_v1(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def main() -> int:
    """标准流不输出异常或 Secret；固定结果文件承载已绑定的执行陈述，退出码描述进程结束。

    返回:
        int: Qdrant 控制动作成功返回 ``0``；任意失败返回 ``1`` 且不输出敏感正文。
    """

    try:
        if sys.argv[1:] == ["--diagnose-task"]:
            run_task_diagnostic_once_v1(
                task_type=OutboxTaskTypeV1.QDRANT_CONTROL, result_profile_id="qdrant-control",
                binding_field="qdrant_upstream", observe=_observe_missing_qdrant_producer_v1,
            )
        elif not sys.argv[1:]:
            run_qdrant_control_once_v1()
        else:
            return 1
    except BaseException:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = ["QdrantControlError", "main", "run_qdrant_control_once_v1"]
