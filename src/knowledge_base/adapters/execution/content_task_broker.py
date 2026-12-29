"""父资料处理容器通过固定 Unix socket 调用宿主内容子任务 broker。"""

from __future__ import annotations

import asyncio
import hmac
import os
import socket
import stat
import struct
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING, Final, Protocol

if TYPE_CHECKING or os.name == "posix":
    import fcntl

from agent_contracts.deployment.runtime_layout import (
    CONTAINER_SECRET_ROOT_PATH,
    KNOWLEDGE_CONTENT_TASK_BROKER_ROOT_PATH,
    KNOWLEDGE_DOCUMENT_PARSER_SOCKET_ROOT_PATH,
)
from agent_contracts.foundation.visual_index import VisualReading
from agent_contracts.knowledge.primitives import (
    KnowledgeContractError,
    canonical_json_bytes_v1,
    decode_canonical_json_object_v1,
    new_uuidv7_v1,
    require_uuidv7_v1,
)
from host_filesystem.file_identity import (
    is_host_absolute_path_v1,
    same_file_snapshot_v1,
)
from knowledge_base.adapters.document_processing.document_parser import (
    DocumentParserExecutionFailure,
    DocumentParserProtocolFailure,
    DocumentParserTimeout,
)
from knowledge_base.adapters.execution._posix_scm_rights import (
    PosixScmRightsError,
    close_descriptors_v1,
    descriptor_is_close_on_exec_v1,
    receive_seqpacket_v1,
    send_seqpacket_v1,
)
from knowledge_base.adapters.execution.visual_relay import ForwardPixels, receive_parser_result
from knowledge_base.domain.build.build_broker import IMPORT_BUILD_WORKER_GID_V1
from knowledge_base.domain.foundation.canonical import is_sha256_v1
from knowledge_base.domain.foundation.wire_uint64 import (
    UINT64_MAXIMUM,
    encode_positive_uint64_decimal_v1,
    parse_positive_uint64_decimal_v1,
)
from knowledge_base.domain.governance.management_access_context import ManagementAccessContextV1
from knowledge_base.domain.import_processing.diagnostics import DocumentIssueV1
from knowledge_base.domain.import_processing.document_parser import (
    DOCUMENT_PARSER_FAILURE_CODES_V1,
    DOCUMENT_PARSER_GID_V1,
    DOCUMENT_PARSER_SOCKET_NAME_V1,
    DOCUMENT_PARSER_UID_V1,
    DocumentParserActionV1,
)
from knowledge_base.domain.import_processing.import_operation_identity import (
    ImportOperationIdentityV1 as _ImportOperationIdentityV1,
)
from knowledge_base.domain.import_processing.import_operation_identity import (
    decode_import_operation_identity_v1,
)
from knowledge_base.domain.import_processing.imports import ImportObjectV1
from knowledge_base.ports.document_processing import (
    DoclingTaskBrokerPort,
    DoclingTaskExchangeV1,
    DoclingTaskTransportPort,
    DocumentContentRejected,
    DocumentParserOutputPort,
    MalwareScannerPort,
    MalwareScanResultV1,
    MalwareScanStageV1,
    MalwareScanTaskPort,
    MalwareScanTimeObservationProviderPort,
)
from knowledge_base.ports.imports import StableObjectReaderPort

__all__ = [
    "BrokerCanonicalMalwareScannerFactoryV1",
    "ContentTaskBrokerExecutionFailure",
    "ContentTaskBrokerProtocolFailure",
    "PosixContentTaskBrokerClientV1",
]

_BROKER_SOCKET_PATH: Final[Path] = Path(KNOWLEDGE_CONTENT_TASK_BROKER_ROOT_PATH / "broker.sock")
_PARSER_SOCKET_ROOT: Final[Path] = Path(KNOWLEDGE_DOCUMENT_PARSER_SOCKET_ROOT_PATH)
_OPERATION_IDENTITY_PATH: Final[Path] = Path(CONTAINER_SECRET_ROOT_PATH / "lyraflock-kb-import-operation-identity")
_CONTROL_MAXIMUM_BYTES: Final[int] = 65_536
_TIME_OBSERVATION_MAXIMUM_BYTES: Final[int] = 512
_PARSER_OUTPUT_MAXIMUM_BYTES: Final[int] = 524_288_000
_READ_CHUNK_BYTES: Final[int] = 1_048_576
_READ_CHUNK_MAXIMUM_BYTES: Final[int] = 8_388_608
_RAW_INPUT_MAXIMUM_BYTES: Final[int] = 104_857_600
_CANONICAL_INPUT_MAXIMUM_BYTES: Final[int] = 524_288_000
_SCANNER_BINDING_TTL: Final[timedelta] = timedelta(seconds=900)
_SAFE_INTEGER_MAXIMUM: Final[int] = (1 << 53) - 1
_BROKER_SERVER_UID: Final[int] = 0
_BROKER_SERVER_GID: Final[int] = 0
_REQUEST_HMAC_DOMAIN: Final[bytes] = b"lyraflock-kb-document-parser-request-v1\x00"
_RESPONSE_HMAC_DOMAIN: Final[bytes] = b"lyraflock-kb-document-parser-response-v1\x00"

_BROKER_STABLE_FAILURE_CODES: Final[frozenset[str]] = frozenset(
    {
        "content_task_broker_authority_unavailable",
        "content_task_broker_child_failed",
        "content_task_broker_cleanup_failed",
        "content_task_broker_deadline_exhausted",
        "content_task_broker_descriptor_contract_invalid",
        "content_task_broker_operation_identity_changed",
        "content_task_broker_parser_not_ready",
        "content_task_broker_peer_invalid",
        "content_task_broker_protocol_invalid",
        "content_task_broker_signature_snapshot_invalid",
        "content_task_broker_time_observation_invalid",
    }
)
_BROKER_FAILURE_RESPONSE_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "action",
        "failure_code",
        "operation_ref",
        "outcome",
        "schema_version",
        "sequence",
    }
)
_BROKER_SUCCESS_RESPONSE_FIELDS: Final[Mapping[str, frozenset[str]]] = {
    "RECOGNIZE_PIXELS": frozenset(
        {"action", "reading", "failure_code", "operation_ref", "outcome", "schema_version", "sequence"}
    ),
    "RESOLVE_OPERATION_AUTHORITY": frozenset(
        {
            "action",
            "authority",
            "failure_code",
            "operation_ref",
            "outcome",
            "schema_version",
            "sequence",
        }
    ),
    "DOCUMENT_PARSER_OPEN": frozenset(
        {
            "action",
            "failure_code",
            "launch_deadline_boottime_ns",
            "operation_ref",
            "outcome",
            "parser_socket_relative_path",
            "schema_version",
            "sequence",
            "task_ref",
        }
    ),
    "DOCUMENT_PARSER_FINISH": frozenset(
        {
            "action",
            "child_exit_code",
            "cleanup_completed",
            "failure_code",
            "operation_ref",
            "outcome",
            "schema_version",
            "sequence",
            "task_ref",
        }
    ),
    "SCAN_MALWARE": frozenset(
        {
            "action",
            "binding_verification_record_digest",
            "failure_code",
            "input_digest",
            "input_size_bytes",
            "malware_signature_operation_identity_digest",
            "operation_ref",
            "outcome",
            "scan_outcome_code",
            "scan_ref",
            "scan_stage",
            "scanner_identity_digest",
            "schema_version",
            "sequence",
            "signature_build_at",
            "signature_file_inventory_digest",
            "single_postgresql_observed_at",
            "verification_record_expires_at",
        }
    ),
}
_BROKER_SUCCESS_RESPONSE_FD_COUNTS: Final[Mapping[str, int]] = {
    "RECOGNIZE_PIXELS": 0,
    "RESOLVE_OPERATION_AUTHORITY": 0,
    "DOCUMENT_PARSER_OPEN": 1,
    "DOCUMENT_PARSER_FINISH": 0,
    "SCAN_MALWARE": 0,
}
_PARSER_REQUEST_ARGUMENT_FIELDS: Final[Mapping[DocumentParserActionV1, frozenset[str]]] = {
    DocumentParserActionV1.PDF_STRUCTURE_VERIFY: frozenset(
        {
            "attempt_recovery",
            "input_digest",
            "input_size_bytes",
            "pdf_maximum_pages",
            "pdf_structure_runtime_identity_digest",
        }
    ),
    DocumentParserActionV1.DOCLING_PARSE: frozenset(
        {
            "archive_maximum_expanded_bytes",
            "archive_maximum_expansion_ratio",
            "archive_maximum_members",
            "canonical_output_maximum_bytes",
            "container_inventory_digest",
            "file_timeout_seconds",
            "input_digest",
            "input_size_bytes",
            "media_type",
            "ocr_enabled",
            "parser_identity_digest",
            "parser_policy_digest",
            "pdf_maximum_pages",
            "plugins_enabled",
            "probe_inventory_digest",
            "runtime_download_enabled",
            "source_object_ref",
            "xlsx_maximum_nonempty_cells",
            "xlsx_maximum_sheets",
        }
    ),
}
_PARSER_RESPONSE_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "action_code",
        "completed_boottime_ns",
        "failure_code",
        "outcome",
        "request_digest",
        "response_proof",
        "result",
        "schema_version",
        "sequence",
        "task_ref",
    }
)


class ContentTaskBrokerProtocolFailure(RuntimeError):
    """宿主 broker 的 socket、FD 或结构响应不能证明属于当前操作。"""

    def __init__(self, failure_code: str) -> None:
        """保存不暴露 socket 或 FD 细节的稳定协议失败码。

        参数:
            failure_code（str）表示认证、描述符或响应结构的固定失败分类。
        """

        super().__init__(failure_code)
        self.failure_code = failure_code


class ContentTaskBrokerExecutionFailure(RuntimeError):
    """宿主 broker 返回了登记的受控任务失败。"""

    def __init__(self, failure_code: str) -> None:
        """保存宿主已经确认的受控子任务执行失败码。

        参数:
            failure_code（str）表示解析、扫描、截止或清理的固定执行失败分类。
        """

        super().__init__(failure_code)
        self.failure_code = failure_code


class _BrokerConnectionFactoryV1(Protocol):
    def __call__(self) -> socket.socket: ...


class _ImportOperationIdentityReaderV1(Protocol):
    """从 launcher 交付的固定只读来源读取一次父操作身份。"""

    def read(self) -> _ImportOperationIdentityV1:
        """返回已核对规范字节、文件身份和截止关系的不可变对象。"""

        ...


class _PosixImportOperationIdentityReaderV1(_ImportOperationIdentityReaderV1):
    """只读取固定 Secret 文件，不接受环境或调用方路径。"""

    def read(self) -> _ImportOperationIdentityV1:
        if os.name != "posix" or not hasattr(os, "O_NOFOLLOW"):
            raise ContentTaskBrokerProtocolFailure("content_task_broker_operation_identity_unavailable")
        flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW
        try:
            descriptor = os.open(_OPERATION_IDENTITY_PATH, flags)
        except OSError:
            raise ContentTaskBrokerProtocolFailure("content_task_broker_operation_identity_unavailable") from None
        try:
            before = os.fstat(descriptor)
            path_before = os.lstat(_OPERATION_IDENTITY_PATH)
            if (
                not stat.S_ISREG(before.st_mode)
                or before.st_nlink != 1
                or (before.st_uid, before.st_gid) != (_BROKER_SERVER_UID, IMPORT_BUILD_WORKER_GID_V1)
                or stat.S_IMODE(before.st_mode) != 0o440
                or not 0 < before.st_size <= 4096
                or not descriptor_is_close_on_exec_v1(descriptor)
                or not _descriptor_is_read_only_v1(descriptor)
                or not same_file_snapshot_v1(before, path_before)
            ):
                raise ContentTaskBrokerProtocolFailure("content_task_broker_operation_identity_invalid")
            raw = _pread_exact(
                descriptor,
                before.st_size,
                0,
                failure_code="content_task_broker_operation_identity_invalid",
            )
            if os.pread(descriptor, 1, before.st_size):
                raise ContentTaskBrokerProtocolFailure("content_task_broker_operation_identity_invalid")
            try:
                identity = decode_import_operation_identity_v1(raw)
            except KnowledgeContractError as error:
                raise ContentTaskBrokerProtocolFailure("content_task_broker_operation_identity_invalid") from error
            after = os.fstat(descriptor)
            path_after = os.lstat(_OPERATION_IDENTITY_PATH)
            if not same_file_snapshot_v1(before, after) or not same_file_snapshot_v1(before, path_after):
                raise ContentTaskBrokerProtocolFailure("content_task_broker_operation_identity_changed")
            return identity
        except ContentTaskBrokerProtocolFailure:
            raise
        except OSError:
            raise ContentTaskBrokerProtocolFailure("content_task_broker_operation_identity_unavailable") from None
        finally:
            os.close(descriptor)


@dataclass(frozen=True, slots=True)
class _OpenedParserBindingV1:
    task_ref: str
    action: DocumentParserActionV1
    launch_deadline_boottime_ns: int
    credential: bytes = field(repr=False)


@dataclass(slots=True)
class _BootDeadlineV1:
    deadline_ns: int
    boottime_ns: Callable[[], int]

    def remaining_seconds(self) -> float:
        now_ns = self.boottime_ns()
        if type(now_ns) is not int or not 0 < now_ns <= UINT64_MAXIMUM:
            raise TimeoutError("operation boot clock unavailable")
        remaining_ns = self.deadline_ns - now_ns
        if remaining_ns <= 0:
            raise TimeoutError("operation deadline exhausted")
        return remaining_ns / 1_000_000_000

    def configure(self, connection: socket.socket) -> None:
        connection.settimeout(self.remaining_seconds())


class _StableSealedParserOutputV1(DocumentParserOutputPort):
    """持有已重算摘要的解析输出或规范正文，只读句柄同时具备四项 seal。"""

    def __init__(
        self,
        *,
        descriptor: int,
        digest: str,
        size_bytes: int,
        snapshot: os.stat_result,
    ) -> None:
        self._descriptor = descriptor
        self._digest = digest
        self._size_bytes = size_bytes
        self._snapshot = snapshot
        self._closed = False

    @property
    def digest(self) -> str:
        return self._digest

    @property
    def descriptor(self) -> int:
        self.verify_unchanged()
        return self._descriptor

    @property
    def size_bytes(self) -> int:
        return self._size_bytes

    def iter_chunks(self, *, chunk_size: int = _READ_CHUNK_BYTES) -> Iterator[bytes]:
        if type(chunk_size) is not int or not 0 < chunk_size <= _READ_CHUNK_MAXIMUM_BYTES:
            raise KnowledgeContractError("解析候选读取块大小无效")
        self.verify_unchanged()
        digest = sha256()
        offset = 0
        while offset < self._size_bytes:
            chunk = _pread_exact_parser(
                self._descriptor,
                min(chunk_size, self._size_bytes - offset),
                offset,
                failure_code="document_parser_output_short_read",
            )
            digest.update(chunk)
            offset += len(chunk)
            yield chunk
        if os.pread(self._descriptor, 1, self._size_bytes):
            raise DocumentParserProtocolFailure("document_parser_output_grew_during_read")
        self.verify_unchanged()
        if not hmac.compare_digest("sha256:" + digest.hexdigest(), self._digest):
            raise DocumentParserProtocolFailure("document_parser_output_digest_mismatch")

    def verify_unchanged(self) -> None:
        if self._closed:
            raise DocumentParserProtocolFailure("document_parser_output_closed")
        try:
            current = os.fstat(self._descriptor)
        except OSError:
            raise DocumentParserProtocolFailure("document_parser_output_descriptor_invalid") from None
        if not same_file_snapshot_v1(self._snapshot, current) or not _descriptor_is_sealed_memfd_v1(
            self._descriptor,
            current,
        ):
            raise DocumentParserProtocolFailure("document_parser_output_identity_changed")

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            close_descriptors_v1((self._descriptor,))


class _BrokerOpenedDoclingTaskTransportV1(DoclingTaskTransportPort):
    """使用 broker 返回的任务身份直连一次性 Docling `SOCK_SEQPACKET`。"""

    def __init__(
        self,
        binding: _OpenedParserBindingV1,
        *,
        boottime_ns: Callable[[], int],
        forward: ForwardPixels | None = None,
    ) -> None:
        self._binding = binding
        self._boottime_ns = boottime_ns
        self._forward = forward
        self._used = False

    @property
    def action_code(self) -> DocumentParserActionV1:
        return self._binding.action

    def exchange(
        self,
        *,
        reader: StableObjectReaderPort,
        arguments: Mapping[str, object],
        expect_output: bool,
    ) -> DoclingTaskExchangeV1:
        if self._used:
            raise DocumentParserProtocolFailure("document_parser_invocation_reused")
        self._used = True
        expected_arguments = _PARSER_REQUEST_ARGUMENT_FIELDS[self.action_code]
        if set(arguments) != expected_arguments:
            raise DocumentParserProtocolFailure("document_parser_argument_fields_invalid")
        _reject_forbidden_request_names(arguments)
        if (self.action_code is DocumentParserActionV1.DOCLING_PARSE) is not expect_output:
            raise DocumentParserProtocolFailure("document_parser_output_contract_invalid")
        _require_parser_input_descriptor(reader)
        reader.verify_unchanged()
        started_ns = _require_parser_positive_uint64(self._boottime_ns(), field_name="started_boottime_ns")
        deadline_ns = self._binding.launch_deadline_boottime_ns
        maximum_action_ns = 600 * 1_000_000_000
        if not started_ns <= deadline_ns <= min(UINT64_MAXIMUM, started_ns + maximum_action_ns):
            raise DocumentParserTimeout("document_parser_timeout")
        deadline = _BootDeadlineV1(deadline_ns=deadline_ns, boottime_ns=self._boottime_ns)
        body: dict[str, object] = {
            "action_code": self.action_code.value,
            "arguments": dict(arguments),
            "deadline_boottime_ns": encode_positive_uint64_decimal_v1(deadline_ns),
            "schema_version": 1,
            "sequence": 1,
            "started_boottime_ns": encode_positive_uint64_decimal_v1(started_ns),
            "task_ref": self._binding.task_ref,
        }
        proof = _hmac_digest(self._binding.credential, _REQUEST_HMAC_DOMAIN + canonical_json_bytes_v1(body))
        request_bytes = canonical_json_bytes_v1({**body, "credential_proof": proof})
        request_digest = _sha256_digest(request_bytes)
        socket_path = _PARSER_SOCKET_ROOT / self._binding.task_ref / "socket" / DOCUMENT_PARSER_SOCKET_NAME_V1
        connection: socket.socket | None = None
        descriptors: tuple[int, ...] = ()
        output: _StableSealedParserOutputV1 | None = None
        body_error: BaseException | None = None
        try:
            try:
                before = _read_socket_identity(
                    socket_path,
                    owner_uid=DOCUMENT_PARSER_UID_V1,
                    owner_gid=IMPORT_BUILD_WORKER_GID_V1,
                    failure_prefix="document_parser",
                    failure_type=DocumentParserProtocolFailure,
                )
                connection = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
                deadline.configure(connection)
                connection.connect(os.fspath(socket_path))
                _require_peer(
                    connection,
                    uid=DOCUMENT_PARSER_UID_V1,
                    gid=DOCUMENT_PARSER_GID_V1,
                    failure_code="document_parser_peer_not_permitted",
                    failure_type=DocumentParserProtocolFailure,
                )
                if not same_file_snapshot_v1(os.lstat(socket_path), before):
                    raise DocumentParserProtocolFailure("document_parser_socket_identity_changed")
                deadline.configure(connection)
                send_seqpacket_v1(
                    connection,
                    request_bytes,
                    descriptors=(reader.descriptor,),
                    maximum_payload_bytes=_CONTROL_MAXIMUM_BYTES,
                )
                deadline.configure(connection)
                response_bytes, descriptors = receive_parser_result(
                    connection, key=self._binding.credential, task=self._binding.task_ref,
                    source=arguments["input_digest"], forward=self._forward if expect_output else None,
                    configure=deadline.configure,
                )
                result = _verify_parser_response(
                    response_bytes,
                    descriptors=descriptors,
                    binding=self._binding,
                    request_digest=request_digest,
                    started_ns=started_ns,
                    deadline_ns=deadline_ns,
                )
                if descriptors:
                    output = _verify_parser_output_descriptor(
                        descriptors[0],
                        metadata=result,
                        deadline=deadline,
                    )
                    # 验真成功即把唯一 FD owner 从原始接收列表转给 output；
                    # 后续异常只能经 output.close 回收，禁止整数 FD 二次关闭。
                    descriptors = ()
                reader.verify_unchanged()
                return DoclingTaskExchangeV1(result=result, output=output)
            except TimeoutError:
                raise DocumentParserTimeout("document_parser_timeout") from None
            except PosixScmRightsError as error:
                raise DocumentParserProtocolFailure("document_parser_protocol_invalid") from error
            except OSError:
                raise DocumentParserProtocolFailure("document_parser_transport_unavailable") from None
        except BaseException as error:
            body_error = error
            raise
        finally:
            close_descriptors_v1(descriptors)
            connection_close_error: OSError | None = None
            if connection is not None:
                try:
                    connection.close()
                except OSError as close_error:
                    connection_close_error = close_error
            if output is not None and (body_error is not None or connection_close_error is not None):
                output.close()
            if connection_close_error is not None:
                if body_error is None:
                    raise DocumentParserProtocolFailure(
                        "document_parser_transport_unavailable"
                    ) from connection_close_error
                body_error.add_note("document parser connection cleanup failed: OSError")


class _BrokerMalwareScannerV1(MalwareScannerPort):
    """把一个来源对象和一个扫描阶段固定到单次宿主 broker 请求。"""

    def __init__(
        self,
        *,
        client: PosixContentTaskBrokerClientV1,
        item: ImportObjectV1,
        stage: MalwareScanStageV1,
    ) -> None:
        self._client = client
        self._item = item
        self._stage = stage
        self._used = False

    def scan(
        self,
        *,
        reader: StableObjectReaderPort,
        expected_digest: str,
        stage: MalwareScanStageV1,
    ) -> MalwareScanResultV1:
        if self._used:
            raise ContentTaskBrokerProtocolFailure("content_task_broker_scan_reused")
        self._used = True
        digest_invalid = not is_sha256_v1(expected_digest) or (
            stage is MalwareScanStageV1.RAW and not hmac.compare_digest(expected_digest, self._item.sha256)
        )
        if stage is not self._stage or digest_invalid:
            raise ContentTaskBrokerProtocolFailure("content_task_broker_scan_binding_invalid")
        if stage is MalwareScanStageV1.CANONICAL:
            # 解析校验保留普通工作文件；跨进程扫描交接另行形成不可变快照。
            with _canonical_scan_reader_v1(reader, expected_digest=expected_digest) as snapshot:
                return self._client._scan_malware_v1(
                    item=self._item, stage=stage, reader=snapshot, expected_digest=expected_digest,
                )
        return self._client._scan_malware_v1(
            item=self._item,
            stage=stage,
            reader=reader,
            expected_digest=expected_digest,
        )


@contextmanager
def _canonical_scan_reader_v1(
    reader: StableObjectReaderPort, *, expected_digest: str,
) -> Iterator[StableObjectReaderPort]:
    """流式固定已验证正文，关闭可写句柄后交接四项 seal；任何失败均收回本次 FD。"""
    if not is_sha256_v1(expected_digest) or not 0 <= reader.size_bytes <= _CANONICAL_INPUT_MAXIMUM_BYTES:
        raise ContentTaskBrokerProtocolFailure("content_task_broker_scan_input_invalid")
    reader.verify_unchanged()
    if _descriptor_is_sealed_memfd_v1(reader.descriptor, os.fstat(reader.descriptor)):
        yield reader
        reader.verify_unchanged()
        return
    _require_parser_input_descriptor(reader)
    writable = readonly = -1
    snapshot: _StableSealedParserOutputV1 | None = None
    try:
        writable = os.memfd_create("lyraflock-kb-canonical-scan", os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING)
        digest = sha256()
        count = 0
        for chunk in reader.iter_chunks(chunk_size=_READ_CHUNK_BYTES):
            count += len(chunk)
            if count > reader.size_bytes or count > _CANONICAL_INPUT_MAXIMUM_BYTES:
                raise ContentTaskBrokerProtocolFailure("content_task_broker_scan_input_invalid")
            digest.update(chunk)
            pending = memoryview(chunk)
            while pending:
                written = os.write(writable, pending)
                if written <= 0:
                    raise ContentTaskBrokerProtocolFailure("content_task_broker_scan_input_invalid")
                pending = pending[written:]
        reader.verify_unchanged()
        if count != reader.size_bytes or not hmac.compare_digest("sha256:" + digest.hexdigest(), expected_digest):
            raise ContentTaskBrokerProtocolFailure("content_task_broker_scan_input_invalid")
        fcntl.fcntl(writable, fcntl.F_ADD_SEALS, _required_memfd_seals_v1())
        readonly = os.open(f"/proc/self/fd/{writable}", os.O_RDONLY | os.O_CLOEXEC)
        os.close(writable)
        writable = -1
        snapshot = _StableSealedParserOutputV1(
            descriptor=readonly, digest=expected_digest, size_bytes=count, snapshot=os.fstat(readonly),
        )
        readonly = -1
        snapshot.verify_unchanged()
        yield snapshot
    finally:
        if snapshot is not None:
            snapshot.close()
        close_descriptors_v1(tuple(descriptor for descriptor in (writable, readonly) if descriptor >= 0))


class BrokerCanonicalMalwareScannerFactoryV1:
    """把同一操作 broker 的阶段化扫描端口收窄为 canonical 扫描工厂。"""

    def __init__(self, *, malware_tasks: MalwareScanTaskPort) -> None:
        """绑定同一操作的阶段化扫描端口并拒绝缺失工厂能力。

        参数:
            malware_tasks（MalwareScanTaskPort）表示能够为明确阶段创建一次性扫描器的操作端口。
        """

        if not callable(getattr(malware_tasks, "open_scanner", None)):
            raise TypeError("malware scan task port invalid")
        self._malware_tasks = malware_tasks

    @contextmanager
    def open_scanner(self, *, item: ImportObjectV1) -> Iterator[MalwareScannerPort]:
        """固定选择 canonical 阶段，不让上层提交动作、路径或宿主参数。

        参数:
            item（ImportObjectV1）表示已经形成规范内容、等待二次扫描的资料对象。

        产出:
            MalwareScannerPort: 逐次产出一个与资料及 canonical 阶段绑定的扫描器。
        """

        with self._malware_tasks.open_scanner(
            item=item,
            stage=MalwareScanStageV1.CANONICAL,
        ) as scanner:
            yield scanner


class PosixContentTaskBrokerClientV1(DoclingTaskBrokerPort, MalwareScanTaskPort):
    """一次资料处理操作专属的宿主 broker 客户端；请求面不暴露宿主执行参数。"""

    def __init__(
        self,
        *,
        time_observations: MalwareScanTimeObservationProviderPort,
        operation_identity_reader: _ImportOperationIdentityReaderV1 | None = None,
        connection_factory: _BrokerConnectionFactoryV1 | None = None,
        identity_factory: Callable[[], str] | None = None,
        boottime_ns: Callable[[], int] = lambda: time.clock_gettime_ns(time.CLOCK_BOOTTIME),
    ) -> None:
        """读取父操作身份并配置唯一 Unix broker 会话。

        参数:
            time_observations（MalwareScanTimeObservationProviderPort）表示从数据库取得扫描时刻的端口。
            operation_identity_reader（_ImportOperationIdentityReaderV1 | None）表示测试可替换的父身份读取器。
            connection_factory（_BrokerConnectionFactoryV1 | None）表示测试可替换的 seqpacket 连接工厂。
            identity_factory（Callable[[], str] | None）表示测试可替换的 UUIDv7 任务标识工厂。
            boottime_ns（Callable[[], int]）表示读取 Linux 启动时钟纳秒值的函数。
        """

        if not callable(getattr(time_observations, "open_observation", None)):
            raise TypeError("malware scan time observation provider invalid")
        selected_identity_reader = operation_identity_reader or _PosixImportOperationIdentityReaderV1()
        if not callable(getattr(selected_identity_reader, "read", None)):
            raise TypeError("import operation identity reader invalid")
        if connection_factory is not None and not callable(connection_factory):
            raise TypeError("content task broker connection factory invalid")
        operation_identity = selected_identity_reader.read()
        if not isinstance(operation_identity, _ImportOperationIdentityV1):
            raise ContentTaskBrokerProtocolFailure("content_task_broker_operation_identity_invalid")
        now_ns = _require_positive_uint64(boottime_ns(), field_name="current_boottime_ns")
        if not operation_identity.parent_started_boottime_ns <= now_ns < operation_identity.parent_deadline_boottime_ns:
            raise ContentTaskBrokerExecutionFailure("content_task_broker_deadline_exhausted")
        self._operation_ref = operation_identity.operation_ref
        self._parent_deadline_boottime_ns = operation_identity.parent_deadline_boottime_ns
        self._operation_identity = operation_identity
        self._time_observations = time_observations
        self._connection_factory = connection_factory
        self._identity_factory = identity_factory or _new_uuidv7
        self._boottime_ns = boottime_ns
        self._connection: socket.socket | None = None
        self._sequence = 0
        self._seen_task_refs: set[str] = set()
        self._seen_scan_refs: set[str] = set()
        self._seen_binding_record_digests: set[str] = set()
        self._active_task_ref: str | None = None
        self._closed = False

    @property
    def operation_identity(self) -> _ImportOperationIdentityV1:
        """返回只读 launcher 身份，供父 runner 与 sealed task input 三字段逐项比较。

        返回:
            _ImportOperationIdentityV1: 已从固定 Secret 稳定读取并核对截止关系的父操作身份。
        """

        return self._operation_identity

    @contextmanager
    def open_transport(self, *, action: DocumentParserActionV1) -> Iterator[DoclingTaskTransportPort]:
        """让 broker 创建固定解析任务，返回直连传输，并在退出时要求精确清理。

        参数:
            action（DocumentParserActionV1）表示冻结集合内的解析或 PDF 结构检查动作。

        产出:
            DoclingTaskTransportPort: 逐次产出当前子任务唯一的认证直连传输。
        """

        if not isinstance(action, DocumentParserActionV1):
            raise KnowledgeContractError("Docling broker action invalid")
        if self._active_task_ref is not None:
            raise ContentTaskBrokerProtocolFailure("content_task_broker_child_already_active")
        response, descriptors = self._exchange_v1(
            action="DOCUMENT_PARSER_OPEN",
            action_fields={"parser_action": action.value},
            descriptors=(),
        )
        try:
            binding = self._parse_open_response_v1(response, descriptors=descriptors, action=action)
        except BaseException:
            self.close()
            raise
        finally:
            close_descriptors_v1(descriptors)
        self._active_task_ref = binding.task_ref
        transport = _BrokerOpenedDoclingTaskTransportV1(
            binding, boottime_ns=self._boottime_ns, forward=self._recognize_pixels
        )
        body_error: BaseException | None = None
        try:
            yield transport
        except BaseException as error:
            body_error = error
            raise
        finally:
            try:
                self._finish_parser_v1(binding.task_ref)
            except BaseException as cleanup_error:
                self.close()
                if body_error is None:
                    raise
                body_error.add_note(f"document parser cleanup failed: {type(cleanup_error).__name__}")
            finally:
                self._active_task_ref = None

    @contextmanager
    def open_scanner(
        self,
        *,
        item: ImportObjectV1,
        stage: MalwareScanStageV1,
    ) -> Iterator[MalwareScannerPort]:
        """返回只服务当前资料和阶段的一次性扫描器；不提前启动宿主任务。

        参数:
            item（ImportObjectV1）表示摘要及大小已冻结的待扫描资料对象。
            stage（MalwareScanStageV1）表示 raw 或 canonical 的唯一扫描阶段。

        产出:
            MalwareScannerPort: 逐次产出一次使用后即失效的资料扫描器。
        """

        if not isinstance(item, ImportObjectV1) or not isinstance(stage, MalwareScanStageV1):
            raise KnowledgeContractError("malware scan item or stage invalid")
        if self._active_task_ref is not None:
            raise ContentTaskBrokerProtocolFailure("content_task_broker_child_already_active")
        yield _BrokerMalwareScannerV1(client=self, item=item, stage=stage)

    def close(self) -> None:
        """关闭操作专属连接；不重连、不回退 TCP，也不尝试接管宿主清理。"""

        self._closed = True
        connection = self._connection
        self._connection = None
        if connection is not None:
            with suppress(OSError):
                connection.close()

    def _recognize_pixels(self, frame: Mapping[str, object], descriptor: int) -> VisualReading:
        response, _ = self._exchange_v1(action="RECOGNIZE_PIXELS", action_fields=frame, descriptors=(descriptor,))
        return VisualReading.from_object(response["reading"])

    def _scan_malware_v1(
        self,
        *,
        item: ImportObjectV1,
        stage: MalwareScanStageV1,
        reader: StableObjectReaderPort,
        expected_digest: str,
    ) -> MalwareScanResultV1:
        if self._active_task_ref is not None:
            raise ContentTaskBrokerProtocolFailure("content_task_broker_child_already_active")
        if reader.size_bytes != item.size_bytes and stage is MalwareScanStageV1.RAW:
            raise ContentTaskBrokerProtocolFailure("content_task_broker_scan_input_invalid")
        if not is_sha256_v1(expected_digest):
            raise ContentTaskBrokerProtocolFailure("content_task_broker_scan_input_invalid")
        _require_scan_input_descriptor(reader, stage=stage)
        reader.verify_unchanged()
        scan_ref = _require_uuidv7(self._identity_factory(), field_name="scan_ref")
        if scan_ref == self._operation_ref or scan_ref in self._seen_scan_refs:
            raise ContentTaskBrokerProtocolFailure("content_task_broker_scan_ref_reused")
        self._seen_scan_refs.add(scan_ref)
        sequence = self._peek_next_sequence_v1()
        with self._time_observations.open_observation(
            operation_ref=self._operation_ref,
            scan_ref=scan_ref,
            sequence=sequence,
        ) as observation:
            observed_at = _verify_time_observation_descriptor_v1(
                observation.descriptor,
                operation_ref=self._operation_ref,
                scan_ref=scan_ref,
                sequence=sequence,
            )
            observation.verify_unchanged()
            if observation.descriptor == reader.descriptor:
                raise ContentTaskBrokerProtocolFailure("content_task_broker_descriptor_contract_invalid")
            response, response_descriptors = self._exchange_v1(
                action="SCAN_MALWARE",
                action_fields={"scan_ref": scan_ref, "scan_stage": stage.value},
                descriptors=(reader.descriptor, observation.descriptor),
            )
            try:
                if response_descriptors:
                    raise ContentTaskBrokerProtocolFailure("content_task_broker_descriptor_count_invalid")
                self._adopt_binding_record_digest_v1(response)
                result = _parse_scan_response_v1(
                    response,
                    operation_ref=self._operation_ref,
                    scan_ref=scan_ref,
                    stage=stage,
                    expected_digest=expected_digest,
                    expected_size=reader.size_bytes,
                    observed_at=observed_at,
                )
            except BaseException:
                self.close()
                raise
            finally:
                close_descriptors_v1(response_descriptors)
            observation.verify_unchanged()
        reader.verify_unchanged()
        return result

    def _adopt_binding_record_digest_v1(self, response: Mapping[str, object]) -> None:
        """每次扫描接纳一个新记录摘要，并跨当前操作拒绝任何重放。"""

        binding_record_digest = _require_digest(
            response.get("binding_verification_record_digest"),
            field_name="binding_verification_record_digest",
        )
        if binding_record_digest in self._seen_binding_record_digests:
            raise ContentTaskBrokerProtocolFailure("content_task_broker_binding_record_reused")
        self._seen_binding_record_digests.add(binding_record_digest)

    def _finish_parser_v1(self, task_ref: str) -> None:
        response, descriptors = self._exchange_v1(
            action="DOCUMENT_PARSER_FINISH",
            action_fields={"task_ref": task_ref},
            descriptors=(),
        )
        try:
            if descriptors or response.get("task_ref") != task_ref:
                raise ContentTaskBrokerProtocolFailure("content_task_broker_finish_identity_invalid")
            if (
                type(response.get("child_exit_code")) is not int
                or response.get("child_exit_code") != 0
                or response.get("cleanup_completed") is not True
            ):
                raise ContentTaskBrokerProtocolFailure("content_task_broker_cleanup_invalid")
        finally:
            close_descriptors_v1(descriptors)

    def _parse_open_response_v1(
        self,
        response: Mapping[str, object],
        *,
        descriptors: tuple[int, ...],
        action: DocumentParserActionV1,
    ) -> _OpenedParserBindingV1:
        if len(descriptors) != 1:
            raise ContentTaskBrokerProtocolFailure("content_task_broker_descriptor_count_invalid")
        task_ref = _require_uuidv7(response.get("task_ref"), field_name="task_ref")
        if task_ref == self._operation_ref or task_ref in self._seen_task_refs:
            raise ContentTaskBrokerProtocolFailure("content_task_broker_task_ref_reused")
        expected_relative_path = f"{task_ref}/socket/{DOCUMENT_PARSER_SOCKET_NAME_V1}"
        if response.get("parser_socket_relative_path") != expected_relative_path:
            raise ContentTaskBrokerProtocolFailure("content_task_broker_parser_socket_invalid")
        launch_deadline = _parse_broker_uint64_wire_v1(
            response.get("launch_deadline_boottime_ns"),
            field_name="launch_deadline_boottime_ns",
        )
        now_ns = _require_positive_uint64(self._boottime_ns(), field_name="current_boottime_ns")
        latest_parser_deadline = min(
            self._parent_deadline_boottime_ns,
            UINT64_MAXIMUM,
            now_ns + 600 * 1_000_000_000,
        )
        if not now_ns <= launch_deadline <= latest_parser_deadline:
            raise ContentTaskBrokerProtocolFailure("content_task_broker_parser_deadline_invalid")
        credential = _read_parser_credential_v1(descriptors[0])
        self._seen_task_refs.add(task_ref)
        return _OpenedParserBindingV1(
            task_ref=task_ref,
            action=action,
            launch_deadline_boottime_ns=launch_deadline,
            credential=credential,
        )

    async def resolve(self, *, operation_ref: str, request_digest: str) -> ManagementAccessContextV1 | None:
        """经认证通道取得原主体的当前权限交集；共享核心使用原 PG 连接核验。"""
        if operation_ref != self._operation_ref:
            raise ContentTaskBrokerProtocolFailure("content_task_broker_operation_identity_changed")
        response, _ = await asyncio.to_thread(
            self._exchange_v1, action="RESOLVE_OPERATION_AUTHORITY",
            action_fields={"request_digest": request_digest}, descriptors=(),
        )
        try:
            return (
                None if response["authority"] is None else ManagementAccessContextV1.from_object(response["authority"])
            )
        except ValueError as error:
            raise ContentTaskBrokerProtocolFailure("content_task_broker_success_response_invalid") from error

    def _exchange_v1(
        self,
        *,
        action: str,
        action_fields: Mapping[str, object],
        descriptors: Sequence[int],
    ) -> tuple[Mapping[str, object], tuple[int, ...]]:
        sequence = self._next_sequence_v1()
        request = {
            "action": action,
            "operation_ref": self._operation_ref,
            "schema_version": 1,
            "sequence": encode_positive_uint64_decimal_v1(sequence),
            **action_fields,
        }
        _require_broker_request_shape(request, action=action)
        payload = canonical_json_bytes_v1(request)
        deadline = _BootDeadlineV1(
            deadline_ns=self._parent_deadline_boottime_ns,
            boottime_ns=self._boottime_ns,
        )
        received_descriptors: tuple[int, ...] = ()
        try:
            connection = self._connect_v1(deadline)
            deadline.configure(connection)
            send_seqpacket_v1(
                connection,
                payload,
                descriptors=descriptors,
                maximum_payload_bytes=_CONTROL_MAXIMUM_BYTES,
            )
            deadline.configure(connection)
            response_payload, received_descriptors = receive_seqpacket_v1(
                connection,
                maximum_payload_bytes=_CONTROL_MAXIMUM_BYTES,
                maximum_descriptors=1,
            )
            response = _parse_broker_response_v1(
                response_payload,
                descriptors=received_descriptors,
                action=action,
                operation_ref=self._operation_ref,
                sequence=sequence,
            )
            transferred = received_descriptors
            received_descriptors = ()
            return response, transferred
        except TimeoutError:
            self.close()
            raise ContentTaskBrokerExecutionFailure("content_task_broker_deadline_exhausted") from None
        except PosixScmRightsError as error:
            self.close()
            raise ContentTaskBrokerProtocolFailure("content_task_broker_protocol_invalid") from error
        except OSError:
            self.close()
            raise ContentTaskBrokerProtocolFailure("content_task_broker_transport_unavailable") from None
        except BaseException:
            self.close()
            raise
        finally:
            close_descriptors_v1(received_descriptors)

    def _peek_next_sequence_v1(self) -> int:
        next_sequence = self._sequence + 1
        if not 1 <= next_sequence <= UINT64_MAXIMUM:
            self.close()
            raise ContentTaskBrokerProtocolFailure("content_task_broker_sequence_exhausted")
        return next_sequence

    def _next_sequence_v1(self) -> int:
        self._sequence = self._peek_next_sequence_v1()
        return self._sequence

    def _connect_v1(self, deadline: _BootDeadlineV1) -> socket.socket:
        closed_at_entry = self._closed
        if closed_at_entry:
            raise ContentTaskBrokerProtocolFailure("content_task_broker_client_closed")
        if self._connection is not None:
            return self._connection
        if os.name != "posix" or getattr(socket, "MSG_CMSG_CLOEXEC", 0) == 0:
            raise ContentTaskBrokerProtocolFailure("content_task_broker_transport_unavailable")
        if self._connection_factory is None:
            connection = _connect_fixed_broker_socket_v1(deadline)
        else:
            try:
                connection = self._connection_factory()
            except TimeoutError:
                raise
            except OSError:
                raise ContentTaskBrokerProtocolFailure("content_task_broker_transport_unavailable") from None
            try:
                _require_seqpacket_connection_v1(connection)
                _require_peer(
                    connection,
                    uid=_BROKER_SERVER_UID,
                    gid=_BROKER_SERVER_GID,
                    failure_code="content_task_broker_peer_invalid",
                    failure_type=ContentTaskBrokerProtocolFailure,
                )
            except BaseException:
                with suppress(OSError):
                    connection.close()
                raise
        self._connection = connection
        if self._closed:
            self._connection = None
            with suppress(OSError):
                connection.close()
            raise ContentTaskBrokerProtocolFailure("content_task_broker_client_closed")
        return connection


def _connect_fixed_broker_socket_v1(deadline: _BootDeadlineV1) -> socket.socket:
    """仅连接镜像内固定 broker mount；不读取环境、argv 或调用方路径。"""

    if not is_host_absolute_path_v1(_BROKER_SOCKET_PATH):
        raise ContentTaskBrokerProtocolFailure("content_task_broker_socket_invalid")
    before = _read_socket_identity(
        _BROKER_SOCKET_PATH,
        owner_uid=_BROKER_SERVER_UID,
        owner_gid=IMPORT_BUILD_WORKER_GID_V1,
        failure_prefix="content_task_broker",
        failure_type=ContentTaskBrokerProtocolFailure,
    )
    connection = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    try:
        deadline.configure(connection)
        connection.connect(os.fspath(_BROKER_SOCKET_PATH))
        _require_peer(
            connection,
            uid=_BROKER_SERVER_UID,
            gid=_BROKER_SERVER_GID,
            failure_code="content_task_broker_peer_invalid",
            failure_type=ContentTaskBrokerProtocolFailure,
        )
        if not same_file_snapshot_v1(os.lstat(_BROKER_SOCKET_PATH), before):
            raise ContentTaskBrokerProtocolFailure("content_task_broker_socket_identity_changed")
        return connection
    except ContentTaskBrokerProtocolFailure:
        connection.close()
        raise
    except TimeoutError:
        connection.close()
        raise
    except OSError:
        connection.close()
        raise ContentTaskBrokerProtocolFailure("content_task_broker_transport_unavailable") from None


def _parse_broker_response_v1(
    raw: bytes,
    *,
    descriptors: tuple[int, ...],
    action: str,
    operation_ref: str,
    sequence: int,
) -> Mapping[str, object]:
    try:
        response = decode_canonical_json_object_v1(raw, field_name="content task broker response")
    except KnowledgeContractError as error:
        raise ContentTaskBrokerProtocolFailure("content_task_broker_protocol_invalid") from error
    if (
        type(response.get("schema_version")) is not int
        or response.get("schema_version") != 1
        or response.get("action") != action
        or response.get("operation_ref") != operation_ref
        or _parse_broker_sequence_wire_v1(response.get("sequence")) != sequence
    ):
        raise ContentTaskBrokerProtocolFailure("content_task_broker_response_identity_invalid")
    outcome = response.get("outcome")
    if outcome == "failed":
        if set(response) != _BROKER_FAILURE_RESPONSE_FIELDS or descriptors:
            raise ContentTaskBrokerProtocolFailure("content_task_broker_failure_response_invalid")
        failure_code = response.get("failure_code")
        if not isinstance(failure_code, str) or failure_code not in _BROKER_STABLE_FAILURE_CODES:
            raise ContentTaskBrokerProtocolFailure("content_task_broker_failure_response_invalid")
        raise ContentTaskBrokerExecutionFailure(failure_code)
    expected_fields = _BROKER_SUCCESS_RESPONSE_FIELDS.get(action)
    expected_fd_count = _BROKER_SUCCESS_RESPONSE_FD_COUNTS.get(action)
    if (
        outcome != "succeeded"
        or response.get("failure_code") is not None
        or expected_fields is None
        or set(response) != expected_fields
        or expected_fd_count is None
        or len(descriptors) != expected_fd_count
    ):
        raise ContentTaskBrokerProtocolFailure("content_task_broker_success_response_invalid")
    return response


def _require_broker_request_shape(request: Mapping[str, object], *, action: str) -> None:
    fields_by_action = {
        "RECOGNIZE_PIXELS": {
            "action",
            "operation_ref",
            "schema_version",
            "sequence",
            "task_ref",
            "input_digest",
            "pixel_digest",
            "pixel_sequence",
            "describe",
        },
        "RESOLVE_OPERATION_AUTHORITY": {"action", "operation_ref", "request_digest", "schema_version", "sequence"},
        "DOCUMENT_PARSER_OPEN": {
            "action",
            "operation_ref",
            "parser_action",
            "schema_version",
            "sequence",
        },
        "DOCUMENT_PARSER_FINISH": {
            "action",
            "operation_ref",
            "schema_version",
            "sequence",
            "task_ref",
        },
        "SCAN_MALWARE": {
            "action",
            "operation_ref",
            "scan_ref",
            "scan_stage",
            "schema_version",
            "sequence",
        },
    }
    if set(request) != fields_by_action.get(action):
        raise ContentTaskBrokerProtocolFailure("content_task_broker_request_invalid")


def _verify_parser_response(
    raw: bytes,
    *,
    descriptors: tuple[int, ...],
    binding: _OpenedParserBindingV1,
    request_digest: str,
    started_ns: int,
    deadline_ns: int,
) -> Mapping[str, object]:
    try:
        response = decode_canonical_json_object_v1(raw, field_name="document parser response")
    except KnowledgeContractError as error:
        raise DocumentParserProtocolFailure("document_parser_response_invalid") from error
    optional = {"failure_detail"} if "failure_detail" in response else set()
    if set(response) != _PARSER_RESPONSE_FIELDS | optional:
        raise DocumentParserProtocolFailure("document_parser_response_fields_invalid")
    proof = response.get("response_proof")
    proof_input = dict(response)
    del proof_input["response_proof"]
    expected_proof = _hmac_digest(
        binding.credential,
        _RESPONSE_HMAC_DOMAIN + canonical_json_bytes_v1(proof_input),
    )
    if not isinstance(proof, str) or not hmac.compare_digest(proof, expected_proof):
        raise DocumentParserProtocolFailure("document_parser_response_proof_invalid")
    completed_ns = _parse_parser_uint64_wire_v1(
        response.get("completed_boottime_ns"),
        field_name="completed_boottime_ns",
    )
    if (
        type(response.get("schema_version")) is not int
        or response.get("schema_version") != 1
        or type(response.get("sequence")) is not int
        or response.get("sequence") != 1
        or response.get("task_ref") != binding.task_ref
        or response.get("action_code") != binding.action.value
        or response.get("request_digest") != request_digest
        or not started_ns <= completed_ns <= deadline_ns
    ):
        raise DocumentParserProtocolFailure("document_parser_response_identity_invalid")
    result = _require_string_key_mapping_v1(
        response.get("result"),
        failure_code="document_parser_response_result_invalid",
    )
    outcome = response.get("outcome")
    failure_code = response.get("failure_code")
    issue = None
    if optional:
        try:
            issue = DocumentIssueV1.from_object(response["failure_detail"])
        except KnowledgeContractError as error:
            raise DocumentParserProtocolFailure("document_parser_failure_response_invalid") from error
        if issue.reason_code != failure_code or outcome != "failed":
            raise DocumentParserProtocolFailure("document_parser_failure_response_invalid")
    if outcome == "failed":
        if result or descriptors or failure_code not in DOCUMENT_PARSER_FAILURE_CODES_V1:
            raise DocumentParserProtocolFailure("document_parser_failure_response_invalid")
        if failure_code == "source_link_protocol_restricted" or (
            issue is not None and issue.category != "execution_failure"
        ):
            raise DocumentContentRejected((failure_code,), issue=issue)
        raise DocumentParserExecutionFailure(failure_code, issue=issue)
    expected_descriptors = 1 if binding.action is DocumentParserActionV1.DOCLING_PARSE else 0
    if outcome != "succeeded" or failure_code is not None or len(descriptors) != expected_descriptors:
        raise DocumentParserProtocolFailure("document_parser_success_response_invalid")
    return result


def _verify_parser_output_descriptor(
    descriptor: int,
    *,
    metadata: Mapping[str, object],
    deadline: _BootDeadlineV1,
) -> _StableSealedParserOutputV1:
    expected_size = _require_nonnegative_integer(metadata.get("output_size_bytes"), field_name="output_size_bytes")
    expected_digest = _require_parser_digest(metadata.get("output_digest"), field_name="output_digest")
    if not 0 < expected_size <= _PARSER_OUTPUT_MAXIMUM_BYTES:
        raise DocumentParserExecutionFailure("document_parser_output_invalid")
    try:
        before = os.fstat(descriptor)
    except OSError:
        raise DocumentParserProtocolFailure("document_parser_output_descriptor_invalid") from None
    if before.st_size != expected_size or not _descriptor_is_sealed_memfd_v1(descriptor, before):
        raise DocumentParserProtocolFailure("document_parser_output_descriptor_invalid")
    digest = sha256()
    offset = 0
    while offset < expected_size:
        deadline.remaining_seconds()
        chunk = _pread_exact_parser(
            descriptor,
            min(_READ_CHUNK_BYTES, expected_size - offset),
            offset,
            failure_code="document_parser_output_short_read",
        )
        digest.update(chunk)
        offset += len(chunk)
    deadline.remaining_seconds()
    after = os.fstat(descriptor)
    if not same_file_snapshot_v1(before, after) or not _descriptor_is_sealed_memfd_v1(descriptor, after):
        raise DocumentParserProtocolFailure("document_parser_output_identity_changed")
    actual_digest = "sha256:" + digest.hexdigest()
    if not hmac.compare_digest(actual_digest, expected_digest):
        raise DocumentParserProtocolFailure("document_parser_output_digest_mismatch")
    return _StableSealedParserOutputV1(
        descriptor=descriptor,
        digest=actual_digest,
        size_bytes=expected_size,
        snapshot=after,
    )


def _parse_scan_response_v1(
    response: Mapping[str, object],
    *,
    operation_ref: str,
    scan_ref: str,
    stage: MalwareScanStageV1,
    expected_digest: str,
    expected_size: int,
    observed_at: datetime,
) -> MalwareScanResultV1:
    if (
        response.get("operation_ref") != operation_ref
        or response.get("scan_ref") != scan_ref
        or response.get("scan_stage") != stage.value
        or response.get("input_digest") != expected_digest
        or type(response.get("input_size_bytes")) is not int
        or response.get("input_size_bytes") != expected_size
        or response.get("single_postgresql_observed_at") != _canonical_utc_microseconds(observed_at)
    ):
        raise ContentTaskBrokerProtocolFailure("content_task_broker_scan_identity_invalid")
    operation_identity_digest = _require_digest(
        response.get("malware_signature_operation_identity_digest"),
        field_name="malware_signature_operation_identity_digest",
    )
    scanner_identity_digest = _require_digest(
        response.get("scanner_identity_digest"),
        field_name="scanner_identity_digest",
    )
    signature_digest = _require_digest(
        response.get("signature_file_inventory_digest"),
        field_name="signature_file_inventory_digest",
    )
    binding_digest = _require_digest(
        response.get("binding_verification_record_digest"),
        field_name="binding_verification_record_digest",
    )
    signature_build_at = _parse_canonical_utc(response.get("signature_build_at"), field_name="signature_build_at")
    expires_at = _parse_canonical_utc(
        response.get("verification_record_expires_at"),
        field_name="verification_record_expires_at",
    )
    if (
        signature_build_at > observed_at
        or expires_at - observed_at != _SCANNER_BINDING_TTL
    ):
        raise ContentTaskBrokerProtocolFailure("content_task_broker_scan_time_invalid")
    scan_outcome = response.get("scan_outcome_code")
    if scan_outcome == "content_rejected":
        raise DocumentContentRejected(("malware_content_rejected",))
    if scan_outcome != "clean":
        raise ContentTaskBrokerProtocolFailure("content_task_broker_scan_outcome_invalid")
    return MalwareScanResultV1(
        stage=stage,
        input_digest=expected_digest,
        input_size_bytes=expected_size,
        scanner_identity_digest=scanner_identity_digest,
        malware_signature_operation_identity_digest=operation_identity_digest,
        signature_inventory_digest=signature_digest,
        scanner_binding_record_digest=binding_digest,
        single_postgresql_observed_at=observed_at,
    )


def _verify_time_observation_descriptor_v1(
    descriptor: int,
    *,
    operation_ref: str,
    scan_ref: str,
    sequence: int,
) -> datetime:
    try:
        before = os.fstat(descriptor)
    except OSError:
        raise ContentTaskBrokerProtocolFailure("content_task_broker_time_observation_invalid") from None
    if (
        not descriptor_is_close_on_exec_v1(descriptor)
        or not _descriptor_is_sealed_memfd_v1(descriptor, before)
        or not 0 < before.st_size <= _TIME_OBSERVATION_MAXIMUM_BYTES
    ):
        raise ContentTaskBrokerProtocolFailure("content_task_broker_time_observation_invalid")
    raw = _pread_exact(
        descriptor,
        before.st_size,
        0,
        failure_code="content_task_broker_time_observation_invalid",
    )
    if os.pread(descriptor, 1, before.st_size):
        raise ContentTaskBrokerProtocolFailure("content_task_broker_time_observation_invalid")
    try:
        document = decode_canonical_json_object_v1(raw, field_name="malware scan time observation")
    except KnowledgeContractError as error:
        raise ContentTaskBrokerProtocolFailure("content_task_broker_time_observation_invalid") from error
    if set(document) != {
        "database_role_id",
        "operation_ref",
        "query_code",
        "scan_ref",
        "schema_version",
        "sequence",
        "single_postgresql_observed_at",
    }:
        raise ContentTaskBrokerProtocolFailure("content_task_broker_time_observation_invalid")
    if (
        document.get("database_role_id") != "kb_import_build_service"
        or document.get("operation_ref") != operation_ref
        or document.get("query_code") != "postgresql_clock_timestamp_single_value_v1"
        or document.get("scan_ref") != scan_ref
        or type(document.get("schema_version")) is not int
        or document.get("schema_version") != 1
        or _parse_time_observation_sequence_wire_v1(document.get("sequence")) != sequence
    ):
        raise ContentTaskBrokerProtocolFailure("content_task_broker_time_observation_invalid")
    observed_at = _parse_canonical_utc(
        document.get("single_postgresql_observed_at"),
        field_name="single_postgresql_observed_at",
    )
    after = os.fstat(descriptor)
    if not same_file_snapshot_v1(before, after) or not _descriptor_is_sealed_memfd_v1(descriptor, after):
        raise ContentTaskBrokerProtocolFailure("content_task_broker_time_observation_invalid")
    return observed_at


def _read_parser_credential_v1(descriptor: int) -> bytes:
    try:
        before = os.fstat(descriptor)
    except OSError:
        raise ContentTaskBrokerProtocolFailure("content_task_broker_descriptor_contract_invalid") from None
    if (
        not stat.S_ISREG(before.st_mode)
        or before.st_nlink != 1
        or before.st_size != 32
        or (before.st_uid, before.st_gid) != (DOCUMENT_PARSER_UID_V1, DOCUMENT_PARSER_GID_V1)
        or stat.S_IMODE(before.st_mode) != 0o400
        or not descriptor_is_close_on_exec_v1(descriptor)
        or not _descriptor_is_read_only_v1(descriptor)
    ):
        raise ContentTaskBrokerProtocolFailure("content_task_broker_descriptor_contract_invalid")
    credential = _pread_exact(
        descriptor,
        32,
        0,
        failure_code="content_task_broker_descriptor_contract_invalid",
    )
    if os.pread(descriptor, 1, 32) or not same_file_snapshot_v1(before, os.fstat(descriptor)):
        raise ContentTaskBrokerProtocolFailure("content_task_broker_descriptor_contract_invalid")
    return credential


def _require_parser_input_descriptor(reader: StableObjectReaderPort) -> None:
    descriptor = reader.descriptor
    if type(descriptor) is not int or descriptor < 0:
        raise DocumentParserProtocolFailure("document_parser_input_descriptor_invalid")
    try:
        identity = os.fstat(descriptor)
    except (OSError, TypeError):
        raise DocumentParserProtocolFailure("document_parser_input_descriptor_invalid") from None
    if (
        not stat.S_ISREG(identity.st_mode)
        or identity.st_nlink != 1
        or identity.st_size != reader.size_bytes
        or not _descriptor_is_read_only_v1(descriptor)
    ):
        raise DocumentParserProtocolFailure("document_parser_input_descriptor_invalid")


def _require_scan_input_descriptor(reader: StableObjectReaderPort, *, stage: MalwareScanStageV1) -> None:
    descriptor = reader.descriptor
    if type(descriptor) is not int or descriptor < 0:
        raise ContentTaskBrokerProtocolFailure("content_task_broker_descriptor_contract_invalid")
    try:
        identity = os.fstat(descriptor)
    except (OSError, TypeError):
        raise ContentTaskBrokerProtocolFailure("content_task_broker_descriptor_contract_invalid") from None
    maximum = _RAW_INPUT_MAXIMUM_BYTES if stage is MalwareScanStageV1.RAW else _CANONICAL_INPUT_MAXIMUM_BYTES
    valid_stage_shape = (
        identity.st_nlink == 1
        if stage is MalwareScanStageV1.RAW
        else _descriptor_is_sealed_memfd_v1(descriptor, identity)
    )
    if (
        not stat.S_ISREG(identity.st_mode)
        or identity.st_size != reader.size_bytes
        or not 0 <= identity.st_size <= maximum
        or not _descriptor_is_read_only_v1(descriptor)
        or not valid_stage_shape
    ):
        raise ContentTaskBrokerProtocolFailure("content_task_broker_descriptor_contract_invalid")


def _descriptor_is_read_only_v1(descriptor: int) -> bool:
    if os.name != "posix":
        return False
    try:
        return int(fcntl.fcntl(descriptor, fcntl.F_GETFL)) & os.O_ACCMODE == os.O_RDONLY
    except (OSError, AttributeError, TypeError, ValueError):
        return False


def _descriptor_is_sealed_memfd_v1(descriptor: int, identity: os.stat_result) -> bool:
    if os.name != "posix" or not stat.S_ISREG(identity.st_mode) or identity.st_nlink != 0:
        return False
    try:
        required = _required_memfd_seals_v1()
        return _descriptor_is_read_only_v1(descriptor) and int(fcntl.fcntl(descriptor, fcntl.F_GET_SEALS)) == required
    except (OSError, AttributeError, TypeError, ValueError):
        return False


def _required_memfd_seals_v1() -> int:
    if os.name != "posix":
        raise OSError("memfd seals unavailable")
    return int(fcntl.F_SEAL_GROW | fcntl.F_SEAL_SEAL | fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_WRITE)


def _read_socket_identity(
    path: Path,
    *,
    owner_uid: int,
    owner_gid: int,
    failure_prefix: str,
    failure_type: type[ContentTaskBrokerProtocolFailure] | type[DocumentParserProtocolFailure],
) -> os.stat_result:
    try:
        value = os.lstat(path)
    except OSError:
        raise failure_type(f"{failure_prefix}_socket_unavailable") from None
    if (
        not stat.S_ISSOCK(value.st_mode)
        or value.st_nlink != 1
        or stat.S_IMODE(value.st_mode) != 0o660
        or (value.st_uid, value.st_gid) != (owner_uid, owner_gid)
    ):
        raise failure_type(f"{failure_prefix}_socket_invalid")
    return value


def _require_seqpacket_connection_v1(connection: socket.socket) -> None:
    try:
        socket_type = connection.getsockopt(socket.SOL_SOCKET, socket.SO_TYPE)
    except (AttributeError, OSError):
        raise ContentTaskBrokerProtocolFailure("content_task_broker_socket_invalid") from None
    if connection.family != socket.AF_UNIX or socket_type != socket.SOCK_SEQPACKET:
        raise ContentTaskBrokerProtocolFailure("content_task_broker_socket_invalid")


def _require_peer(
    connection: socket.socket,
    *,
    uid: int,
    gid: int,
    failure_code: str,
    failure_type: type[ContentTaskBrokerProtocolFailure] | type[DocumentParserProtocolFailure],
) -> None:
    """客户端核对内核 UID/GID；宿主或兄弟 PID 命名空间的合法对端 PID 可以投影为零。

    PID 零不能用于宿主进程认证，但本客户端不以它定位进程。宿主 broker 仍独立按父容器的
    正 PID、启动身份和 pidfd 认证调用者；固定 socket 路径、文件身份与用户身份检查保持不变。
    """
    try:
        raw = connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
        pid, actual_uid, actual_gid = struct.unpack("3i", raw)
    except (AttributeError, OSError, struct.error):
        raise failure_type(failure_code) from None
    if pid < 0 or (actual_uid, actual_gid) != (uid, gid):
        raise failure_type(failure_code)


def _reject_forbidden_request_names(arguments: Mapping[str, object]) -> None:
    forbidden = {
        "argv",
        "command",
        "container_id",
        "credential",
        "device_requests",
        "environment",
        "host_path",
        "image",
        "mounts",
        "path",
        "secret",
        "socket_path",
        "workdir",
    }

    def visit(value: object) -> None:
        if isinstance(value, Mapping):
            for key, nested in value.items():
                if not isinstance(key, str) or key in forbidden:
                    raise DocumentParserProtocolFailure("document_parser_argument_forbidden")
                visit(nested)
        elif isinstance(value, Sequence) and not isinstance(value, str | bytes | bytearray):
            for nested in value:
                visit(nested)

    visit(arguments)


def _parse_canonical_utc(value: object, *, field_name: str) -> datetime:
    if not isinstance(value, str):
        raise ContentTaskBrokerProtocolFailure(f"{field_name}_invalid")
    try:
        parsed = datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=UTC)
    except ValueError:
        raise ContentTaskBrokerProtocolFailure(f"{field_name}_invalid") from None
    if _canonical_utc_microseconds(parsed) != value:
        raise ContentTaskBrokerProtocolFailure(f"{field_name}_invalid")
    return parsed


def _canonical_utc_microseconds(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _require_uuidv7(value: object, *, field_name: str) -> str:
    try:
        return require_uuidv7_v1(value, field_name=field_name)
    except KnowledgeContractError:
        raise ContentTaskBrokerProtocolFailure(f"{field_name}_invalid") from None


def _new_uuidv7() -> str:
    try:
        return new_uuidv7_v1()
    except ValueError:
        raise ContentTaskBrokerProtocolFailure("content_task_broker_identity_unavailable") from None


def _require_positive_uint64(value: object, *, field_name: str) -> int:
    if type(value) is not int or not 0 < value <= UINT64_MAXIMUM:
        raise ContentTaskBrokerProtocolFailure(f"{field_name}_invalid")
    return value


def _require_nonnegative_integer(value: object, *, field_name: str) -> int:
    if type(value) is not int or not 0 <= value <= _SAFE_INTEGER_MAXIMUM:
        raise DocumentParserProtocolFailure(f"{field_name}_invalid")
    return value


def _require_parser_positive_uint64(value: object, *, field_name: str) -> int:
    if type(value) is not int or not 0 < value <= UINT64_MAXIMUM:
        raise DocumentParserProtocolFailure(f"{field_name}_invalid")
    return value


def _parse_broker_uint64_wire_v1(value: object, *, field_name: str) -> int:
    try:
        return parse_positive_uint64_decimal_v1(value)
    except ValueError:
        raise ContentTaskBrokerProtocolFailure(f"{field_name}_invalid") from None


def _parse_broker_sequence_wire_v1(value: object) -> int:
    try:
        return parse_positive_uint64_decimal_v1(value)
    except ValueError:
        raise ContentTaskBrokerProtocolFailure("content_task_broker_response_identity_invalid") from None


def _parse_time_observation_sequence_wire_v1(value: object) -> int:
    try:
        return parse_positive_uint64_decimal_v1(value)
    except ValueError:
        raise ContentTaskBrokerProtocolFailure("content_task_broker_time_observation_invalid") from None


def _parse_parser_uint64_wire_v1(value: object, *, field_name: str) -> int:
    try:
        return parse_positive_uint64_decimal_v1(value)
    except ValueError:
        raise DocumentParserProtocolFailure(f"{field_name}_invalid") from None


def _require_digest(value: object, *, field_name: str) -> str:
    if not is_sha256_v1(value):
        raise ContentTaskBrokerProtocolFailure(f"{field_name}_invalid")
    return value


def _require_parser_digest(value: object, *, field_name: str) -> str:
    if not is_sha256_v1(value):
        raise DocumentParserProtocolFailure(f"{field_name}_invalid")
    return value


def _require_string_key_mapping_v1(value: object, *, failure_code: str) -> Mapping[str, object]:
    """复制字符串键映射，避免把宽泛 JSON 容器冒充内部结果。"""

    if not isinstance(value, Mapping):
        raise DocumentParserProtocolFailure(failure_code)
    result: dict[str, object] = {}
    for key, item in value.items():
        if not isinstance(key, str):
            raise DocumentParserProtocolFailure(failure_code)
        result[key] = item
    return result


def _hmac_digest(credential: bytes, value: bytes) -> str:
    return "sha256:" + hmac.new(credential, value, sha256).hexdigest()


def _sha256_digest(value: bytes) -> str:
    return "sha256:" + sha256(value).hexdigest()


def _pread_exact(descriptor: int, size: int, offset: int, *, failure_code: str) -> bytes:
    try:
        value = os.pread(descriptor, size, offset)
    except OSError:
        raise ContentTaskBrokerProtocolFailure(failure_code) from None
    if len(value) != size:
        raise ContentTaskBrokerProtocolFailure(failure_code)
    return value


def _pread_exact_parser(descriptor: int, size: int, offset: int, *, failure_code: str) -> bytes:
    try:
        value = os.pread(descriptor, size, offset)
    except OSError:
        raise DocumentParserProtocolFailure(failure_code) from None
    if len(value) != size:
        raise DocumentParserProtocolFailure(failure_code)
    return value
