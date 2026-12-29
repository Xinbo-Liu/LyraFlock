"""验证 Qdrant 控制 worker 的五动作闭集、固定上游与凭据分权。"""

from __future__ import annotations

import base64
import copy
import hmac
import http.client
import json
import os
import sys
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

import knowledge_base.workers.qdrant_control_once as worker
from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from knowledge_base.adapters.build.qdrant_build_writer import _verify_collection
from knowledge_base.adapters.execution import linux_task_engine as task_engine
from knowledge_base.adapters.execution.linux_launcher import _registered_result_field_names_v1
from knowledge_base.adapters.execution.one_shot_docker_drivers import (
    registered_one_shot_docker_drivers_v1,
)
from knowledge_base.adapters.qdrant.collection_schema import expected_collection_schema_v1
from knowledge_base.adapters.qdrant.control_client import QdrantControlClientV1
from knowledge_base.adapters.qdrant.protocol import (
    QdrantCredentialError,
    QdrantJsonObjectV1,
)
from knowledge_base.application.control.producer_result_verification import (
    _profile_for_task_v1,
    _validate_result_v1,
)
from knowledge_base.domain.execution.local_launcher import OneShotTaskInputV1
from knowledge_base.domain.execution.service_endpoints import (
    KnowledgeServiceEndpointProfileV1,
    KnowledgeServiceEndpointsV1,
    resolve_knowledge_service_endpoints_from_qdrant_binding_v1,
)
from knowledge_base.domain.execution.task_diagnostic import TaskDiagnosticRequestV1
from knowledge_base.domain.governance.outbox import OutboxTaskStateV1, OutboxTaskTypeV1, OutboxTaskV1
from knowledge_base.ports.local_launcher import OneShotProducerProfileV1

_ACTIONS = frozenset(
    {
        "build_collection_create",
        "collection_delete",
        "snapshot_credential_issue",
        "writer_credential_issue",
        "writer_credential_revoke",
    }
)
_OUTBOX_REF = "018f0a12-3457-7abc-8123-456789abcdef"
_OPERATION_REF = "018f0a12-3458-7abc-8123-456789abcdef"
_ATTEMPT_REF = "018f0a12-3459-7abc-8123-456789abcdef"
_CREDENTIAL_REF = "018f0a12-345a-7abc-8123-456789abcdef"
_BACKUP_REF = "018f0a12-345b-7abc-8123-456789abcdef"
_COLLECTION_REF = "kb_" + "1" * 32 + "_" + _ATTEMPT_REF.replace("-", "")
_MARKER_REF = "kb_credential_" + "1" * 32
_DIGEST = "sha256:" + "a" * 64
_COLLECTION_SCHEMA: dict[str, object] = {
    "vectors": {"dense": {"size": 1024, "distance": "Cosine", "datatype": "float32"}},
    "sparse_vectors": {"lexical_bm25": {"modifier": "idf"}},
    "hnsw_config": {"m": 16, "ef_construct": 100, "full_scan_threshold": 10000},
    "quantization_config": None,
    "payload_schema": {"material_ref": {"data_type": "keyword"}, "source_ref": {"data_type": "keyword"}},
}
_PRODUCTION_ENDPOINTS = KnowledgeServiceEndpointsV1(KnowledgeServiceEndpointProfileV1.PRODUCTION)


class _Response:
    status = 200

    def read(self, _maximum: int) -> bytes:
        return b"{}"


class _Connection:
    """记录真实 HTTP adapter 最终形成的目标和 headers。"""

    created: list[tuple[str, int, int]] = []
    requests: list[tuple[str, str, dict[str, str]]] = []

    def __init__(self, host: str, port: int, *, timeout: int) -> None:
        self.created.append((host, port, timeout))

    def request(
        self,
        method: str,
        path: str,
        *,
        body: bytes | None,
        headers: dict[str, str],
    ) -> None:
        del body
        self.requests.append((method, path, dict(headers)))

    def getresponse(self) -> _Response:
        return _Response()

    def close(self) -> None:
        return None


@pytest.mark.parametrize("payload", [b"test-key\n", b"test-key", b"\xff", b"bad\nkey", b"\x00"])
def test_control_secret_reader_preserves_stable_file_and_ascii_boundary(
    monkeypatch: pytest.MonkeyPatch, payload: bytes,
) -> None:
    """控制入口使用稳定读取后只接受单行 ASCII，拒绝内容不泄露原始字节。"""
    monkeypatch.setattr(worker, "read_stable_secret", lambda _path: payload)
    if payload.rstrip(b"\n") == b"test-key":
        assert worker._read_secret_v1(Path("/run/secrets/test")) == b"test-key"
    else:
        with pytest.raises(worker.QdrantControlError, match="^secret invalid$"):
            worker._read_secret_v1(Path("/run/secrets/test"))


def test_registered_driver_and_worker_share_exact_five_action_closed_set() -> None:
    """生产 driver 与 worker 使用同一绝对入口和动作闭集。"""

    driver = registered_one_shot_docker_drivers_v1()[OutboxTaskTypeV1.QDRANT_CONTROL]
    assert driver.entrypoint == (
        "/usr/local/libexec/lyraflock-kb/kb-one-shot-runner-v1",
        "kb-qdrant-control-once",
    )
    assert driver.allowed_action_codes == _ACTIONS


@pytest.mark.parametrize(
    ("host", "port"),
    [("172.30.1.30", 6333), ("172.28.241.30", 6333)],
    ids=["formal-network", "isolated-integration-network"],
)
def test_only_two_approved_qdrant_upstreams_are_reachable(
    monkeypatch: pytest.MonkeyPatch,
    host: str,
    port: int,
) -> None:
    """同一制品接受正式网和批准的隔离联调网，但不读取自由 URL。"""

    _Connection.created.clear()
    _Connection.requests.clear()
    monkeypatch.setattr(http.client, "HTTPConnection", _Connection)
    endpoints = resolve_knowledge_service_endpoints_from_qdrant_binding_v1(
        host=host,
        port=port,
        authority="kb-qdrant:6333",
    )
    client = QdrantControlClientV1(
        endpoints=endpoints,
        management_key=b"management-key",
    )
    client.request("GET", "/collections/example")
    assert _Connection.created == [(host, port, 10)]
    assert _Connection.requests[0][2]["Host"] == "kb-qdrant:6333"
    assert _Connection.requests[0][2]["api-key"] == "management-key"


@pytest.mark.parametrize(
    ("host", "port", "authority"),
    [
        ("127.0.0.1", 6333, "kb-qdrant:6333"),
        ("172.30.1.30", 16333, "kb-qdrant:6333"),
        ("172.30.1.30", 6333, "attacker.invalid:6333"),
    ],
)
def test_arbitrary_qdrant_upstream_is_rejected(
    host: str,
    port: int,
    authority: str,
) -> None:
    """任意地址、端口或 HTTP authority 漂移均在发包前失败。"""

    with pytest.raises(ValueError, match="binding unavailable"):
        resolve_knowledge_service_endpoints_from_qdrant_binding_v1(
            host=host,
            port=port,
            authority=authority,
        )


def test_observer_http_requests_never_carry_management_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """独立 observer 的默认身份只能是只读 Bearer，不能混入 admin api-key。"""

    _Connection.created.clear()
    _Connection.requests.clear()
    monkeypatch.setattr(http.client, "HTTPConnection", _Connection)
    client = QdrantControlClientV1(
        endpoints=_PRODUCTION_ENDPOINTS,
        observer_bearer="observer.jwt.value",
    )
    client.request("GET", "/collections/example")
    headers = _Connection.requests[0][2]
    assert headers["Authorization"] == "Bearer observer.jwt.value"
    assert "api-key" not in headers


@pytest.mark.parametrize(("status", "allowed"), ((401, True), (403, True), (401, False), (200, True)))
def test_authentication_probe_accepts_only_explicit_rejection_status_without_json_body(
    monkeypatch: pytest.MonkeyPatch, status: int, allowed: bool,
) -> None:
    """真实认证拒绝可返回纯文本；未授权状态和损坏的成功响应仍不能形成有效观察。"""
    monkeypatch.setattr(_Response, "status", status)
    monkeypatch.setattr(_Response, "read", lambda _self, _maximum: b"authentication rejected")
    monkeypatch.setattr(http.client, "HTTPConnection", _Connection)
    client = QdrantControlClientV1(endpoints=_PRODUCTION_ENDPOINTS, observer_bearer="writer.jwt")
    statuses = frozenset({200, status}) if allowed else frozenset({200})
    if allowed and status in {401, 403}:
        assert client.request("GET", "/collections/example", allowed_statuses=statuses) == (status, None)
    else:
        with pytest.raises(worker.QdrantControlError, match="response invalid"):
            client.request("GET", "/collections/example", allowed_statuses=statuses)


class _ActionQdrant(QdrantControlClientV1):
    """保留客户端类型与初始化约束，仅把网络请求替换为动作所需的固定响应。"""

    def __init__(self, action: str) -> None:
        super().__init__(endpoints=_PRODUCTION_ENDPOINTS, management_key=b"management-key")
        self.action = action
        self.calls: list[tuple[str, str, str | None]] = []
        self.bodies: list[Mapping[str, object] | None] = []

    def request(
        self,
        method: str,
        path: str,
        *,
        body: Mapping[str, object] | None = None,
        bearer: str | None = None,
        allowed_statuses: frozenset[int] = frozenset({200}),
    ) -> tuple[int, Mapping[str, object] | None]:
        del allowed_statuses
        self.bodies.append(body)
        self.calls.append((method, path, bearer))
        if self.action == "collection_delete" and method == "GET":
            return 404, None
        if method == "PUT" and path == f"/collections/{_MARKER_REF}/points?wait=true&ordering=strong":
            # Qdrant 1.19 的 PointStruct 即使仅存 payload 也要求显式空向量映射。
            assert body is not None and isinstance(body["points"], list)
            point = body["points"][0]
            assert set(point) == {"id", "vector", "payload"} and point["vector"] == {}
        if method == "POST" and path == f"/collections/{_MARKER_REF}/points":
            state = "revoked" if self.action == "writer_credential_revoke" else "active"
            return 200, {
                "result": [
                    {
                        "id": _CREDENTIAL_REF,
                        "payload": {
                            "credential_ref": _CREDENTIAL_REF,
                            "attempt_ref": _ATTEMPT_REF,
                            "state": state,
                        },
                    }
                ]
            }
        if path == f"/collections/{_COLLECTION_REF}/points/scroll":
            return 200, {"result": {"points": [], "next_page_offset": None}}
        if method == "GET" and path == f"/collections/{_COLLECTION_REF}" and bearer:
            return (403, None) if self.action == "writer_credential_revoke" else (200, {})
        if method == "GET" and path == f"/collections/{_COLLECTION_REF}":
            return 200, {
                "status": "ok",
                "result": {
                    "config": {
                        "params": {
                            "vectors": _COLLECTION_SCHEMA["vectors"],
                            "sparse_vectors": _COLLECTION_SCHEMA["sparse_vectors"],
                        },
                        "hnsw_config": _COLLECTION_SCHEMA["hnsw_config"],
                        "quantization_config": None,
                    },
                    "payload_schema": _COLLECTION_SCHEMA["payload_schema"],
                }
            }
        return 200, {}


def _action_payload(action: str) -> dict[str, object]:
    payload: dict[str, object] = {
        "action_code": action,
        "collection_ref": _COLLECTION_REF,
        "target_ref": _COLLECTION_REF,
    }
    if action == "snapshot_credential_issue":
        payload.update(
            backup_set_ref=_BACKUP_REF,
            target_ref=_BACKUP_REF,
            credential_expires_at=(datetime.now(UTC) + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        )
    elif action in {"writer_credential_issue", "writer_credential_revoke"}:
        payload.update(
            attempt_ref=_ATTEMPT_REF,
            writer_credential_ref=_CREDENTIAL_REF,
            target_ref=_CREDENTIAL_REF,
            credential_expires_at=(datetime.now(UTC) + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        )
    return payload


@pytest.mark.parametrize(
    ("action", "expected_calls"),
    [
        (
            "build_collection_create",
            [
                ("PUT", f"/collections/{_COLLECTION_REF}?timeout=60"),
                ("PUT", f"/collections/{_COLLECTION_REF}/index?wait=true"),
                ("PUT", f"/collections/{_COLLECTION_REF}/index?wait=true"),
                ("GET", f"/collections/{_COLLECTION_REF}"),
            ],
        ),
        (
            "collection_delete",
            [
                ("DELETE", f"/collections/{_COLLECTION_REF}?timeout=60"),
                ("GET", f"/collections/{_COLLECTION_REF}"),
            ],
        ),
        ("snapshot_credential_issue", [("GET", f"/collections/{_COLLECTION_REF}")]),
        (
            "writer_credential_issue",
            [
                ("PUT", f"/collections/{_MARKER_REF}?timeout=60"),
                ("PUT", f"/collections/{_MARKER_REF}/points?wait=true&ordering=strong"),
                ("POST", f"/collections/{_MARKER_REF}/points"),
                ("GET", f"/collections/{_COLLECTION_REF}"),
            ],
        ),
        (
            "writer_credential_revoke",
            [
                ("PUT", f"/collections/{_MARKER_REF}/points?wait=true&ordering=strong"),
                ("POST", f"/collections/{_MARKER_REF}/points"),
                ("GET", f"/collections/{_COLLECTION_REF}"),
                ("POST", f"/collections/{_COLLECTION_REF}/points/scroll"),
                ("GET", f"/collections/{_COLLECTION_REF}"),
            ],
        ),
    ],
)
def test_each_registered_action_executes_its_exact_http_boundary(
    monkeypatch: pytest.MonkeyPatch,
    action: str,
    expected_calls: list[tuple[str, str]],
) -> None:
    """五动作逐一形成固定 REST 闭集并依据实际响应重建成功后置条件。"""

    payload = _action_payload(action)
    task_input = OneShotTaskInputV1(
        outbox_ref=_OUTBOX_REF,
        operation_ref=_OPERATION_REF,
        attempt_count=1,
        task_code=OutboxTaskTypeV1.QDRANT_CONTROL.value,
        candidate_lock_digest=_DIGEST,
        version_manifest_digest=_DIGEST,
        database_claimed_at=datetime.now(UTC),
        host_boot_id="75d73d2f-7d57-4cb1-9afa-9c3be4bfbe1d",
        preclaim_boottime_ns=1,
        profile_deadline_boottime_ns=2,
        task_input=payload,
    )
    published: list[tuple[Path, bytes]] = []
    monkeypatch.setattr(worker, "_snapshot_token_v1", lambda *_args: "snapshot.jwt")
    monkeypatch.setattr(worker, "_writer_token_v1", lambda *_args, **_kwargs: "writer.jwt")
    monkeypatch.setattr(worker, "_read_secret_v1", lambda _path: b"old.writer.jwt")
    monkeypatch.setattr(
        worker,
        "_atomic_create_v1",
        lambda path, raw, *, mode: published.append((path, raw)) if mode == 0o400 else None,
    )
    client = _ActionQdrant(action)

    result = worker._apply_or_observe_action_v1(
        client=client,
        task_input=task_input,
        payload=payload,
        mutate=True,
    )

    task = OutboxTaskV1(
        outbox_ref=task_input.outbox_ref, space_ref=_BACKUP_REF, operation_ref=task_input.operation_ref,
        task_type=OutboxTaskTypeV1.QDRANT_CONTROL,
        payload={**payload, "reconciliation": {"claimed_at": task_input.database_claimed_at.isoformat()}},
        payload_canonical_bytes=None,
        payload_digest=None, state=OutboxTaskStateV1.RUNNING, attempt_count=task_input.attempt_count,
        next_attempt_at=None, external_result_digest=None, created_at=task_input.database_claimed_at,
        completed_at=None,
    )
    # 用实际生产结果核对消费者合同，避免两端测试分别维护看似正确的字段类型。
    _validate_result_v1(
        result, profile=_profile_for_task_v1(task), failure_code="producer_result_result_fields_invalid",
    )
    candidate = json.loads((Path(__file__).resolve().parents[4]
                            / "docs/knowledge_base/contract/candidate-lock.json").read_bytes())
    profile = OneShotProducerProfileV1(
        task_type=task.task_type, producer_artifact_digest=_DIGEST, producer_profile_digest=_DIGEST,
        task_result_profile_id="qdrant-control", maximum_runtime_seconds=900,
        locked_profile_canonical_bytes=canonical_json_bytes_v1({
            "producer_result_profile": candidate["fixed_policies"]["task_result"]["profiles"]["qdrant-control"],
        }),
    )
    assert _registered_result_field_names_v1(profile, task_input) == tuple(sorted(result))

    assert [(method, path) for method, path, _bearer in client.calls] == expected_calls
    assert result["action_code"] == action
    assert result["target_ref"] == payload["target_ref"]
    assert result["requested_postcondition_matches"] is True
    if action == "writer_credential_issue":
        assert client.bodies[0] is not None
        assert client.bodies[0]["vectors"] == client.bodies[0]["sparse_vectors"] == {}
        combined = {**payload, "prepare_collection": True}
        published.clear()
        client.calls.clear()
        prepared = worker._apply_or_observe_action_v1(
            client=client, task_input=task_input, payload=combined, mutate=True,
        )
        assert [item[0] for item in client.calls] == ["PUT", "PUT", "PUT", "GET", "PUT", "PUT", "POST", "GET"]
        client.calls.clear()
        monkeypatch.setattr(worker, "_read_secret_v1", lambda _path: b"writer.jwt")
        observed = worker._apply_or_observe_action_v1(
            client=client, task_input=task_input, payload=combined, mutate=False,
        )
        assert prepared == observed and prepared != result
        assert [item[0] for item in client.calls] == ["GET", "POST", "GET"]
        monkeypatch.setattr(worker, "_read_collection_schema_v1", lambda *_args: {})
        with pytest.raises(worker.QdrantControlError, match="build collection schema invalid"):
            worker._apply_or_observe_action_v1(client=client, task_input=task_input, payload=combined, mutate=True)
    if action in {"snapshot_credential_issue", "writer_credential_issue"}:
        assert len(published) == 1
        assert published[0][0].parent == worker._PRODUCED_ROOT
    else:
        assert published == []


def test_worker_entry_reports_bound_execution_failure_without_standard_output(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """真实入口在已验证输入后失败，结果记录保留关联身份且不泄漏异常正文。"""
    from knowledge_base.workers import one_shot_files

    payload = _action_payload("collection_delete")
    task = OneShotTaskInputV1(
        outbox_ref=_OUTBOX_REF, operation_ref=_OPERATION_REF, attempt_count=1,
        task_code=OutboxTaskTypeV1.QDRANT_CONTROL.value,
        candidate_lock_digest=_DIGEST, version_manifest_digest=_DIGEST,
        database_claimed_at=datetime.now(UTC), host_boot_id="75d73d2f-7d57-4cb1-9afa-9c3be4bfbe1d",
        preclaim_boottime_ns=1, profile_deadline_boottime_ns=2, task_input=payload,
    )
    files = {
        one_shot_files.ONE_SHOT_INPUT_PATH_V1: task.canonical_bytes,
        worker._REQUEST: canonical_json_bytes_v1(payload),
        one_shot_files.ONE_SHOT_PRODUCER_CONTEXT_PATH_V1: canonical_json_bytes_v1({
            "schema_version": 1, "producer_artifact_digest": _DIGEST, "producer_profile_digest": _DIGEST,
            "task_result_profile_id": "qdrant-control", "qdrant_upstream": {
                "endpoints": _PRODUCTION_ENDPOINTS.to_json_object(),
                "host": _PRODUCTION_ENDPOINTS.qdrant_host, "port": _PRODUCTION_ENDPOINTS.qdrant_port,
                "authority": _PRODUCTION_ENDPOINTS.qdrant_authority,
            },
        }),
    }
    def read(path: Path, _limit: int) -> bytes:
        if path not in files:
            raise FileNotFoundError(path)
        return files[path]
    def fail(_path: Path) -> bytes:
        raise worker.QdrantControlError("sensitive-secret-value")
    published: list[bytes] = []
    monkeypatch.setattr(sys, "argv", ["kb-qdrant-control-once"])
    monkeypatch.setattr(worker, "read_fixed_worker_file_v1", read)
    monkeypatch.setattr(worker, "_read_secret_v1", fail)
    monkeypatch.setattr(one_shot_files, "write_fixed_worker_record_v1",
                        lambda raw, **_kwargs: published.append(raw))
    assert worker.main() == 1
    assert len(published) == 1 and b"sensitive" not in published[0]
    document = json.loads(published[0])
    assert document["outcome"] == "failed" and document["input_digest"] == task.input_digest
    assert document["result"] == {
        "attempt_count": 1, "phase": "execution", "failure_code": "worker_execution_failed",
    }
    assert capsys.readouterr() == ("", "")
    context_path = one_shot_files.ONE_SHOT_PRODUCER_CONTEXT_PATH_V1
    files[context_path] = canonical_json_bytes_v1({**json.loads(files[context_path]), "schema_version": True})
    with pytest.raises(worker.QdrantControlError, match="producer context invalid"):
        worker._read_producer_context_v1()


def _observer_token(claims: Mapping[str, object]) -> str:
    header = worker._base64url_v1(b'{"alg":"HS256","typ":"JWT"}')
    payload = worker._base64url_v1(canonical_json_bytes_v1(claims))
    signature = worker._base64url_v1(b"s" * 32)
    return ".".join((header, payload, signature))


@pytest.mark.parametrize(
    "claims_patch",
    [
        {"access": [{"collection": _COLLECTION_REF, "access": "rw"}]},
        {"access": [{"collection": _COLLECTION_REF, "access": "r"}, {"collection": "extra", "access": "r"}]},
        {"sub": "authoritative-observer:" + _OPERATION_REF},
        {"extra": "forbidden"},
        {"exp": 1_900_000_061},
        {"exp": 1_899_999_999},
    ],
    ids=["write", "extra-collection", "wrong-subject", "extra-claim", "too-long", "expired"],
)
def test_observer_token_rejects_every_scope_widening_without_write_probe(
    claims_patch: Mapping[str, object],
) -> None:
    """observer 只靠精确声明与真实只读 GET 验签，不向业务 collection 发负向写探针。"""

    claims: dict[str, object] = {
        "sub": "authoritative-observer:" + _OUTBOX_REF,
        "exp": 1_900_000_060,
        "access": [{"collection": _COLLECTION_REF, "access": "r"}],
    }
    claims.update(claims_patch)
    with pytest.raises(worker.QdrantControlError, match="observer credential scope"):
        worker._require_observer_token_binding_v1(
            _observer_token(claims),
            payload=_action_payload("build_collection_create"),
            outbox_ref=_OUTBOX_REF,
            observed_at=datetime.fromtimestamp(1_900_000_000, tz=UTC),
        )


def test_observer_token_accepts_only_exact_read_claims() -> None:
    """精确 60 秒只读身份通过父侧校验，签名真伪仍由随后 Qdrant GET 判定。"""

    claims = {
        "sub": "authoritative-observer:" + _OUTBOX_REF,
        "exp": 1_900_000_060,
        "access": [{"collection": _COLLECTION_REF, "access": "r"}],
    }
    worker._require_observer_token_binding_v1(
        _observer_token(claims),
        payload=_action_payload("build_collection_create"),
        outbox_ref=_OUTBOX_REF,
        observed_at=datetime.fromtimestamp(1_900_000_000, tz=UTC),
    )


@pytest.mark.parametrize("state", ["collection_absent", "marker_absent", "active", "unavailable"])
def test_missing_writer_diagnostic_reads_marker_without_issuing_a_credential(
    monkeypatch: pytest.MonkeyPatch, state: str,
) -> None:
    """缺失集合或记录可证明未签发；已生效及服务错误均不能伪装成可重试缺失。"""
    payload = _action_payload("writer_credential_issue")
    request = TaskDiagnosticRequestV1(
        _OUTBOX_REF, _OPERATION_REF, 1, datetime.now(UTC) - timedelta(hours=1),
        canonical_json_bytes_v1(payload), OutboxTaskTypeV1.QDRANT_CONTROL,
    )
    token = _observer_token({
        "sub": "authoritative-observer:" + _OUTBOX_REF, "exp": int(datetime.now(UTC).timestamp()) + 60,
        "access": [{"collection": _COLLECTION_REF, "access": "r"}, {"collection": _MARKER_REF, "access": "r"}],
    })
    client = _ActionQdrant("writer_credential_issue")
    normal_request = client.request

    def read(method: str, path: str, **options: object) -> tuple[int, Mapping[str, object] | None]:
        assert method == "POST" and path == f"/collections/{_MARKER_REF}/points"
        assert options["body"] == {"ids": [_CREDENTIAL_REF], "with_payload": True, "with_vector": False}
        if state == "unavailable":
            raise worker.QdrantControlError("upstream unavailable")
        if state == "collection_absent":
            return 404, {"status": {"error": "not found"}}
        if state == "marker_absent":
            return 200, {"result": []}
        return normal_request(method, path)

    def connect(*, endpoints: KnowledgeServiceEndpointsV1, observer_bearer: str) -> QdrantControlClientV1:
        assert endpoints == _PRODUCTION_ENDPOINTS and observer_bearer == token
        return client

    monkeypatch.setattr(client, "request", read)
    monkeypatch.setattr(worker, "QdrantControlClientV1", connect)
    def read_secret(path: Path) -> bytes:
        assert path == worker._OBSERVER_TOKEN
        return token.encode()

    monkeypatch.setattr(worker, "_read_secret_v1", read_secret)
    context = {"qdrant_upstream": {
        "endpoints": _PRODUCTION_ENDPOINTS.to_json_object(),
                "host": _PRODUCTION_ENDPOINTS.qdrant_host, "port": _PRODUCTION_ENDPOINTS.qdrant_port,
        "authority": _PRODUCTION_ENDPOINTS.qdrant_authority,
    }}
    if state == "unavailable":
        with pytest.raises(worker.QdrantControlError, match="unavailable"):
            worker._observe_missing_qdrant_producer_v1(request, context, float("inf"))
    else:
        result = worker._observe_missing_qdrant_producer_v1(request, context, float("inf"))
        assert result == ({"effect_absence_verified": False} if state == "active" else None)


@pytest.mark.parametrize("utc_suffix", ["Z", "+00:00"])
def test_snapshot_token_is_host_verified_against_exact_read_only_claims(
    monkeypatch: pytest.MonkeyPatch, utc_suffix: str,
) -> None:
    """签发动作不能只验 subject；宿主须拒绝同密钥签出的更宽 collection 权限。"""

    payload = _action_payload("snapshot_credential_issue")
    payload["credential_expires_at"] = str(payload["credential_expires_at"]).removesuffix("Z") + utc_suffix
    monkeypatch.setattr(worker, "_read_secret_v1", lambda _path: b"m" * 32)
    token = worker._snapshot_token_v1(payload, _COLLECTION_REF, _BACKUP_REF)
    task_engine._validate_snapshot_token_binding_v1(  # noqa: SLF001
        bytearray(token.encode("ascii")),
        payload=payload,
    )

    wider_claims = {
        "sub": _BACKUP_REF,
        "exp": int(datetime.fromisoformat(str(payload["credential_expires_at"])).timestamp()) - 30,
        "access": [{"collection": _COLLECTION_REF, "access": "rw"}],
    }
    wider = worker._sign_jwt_v1(wider_claims)
    with pytest.raises(QdrantCredentialError, match="snapshot JWT 任务绑定不一致"):
        task_engine._validate_snapshot_token_binding_v1(  # noqa: SLF001
            bytearray(wider.encode("ascii")),
            payload=payload,
        )


@pytest.mark.parametrize("invalid_member", ["duplicate_header", "duplicate_claim", "float_exp", "boolean_exp"])
def test_snapshot_token_rejects_ambiguous_json_with_valid_signature(invalid_member: str) -> None:
    """有效签名不能使重复字段或非整数到期值成为准确的任务授权。"""
    payload = _action_payload("snapshot_credential_issue")
    if invalid_member == "boolean_exp":
        payload["credential_expires_at"] = "1970-01-01T00:00:31Z"
    expiration = int(datetime.fromisoformat(str(payload["credential_expires_at"])).timestamp()) - 30
    header = canonical_json_bytes_v1({"alg": "HS256", "typ": "JWT"})
    claims = canonical_json_bytes_v1({
        "sub": _BACKUP_REF, "exp": expiration,
        "access": [{"collection": _COLLECTION_REF, "access": "r"}],
    })
    if invalid_member == "duplicate_header":
        header = header.replace(b'"alg":', b'"alg":"other","alg":', 1)
    elif invalid_member == "duplicate_claim":
        claims = claims.replace(b'"sub":', b'"sub":"other-backup","sub":', 1)
    elif invalid_member == "float_exp":
        claims = claims.replace(str(expiration).encode(), f"{expiration}.0".encode(), 1)
    else:
        claims = claims.replace(b'"exp":1', b'"exp":true', 1)
    signed = b".".join(base64.urlsafe_b64encode(value).rstrip(b"=") for value in (header, claims))
    key = bytearray(b"m" * 32)
    signature = base64.urlsafe_b64encode(hmac.digest(key, signed, "sha256")).rstrip(b"=")
    token = bytearray(signed + b"." + signature)
    task_engine._require_qdrant_hs256_signature_v1(token, management_key=key)
    with pytest.raises(QdrantCredentialError, match="snapshot JWT"):
        task_engine._validate_snapshot_token_binding_v1(token, payload=payload)


@pytest.mark.parametrize("utc_suffix", ["Z", "+00:00", "", "+08:00"])
def test_writer_credential_uses_same_expiry_parser_in_worker_and_host(
    monkeypatch: pytest.MonkeyPatch, utc_suffix: str,
) -> None:
    """真实签发与宿主交接共用 UTC 语义，数据库表示可用，无时区或其他偏移被拒绝。"""
    payload = _action_payload("writer_credential_issue")
    payload["credential_expires_at"] = str(payload["credential_expires_at"]).removesuffix("Z") + utc_suffix
    monkeypatch.setattr(worker, "_read_secret_v1", lambda _path: b"m" * 32)
    if utc_suffix in {"", "+08:00"}:
        with pytest.raises(worker.QdrantControlError, match="expiry invalid"):
            worker._writer_token_v1(payload, collection=_COLLECTION_REF, marker_collection=_MARKER_REF,
                                    attempt_ref=_ATTEMPT_REF, credential_ref=_CREDENTIAL_REF)
        return
    token = worker._writer_token_v1(payload, collection=_COLLECTION_REF, marker_collection=_MARKER_REF,
                                    attempt_ref=_ATTEMPT_REF, credential_ref=_CREDENTIAL_REF)
    task_engine._validate_writer_token_binding_v1(bytearray(token.encode("ascii")), payload=payload)


@pytest.mark.skipif(not hasattr(os, "O_CLOEXEC"), reason="需要 Linux create-new FD 语义")
def test_atomic_result_publication_removes_private_temporary_inode_on_write_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """结果文件或 JWT 写入中断时不得在任务 tmpfs 留下一半内容或临时名字。"""

    target = tmp_path / "result.json"

    def failed_write(_descriptor: int, _payload: bytes) -> int:
        raise OSError("injected write failure")

    monkeypatch.setattr(os, "write", failed_write)
    with pytest.raises(OSError, match="injected write failure"):
        worker._atomic_create_v1(target, b"sensitive-result", mode=0o400)
    assert not target.exists()
    assert not (tmp_path / ".result.json.tmp").exists()


class _CollectionResponseQdrant(_ActionQdrant):
    """仅替换集合详情响应；控制入口仍执行真实模式读取和比较。"""

    def __init__(self, document: dict[str, object]) -> None:
        super().__init__("build_collection_create")
        self.document = document

    def request(
        self,
        method: str,
        path: str,
        *,
        body: Mapping[str, object] | None = None,
        bearer: str | None = None,
        allowed_statuses: frozenset[int] = frozenset({200}),
    ) -> tuple[int, Mapping[str, object] | None]:
        if method == "GET" and path == f"/collections/{_COLLECTION_REF}":
            self.calls.append((method, path, bearer))
            return 200, self.document
        return super().request(method, path, body=body, bearer=bearer, allowed_statuses=allowed_statuses)


def _collection_document() -> dict[str, object]:
    """从独立固定模式建立不与其他测试共享的合法响应。"""

    _status, document = _ActionQdrant("build_collection_create").request("GET", f"/collections/{_COLLECTION_REF}")
    assert isinstance(document, dict)
    return copy.deepcopy(document)


def _field_parent(document: dict[str, object], field_path: str) -> tuple[dict[str, object], str]:
    """定位最小变异字段，避免不相关字段随测试输入一同变化。"""

    parts = field_path.split("/")
    node = document
    for part in parts[:-1]:
        child = node[part]
        assert isinstance(child, dict)
        node = child
    return node, parts[-1]


@pytest.mark.parametrize(
    "field_path",
    (
        "status",
        "result/config/params/vectors/dense/size",
        "result/config/params/vectors/dense/distance",
        "result/config/params/vectors/dense/datatype",
        "result/config/params/sparse_vectors/lexical_bm25",
        "result/config/hnsw_config/m",
        "result/config/hnsw_config/ef_construct",
        "result/config/hnsw_config/full_scan_threshold",
        "result/config/quantization_config",
        "result/payload_schema/material_ref/data_type",
    ),
)
def test_control_and_writer_both_reject_missing_schema_observation(field_path: str) -> None:
    """必需观察字段缺失不能被默认值补齐，两条消费者必须同时失败。"""

    document = _collection_document()
    node, field = _field_parent(document, field_path)
    del node[field]
    with pytest.raises(worker.QdrantControlError, match="collection schema invalid"):
        worker._read_collection_schema_v1(_CollectionResponseQdrant(document), _COLLECTION_REF)
    with pytest.raises(ValueError):
        _verify_collection(QdrantJsonObjectV1(document))


@pytest.mark.parametrize(
    ("field_path", "value"),
    (
        ("status", "error"),
        ("status", None),
        ("result/config/params/vectors/dense/size", 1024.0),
        ("result/config/params/vectors/dense/size", True),
        ("result/config/params/vectors/dense/distance", 1),
        ("result/config/params/vectors/dense/datatype", None),
        ("result/config/params/sparse_vectors/lexical_bm25", []),
        ("result/config/hnsw_config/m", 16.0),
        ("result/config/hnsw_config/ef_construct", 100.0),
        ("result/config/hnsw_config/full_scan_threshold", 10000.0),
        ("result/config/quantization_config", False),
        ("result/payload_schema/material_ref", []),
        ("result/payload_schema/material_ref/data_type", 1),
        ("result/config/params/vectors/dense/hnsw_config", []),
        ("result/config/params/vectors/dense/hnsw_config", {"m": 16.0}),
        ("result/config/params/vectors/dense/hnsw_config", {"ef_construct": True}),
        ("result/config/params/vectors/dense/quantization_config", False),
    ),
    ids=[f"malformed-{index}" for index in range(17)],
)
def test_control_and_writer_share_exact_schema_type_rules(field_path: str, value: object) -> None:
    """数字相等不代表类型相等，错误响应和伪字段不能形成模式成功结论。"""

    document = _collection_document()
    node, field = _field_parent(document, field_path)
    node[field] = value
    with pytest.raises(worker.QdrantControlError, match="collection schema invalid"):
        worker._read_collection_schema_v1(_CollectionResponseQdrant(document), _COLLECTION_REF)
    with pytest.raises(ValueError):
        _verify_collection(QdrantJsonObjectV1(document))


@pytest.mark.parametrize(
    ("field_path", "value"),
    (
        ("result/config/params/vectors/dense/size", 512),
        ("result/config/params/vectors/dense/distance", "Dot"),
        ("result/config/params/vectors/dense/datatype", "float16"),
        ("result/config/hnsw_config/m", 32),
        ("result/config/hnsw_config/ef_construct", 200),
        ("result/config/hnsw_config/full_scan_threshold", 20000),
        ("result/config/quantization_config", {"scalar": {"type": "int8"}}),
        ("result/payload_schema/material_ref/data_type", "text"),
        ("result/config/params/vectors/dense/hnsw_config", {"m": 32}),
        ("result/config/params/vectors/dense/hnsw_config", {"ef_construct": 200}),
        ("result/config/params/vectors/dense/hnsw_config", {"full_scan_threshold": 20000}),
        ("result/config/params/vectors/dense/quantization_config", {"scalar": {"type": "int8"}}),
    ),
    ids=[f"mismatch-{index}" for index in range(12)],
)
def test_control_preserves_negative_postcondition_while_writer_rejects(
    field_path: str,
    value: object,
) -> None:
    """合法类型但配置不同必须保留负向观察，不能把实际值覆盖成批准值。"""

    document = _collection_document()
    node, field = _field_parent(document, field_path)
    node[field] = value
    client = _CollectionResponseQdrant(document)
    observed = worker._read_collection_schema_v1(client, _COLLECTION_REF)
    assert observed != _COLLECTION_SCHEMA
    payload = _action_payload("build_collection_create")
    task_input = OneShotTaskInputV1(
        outbox_ref=_OUTBOX_REF,
        operation_ref=_OPERATION_REF,
        attempt_count=1,
        task_code=OutboxTaskTypeV1.QDRANT_CONTROL.value,
        candidate_lock_digest=_DIGEST,
        version_manifest_digest=_DIGEST,
        database_claimed_at=datetime.now(UTC),
        host_boot_id="75d73d2f-7d57-4cb1-9afa-9c3be4bfbe1d",
        preclaim_boottime_ns=1,
        profile_deadline_boottime_ns=2,
        task_input=payload,
    )
    result = worker._apply_or_observe_action_v1(
        client=client,
        payload=payload,
        task_input=task_input,
        mutate=False,
    )
    assert result["requested_postcondition_matches"] is False
    assert all(method == "GET" for method, _path, _bearer in client.calls)
    with pytest.raises(ValueError):
        _verify_collection(QdrantJsonObjectV1(document))


def test_collection_schema_digest_ignores_only_existing_runtime_metadata() -> None:
    """运行计数和物理存储附加字段不改写已批准模式，也不改变其摘要。"""

    document = _collection_document()
    result, _ = _field_parent(document, "result/unused")
    result.update(status="green", points_count=321, optimizer_status="ok")
    config, _ = _field_parent(document, "result/config/unused")
    config["optimizer_config"] = {"deleted_threshold": 0.2}
    dense, _ = _field_parent(document, "result/config/params/vectors/dense/unused")
    dense["on_disk"] = False
    lexical, _ = _field_parent(document, "result/config/params/sparse_vectors/lexical_bm25/unused")
    lexical.update(index={"on_disk": False})
    material, _ = _field_parent(document, "result/payload_schema/material_ref/unused")
    material["points"] = 321
    observed = worker._read_collection_schema_v1(_CollectionResponseQdrant(document), _COLLECTION_REF)
    assert observed == _COLLECTION_SCHEMA
    assert _verify_collection(QdrantJsonObjectV1(document)) == worker._digest_v1(_COLLECTION_SCHEMA)


def test_expected_collection_schema_never_shares_mutable_request_state() -> None:
    """创建请求中的嵌套容器被修改后，后续比较仍使用未被污染的批准模式。"""

    schema = expected_collection_schema_v1()
    parent, field = _field_parent(schema, "vectors/dense/size")
    parent[field] = 1
    schema["hnsw_config"] = {}
    assert expected_collection_schema_v1() == _COLLECTION_SCHEMA


@pytest.mark.parametrize(
    "overrides",
    (None, {}, {"m": None}, {"m": 16}, {"ef_construct": 100, "full_scan_threshold": 10000}),
    ids=["inherited", "empty", "null-field", "same-m", "same-thresholds"],
)
def test_dense_schema_overrides_preserve_effective_approved_digest(overrides: object) -> None:
    """省略、空对象、null 字段和等值覆盖不能把合法继承误判为配置变化。"""

    document = _collection_document()
    dense, _ = _field_parent(document, "result/config/params/vectors/dense/unused")
    dense["hnsw_config"] = overrides
    dense["quantization_config"] = None
    assert _verify_collection(QdrantJsonObjectV1(document)) == worker._digest_v1(_COLLECTION_SCHEMA)


def test_dense_schema_override_cannot_hide_unapproved_collection_default() -> None:
    """局部等于批准值也不能遮蔽集合默认值变化，保留原有集合核对。"""

    document = _collection_document()
    global_hnsw, field = _field_parent(document, "result/config/hnsw_config/m")
    global_hnsw[field] = 32
    dense, _ = _field_parent(document, "result/config/params/vectors/dense/unused")
    dense["hnsw_config"] = {"m": 16}
    with pytest.raises(ValueError):
        _verify_collection(QdrantJsonObjectV1(document))


@pytest.mark.parametrize("comparator", ("max_sim", "unknown_comparator"))
def test_multivector_configuration_is_a_negative_single_vector_observation(comparator: str) -> None:
    """集合开启多向量后不能冒充批准的单向量模式，控制与写入保留各自失败职责。"""

    document = _collection_document()
    dense, field = _field_parent(document, "result/config/params/vectors/dense/multivector_config")
    dense[field] = {"comparator": comparator}
    observed = worker._read_collection_schema_v1(_CollectionResponseQdrant(document), _COLLECTION_REF)
    assert observed != _COLLECTION_SCHEMA
    assert observed["vectors"] == {
        "dense": {
            "size": 1024,
            "distance": "Cosine",
            "datatype": "float32",
            "multivector_config": {"comparator": comparator},
        }
    }
    with pytest.raises(ValueError):
        _verify_collection(QdrantJsonObjectV1(document))


@pytest.mark.parametrize(
    "configuration",
    (False, 1, "max_sim", [], {}, {"comparator": None}, {"comparator": True}),
    ids=["boolean", "integer", "string", "array", "missing-comparator", "null-comparator", "boolean-comparator"],
)
def test_multivector_malformed_observations_are_rejected_by_both_consumers(configuration: object) -> None:
    """可选配置一旦出现就必须可解释；不能把错误类型或缺失比较器当成未启用。"""

    document = _collection_document()
    dense, field = _field_parent(document, "result/config/params/vectors/dense/multivector_config")
    dense[field] = configuration
    with pytest.raises(worker.QdrantControlError, match="collection schema invalid"):
        worker._read_collection_schema_v1(_CollectionResponseQdrant(document), _COLLECTION_REF)
    with pytest.raises(ValueError):
        _verify_collection(QdrantJsonObjectV1(document))


def test_multivector_null_keeps_the_approved_single_vector_digest() -> None:
    """省略或 null 都表示未启用多向量，合法单向量的模式及字节摘要保持不变。"""

    document = _collection_document()
    expected_digest = _verify_collection(QdrantJsonObjectV1(document))
    dense, field = _field_parent(document, "result/config/params/vectors/dense/multivector_config")
    dense[field] = None
    assert worker._read_collection_schema_v1(_CollectionResponseQdrant(document), _COLLECTION_REF) == _COLLECTION_SCHEMA
    assert _verify_collection(QdrantJsonObjectV1(document)) == expected_digest


@pytest.mark.parametrize("mode", ("missing", "null", "none", "wrong-case", "empty"))
def test_bm25_disabled_idf_is_not_an_approved_observation(mode: str) -> None:
    """原生 BM25 的 IDF 未启用时不能靠默认值补成成功模式，控制与写入共享实际观察。"""

    document = _collection_document()
    lexical, field = _field_parent(document, "result/config/params/sparse_vectors/lexical_bm25/modifier")
    if mode == "missing":
        lexical.pop(field, None)
    else:
        lexical[field] = {"null": None, "none": "none", "wrong-case": "IDF", "empty": ""}[mode]
    client = _CollectionResponseQdrant(document)
    observed = worker._read_collection_schema_v1(client, _COLLECTION_REF)
    assert observed != expected_collection_schema_v1()
    payload = _action_payload("build_collection_create")
    task_input = OneShotTaskInputV1(
        outbox_ref=_OUTBOX_REF,
        operation_ref=_OPERATION_REF,
        attempt_count=1,
        task_code=OutboxTaskTypeV1.QDRANT_CONTROL.value,
        candidate_lock_digest=_DIGEST,
        version_manifest_digest=_DIGEST,
        database_claimed_at=datetime.now(UTC),
        host_boot_id="75d73d2f-7d57-4cb1-9afa-9c3be4bfbe1d",
        preclaim_boottime_ns=1,
        profile_deadline_boottime_ns=2,
        task_input=payload,
    )
    result = worker._apply_or_observe_action_v1(
        client=client, payload=payload, task_input=task_input, mutate=False,
    )
    assert result["requested_postcondition_matches"] is False
    assert all(method == "GET" for method, _path, _bearer in client.calls)
    with pytest.raises(ValueError):
        _verify_collection(QdrantJsonObjectV1(document))


@pytest.mark.parametrize(
    "modifier", (False, True, 1, 1.0, {}, []),
    ids=["false", "true", "int", "float", "object", "array"],
)
def test_bm25_idf_observation_rejects_non_text_types(modifier: object) -> None:
    """配置存在但类型错误不能构造受信模式，也不能通过字符串化绕过检查。"""

    document = _collection_document()
    lexical, field = _field_parent(document, "result/config/params/sparse_vectors/lexical_bm25/modifier")
    lexical[field] = modifier
    with pytest.raises(worker.QdrantControlError):
        worker._read_collection_schema_v1(_CollectionResponseQdrant(document), _COLLECTION_REF)
    with pytest.raises(ValueError):
        _verify_collection(QdrantJsonObjectV1(document))


def test_bm25_creation_enables_idf_in_the_actual_http_body() -> None:
    """创建请求必须实际发送 IDF 参数，而不是只在内存批准模式里宣称已经启用。"""

    client = _ActionQdrant("build_collection_create")
    worker._create_collection_v1(client, _COLLECTION_REF)
    body = client.bodies[0]
    assert body is not None
    assert body["sparse_vectors"] == {"lexical_bm25": {"modifier": "idf"}}
    assert client.calls[0][:2] == ("PUT", f"/collections/{_COLLECTION_REF}?timeout=60")
    assert client.bodies[1:] == [
        {"field_name": "material_ref", "field_schema": "keyword"},
        {"field_name": "source_ref", "field_schema": "keyword"},
    ]


def test_bm25_enabled_idf_produces_the_approved_schema_digest() -> None:
    """真实启用的逆文档频率参与模式身份，两个消费方必须得到同一批准摘要。"""

    document = _collection_document()
    lexical, field = _field_parent(document, "result/config/params/sparse_vectors/lexical_bm25/modifier")
    lexical[field] = "idf"
    observed = worker._read_collection_schema_v1(_CollectionResponseQdrant(document), _COLLECTION_REF)
    assert observed == expected_collection_schema_v1()
    assert _verify_collection(QdrantJsonObjectV1(document)) == worker._digest_v1(observed)
