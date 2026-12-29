"""验证父资料处理容器的 SOCK_SEQPACKET broker 客户端与 FD 所有权。"""

from __future__ import annotations

import hmac
import importlib
import os
import socket
import struct
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from unittest.mock import Mock

import pytest

from agent_contracts.knowledge.primitives import (
    KnowledgeContractError,
    canonical_json_bytes_v1,
    decode_canonical_json_object_v1,
)
from host_filesystem.file_identity import same_file_snapshot_v1
from knowledge_base.adapters.document_processing.document_parser import DocumentParserProtocolFailure
from knowledge_base.adapters.execution import content_task_broker as broker_module
from knowledge_base.adapters.execution._posix_scm_rights import (
    PosixScmRightsError,
    close_descriptors_v1,
    receive_seqpacket_v1,
    send_seqpacket_v1,
)
from knowledge_base.adapters.execution.content_task_broker import PosixContentTaskBrokerClientV1
from knowledge_base.domain.build.build_broker import IMPORT_BUILD_WORKER_GID_V1
from knowledge_base.domain.foundation.wire_uint64 import parse_positive_uint64_decimal_v1
from knowledge_base.domain.import_processing.document_parser import (
    DocumentParserActionV1,
)
from knowledge_base.domain.import_processing.import_operation_identity import ImportOperationIdentityV1
from knowledge_base.domain.import_processing.imports import ImportMediaTypeV1, ImportObjectV1
from knowledge_base.ports.document_processing import DocumentContentRejected, MalwareScanStageV1

_requires_posix_fd_transport = pytest.mark.skipif(
    os.name != "posix" or not hasattr(socket, "SOCK_SEQPACKET") or not hasattr(os, "memfd_create"),
    reason="需要 Linux Unix SOCK_SEQPACKET、SCM_RIGHTS 与 sealed memfd",
)

_FCNTL = importlib.import_module("fcntl") if os.name == "posix" else None
_UUID7_TIMESTAMP = 0x018F0A123456
_OPERATION_REF = "018f0a12-3456-7001-8000-000000000001"
_SCAN_REF = "018f0a12-3456-7002-8000-000000000002"
_OBSERVED_AT = datetime(2026, 9, 2, 8, 0, tzinfo=UTC)


def test_authenticated_link_rejection_preserves_content_failure_classification() -> None:
    """工作器的非法协议结果经过真实认证响应校验，仍归为内容拒绝而非可重试执行故障。"""
    binding = broker_module._OpenedParserBindingV1(
        task_ref=_SCAN_REF, action=DocumentParserActionV1.DOCLING_PARSE,
        launch_deadline_boottime_ns=10, credential=b"synthetic-parser-test-credential",
    )
    request_digest = "sha256:" + "a" * 64
    response: dict[str, object] = {
        "action_code": binding.action.value, "completed_boottime_ns": "2",
        "failure_code": "source_link_protocol_restricted", "outcome": "failed",
        "request_digest": request_digest, "result": {}, "schema_version": 1,
        "sequence": 1, "task_ref": binding.task_ref,
    }
    response["response_proof"] = broker_module._hmac_digest(
        binding.credential, broker_module._RESPONSE_HMAC_DOMAIN + canonical_json_bytes_v1(response),
    )
    with pytest.raises(DocumentContentRejected, match="source_link_protocol_restricted"):
        broker_module._verify_parser_response(
            canonical_json_bytes_v1(response), descriptors=(), binding=binding,
            request_digest=request_digest, started_ns=1, deadline_ns=10,
        )


@pytest.mark.parametrize("part,mismatched,accepted", [
    ("attachments/data.xlsx", False, True), ("/host/private/document.xlsx", False, False),
    ("attachments/data.xlsx", True, False),
])
def test_authenticated_parser_diagnostic_is_bounded_and_bound_to_failure(
    part: str, mismatched: bool, accepted: bool,
) -> None:
    binding = broker_module._OpenedParserBindingV1(
        task_ref=_SCAN_REF, action=DocumentParserActionV1.DOCLING_PARSE,
        launch_deadline_boottime_ns=10, credential=b"synthetic-parser-test-credential",
    )
    request_digest = "sha256:" + "a" * 64
    response: dict[str, object] = {
        "action_code": binding.action.value, "completed_boottime_ns": "2",
        "failure_code": "workbook_structure_invalid", "outcome": "failed",
        "request_digest": request_digest, "result": {}, "schema_version": 1,
        "sequence": 1, "task_ref": binding.task_ref, "failure_detail": {
            "reason_code": "workbook_cell_value_invalid" if mismatched else "workbook_structure_invalid",
            "part": part, "object_type": "embedded_workbook",
        },
    }
    response["response_proof"] = broker_module._hmac_digest(
        binding.credential, broker_module._RESPONSE_HMAC_DOMAIN + canonical_json_bytes_v1(response),
    )
    expected = DocumentContentRejected if accepted else DocumentParserProtocolFailure
    with pytest.raises(expected) as raised:
        broker_module._verify_parser_response(
            canonical_json_bytes_v1(response), descriptors=(), binding=binding,
            request_digest=request_digest, started_ns=1, deadline_ns=10,
        )
    if accepted:
        assert isinstance(raised.value, DocumentContentRejected)
        assert raised.value.issue is not None and raised.value.issue.part == part


@pytest.mark.parametrize("pid,uid,gid,accepted", (
    (0, 0, 0, True), (42, 0, 0, True), (-1, 0, 0, False),
    (0, IMPORT_BUILD_WORKER_GID_V1, 0, False), (0, 0, IMPORT_BUILD_WORKER_GID_V1, False),
))
def test_client_peer_accepts_namespace_invisible_pid_only_with_exact_ids(
    monkeypatch: pytest.MonkeyPatch, pid: int, uid: int, gid: int, accepted: bool,
) -> None:
    """不可见 PID 零不取消内核 UID/GID 认证，负 PID 和任一身份漂移仍拒绝。"""
    monkeypatch.setattr(socket, "SO_PEERCRED", 17, raising=False)

    def peer_credentials(level: int, option: int, length: int) -> bytes:
        """提供受控内核凭证，保留查询参数和生产身份判定。"""
        assert (level, option, length) == (socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
        return struct.pack("3i", pid, uid, gid)

    peer = Mock(spec=socket.socket, getsockopt=Mock(side_effect=peer_credentials))

    def check() -> None:
        """调用唯一客户端凭证规则，不运行宿主父进程认证。"""
        broker_module._require_peer(
            peer, uid=0, gid=0, failure_code="content_task_broker_peer_invalid",
            failure_type=broker_module.ContentTaskBrokerProtocolFailure,
        )

    if accepted:
        check()
    else:
        with pytest.raises(broker_module.ContentTaskBrokerProtocolFailure):
            check()
    peer.getsockopt.assert_called_once()


class _StableFileReader:
    def __init__(self, descriptor: int) -> None:
        self._descriptor = descriptor
        self._snapshot = os.fstat(descriptor)

    @property
    def descriptor(self) -> int:
        return self._descriptor

    @property
    def size_bytes(self) -> int:
        return self._snapshot.st_size

    def iter_chunks(self, *, chunk_size: int = 1_048_576) -> Iterator[bytes]:
        offset = 0
        while offset < self.size_bytes:
            chunk = os.pread(self._descriptor, min(chunk_size, self.size_bytes - offset), offset)
            if not chunk:
                raise AssertionError("unexpected short read")
            offset += len(chunk)
            yield chunk

    def verify_unchanged(self) -> None:
        assert same_file_snapshot_v1(self._snapshot, os.fstat(self._descriptor))


class _SealedObservation:
    def __init__(self, descriptor: int, canonical_bytes: bytes) -> None:
        self._descriptor = descriptor
        self._canonical_bytes = canonical_bytes
        self._snapshot = os.fstat(descriptor)

    @property
    def descriptor(self) -> int:
        return self._descriptor

    def verify_unchanged(self) -> None:
        assert same_file_snapshot_v1(self._snapshot, os.fstat(self._descriptor))
        assert os.pread(self._descriptor, self._snapshot.st_size, 0) == self._canonical_bytes


class _TimeObservationProvider:
    @contextmanager
    def open_observation(
        self,
        *,
        operation_ref: str,
        scan_ref: str,
        sequence: int,
    ) -> Iterator[_SealedObservation]:
        canonical_bytes = canonical_json_bytes_v1(
            {
                "database_role_id": "kb_import_build_service",
                "operation_ref": operation_ref,
                "query_code": "postgresql_clock_timestamp_single_value_v1",
                "scan_ref": scan_ref,
                "schema_version": 1,
                "sequence": str(sequence),
                "single_postgresql_observed_at": _OBSERVED_AT.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            }
        )
        descriptor = _sealed_read_only_memfd(canonical_bytes)
        try:
            yield _SealedObservation(descriptor, canonical_bytes)
        finally:
            os.close(descriptor)


class _OperationIdentityReader:
    def __init__(self, *, started_ns: int | None = None) -> None:
        self._started_ns = started_ns if started_ns is not None else time_boottime_ns() - 1_000_000_000

    def read(self) -> ImportOperationIdentityV1:
        return ImportOperationIdentityV1(
            operation_ref=_OPERATION_REF,
            parent_started_boottime_ns=self._started_ns,
            parent_deadline_boottime_ns=self._started_ns + 691_200 * 1_000_000_000,
        )


def _uuid7(sequence: int) -> str:
    value = (_UUID7_TIMESTAMP << 80) | (0x7 << 76) | ((sequence & 0xFFF) << 64)
    value |= (0b10 << 62) | sequence
    return str(uuid.UUID(int=value))


def _sealed_read_only_memfd(payload: bytes) -> int:
    assert _FCNTL is not None
    writable = os.memfd_create("content-task-broker-test-v1", os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING)
    try:
        assert os.write(writable, payload) == len(payload)
        seals = _FCNTL.F_SEAL_GROW | _FCNTL.F_SEAL_SEAL | _FCNTL.F_SEAL_SHRINK | _FCNTL.F_SEAL_WRITE
        _FCNTL.fcntl(writable, _FCNTL.F_ADD_SEALS, seals)
        readonly = os.open(f"/proc/self/fd/{writable}", os.O_RDONLY | os.O_CLOEXEC)
    finally:
        os.close(writable)
    return readonly


def _item(payload: bytes) -> ImportObjectV1:
    return ImportObjectV1(
        original_filename=None,
        relative_path="documents/source.pdf",
        sha256="sha256:" + sha256(payload).hexdigest(),
        size_bytes=len(payload),
        media_type=ImportMediaTypeV1.TEXT_PDF,
        source_object_ref=_uuid7(10),
        source_ref=_uuid7(11),
        source_version_ref=_uuid7(12),
        rights_basis_ref=_uuid7(13),
        classification_ref="public",
        acl_policy_ref=_uuid7(14),
        acl_policy_version=1,
        acl_policy_digest="sha256:" + "1" * 64,
        source_lineage_ref=_uuid7(15),
        citation_source_label="测试来源",
        citation_version_label="2026-09",
        citation_as_of_visibility="business_date",
        business_effective_at=None,
        business_timezone="Asia/Shanghai",
    )


@pytest.mark.skipif(sys.platform != "linux", reason="需要 Linux SOCK_SEQPACKET 与 SCM_RIGHTS")
def test_seqpacket_fd_round_trip_marks_received_descriptor_cloexec(tmp_path: Path) -> None:
    """同一数据包携带的 FD 必须由 MSG_CMSG_CLOEXEC 安装且由接收方显式回收。"""

    assert _FCNTL is not None
    source_path = tmp_path / "source.bin"
    source_path.write_bytes(b"stable")
    source = os.open(source_path, os.O_RDONLY | os.O_CLOEXEC)
    sender, receiver = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    received: tuple[int, ...] = ()
    try:
        send_seqpacket_v1(sender, b'{"schema_version":1}', descriptors=(source,), maximum_payload_bytes=65_536)
        payload, received = receive_seqpacket_v1(
            receiver,
            maximum_payload_bytes=65_536,
            maximum_descriptors=1,
        )
        assert payload == b'{"schema_version":1}'
        assert len(received) == 1
        assert _FCNTL.fcntl(received[0], _FCNTL.F_GETFD) & _FCNTL.FD_CLOEXEC
        assert os.pread(received[0], 6, 0) == b"stable"
    finally:
        close_descriptors_v1(received)
        os.close(source)
        sender.close()
        receiver.close()


@pytest.mark.skipif(sys.platform != "linux", reason="需要 Linux 文件权限与 CLOCK_BOOTTIME")
def test_operation_identity_reader_uses_fixed_closed_canonical_file(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """客户端身份只能来自 launcher 固定单文件，不能由业务调用参数替代。"""

    started_ns = time_boottime_ns() - 1_000_000_000
    identity_path = tmp_path / "operation-identity.json"
    identity_path.write_bytes(
        canonical_json_bytes_v1(
            {
                "operation_ref": _OPERATION_REF,
                "parent_deadline_boottime_ns": str(started_ns + 691_200 * 1_000_000_000),
                "parent_started_boottime_ns": str(started_ns),
                "schema_version": 1,
            }
        )
    )
    identity_path.chmod(0o440)
    monkeypatch.setattr(broker_module, "_OPERATION_IDENTITY_PATH", identity_path)
    monkeypatch.setattr(broker_module, "_BROKER_SERVER_UID", os.geteuid())
    monkeypatch.setattr(broker_module, "IMPORT_BUILD_WORKER_GID_V1", os.getegid())
    identity = broker_module._PosixImportOperationIdentityReaderV1().read()  # noqa: SLF001
    assert identity.operation_ref == _OPERATION_REF
    assert identity.parent_deadline_boottime_ns - identity.parent_started_boottime_ns == 691_200 * 1_000_000_000


def test_operation_identity_rejects_non_frozen_deadline_relation() -> None:
    """调用者不能通过缩放截止值制造与 launcher sealed 身份不同的会话。"""

    with pytest.raises(KnowledgeContractError):
        ImportOperationIdentityV1(
            operation_ref=_OPERATION_REF,
            parent_started_boottime_ns=1,
            parent_deadline_boottime_ns=2,
        )


def test_client_exposes_launcher_identity_and_rejects_binding_record_reuse() -> None:
    """composition 可比对三字段；同一操作内两次扫描不能接纳同一记录。"""

    started_ns = 1_000_000_000
    client = PosixContentTaskBrokerClientV1(
        time_observations=_TimeObservationProvider(),
        operation_identity_reader=_OperationIdentityReader(started_ns=started_ns),
        boottime_ns=lambda: started_ns + 1,
    )
    digest = "sha256:" + "9" * 64
    try:
        assert client.operation_identity.operation_ref == _OPERATION_REF
        client._adopt_binding_record_digest_v1({"binding_verification_record_digest": digest})
        with pytest.raises(broker_module.ContentTaskBrokerProtocolFailure, match="binding_record_reused"):
            client._adopt_binding_record_digest_v1({"binding_verification_record_digest": digest})
    finally:
        client.close()


@pytest.mark.parametrize("close_during_connect", (False, True), ids=("invalid-socket", "closed-before-adoption"))
def test_custom_connection_rejection_closes_unadopted_socket(
    monkeypatch: pytest.MonkeyPatch,
    close_during_connect: bool,
) -> None:
    """连接类型错误或建连期间客户端已关闭时，迟到连接都必须立即回收。"""

    unix_family = getattr(socket, "AF_UNIX", 1)
    seqpacket = getattr(socket, "SOCK_SEQPACKET", 5)

    class Connection:
        def __init__(self) -> None:
            self.family = unix_family
            self.closed = False

        def getsockopt(self, _level: int, _option: int, *_args: object) -> int:
            return seqpacket if close_during_connect else socket.SOCK_STREAM

        def close(self) -> None:
            self.closed = True

    started_ns = 1_000_000_000
    connection = Connection()

    def connect() -> Connection:
        if close_during_connect:
            client.close()
        return connection

    monkeypatch.setattr(os, "name", "posix")
    monkeypatch.setattr(socket, "AF_UNIX", unix_family, raising=False)
    monkeypatch.setattr(socket, "SOCK_SEQPACKET", seqpacket, raising=False)
    monkeypatch.setattr(socket, "MSG_CMSG_CLOEXEC", 1, raising=False)
    monkeypatch.setattr(broker_module, "_require_peer", lambda *_args, **_kwargs: None)
    client = PosixContentTaskBrokerClientV1(
        time_observations=_TimeObservationProvider(),
        operation_identity_reader=_OperationIdentityReader(started_ns=started_ns),
        # 故障注入替身：连接替身只实现此传输失败路径所需行为。
        connection_factory=connect,  # type: ignore[arg-type]
        boottime_ns=lambda: started_ns + 1,
    )

    with pytest.raises(
        broker_module.ContentTaskBrokerProtocolFailure,
        match="content_task_broker_client_closed" if close_during_connect else "content_task_broker_socket_invalid",
    ):
        client._connect_v1(  # noqa: SLF001
            broker_module._BootDeadlineV1(started_ns + 2, lambda: started_ns + 1),  # noqa: SLF001
        )

    assert connection.closed is True
    assert client._connection is None  # noqa: SLF001


@pytest.mark.parametrize("body_failure", (False, True), ids=("return-invalidated", "body-error-preserved"))
def test_docling_connection_close_failure_reclaims_unreturned_output(
    monkeypatch: pytest.MonkeyPatch,
    body_failure: bool,
) -> None:
    """交换结果因连接清理失败而不可交付时，已接管的输出 FD 必须同步关闭。"""

    unix_family = getattr(socket, "AF_UNIX", 1)
    seqpacket = getattr(socket, "SOCK_SEQPACKET", 5)

    class Reader:
        descriptor = 7

        def __init__(self) -> None:
            self.verifications = 0

        def verify_unchanged(self) -> None:
            self.verifications += 1
            if body_failure and self.verifications == 2:
                raise KnowledgeContractError("injected reader identity change")

    class Output:
        def __init__(self) -> None:
            self.closed = False

        def close(self) -> None:
            self.closed = True

    class Connection:
        def settimeout(self, _seconds: float) -> None:
            return None

        def connect(self, _path: str) -> None:
            return None

        def close(self) -> None:
            raise OSError("injected connection close failure")

    output = Output()
    connection = Connection()
    snapshot = os.stat_result((0,) * 10)
    binding = broker_module._OpenedParserBindingV1(  # noqa: SLF001
        task_ref=_uuid7(31),
        action=DocumentParserActionV1.DOCLING_PARSE,
        launch_deadline_boottime_ns=200,
        credential=b"c" * 32,
    )
    transport = broker_module._BrokerOpenedDoclingTaskTransportV1(  # noqa: SLF001
        binding,
        boottime_ns=lambda: 100,
    )
    monkeypatch.setattr(socket, "AF_UNIX", unix_family, raising=False)
    monkeypatch.setattr(socket, "SOCK_SEQPACKET", seqpacket, raising=False)
    monkeypatch.setattr(socket, "socket", lambda *_args: connection)
    monkeypatch.setattr(broker_module, "_require_parser_input_descriptor", lambda _reader: None)
    monkeypatch.setattr(broker_module, "_read_socket_identity", lambda *_args, **_kwargs: snapshot)
    monkeypatch.setattr(broker_module, "_require_peer", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(os, "lstat", lambda _path: snapshot)
    monkeypatch.setattr(broker_module, "same_file_snapshot_v1", lambda *_args: True)
    monkeypatch.setattr(broker_module, "send_seqpacket_v1", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        broker_module,
        "receive_parser_result",
        lambda *_args, **_kwargs: (b"response", (1 << 30,)),
    )
    monkeypatch.setattr(broker_module, "_verify_parser_response", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(
        broker_module,
        "_verify_parser_output_descriptor",
        lambda *_args, **_kwargs: output,
    )
    arguments = {
        key: "locked" for key in broker_module._PARSER_REQUEST_ARGUMENT_FIELDS[DocumentParserActionV1.DOCLING_PARSE]
    }

    if body_failure:
        with pytest.raises(KnowledgeContractError, match="injected reader identity change") as captured:
            # 故障注入替身：Reader 仅提供协议拒绝分支读取的最小接口。
            transport.exchange(reader=Reader(), arguments=arguments, expect_output=True)  # type: ignore[arg-type]
        assert captured.value.__notes__ == ["document parser connection cleanup failed: OSError"]
    else:
        with pytest.raises(
            DocumentParserProtocolFailure,
            match="document_parser_transport_unavailable",
        ):
            # 故障注入替身：Reader 仅提供短读失败分支读取的最小接口。
            transport.exchange(reader=Reader(), arguments=arguments, expect_output=True)  # type: ignore[arg-type]

    assert output.closed is True


def test_client_supports_full_uint64_sequence_and_closes_before_wraparound() -> None:
    """序号可越过安全整数，并在 uint64 上限后稳定关闭而不回绕。"""

    started_ns = 1_000_000_000
    client = PosixContentTaskBrokerClientV1(
        time_observations=_TimeObservationProvider(),
        operation_identity_reader=_OperationIdentityReader(started_ns=started_ns),
        boottime_ns=lambda: started_ns + 1,
    )
    client._sequence = (1 << 53) - 1
    assert client._peek_next_sequence_v1() == 1 << 53
    client._sequence = (1 << 64) - 1

    with pytest.raises(
        broker_module.ContentTaskBrokerProtocolFailure,
        match="content_task_broker_sequence_exhausted",
    ):
        client._peek_next_sequence_v1()
    assert client._closed is True


@pytest.mark.parametrize(
    "value",
    [1, True, "", "0", "+1", "-1", "01", "1.0", "１", str(1 << 64)],
)
def test_wire_uint64_rejects_noncanonical_or_out_of_range_values(value: object) -> None:
    """共享 wire 原语拒绝整数 JSON、零、符号、前导零、非 ASCII 与越界。"""

    with pytest.raises(ValueError):
        parse_positive_uint64_decimal_v1(value)
    assert parse_positive_uint64_decimal_v1(str(1 << 53)) == 1 << 53
    assert parse_positive_uint64_decimal_v1(str((1 << 64) - 1)) == (1 << 64) - 1


@pytest.mark.parametrize("case", ["payload_truncated", "descriptor_overflow"])
@pytest.mark.skipif(sys.platform != "linux", reason="需要 Linux SOCK_SEQPACKET、SCM_RIGHTS 与 /proc/self/fd")
def test_seqpacket_rejection_closes_every_installed_descriptor(tmp_path: Path, case: str) -> None:
    """消息或控制面超限时，recvmsg 已安装的 FD 不得残留在当前进程。"""

    source_path = tmp_path / "source.bin"
    source_path.write_bytes(b"stable")
    first = os.open(source_path, os.O_RDONLY | os.O_CLOEXEC)
    second = os.dup(first)
    sender, receiver = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    try:
        baseline = set(os.listdir("/proc/self/fd"))
        if case == "payload_truncated":
            send_seqpacket_v1(sender, b"123456789", descriptors=(first,), maximum_payload_bytes=16)
            maximum_payload, maximum_descriptors = 8, 1
        else:
            send_seqpacket_v1(sender, b"{}", descriptors=(first, second), maximum_payload_bytes=16)
            maximum_payload, maximum_descriptors = 16, 1
        with pytest.raises(PosixScmRightsError):
            receive_seqpacket_v1(
                receiver,
                maximum_payload_bytes=maximum_payload,
                maximum_descriptors=maximum_descriptors,
            )
        assert set(os.listdir("/proc/self/fd")) == baseline
    finally:
        os.close(second)
        os.close(first)
        sender.close()
        receiver.close()


@pytest.mark.parametrize("scan_outcome", ["clean", "content_rejected"])
@pytest.mark.parametrize("stage", (MalwareScanStageV1.RAW, MalwareScanStageV1.CANONICAL))
@_requires_posix_fd_transport
def test_malware_scan_uses_exact_sequence_identity_and_two_descriptors(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    scan_outcome: str,
    stage: MalwareScanStageV1,
) -> None:
    """真实 seqpacket 证明 SCAN_MALWARE 只发送内容与数据库时间两个 FD。"""

    payload = b"stable-pdf-source"
    source_path = tmp_path / "source.pdf"
    source_path.write_bytes(payload)
    descriptor = os.open(source_path, os.O_RDONLY | os.O_CLOEXEC)
    reader = _StableFileReader(descriptor)
    item = _item(payload)
    parent, host = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    monkeypatch.setattr(broker_module, "_BROKER_SERVER_UID", os.geteuid())
    monkeypatch.setattr(broker_module, "_BROKER_SERVER_GID", os.getegid())
    server_errors: list[BaseException] = []

    def serve() -> None:
        received: tuple[int, ...] = ()
        try:
            request_bytes, received = receive_seqpacket_v1(
                host,
                maximum_payload_bytes=65_536,
                maximum_descriptors=2,
            )
            request = decode_canonical_json_object_v1(request_bytes, field_name="test broker request")
            assert request == {
                "action": "SCAN_MALWARE",
                "operation_ref": _OPERATION_REF,
                "scan_ref": _SCAN_REF,
                "scan_stage": stage.value,
                "schema_version": 1,
                "sequence": "1",
            }
            assert len(received) == 2
            assert os.pread(received[0], len(payload), 0) == payload
            if stage is MalwareScanStageV1.CANONICAL:
                assert broker_module._descriptor_is_sealed_memfd_v1(received[0], os.fstat(received[0]))
            else:
                assert os.fstat(received[0]).st_nlink == 1
            observation = decode_canonical_json_object_v1(
                os.pread(received[1], os.fstat(received[1]).st_size, 0),
                field_name="test time observation",
            )
            assert observation["sequence"] == "1"
            assert observation["scan_ref"] == _SCAN_REF
            response = {
                "action": "SCAN_MALWARE",
                "binding_verification_record_digest": "sha256:" + "2" * 64,
                "failure_code": None,
                "input_digest": item.sha256,
                "input_size_bytes": len(payload),
                "malware_signature_operation_identity_digest": "sha256:" + "3" * 64,
                "operation_ref": _OPERATION_REF,
                "outcome": "succeeded",
                "scan_outcome_code": scan_outcome,
                "scan_ref": _SCAN_REF,
                "scan_stage": stage.value,
                "scanner_identity_digest": "sha256:" + "4" * 64,
                "schema_version": 1,
                "sequence": "1",
                "signature_build_at": (_OBSERVED_AT - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                "signature_file_inventory_digest": "sha256:" + "5" * 64,
                "single_postgresql_observed_at": _OBSERVED_AT.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                "verification_record_expires_at": (_OBSERVED_AT + timedelta(minutes=15)).strftime(
                    "%Y-%m-%dT%H:%M:%S.%fZ"
                ),
            }
            send_seqpacket_v1(
                host,
                canonical_json_bytes_v1(response),
                maximum_payload_bytes=65_536,
            )
        except BaseException as error:
            server_errors.append(error)
        finally:
            close_descriptors_v1(received)
            host.close()

    server = threading.Thread(target=serve)
    server.start()
    client = PosixContentTaskBrokerClientV1(
        time_observations=_TimeObservationProvider(),
        operation_identity_reader=_OperationIdentityReader(),
        connection_factory=lambda: parent,
        identity_factory=lambda: _SCAN_REF,
    )
    try:
        with client.open_scanner(item=item, stage=stage) as scanner:
            if scan_outcome == "content_rejected":
                with pytest.raises(DocumentContentRejected):
                    scanner.scan(
                        reader=reader,
                        expected_digest=item.sha256,
                        stage=stage,
                    )
                assert client._closed is True
            else:
                result = scanner.scan(
                    reader=reader,
                    expected_digest=item.sha256,
                    stage=stage,
                )
                assert result.input_digest == item.sha256
                assert result.input_size_bytes == len(payload)
                assert result.scanner_identity_digest == "sha256:" + "4" * 64
                assert result.malware_signature_operation_identity_digest == "sha256:" + "3" * 64
                assert result.single_postgresql_observed_at == _OBSERVED_AT
    finally:
        client.close()
        os.close(descriptor)
        server.join(timeout=5)
    assert not server.is_alive()
    assert server_errors == []


@_requires_posix_fd_transport
def test_canonical_snapshot_digest_failure_closes_new_descriptors(tmp_path: Path) -> None:
    """正文摘要不符时不交接快照，关闭新 FD，仍由原读者拥有原文件。"""
    path = tmp_path / "canonical.txt"
    path.write_bytes(b"validated canonical text")
    descriptor = os.open(path, os.O_RDONLY | os.O_CLOEXEC)
    try:
        before = len(list(Path("/proc/self/fd").iterdir()))
        with (
            pytest.raises(broker_module.ContentTaskBrokerProtocolFailure, match="scan_input_invalid"),
            broker_module._canonical_scan_reader_v1(
                _StableFileReader(descriptor), expected_digest="sha256:" + "0" * 64,
            ),
        ):
            pytest.fail("摘要不符的正文不能交接")
        assert len(list(Path("/proc/self/fd").iterdir())) == before
        assert os.pread(descriptor, 24, 0) == b"validated canonical text"
    finally:
        os.close(descriptor)


@_requires_posix_fd_transport
def test_broker_opened_docling_transport_sends_only_frozen_wire_arguments(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """固定 profile 值可由 worker 派生，不得作为 parent→parser wire 扩展字段。"""

    credential = b"c" * 32
    task_ref = _uuid7(30)
    input_payload = b"source-pdf"
    output_payload = b'{"blocks":[]}'
    output_digest = "sha256:" + sha256(output_payload).hexdigest()
    server_errors: list[BaseException] = []
    with tempfile.TemporaryDirectory(prefix="kbp-", dir="/tmp") as temporary_root:
        socket_root = Path(temporary_root)
        socket_directory = socket_root / task_ref / "socket"
        socket_directory.mkdir(parents=True)
        socket_path = socket_directory / "parser.sock"
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        listener.bind(os.fspath(socket_path))
        os.chmod(socket_path, 0o660)
        listener.listen(1)
        source_path = socket_root / "source.pdf"
        source_path.write_bytes(input_payload)
        source_descriptor = os.open(source_path, os.O_RDONLY | os.O_CLOEXEC)
        reader = _StableFileReader(source_descriptor)
        monkeypatch.setattr(broker_module, "_PARSER_SOCKET_ROOT", socket_root)
        monkeypatch.setattr(broker_module, "DOCUMENT_PARSER_UID_V1", os.geteuid())
        monkeypatch.setattr(broker_module, "DOCUMENT_PARSER_GID_V1", os.getegid())
        monkeypatch.setattr(broker_module, "IMPORT_BUILD_WORKER_GID_V1", os.getegid())

        def serve_parser() -> None:
            connection: socket.socket | None = None
            received: tuple[int, ...] = ()
            output_descriptor: int | None = None
            try:
                connection, _address = listener.accept()
                request_bytes, received = receive_seqpacket_v1(
                    connection,
                    maximum_payload_bytes=65_536,
                    maximum_descriptors=1,
                )
                request = decode_canonical_json_object_v1(request_bytes, field_name="test parser request")
                assert set(request) == {
                    "action_code",
                    "arguments",
                    "credential_proof",
                    "deadline_boottime_ns",
                    "schema_version",
                    "sequence",
                    "started_boottime_ns",
                    "task_ref",
                }
                arguments = request["arguments"]
                assert isinstance(arguments, dict)
                assert (
                    set(arguments)
                    == broker_module._PARSER_REQUEST_ARGUMENT_FIELDS[DocumentParserActionV1.DOCLING_PARSE]
                )
                assert "ooxml_maximum_relationships" not in arguments
                proof_input = dict(request)
                proof = proof_input.pop("credential_proof")
                assert isinstance(proof, str)
                assert hmac.compare_digest(
                    proof,
                    broker_module._hmac_digest(
                        credential,
                        broker_module._REQUEST_HMAC_DOMAIN + canonical_json_bytes_v1(proof_input),
                    ),
                )
                assert len(received) == 1
                assert os.pread(received[0], len(input_payload), 0) == input_payload
                completed_ns = time_boottime_ns()
                response_body: dict[str, object] = {
                    "action_code": "docling_parse",
                    "completed_boottime_ns": str(completed_ns),
                    "failure_code": None,
                    "outcome": "succeeded",
                    "request_digest": "sha256:" + sha256(request_bytes).hexdigest(),
                    "result": {
                        "output_digest": output_digest,
                        "output_size_bytes": len(output_payload),
                    },
                    "schema_version": 1,
                    "sequence": 1,
                    "task_ref": task_ref,
                }
                response_body["response_proof"] = broker_module._hmac_digest(
                    credential,
                    broker_module._RESPONSE_HMAC_DOMAIN + canonical_json_bytes_v1(response_body),
                )
                output_descriptor = _sealed_read_only_memfd(output_payload)
                send_seqpacket_v1(
                    connection,
                    canonical_json_bytes_v1(response_body),
                    descriptors=(output_descriptor,),
                    maximum_payload_bytes=65_536,
                )
            except BaseException as error:
                server_errors.append(error)
            finally:
                close_descriptors_v1(received)
                if output_descriptor is not None:
                    os.close(output_descriptor)
                if connection is not None:
                    connection.close()
                listener.close()

        server = threading.Thread(target=serve_parser)
        server.start()
        binding = broker_module._OpenedParserBindingV1(
            task_ref=task_ref,
            action=DocumentParserActionV1.DOCLING_PARSE,
            launch_deadline_boottime_ns=time_boottime_ns() + 5_000_000_000,
            credential=credential,
        )
        transport = broker_module._BrokerOpenedDoclingTaskTransportV1(
            binding,
            boottime_ns=time_boottime_ns,
        )
        arguments: dict[str, object] = {
            "archive_maximum_expanded_bytes": 1_073_741_824,
            "archive_maximum_expansion_ratio": 100,
            "archive_maximum_members": 10_000,
            "canonical_output_maximum_bytes": 524_288_000,
            "container_inventory_digest": None,
            "file_timeout_seconds": 600,
            "input_digest": "sha256:" + sha256(input_payload).hexdigest(),
            "input_size_bytes": len(input_payload),
            "media_type": "text_pdf",
            "ocr_enabled": False,
            "parser_identity_digest": "sha256:" + "6" * 64,
            "parser_policy_digest": "sha256:" + "7" * 64,
            "pdf_maximum_pages": 2_000,
            "plugins_enabled": False,
            "probe_inventory_digest": "sha256:" + "8" * 64,
            "runtime_download_enabled": False,
            "source_object_ref": _uuid7(31),
            "xlsx_maximum_nonempty_cells": 1_000_000,
            "xlsx_maximum_sheets": 200,
        }
        try:
            exchange = transport.exchange(reader=reader, arguments=arguments, expect_output=True)
            assert exchange.output is not None
            assert b"".join(exchange.output.iter_chunks()) == output_payload
            exchange.output.close()
        finally:
            os.close(source_descriptor)
            server.join(timeout=5)
        assert not server.is_alive()
        assert server_errors == []


@pytest.mark.parametrize(
    ("mutation", "descriptors"),
    [
        ({"unexpected": True}, ()),
        ({"sequence": "2"}, ()),
        ({"sequence": True}, ()),
        ({}, (91,)),
    ],
)
def test_broker_response_rejects_field_identity_or_fd_drift(
    mutation: dict[str, object],
    descriptors: tuple[int, ...],
) -> None:
    """响应闭集、请求身份和动作 FD 数任一漂移都必须失败关闭。"""

    response: dict[str, object] = {
        "action": "SCAN_MALWARE",
        "binding_verification_record_digest": "sha256:" + "2" * 64,
        "failure_code": None,
        "input_digest": "sha256:" + "1" * 64,
        "input_size_bytes": 1,
        "malware_signature_operation_identity_digest": "sha256:" + "3" * 64,
        "operation_ref": _OPERATION_REF,
        "outcome": "succeeded",
        "scan_outcome_code": "clean",
        "scan_ref": _SCAN_REF,
        "scan_stage": "raw",
        "scanner_identity_digest": "sha256:" + "4" * 64,
        "schema_version": 1,
        "sequence": "1",
        "signature_build_at": "2026-09-02T07:00:00.000000Z",
        "signature_file_inventory_digest": "sha256:" + "5" * 64,
        "single_postgresql_observed_at": "2026-09-02T08:00:00.000000Z",
        "verification_record_expires_at": "2026-09-02T08:15:00.000000Z",
    }
    response.update(mutation)
    with pytest.raises(broker_module.ContentTaskBrokerProtocolFailure):
        broker_module._parse_broker_response_v1(
            canonical_json_bytes_v1(response),
            descriptors=descriptors,
            action="SCAN_MALWARE",
            operation_ref=_OPERATION_REF,
            sequence=1,
        )


@pytest.mark.parametrize(
    "age_seconds,ttl_seconds,accepted",
    [(0, 900, True), (315360000, 900, True), (-1, 900, False), (315360000, 901, False)],
)
def test_pinned_signature_age_does_not_extend_current_scan_proof(
    age_seconds: int, ttl_seconds: int, accepted: bool,
) -> None:
    """旧固定库可扫描，未来库日期及延长当前扫描证明仍拒绝。

    参数:
        age_seconds（int）表示扫描观察与特征库原构建时间的差值。
        ttl_seconds（int）表示扫描证明实际声明的寿命。
        accepted（bool）表示该时间组合是否满足版本和当前扫描证明合同。
    """
    input_digest = "sha256:" + "1" * 64
    response = {
        "operation_ref": _OPERATION_REF, "scan_ref": _SCAN_REF, "scan_stage": "raw",
        "input_digest": input_digest, "input_size_bytes": 1,
        "malware_signature_operation_identity_digest": "sha256:" + "2" * 64,
        "scanner_identity_digest": "sha256:" + "3" * 64,
        "signature_file_inventory_digest": "sha256:" + "4" * 64,
        "binding_verification_record_digest": "sha256:" + "5" * 64,
        "signature_build_at": (_OBSERVED_AT - timedelta(seconds=age_seconds)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        "single_postgresql_observed_at": _OBSERVED_AT.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        "verification_record_expires_at": (_OBSERVED_AT + timedelta(seconds=ttl_seconds)).strftime(
            "%Y-%m-%dT%H:%M:%S.%fZ"
        ),
        "scan_outcome_code": "clean",
    }
    if accepted:
        result = broker_module._parse_scan_response_v1(
            response, operation_ref=_OPERATION_REF, scan_ref=_SCAN_REF, stage=MalwareScanStageV1.RAW,
            expected_digest=input_digest, expected_size=1, observed_at=_OBSERVED_AT,
        )
        assert result.single_postgresql_observed_at == _OBSERVED_AT
    else:
        with pytest.raises(
            broker_module.ContentTaskBrokerProtocolFailure, match="content_task_broker_scan_time_invalid"
        ):
            broker_module._parse_scan_response_v1(
                response, operation_ref=_OPERATION_REF, scan_ref=_SCAN_REF, stage=MalwareScanStageV1.RAW,
                expected_digest=input_digest, expected_size=1, observed_at=_OBSERVED_AT,
            )


def test_broker_failure_response_rejects_non_string_failure_code() -> None:
    """失败码即使是可规范编码的复合值，也只能按协议失败而不能泄漏类型异常。"""

    response = {
        "action": "SCAN_MALWARE",
        "failure_code": ["content_task_broker_child_failed"],
        "operation_ref": _OPERATION_REF,
        "outcome": "failed",
        "schema_version": 1,
        "sequence": "1",
    }
    with pytest.raises(broker_module.ContentTaskBrokerProtocolFailure):
        broker_module._parse_broker_response_v1(
            canonical_json_bytes_v1(response),
            descriptors=(),
            action="SCAN_MALWARE",
            operation_ref=_OPERATION_REF,
            sequence=1,
        )


def time_boottime_ns() -> int:
    return time.clock_gettime_ns(time.CLOCK_BOOTTIME)
