"""按当前发布选择运行一次宿主内容任务 broker。"""

from __future__ import annotations

import ctypes
import errno
import hashlib
import hmac
import json
import os
import re
import select
import signal
import socket
import stat
import struct
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path, PurePosixPath
from types import FrameType
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING or os.name == "posix":
    import fcntl

from agent_contracts.deployment.clamav import CLAMAV_SCANNER_GID_V1, CLAMAV_SCANNER_UID_V1
from agent_contracts.deployment.runtime_layout import (
    KNOWLEDGE_CONTENT_TASK_BROKER_ROOT_PATH,
    KNOWLEDGE_RUNTIME_ISOLATED_RELATIVE_ROOT,
)
from agent_contracts.knowledge.primitives import (
    KnowledgeContractError,
    canonical_json_bytes_v1,
    decode_canonical_json_object_v1,
    new_uuidv7_v1,
    require_uuidv7_v1,
)
from agent_contracts.observability.failure_location import write_failure_location_v1
from host_filesystem.file_identity import same_file_snapshot_v1
from host_filesystem.trusted_posix_path import open_approved_isolated_root_v1
from knowledge_base.adapters.execution._posix_scm_rights import (
    PosixScmRightsError,
    receive_seqpacket_v1,
    send_seqpacket_v1,
)
from knowledge_base.adapters.execution.operation_authority_relay import (
    AUTHORITY_RELAY_DESCRIPTOR_V1,
    OperationAuthorityRelayClientV1,
    OperationAuthorityResolverV1,
)
from knowledge_base.adapters.execution.visual_relay import MAX_VISUAL_UNITS
from knowledge_base.domain.build.build_broker import (
    IMPORT_BUILD_WORKER_GID_V1,
    IMPORT_BUILD_WORKER_UID_V1,
)
from knowledge_base.domain.foundation.canonical import is_sha256_v1
from knowledge_base.domain.foundation.wire_uint64 import (
    UINT64_MAXIMUM,
    encode_positive_uint64_decimal_v1,
    parse_positive_uint64_decimal_v1,
)
from knowledge_base.domain.governance.management_access_context import ManagementAccessContextV1
from knowledge_base.domain.import_processing.document_parser import (
    DOCUMENT_PARSER_GID_V1,
    DOCUMENT_PARSER_PENDING_SOCKET_NAME_V1,
    DOCUMENT_PARSER_SOCKET_NAME_V1,
    DOCUMENT_PARSER_UID_V1,
    DocumentParserActionV1,
)
from knowledge_base.domain.import_processing.import_operation_identity import (
    ImportOperationIdentityV1,
    decode_import_operation_identity_v1,
)
from knowledge_base.ports.content_task_broker_host import (
    CONTENT_TASK_BROKER_NESTED_OWNER_DIRECTORY_V1,
    ContentBrokerChildHandleV1,
    ContentBrokerLockedProfileV1,
    ContentBrokerMalwareExecutionV1,
    ContentBrokerMalwareLaunchV1,
    ContentBrokerMalwareOutcomeV1,
    ContentBrokerParentIdentityV1,
    ContentBrokerParserLaunchV1,
    ContentBrokerSignatureFileV1,
    ContentBrokerSignatureSnapshotV1,
    ContentTaskBrokerHostPort,
)
from knowledge_base.ports.document_processing import MalwareScanStageV1

_PRODUCTION_RUNTIME_ROOT: Final[Path] = Path(KNOWLEDGE_CONTENT_TASK_BROKER_ROOT_PATH)
_OPERATION_IDENTITY_DESCRIPTOR: Final[int] = 3
_PARENT_IDENTITY_CONTROL_DESCRIPTOR: Final[int] = 4
_OPERATION_IDENTITY_LOCK_DESCRIPTOR: Final[int] = 5
_BROKER_SOCKET_NAME: Final[str] = "broker.sock"
_OPERATION_IDENTITY_NAME: Final[str] = "operation-identity.json"
_PARSER_ROOT_NAME: Final[str] = "document-parser"
_MALWARE_ROOT_NAME: Final[str] = "malware"
_BINDING_ROOT_NAME: Final[str] = "binding-verification-records"
_CONTROL_MAXIMUM_BYTES: Final[int] = 65_536
_IDENTITY_MAXIMUM_BYTES: Final[int] = 4_096
_OBSERVATION_MAXIMUM_BYTES: Final[int] = 512
_COPY_CHUNK_BYTES: Final[int] = 1_048_576
_RAW_MAXIMUM_BYTES: Final[int] = 104_857_600
_CANONICAL_MAXIMUM_BYTES: Final[int] = 524_288_000
_PARSER_DEADLINE_NS: Final[int] = 600 * 1_000_000_000
_SCANNER_DEADLINE_NS: Final[int] = 120 * 1_000_000_000
_BINDING_TTL_SECONDS: Final[int] = 900
_CAPACITY_METADATA_BYTES: Final[int] = 16_777_216
_OPENAT2_SYSCALL_X86_64: Final[int] = 437
_MOUNTED_OPERATION_TREE = ContextVar("mounted_operation_tree", default=False)
_RESOLVE_NO_MAGICLINKS: Final[int] = 0x02
_RESOLVE_NO_SYMLINKS: Final[int] = 0x04
_RESOLVE_BENEATH: Final[int] = 0x08
_OPENAT2_RESOLVE_FLAGS: Final[int] = _RESOLVE_BENEATH | _RESOLVE_NO_MAGICLINKS | _RESOLVE_NO_SYMLINKS
_BROKER_UID: Final[int] = 0
_BROKER_GID: Final[int] = 0
_PARENT_SERVICE_CODE: Final[str] = "kb-import-build-worker"
_SCANNER_BINDING_ID: Final[str] = "clamav-signature-bundle"
_SCANNER_PROCEDURE_ID: Final[str] = "bind:clamav-signature-bundle:v1"
_SCANNER_OUTCOME: Final[str] = "passed"
_SCANNER_VERIFICATION_RESULT: Final[str] = "all_inventory_members_verified"
_SIGNATURE_PATHS: Final[tuple[str, ...]] = ("bytecode.cvd", "daily.cvd", "main.cvd")
_CONTAINER_ID: Final[re.Pattern[str]] = re.compile(r"[0-9a-f]{64}")
_CANONICAL_UTC: Final[re.Pattern[str]] = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{6}Z")
_PARENT_IDENTITY_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "operation_ref",
        "operation_identity_digest",
        "parent_container_id",
        "parent_image_manifest_digest",
        "parent_service_code",
        "schema_version",
    }
)
_PARENT_ACK_FIELDS: Final[frozenset[str]] = frozenset({*_PARENT_IDENTITY_FIELDS, "acknowledged"})
_REQUEST_FIELDS: Final[Mapping[str, frozenset[str]]] = {
    "RECOGNIZE_PIXELS": frozenset(
        {
            "action",
            "operation_ref",
            "schema_version",
            "sequence",
            "task_ref",
            "input_digest",
            "pixel_digest",
            "pixel_sequence",
            "describe",
        }
    ),
    "RESOLVE_OPERATION_AUTHORITY": frozenset(
        {
            "action",
            "operation_ref",
            "request_digest",
            "schema_version",
            "sequence",
        }
    ),
    "DOCUMENT_PARSER_OPEN": frozenset({"action", "operation_ref", "parser_action", "schema_version", "sequence"}),
    "DOCUMENT_PARSER_FINISH": frozenset({"action", "operation_ref", "schema_version", "sequence", "task_ref"}),
    "SCAN_MALWARE": frozenset({"action", "operation_ref", "scan_ref", "scan_stage", "schema_version", "sequence"}),
}
_REQUEST_DESCRIPTOR_COUNTS: Final[Mapping[str, int]] = {
    "RECOGNIZE_PIXELS": 1,
    "RESOLVE_OPERATION_AUTHORITY": 0,
    "DOCUMENT_PARSER_OPEN": 0,
    "DOCUMENT_PARSER_FINISH": 0,
    "SCAN_MALWARE": 2,
}
_FAILURE_RESPONSE_FIELDS: Final[frozenset[str]] = frozenset(
    {"action", "failure_code", "operation_ref", "outcome", "schema_version", "sequence"}
)
_SUCCESS_RESPONSE_FIELDS: Final[Mapping[str, frozenset[str]]] = {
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
_SUCCESS_RESPONSE_DESCRIPTOR_COUNTS: Final[Mapping[str, int]] = {
    "RECOGNIZE_PIXELS": 0,
    "RESOLVE_OPERATION_AUTHORITY": 0,
    "DOCUMENT_PARSER_OPEN": 1,
    "DOCUMENT_PARSER_FINISH": 0,
    "SCAN_MALWARE": 0,
}
_STABLE_FAILURE_CODES: Final[frozenset[str]] = frozenset(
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
_OBSERVATION_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "database_role_id",
        "operation_ref",
        "query_code",
        "scan_ref",
        "schema_version",
        "sequence",
        "single_postgresql_observed_at",
    }
)
_F_GETFL: Final[int] = int(fcntl.F_GETFL) if os.name == "posix" else 0


class ContentTaskBrokerRuntimeFailure(RuntimeError):
    """broker 无法证明身份、协议、子任务或清理满足冻结合同。"""

    def __init__(self, failure_code: str) -> None:
        """规范未知失败码并保存可由父任务稳定解释的 broker 结果。

        参数:
            failure_code（str）表示子任务、协议或清理产生的内部失败分类。
        """

        if failure_code not in _STABLE_FAILURE_CODES:
            failure_code = "content_task_broker_protocol_invalid"
        super().__init__(failure_code)
        self.failure_code = failure_code


class _BrokerTerminationRequested(BaseException):
    """仅用于把 SIGTERM 引导到 broker 的统一清理边界。"""


@dataclass(frozen=True, slots=True)
class _OpenedParserV1:
    child: ContentBrokerChildHandleV1
    task_ref: str
    task_directory: Path
    socket_directory: Path
    invocation_file: Path
    credential_file: Path
    socket_path: Path
    launch_deadline_boottime_ns: int


@dataclass(slots=True)
class _ChildCleanupGateV1:
    """只有 exact child absent 已证明后才开放依赖资源销毁。"""

    absence_confirmed: bool = False

    def confirm(self, callback: Callable[[], None]) -> None:
        if self.absence_confirmed:
            return
        callback()
        self.absence_confirmed = True

    def mark_confirmed(self) -> None:
        self.absence_confirmed = True

    def destroy(self, callback: Callable[[], None]) -> None:
        if not self.absence_confirmed:
            raise ContentTaskBrokerRuntimeFailure("content_task_broker_cleanup_failed")
        callback()


@dataclass(slots=True)
class _ParserCleanupDebtV1:
    active: _OpenedParserV1
    expected_child: ContentBrokerChildHandleV1 | None
    gate: _ChildCleanupGateV1 = field(default_factory=_ChildCleanupGateV1)


@dataclass(slots=True)
class _ScanCleanupDebtV1:
    staged_input: Path
    scan_directory: Path
    gate: _ChildCleanupGateV1 = field(default_factory=_ChildCleanupGateV1)


@dataclass(frozen=True, slots=True)
class _StableInputV1:
    descriptor: int
    snapshot: os.stat_result
    digest: str
    size_bytes: int


@dataclass(frozen=True, slots=True)
class _TimeObservationV1:
    descriptor: int
    snapshot: os.stat_result
    digest: str
    observed_at: datetime
    observed_at_text: str


class _OpenHowV1(ctypes.Structure):
    """Linux ``struct open_how`` 的冻结三字段布局。"""

    _fields_ = [
        ("flags", ctypes.c_uint64),
        ("mode", ctypes.c_uint64),
        ("resolve", ctypes.c_uint64),
    ]


@dataclass(slots=True)
class _OwnedDescriptorV1:
    """让 entrypoint 与 service 共享一个幂等 FD owner，消除交接双关窗口。"""

    value: int | None

    def require(self) -> int:
        descriptor = self.value
        if descriptor is None:
            raise ContentTaskBrokerRuntimeFailure("content_task_broker_protocol_invalid")
        return descriptor

    def close(self) -> None:
        descriptor = self.value
        if descriptor is None:
            return
        self.value = None
        os.close(descriptor)


class _BrokerServiceV1:
    """在已锁定 operation root 内实现唯一父连接的严格协议状态机。"""

    def __init__(
        self,
        *,
        host: ContentTaskBrokerHostPort,
        authority: OperationAuthorityResolverV1,
        operation: ImportOperationIdentityV1,
        operation_directory: Path,
        boottime_ns: Callable[[], int],
        task_ref_factory: Callable[[], str],
        random_bytes: Callable[[int], bytes],
        operation_identity_owner: _OwnedDescriptorV1 | None = None,
    ) -> None:
        _require_host_port_v1(host)
        if not isinstance(operation_directory, Path) or not operation_directory.is_absolute():
            raise ContentTaskBrokerRuntimeFailure("content_task_broker_protocol_invalid")
        self._host = host
        self._authority = authority
        self._operation = operation
        self._root = operation_directory
        self._boottime_ns = boottime_ns
        self._task_ref_factory = task_ref_factory
        self._random_bytes = random_bytes
        self._sequence = 0
        self._locked_profile: ContentBrokerLockedProfileV1 | None = None
        self._active_parser: _OpenedParserV1 | None = None
        self._pixel_sequence = 0
        self._raw_clean_digest: str | None = None
        self._visual_task_ref: str | None = None
        self._parser_cleanup_debt: _ParserCleanupDebtV1 | None = None
        self._scan_cleanup_debt: _ScanCleanupDebtV1 | None = None
        self._signature_snapshot: ContentBrokerSignatureSnapshotV1 | None = None
        self._operation_signature_digest: str | None = None
        self._seen_task_refs: set[str] = set()
        self._seen_scan_refs: set[str] = set()
        self._seen_observation_inodes: set[tuple[int, int]] = set()
        self._seen_observation_digests: set[str] = set()
        self._seen_binding_digests: set[str] = set()
        self._binding_records: list[Path] = []
        self._listener: socket.socket | None = None
        self._root_descriptor: int | None = None
        self._root_identity: os.stat_result | None = None
        if operation_identity_owner is not None and not isinstance(
            operation_identity_owner,
            _OwnedDescriptorV1,
        ):
            raise ContentTaskBrokerRuntimeFailure("content_task_broker_protocol_invalid")
        self._operation_identity_owner = operation_identity_owner or _OwnedDescriptorV1(None)
        self._lifecycle_control_descriptor: int | None = None
        self._parent_connection_descriptor: int | None = None
        self._shutdown_in_progress = False

    def run(self, control: socket.socket) -> None:
        """服务唯一父连接；断连先清子资源，再等待 launcher 按原截止值确认父容器收尾。"""

        connection: socket.socket | None = None
        if self._lifecycle_control_descriptor is not None:
            raise ContentTaskBrokerRuntimeFailure("content_task_broker_protocol_invalid")
        self._lifecycle_control_descriptor = control.fileno()
        try:
            current_boottime_ns = _require_current_boottime_v1(self._boottime_ns())
            if current_boottime_ns < self._operation.parent_started_boottime_ns:
                raise ContentTaskBrokerRuntimeFailure("content_task_broker_operation_identity_changed")
            if current_boottime_ns >= self._operation.parent_deadline_boottime_ns:
                raise ContentTaskBrokerRuntimeFailure("content_task_broker_deadline_exhausted")
            self._require_operation_directory_v1()
            self._require_operation_identity_file_v1()
            self._locked_profile = self._load_locked_profile_v1()
            self._ensure_directory_path_v1(
                self._root / _PARSER_ROOT_NAME,
                uid=_BROKER_UID,
                gid=IMPORT_BUILD_WORKER_GID_V1,
                mode=0o710,
            )
            self._ensure_directory_path_v1(
                self._root / CONTENT_TASK_BROKER_NESTED_OWNER_DIRECTORY_V1,
                uid=_BROKER_UID,
                gid=_BROKER_GID,
                mode=0o700,
            )
            listener = self._bind_listener_v1()
            self._listener = listener
            parent = self._receive_and_ack_parent_identity_v1(control, listener=listener)
            connection = self._accept_parent_v1(listener, control=control)
            if connection is None:
                return
            self._parent_connection_descriptor = connection.fileno()
            host_pid, uid, gid = _peer_credentials_v1(connection)
            if uid != IMPORT_BUILD_WORKER_UID_V1 or gid != IMPORT_BUILD_WORKER_GID_V1:
                raise ContentTaskBrokerRuntimeFailure("content_task_broker_peer_invalid")
            try:
                self._host.verify_parent_connection(
                    parent,
                    deadline_boottime_ns=self._operation.parent_deadline_boottime_ns,
                    host_pid=host_pid,
                    lifecycle_control_descriptor=self._lifecycle_control_descriptor_v1(),
                    parent_connection_descriptor=self._parent_connection_descriptor_v1(),
                )
            except Exception as error:
                raise ContentTaskBrokerRuntimeFailure("content_task_broker_peer_invalid") from error
            self._serve_parent_v1(connection, control=control)
        except TimeoutError as error:
            raise ContentTaskBrokerRuntimeFailure("content_task_broker_deadline_exhausted") from error
        except OSError as error:
            raise ContentTaskBrokerRuntimeFailure("content_task_broker_protocol_invalid") from error
        finally:
            self._shutdown_in_progress = True
            cleanup_failures: list[BaseException] = []
            if connection is not None:
                try:
                    connection.close()
                except BaseException as error:
                    cleanup_failures.append(error)
            try:
                self._shutdown_v1()
            except BaseException as error:
                cleanup_failures.append(error)
            finally:
                self._parent_connection_descriptor = None
                self._lifecycle_control_descriptor = None
            if cleanup_failures:
                raise ContentTaskBrokerRuntimeFailure("content_task_broker_cleanup_failed") from cleanup_failures[0]
        # 客户端关闭连接不等于其容器已退出。清理完子资源后只保留监督通道，避免正常
        # Python 收尾与 Docker 退出观察之间的窗口被 launcher 判成 broker 提前死亡。
        self._shutdown_in_progress = False
        self._wait_for_launcher_close_v1(control)

    def _wait_for_launcher_close_v1(self, control: socket.socket) -> None:
        """只等原 FD4 的关闭；不再接收业务请求，不创建资源，也不延长原父操作期限。"""
        while True:
            selected = _select_until_deadline_v1(
                (control,), deadline_ns=self._operation.parent_deadline_boottime_ns,
                boottime_ns=self._boottime_ns,
            )
            if control in selected:
                if _control_lifecycle_closed_v1(control):
                    return
                raise ContentTaskBrokerRuntimeFailure("content_task_broker_protocol_invalid")

    def _accept_parent_v1(
        self,
        listener: socket.socket,
        *,
        control: socket.socket,
    ) -> socket.socket | None:
        while True:
            selected = _select_until_deadline_v1(
                (control, listener),
                deadline_ns=self._operation.parent_deadline_boottime_ns,
                boottime_ns=self._boottime_ns,
            )
            if control in selected:
                if _control_lifecycle_closed_v1(control):
                    return None
                raise ContentTaskBrokerRuntimeFailure("content_task_broker_protocol_invalid")
            if listener in selected:
                connection, _address = listener.accept()
                connection.set_inheritable(False)
                return connection

    def _serve_parent_v1(
        self,
        connection: socket.socket,
        *,
        control: socket.socket,
    ) -> None:
        while True:
            selected = _select_until_deadline_v1(
                (control, connection),
                deadline_ns=self._operation.parent_deadline_boottime_ns,
                boottime_ns=self._boottime_ns,
            )
            if control in selected:
                if _control_lifecycle_closed_v1(control):
                    return
                raise ContentTaskBrokerRuntimeFailure("content_task_broker_protocol_invalid")
            if connection not in selected:
                continue
            descriptors: tuple[int, ...] = ()
            try:
                raw, descriptors = receive_seqpacket_v1(
                    connection,
                    maximum_payload_bytes=_CONTROL_MAXIMUM_BYTES,
                    maximum_descriptors=2,
                )
            except (OSError, PosixScmRightsError):
                return
            try:
                request = self._parse_request_v1(raw, descriptors=descriptors)
                action = _required_text_v1(request, "action")
                try:
                    response, response_descriptors = self._dispatch_v1(
                        action,
                        request,
                        descriptors=descriptors,
                    )
                except ContentTaskBrokerRuntimeFailure as error:
                    write_failure_location_v1(error)
                    response = self._failure_response_v1(request, error.failure_code)
                    response_descriptors = ()
                try:
                    send_seqpacket_v1(
                        connection,
                        canonical_json_bytes_v1(response),
                        descriptors=response_descriptors,
                        maximum_payload_bytes=_CONTROL_MAXIMUM_BYTES,
                    )
                finally:
                    _close_owned_descriptors_v1(response_descriptors)
                if response.get("outcome") == "failed":
                    return
            except (ContentTaskBrokerRuntimeFailure, KnowledgeContractError, PosixScmRightsError):
                return
            finally:
                _close_owned_descriptors_v1(descriptors)

    def _dispatch_v1(
        self,
        action: str,
        request: Mapping[str, object],
        *,
        descriptors: tuple[int, ...],
    ) -> tuple[Mapping[str, object], tuple[int, ...]]:
        response: Mapping[str, object]
        response_descriptors: tuple[int, ...]
        if action == "RESOLVE_OPERATION_AUTHORITY":
            digest = request["request_digest"]
            if not is_sha256_v1(digest):
                raise ContentTaskBrokerRuntimeFailure("content_task_broker_protocol_invalid")
            try:
                authority = self._authority.resolve(
                    operation_ref=self._operation.operation_ref, request_digest=digest,
                )
            except (OSError, RuntimeError, ValueError) as error:
                raise ContentTaskBrokerRuntimeFailure("content_task_broker_authority_unavailable") from error
            if authority is not None and not isinstance(authority, ManagementAccessContextV1):
                raise ContentTaskBrokerRuntimeFailure("content_task_broker_protocol_invalid")
            response, response_descriptors = {
                **self._success_base_v1(request),
                "authority": None if authority is None else authority.to_json_object(),
            }, ()
        elif action == "RECOGNIZE_PIXELS":
            active = self._active_parser
            if (
                active is None
                or request["task_ref"] != self._visual_task_ref
                or active.task_ref != request["task_ref"]
                or not self._raw_clean_digest
                or request["input_digest"] != self._raw_clean_digest
                or not is_sha256_v1(request["pixel_digest"])
                or type(request["describe"]) is not bool
                or type(request["pixel_sequence"]) is not int
                or request["pixel_sequence"] != self._pixel_sequence + 1
                or self._pixel_sequence >= MAX_VISUAL_UNITS
            ):
                raise ContentTaskBrokerRuntimeFailure("content_task_broker_protocol_invalid")
            self._require_request_lifecycle_v1(deadline_ns=active.launch_deadline_boottime_ns)
            self._pixel_sequence += 1
            reading = self._authority.recognize(
                descriptor=descriptors[0],
                pixel_digest=request["pixel_digest"],
                describe=request["describe"],
                deadline_ns=active.launch_deadline_boottime_ns,
            )
            response, response_descriptors = (
                {**self._success_base_v1(request), "reading": asdict(reading)},
                (),
            )
        elif action == "DOCUMENT_PARSER_OPEN":
            response, response_descriptors = self._open_parser_v1(request)
        elif action == "DOCUMENT_PARSER_FINISH":
            response, response_descriptors = self._finish_parser_v1(request), ()
        elif action == "SCAN_MALWARE":
            response, response_descriptors = (
                self._scan_malware_v1(request, descriptors=descriptors),
                (),
            )
            if request["scan_stage"] == "raw":
                self._raw_clean_digest = (
                    str(response["input_digest"]) if response["scan_outcome_code"] == "clean" else None
                )
        else:
            raise ContentTaskBrokerRuntimeFailure("content_task_broker_protocol_invalid")
        expected_fields = _SUCCESS_RESPONSE_FIELDS[action]
        if (
            set(response) != expected_fields
            or len(response_descriptors) != _SUCCESS_RESPONSE_DESCRIPTOR_COUNTS[action]
            or response.get("action") != action
            or response.get("operation_ref") != self._operation.operation_ref
            or response.get("sequence") != request.get("sequence")
            or response.get("outcome") != "succeeded"
            or response.get("failure_code") is not None
        ):
            _close_owned_descriptors_v1(response_descriptors)
            raise ContentTaskBrokerRuntimeFailure("content_task_broker_protocol_invalid")
        return response, response_descriptors

    def _parse_request_v1(
        self,
        raw: bytes,
        *,
        descriptors: tuple[int, ...],
    ) -> Mapping[str, object]:
        try:
            request = decode_canonical_json_object_v1(raw, field_name="content task broker request")
        except KnowledgeContractError as error:
            raise ContentTaskBrokerRuntimeFailure("content_task_broker_protocol_invalid") from error
        action = request.get("action")
        expected_fields = _REQUEST_FIELDS.get(action) if isinstance(action, str) else None
        expected_descriptors = _REQUEST_DESCRIPTOR_COUNTS.get(action) if isinstance(action, str) else None
        sequence_wire = request.get("sequence")
        try:
            sequence = parse_positive_uint64_decimal_v1(sequence_wire)
        except ValueError:
            raise ContentTaskBrokerRuntimeFailure("content_task_broker_protocol_invalid") from None
        if (
            expected_fields is None
            or set(request) != expected_fields
            or expected_descriptors is None
            or len(descriptors) != expected_descriptors
            or type(request.get("schema_version")) is not int
            or request.get("schema_version") != 1
            or request.get("operation_ref") != self._operation.operation_ref
            or sequence != self._sequence + 1
        ):
            raise ContentTaskBrokerRuntimeFailure("content_task_broker_protocol_invalid")
        self._sequence = sequence
        return request

    def _open_parser_v1(
        self,
        request: Mapping[str, object],
    ) -> tuple[Mapping[str, object], tuple[int, ...]]:
        if self._active_parser is not None:
            raise ContentTaskBrokerRuntimeFailure("content_task_broker_protocol_invalid")
        try:
            action = DocumentParserActionV1(_required_text_v1(request, "parser_action"))
        except ValueError as error:
            raise ContentTaskBrokerRuntimeFailure("content_task_broker_protocol_invalid") from error
        task_ref = _require_uuidv7_v1(self._task_ref_factory(), field_name="task_ref")
        if (
            task_ref == self._operation.operation_ref
            or task_ref in self._seen_task_refs
            or task_ref in self._seen_scan_refs
        ):
            raise ContentTaskBrokerRuntimeFailure("content_task_broker_protocol_invalid")
        self._seen_task_refs.add(task_ref)
        started_ns = _require_current_boottime_v1(self._boottime_ns())
        launch_deadline = _bounded_child_deadline_v1(
            started_ns=started_ns,
            parent_deadline_ns=self._operation.parent_deadline_boottime_ns,
            maximum_runtime_ns=_PARSER_DEADLINE_NS,
        )
        parser_root = self._root / _PARSER_ROOT_NAME
        self._ensure_directory_path_v1(
            parser_root,
            uid=_BROKER_UID,
            gid=IMPORT_BUILD_WORKER_GID_V1,
            mode=0o710,
        )
        task_directory = parser_root / task_ref
        socket_directory = task_directory / "socket"
        invocation_file = task_directory / "invocation.json"
        credential_file = task_directory / "credential"
        socket_path = socket_directory / DOCUMENT_PARSER_SOCKET_NAME_V1
        credential_descriptor: int | None = None
        launch_attempted = False
        child: ContentBrokerChildHandleV1 | None = None
        try:
            profile = self._locked_profile_v1()
            self._create_directory_path_v1(
                task_directory,
                uid=_BROKER_UID,
                gid=IMPORT_BUILD_WORKER_GID_V1,
                mode=0o710,
            )
            self._create_directory_path_v1(
                socket_directory,
                uid=DOCUMENT_PARSER_UID_V1,
                gid=IMPORT_BUILD_WORKER_GID_V1,
                mode=0o2710,
            )
            invocation = canonical_json_bytes_v1(
                {"action_code": action.value, "schema_version": 1, "task_ref": task_ref}
            )
            self._create_file_path_v1(
                invocation_file,
                invocation,
                uid=DOCUMENT_PARSER_UID_V1,
                gid=DOCUMENT_PARSER_GID_V1,
                mode=0o400,
            )
            credential = self._random_bytes(32)
            if not isinstance(credential, bytes) or len(credential) != 32:
                raise ContentTaskBrokerRuntimeFailure("content_task_broker_protocol_invalid")
            self._create_file_path_v1(
                credential_file,
                credential,
                uid=DOCUMENT_PARSER_UID_V1,
                gid=DOCUMENT_PARSER_GID_V1,
                mode=0o400,
            )
            launch_attempted = True
            child = self._host.launch_parser(
                ContentBrokerParserLaunchV1(
                    operation_ref=self._operation.operation_ref,
                    task_ref=task_ref,
                    action=action,
                    launch_deadline_boottime_ns=launch_deadline,
                    expected_image_manifest_digest=profile.docling_image_manifest_digest,
                    expected_parser_policy_digest=profile.docling_parser_policy_digest,
                    lifecycle_control_descriptor=self._lifecycle_control_descriptor_v1(),
                    parent_connection_descriptor=self._parent_connection_descriptor_v1(),
                    operation_root_descriptor=self._root_descriptor_v1(),
                    task_directory=task_directory,
                    socket_directory=socket_directory,
                    invocation_file=invocation_file,
                    credential_file=credential_file,
                    expected_socket=socket_path,
                )
            )
            _require_child_handle_v1(child, task_code="kb-parser-once", task_ref=task_ref)
            self._require_root_stable_v1()
            self._require_socket_path_v1(
                socket_path,
                uid=DOCUMENT_PARSER_UID_V1,
                gid=IMPORT_BUILD_WORKER_GID_V1,
                mode=0o660,
            )
            if (
                self._read_file_path_v1(
                    invocation_file,
                    uid=DOCUMENT_PARSER_UID_V1,
                    gid=DOCUMENT_PARSER_GID_V1,
                    mode=0o400,
                    maximum_bytes=len(invocation),
                )
                != invocation
            ):
                raise ContentTaskBrokerRuntimeFailure("content_task_broker_parser_not_ready")
            credential_descriptor = self._open_file_path_v1(
                credential_file,
                uid=DOCUMENT_PARSER_UID_V1,
                gid=DOCUMENT_PARSER_GID_V1,
                mode=0o400,
                maximum_bytes=32,
            )
            if _pread_all_v1(credential_descriptor, 32) != credential:
                raise ContentTaskBrokerRuntimeFailure("content_task_broker_parser_not_ready")
            self._pixel_sequence = 0
            self._visual_task_ref = task_ref if action is DocumentParserActionV1.DOCLING_PARSE else None
            self._active_parser = _OpenedParserV1(
                child=child,
                task_ref=task_ref,
                task_directory=task_directory,
                socket_directory=socket_directory,
                invocation_file=invocation_file,
                credential_file=credential_file,
                socket_path=socket_path,
                launch_deadline_boottime_ns=launch_deadline,
            )
            response = self._success_base_v1(request)
            response.update(
                {
                    "launch_deadline_boottime_ns": encode_positive_uint64_decimal_v1(launch_deadline),
                    "parser_socket_relative_path": f"{task_ref}/socket/{DOCUMENT_PARSER_SOCKET_NAME_V1}",
                    "task_ref": task_ref,
                }
            )
            transferred = credential_descriptor
            credential_descriptor = None
            return response, (transferred,)
        except (ContentTaskBrokerRuntimeFailure, _BrokerTerminationRequested):
            self._abort_parser_v1(
                _OpenedParserV1(
                    child=child or ContentBrokerChildHandleV1("0" * 64, "kb-parser-once", task_ref),
                    task_ref=task_ref,
                    task_directory=task_directory,
                    socket_directory=socket_directory,
                    invocation_file=invocation_file,
                    credential_file=credential_file,
                    socket_path=socket_path,
                    launch_deadline_boottime_ns=launch_deadline,
                ),
                require_host_abort=launch_attempted,
                expected_child=child,
            )
            raise
        except Exception as error:
            self._abort_parser_v1(
                _OpenedParserV1(
                    child=child or ContentBrokerChildHandleV1("0" * 64, "kb-parser-once", task_ref),
                    task_ref=task_ref,
                    task_directory=task_directory,
                    socket_directory=socket_directory,
                    invocation_file=invocation_file,
                    credential_file=credential_file,
                    socket_path=socket_path,
                    launch_deadline_boottime_ns=launch_deadline,
                ),
                require_host_abort=launch_attempted,
                expected_child=child,
            )
            raise ContentTaskBrokerRuntimeFailure("content_task_broker_child_failed") from error
        finally:
            if credential_descriptor is not None:
                _close_owned_descriptors_v1((credential_descriptor,))

    def _finish_parser_v1(self, request: Mapping[str, object]) -> Mapping[str, object]:
        active = self._active_parser
        task_ref = _required_text_v1(request, "task_ref")
        if active is None or task_ref != active.task_ref:
            raise ContentTaskBrokerRuntimeFailure("content_task_broker_protocol_invalid")
        debt = self._begin_parser_cleanup_v1(active, expected_child=None)
        try:
            exit_code = self._host.finish_parser(
                active.child,
                deadline_boottime_ns=active.launch_deadline_boottime_ns,
                lifecycle_control_descriptor=self._lifecycle_control_descriptor_v1(),
                parent_connection_descriptor=self._parent_connection_descriptor_v1(),
            )
            debt.gate.mark_confirmed()
            self._require_root_stable_v1()
            if type(exit_code) is not int or exit_code != 0:
                raise ContentTaskBrokerRuntimeFailure("content_task_broker_child_failed")
            self._complete_parser_cleanup_v1(debt)
        except (ContentTaskBrokerRuntimeFailure, _BrokerTerminationRequested):
            self._abort_parser_v1(
                active,
                require_host_abort=True,
                expected_child=None,
            )
            raise
        except Exception as error:
            self._abort_parser_v1(
                active,
                require_host_abort=True,
                expected_child=None,
            )
            raise ContentTaskBrokerRuntimeFailure("content_task_broker_cleanup_failed") from error
        response = self._success_base_v1(request)
        response.update({"child_exit_code": 0, "cleanup_completed": True, "task_ref": task_ref})
        return response

    def _scan_malware_v1(
        self,
        request: Mapping[str, object],
        *,
        descriptors: tuple[int, ...],
    ) -> Mapping[str, object]:
        if self._active_parser is not None:
            raise ContentTaskBrokerRuntimeFailure("content_task_broker_protocol_invalid")
        if len(descriptors) != 2 or descriptors[0] == descriptors[1]:
            raise ContentTaskBrokerRuntimeFailure("content_task_broker_descriptor_contract_invalid")
        scan_ref = _require_uuidv7_v1(_required_text_v1(request, "scan_ref"), field_name="scan_ref")
        if (
            scan_ref == self._operation.operation_ref
            or scan_ref in self._seen_scan_refs
            or scan_ref in self._seen_task_refs
        ):
            raise ContentTaskBrokerRuntimeFailure("content_task_broker_protocol_invalid")
        try:
            stage = MalwareScanStageV1(_required_text_v1(request, "scan_stage"))
        except ValueError as error:
            raise ContentTaskBrokerRuntimeFailure("content_task_broker_protocol_invalid") from error
        self._seen_scan_refs.add(scan_ref)
        scan_started_ns = _require_current_boottime_v1(self._boottime_ns())
        scan_deadline = _bounded_child_deadline_v1(
            started_ns=scan_started_ns,
            parent_deadline_ns=self._operation.parent_deadline_boottime_ns,
            maximum_runtime_ns=_SCANNER_DEADLINE_NS,
        )
        lifecycle_check = partial(
            self._require_request_lifecycle_v1,
            deadline_ns=scan_deadline,
        )
        maximum = _RAW_MAXIMUM_BYTES if stage is MalwareScanStageV1.RAW else _CANONICAL_MAXIMUM_BYTES
        stable_input = _require_scan_input_v1(
            descriptors[0],
            stage=stage,
            maximum_bytes=maximum,
            lifecycle_check=lifecycle_check,
        )
        observation = self._require_time_observation_v1(
            descriptors[1],
            scan_ref=scan_ref,
            sequence=self._sequence,
        )
        if (
            stable_input.snapshot.st_dev == observation.snapshot.st_dev
            and stable_input.snapshot.st_ino == observation.snapshot.st_ino
        ):
            raise ContentTaskBrokerRuntimeFailure("content_task_broker_descriptor_contract_invalid")
        snapshot = self._signature_snapshot_v1()
        # 固定资产不按库龄失效；仍拒绝来源日期晚于本次权威扫描观察。
        if snapshot.signature_build_at > observation.observed_at:
            raise ContentTaskBrokerRuntimeFailure("content_task_broker_signature_snapshot_invalid")
        _require_available_capacity_v1(
            self._root,
            required_bytes=_CANONICAL_MAXIMUM_BYTES + _CAPACITY_METADATA_BYTES,
            root_descriptor=self._root_descriptor_v1(),
        )
        lifecycle_check()
        scan_root = self._root / _MALWARE_ROOT_NAME
        self._ensure_directory_path_v1(
            scan_root,
            uid=_BROKER_UID,
            gid=_BROKER_GID,
            mode=0o700,
        )
        scan_directory = scan_root / scan_ref
        staged_input = scan_directory / "input"
        staged_snapshot: os.stat_result | None = None
        cleanup_debt = self._begin_scan_cleanup_v1(
            staged_input=staged_input,
            scan_directory=scan_directory,
        )
        try:
            self._create_directory_path_v1(
                scan_directory,
                uid=_BROKER_UID,
                gid=_BROKER_GID,
                mode=0o700,
            )
            staged_snapshot = _copy_descriptor_to_staged_file_v1(
                stable_input,
                staged_input,
                uid=CLAMAV_SCANNER_UID_V1,
                gid=CLAMAV_SCANNER_GID_V1,
                maximum_bytes=maximum,
                root_descriptor=self._root_descriptor_v1(),
                relative_path=self._relative_path_v1(staged_input),
                lifecycle_check=lifecycle_check,
            )
            execution = self._host.scan_malware(
                ContentBrokerMalwareLaunchV1(
                    operation_ref=self._operation.operation_ref,
                    scan_ref=scan_ref,
                    stage=stage,
                    lifecycle_control_descriptor=self._lifecycle_control_descriptor_v1(),
                    parent_connection_descriptor=self._parent_connection_descriptor_v1(),
                    operation_root_descriptor=self._root_descriptor_v1(),
                    staged_input=staged_input,
                    expected_input_digest=stable_input.digest,
                    expected_input_size_bytes=stable_input.size_bytes,
                    expected_scanner_identity_digest=snapshot.scanner_identity_digest,
                    expected_signature_snapshot_identity_digest=(snapshot.signature_snapshot_identity_digest),
                    deadline_boottime_ns=scan_deadline,
                )
            )
            cleanup_debt.gate.mark_confirmed()
            lifecycle_check()
            self._require_root_stable_v1()
            self._require_malware_execution_v1(
                execution,
                scan_ref=scan_ref,
                stable_input=stable_input,
                staged_input=staged_input,
                staged_snapshot=staged_snapshot,
                snapshot=snapshot,
                lifecycle_check=lifecycle_check,
            )
            _require_descriptor_unchanged_v1(stable_input.descriptor, stable_input.snapshot)
            _require_descriptor_unchanged_v1(observation.descriptor, observation.snapshot)
            record, record_digest, expires_at = self._publish_scan_record_v1(
                scan_ref=scan_ref,
                snapshot=snapshot,
                execution=execution,
                observation=observation,
            )
            del record
            operation_signature_digest = self._operation_signature_digest
            if not is_sha256_v1(operation_signature_digest):
                raise ContentTaskBrokerRuntimeFailure("content_task_broker_signature_snapshot_invalid")
            response = self._success_base_v1(request)
            response.update(
                {
                    "binding_verification_record_digest": record_digest,
                    "input_digest": stable_input.digest,
                    "input_size_bytes": stable_input.size_bytes,
                    "malware_signature_operation_identity_digest": operation_signature_digest,
                    "scan_outcome_code": execution.outcome.value,
                    "scan_ref": scan_ref,
                    "scan_stage": stage.value,
                    "scanner_identity_digest": snapshot.scanner_identity_digest,
                    "signature_build_at": _canonical_utc_v1(snapshot.signature_build_at),
                    "signature_file_inventory_digest": snapshot.signature_file_inventory_digest,
                    "single_postgresql_observed_at": observation.observed_at_text,
                    "verification_record_expires_at": _canonical_utc_v1(expires_at),
                }
            )
            return response
        except (ContentTaskBrokerRuntimeFailure, _BrokerTerminationRequested):
            try:
                cleanup_debt.gate.confirm(lambda: self._host.abort_active_child(expected=None))
            except Exception:
                raise ContentTaskBrokerRuntimeFailure("content_task_broker_cleanup_failed") from None
            raise
        except Exception as error:
            try:
                cleanup_debt.gate.confirm(lambda: self._host.abort_active_child(expected=None))
            except Exception:
                raise ContentTaskBrokerRuntimeFailure("content_task_broker_cleanup_failed") from None
            raise ContentTaskBrokerRuntimeFailure("content_task_broker_child_failed") from error
        finally:
            if cleanup_debt.gate.absence_confirmed:
                self._complete_scan_cleanup_v1(cleanup_debt)

    def _signature_snapshot_v1(self) -> ContentBrokerSignatureSnapshotV1:
        if self._signature_snapshot is not None:
            return self._signature_snapshot
        try:
            self._require_root_stable_v1()
            snapshot = self._host.initialize_signature_snapshot(
                operation_ref=self._operation.operation_ref,
                operation_directory=self._root,
                operation_root_descriptor=self._root_descriptor_v1(),
                lifecycle_control_descriptor=self._lifecycle_control_descriptor_v1(),
                parent_connection_descriptor=self._parent_connection_descriptor_v1(),
                deadline_boottime_ns=self._operation.parent_deadline_boottime_ns,
            )
            self._require_root_stable_v1()
            projection = _require_signature_snapshot_v1(snapshot)
            _require_snapshot_matches_profile_v1(snapshot, self._locked_profile_v1())
        except ContentTaskBrokerRuntimeFailure:
            raise
        except Exception as error:
            raise ContentTaskBrokerRuntimeFailure("content_task_broker_signature_snapshot_invalid") from error
        self._signature_snapshot = snapshot
        self._operation_signature_digest = _digest_bytes_v1(canonical_json_bytes_v1(projection))
        return snapshot

    def _load_locked_profile_v1(self) -> ContentBrokerLockedProfileV1:
        try:
            profile = self._host.load_locked_profile(
                operation_ref=self._operation.operation_ref,
                operation_root_descriptor=self._root_descriptor_v1(),
                deadline_boottime_ns=self._operation.parent_deadline_boottime_ns,
                lifecycle_control_descriptor=self._lifecycle_control_descriptor_v1(),
            )
            _require_locked_profile_v1(profile)
            self._require_root_stable_v1()
            return profile
        except ContentTaskBrokerRuntimeFailure:
            raise
        except Exception as error:
            raise ContentTaskBrokerRuntimeFailure("content_task_broker_protocol_invalid") from error

    def _locked_profile_v1(self) -> ContentBrokerLockedProfileV1:
        profile = self._locked_profile
        if profile is None:
            raise ContentTaskBrokerRuntimeFailure("content_task_broker_protocol_invalid")
        return profile

    def _require_time_observation_v1(
        self,
        descriptor: int,
        *,
        scan_ref: str,
        sequence: int,
    ) -> _TimeObservationV1:
        try:
            snapshot, raw = _read_sealed_memfd_v1(
                descriptor,
                maximum_bytes=_OBSERVATION_MAXIMUM_BYTES,
                read_only_required=True,
            )
        except ContentTaskBrokerRuntimeFailure as error:
            raise ContentTaskBrokerRuntimeFailure("content_task_broker_time_observation_invalid") from error
        try:
            document = decode_canonical_json_object_v1(raw, field_name="malware scan time observation")
        except KnowledgeContractError as error:
            raise ContentTaskBrokerRuntimeFailure("content_task_broker_time_observation_invalid") from error
        observed_at_text = document.get("single_postgresql_observed_at")
        if (
            set(document) != _OBSERVATION_FIELDS
            or type(document.get("schema_version")) is not int
            or document.get("schema_version") != 1
            or document.get("database_role_id") != "kb_import_build_service"
            or document.get("query_code") != "postgresql_clock_timestamp_single_value_v1"
            or document.get("operation_ref") != self._operation.operation_ref
            or document.get("scan_ref") != scan_ref
            or _parse_wire_uint64_v1(
                document.get("sequence"),
                failure_code="content_task_broker_time_observation_invalid",
            )
            != sequence
            or not isinstance(observed_at_text, str)
        ):
            raise ContentTaskBrokerRuntimeFailure("content_task_broker_time_observation_invalid")
        observed_at = _parse_canonical_utc_v1(observed_at_text)
        digest = _digest_bytes_v1(raw)
        inode = (snapshot.st_dev, snapshot.st_ino)
        if inode in self._seen_observation_inodes or digest in self._seen_observation_digests:
            raise ContentTaskBrokerRuntimeFailure("content_task_broker_time_observation_invalid")
        self._seen_observation_inodes.add(inode)
        self._seen_observation_digests.add(digest)
        return _TimeObservationV1(
            descriptor=descriptor,
            snapshot=snapshot,
            digest=digest,
            observed_at=observed_at,
            observed_at_text=observed_at_text,
        )

    def _require_malware_execution_v1(
        self,
        execution: ContentBrokerMalwareExecutionV1,
        *,
        scan_ref: str,
        stable_input: _StableInputV1,
        staged_input: Path,
        staged_snapshot: os.stat_result,
        snapshot: ContentBrokerSignatureSnapshotV1,
        lifecycle_check: Callable[[], None],
    ) -> None:
        if not isinstance(execution, ContentBrokerMalwareExecutionV1):
            raise ContentTaskBrokerRuntimeFailure("content_task_broker_child_failed")
        _require_child_handle_v1(execution.child, task_code="kb-clamav-once", task_ref=scan_ref)
        if not isinstance(execution.outcome, ContentBrokerMalwareOutcomeV1):
            raise ContentTaskBrokerRuntimeFailure("content_task_broker_child_failed")
        expected_exit = 0 if execution.outcome is ContentBrokerMalwareOutcomeV1.CLEAN else 1
        if (
            type(execution.exit_code) is not int
            or execution.exit_code != expected_exit
            or type(execution.input_size_bytes) is not int
            or execution.input_size_bytes != stable_input.size_bytes
            or not hmac.compare_digest(execution.input_digest, stable_input.digest)
            or not hmac.compare_digest(
                execution.signature_root_identity_digest,
                snapshot.signature_snapshot_identity_digest,
            )
            or not is_sha256_v1(execution.container_mount_execution_digest)
        ):
            raise ContentTaskBrokerRuntimeFailure("content_task_broker_child_failed")
        current = os.lstat(staged_input)
        if not same_file_snapshot_v1(staged_snapshot, current):
            raise ContentTaskBrokerRuntimeFailure("content_task_broker_descriptor_contract_invalid")
        staged_descriptor = self._open_file_path_v1(
            staged_input,
            uid=CLAMAV_SCANNER_UID_V1,
            gid=CLAMAV_SCANNER_GID_V1,
            mode=0o400,
            maximum_bytes=stable_input.size_bytes,
        )
        try:
            staged_digest = _digest_descriptor_v1(
                staged_descriptor,
                stable_input.size_bytes,
                lifecycle_check=lifecycle_check,
            )
        finally:
            os.close(staged_descriptor)
        if not hmac.compare_digest(staged_digest, stable_input.digest):
            raise ContentTaskBrokerRuntimeFailure("content_task_broker_descriptor_contract_invalid")

    def _publish_scan_record_v1(
        self,
        *,
        scan_ref: str,
        snapshot: ContentBrokerSignatureSnapshotV1,
        execution: ContentBrokerMalwareExecutionV1,
        observation: _TimeObservationV1,
    ) -> tuple[Mapping[str, object], str, datetime]:
        evidence = {
            "official_signature_verification_result": _SCANNER_VERIFICATION_RESULT,
            "read_only_mount_identity": {
                "container_mount_execution_digest": execution.container_mount_execution_digest,
                "mount_target": "/var/lib/clamav",
                "read_only": True,
                "signature_root_identity_digest": execution.signature_root_identity_digest,
            },
            "signature_build_at": _canonical_utc_v1(snapshot.signature_build_at),
            "signature_file_inventory_digest": snapshot.signature_file_inventory_digest,
            "signature_file_sha256s": [
                {"relative_path": item.relative_path, "sha256": item.sha256} for item in snapshot.signature_files
            ],
            "single_postgresql_observed_at": observation.observed_at_text,
        }
        body: dict[str, object] = {
            "schema_version": 1,
            "binding_id": _SCANNER_BINDING_ID,
            "candidate_lock_digest": snapshot.candidate_lock_digest,
            "version_manifest_digest": snapshot.version_manifest_digest,
            "resolved_input_digest": snapshot.resolved_input_digest,
            "procedure_id": _SCANNER_PROCEDURE_ID,
            "verifier_identity_digest": snapshot.verifier_identity_digest,
            "evidence": evidence,
            "checked_at": observation.observed_at_text,
            "outcome": _SCANNER_OUTCOME,
        }
        record_digest = _digest_bytes_v1(canonical_json_bytes_v1(body))
        if record_digest in self._seen_binding_digests:
            raise ContentTaskBrokerRuntimeFailure("content_task_broker_signature_snapshot_invalid")
        record = {**body, "record_digest": record_digest}
        binding_root = self._root / _BINDING_ROOT_NAME
        self._ensure_directory_path_v1(
            binding_root,
            uid=_BROKER_UID,
            gid=_BROKER_GID,
            mode=0o700,
        )
        target = binding_root / f"clamav-signature-bundle-{scan_ref}.json"
        record_bytes = canonical_json_bytes_v1(record)
        try:
            _publish_exact_file_v1(
                target,
                record_bytes,
                uid=_BROKER_UID,
                gid=_BROKER_GID,
                mode=0o440,
                root_descriptor=self._root_descriptor_v1(),
                relative_path=self._relative_path_v1(target),
            )
            self._binding_records.append(target)
            if (
                _read_exact_path_v1(
                    target,
                    maximum_bytes=_CONTROL_MAXIMUM_BYTES,
                    root_descriptor=self._root_descriptor_v1(),
                    relative_path=self._relative_path_v1(target),
                )
                != record_bytes
            ):
                raise ContentTaskBrokerRuntimeFailure("content_task_broker_signature_snapshot_invalid")
        except BaseException:
            self._unlink_path_v1(target)
            raise
        self._seen_binding_digests.add(record_digest)
        expires_at = observation.observed_at + timedelta(seconds=_BINDING_TTL_SECONDS)
        return record, record_digest, expires_at

    def _receive_and_ack_parent_identity_v1(
        self,
        control: socket.socket,
        *,
        listener: socket.socket,
    ) -> ContentBrokerParentIdentityV1:
        _require_seqpacket_socket_v1(control)
        _require_peer_identity_v1(control, uid=_BROKER_UID, gid=_BROKER_GID)
        _configure_deadline_v1(
            control,
            deadline_ns=self._operation.parent_deadline_boottime_ns,
            boottime_ns=self._boottime_ns,
        )
        try:
            raw, descriptors = receive_seqpacket_v1(
                control,
                maximum_payload_bytes=_CONTROL_MAXIMUM_BYTES,
                maximum_descriptors=0,
            )
        except TimeoutError as error:
            raise ContentTaskBrokerRuntimeFailure("content_task_broker_deadline_exhausted") from error
        except (OSError, PosixScmRightsError) as error:
            raise ContentTaskBrokerRuntimeFailure("content_task_broker_peer_invalid") from error
        try:
            if descriptors:
                raise ContentTaskBrokerRuntimeFailure("content_task_broker_peer_invalid")
            parent = _parse_parent_identity_v1(raw, operation=self._operation)
            try:
                self._host.verify_parent_launch(
                    parent,
                    deadline_boottime_ns=self._operation.parent_deadline_boottime_ns,
                    lifecycle_control_descriptor=self._lifecycle_control_descriptor_v1(),
                )
            except Exception as error:
                raise ContentTaskBrokerRuntimeFailure("content_task_broker_peer_invalid") from error
            ack = {
                "acknowledged": True,
                "operation_ref": parent.operation_ref,
                "operation_identity_digest": parent.operation_identity_digest,
                "parent_container_id": parent.parent_container_id,
                "parent_image_manifest_digest": parent.parent_image_manifest_digest,
                "parent_service_code": parent.parent_service_code,
                "schema_version": 1,
            }
            if set(ack) != _PARENT_ACK_FIELDS:
                raise ContentTaskBrokerRuntimeFailure("content_task_broker_protocol_invalid")
            listener.listen(1)
            send_seqpacket_v1(
                control,
                canonical_json_bytes_v1(ack),
                maximum_payload_bytes=_CONTROL_MAXIMUM_BYTES,
            )
            return parent
        finally:
            _close_owned_descriptors_v1(descriptors)

    def _success_base_v1(self, request: Mapping[str, object]) -> dict[str, object]:
        return {
            "action": request["action"],
            "failure_code": None,
            "operation_ref": self._operation.operation_ref,
            "outcome": "succeeded",
            "schema_version": 1,
            "sequence": request["sequence"],
        }

    def _failure_response_v1(
        self,
        request: Mapping[str, object],
        failure_code: str,
    ) -> Mapping[str, object]:
        if failure_code not in _STABLE_FAILURE_CODES:
            failure_code = "content_task_broker_protocol_invalid"
        response = {
            "action": request["action"],
            "failure_code": failure_code,
            "operation_ref": self._operation.operation_ref,
            "outcome": "failed",
            "schema_version": 1,
            "sequence": request["sequence"],
        }
        if set(response) != _FAILURE_RESPONSE_FIELDS:
            raise ContentTaskBrokerRuntimeFailure("content_task_broker_protocol_invalid")
        return response

    def _relative_path_v1(self, path: Path) -> str:
        try:
            relative = path.relative_to(self._root).as_posix()
        except ValueError as error:
            raise ContentTaskBrokerRuntimeFailure("content_task_broker_protocol_invalid") from error
        _require_canonical_relative_path_v1(relative)
        return relative

    def _root_descriptor_v1(self) -> int:
        descriptor = self._root_descriptor
        if descriptor is None:
            raise ContentTaskBrokerRuntimeFailure("content_task_broker_protocol_invalid")
        self._require_root_stable_v1()
        return descriptor

    def _lifecycle_control_descriptor_v1(self) -> int:
        descriptor = self._lifecycle_control_descriptor
        if descriptor is None or descriptor < 0:
            raise ContentTaskBrokerRuntimeFailure("content_task_broker_protocol_invalid")
        return descriptor

    def _parent_connection_descriptor_v1(self) -> int:
        descriptor = self._parent_connection_descriptor
        if descriptor is None or descriptor < 0:
            raise ContentTaskBrokerRuntimeFailure("content_task_broker_protocol_invalid")
        return descriptor

    def _require_request_lifecycle_v1(self, *, deadline_ns: int) -> None:
        """在每个大文件块边界核对绝对截止时间和两条父生命周期连接。"""

        _require_request_lifecycle_v1(
            deadline_ns=deadline_ns,
            boottime_ns=self._boottime_ns,
            lifecycle_control_descriptor=self._lifecycle_control_descriptor_v1(),
            parent_connection_descriptor=self._parent_connection_descriptor_v1(),
        )

    def _ensure_directory_path_v1(self, path: Path, *, uid: int, gid: int, mode: int) -> None:
        _ensure_directory_v1(
            path,
            uid=uid,
            gid=gid,
            mode=mode,
            root_descriptor=self._root_descriptor_v1(),
            relative_path=self._relative_path_v1(path),
        )
        self._require_root_stable_v1()

    def _create_directory_path_v1(self, path: Path, *, uid: int, gid: int, mode: int) -> None:
        _create_directory_v1(
            path,
            uid=uid,
            gid=gid,
            mode=mode,
            root_descriptor=self._root_descriptor_v1(),
            relative_path=self._relative_path_v1(path),
        )
        self._require_root_stable_v1()

    def _create_file_path_v1(
        self,
        path: Path,
        raw: bytes,
        *,
        uid: int,
        gid: int,
        mode: int,
    ) -> None:
        _create_exact_file_v1(
            path,
            raw,
            uid=uid,
            gid=gid,
            mode=mode,
            root_descriptor=self._root_descriptor_v1(),
            relative_path=self._relative_path_v1(path),
        )
        self._require_root_stable_v1()

    def _read_file_path_v1(
        self,
        path: Path,
        *,
        uid: int,
        gid: int,
        mode: int,
        maximum_bytes: int,
    ) -> bytes:
        return _read_exact_owned_file_v1(
            path,
            uid=uid,
            gid=gid,
            mode=mode,
            maximum_bytes=maximum_bytes,
            root_descriptor=self._root_descriptor_v1(),
            relative_path=self._relative_path_v1(path),
        )

    def _open_file_path_v1(
        self,
        path: Path,
        *,
        uid: int,
        gid: int,
        mode: int,
        maximum_bytes: int,
    ) -> int:
        return _open_stable_read_only_v1(
            path,
            uid=uid,
            gid=gid,
            mode=mode,
            maximum_bytes=maximum_bytes,
            root_descriptor=self._root_descriptor_v1(),
            relative_path=self._relative_path_v1(path),
        )

    def _require_socket_path_v1(self, path: Path, *, uid: int, gid: int, mode: int) -> None:
        _require_socket_path_v1(
            path,
            uid=uid,
            gid=gid,
            mode=mode,
            root_descriptor=self._root_descriptor_v1(),
            relative_path=self._relative_path_v1(path),
        )

    def _unlink_path_v1(self, path: Path) -> None:
        _unlink_if_present_v1(
            path,
            root_descriptor=self._root_descriptor_v1(),
            relative_path=self._relative_path_v1(path),
        )
        self._require_root_stable_v1()

    def _rmdir_path_v1(self, path: Path) -> None:
        _rmdir_if_present_v1(
            path,
            root_descriptor=self._root_descriptor_v1(),
            relative_path=self._relative_path_v1(path),
        )
        self._require_root_stable_v1()

    def _require_root_stable_v1(self) -> None:
        descriptor = self._root_descriptor
        expected = self._root_identity
        if descriptor is None or expected is None:
            raise ContentTaskBrokerRuntimeFailure("content_task_broker_protocol_invalid")
        try:
            opened = os.fstat(descriptor)
            named = os.lstat(self._root)
        except OSError as error:
            raise ContentTaskBrokerRuntimeFailure("content_task_broker_operation_identity_changed") from error
        if not _same_directory_anchor_v1(expected, opened) or not os.path.samestat(opened, named):
            raise ContentTaskBrokerRuntimeFailure("content_task_broker_operation_identity_changed")

    def _require_operation_members_clean_v1(self) -> None:
        descriptor = self._root_descriptor_v1()
        try:
            members = os.listdir(descriptor)
        except OSError as error:
            raise ContentTaskBrokerRuntimeFailure("content_task_broker_cleanup_failed") from error
        if members != [_OPERATION_IDENTITY_NAME]:
            raise ContentTaskBrokerRuntimeFailure("content_task_broker_cleanup_failed")

    def _bind_listener_v1(self) -> socket.socket:
        socket_path = self._root / _BROKER_SOCKET_NAME
        root_descriptor = self._root_descriptor_v1()
        relative_path = self._relative_path_v1(socket_path)
        _require_absent_v1(
            socket_path,
            root_descriptor=root_descriptor,
            relative_path=relative_path,
        )
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        listener.set_inheritable(False)
        current_directory = os.open(
            ".",
            os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW,
        )
        try:
            os.fchdir(root_descriptor)
            listener.bind(relative_path)
            os.fchdir(current_directory)
            os.chown(
                relative_path,
                _BROKER_UID,
                IMPORT_BUILD_WORKER_GID_V1,
                dir_fd=root_descriptor,
            )
            os.chmod(
                relative_path,
                0o660,
                dir_fd=root_descriptor,
            )
            self._require_socket_path_v1(
                socket_path,
                uid=_BROKER_UID,
                gid=IMPORT_BUILD_WORKER_GID_V1,
                mode=0o660,
            )
            return listener
        except BaseException:
            with suppress(OSError):
                os.fchdir(current_directory)
            listener.close()
            self._unlink_path_v1(socket_path)
            raise
        finally:
            os.close(current_directory)

    def _require_operation_directory_v1(self) -> None:
        if self._root_descriptor is not None:
            raise ContentTaskBrokerRuntimeFailure("content_task_broker_protocol_invalid")
        descriptor, opened = _open_operation_directory_descriptor_v1(
            self._root,
            operation_ref=self._operation.operation_ref,
        )
        self._root_descriptor = descriptor
        self._root_identity = opened

    def _require_operation_identity_file_v1(self) -> None:
        descriptor = self._operation_identity_owner.require()
        root_identity = self._root_identity
        if root_identity is None:
            raise ContentTaskBrokerRuntimeFailure("content_task_broker_operation_identity_changed")
        try:
            _require_operation_identity_descriptor_v1(
                descriptor,
                operation=self._operation,
                operation_directory=self._root,
                root_descriptor=self._root_descriptor_v1(),
                root_identity=root_identity,
            )
        except (ContentTaskBrokerRuntimeFailure, OSError) as error:
            raise ContentTaskBrokerRuntimeFailure("content_task_broker_operation_identity_changed") from error

    def _cleanup_parser_files_v1(self, active: _OpenedParserV1) -> None:
        failures: list[BaseException] = []
        for callback in (
            partial(self._unlink_path_v1, active.socket_path),
            partial(self._unlink_path_v1, active.socket_directory / DOCUMENT_PARSER_PENDING_SOCKET_NAME_V1),
            partial(self._unlink_path_v1, active.credential_file),
            partial(self._unlink_path_v1, active.invocation_file),
            partial(self._rmdir_path_v1, active.socket_directory),
            partial(self._rmdir_path_v1, active.task_directory),
        ):
            try:
                callback()
            except BaseException as error:
                failures.append(error)
        if failures:
            raise ContentTaskBrokerRuntimeFailure("content_task_broker_cleanup_failed") from failures[0]

    def _begin_parser_cleanup_v1(
        self,
        active: _OpenedParserV1,
        *,
        expected_child: ContentBrokerChildHandleV1 | None,
    ) -> _ParserCleanupDebtV1:
        current = self._parser_cleanup_debt
        if current is not None:
            if current.active != active or current.expected_child != expected_child:
                raise ContentTaskBrokerRuntimeFailure("content_task_broker_cleanup_failed")
            return current
        debt = _ParserCleanupDebtV1(active=active, expected_child=expected_child)
        self._parser_cleanup_debt = debt
        return debt

    def _complete_parser_cleanup_v1(self, debt: _ParserCleanupDebtV1) -> None:
        if self._parser_cleanup_debt is not debt:
            raise ContentTaskBrokerRuntimeFailure("content_task_broker_cleanup_failed")
        debt.gate.destroy(lambda: self._cleanup_parser_files_v1(debt.active))
        self._parser_cleanup_debt = None
        if self._active_parser is debt.active:
            self._active_parser = None

    def _begin_scan_cleanup_v1(
        self,
        *,
        staged_input: Path,
        scan_directory: Path,
    ) -> _ScanCleanupDebtV1:
        current = self._scan_cleanup_debt
        if current is not None:
            if current.staged_input != staged_input or current.scan_directory != scan_directory:
                raise ContentTaskBrokerRuntimeFailure("content_task_broker_cleanup_failed")
            return current
        debt = _ScanCleanupDebtV1(staged_input=staged_input, scan_directory=scan_directory)
        self._scan_cleanup_debt = debt
        return debt

    def _complete_scan_cleanup_v1(self, debt: _ScanCleanupDebtV1) -> None:
        if self._scan_cleanup_debt is not debt:
            raise ContentTaskBrokerRuntimeFailure("content_task_broker_cleanup_failed")
        debt.gate.destroy(
            lambda: self._cleanup_scan_directory_v1(
                staged_input=debt.staged_input,
                scan_directory=debt.scan_directory,
            )
        )
        self._scan_cleanup_debt = None

    def _cleanup_scan_directory_v1(self, *, staged_input: Path, scan_directory: Path) -> None:
        """精确回收单次扫描目录，即使目录初始化只完成了一部分。"""

        failures: list[BaseException] = []
        for callback in (
            partial(self._unlink_path_v1, staged_input),
            partial(self._rmdir_path_v1, scan_directory),
        ):
            try:
                callback()
            except BaseException as error:
                failures.append(error)
        if failures:
            raise ContentTaskBrokerRuntimeFailure("content_task_broker_cleanup_failed") from failures[0]

    def _abort_parser_v1(
        self,
        active: _OpenedParserV1,
        *,
        require_host_abort: bool,
        expected_child: ContentBrokerChildHandleV1 | None,
    ) -> None:
        debt = self._begin_parser_cleanup_v1(active, expected_child=expected_child)
        if require_host_abort:
            try:
                debt.gate.confirm(lambda: self._host.abort_active_child(expected=debt.expected_child))
            except Exception as error:
                raise ContentTaskBrokerRuntimeFailure("content_task_broker_cleanup_failed") from error
        else:
            debt.gate.mark_confirmed()
        self._complete_parser_cleanup_v1(debt)

    def _shutdown_v1(self) -> None:
        failures: list[BaseException] = []

        def attempt(callback: Callable[[], None]) -> None:
            try:
                callback()
            except BaseException as error:
                failures.append(error)

        listener = self._listener
        self._listener = None
        if listener is not None:
            attempt(listener.close)
        if self._root_descriptor is not None:
            attempt(lambda: self._unlink_path_v1(self._root / _BROKER_SOCKET_NAME))
        active = self._active_parser
        parser_debt = self._parser_cleanup_debt
        scan_debt = self._scan_cleanup_debt
        child_cleanup_completed = True
        if parser_debt is not None:
            try:
                self._abort_parser_v1(
                    parser_debt.active,
                    require_host_abort=True,
                    expected_child=parser_debt.expected_child,
                )
            except BaseException as error:
                failures.append(error)
                child_cleanup_completed = False
        elif active is not None:
            try:
                self._abort_parser_v1(
                    active,
                    require_host_abort=True,
                    expected_child=active.child,
                )
            except BaseException as error:
                failures.append(error)
                child_cleanup_completed = False
        else:
            try:
                if scan_debt is None:
                    self._host.abort_active_child(expected=None)
                else:
                    scan_debt.gate.confirm(lambda: self._host.abort_active_child(expected=None))
                    self._complete_scan_cleanup_v1(scan_debt)
            except BaseException as error:
                failures.append(error)
                child_cleanup_completed = False
        if child_cleanup_completed:
            for record in reversed(self._binding_records):
                if self._root_descriptor is not None:
                    attempt(partial(self._unlink_path_v1, record))
        operation_cleanup_completed = child_cleanup_completed
        if self._root_descriptor is not None and child_cleanup_completed:
            attempt(lambda: self._rmdir_path_v1(self._root / _BINDING_ROOT_NAME))
            attempt(lambda: self._rmdir_path_v1(self._root / _MALWARE_ROOT_NAME))
            attempt(lambda: self._rmdir_path_v1(self._root / _PARSER_ROOT_NAME))
            try:
                self._host.cleanup_operation(
                    operation_ref=self._operation.operation_ref,
                    operation_directory=self._root,
                    operation_root_descriptor=self._root_descriptor_v1(),
                )
            except BaseException as error:
                failures.append(error)
                operation_cleanup_completed = False
        if self._root_descriptor is not None and operation_cleanup_completed:
            attempt(
                lambda: self._rmdir_path_v1(
                    self._root / CONTENT_TASK_BROKER_NESTED_OWNER_DIRECTORY_V1,
                )
            )
            attempt(self._require_root_stable_v1)
            attempt(self._require_operation_members_clean_v1)
            root_descriptor = self._root_descriptor
            self._root_descriptor = None
            self._root_identity = None
            if root_descriptor is not None:
                attempt(partial(os.close, root_descriptor))
        # operation identity 的独占锁是崩溃恢复唯一存活证明，必须晚于全部
        # 子资源、目录闭集与根锚点清理才释放。
        attempt(self._operation_identity_owner.close)
        if failures:
            raise ContentTaskBrokerRuntimeFailure("content_task_broker_cleanup_failed") from failures[0]


def _resolve_operation_directory_from_cwd_v1(operation_ref: str) -> Path:
    """只接受 launcher 预选并作为 fresh-exec cwd 交付的受管操作目录。"""

    try:
        selected = Path.cwd()
    except OSError as error:
        raise ContentTaskBrokerRuntimeFailure("content_task_broker_protocol_invalid") from error
    if (
        not selected.is_absolute()
        or selected != Path(os.path.normpath(os.fspath(selected)))
        or not _is_managed_operation_directory_shape_v1(
            PurePosixPath(selected.as_posix()),
            operation_ref=operation_ref,
        )
    ):
        raise ContentTaskBrokerRuntimeFailure("content_task_broker_protocol_invalid")

    managed_root = selected.parent
    controlled_directories = [managed_root]
    if managed_root != _PRODUCTION_RUNTIME_ROOT:
        test_run_root = managed_root.parents[2]
        controlled_directories = [
            test_run_root,
            test_run_root / "runtime",
            test_run_root / "runtime" / "lyraflock-kb",
            managed_root,
        ]
        # cwd 与继承的操作身份 FD 来自已批准父 launcher；结构检查不授予自行选择目录的权限。
        approved_root = test_run_root.parent.parent
        try:
            with open_approved_isolated_root_v1(approved_root):
                pass
        except OSError as error:
            raise ContentTaskBrokerRuntimeFailure("content_task_broker_protocol_invalid") from error
        controlled_directories.insert(0, test_run_root.parent)
    try:
        for directory in controlled_directories:
            identity = os.lstat(directory)
            if (
                not stat.S_ISDIR(identity.st_mode)
                or identity.st_uid != _BROKER_UID
                or identity.st_gid != _BROKER_GID
                or stat.S_IMODE(identity.st_mode) != 0o700
            ):
                raise OSError("managed runtime root identity")
    except OSError as error:
        raise ContentTaskBrokerRuntimeFailure("content_task_broker_protocol_invalid") from error
    return selected


def _is_managed_operation_directory_shape_v1(
    path: PurePosixPath,
    *,
    operation_ref: str,
) -> bool:
    """识别生产目录或已批准隔离根的规范后缀；身份仍由继承 FD 和目录所有者验证。"""

    production = KNOWLEDGE_CONTENT_TASK_BROKER_ROOT_PATH / operation_ref
    if path == production:
        return True
    parts = path.parts
    isolated_suffix = (
        *KNOWLEDGE_RUNTIME_ISOLATED_RELATIVE_ROOT.parts,
        KNOWLEDGE_CONTENT_TASK_BROKER_ROOT_PATH.name,
        operation_ref,
    )
    suffix_length = len(isolated_suffix)
    if (
        len(parts) >= suffix_length + 5
        and parts[0] == "/"
        and parts[-(suffix_length + 2)] == "runs"
    ):
        try:
            require_uuidv7_v1(parts[-(suffix_length + 1)], field_name="run_ref")
        except ValueError:
            return False
        return (
            all(part not in {".", ".."} for part in parts[1:-(suffix_length + 2)])
            and parts[-suffix_length:] == isolated_suffix
        )
    return False


def _open_operation_directory_descriptor_v1(
    operation_directory: Path,
    *,
    operation_ref: str,
) -> tuple[int, os.stat_result]:
    """从 `/` 锚定打开精确 operation 根并拒绝任何路径换绑。"""

    if not _is_managed_operation_directory_shape_v1(
        PurePosixPath(operation_directory.as_posix()),
        operation_ref=operation_ref,
    ):
        raise ContentTaskBrokerRuntimeFailure("content_task_broker_protocol_invalid")
    root_anchor = os.open(
        "/",
        os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW,
    )
    try:
        descriptor = _linux_openat2_beneath_v1(
            root_anchor,
            operation_directory.as_posix().removeprefix("/"),
            flags=os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW,
        )
    finally:
        os.close(root_anchor)
    try:
        opened = os.fstat(descriptor)
        named = os.lstat(operation_directory)
        if (
            not stat.S_ISDIR(opened.st_mode)
            or opened.st_uid != _BROKER_UID
            or opened.st_gid != IMPORT_BUILD_WORKER_GID_V1
            or stat.S_IMODE(opened.st_mode) != 0o710
            or not os.path.samestat(opened, named)
        ):
            raise ContentTaskBrokerRuntimeFailure("content_task_broker_operation_identity_changed")
        return descriptor, opened
    except BaseException:
        os.close(descriptor)
        raise


def _require_operation_identity_descriptor_v1(
    descriptor: int,
    *,
    operation: ImportOperationIdentityV1,
    operation_directory: Path,
    root_descriptor: int,
    root_identity: os.stat_result,
) -> None:
    """核对继承 FD5 的锁、规范内容及其在稳定 operation 根中的名称。"""

    try:
        before = os.fstat(descriptor)
        if (
            not stat.S_ISREG(before.st_mode)
            or before.st_nlink != 1
            or before.st_uid != _BROKER_UID
            or before.st_gid != IMPORT_BUILD_WORKER_GID_V1
            or stat.S_IMODE(before.st_mode) != 0o440
            or before.st_size != len(operation.canonical_bytes)
        ):
            raise ContentTaskBrokerRuntimeFailure("content_task_broker_operation_identity_changed")
        _lock_operation_identity_descriptor_v1(descriptor)
        raw = _pread_all_v1(descriptor, before.st_size)
        after = os.fstat(descriptor)
        named = _bound_path_stat_v1(
            operation_directory / _OPERATION_IDENTITY_NAME,
            root_descriptor=root_descriptor,
            relative_path=_OPERATION_IDENTITY_NAME,
            directory=False,
        )
        opened_root = os.fstat(root_descriptor)
        named_root = os.lstat(operation_directory)
        if (
            not same_file_snapshot_v1(before, after)
            or not os.path.samestat(after, named)
            or not _same_directory_anchor_v1(root_identity, opened_root)
            or not os.path.samestat(opened_root, named_root)
            or not hmac.compare_digest(raw, operation.canonical_bytes)
        ):
            raise ContentTaskBrokerRuntimeFailure("content_task_broker_operation_identity_changed")
    except (ContentTaskBrokerRuntimeFailure, OSError) as error:
        raise ContentTaskBrokerRuntimeFailure("content_task_broker_operation_identity_changed") from error


def run_broker_v1(*, host_factory: Callable[[], ContentTaskBrokerHostPort]) -> None:
    """由全新 exec 的认证 zipapp 进程在固定 FD 3/4/5/6 上调用唯一入口。

    参数:
        host_factory（Callable[[], ContentTaskBrokerHostPort]）表示认证完成后创建唯一宿主子任务端口的工厂。
    """

    if (
        os.name != "posix"
        or os.getuid() != _BROKER_UID
        or os.geteuid() != _BROKER_UID
        or os.getgid() != _BROKER_GID
        or os.getegid() != _BROKER_GID
    ):
        raise ContentTaskBrokerRuntimeFailure("content_task_broker_peer_invalid")
    if not callable(host_factory):
        raise TypeError("content task broker host factory invalid")
    operation_descriptor = _OPERATION_IDENTITY_DESCRIPTOR
    control_descriptor = _PARENT_IDENTITY_CONTROL_DESCRIPTOR
    inherited_identity_descriptor = _OPERATION_IDENTITY_LOCK_DESCRIPTOR
    identity_owner = _OwnedDescriptorV1(inherited_identity_descriptor)
    control: socket.socket | None = None
    service: _BrokerServiceV1 | None = None
    authority: OperationAuthorityRelayClientV1 | None = None
    try:
        os.set_inheritable(operation_descriptor, False)
        os.set_inheritable(inherited_identity_descriptor, False)
        operation = _read_operation_identity_v1(operation_descriptor)
        operation_directory = _resolve_operation_directory_from_cwd_v1(operation.operation_ref)
        verified_root_descriptor, verified_root_identity = _open_operation_directory_descriptor_v1(
            operation_directory,
            operation_ref=operation.operation_ref,
        )
        try:
            _require_operation_identity_descriptor_v1(
                inherited_identity_descriptor,
                operation=operation,
                operation_directory=operation_directory,
                root_descriptor=verified_root_descriptor,
                root_identity=verified_root_identity,
            )
        finally:
            os.close(verified_root_descriptor)
        control = socket.socket(fileno=control_descriptor)
        os.set_inheritable(control.fileno(), False)
        launcher_pid, launcher_uid, launcher_gid = _peer_credentials_v1(control)
        if launcher_uid != _BROKER_UID or launcher_gid != _BROKER_GID:
            raise ContentTaskBrokerRuntimeFailure("content_task_broker_peer_invalid")
        authority_socket = socket.socket(fileno=AUTHORITY_RELAY_DESCRIPTOR_V1)
        try:
            authority = OperationAuthorityRelayClientV1(
                authority_socket, operation=operation, launcher_pid=launcher_pid,
                boottime_ns=lambda: time.clock_gettime_ns(time.CLOCK_BOOTTIME),
            )
        except BaseException:
            authority_socket.close()
            raise
        _enter_empty_network_namespace_v1(launcher_pid=launcher_pid)
        host = host_factory()
        _require_host_port_v1(host)
        service = _BrokerServiceV1(
            host=host,
            authority=authority,
            operation=operation,
            operation_directory=operation_directory,
            boottime_ns=lambda: time.clock_gettime_ns(time.CLOCK_BOOTTIME),
            task_ref_factory=_new_uuidv7_v1,
            random_bytes=os.urandom,
            operation_identity_owner=identity_owner,
        )
        _run_service_with_sigterm_shutdown_v1(service, control=control)
    finally:
        failures: list[BaseException] = []
        if authority is not None:
            try:
                authority.close()
            except OSError as error:
                failures.append(error)
        if service is not None and identity_owner.value is not None:
            try:
                service._shutdown_v1()  # noqa: SLF001
            except BaseException as error:
                failures.append(error)
        if control is not None:
            try:
                control.close()
            except OSError as error:
                failures.append(error)
        try:
            os.close(operation_descriptor)
        except OSError as error:
            failures.append(error)
        try:
            identity_owner.close()
        except OSError as error:
            failures.append(error)
        if failures:
            raise ContentTaskBrokerRuntimeFailure("content_task_broker_cleanup_failed") from failures[0]


def _run_service_with_sigterm_shutdown_v1(
    service: _BrokerServiceV1,
    *,
    control: socket.socket,
) -> None:
    """收到 SIGTERM 后请求 service.run 停止，退出时恢复原信号处理器。"""

    termination_requested = False

    def request_shutdown(_signum: int, _frame: FrameType | None) -> None:
        nonlocal termination_requested
        if termination_requested or service._shutdown_in_progress:  # noqa: SLF001
            termination_requested = True
            return
        termination_requested = True
        raise _BrokerTerminationRequested

    try:
        previous_handler = signal.getsignal(signal.SIGTERM)
        signal.signal(signal.SIGTERM, request_shutdown)
    except (OSError, RuntimeError, ValueError) as error:
        raise ContentTaskBrokerRuntimeFailure("content_task_broker_protocol_invalid") from error
    try:
        try:
            service.run(control)
        except _BrokerTerminationRequested:
            return
    finally:
        try:
            signal.signal(signal.SIGTERM, previous_handler)
        except (OSError, RuntimeError, ValueError) as error:
            raise ContentTaskBrokerRuntimeFailure("content_task_broker_cleanup_failed") from error


def _read_operation_identity_v1(descriptor: int) -> ImportOperationIdentityV1:
    try:
        snapshot, raw = _read_sealed_memfd_v1(
            descriptor,
            maximum_bytes=_IDENTITY_MAXIMUM_BYTES,
            read_only_required=False,
        )
    except ContentTaskBrokerRuntimeFailure as error:
        raise ContentTaskBrokerRuntimeFailure("content_task_broker_operation_identity_changed") from error
    del snapshot
    try:
        return decode_import_operation_identity_v1(raw)
    except KnowledgeContractError as error:
        raise ContentTaskBrokerRuntimeFailure("content_task_broker_operation_identity_changed") from error


def _parse_parent_identity_v1(
    raw: bytes,
    *,
    operation: ImportOperationIdentityV1,
) -> ContentBrokerParentIdentityV1:
    try:
        document = decode_canonical_json_object_v1(raw, field_name="content task broker parent identity")
    except KnowledgeContractError as error:
        raise ContentTaskBrokerRuntimeFailure("content_task_broker_peer_invalid") from error
    parent_container_id = document.get("parent_container_id")
    parent_image_manifest_digest = document.get("parent_image_manifest_digest")
    if (
        set(document) != _PARENT_IDENTITY_FIELDS
        or type(document.get("schema_version")) is not int
        or document.get("schema_version") != 1
        or document.get("operation_ref") != operation.operation_ref
        or document.get("operation_identity_digest") != operation.digest
        or document.get("parent_service_code") != _PARENT_SERVICE_CODE
        or not isinstance(parent_container_id, str)
        or _CONTAINER_ID.fullmatch(parent_container_id) is None
        or not is_sha256_v1(parent_image_manifest_digest)
    ):
        raise ContentTaskBrokerRuntimeFailure("content_task_broker_peer_invalid")
    return ContentBrokerParentIdentityV1(
        operation_ref=operation.operation_ref,
        operation_identity_digest=operation.digest,
        parent_container_id=parent_container_id,
        parent_image_manifest_digest=parent_image_manifest_digest,
        parent_service_code=_PARENT_SERVICE_CODE,
    )


def _require_signature_snapshot_v1(
    snapshot: object,
) -> Mapping[str, object]:
    if not isinstance(snapshot, ContentBrokerSignatureSnapshotV1):
        raise ContentTaskBrokerRuntimeFailure("content_task_broker_signature_snapshot_invalid")
    digests = (
        snapshot.candidate_lock_digest,
        snapshot.version_manifest_digest,
        snapshot.resolved_input_digest,
        snapshot.verifier_identity_digest,
        snapshot.scanner_identity_digest,
        snapshot.signature_snapshot_identity_digest,
        snapshot.signature_file_inventory_digest,
    )
    if any(not is_sha256_v1(value) for value in digests):
        raise ContentTaskBrokerRuntimeFailure("content_task_broker_signature_snapshot_invalid")
    if (
        type(snapshot.signature_files) is not tuple
        or len(snapshot.signature_files) != len(_SIGNATURE_PATHS)
        or tuple(item.relative_path for item in snapshot.signature_files) != _SIGNATURE_PATHS
        or any(
            not isinstance(item, ContentBrokerSignatureFileV1)
            or not is_sha256_v1(item.sha256)
            or type(item.size_bytes) is not int
            or item.size_bytes < 1
            for item in snapshot.signature_files
        )
    ):
        raise ContentTaskBrokerRuntimeFailure("content_task_broker_signature_snapshot_invalid")
    inventory = [{"relative_path": item.relative_path, "sha256": item.sha256} for item in snapshot.signature_files]
    if not hmac.compare_digest(
        snapshot.signature_file_inventory_digest,
        _digest_bytes_v1(_canonical_inventory_bytes_v1(inventory)),
    ):
        raise ContentTaskBrokerRuntimeFailure("content_task_broker_signature_snapshot_invalid")
    build_at = _canonical_utc_v1(snapshot.signature_build_at)
    return {
        "scanner_identity_digest": snapshot.scanner_identity_digest,
        "signature_snapshot_identity_digest": snapshot.signature_snapshot_identity_digest,
        "signature_build_at": build_at,
        "signature_file_inventory_digest": snapshot.signature_file_inventory_digest,
        "signature_file_sha256s": inventory,
    }


def _require_locked_profile_v1(profile: object) -> None:
    if not isinstance(profile, ContentBrokerLockedProfileV1):
        raise ContentTaskBrokerRuntimeFailure("content_task_broker_protocol_invalid")
    digests = (
        profile.candidate_lock_digest,
        profile.version_manifest_digest,
        profile.resolved_input_digest,
        profile.verifier_identity_digest,
        profile.scanner_identity_digest,
        profile.docling_image_manifest_digest,
        profile.docling_parser_policy_digest,
    )
    if any(not is_sha256_v1(value) for value in digests):
        raise ContentTaskBrokerRuntimeFailure("content_task_broker_protocol_invalid")


def _require_snapshot_matches_profile_v1(
    snapshot: ContentBrokerSignatureSnapshotV1,
    profile: ContentBrokerLockedProfileV1,
) -> None:
    if (
        snapshot.candidate_lock_digest != profile.candidate_lock_digest
        or snapshot.version_manifest_digest != profile.version_manifest_digest
        or snapshot.resolved_input_digest != profile.resolved_input_digest
        or snapshot.verifier_identity_digest != profile.verifier_identity_digest
        or snapshot.scanner_identity_digest != profile.scanner_identity_digest
    ):
        raise ContentTaskBrokerRuntimeFailure("content_task_broker_signature_snapshot_invalid")


def _require_scan_input_v1(
    descriptor: int,
    *,
    stage: MalwareScanStageV1,
    maximum_bytes: int,
    lifecycle_check: Callable[[], None],
) -> _StableInputV1:
    try:
        if os.name != "posix" or _F_GETFL == 0:
            raise OSError("fcntl unavailable")
        flags = int(fcntl.fcntl(descriptor, _F_GETFL))
        before = os.fstat(descriptor)
    except OSError as error:
        raise ContentTaskBrokerRuntimeFailure("content_task_broker_descriptor_contract_invalid") from error
    if (
        flags & os.O_ACCMODE != os.O_RDONLY
        or not stat.S_ISREG(before.st_mode)
        or not 1 <= before.st_size <= maximum_bytes
    ):
        raise ContentTaskBrokerRuntimeFailure("content_task_broker_descriptor_contract_invalid")
    if stage is MalwareScanStageV1.RAW:
        if before.st_nlink != 1:
            raise ContentTaskBrokerRuntimeFailure("content_task_broker_descriptor_contract_invalid")
    elif before.st_nlink != 0 or not _descriptor_has_required_seals_v1(descriptor):
        raise ContentTaskBrokerRuntimeFailure("content_task_broker_descriptor_contract_invalid")
    digest = _digest_descriptor_v1(
        descriptor,
        before.st_size,
        lifecycle_check=lifecycle_check,
    )
    _require_descriptor_unchanged_v1(descriptor, before)
    return _StableInputV1(descriptor, before, digest, before.st_size)


def _read_sealed_memfd_v1(
    descriptor: int,
    *,
    maximum_bytes: int,
    read_only_required: bool,
) -> tuple[os.stat_result, bytes]:
    try:
        if os.name != "posix" or _F_GETFL == 0:
            raise OSError("fcntl unavailable")
        flags = int(fcntl.fcntl(descriptor, _F_GETFL))
        before = os.fstat(descriptor)
    except OSError as error:
        raise ContentTaskBrokerRuntimeFailure("content_task_broker_descriptor_contract_invalid") from error
    if (
        (read_only_required and flags & os.O_ACCMODE != os.O_RDONLY)
        or not stat.S_ISREG(before.st_mode)
        or before.st_nlink != 0
        or not 0 < before.st_size <= maximum_bytes
        or not _descriptor_has_required_seals_v1(descriptor)
    ):
        raise ContentTaskBrokerRuntimeFailure("content_task_broker_descriptor_contract_invalid")
    raw = _pread_all_v1(descriptor, before.st_size)
    _require_descriptor_unchanged_v1(descriptor, before)
    return before, raw


def _require_available_capacity_v1(
    path: Path,
    *,
    required_bytes: int,
    root_descriptor: int | None = None,
) -> None:
    """按稳定目标文件系统可用块执行 broker 的冻结容量下限。"""

    descriptor = (
        os.dup(root_descriptor)
        if root_descriptor is not None
        else os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW)
    )
    os.set_inheritable(descriptor, False)
    try:
        before = os.fstat(descriptor)
        filesystem = os.fstatvfs(descriptor)
        after = os.fstat(descriptor)
    except OSError as error:
        raise ContentTaskBrokerRuntimeFailure("content_task_broker_descriptor_contract_invalid") from error
    finally:
        os.close(descriptor)
    fragment_size = filesystem.f_frsize
    available_blocks = filesystem.f_bavail
    if (
        not same_file_snapshot_v1(before, after)
        or type(required_bytes) is not int
        or required_bytes < 1
        or type(fragment_size) is not int
        or fragment_size < 1
        or type(available_blocks) is not int
        or available_blocks < 0
        or available_blocks * fragment_size < required_bytes
    ):
        raise ContentTaskBrokerRuntimeFailure("content_task_broker_descriptor_contract_invalid")


def _descriptor_has_required_seals_v1(descriptor: int) -> bool:
    """只在检查 descriptor 的四项 seal 时读取可选能力，缺符号或内核拒绝均返回假。"""
    if os.name != "posix":
        return False
    try:
        required = int(fcntl.F_SEAL_GROW | fcntl.F_SEAL_SEAL | fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_WRITE)
        seals = int(fcntl.fcntl(descriptor, fcntl.F_GET_SEALS))
    except (AttributeError, OSError):
        return False
    return seals & required == required


def _lock_operation_identity_descriptor_v1(descriptor: int) -> None:
    """非阻塞持有 operation identity 的唯一 worker 存活锁。"""

    flock = getattr(fcntl, "flock", None) if os.name == "posix" else None
    lock_exclusive = int(getattr(fcntl, "LOCK_EX", 0)) if os.name == "posix" else 0
    lock_nonblocking = int(getattr(fcntl, "LOCK_NB", 0)) if os.name == "posix" else 0
    if not callable(flock) or lock_exclusive == 0 or lock_nonblocking == 0:
        raise ContentTaskBrokerRuntimeFailure("content_task_broker_operation_identity_changed")
    try:
        flock(descriptor, lock_exclusive | lock_nonblocking)
    except BlockingIOError as error:
        raise ContentTaskBrokerRuntimeFailure("content_task_broker_operation_identity_changed") from error
    except OSError as error:
        if error.errno in {errno.EACCES, errno.EAGAIN}:
            raise ContentTaskBrokerRuntimeFailure("content_task_broker_operation_identity_changed") from error
        raise ContentTaskBrokerRuntimeFailure("content_task_broker_operation_identity_changed") from error


def _copy_descriptor_to_staged_file_v1(
    source: _StableInputV1,
    target: Path,
    *,
    uid: int,
    gid: int,
    maximum_bytes: int,
    root_descriptor: int | None = None,
    relative_path: str | None = None,
    lifecycle_check: Callable[[], None],
) -> os.stat_result:
    lifecycle_check()
    _require_absent_v1(
        target,
        root_descriptor=root_descriptor,
        relative_path=relative_path,
    )
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC | os.O_NOFOLLOW
    target_descriptor = _create_bound_file_v1(
        target,
        flags=flags,
        mode=0o400,
        root_descriptor=root_descriptor,
        relative_path=relative_path,
    )
    source_digest = hashlib.sha256()
    written = 0
    try:
        os.fchown(target_descriptor, uid, gid)
        os.fchmod(target_descriptor, 0o400)
        for chunk in _iter_descriptor_chunks_v1(
            source.descriptor,
            source.size_bytes,
            lifecycle_check=lifecycle_check,
        ):
            written += len(chunk)
            if written > maximum_bytes:
                raise ContentTaskBrokerRuntimeFailure("content_task_broker_descriptor_contract_invalid")
            source_digest.update(chunk)
            view = memoryview(chunk)
            while view:
                count = os.write(target_descriptor, view)
                if count <= 0:
                    raise ContentTaskBrokerRuntimeFailure("content_task_broker_descriptor_contract_invalid")
                view = view[count:]
        os.fsync(target_descriptor)
        lifecycle_check()
        target_snapshot = os.fstat(target_descriptor)
    finally:
        os.close(target_descriptor)
    _require_descriptor_unchanged_v1(source.descriptor, source.snapshot)
    if (
        written != source.size_bytes
        or not hmac.compare_digest("sha256:" + source_digest.hexdigest(), source.digest)
        or target_snapshot.st_size != source.size_bytes
        or target_snapshot.st_nlink != 1
        or target_snapshot.st_uid != uid
        or target_snapshot.st_gid != gid
        or stat.S_IMODE(target_snapshot.st_mode) != 0o400
    ):
        raise ContentTaskBrokerRuntimeFailure("content_task_broker_descriptor_contract_invalid")
    return target_snapshot


def _read_exact_owned_file_v1(
    path: Path,
    *,
    uid: int,
    gid: int,
    mode: int,
    maximum_bytes: int,
    root_descriptor: int | None = None,
    relative_path: str | None = None,
) -> bytes:
    descriptor = _open_stable_read_only_v1(
        path,
        uid=uid,
        gid=gid,
        mode=mode,
        maximum_bytes=maximum_bytes,
        root_descriptor=root_descriptor,
        relative_path=relative_path,
    )
    try:
        snapshot = os.fstat(descriptor)
        return _pread_all_v1(descriptor, snapshot.st_size)
    finally:
        os.close(descriptor)


def _open_stable_read_only_v1(
    path: Path,
    *,
    uid: int,
    gid: int,
    mode: int,
    maximum_bytes: int,
    root_descriptor: int | None = None,
    relative_path: str | None = None,
) -> int:
    descriptor = _open_bound_path_v1(
        path,
        flags=os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW,
        root_descriptor=root_descriptor,
        relative_path=relative_path,
    )
    try:
        snapshot = os.fstat(descriptor)
        if (
            not stat.S_ISREG(snapshot.st_mode)
            or snapshot.st_nlink != 1
            or snapshot.st_uid != uid
            or snapshot.st_gid != gid
            or stat.S_IMODE(snapshot.st_mode) != mode
            or not 0 < snapshot.st_size <= maximum_bytes
        ):
            raise ContentTaskBrokerRuntimeFailure("content_task_broker_descriptor_contract_invalid")
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


def _create_exact_file_v1(
    path: Path,
    raw: bytes,
    *,
    uid: int,
    gid: int,
    mode: int,
    root_descriptor: int | None = None,
    relative_path: str | None = None,
) -> None:
    _require_absent_v1(
        path,
        root_descriptor=root_descriptor,
        relative_path=relative_path,
    )
    descriptor = _create_bound_file_v1(
        path,
        flags=os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC | os.O_NOFOLLOW,
        mode=mode,
        root_descriptor=root_descriptor,
        relative_path=relative_path,
    )
    try:
        os.fchown(descriptor, uid, gid)
        os.fchmod(descriptor, mode)
        view = memoryview(raw)
        while view:
            count = os.write(descriptor, view)
            if count <= 0:
                raise OSError("short write")
            view = view[count:]
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    if (
        _read_exact_owned_file_v1(
            path,
            uid=uid,
            gid=gid,
            mode=mode,
            maximum_bytes=len(raw),
            root_descriptor=root_descriptor,
            relative_path=relative_path,
        )
        != raw
    ):
        raise ContentTaskBrokerRuntimeFailure("content_task_broker_protocol_invalid")


def _publish_exact_file_v1(
    path: Path,
    raw: bytes,
    *,
    uid: int,
    gid: int,
    mode: int,
    root_descriptor: int | None = None,
    relative_path: str | None = None,
) -> None:
    pending = path.with_name(f".{path.name}.pending")
    pending_relative = (
        str(PurePosixPath(relative_path).with_name(f".{PurePosixPath(relative_path).name}.pending"))
        if relative_path is not None
        else None
    )
    _require_absent_v1(
        path,
        root_descriptor=root_descriptor,
        relative_path=relative_path,
    )
    _create_exact_file_v1(
        pending,
        raw,
        uid=uid,
        gid=gid,
        mode=mode,
        root_descriptor=root_descriptor,
        relative_path=pending_relative,
    )
    try:
        if root_descriptor is None:
            os.rename(pending, path)
        else:
            pending_parent, pending_name = _open_relative_parent_v1(
                root_descriptor,
                _require_relative_path_v1(pending_relative),
            )
            target_parent, target_name = _open_relative_parent_v1(
                root_descriptor,
                _require_relative_path_v1(relative_path),
            )
            try:
                os.link(
                    pending_name,
                    target_name,
                    src_dir_fd=pending_parent,
                    dst_dir_fd=target_parent,
                    follow_symlinks=False,
                )
                os.unlink(pending_name, dir_fd=pending_parent)
                os.fsync(target_parent)
            finally:
                os.close(target_parent)
                os.close(pending_parent)
    except BaseException:
        _unlink_if_present_v1(
            pending,
            root_descriptor=root_descriptor,
            relative_path=pending_relative,
        )
        raise


def _read_exact_path_v1(
    path: Path,
    *,
    maximum_bytes: int,
    root_descriptor: int | None = None,
    relative_path: str | None = None,
) -> bytes:
    descriptor = _open_bound_path_v1(
        path,
        flags=os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW,
        root_descriptor=root_descriptor,
        relative_path=relative_path,
    )
    try:
        before = os.fstat(descriptor)
        if not stat.S_ISREG(before.st_mode) or not 0 < before.st_size <= maximum_bytes:
            raise ContentTaskBrokerRuntimeFailure("content_task_broker_protocol_invalid")
        raw = _pread_all_v1(descriptor, before.st_size)
        _require_descriptor_unchanged_v1(descriptor, before)
        return raw
    finally:
        os.close(descriptor)


def _create_directory_v1(
    path: Path,
    *,
    uid: int,
    gid: int,
    mode: int,
    root_descriptor: int | None = None,
    relative_path: str | None = None,
) -> None:
    _require_absent_v1(
        path,
        root_descriptor=root_descriptor,
        relative_path=relative_path,
    )
    if root_descriptor is None:
        path.mkdir(mode=mode)
        os.chown(path, uid, gid, follow_symlinks=False)
        os.chmod(path, mode, follow_symlinks=False)
    else:
        parent, name = _open_relative_parent_v1(root_descriptor, _require_relative_path_v1(relative_path))
        try:
            os.mkdir(name, mode, dir_fd=parent)
            descriptor = _linux_openat2_beneath_v1(
                parent,
                name,
                flags=os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW,
            )
            try:
                os.fchown(descriptor, uid, gid)
                os.fchmod(descriptor, mode)
                os.fsync(parent)
            finally:
                os.close(descriptor)
        finally:
            os.close(parent)
    _require_directory_v1(
        path,
        uid=uid,
        gid=gid,
        mode=mode,
        root_descriptor=root_descriptor,
        relative_path=relative_path,
    )


def _ensure_directory_v1(
    path: Path,
    *,
    uid: int,
    gid: int,
    mode: int,
    root_descriptor: int | None = None,
    relative_path: str | None = None,
) -> None:
    try:
        _require_directory_v1(
            path,
            uid=uid,
            gid=gid,
            mode=mode,
            root_descriptor=root_descriptor,
            relative_path=relative_path,
        )
    except FileNotFoundError:
        _create_directory_v1(
            path,
            uid=uid,
            gid=gid,
            mode=mode,
            root_descriptor=root_descriptor,
            relative_path=relative_path,
        )


def _require_directory_v1(
    path: Path,
    *,
    uid: int,
    gid: int,
    mode: int,
    root_descriptor: int | None = None,
    relative_path: str | None = None,
) -> None:
    value = _bound_path_stat_v1(
        path,
        root_descriptor=root_descriptor,
        relative_path=relative_path,
        directory=True,
    )
    if (
        not stat.S_ISDIR(value.st_mode)
        or value.st_uid != uid
        or value.st_gid != gid
        or stat.S_IMODE(value.st_mode) != mode
    ):
        raise ContentTaskBrokerRuntimeFailure("content_task_broker_protocol_invalid")


def _require_socket_path_v1(
    path: Path,
    *,
    uid: int,
    gid: int,
    mode: int,
    root_descriptor: int | None = None,
    relative_path: str | None = None,
) -> None:
    value = _bound_path_stat_v1(
        path,
        root_descriptor=root_descriptor,
        relative_path=relative_path,
        directory=False,
    )
    if (
        not stat.S_ISSOCK(value.st_mode)
        or value.st_uid != uid
        or value.st_gid != gid
        or stat.S_IMODE(value.st_mode) != mode
    ):
        raise ContentTaskBrokerRuntimeFailure("content_task_broker_parser_not_ready")


def _require_absent_v1(
    path: Path,
    *,
    root_descriptor: int | None = None,
    relative_path: str | None = None,
) -> None:
    try:
        if root_descriptor is None:
            os.lstat(path)
        else:
            parent, name = _open_relative_parent_v1(root_descriptor, _require_relative_path_v1(relative_path))
            try:
                os.stat(name, dir_fd=parent, follow_symlinks=False)
            finally:
                os.close(parent)
    except FileNotFoundError:
        return
    raise ContentTaskBrokerRuntimeFailure("content_task_broker_protocol_invalid")


def _unlink_if_present_v1(
    path: Path,
    *,
    root_descriptor: int | None = None,
    relative_path: str | None = None,
) -> None:
    try:
        if root_descriptor is None:
            path.unlink()
        else:
            opened = _linux_openat2_beneath_v1(
                root_descriptor,
                _require_relative_path_v1(relative_path),
                flags=int(getattr(os, "O_PATH", 0)) | os.O_CLOEXEC | os.O_NOFOLLOW,
            )
            parent, name = _open_relative_parent_v1(root_descriptor, _require_relative_path_v1(relative_path))
            try:
                named = os.stat(name, dir_fd=parent, follow_symlinks=False)
                opened_identity = os.fstat(opened)
                if stat.S_ISLNK(opened_identity.st_mode) or not os.path.samestat(
                    opened_identity,
                    named,
                ):
                    raise ContentTaskBrokerRuntimeFailure("content_task_broker_cleanup_failed")
                os.unlink(name, dir_fd=parent)
                os.fsync(parent)
            finally:
                os.close(parent)
                os.close(opened)
    except FileNotFoundError:
        return
    except IsADirectoryError:
        raise ContentTaskBrokerRuntimeFailure("content_task_broker_cleanup_failed") from None
    try:
        if root_descriptor is None:
            os.lstat(path)
        else:
            parent, name = _open_relative_parent_v1(root_descriptor, _require_relative_path_v1(relative_path))
            try:
                os.stat(name, dir_fd=parent, follow_symlinks=False)
            finally:
                os.close(parent)
    except FileNotFoundError:
        return
    raise ContentTaskBrokerRuntimeFailure("content_task_broker_cleanup_failed")


def _rmdir_if_present_v1(
    path: Path,
    *,
    root_descriptor: int | None = None,
    relative_path: str | None = None,
) -> None:
    try:
        if root_descriptor is None:
            path.rmdir()
        else:
            opened = _linux_openat2_beneath_v1(
                root_descriptor,
                _require_relative_path_v1(relative_path),
                flags=os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW,
            )
            parent, name = _open_relative_parent_v1(root_descriptor, _require_relative_path_v1(relative_path))
            try:
                named = os.stat(name, dir_fd=parent, follow_symlinks=False)
                if not os.path.samestat(os.fstat(opened), named):
                    raise ContentTaskBrokerRuntimeFailure("content_task_broker_cleanup_failed")
                os.rmdir(name, dir_fd=parent)
                os.fsync(parent)
            finally:
                os.close(parent)
                os.close(opened)
    except FileNotFoundError:
        return
    except OSError as error:
        raise ContentTaskBrokerRuntimeFailure("content_task_broker_cleanup_failed") from error


def _open_bound_path_v1(
    path: Path,
    *,
    flags: int,
    root_descriptor: int | None,
    relative_path: str | None,
) -> int:
    if (root_descriptor is None) != (relative_path is None):
        raise ContentTaskBrokerRuntimeFailure("content_task_broker_protocol_invalid")
    if root_descriptor is None:
        return os.open(path, flags)
    return _linux_openat2_beneath_v1(root_descriptor, _require_relative_path_v1(relative_path), flags=flags)


def _create_bound_file_v1(
    path: Path,
    *,
    flags: int,
    mode: int,
    root_descriptor: int | None,
    relative_path: str | None,
) -> int:
    if (root_descriptor is None) != (relative_path is None):
        raise ContentTaskBrokerRuntimeFailure("content_task_broker_protocol_invalid")
    if root_descriptor is None:
        return os.open(path, flags, mode)
    parent, name = _open_relative_parent_v1(root_descriptor, _require_relative_path_v1(relative_path))
    try:
        return os.open(name, flags, mode, dir_fd=parent)
    finally:
        os.close(parent)


def _bound_path_stat_v1(
    path: Path,
    *,
    root_descriptor: int | None,
    relative_path: str | None,
    directory: bool,
) -> os.stat_result:
    if (root_descriptor is None) != (relative_path is None):
        raise ContentTaskBrokerRuntimeFailure("content_task_broker_protocol_invalid")
    if root_descriptor is None:
        return os.lstat(path)
    flags = int(getattr(os, "O_PATH", 0)) | os.O_CLOEXEC | os.O_NOFOLLOW
    if directory:
        flags |= os.O_DIRECTORY
    descriptor = _linux_openat2_beneath_v1(
        root_descriptor,
        _require_relative_path_v1(relative_path),
        flags=flags,
    )
    try:
        return os.fstat(descriptor)
    finally:
        os.close(descriptor)


def _open_relative_parent_v1(root_descriptor: int, relative_path: str) -> tuple[int, str]:
    components = _require_canonical_relative_path_v1(relative_path)
    name = components[-1]
    if len(components) == 1:
        descriptor = os.dup(root_descriptor)
        os.set_inheritable(descriptor, False)
        return descriptor, name
    parent = "/".join(components[:-1])
    descriptor = _linux_openat2_beneath_v1(
        root_descriptor,
        parent,
        flags=os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW,
    )
    return descriptor, name


def _require_relative_path_v1(value: str | None) -> str:
    """收窄与根目录句柄配对的相对路径；缺失时拒绝继续访问。"""

    if value is None:
        raise ContentTaskBrokerRuntimeFailure("content_task_broker_protocol_invalid")
    return value


@contextmanager
def mounted_operation_tree() -> Iterator[None]:
    """OCI 监督器已固定操作树挂载，可在缺少 openat2 时通过不可替换祖先解析。"""
    token = _MOUNTED_OPERATION_TREE.set(True)
    try:
        yield
    finally:
        _MOUNTED_OPERATION_TREE.reset(token)


def _linux_openat2_beneath_v1(
    root_descriptor: int,
    relative_path: str,
    *,
    flags: int,
) -> int:
    """以冻结的三个 resolve flag 在稳定操作根下打开一个相对名字。"""

    _require_canonical_relative_path_v1(relative_path)
    if (
        os.name != "posix"
        or not hasattr(os, "uname")
        or os.uname().machine.lower() not in {"amd64", "x86_64"}
        or int(getattr(os, "O_PATH", 0)) == 0
    ):
        raise ContentTaskBrokerRuntimeFailure("content_task_broker_protocol_invalid")
    how = _OpenHowV1(flags=flags, mode=0, resolve=_OPENAT2_RESOLVE_FLAGS)
    library = ctypes.CDLL(None, use_errno=True)
    syscall = library.syscall
    syscall.restype = ctypes.c_long
    result = int(
        syscall(
            ctypes.c_long(_OPENAT2_SYSCALL_X86_64),
            ctypes.c_long(root_descriptor),
            ctypes.c_char_p(os.fsencode(relative_path)),
            ctypes.byref(how),
            ctypes.c_size_t(ctypes.sizeof(how)),
        )
    )
    if result >= 0:
        os.set_inheritable(result, False)
        return result
    error_number = ctypes.get_errno()
    if error_number == errno.ENOSYS and _MOUNTED_OPERATION_TREE.get():
        from host_filesystem.anchored_open import open_beneath_owned_directories

        return open_beneath_owned_directories(root_descriptor, relative_path, flags)
    raise OSError(error_number, os.strerror(error_number), relative_path)


def _require_canonical_relative_path_v1(value: str) -> tuple[str, ...]:
    if not isinstance(value, str) or not value or value.startswith("/") or "\\" in value or "\x00" in value:
        raise ContentTaskBrokerRuntimeFailure("content_task_broker_protocol_invalid")
    parsed = PurePosixPath(value)
    components = parsed.parts
    if not components or any(component in {"", ".", ".."} for component in components) or parsed.as_posix() != value:
        raise ContentTaskBrokerRuntimeFailure("content_task_broker_protocol_invalid")
    return components


def _same_directory_anchor_v1(left: os.stat_result, right: os.stat_result) -> bool:
    fields = ("st_dev", "st_ino", "st_mode", "st_uid", "st_gid")
    return all(getattr(left, field) == getattr(right, field) for field in fields)


def _require_descriptor_unchanged_v1(descriptor: int, snapshot: os.stat_result) -> None:
    try:
        current = os.fstat(descriptor)
    except OSError as error:
        raise ContentTaskBrokerRuntimeFailure("content_task_broker_descriptor_contract_invalid") from error
    if not same_file_snapshot_v1(snapshot, current):
        raise ContentTaskBrokerRuntimeFailure("content_task_broker_descriptor_contract_invalid")


def _close_owned_descriptors_v1(descriptors: Sequence[int]) -> None:
    failures: list[OSError] = []
    for descriptor in descriptors:
        try:
            os.close(descriptor)
        except OSError as error:
            failures.append(error)
    if failures:
        raise ContentTaskBrokerRuntimeFailure("content_task_broker_cleanup_failed") from failures[0]


def _pread_all_v1(descriptor: int, size_bytes: int) -> bytes:
    chunks: list[bytes] = []
    offset = 0
    while offset < size_bytes:
        chunk = os.pread(descriptor, min(_COPY_CHUNK_BYTES, size_bytes - offset), offset)
        if not chunk:
            raise ContentTaskBrokerRuntimeFailure("content_task_broker_descriptor_contract_invalid")
        chunks.append(chunk)
        offset += len(chunk)
    return b"".join(chunks)


def _digest_descriptor_v1(
    descriptor: int,
    size_bytes: int,
    *,
    lifecycle_check: Callable[[], None],
) -> str:
    digest = hashlib.sha256()
    for chunk in _iter_descriptor_chunks_v1(
        descriptor,
        size_bytes,
        lifecycle_check=lifecycle_check,
    ):
        digest.update(chunk)
    return "sha256:" + digest.hexdigest()


def _iter_descriptor_chunks_v1(
    descriptor: int,
    size_bytes: int,
    *,
    lifecycle_check: Callable[[], None],
) -> Iterator[bytes]:
    """以固定块读取大文件，并在首块前和每个块后执行同一生命周期检查。"""

    offset = 0
    lifecycle_check()
    while offset < size_bytes:
        chunk = os.pread(descriptor, min(_COPY_CHUNK_BYTES, size_bytes - offset), offset)
        if not chunk:
            raise ContentTaskBrokerRuntimeFailure("content_task_broker_descriptor_contract_invalid")
        offset += len(chunk)
        yield chunk
        lifecycle_check()


def _peer_credentials_v1(connection: socket.socket) -> tuple[int, int, int]:
    try:
        raw = connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
        pid, uid, gid = struct.unpack("3i", raw)
    except (AttributeError, OSError, struct.error) as error:
        raise ContentTaskBrokerRuntimeFailure("content_task_broker_peer_invalid") from error
    if pid <= 0 or uid < 0 or gid < 0:
        raise ContentTaskBrokerRuntimeFailure("content_task_broker_peer_invalid")
    return pid, uid, gid


def _require_peer_identity_v1(connection: socket.socket, *, uid: int, gid: int) -> None:
    _pid, actual_uid, actual_gid = _peer_credentials_v1(connection)
    if actual_uid != uid or actual_gid != gid:
        raise ContentTaskBrokerRuntimeFailure("content_task_broker_peer_invalid")


def _require_seqpacket_socket_v1(connection: socket.socket) -> None:
    try:
        socket_type = connection.getsockopt(socket.SOL_SOCKET, socket.SO_TYPE)
    except OSError as error:
        raise ContentTaskBrokerRuntimeFailure("content_task_broker_protocol_invalid") from error
    if connection.family != socket.AF_UNIX or socket_type != socket.SOCK_SEQPACKET:
        raise ContentTaskBrokerRuntimeFailure("content_task_broker_protocol_invalid")


def _configure_deadline_v1(
    connection: socket.socket,
    *,
    deadline_ns: int,
    boottime_ns: Callable[[], int],
) -> None:
    remaining = deadline_ns - _require_current_boottime_v1(boottime_ns())
    if remaining <= 0:
        raise ContentTaskBrokerRuntimeFailure("content_task_broker_deadline_exhausted")
    connection.settimeout(remaining / 1_000_000_000)


def _select_until_deadline_v1(
    readers: Sequence[socket.socket],
    *,
    deadline_ns: int,
    boottime_ns: Callable[[], int],
) -> tuple[socket.socket, ...]:
    remaining_ns = deadline_ns - _require_current_boottime_v1(boottime_ns())
    if remaining_ns <= 0:
        raise ContentTaskBrokerRuntimeFailure("content_task_broker_deadline_exhausted")
    try:
        selected, _writable, _exceptional = select.select(
            list(readers),
            [],
            [],
            remaining_ns / 1_000_000_000,
        )
    except (OSError, ValueError) as error:
        raise ContentTaskBrokerRuntimeFailure("content_task_broker_protocol_invalid") from error
    if not selected:
        raise ContentTaskBrokerRuntimeFailure("content_task_broker_deadline_exhausted")
    return tuple(selected)


def _require_request_lifecycle_v1(
    *,
    deadline_ns: int,
    boottime_ns: Callable[[], int],
    lifecycle_control_descriptor: int,
    parent_connection_descriptor: int,
) -> None:
    """无阻塞核对一次大文件块边界的时间与父连接存活状态。"""

    current = _require_current_boottime_v1(boottime_ns())
    if type(deadline_ns) is not int or not 1 <= deadline_ns <= UINT64_MAXIMUM or current >= deadline_ns:
        raise ContentTaskBrokerRuntimeFailure("content_task_broker_deadline_exhausted")
    descriptors = (lifecycle_control_descriptor, parent_connection_descriptor)
    if any(type(descriptor) is not int or descriptor < 0 for descriptor in descriptors) or len(set(descriptors)) != len(
        descriptors
    ):
        raise ContentTaskBrokerRuntimeFailure("content_task_broker_protocol_invalid")
    readable_flag = int(getattr(select, "POLLIN", 0))
    failed_flags = (
        int(getattr(select, "POLLERR", 0))
        | int(getattr(select, "POLLHUP", 0))
        | int(getattr(select, "POLLNVAL", 0))
        | int(getattr(select, "POLLRDHUP", 0))
    )
    if readable_flag == 0 or failed_flags == 0 or not hasattr(select, "poll"):
        raise ContentTaskBrokerRuntimeFailure("content_task_broker_protocol_invalid")
    poller = select.poll()
    try:
        for descriptor in descriptors:
            poller.register(descriptor, readable_flag | failed_flags)
        events = poller.poll(0)
    except (OSError, ValueError) as error:
        raise ContentTaskBrokerRuntimeFailure("content_task_broker_peer_invalid") from error
    for descriptor, event_mask in events:
        if event_mask & failed_flags:
            raise ContentTaskBrokerRuntimeFailure("content_task_broker_peer_invalid")
        if event_mask & readable_flag:
            peeked = _peek_socket_descriptor_v1(descriptor)
            if peeked == b"":
                raise ContentTaskBrokerRuntimeFailure("content_task_broker_peer_invalid")
            if peeked is not None:
                raise ContentTaskBrokerRuntimeFailure("content_task_broker_protocol_invalid")
    if _require_current_boottime_v1(boottime_ns()) >= deadline_ns:
        raise ContentTaskBrokerRuntimeFailure("content_task_broker_deadline_exhausted")


def _peek_socket_descriptor_v1(descriptor: int) -> bytes | None:
    try:
        duplicate = os.dup(descriptor)
    except OSError as error:
        raise ContentTaskBrokerRuntimeFailure("content_task_broker_peer_invalid") from error
    try:
        os.set_inheritable(duplicate, False)
        probe = socket.socket(fileno=duplicate)
    except (OSError, ValueError) as error:
        try:
            os.close(duplicate)
        except OSError as close_error:
            raise ContentTaskBrokerRuntimeFailure("content_task_broker_cleanup_failed") from close_error
        raise ContentTaskBrokerRuntimeFailure("content_task_broker_peer_invalid") from error
    try:
        try:
            return probe.recv(1, socket.MSG_PEEK | socket.MSG_DONTWAIT)
        except BlockingIOError:
            return None
        except OSError as error:
            raise ContentTaskBrokerRuntimeFailure("content_task_broker_peer_invalid") from error
    finally:
        try:
            probe.close()
        except OSError as error:
            raise ContentTaskBrokerRuntimeFailure("content_task_broker_cleanup_failed") from error


def _control_lifecycle_closed_v1(control: socket.socket) -> bool:
    try:
        value = control.recv(1, socket.MSG_PEEK | socket.MSG_DONTWAIT)
    except BlockingIOError:
        return False
    except OSError as error:
        raise ContentTaskBrokerRuntimeFailure("content_task_broker_protocol_invalid") from error
    return value == b""


def _enter_empty_network_namespace_v1(*, launcher_pid: int) -> None:
    """在任何 broker listener 或 Docker 动作前进入并验证新建空网络命名空间。"""

    if launcher_pid <= 0:
        raise ContentTaskBrokerRuntimeFailure("content_task_broker_peer_invalid")
    try:
        launcher_namespace = os.stat(f"/proc/{launcher_pid}/ns/net")
        unshare = getattr(os, "unshare", None)
        clone_newnet = int(getattr(os, "CLONE_NEWNET", 0x40000000))
        if callable(unshare):
            unshare(clone_newnet)
        else:
            libc = ctypes.CDLL(None, use_errno=True)
            if int(libc.unshare(ctypes.c_int(clone_newnet))) != 0:
                raise OSError(ctypes.get_errno(), "unshare failed")
        current_namespace = os.stat("/proc/self/ns/net")
        if (
            launcher_namespace.st_dev == current_namespace.st_dev
            and launcher_namespace.st_ino == current_namespace.st_ino
        ):
            raise OSError("network namespace unchanged")
        # sysfs 可能仍绑定宿主原网络视图；socket/ioctl 随当前进程的 netns 取事实。
        if {name for _index, name in socket.if_nameindex()} != {"lo"}:
            raise OSError("network interface inventory invalid")
        loopback_flags = _current_loopback_flags_v1()
        if loopback_flags & 0x1 or not loopback_flags & 0x8:
            raise OSError("loopback unexpectedly up")
        ipv4_routes = _read_fixed_small_file_v1(Path("/proc/net/route")).splitlines()
        ipv6_routes = _read_fixed_small_file_v1(Path("/proc/net/ipv6_route"))
        ipv6_addresses = _read_fixed_small_file_v1(Path("/proc/net/if_inet6"))
        if (
            _loopback_has_ipv4_address_v1()
            or ipv6_addresses
            or not _empty_network_routes_v1(ipv4_routes, ipv6_routes.splitlines())
        ):
            raise OSError("network address or route inventory invalid")
    except (AttributeError, OSError, TypeError, ValueError) as error:
        raise ContentTaskBrokerRuntimeFailure("content_task_broker_protocol_invalid") from error


def _current_loopback_flags_v1() -> int:
    """从当前 netns 的 IPv4 socket 读取 lo flags，不读取旧挂载的 sysfs。"""
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM | socket.SOCK_CLOEXEC)
    try:
        response = fcntl.ioctl(probe.fileno(), 0x8913, struct.pack("256s", b"lo"))
        return int(struct.unpack_from("H", response, 16)[0])
    finally:
        probe.close()


def _empty_network_routes_v1(ipv4_rows: Sequence[str], ipv6_rows: Sequence[str]) -> bool:
    """只接受空路由表及内核未配置 lo 的拒绝哨兵，不允许任何可路由条目。"""
    if ipv4_rows and (
        len(ipv4_rows) != 1
        or ipv4_rows[0].split() != [
            "Iface", "Destination", "Gateway", "Flags", "RefCnt", "Use", "Metric", "Mask", "MTU", "Window", "IRTT"
        ]
    ):
        return False
    if len(ipv6_rows) > 2:
        return False
    for row in ipv6_rows:
        fields = row.split()
        # Linux 未配置 IPv6 的新 netns 可展示两条 null/reject 哨兵；它们不在
        # rtnetlink 路由表中且无 RTF_UP。其余默认路由、地址、接口或 flags 均拒绝。
        if (
            len(fields) != 10
            or fields[:6] != ["0" * 32, "00", "0" * 32, "00", "0" * 32, "ffffffff"]
            or any(re.fullmatch(r"[0-9a-f]{8}", value) is None for value in fields[6:8])
            or fields[8:] != ["00200200", "lo"]
        ):
            return False
    return True


def _read_fixed_small_file_v1(path: Path) -> str:
    descriptor = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW)
    try:
        snapshot = os.fstat(descriptor)
        if not stat.S_ISREG(snapshot.st_mode) or not 0 <= snapshot.st_size <= _CONTROL_MAXIMUM_BYTES:
            raise OSError("fixed kernel file invalid")
        raw = os.read(descriptor, _CONTROL_MAXIMUM_BYTES + 1)
        if len(raw) > _CONTROL_MAXIMUM_BYTES:
            raise OSError("fixed kernel file oversized")
        return raw.decode("ascii", errors="strict").strip()
    finally:
        os.close(descriptor)


def _loopback_has_ipv4_address_v1() -> bool:
    if os.name != "posix" or not callable(getattr(fcntl, "ioctl", None)):
        raise OSError("fcntl ioctl unavailable")
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM | socket.SOCK_CLOEXEC)
    try:
        request = struct.pack("256s", b"lo")
        try:
            fcntl.ioctl(probe.fileno(), 0x8915, request)
        except OSError as error:
            if error.errno in {errno.EADDRNOTAVAIL, errno.ENODEV}:
                return False
            raise
        return True
    finally:
        probe.close()


def _require_host_port_v1(host: object) -> None:
    methods = (
        "load_locked_profile",
        "verify_parent_launch",
        "verify_parent_connection",
        "initialize_signature_snapshot",
        "launch_parser",
        "finish_parser",
        "scan_malware",
        "abort_active_child",
        "cleanup_operation",
    )
    if any(not callable(getattr(host, method, None)) for method in methods):
        raise TypeError("content task broker host port invalid")


def _require_child_handle_v1(
    child: object,
    *,
    task_code: str,
    task_ref: str,
) -> None:
    if (
        not isinstance(child, ContentBrokerChildHandleV1)
        or _CONTAINER_ID.fullmatch(child.container_id) is None
        or child.task_code != task_code
        or child.task_ref != task_ref
    ):
        raise ContentTaskBrokerRuntimeFailure("content_task_broker_child_failed")


def _required_text_v1(document: Mapping[str, object], field_name: str) -> str:
    value = document.get(field_name)
    if not isinstance(value, str) or not value:
        raise ContentTaskBrokerRuntimeFailure("content_task_broker_protocol_invalid")
    return value


def _require_uuidv7_v1(value: object, *, field_name: str) -> str:
    try:
        return require_uuidv7_v1(value, field_name=field_name)
    except KnowledgeContractError:
        raise ContentTaskBrokerRuntimeFailure("content_task_broker_protocol_invalid") from None


def _new_uuidv7_v1() -> str:
    try:
        return new_uuidv7_v1()
    except ValueError:
        raise ContentTaskBrokerRuntimeFailure("content_task_broker_protocol_invalid") from None


def _parse_canonical_utc_v1(value: str) -> datetime:
    if _CANONICAL_UTC.fullmatch(value) is None:
        raise ContentTaskBrokerRuntimeFailure("content_task_broker_time_observation_invalid")
    try:
        parsed = datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=UTC)
    except ValueError:
        raise ContentTaskBrokerRuntimeFailure("content_task_broker_time_observation_invalid") from None
    if _canonical_utc_v1(parsed) != value:
        raise ContentTaskBrokerRuntimeFailure("content_task_broker_time_observation_invalid")
    return parsed


def _canonical_utc_v1(value: datetime) -> str:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() != timedelta(0):
        raise ContentTaskBrokerRuntimeFailure("content_task_broker_signature_snapshot_invalid")
    return value.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _checked_add_ns_v1(value: int, increment: int) -> int:
    result = value + increment
    if result > UINT64_MAXIMUM:
        return UINT64_MAXIMUM
    return result


def _bounded_child_deadline_v1(
    *,
    started_ns: int,
    parent_deadline_ns: int,
    maximum_runtime_ns: int,
) -> int:
    started = _require_current_boottime_v1(started_ns)
    if (
        type(parent_deadline_ns) is not int
        or type(maximum_runtime_ns) is not int
        or not 1 <= parent_deadline_ns <= UINT64_MAXIMUM
        or maximum_runtime_ns < 1
    ):
        raise ContentTaskBrokerRuntimeFailure("content_task_broker_deadline_exhausted")
    deadline = min(parent_deadline_ns, _checked_add_ns_v1(started, maximum_runtime_ns))
    if deadline <= started:
        raise ContentTaskBrokerRuntimeFailure("content_task_broker_deadline_exhausted")
    return deadline


def _require_current_boottime_v1(value: object) -> int:
    if type(value) is not int or not 1 <= value <= UINT64_MAXIMUM:
        raise ContentTaskBrokerRuntimeFailure("content_task_broker_deadline_exhausted")
    return value


def _parse_wire_uint64_v1(value: object, *, failure_code: str) -> int:
    try:
        return parse_positive_uint64_decimal_v1(value)
    except ValueError:
        raise ContentTaskBrokerRuntimeFailure(failure_code) from None


def _digest_bytes_v1(value: bytes) -> str:
    return "sha256:" + hashlib.sha256(value).hexdigest()


def _canonical_inventory_bytes_v1(value: Sequence[Mapping[str, str]]) -> bytes:
    """固定二字符串字段数组的 JSON 即为同形 RFC 8785 字节。"""

    return json.dumps(
        list(value),
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


__all__ = ["ContentTaskBrokerRuntimeFailure", "run_broker_v1"]
