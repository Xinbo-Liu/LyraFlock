"""启动并监督一次宿主内容任务 broker 的固定 POSIX 子进程。"""

from __future__ import annotations

import ctypes
import errno
import hmac
import os
import re
import signal
import socket
import stat
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import ExitStack, suppress
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import MappingProxyType
from typing import Final, Protocol
from uuid import UUID

from agent_contracts.deployment.clamav import CLAMAV_SCANNER_GID_V1, CLAMAV_SCANNER_UID_V1
from agent_contracts.deployment.runtime_layout import (
    HOST_CONTROL_SECURE_PATH_V1,
    KNOWLEDGE_CONTENT_TASK_BROKER_ROOT_PATH,
    KNOWLEDGE_KBCTL_LAUNCH_PATH,
)
from agent_contracts.knowledge.primitives import (
    KnowledgeContractError,
    canonical_json_bytes_v1,
    decode_canonical_json_object_v1,
)
from host_filesystem.file_identity import (
    is_host_absolute_path_v1,
    link_unnamed_inode_at_v1,
    same_file_snapshot_v1,
)
from knowledge_base.adapters.execution._posix_scm_rights import (
    PosixScmRightsError,
    receive_seqpacket_v1,
    send_seqpacket_v1,
)
from knowledge_base.adapters.execution.deployment_paths import PRODUCTION_DEPLOYMENT_PATHS_V1, DeploymentPathsV1
from knowledge_base.adapters.execution.operation_authority_relay import (
    AUTHORITY_RELAY_DESCRIPTOR_V1,
    OperationAuthorityRelayV1,
)
from knowledge_base.domain.build.build_broker import (
    IMPORT_BUILD_WORKER_GID_V1,
    ImportBuildOperationKindV1,
    ImportBuildWorkerInputV1,
    ImportPackageIdentityContextBindingV1,
)
from knowledge_base.domain.execution.local_launcher import LocalLauncherFailure
from knowledge_base.domain.import_processing.document_parser import (
    DOCUMENT_PARSER_GID_V1,
    DOCUMENT_PARSER_SOCKET_FILES_V1,
    DOCUMENT_PARSER_UID_V1,
)
from knowledge_base.domain.import_processing.import_operation_identity import ImportOperationIdentityV1
from knowledge_base.ports.content_task_broker_host import (
    CONTENT_TASK_BROKER_EXEC_SELECTOR_V1,
    CONTENT_TASK_BROKER_NESTED_OWNER_DIRECTORY_V1,
)
from knowledge_base.ports.local_launcher import AuthorityLookup
from runtime_control.container_identity import is_full_docker_container_id_v1

__all__ = [
    "CONTENT_TASK_BROKER_PRODUCTION_ROOT_V1",
    "ContentTaskBrokerCapacityProbeV1",
    "ContentTaskBrokerNestedContainerOwnerV1",
    "ContentTaskBrokerNestedContainerRecoveryV1",
    "ContentTaskBrokerProcessFactoryV1",
    "ContentTaskBrokerProcessHandleV1",
    "PosixContentTaskBrokerProcessFactoryV1",
    "publish_content_task_broker_nested_container_id_v1",
    "publish_content_task_broker_nested_owner_v1",
    "reconcile_content_task_broker_operation_root_v1",
    "retire_content_task_broker_nested_owner_v1",
    "verify_content_task_broker_mount_source_v1",
    "verify_content_task_broker_operation_root_v1",
]

CONTENT_TASK_BROKER_PRODUCTION_ROOT_V1: Final[Path] = Path(KNOWLEDGE_CONTENT_TASK_BROKER_ROOT_PATH)

_LAUNCHER: Final[Path] = Path(KNOWLEDGE_KBCTL_LAUNCH_PATH)
_PARENT_SERVICE_CODE: Final[str] = "kb-import-build-worker"
_READY_NS: Final[int] = 30 * 1_000_000_000
_EXACT_CHILD_CLEANUP_ALLOWANCE_NS: Final[int] = 65 * 1_000_000_000
_CONTROLLED_STOP_MAXIMUM_NS: Final[int] = 120 * 1_000_000_000
_SIGKILL_REAP_ALLOWANCE_NS: Final[int] = 5 * 1_000_000_000
_IDENTITY_FD: Final[int] = 3
_CONTROL_FD: Final[int] = 4
_OPERATION_LOCK_FD: Final[int] = 5
_POSIX_SPAWN_SETSIGMASK: Final[int] = 0x08
_CONTROL_MAXIMUM_BYTES: Final[int] = 65_536
_IDENTITY_MAXIMUM_BYTES: Final[int] = 4_096
_OPERATION_IDENTITY_NAME: Final[str] = "operation-identity.json"
_NESTED_OWNER_RECORD_NAME: Final[str] = "owner.json"
_NESTED_OWNER_RECORD_PENDING_NAME: Final[str] = ".owner.json.pending"
_EXACT_CHILD_PATH: Final[str] = HOST_CONTROL_SECURE_PATH_V1
_DIGEST: Final[re.Pattern[str]] = re.compile(r"sha256:[0-9a-f]{64}")
_NESTED_TASK_REF: Final[re.Pattern[str]] = re.compile(
    r"(?:[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}|[0-9a-f]{64})"
)
_NESTED_TASK_CODES: Final[frozenset[str]] = frozenset({"kb-clamav-once", "kb-parser-once"})
_NESTED_LABEL_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "com.lyraflock-kb.candidate-lock-digest",
        "com.lyraflock-kb.operation-ref",
        "com.lyraflock-kb.task-code",
        "com.lyraflock-kb.task-ref",
    }
)
_BROKER_SOCKET_NAME: Final[str] = "broker.sock"
_PARSER_ROOT_NAME: Final[str] = "document-parser"
_MALWARE_ROOT_NAME: Final[str] = "malware"
_BINDING_ROOT_NAME: Final[str] = "binding-verification-records"
_SIGNATURE_SNAPSHOT_NAME: Final[str] = "clamav-signature-snapshot"
_SIGNATURE_SNAPSHOT_MEMBERS: Final[frozenset[str]] = frozenset({"bytecode.cvd", "daily.cvd", "main.cvd"})
_BINDING_FINAL_NAME: Final[re.Pattern[str]] = re.compile(
    r"clamav-signature-bundle-(?P<scan_ref>"
    r"[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12})\.json"
)
_BINDING_PENDING_NAME: Final[re.Pattern[str]] = re.compile(
    r"\.clamav-signature-bundle-(?P<scan_ref>"
    r"[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12})\.json\.pending"
)
_BROKER_RUNTIME_MEMBER_NAMES: Final[frozenset[str]] = frozenset(
    {
        _OPERATION_IDENTITY_NAME,
        CONTENT_TASK_BROKER_NESTED_OWNER_DIRECTORY_V1,
        _BROKER_SOCKET_NAME,
        _PARSER_ROOT_NAME,
        _MALWARE_ROOT_NAME,
        _BINDING_ROOT_NAME,
        _SIGNATURE_SNAPSHOT_NAME,
    }
)
_CANONICAL_MAXIMUM_BYTES: Final[int] = 524_288_000
_CAPACITY_METADATA_BYTES: Final[int] = 16_777_216


class ContentTaskBrokerCapacityProbeV1(Protocol):
    """只证明固定签名三文件与目标文件系统满足首次容量公式。"""

    def require_capacity(self, runtime_root: Path) -> None:
        """不足或任一身份不稳定时在创建 operation 目录前失败。

        参数:
            runtime_root（Path）表示待核验容量与身份的 broker 运行根。
        """


class ContentTaskBrokerProcessHandleV1(Protocol):
    """父引擎只观察一次子进程的绑定、就绪、ACK、存活和回收。"""

    @property
    def pid(self) -> int: ...

    @property
    def operation_directory(self) -> Path: ...

    def require_task_input(self, task_input: ImportBuildWorkerInputV1) -> None:
        """证明 handle 精确绑定当前资料导入父工作。

        参数:
            task_input（ImportBuildWorkerInputV1）表示父引擎持有的资料处理任务。
        """

    def wait_until_ready(self) -> None:
        """等待固定三项父容器 mount source 就绪。"""

    def acknowledge_parent(self, *, container_id: str, image_manifest_digest: str) -> None:
        """发送固定六字段父身份并逐项核对 ACK。

        参数:
            container_id（str）表示父容器的完整不可缩写标识。
            image_manifest_digest（str）表示父镜像的清单摘要。
        """

    def is_running(self) -> bool:
        """无阻塞观察精确子 PID 是否仍存活。

        返回:
            bool: 子进程仍运行时为真。
        """

    def close_and_reap(self) -> int:
        """关闭 FD4、回收精确子 PID 并证明 operation 根清理。

        返回:
            int: 已回收子进程的退出码。
        """


class ContentTaskBrokerProcessFactoryV1(Protocol):
    """只接受类型化父工作；路径、argv、环境和 FD 编号均不可注入。"""

    @property
    def runtime_root(self) -> Path: ...

    def start(self, task_input: ImportBuildWorkerInputV1) -> ContentTaskBrokerProcessHandleV1:
        """形成 sealed 身份 FD3、控制 FD4、同 OFD 存活锁 FD5 与当前权限通道 FD6 后 fresh-exec。

        参数:
            task_input（ImportBuildWorkerInputV1）表示需交给独立 broker 的父任务。

        返回:
            ContentTaskBrokerProcessHandleV1: 精确绑定所启动子进程的句柄。
        """


class _CheckedRuntimeFunctionV1:
    """把动态系统函数收窄为返回真实整数的可配置调用入口。"""

    def __init__(self, value: object) -> None:
        if not callable(value):
            raise LocalLauncherFailure("content_task_broker_process_capability_unavailable")
        self._function: Callable[..., object] = value

    def configure(self, *, argtypes: tuple[object, ...], restype: object) -> None:
        """给 ctypes 函数登记参数和结果类型，配置失败时停止启动。"""

        argument_types_attribute = "argtypes"
        result_type_attribute = "restype"
        try:
            setattr(self._function, argument_types_attribute, argtypes)
            setattr(self._function, result_type_attribute, restype)
        except (AttributeError, TypeError, ValueError) as error:
            raise LocalLauncherFailure("content_task_broker_process_capability_unavailable") from error

    def __call__(self, *arguments: object) -> int:
        """调用动态函数并拒绝非整数 ABI 结果。"""

        result = self._function(*arguments)
        if type(result) is not int:
            raise LocalLauncherFailure("content_task_broker_process_capability_unavailable")
        return result


def _operation_identity_from_task_input_v1(
    task_input: ImportBuildWorkerInputV1,
) -> ImportOperationIdentityV1:
    """从类型化父任务提取领域身份，并映射 launcher 的固定失败码。"""

    binding = task_input.authority_binding if isinstance(task_input, ImportBuildWorkerInputV1) else None
    if (
        not isinstance(task_input, ImportBuildWorkerInputV1)
        or task_input.operation_kind is not ImportBuildOperationKindV1.IMPORT_PACKAGE_PROCESSING
        or not isinstance(binding, ImportPackageIdentityContextBindingV1)
    ):
        raise LocalLauncherFailure("content_task_broker_operation_identity_invalid")
    try:
        return ImportOperationIdentityV1(
            operation_ref=binding.operation_ref,
            parent_started_boottime_ns=task_input.preclaim_boottime_ns,
            parent_deadline_boottime_ns=task_input.operation_deadline_boottime_ns,
        )
    except KnowledgeContractError as error:
        raise LocalLauncherFailure("content_task_broker_operation_identity_invalid") from error


@dataclass(slots=True)
class _OperationRootCleanupProgressV1:
    """记录已经发生的 identity 和目录删除，供同一 owner 继续同步与收尾。"""

    identity_removed: bool = False
    directory_removed: bool = False


@dataclass(frozen=True, slots=True)
class _BrokerRuntimeCleanupEntryV1:
    """一次已验真的 operation 相对成员，按叶到根顺序精确删除。"""

    relative_parts: tuple[str, ...]
    snapshot: os.stat_result
    directory: bool
    expected_link_count: int | None = None


@dataclass(frozen=True, slots=True)
class ContentTaskBrokerNestedContainerOwnerV1:
    """由 operation identity 授权的一次 nested Docker 精确恢复记录。"""

    operation_ref: str
    operation_identity_digest: str
    task_code: str
    task_ref: str
    image_reference: str
    labels: Mapping[str, str]
    container_id: str | None = None

    def __post_init__(self) -> None:
        """冻结前核验 owner 字段、标签与可选完整容器标识的一致性。"""

        labels = dict(self.labels) if isinstance(self.labels, Mapping) else {}
        image_digest = self.image_reference.rpartition("@")[2] if isinstance(self.image_reference, str) else ""
        container_id = self.container_id
        if (
            not isinstance(self.operation_ref, str)
            or not _is_uuidv7_v1(self.operation_ref)
            or not isinstance(self.operation_identity_digest, str)
            or _DIGEST.fullmatch(self.operation_identity_digest) is None
            or not isinstance(self.task_code, str)
            or self.task_code not in _NESTED_TASK_CODES
            or not isinstance(self.task_ref, str)
            or _NESTED_TASK_REF.fullmatch(self.task_ref) is None
            or not isinstance(self.image_reference, str)
            or _DIGEST.fullmatch(image_digest) is None
            or any(not isinstance(key, str) or not isinstance(value, str) for key, value in labels.items())
            or set(labels) != _NESTED_LABEL_FIELDS
            or labels.get("com.lyraflock-kb.operation-ref") != self.operation_ref
            or labels.get("com.lyraflock-kb.task-code") != self.task_code
            or labels.get("com.lyraflock-kb.task-ref") != self.task_ref
            or _DIGEST.fullmatch(labels.get("com.lyraflock-kb.candidate-lock-digest", "")) is None
            or container_id is not None
            and not is_full_docker_container_id_v1(container_id)
        ):
            raise ValueError("nested container owner")
        object.__setattr__(self, "labels", MappingProxyType(labels))

    @property
    def canonical_bytes(self) -> bytes:
        """生成可签名、可逐字节复核的规范 owner 记录。

        返回:
            bytes: 字段顺序和编码稳定的 JSON 字节。
        """

        body = {
            "schema_version": 1,
            "operation_ref": self.operation_ref,
            "operation_identity_digest": self.operation_identity_digest,
            "task_code": self.task_code,
            "task_ref": self.task_ref,
            "image_reference": self.image_reference,
            "labels": dict(self.labels),
            "container_id": self.container_id,
        }
        return canonical_json_bytes_v1(body)


type ContentTaskBrokerNestedContainerRecoveryV1 = Callable[
    [
        ContentTaskBrokerNestedContainerOwnerV1,
        Callable[[str], ContentTaskBrokerNestedContainerOwnerV1],
    ],
    None,
]


@dataclass(slots=True)
class _OwnershipSignalMaskV1:
    """只在 PID/FD owner 交接临界区暂时屏蔽可处理的终止信号。"""

    previous: set[signal.Signals]
    active: bool = True

    def restore(self) -> None:
        if not self.active:
            return
        try:
            signal.pthread_sigmask(signal.SIG_SETMASK, self.previous)
        except (OSError, RuntimeError, ValueError) as error:
            raise LocalLauncherFailure("content_task_broker_cleanup_failed") from error
        self.active = False


def _block_ownership_transfer_signals_v1() -> _OwnershipSignalMaskV1:
    """只在 POSIX owner 交接窗口屏蔽当前线程的可处理终止信号。"""

    pthread_sigmask = getattr(signal, "pthread_sigmask", None)
    if not callable(pthread_sigmask):
        raise LocalLauncherFailure("content_task_broker_process_capability_unavailable")
    try:
        previous = pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT, signal.SIGTERM})
    except (OSError, RuntimeError, ValueError) as error:
        raise LocalLauncherFailure("content_task_broker_process_capability_unavailable") from error
    return _OwnershipSignalMaskV1(set(previous))


@dataclass(slots=True)
class _PosixContentTaskBrokerProcessHandleV1:
    """持有唯一 broker PID、FD4 与 operation 根，拒绝模糊回收。"""

    pid: int
    operation_directory: Path
    _control: socket.socket
    _operation: ImportOperationIdentityV1
    _runtime_root_snapshot: os.stat_result
    _operation_directory_snapshot: os.stat_result
    _operation_identity_snapshot: os.stat_result
    _boottime_ns: Callable[[], int]
    _deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1
    _nested_container_recovery: ContentTaskBrokerNestedContainerRecoveryV1 | None = None
    _authority_relay: OperationAuthorityRelayV1 | None = None
    _wait_status: int | None = None
    _acknowledged: bool = False
    _control_closed: bool = False
    _control_close_failed: bool = False
    _operation_root_cleaned: bool = False
    _operation_identity_removed: bool = False
    _operation_directory_removed: bool = False
    _sigkill_sent: bool = False

    def require_task_input(self, task_input: ImportBuildWorkerInputV1) -> None:
        """重新从父输入推导身份，禁止 factory 把另一操作的 PID/路径混入。"""

        expected = _operation_identity_from_task_input_v1(task_input)
        if (
            expected != self._operation
            or self.operation_directory != self.operation_directory.parent / expected.operation_ref
            or _DIGEST.fullmatch(self._operation.digest) is None
        ):
            raise LocalLauncherFailure("content_task_broker_process_identity_invalid")

    def wait_until_ready(self) -> None:
        """在固定 30 秒和父 deadline 的较早者前证明三项 source 就绪。"""

        wall_deadline = time.monotonic_ns() + _READY_NS
        ready_deadline = min(
            self._operation.parent_deadline_boottime_ns,
            _uint64_v1(self._boottime_ns()) + _READY_NS,
        )
        identity_path = self.operation_directory / _OPERATION_IDENTITY_NAME
        socket_path = self.operation_directory / "broker.sock"
        parser_root = self.operation_directory / "document-parser"
        while True:
            if not self.is_running():
                raise LocalLauncherFailure("content_task_broker_exited_before_ready")
            try:
                verify_content_task_broker_operation_root_v1(
                    self.operation_directory.parent,
                    operation_ref=self._operation.operation_ref,
                )
                if (
                    not _same_object_identity_v1(
                        self._runtime_root_snapshot,
                        os.lstat(self.operation_directory.parent),
                    )
                    or not _same_object_identity_v1(
                        self._operation_directory_snapshot,
                        os.lstat(self.operation_directory),
                    )
                    or not same_file_snapshot_v1(
                        self._operation_identity_snapshot,
                        os.lstat(identity_path),
                    )
                    or not hmac.compare_digest(
                        _read_identity_file_v1(identity_path),
                        self._operation.canonical_bytes,
                    )
                ):
                    raise LocalLauncherFailure("content_task_broker_operation_identity_changed")
                verify_content_task_broker_mount_source_v1(
                    parser_root,
                    source_kind="document_parser_socket_root",
                )
                verify_content_task_broker_mount_source_v1(
                    socket_path,
                    source_kind="content_task_broker_socket",
                )
                return
            except FileNotFoundError:
                pass
            except LocalLauncherFailure:
                raise
            except OSError as error:
                if identity_path.exists() and parser_root.exists() and socket_path.exists():
                    raise LocalLauncherFailure("content_task_broker_ready_identity_invalid") from error
            if _uint64_v1(self._boottime_ns()) >= ready_deadline or time.monotonic_ns() >= wall_deadline:
                raise LocalLauncherFailure("content_task_broker_ready_timeout")
            time.sleep(0.05)

    def acknowledge_parent(self, *, container_id: str, image_manifest_digest: str) -> None:
        """发送六字段身份，只接受无 FD、规范且逐项相同的七字段 ACK。"""

        if (
            self._acknowledged
            or not is_full_docker_container_id_v1(container_id)
            or _DIGEST.fullmatch(image_manifest_digest) is None
            or not self.is_running()
        ):
            raise LocalLauncherFailure("content_task_broker_parent_identity_invalid")
        parent_identity = {
            "operation_identity_digest": self._operation.digest,
            "operation_ref": self._operation.operation_ref,
            "parent_container_id": container_id,
            "parent_image_manifest_digest": image_manifest_digest,
            "parent_service_code": _PARENT_SERVICE_CODE,
            "schema_version": 1,
        }
        remaining_ns = self._operation.parent_deadline_boottime_ns - _uint64_v1(self._boottime_ns())
        if remaining_ns <= 0:
            raise LocalLauncherFailure("content_task_broker_parent_ack_timeout")
        self._control.settimeout(min(30.0, remaining_ns / 1_000_000_000))
        try:
            send_seqpacket_v1(
                self._control,
                canonical_json_bytes_v1(parent_identity),
                maximum_payload_bytes=_CONTROL_MAXIMUM_BYTES,
            )
            raw, descriptors = receive_seqpacket_v1(
                self._control,
                maximum_payload_bytes=_CONTROL_MAXIMUM_BYTES,
                maximum_descriptors=0,
            )
            if descriptors:
                raise LocalLauncherFailure("content_task_broker_parent_ack_invalid")
            ack = decode_canonical_json_object_v1(raw, field_name="content task broker parent ack")
        except TimeoutError as error:
            raise LocalLauncherFailure("content_task_broker_parent_ack_timeout") from error
        except (KnowledgeContractError, OSError, PosixScmRightsError) as error:
            raise LocalLauncherFailure("content_task_broker_parent_ack_invalid") from error
        finally:
            with suppress(OSError):
                self._control.settimeout(None)
        if dict(ack) != {**parent_identity, "acknowledged": True}:
            raise LocalLauncherFailure("content_task_broker_parent_ack_invalid")
        self._acknowledged = True

    def is_running(self) -> bool:
        """只用 waitpid(WNOHANG) 观察本 factory 创建且未回收的精确 PID。"""

        if self._wait_status is not None:
            return False
        try:
            observed_pid, status = os.waitpid(self.pid, os.WNOHANG)
        except ChildProcessError as error:
            raise LocalLauncherFailure("content_task_broker_process_identity_lost") from error
        except OSError as error:
            raise LocalLauncherFailure("content_task_broker_process_observation_failed") from error
        if observed_pid == 0:
            return True
        if observed_pid != self.pid:
            raise LocalLauncherFailure("content_task_broker_process_identity_lost")
        self._wait_status = status
        return False

    def close_and_reap(self) -> int:
        """关闭 FD4、回收精确 PID，并在每次调用重试尚未完成的 operation 清理。"""

        if not self._control_closed:
            self._control_closed = True
            try:
                self._control.close()
            except OSError:
                self._control_close_failed = True
        if self._authority_relay is not None:
            self._authority_relay.close()
        if self._wait_status is None:
            self._wait_for_exit_v1()
        if self._wait_status is None:
            raise LocalLauncherFailure("content_task_broker_process_identity_lost")
        if not self._operation_root_cleaned:
            self._cleanup_operation_root_v1()
            self._operation_root_cleaned = True
        if self._control_close_failed:
            raise LocalLauncherFailure("content_task_broker_control_close_failed")
        return os.waitstatus_to_exitcode(self._wait_status)

    def _wait_for_exit_v1(self) -> None:
        if not self._sigkill_sent:
            wall_deadline = time.monotonic_ns() + _controlled_stop_grace_ns_v1(
                self._operation,
                current_boottime_ns=_uint64_v1(self._boottime_ns()),
            )
            while self.is_running() and time.monotonic_ns() < wall_deadline:
                time.sleep(0.05)
            if self.is_running():
                with suppress(ProcessLookupError):
                    os.kill(self.pid, signal.SIGTERM)
                # broker 将 TERM 转换为统一关闭请求；该宽限覆盖一次精确 Docker
                # rm 及不存在性回读，不能再用短固定等待打断唯一子容器账本。
                wall_deadline = time.monotonic_ns() + _EXACT_CHILD_CLEANUP_ALLOWANCE_NS
                while self.is_running() and time.monotonic_ns() < wall_deadline:
                    time.sleep(0.05)
            if self.is_running():
                with suppress(ProcessLookupError):
                    os.kill(self.pid, signal.SIGKILL)
                self._sigkill_sent = True
        # SIGKILL 不能保证 D-state 子进程立刻可回收；只用 WNOHANG 有界等待，
        # 超时后保留 handle 的精确 PID 所有权，允许调用方稍后重试。
        if self._sigkill_sent and self._wait_status is None:
            wall_deadline = time.monotonic_ns() + _SIGKILL_REAP_ALLOWANCE_NS
            while self.is_running() and time.monotonic_ns() < wall_deadline:
                time.sleep(0.05)
            if self.is_running():
                raise LocalLauncherFailure("content_task_broker_process_reap_timeout")

    def _cleanup_operation_root_v1(self) -> None:
        """持锁复用统一闭集清理，并保留可重试的精确中间态。"""

        progress = _OperationRootCleanupProgressV1(
            identity_removed=self._operation_identity_removed,
            directory_removed=self._operation_directory_removed,
        )
        try:
            _cleanup_content_task_broker_operation_root_v1(
                runtime_root=self.operation_directory.parent,
                operation=self._operation,
                progress=progress,
                expected_runtime_root=self._runtime_root_snapshot,
                expected_operation_directory=self._operation_directory_snapshot,
                expected_identity=self._operation_identity_snapshot,
                # PID 已被同一 handle 回收；持主账本的 external reconcile 可能
                # 已移除精确根；稳定根下的 absent 仍须完成父目录同步。
                allow_absent=True,
                nested_container_recovery=self._nested_container_recovery,
                deployment_paths=self._deployment_paths,
            )
        finally:
            self._operation_identity_removed = progress.identity_removed
            self._operation_directory_removed = progress.directory_removed


@dataclass(frozen=True, slots=True)
class PosixContentTaskBrokerProcessFactoryV1:
    """用固定 cwd、FD3/FD4/FD5/FD6、zipapp selector 和最小环境 fresh-exec broker。"""

    runtime_root: Path
    boottime_ns: Callable[[], int]
    deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1
    capacity_probe: ContentTaskBrokerCapacityProbeV1 | None = None
    nested_container_recovery: ContentTaskBrokerNestedContainerRecoveryV1 | None = None
    broker_executable: Path | None = None
    authority_lookup: AuthorityLookup | None = None
    _cleanup_debts: list[ContentTaskBrokerProcessHandleV1] = field(
        default_factory=list,
        init=False,
        repr=False,
        compare=False,
    )

    def start(self, task_input: ImportBuildWorkerInputV1) -> ContentTaskBrokerProcessHandleV1:
        """创建受管身份并把已 spawn PID、FD4 与 operation 根原子移交给 handle。

        参数:
            task_input（ImportBuildWorkerInputV1）表示需由一次性 broker 执行的父任务。

        返回:
            ContentTaskBrokerProcessHandleV1: 持有子进程与受管目录所有权的句柄。
        """

        _require_root_process_capability_v1()
        self._drain_cleanup_debts_v1()
        _require_managed_runtime_root_v1(self.runtime_root, deployment_paths=self.deployment_paths)
        executable = self.broker_executable or self.deployment_paths.host_path(_LAUNCHER)
        _require_launcher_v1(executable)
        if self.nested_container_recovery is not None and not callable(self.nested_container_recovery):
            raise LocalLauncherFailure("content_task_broker_process_capability_unavailable")
        operation = _operation_identity_from_task_input_v1(task_input)
        current = _uint64_v1(self.boottime_ns())
        if not operation.parent_started_boottime_ns <= current < operation.parent_deadline_boottime_ns:
            raise LocalLauncherFailure("content_task_broker_operation_identity_invalid")
        capacity_probe = self.capacity_probe or _PosixContentTaskBrokerCapacityProbeV1()
        if not callable(getattr(capacity_probe, "require_capacity", None)):
            raise LocalLauncherFailure("content_task_broker_capacity_probe_invalid")
        capacity_probe.require_capacity(self.runtime_root)

        root_snapshot = os.lstat(self.runtime_root)
        operation_directory = self.runtime_root / operation.operation_ref
        identity_path = operation_directory / _OPERATION_IDENTITY_NAME
        directory_snapshot: os.stat_result | None = None
        identity_snapshot: os.stat_result | None = None
        operation_created = False
        identity_created = False
        identity_descriptor: int | None = None
        identity_lock_descriptor: int | None = None
        control_parent: socket.socket | None = None
        control_child: socket.socket | None = None
        authority_relay: OperationAuthorityRelayV1 | None = None
        process_pid: int | None = None
        transferred_handle: _PosixContentTaskBrokerProcessHandleV1 | None = None
        ownership_signal_mask: _OwnershipSignalMaskV1 | None = None
        try:
            _create_operation_directory_v1(operation_directory, deployment_paths=self.deployment_paths)
            operation_created = True
            directory_snapshot = os.lstat(operation_directory)
            _write_operation_identity_v1(
                identity_path, operation.canonical_bytes, deployment_paths=self.deployment_paths
            )
            identity_created = True
            identity_snapshot = os.lstat(identity_path)
            verify_content_task_broker_operation_root_v1(
                self.runtime_root,
                operation_ref=operation.operation_ref,
            )
            verify_content_task_broker_mount_source_v1(
                identity_path,
                source_kind="import_operation_identity",
            )
            if not hmac.compare_digest(
                _read_identity_file_v1(identity_path),
                operation.canonical_bytes,
            ):
                raise LocalLauncherFailure("content_task_broker_operation_identity_changed")
            identity_lock_descriptor = _open_locked_operation_identity_v1(
                identity_path,
                expected_runtime_root=root_snapshot,
                expected_operation_directory=directory_snapshot,
                expected_snapshot=identity_snapshot,
                expected_payload=operation.canonical_bytes,
            )

            identity_descriptor = _sealed_identity_v1(operation.canonical_bytes)
            control_parent, control_child = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
            control_parent.set_inheritable(False)
            control_child.set_inheritable(False)
            authority_relay = OperationAuthorityRelayV1(
                operation=operation, deployment_paths=self.deployment_paths, boottime_ns=self.boottime_ns,
                authority_lookup=self.authority_lookup,
            )
            ownership_signal_mask = _block_ownership_transfer_signals_v1()
            # FD5 已逐项比对创建期 inode；spawn 前再次拒绝整个运行根被换绑。
            self.deployment_paths.require_unchanged()
            spawned_process = _spawn_v1(
                operation_directory=operation_directory,
                identity_descriptor=identity_descriptor,
                control_descriptor=control_child.fileno(),
                authority_descriptor=authority_relay.child_descriptor,
                identity_lock_descriptor=identity_lock_descriptor,
                child_signal_mask=ownership_signal_mask.previous,
                deployment_paths=self.deployment_paths,
                executable=self.broker_executable,
            )
            process_pid = spawned_process.pid
            if directory_snapshot is None or identity_snapshot is None:
                raise LocalLauncherFailure("content_task_broker_process_identity_invalid")
            handle = _PosixContentTaskBrokerProcessHandleV1(
                pid=process_pid,
                operation_directory=operation_directory,
                _control=control_parent,
                _operation=operation,
                _runtime_root_snapshot=root_snapshot,
                _operation_directory_snapshot=directory_snapshot,
                _operation_identity_snapshot=identity_snapshot,
                _boottime_ns=self.boottime_ns,
                _deployment_paths=self.deployment_paths,
                _nested_container_recovery=self.nested_container_recovery,
                _authority_relay=authority_relay,
            )
            transferred_handle = handle
            authority_relay = None
            # 从这里开始，PID、FD4 与 operation 根只由 handle 回收。
            process_pid = None
            control_parent = None
            operation_created = False
            identity_created = False
            transferred_control_child = control_child
            transferred_identity_descriptor = identity_descriptor
            transferred_identity_lock_descriptor = identity_lock_descriptor
            control_child = None
            identity_descriptor = None
            identity_lock_descriptor = None
            _finish_spawn_ownership_transfer_v1(
                transferred_control_child,
                transferred_identity_descriptor,
                handle,
                identity_lock_descriptor=transferred_identity_lock_descriptor,
                spawn_source_close_error=spawned_process.source_close_error,
            )
            ownership_signal_mask.restore()
            ownership_signal_mask = None
            assert handle._authority_relay is not None
            handle._authority_relay.start(broker_pid=handle.pid)
            return handle
        except BaseException:
            cleanup_failure: BaseException | None = None
            if transferred_handle is not None:
                source_cleanup_error = _close_optional_spawn_parent_sources_v1(
                    control_child,
                    identity_descriptor,
                    identity_lock_descriptor,
                )
                control_child = None
                identity_descriptor = None
                identity_lock_descriptor = None
                if source_cleanup_error is not None:
                    cleanup_failure = source_cleanup_error
                # source FD 收尾与首次 handle 清理可能同时失败；handle 仍由
                # factory 持有并在抛错前重试，不能退回已经清空的原始局部所有权。
                try:
                    transferred_handle.close_and_reap()
                except BaseException as handle_cleanup_error:
                    if cleanup_failure is None:
                        cleanup_failure = handle_cleanup_error
                if cleanup_failure is not None:
                    self._retain_cleanup_debt_v1(transferred_handle)
                    raise LocalLauncherFailure("content_task_broker_cleanup_failed") from cleanup_failure
                raise
            if process_pid is not None:
                if (
                    control_parent is None
                    or control_child is None
                    or identity_descriptor is None
                    or identity_lock_descriptor is None
                    or directory_snapshot is None
                    or identity_snapshot is None
                ):
                    raise LocalLauncherFailure("content_task_broker_process_identity_lost") from None
                # spawn 已返回而常规 handle 尚未完成构造时也立即形成同一种
                # 精确 owner；异常信号不能把该极窄窗口退化为阻塞 waitpid。
                emergency_handle = _PosixContentTaskBrokerProcessHandleV1(
                    pid=process_pid,
                    operation_directory=operation_directory,
                    _control=control_parent,
                    _operation=operation,
                    _runtime_root_snapshot=root_snapshot,
                    _operation_directory_snapshot=directory_snapshot,
                    _operation_identity_snapshot=identity_snapshot,
                    _boottime_ns=self.boottime_ns,
                    _deployment_paths=self.deployment_paths,
                    _nested_container_recovery=self.nested_container_recovery,
                    _authority_relay=authority_relay,
                )
                authority_relay = None
                process_pid = None
                control_parent = None
                operation_created = False
                identity_created = False
                source_close_error = _close_optional_spawn_parent_sources_v1(
                    control_child,
                    identity_descriptor,
                    identity_lock_descriptor,
                )
                control_child = None
                identity_descriptor = None
                identity_lock_descriptor = None
                try:
                    emergency_handle.close_and_reap()
                except BaseException as handle_cleanup_error:
                    self._retain_cleanup_debt_v1(emergency_handle)
                    raise LocalLauncherFailure("content_task_broker_cleanup_failed") from handle_cleanup_error
                if source_close_error is not None:
                    raise LocalLauncherFailure("content_task_broker_descriptor_cleanup_failed") from source_close_error
                raise
            if authority_relay is not None:
                try:
                    authority_relay.close()
                except BaseException as relay_cleanup_error:
                    cleanup_failure = relay_cleanup_error
            for open_socket in (control_child, control_parent):
                if open_socket is None:
                    continue
                try:
                    open_socket.close()
                except OSError as close_error:
                    if cleanup_failure is None:
                        cleanup_failure = close_error
            descriptor_close_error = _close_descriptors_v1(
                identity_descriptor,
                identity_lock_descriptor,
            )
            if descriptor_close_error is not None and cleanup_failure is None:
                cleanup_failure = descriptor_close_error
            if operation_created:
                try:
                    _cleanup_untransferred_operation_root_v1(
                        runtime_root=self.runtime_root,
                        root_snapshot=root_snapshot,
                        directory_snapshot=directory_snapshot,
                        identity_snapshot=identity_snapshot,
                        operation=operation,
                        identity_created=identity_created,
                        deployment_paths=self.deployment_paths,
                    )
                except BaseException as operation_cleanup_error:
                    if cleanup_failure is None:
                        cleanup_failure = operation_cleanup_error
            if cleanup_failure is not None:
                raise LocalLauncherFailure("content_task_broker_cleanup_failed") from cleanup_failure
            raise
        finally:
            if ownership_signal_mask is not None:
                ownership_signal_mask.restore()

    def _retain_cleanup_debt_v1(self, handle: ContentTaskBrokerProcessHandleV1) -> None:
        """保留仍持有精确 PID/FD/root 的 handle，直到同一 factory 后续清理成功。"""

        if all(existing is not handle for existing in self._cleanup_debts):
            self._cleanup_debts.append(handle)

    def _drain_cleanup_debts_v1(self) -> None:
        """在任何新副作用前重试既有 handle；失败项保持登记并阻断新启动。"""

        first_failure: BaseException | None = None
        retained: list[ContentTaskBrokerProcessHandleV1] = []
        for handle in tuple(self._cleanup_debts):
            try:
                handle.close_and_reap()
            except BaseException as error:
                retained.append(handle)
                if first_failure is None:
                    first_failure = error
        self._cleanup_debts[:] = retained
        if first_failure is not None:
            raise LocalLauncherFailure("content_task_broker_cleanup_failed") from first_failure


def _cleanup_untransferred_operation_root_v1(
    *,
    runtime_root: Path,
    root_snapshot: os.stat_result,
    directory_snapshot: os.stat_result | None,
    identity_snapshot: os.stat_result | None,
    operation: ImportOperationIdentityV1,
    identity_created: bool,
    deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
) -> None:
    """按创建期快照复用统一闭集清理，拒绝接管任何未登记成员。"""

    if directory_snapshot is None or (identity_created and identity_snapshot is None):
        raise LocalLauncherFailure("content_task_broker_operation_identity_changed")
    _cleanup_content_task_broker_operation_root_v1(
        runtime_root=runtime_root,
        operation=operation,
        progress=_OperationRootCleanupProgressV1(),
        expected_runtime_root=root_snapshot,
        expected_operation_directory=directory_snapshot,
        expected_identity=identity_snapshot if identity_created else None,
        allow_absent=False,
        identity_required=identity_created,
        deployment_paths=deployment_paths,
    )


def publish_content_task_broker_nested_owner_v1(
    operation_root_descriptor: int,
    owner: ContentTaskBrokerNestedContainerOwnerV1,
) -> None:
    """在任何 nested Docker create 前原子发布唯一规范 owner record。

    参数:
        operation_root_descriptor（int）表示已校验 operation 根的目录描述符。
        owner（ContentTaskBrokerNestedContainerOwnerV1）表示尚未绑定容器标识的 owner 记录。
    """

    if not isinstance(owner, ContentTaskBrokerNestedContainerOwnerV1) or owner.container_id is not None:
        raise LocalLauncherFailure("content_task_broker_operation_identity_changed")
    directory_descriptor = _open_nested_owner_directory_v1(operation_root_descriptor)
    try:
        if os.listdir(directory_descriptor):
            raise LocalLauncherFailure("content_task_broker_operation_identity_changed")
        _publish_nested_owner_file_v1(
            directory_descriptor,
            pending_name=_NESTED_OWNER_RECORD_PENDING_NAME,
            target_name=_NESTED_OWNER_RECORD_NAME,
            payload=owner.canonical_bytes,
        )
    finally:
        _close_nested_descriptor_v1(directory_descriptor)


def publish_content_task_broker_nested_container_id_v1(
    operation_root_descriptor: int,
    owner: ContentTaskBrokerNestedContainerOwnerV1,
    container_id: str,
) -> ContentTaskBrokerNestedContainerOwnerV1:
    """在任何 destructive remove 前幂等地持久化完整容器 ID。

    参数:
        operation_root_descriptor（int）表示已校验 operation 根的目录描述符。
        owner（ContentTaskBrokerNestedContainerOwnerV1）表示待绑定容器标识的 owner 记录。
        container_id（str）表示 Docker 返回的完整容器标识。

    返回:
        ContentTaskBrokerNestedContainerOwnerV1: 已绑定完整容器标识的持久化记录。
    """

    if (
        not isinstance(owner, ContentTaskBrokerNestedContainerOwnerV1)
        or owner.container_id is not None
        or not is_full_docker_container_id_v1(container_id)
    ):
        raise LocalLauncherFailure("content_task_broker_operation_identity_changed")
    directory_descriptor = _open_nested_owner_directory_v1(operation_root_descriptor)
    try:
        members = set(os.listdir(directory_descriptor))
        if (
            _NESTED_OWNER_RECORD_NAME not in members
            or not members.issubset({_NESTED_OWNER_RECORD_NAME, _NESTED_OWNER_RECORD_PENDING_NAME})
        ):
            raise LocalLauncherFailure("content_task_broker_operation_identity_changed")
        current = _read_nested_owner_record_v1(directory_descriptor)
        if replace(current, container_id=None) != owner:
            raise LocalLauncherFailure("content_task_broker_operation_identity_changed")
        bound_owner = replace(owner, container_id=container_id)
        if _NESTED_OWNER_RECORD_PENDING_NAME in members:
            pending = _parse_nested_owner_record_v1(
                _read_nested_owner_file_v1(
                    directory_descriptor,
                    _NESTED_OWNER_RECORD_PENDING_NAME,
                    _IDENTITY_MAXIMUM_BYTES,
                )
            )
            _require_nested_pending_replacement_v1(current, pending)
            if pending != bound_owner:
                raise LocalLauncherFailure("content_task_broker_operation_identity_changed")
            _promote_nested_pending_owner_v1(directory_descriptor, pending)
            return pending
        if current.container_id is not None:
            if current != bound_owner:
                raise LocalLauncherFailure("content_task_broker_operation_identity_changed")
            return current
        _replace_nested_owner_record_v1(
            directory_descriptor,
            payload=bound_owner.canonical_bytes,
        )
        return bound_owner
    finally:
        _close_nested_descriptor_v1(directory_descriptor)


def retire_content_task_broker_nested_owner_v1(
    operation_root_descriptor: int,
    owner: ContentTaskBrokerNestedContainerOwnerV1,
) -> None:
    """仅在外部已证明容器 absent 后精确退休 ID 与 owner record。

    参数:
        operation_root_descriptor（int）表示已校验 operation 根的目录描述符。
        owner（ContentTaskBrokerNestedContainerOwnerV1）表示已完成外部清理的 owner 记录。
    """

    if not isinstance(owner, ContentTaskBrokerNestedContainerOwnerV1):
        raise LocalLauncherFailure("content_task_broker_operation_identity_changed")
    directory_descriptor = _open_nested_owner_directory_v1(operation_root_descriptor)
    deletion_started = False
    try:
        members = set(os.listdir(directory_descriptor))
        if not members:
            return
        if not members.issubset({_NESTED_OWNER_RECORD_NAME, _NESTED_OWNER_RECORD_PENDING_NAME}):
            raise LocalLauncherFailure("content_task_broker_operation_identity_changed")
        if _NESTED_OWNER_RECORD_NAME not in members:
            raise LocalLauncherFailure("content_task_broker_operation_identity_changed")
        current = _read_nested_owner_record_v1(directory_descriptor)
        pending: ContentTaskBrokerNestedContainerOwnerV1 | None = None
        if _NESTED_OWNER_RECORD_PENDING_NAME in members:
            pending = _parse_nested_owner_record_v1(
                _read_nested_owner_file_v1(
                    directory_descriptor,
                    _NESTED_OWNER_RECORD_PENDING_NAME,
                    _IDENTITY_MAXIMUM_BYTES,
                )
            )
            _require_nested_pending_replacement_v1(current, pending)
            current = pending
        if replace(current, container_id=None) != replace(owner, container_id=None) or (
            current.container_id is not None
            and owner.container_id is not None
            and current.container_id != owner.container_id
        ):
            raise LocalLauncherFailure("content_task_broker_operation_identity_changed")
        if pending is not None:
            deletion_started = True
            _promote_nested_pending_owner_v1(directory_descriptor, pending)
        deletion_started = True
        os.unlink(_NESTED_OWNER_RECORD_NAME, dir_fd=directory_descriptor)
        os.fsync(directory_descriptor)
    except LocalLauncherFailure:
        raise
    except OSError as error:
        failure_code = (
            "content_task_broker_cleanup_failed"
            if deletion_started
            else "content_task_broker_operation_identity_changed"
        )
        raise LocalLauncherFailure(failure_code) from error
    finally:
        _close_nested_descriptor_v1(directory_descriptor)


def _open_nested_owner_directory_v1(operation_root_descriptor: int) -> int:
    if type(operation_root_descriptor) is not int or operation_root_descriptor < 0:
        raise LocalLauncherFailure("content_task_broker_operation_identity_changed")
    root = os.fstat(operation_root_descriptor)
    if not _is_exact_directory_identity_v1(root, uid=0, gid=IMPORT_BUILD_WORKER_GID_V1, mode=0o710):
        raise LocalLauncherFailure("content_task_broker_operation_identity_changed")
    try:
        descriptor = os.open(
            CONTENT_TASK_BROKER_NESTED_OWNER_DIRECTORY_V1,
            os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW,
            dir_fd=operation_root_descriptor,
        )
    except OSError as error:
        raise LocalLauncherFailure("content_task_broker_operation_identity_changed") from error
    try:
        opened = os.fstat(descriptor)
        named = os.stat(
            CONTENT_TASK_BROKER_NESTED_OWNER_DIRECTORY_V1,
            dir_fd=operation_root_descriptor,
            follow_symlinks=False,
        )
        if (
            not _is_exact_directory_identity_v1(opened, uid=0, gid=0, mode=0o700)
            or not os.path.samestat(opened, named)
        ):
            raise LocalLauncherFailure("content_task_broker_operation_identity_changed")
        return descriptor
    except BaseException:
        _close_nested_descriptor_v1(descriptor)
        raise


def _publish_nested_owner_file_v1(
    directory_descriptor: int,
    *,
    pending_name: str,
    target_name: str,
    payload: bytes,
) -> None:
    for name in (pending_name, target_name):
        try:
            os.stat(name, dir_fd=directory_descriptor, follow_symlinks=False)
        except FileNotFoundError:
            continue
        raise LocalLauncherFailure("content_task_broker_operation_identity_changed")
    try:
        _publish_nested_pending_inode_v1(
            directory_descriptor,
            pending_name,
            payload,
        )
        os.rename(
            pending_name,
            target_name,
            src_dir_fd=directory_descriptor,
            dst_dir_fd=directory_descriptor,
        )
        os.fsync(directory_descriptor)
        if _read_nested_owner_file_v1(directory_descriptor, target_name, len(payload)) != payload:
            raise OSError("nested owner publish changed")
    except LocalLauncherFailure:
        raise
    except OSError as error:
        # 匿名 inode 未 link 时目录没有半成品；若 link 已成功则完整 pending
        # 是唯一可复核证据，不能在无法证明同 inode 时尝试删除。
        raise LocalLauncherFailure("content_task_broker_cleanup_failed") from error


def _replace_nested_owner_record_v1(directory_descriptor: int, *, payload: bytes) -> None:
    """先持久化包含 full ID 的候选 inode，再原子替换无 ID owner。"""

    try:
        os.stat(
            _NESTED_OWNER_RECORD_PENDING_NAME,
            dir_fd=directory_descriptor,
            follow_symlinks=False,
        )
    except FileNotFoundError:
        pass
    else:
        raise LocalLauncherFailure("content_task_broker_operation_identity_changed")
    try:
        _publish_nested_pending_inode_v1(
            directory_descriptor,
            _NESTED_OWNER_RECORD_PENDING_NAME,
            payload,
        )
        os.replace(
            _NESTED_OWNER_RECORD_PENDING_NAME,
            _NESTED_OWNER_RECORD_NAME,
            src_dir_fd=directory_descriptor,
            dst_dir_fd=directory_descriptor,
        )
        os.fsync(directory_descriptor)
        if _read_nested_owner_file_v1(
            directory_descriptor,
            _NESTED_OWNER_RECORD_NAME,
            len(payload),
        ) != payload:
            raise OSError("nested owner replacement changed")
    except LocalLauncherFailure:
        raise
    except OSError as error:
        # Docker full ID 已存在时，pending 本身也是唯一恢复证据，禁止删除。
        raise LocalLauncherFailure("content_task_broker_cleanup_failed") from error


def _publish_nested_pending_inode_v1(
    directory_descriptor: int,
    target_name: str,
    payload: bytes,
) -> None:
    """完整匿名 inode 经 fsync 后才命名，崩溃不会留下截断 full-ID pending。"""

    temporary_flag = int(getattr(os, "O_TMPFILE", 0))
    if os.name != "posix" or temporary_flag == 0:
        raise OSError(errno.ENOSYS, "O_TMPFILE unavailable")
    descriptor = os.open(
        ".",
        os.O_RDWR | temporary_flag | os.O_CLOEXEC,
        0o400,
        dir_fd=directory_descriptor,
    )
    try:
        os.fchown(descriptor, 0, 0)
        os.fchmod(descriptor, 0o400)
        offset = 0
        while offset < len(payload):
            written = os.write(descriptor, payload[offset:])
            if written <= 0:
                raise OSError("short nested owner write")
            offset += written
        os.fsync(descriptor)
        before = os.fstat(descriptor)
        if (
            not stat.S_ISREG(before.st_mode)
            or before.st_nlink != 0
            or before.st_uid != 0
            or before.st_gid != 0
            or stat.S_IMODE(before.st_mode) != 0o400
            or before.st_size != len(payload)
            or not hmac.compare_digest(_read_identity_descriptor_v1(descriptor, len(payload)), payload)
        ):
            raise OSError("nested owner anonymous identity")
        link_unnamed_inode_at_v1(descriptor, directory_descriptor, target_name)
        os.fsync(directory_descriptor)
        after = os.fstat(descriptor)
        named = os.stat(target_name, dir_fd=directory_descriptor, follow_symlinks=False)
        if (
            after.st_nlink != 1
            or not same_file_snapshot_v1(after, named)
            or not hmac.compare_digest(_read_identity_descriptor_v1(descriptor, len(payload)), payload)
        ):
            raise OSError("nested owner published identity")
    finally:
        os.close(descriptor)


def _promote_nested_pending_owner_v1(
    directory_descriptor: int,
    owner: ContentTaskBrokerNestedContainerOwnerV1,
) -> None:
    """把已验真的 full-ID pending 原子提升为唯一 owner，再允许退休。"""

    try:
        os.replace(
            _NESTED_OWNER_RECORD_PENDING_NAME,
            _NESTED_OWNER_RECORD_NAME,
            src_dir_fd=directory_descriptor,
            dst_dir_fd=directory_descriptor,
        )
        os.fsync(directory_descriptor)
        if _read_nested_owner_record_v1(directory_descriptor) != owner:
            raise OSError("nested owner promotion changed")
    except OSError as error:
        raise LocalLauncherFailure("content_task_broker_cleanup_failed") from error


def _require_nested_pending_replacement_v1(
    current: ContentTaskBrokerNestedContainerOwnerV1,
    pending: ContentTaskBrokerNestedContainerOwnerV1,
) -> None:
    if (
        replace(pending, container_id=None) != replace(current, container_id=None)
        or pending.container_id is None
        or current.container_id not in (None, pending.container_id)
    ):
        raise LocalLauncherFailure("content_task_broker_operation_identity_changed")


def _read_nested_owner_record_v1(directory_descriptor: int) -> ContentTaskBrokerNestedContainerOwnerV1:
    raw = _read_nested_owner_file_v1(
        directory_descriptor,
        _NESTED_OWNER_RECORD_NAME,
        _IDENTITY_MAXIMUM_BYTES,
    )
    return _parse_nested_owner_record_v1(raw)


def _parse_nested_owner_record_v1(raw: bytes) -> ContentTaskBrokerNestedContainerOwnerV1:
    try:
        document = decode_canonical_json_object_v1(raw, field_name="nested container owner")
        if set(document) != {
            "schema_version",
            "operation_ref",
            "operation_identity_digest",
            "task_code",
            "task_ref",
            "image_reference",
            "labels",
            "container_id",
        } or document.get("schema_version") != 1:
            raise ValueError("nested owner fields")
        operation_ref = _require_owner_text_v1(document, "operation_ref")
        operation_identity_digest = _require_owner_text_v1(document, "operation_identity_digest")
        task_code = _require_owner_text_v1(document, "task_code")
        task_ref = _require_owner_text_v1(document, "task_ref")
        image_reference = _require_owner_text_v1(document, "image_reference")
        labels = _require_owner_labels_v1(document.get("labels"))
        container_id = document.get("container_id")
        if container_id is not None and not isinstance(container_id, str):
            raise ValueError("nested owner container id")
        owner = ContentTaskBrokerNestedContainerOwnerV1(
            operation_ref=operation_ref,
            operation_identity_digest=operation_identity_digest,
            task_code=task_code,
            task_ref=task_ref,
            image_reference=image_reference,
            labels=labels,
            container_id=container_id,
        )
    except (KnowledgeContractError, TypeError, ValueError):
        raise LocalLauncherFailure("content_task_broker_operation_identity_changed") from None
    if not hmac.compare_digest(raw, owner.canonical_bytes):
        raise LocalLauncherFailure("content_task_broker_operation_identity_changed")
    return owner


def _require_owner_text_v1(document: Mapping[str, object], field_name: str) -> str:
    """读取恢复记录的必填文本字段，拒绝 JSON 类型漂移。"""

    value = document.get(field_name)
    if not isinstance(value, str):
        raise ValueError("nested owner text")
    return value


def _require_owner_labels_v1(value: object) -> Mapping[str, str]:
    """复制恢复记录标签，并在交给领域对象前逐项验证文本类型。"""

    if not isinstance(value, Mapping):
        raise ValueError("nested owner labels")
    labels: dict[str, str] = {}
    for key, item in value.items():
        if not isinstance(key, str) or not isinstance(item, str):
            raise ValueError("nested owner labels")
        labels[key] = item
    return labels


def _read_nested_owner_file_v1(directory_descriptor: int, name: str, maximum_bytes: int) -> bytes:
    descriptor: int | None = None
    try:
        descriptor = os.open(
            name,
            os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW,
            dir_fd=directory_descriptor,
        )
        before = os.fstat(descriptor)
        if (
            not stat.S_ISREG(before.st_mode)
            or before.st_nlink != 1
            or before.st_uid != 0
            or before.st_gid != 0
            or stat.S_IMODE(before.st_mode) != 0o400
            or not 0 < before.st_size <= maximum_bytes
        ):
            raise OSError("nested owner identity")
        raw = _read_identity_descriptor_v1(descriptor, before.st_size)
        after = os.fstat(descriptor)
        named = os.stat(name, dir_fd=directory_descriptor, follow_symlinks=False)
        if not same_file_snapshot_v1(before, after) or not os.path.samestat(after, named):
            raise OSError("nested owner changed")
        return raw
    except OSError as error:
        raise LocalLauncherFailure("content_task_broker_operation_identity_changed") from error
    finally:
        if descriptor is not None:
            _close_nested_descriptor_v1(descriptor)


def _close_nested_descriptor_v1(descriptor: int) -> None:
    try:
        os.close(descriptor)
    except OSError as error:
        raise LocalLauncherFailure("content_task_broker_cleanup_failed") from error


def _reconcile_nested_owner_directory_v1(
    *,
    operation_descriptor: int,
    operation: ImportOperationIdentityV1,
    recovery: ContentTaskBrokerNestedContainerRecoveryV1 | None,
    retain_after_recovery: bool = False,
) -> None:
    directory_descriptor = _open_nested_owner_directory_v1(operation_descriptor)
    try:
        members = set(os.listdir(directory_descriptor))
        allowed = {
            _NESTED_OWNER_RECORD_NAME,
            _NESTED_OWNER_RECORD_PENDING_NAME,
        }
        if not members.issubset(allowed):
            raise LocalLauncherFailure("content_task_broker_operation_identity_changed")
        if _NESTED_OWNER_RECORD_NAME not in members:
            if members not in (set(), {_NESTED_OWNER_RECORD_PENDING_NAME}):
                raise LocalLauncherFailure("content_task_broker_operation_identity_changed")
            if _NESTED_OWNER_RECORD_PENDING_NAME in members:
                _require_nested_pending_file_v1(
                    directory_descriptor,
                    _NESTED_OWNER_RECORD_PENDING_NAME,
                    _IDENTITY_MAXIMUM_BYTES,
                )
                if not retain_after_recovery:
                    os.unlink(_NESTED_OWNER_RECORD_PENDING_NAME, dir_fd=directory_descriptor)
                    os.fsync(directory_descriptor)
        else:
            if _NESTED_OWNER_RECORD_PENDING_NAME in members:
                pending = _parse_nested_owner_record_v1(
                    _read_nested_owner_file_v1(
                        directory_descriptor,
                        _NESTED_OWNER_RECORD_PENDING_NAME,
                        _IDENTITY_MAXIMUM_BYTES,
                    )
                )
            else:
                pending = None
            owner = _read_nested_owner_record_v1(directory_descriptor)
            if pending is not None:
                _require_nested_pending_replacement_v1(owner, pending)
                owner = pending
            if (
                owner.operation_ref != operation.operation_ref
                or not hmac.compare_digest(owner.operation_identity_digest, operation.digest)
            ):
                raise LocalLauncherFailure("content_task_broker_operation_identity_changed")
            if recovery is None:
                raise LocalLauncherFailure("content_task_broker_cleanup_failed")

            def bind_container_id(container_id: str) -> ContentTaskBrokerNestedContainerOwnerV1:
                nonlocal owner
                if owner.container_id is not None:
                    if owner.container_id != container_id:
                        raise LocalLauncherFailure("content_task_broker_operation_identity_changed")
                    return owner
                owner = publish_content_task_broker_nested_container_id_v1(
                    operation_descriptor,
                    owner,
                    container_id,
                )
                return owner

            try:
                recovery(owner, bind_container_id)
            except Exception as error:
                raise LocalLauncherFailure("content_task_broker_cleanup_failed") from error
            if pending is not None:
                _promote_nested_pending_owner_v1(directory_descriptor, pending)
                members.discard(_NESTED_OWNER_RECORD_PENDING_NAME)
            if not retain_after_recovery:
                for name in (
                    _NESTED_OWNER_RECORD_PENDING_NAME,
                    _NESTED_OWNER_RECORD_NAME,
                ):
                    if name in members:
                        os.unlink(name, dir_fd=directory_descriptor)
                        os.fsync(directory_descriptor)
        if not retain_after_recovery and os.listdir(directory_descriptor):
            raise LocalLauncherFailure("content_task_broker_cleanup_failed")
    except LocalLauncherFailure:
        raise
    except OSError as error:
        raise LocalLauncherFailure("content_task_broker_cleanup_failed") from error
    finally:
        _close_nested_descriptor_v1(directory_descriptor)
    if retain_after_recovery:
        return
    try:
        os.rmdir(CONTENT_TASK_BROKER_NESTED_OWNER_DIRECTORY_V1, dir_fd=operation_descriptor)
        os.fsync(operation_descriptor)
    except OSError as error:
        raise LocalLauncherFailure("content_task_broker_cleanup_failed") from error


def _require_nested_pending_file_v1(
    directory_descriptor: int,
    name: str,
    maximum_bytes: int,
) -> None:
    try:
        value = os.stat(name, dir_fd=directory_descriptor, follow_symlinks=False)
    except OSError as error:
        raise LocalLauncherFailure("content_task_broker_operation_identity_changed") from error
    if (
        not stat.S_ISREG(value.st_mode)
        or value.st_nlink != 1
        or value.st_uid != 0
        or value.st_gid != 0
        or stat.S_IMODE(value.st_mode) != 0o400
        or not 0 <= value.st_size <= maximum_bytes
    ):
        raise LocalLauncherFailure("content_task_broker_operation_identity_changed")


def reconcile_content_task_broker_operation_root_v1(
    runtime_root: Path,
    operation: ImportOperationIdentityV1,
    nested_container_recovery: ContentTaskBrokerNestedContainerRecoveryV1 | None = None,
    *,
    deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
) -> None:
    """只接管同身份且已无 worker 持锁的遗留 operation 根。

    参数:
        runtime_root（Path）表示受管 broker 运行根。
        operation（ImportOperationIdentityV1）表示允许接管的精确操作身份。
        nested_container_recovery（ContentTaskBrokerNestedContainerRecoveryV1 | None）表示可选的嵌套容器恢复回调。
        deployment_paths（DeploymentPathsV1）表示与原操作根绑定的部署路径及稳定父目录能力。
    """

    _require_root_process_capability_v1()
    _require_managed_runtime_root_v1(runtime_root, deployment_paths=deployment_paths)
    if not isinstance(operation, ImportOperationIdentityV1):
        raise LocalLauncherFailure("content_task_broker_operation_identity_invalid")
    _cleanup_content_task_broker_operation_root_v1(
        runtime_root=runtime_root,
        operation=operation,
        progress=_OperationRootCleanupProgressV1(),
        expected_runtime_root=None,
        expected_operation_directory=None,
        expected_identity=None,
        allow_absent=True,
        allow_missing_identity_debt=True,
        nested_container_recovery=nested_container_recovery,
        deployment_paths=deployment_paths,
    )


def _cleanup_content_task_broker_operation_root_v1(
    *,
    runtime_root: Path,
    operation: ImportOperationIdentityV1,
    progress: _OperationRootCleanupProgressV1,
    expected_runtime_root: os.stat_result | None,
    expected_operation_directory: os.stat_result | None,
    expected_identity: os.stat_result | None,
    allow_absent: bool,
    identity_required: bool = True,
    allow_missing_identity_debt: bool = False,
    nested_container_recovery: ContentTaskBrokerNestedContainerRecoveryV1 | None = None,
    deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
) -> None:
    """以稳定 dirfd 和 identity 存活锁执行唯一 operation 闭集清理。"""

    if not isinstance(operation, ImportOperationIdentityV1):
        raise LocalLauncherFailure("content_task_broker_operation_identity_invalid")
    if not isinstance(progress, _OperationRootCleanupProgressV1) or (
        not identity_required and expected_identity is not None
    ):
        raise LocalLauncherFailure("content_task_broker_operation_identity_changed")
    runtime_guard = ExitStack()
    runtime_descriptor: int | None = None
    operation_descriptor: int | None = None
    identity_descriptor: int | None = None
    deletion_started = False
    try:
        if deployment_paths.approved_root is None:
            runtime_descriptor = os.open(runtime_root, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW)
        else:
            parent, _leaf = runtime_guard.enter_context(deployment_paths.open_host_parent(runtime_root / "sentinel"))
            runtime_descriptor = os.dup(parent)
        runtime_snapshot = os.fstat(runtime_descriptor)
        runtime_named = os.lstat(runtime_root)
        if (
            not _is_exact_directory_identity_v1(runtime_snapshot, uid=0, gid=0, mode=0o700)
            or not os.path.samestat(runtime_snapshot, runtime_named)
            or (
                expected_runtime_root is not None
                and not _same_object_identity_v1(expected_runtime_root, runtime_snapshot)
            )
        ):
            raise LocalLauncherFailure("content_task_broker_operation_identity_changed")

        operation_name = operation.operation_ref
        if progress.directory_removed:
            if _directory_entry_absent_v1(runtime_descriptor, operation_name):
                deletion_started = True
                os.fsync(runtime_descriptor)
                _require_open_directory_stable_v1(runtime_descriptor, runtime_root, runtime_snapshot)
                return
            raise LocalLauncherFailure("content_task_broker_operation_identity_changed")
        try:
            operation_descriptor = os.open(
                operation_name,
                os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW,
                dir_fd=runtime_descriptor,
            )
        except FileNotFoundError:
            _require_open_directory_stable_v1(runtime_descriptor, runtime_root, runtime_snapshot)
            if allow_absent:
                progress.identity_removed = True
                progress.directory_removed = True
                deletion_started = True
                os.fsync(runtime_descriptor)
                _require_open_directory_stable_v1(runtime_descriptor, runtime_root, runtime_snapshot)
                return
            raise LocalLauncherFailure("content_task_broker_operation_identity_changed") from None

        operation_snapshot = os.fstat(operation_descriptor)
        operation_named = os.stat(operation_name, dir_fd=runtime_descriptor, follow_symlinks=False)
        if (
            not _is_exact_directory_identity_v1(
                operation_snapshot,
                uid=0,
                gid=IMPORT_BUILD_WORKER_GID_V1,
                mode=0o710,
            )
            or not os.path.samestat(operation_snapshot, operation_named)
            or (
                expected_operation_directory is not None
                and not _same_object_identity_v1(expected_operation_directory, operation_snapshot)
            )
        ):
            raise LocalLauncherFailure("content_task_broker_operation_identity_changed")

        members = set(os.listdir(operation_descriptor))
        if (
            identity_required
            and not progress.identity_removed
            and allow_missing_identity_debt
            and not members
        ):
            progress.identity_removed = True
        expected_members = set() if progress.identity_removed or not identity_required else members
        if (
            progress.identity_removed
            and expected_members
            or not progress.identity_removed
            and identity_required
            and (
                _OPERATION_IDENTITY_NAME not in expected_members
                or not expected_members.issubset(_BROKER_RUNTIME_MEMBER_NAMES)
            )
        ):
            raise LocalLauncherFailure("content_task_broker_operation_identity_changed")

        if identity_required and not progress.identity_removed:
            identity_descriptor = os.open(
                _OPERATION_IDENTITY_NAME,
                os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW,
                dir_fd=operation_descriptor,
            )
            identity_snapshot = os.fstat(identity_descriptor)
            if (
                not _is_exact_identity_file_v1(identity_snapshot)
                or identity_snapshot.st_size != len(operation.canonical_bytes)
                or (
                    expected_identity is not None
                    and not same_file_snapshot_v1(expected_identity, identity_snapshot)
                )
            ):
                raise LocalLauncherFailure("content_task_broker_operation_identity_changed")
            if not _try_lock_operation_identity_v1(identity_descriptor):
                raise LocalLauncherFailure("content_task_broker_operation_busy")
            payload = _read_identity_descriptor_v1(identity_descriptor, identity_snapshot.st_size)
            identity_after = os.fstat(identity_descriptor)
            identity_named = os.stat(
                _OPERATION_IDENTITY_NAME,
                dir_fd=operation_descriptor,
                follow_symlinks=False,
            )
            if (
                not same_file_snapshot_v1(identity_snapshot, identity_after)
                or not os.path.samestat(identity_after, identity_named)
                or not hmac.compare_digest(payload, operation.canonical_bytes)
            ):
                raise LocalLauncherFailure("content_task_broker_operation_identity_changed")
            _require_open_operation_root_stable_v1(
                runtime_descriptor=runtime_descriptor,
                runtime_root=runtime_root,
                runtime_snapshot=runtime_snapshot,
                operation_descriptor=operation_descriptor,
                operation_name=operation_name,
                operation_snapshot=operation_snapshot,
            )
            if CONTENT_TASK_BROKER_NESTED_OWNER_DIRECTORY_V1 in members:
                _reconcile_nested_owner_directory_v1(
                    operation_descriptor=operation_descriptor,
                    operation=operation,
                    recovery=nested_container_recovery,
                    retain_after_recovery=True,
                )
            _cleanup_broker_runtime_members_v1(operation_descriptor)
            if CONTENT_TASK_BROKER_NESTED_OWNER_DIRECTORY_V1 in members:
                _reconcile_nested_owner_directory_v1(
                    operation_descriptor=operation_descriptor,
                    operation=operation,
                    recovery=lambda _owner, _bind_container_id: None,
                )
            if set(os.listdir(operation_descriptor)) != {_OPERATION_IDENTITY_NAME}:
                raise LocalLauncherFailure("content_task_broker_operation_identity_changed")
            deletion_started = True
            os.unlink(_OPERATION_IDENTITY_NAME, dir_fd=operation_descriptor)
            progress.identity_removed = True
            os.fsync(operation_descriptor)

        _require_open_operation_root_stable_v1(
            runtime_descriptor=runtime_descriptor,
            runtime_root=runtime_root,
            runtime_snapshot=runtime_snapshot,
            operation_descriptor=operation_descriptor,
            operation_name=operation_name,
            operation_snapshot=operation_snapshot,
        )
        if os.listdir(operation_descriptor):
            raise LocalLauncherFailure("content_task_broker_operation_identity_changed")
        deletion_started = True
        os.rmdir(operation_name, dir_fd=runtime_descriptor)
        progress.directory_removed = True
        os.fsync(runtime_descriptor)
        if not _directory_entry_absent_v1(runtime_descriptor, operation_name):
            raise LocalLauncherFailure("content_task_broker_cleanup_failed")
        _require_open_directory_stable_v1(runtime_descriptor, runtime_root, runtime_snapshot)
    except LocalLauncherFailure:
        raise
    except OSError as error:
        failure_code = (
            "content_task_broker_cleanup_failed"
            if deletion_started
            else "content_task_broker_operation_identity_changed"
        )
        raise LocalLauncherFailure(failure_code) from error
    finally:
        close_error = _close_descriptors_v1(
            identity_descriptor,
            operation_descriptor,
            runtime_descriptor,
        )
        try:
            runtime_guard.close()
        except OSError as binding_error:
            if close_error is not None:
                raise LocalLauncherFailure("content_task_broker_cleanup_failed") from ExceptionGroup(
                    "content broker descriptors and deployment binding cleanup failed",
                    [close_error, binding_error],
                )
            raise LocalLauncherFailure("content_task_broker_cleanup_failed") from binding_error
        if close_error is not None:
            raise LocalLauncherFailure("content_task_broker_cleanup_failed") from close_error


def _cleanup_broker_runtime_members_v1(operation_descriptor: int) -> None:
    """在 nested 容器 absent 后按冻结层级精确回收 worker 遗留成员。"""

    try:
        plan = _collect_broker_runtime_cleanup_plan_v1(operation_descriptor)
    except LocalLauncherFailure:
        raise
    except OSError as error:
        raise LocalLauncherFailure("content_task_broker_operation_identity_changed") from error
    if not plan:
        return
    snapshots = {entry.relative_parts: entry.snapshot for entry in plan if entry.directory}
    deletion_started = False
    try:
        for entry in plan:
            parent_descriptor = _open_cleanup_parent_v1(
                operation_descriptor,
                entry.relative_parts[:-1],
                directory_snapshots=snapshots,
            )
            try:
                current = os.stat(entry.relative_parts[-1], dir_fd=parent_descriptor, follow_symlinks=False)
                if not _same_cleanup_entry_v1(
                    entry.snapshot,
                    current,
                    expected_link_count=(
                        None
                        if entry.directory
                        else entry.snapshot.st_nlink
                        if entry.expected_link_count is None
                        else entry.expected_link_count
                    ),
                ):
                    raise LocalLauncherFailure("content_task_broker_operation_identity_changed")
                deletion_started = True
                if entry.directory:
                    os.rmdir(entry.relative_parts[-1], dir_fd=parent_descriptor)
                else:
                    os.unlink(entry.relative_parts[-1], dir_fd=parent_descriptor)
                os.fsync(parent_descriptor)
            finally:
                os.close(parent_descriptor)
    except LocalLauncherFailure:
        raise
    except OSError as error:
        failure_code = (
            "content_task_broker_cleanup_failed"
            if deletion_started
            else "content_task_broker_operation_identity_changed"
        )
        raise LocalLauncherFailure(failure_code) from error


def _collect_broker_runtime_cleanup_plan_v1(
    operation_descriptor: int,
) -> tuple[_BrokerRuntimeCleanupEntryV1, ...]:
    members = set(os.listdir(operation_descriptor))
    runtime_members = members - {
        _OPERATION_IDENTITY_NAME,
        CONTENT_TASK_BROKER_NESTED_OWNER_DIRECTORY_V1,
    }
    if not runtime_members.issubset(_BROKER_RUNTIME_MEMBER_NAMES):
        raise LocalLauncherFailure("content_task_broker_operation_identity_changed")
    plan: list[_BrokerRuntimeCleanupEntryV1] = []
    if _BROKER_SOCKET_NAME in runtime_members:
        socket_snapshot = os.stat(_BROKER_SOCKET_NAME, dir_fd=operation_descriptor, follow_symlinks=False)
        _require_cleanup_identity_v1(
            socket_snapshot, kind="socket", uid=0, gid=IMPORT_BUILD_WORKER_GID_V1, modes={0o660}
        )
        plan.append(_BrokerRuntimeCleanupEntryV1((_BROKER_SOCKET_NAME,), socket_snapshot, False))
    if _PARSER_ROOT_NAME in runtime_members:
        _collect_parser_runtime_v1(operation_descriptor, plan)
    if _MALWARE_ROOT_NAME in runtime_members:
        _collect_malware_runtime_v1(operation_descriptor, plan)
    if _BINDING_ROOT_NAME in runtime_members:
        _collect_binding_runtime_v1(operation_descriptor, plan)
    # 原版本中断操作可能仍有私有快照，沿原身份清理。
    if _SIGNATURE_SNAPSHOT_NAME in runtime_members:
        _collect_signature_runtime_v1(operation_descriptor, plan)
    return tuple(plan)


def _collect_parser_runtime_v1(
    operation_descriptor: int,
    plan: list[_BrokerRuntimeCleanupEntryV1],
) -> None:
    root_descriptor, root_snapshot = _open_cleanup_directory_v1(
        operation_descriptor,
        _PARSER_ROOT_NAME,
        uid=0,
        gid=IMPORT_BUILD_WORKER_GID_V1,
        modes={0o710},
    )
    try:
        task_names = tuple(os.listdir(root_descriptor))
        if len(task_names) > 1 or any(not _is_uuidv7_v1(name) for name in task_names):
            raise LocalLauncherFailure("content_task_broker_operation_identity_changed")
        for task_name in task_names:
            task_descriptor, task_snapshot = _open_cleanup_directory_v1(
                root_descriptor,
                task_name,
                uid=0,
                gid=IMPORT_BUILD_WORKER_GID_V1,
                modes={0o710},
            )
            try:
                task_members = set(os.listdir(task_descriptor))
                if not task_members.issubset({"socket", "invocation.json", "credential"}):
                    raise LocalLauncherFailure("content_task_broker_operation_identity_changed")
                if "socket" in task_members:
                    socket_descriptor, socket_root_snapshot = _open_cleanup_directory_v1(
                        task_descriptor,
                        "socket",
                        uid=DOCUMENT_PARSER_UID_V1,
                        gid=IMPORT_BUILD_WORKER_GID_V1,
                        modes={0o2710},
                    )
                    try:
                        socket_members = set(os.listdir(socket_descriptor))
                        if not socket_members.issubset(DOCUMENT_PARSER_SOCKET_FILES_V1):
                            raise LocalLauncherFailure("content_task_broker_operation_identity_changed")
                        for socket_name in sorted(socket_members):
                            value = os.stat(socket_name, dir_fd=socket_descriptor, follow_symlinks=False)
                            _require_cleanup_identity_v1(
                                value,
                                kind="socket",
                                uid=DOCUMENT_PARSER_UID_V1,
                                gid=IMPORT_BUILD_WORKER_GID_V1,
                                modes={0o660},
                            )
                            plan.append(
                                _BrokerRuntimeCleanupEntryV1(
                                    (_PARSER_ROOT_NAME, task_name, "socket", socket_name),
                                    value,
                                    False,
                                )
                            )
                    finally:
                        os.close(socket_descriptor)
                    plan.append(
                        _BrokerRuntimeCleanupEntryV1(
                            (_PARSER_ROOT_NAME, task_name, "socket"),
                            socket_root_snapshot,
                            True,
                        )
                    )
                for name in ("invocation.json", "credential"):
                    if name not in task_members:
                        continue
                    value = os.stat(name, dir_fd=task_descriptor, follow_symlinks=False)
                    _require_cleanup_identity_v1(
                        value,
                        kind="file",
                        uid=DOCUMENT_PARSER_UID_V1,
                        gid=DOCUMENT_PARSER_GID_V1,
                        modes={0o400},
                    )
                    plan.append(
                        _BrokerRuntimeCleanupEntryV1(
                            (_PARSER_ROOT_NAME, task_name, name),
                            value,
                            False,
                        )
                    )
            finally:
                os.close(task_descriptor)
            plan.append(
                _BrokerRuntimeCleanupEntryV1(
                    (_PARSER_ROOT_NAME, task_name),
                    task_snapshot,
                    True,
                )
            )
    finally:
        os.close(root_descriptor)
    plan.append(_BrokerRuntimeCleanupEntryV1((_PARSER_ROOT_NAME,), root_snapshot, True))


def _collect_malware_runtime_v1(
    operation_descriptor: int,
    plan: list[_BrokerRuntimeCleanupEntryV1],
) -> None:
    root_descriptor, root_snapshot = _open_cleanup_directory_v1(
        operation_descriptor,
        _MALWARE_ROOT_NAME,
        uid=0,
        gid=0,
        modes={0o700},
    )
    try:
        scan_names = tuple(os.listdir(root_descriptor))
        if len(scan_names) > 1 or any(not _is_uuidv7_v1(name) for name in scan_names):
            raise LocalLauncherFailure("content_task_broker_operation_identity_changed")
        for scan_name in scan_names:
            scan_descriptor, scan_snapshot = _open_cleanup_directory_v1(
                root_descriptor,
                scan_name,
                uid=0,
                gid=0,
                modes={0o700},
            )
            try:
                scan_members = set(os.listdir(scan_descriptor))
                if not scan_members.issubset({"input"}):
                    raise LocalLauncherFailure("content_task_broker_operation_identity_changed")
                if "input" in scan_members:
                    value = os.stat("input", dir_fd=scan_descriptor, follow_symlinks=False)
                    _require_cleanup_identity_v1(
                        value,
                        kind="file",
                        uid=CLAMAV_SCANNER_UID_V1,
                        gid=CLAMAV_SCANNER_GID_V1,
                        modes={0o400},
                    )
                    plan.append(
                        _BrokerRuntimeCleanupEntryV1(
                            (_MALWARE_ROOT_NAME, scan_name, "input"),
                            value,
                            False,
                        )
                    )
            finally:
                os.close(scan_descriptor)
            plan.append(
                _BrokerRuntimeCleanupEntryV1(
                    (_MALWARE_ROOT_NAME, scan_name),
                    scan_snapshot,
                    True,
                )
            )
    finally:
        os.close(root_descriptor)
    plan.append(_BrokerRuntimeCleanupEntryV1((_MALWARE_ROOT_NAME,), root_snapshot, True))


def _collect_binding_runtime_v1(
    operation_descriptor: int,
    plan: list[_BrokerRuntimeCleanupEntryV1],
) -> None:
    root_descriptor, root_snapshot = _open_cleanup_directory_v1(
        operation_descriptor,
        _BINDING_ROOT_NAME,
        uid=0,
        gid=0,
        modes={0o700},
    )
    try:
        names = tuple(os.listdir(root_descriptor))
        grouped: dict[str, dict[bool, tuple[str, os.stat_result]]] = {}
        for name in names:
            identity = _binding_record_identity_v1(name)
            if identity is None:
                raise LocalLauncherFailure("content_task_broker_operation_identity_changed")
            scan_ref, is_pending = identity
            value = os.stat(name, dir_fd=root_descriptor, follow_symlinks=False)
            bucket = grouped.setdefault(scan_ref, {})
            if is_pending in bucket:
                raise LocalLauncherFailure("content_task_broker_operation_identity_changed")
            bucket[is_pending] = (name, value)
        for bucket in grouped.values():
            if set(bucket) == {False, True}:
                final_name, final = bucket[False]
                pending_name, pending_snapshot = bucket[True]
                for value in (final, pending_snapshot):
                    _require_cleanup_identity_v1(
                        value,
                        kind="file",
                        uid=0,
                        gid=0,
                        modes={0o440},
                        expected_link_count=2,
                    )
                if not os.path.samestat(final, pending_snapshot):
                    raise LocalLauncherFailure("content_task_broker_operation_identity_changed")
                plan.extend(
                    (
                        _BrokerRuntimeCleanupEntryV1(
                            (_BINDING_ROOT_NAME, final_name),
                            final,
                            False,
                            2,
                        ),
                        _BrokerRuntimeCleanupEntryV1(
                            (_BINDING_ROOT_NAME, pending_name),
                            pending_snapshot,
                            False,
                            1,
                        ),
                    )
                )
                continue
            name, value = next(iter(bucket.values()))
            _require_cleanup_identity_v1(value, kind="file", uid=0, gid=0, modes={0o440})
            plan.append(_BrokerRuntimeCleanupEntryV1((_BINDING_ROOT_NAME, name), value, False))
    finally:
        os.close(root_descriptor)
    plan.append(_BrokerRuntimeCleanupEntryV1((_BINDING_ROOT_NAME,), root_snapshot, True))


def _binding_record_identity_v1(name: str) -> tuple[str, bool] | None:
    final = _BINDING_FINAL_NAME.fullmatch(name)
    if final is not None:
        return final.group("scan_ref"), False
    pending = _BINDING_PENDING_NAME.fullmatch(name)
    if pending is not None:
        return pending.group("scan_ref"), True
    return None


def _collect_signature_runtime_v1(
    operation_descriptor: int,
    plan: list[_BrokerRuntimeCleanupEntryV1],
) -> None:
    root_descriptor, root_snapshot = _open_cleanup_directory_v1(
        operation_descriptor,
        _SIGNATURE_SNAPSHOT_NAME,
        uid=0,
        gid=0,
        modes={0o700, 0o555},
    )
    try:
        names = set(os.listdir(root_descriptor))
        if not names.issubset(_SIGNATURE_SNAPSHOT_MEMBERS):
            raise LocalLauncherFailure("content_task_broker_operation_identity_changed")
        for name in names:
            value = os.stat(name, dir_fd=root_descriptor, follow_symlinks=False)
            _require_cleanup_identity_v1(value, kind="file", uid=0, gid=0, modes={0o600, 0o444})
            plan.append(
                _BrokerRuntimeCleanupEntryV1(
                    (_SIGNATURE_SNAPSHOT_NAME, name),
                    value,
                    False,
                )
            )
    finally:
        os.close(root_descriptor)
    plan.append(_BrokerRuntimeCleanupEntryV1((_SIGNATURE_SNAPSHOT_NAME,), root_snapshot, True))


def _open_cleanup_directory_v1(
    parent_descriptor: int,
    name: str,
    *,
    uid: int,
    gid: int,
    modes: set[int],
) -> tuple[int, os.stat_result]:
    descriptor = os.open(
        name,
        os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW,
        dir_fd=parent_descriptor,
    )
    try:
        opened = os.fstat(descriptor)
        named = os.stat(name, dir_fd=parent_descriptor, follow_symlinks=False)
        _require_cleanup_identity_v1(opened, kind="directory", uid=uid, gid=gid, modes=modes)
        if not os.path.samestat(opened, named):
            raise LocalLauncherFailure("content_task_broker_operation_identity_changed")
        return descriptor, opened
    except BaseException:
        os.close(descriptor)
        raise


def _require_cleanup_identity_v1(
    value: os.stat_result,
    *,
    kind: str,
    uid: int,
    gid: int,
    modes: set[int],
    expected_link_count: int = 1,
) -> None:
    kind_valid = (
        stat.S_ISDIR(value.st_mode)
        if kind == "directory"
        else stat.S_ISREG(value.st_mode)
        if kind == "file"
        else stat.S_ISSOCK(value.st_mode)
        if kind == "socket"
        else False
    )
    if (
        not kind_valid
        or value.st_uid != uid
        or value.st_gid != gid
        or stat.S_IMODE(value.st_mode) not in modes
        or kind == "file"
        and value.st_nlink != expected_link_count
    ):
        raise LocalLauncherFailure("content_task_broker_operation_identity_changed")


def _open_cleanup_parent_v1(
    operation_descriptor: int,
    relative_parts: tuple[str, ...],
    *,
    directory_snapshots: Mapping[tuple[str, ...], os.stat_result],
) -> int:
    current = os.dup(operation_descriptor)
    traversed: tuple[str, ...] = ()
    try:
        for part in relative_parts:
            child = os.open(
                part,
                os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW,
                dir_fd=current,
            )
            os.close(current)
            current = child
            traversed = (*traversed, part)
            expected = directory_snapshots.get(traversed)
            if expected is None or not _same_cleanup_entry_v1(
                expected,
                os.fstat(current),
                expected_link_count=None,
            ):
                raise LocalLauncherFailure("content_task_broker_operation_identity_changed")
        return current
    except BaseException:
        os.close(current)
        raise


def _same_cleanup_entry_v1(
    expected: os.stat_result,
    current: os.stat_result,
    *,
    expected_link_count: int | None,
) -> bool:
    return (
        os.path.samestat(expected, current)
        and expected.st_uid == current.st_uid
        and expected.st_gid == current.st_gid
        and expected.st_mode == current.st_mode
        and (expected_link_count is None or current.st_nlink == expected_link_count)
    )


def _is_exact_directory_identity_v1(
    value: os.stat_result,
    *,
    uid: int,
    gid: int,
    mode: int,
) -> bool:
    return (
        stat.S_ISDIR(value.st_mode)
        and value.st_uid == uid
        and value.st_gid == gid
        and stat.S_IMODE(value.st_mode) == mode
    )


def _is_exact_identity_file_v1(value: os.stat_result) -> bool:
    return (
        stat.S_ISREG(value.st_mode)
        and value.st_nlink == 1
        and value.st_uid == 0
        and value.st_gid == IMPORT_BUILD_WORKER_GID_V1
        and stat.S_IMODE(value.st_mode) == 0o440
        and 0 < value.st_size <= _IDENTITY_MAXIMUM_BYTES
    )


def _require_runtime_callable_v1(owner: object, name: str) -> Callable[..., object]:
    """读取动态平台 API；成员缺失或不可调用时拒绝运行。"""

    value = getattr(owner, name, None)
    if not callable(value):
        raise LocalLauncherFailure("content_task_broker_process_capability_unavailable")
    checked: Callable[..., object] = value
    return checked


def _require_runtime_integer_attribute_v1(owner: object, name: str) -> int:
    """读取平台整数常量，显式拒绝 bool 与非整数替身。"""

    value = getattr(owner, name, None)
    if type(value) is not int:
        raise LocalLauncherFailure("content_task_broker_process_capability_unavailable")
    return value


def _try_lock_operation_identity_v1(descriptor: int) -> bool:
    """非阻塞接管 worker 的 advisory lock；busy 与系统错误严格区分。"""

    import fcntl as fcntl_module
    flock = _require_runtime_callable_v1(fcntl_module, "flock")
    try:
        flock(
            descriptor,
            _require_runtime_integer_attribute_v1(fcntl_module, "LOCK_EX")
            | _require_runtime_integer_attribute_v1(fcntl_module, "LOCK_NB"),
        )
    except BlockingIOError:
        return False
    except OSError as error:
        if error.errno in {errno.EACCES, errno.EAGAIN}:
            return False
        raise
    return True


def _read_identity_descriptor_v1(descriptor: int, size_bytes: int) -> bytes:
    chunks: list[bytes] = []
    offset = 0
    while offset < size_bytes:
        chunk = os.pread(descriptor, size_bytes - offset, offset)
        if not chunk:
            raise OSError("operation identity changed")
        chunks.append(chunk)
        offset += len(chunk)
    if os.pread(descriptor, 1, size_bytes):
        raise OSError("operation identity changed")
    return b"".join(chunks)


def _require_open_directory_stable_v1(
    descriptor: int,
    path: Path,
    expected: os.stat_result,
) -> None:
    opened = os.fstat(descriptor)
    named = os.lstat(path)
    if not _same_object_identity_v1(expected, opened) or not os.path.samestat(opened, named):
        raise LocalLauncherFailure("content_task_broker_operation_identity_changed")


def _require_open_operation_root_stable_v1(
    *,
    runtime_descriptor: int,
    runtime_root: Path,
    runtime_snapshot: os.stat_result,
    operation_descriptor: int,
    operation_name: str,
    operation_snapshot: os.stat_result,
) -> None:
    _require_open_directory_stable_v1(runtime_descriptor, runtime_root, runtime_snapshot)
    opened = os.fstat(operation_descriptor)
    named = os.stat(operation_name, dir_fd=runtime_descriptor, follow_symlinks=False)
    if not _same_object_identity_v1(operation_snapshot, opened) or not os.path.samestat(opened, named):
        raise LocalLauncherFailure("content_task_broker_operation_identity_changed")


def _directory_entry_absent_v1(parent_descriptor: int, name: str) -> bool:
    try:
        os.stat(name, dir_fd=parent_descriptor, follow_symlinks=False)
    except FileNotFoundError:
        return True
    return False


@dataclass(frozen=True, slots=True)
class _PosixContentTaskBrokerCapacityProbeV1:
    """核对本操作暂存扫描输入所需的可用容量。"""

    def require_capacity(self, runtime_root: Path) -> None:
        """按最大在途扫描输入和元数据余量检查操作目录。"""

        runtime_root_descriptor: int | None = None
        try:
            required = _CANONICAL_MAXIMUM_BYTES + _CAPACITY_METADATA_BYTES
            runtime_root_descriptor = os.open(
                runtime_root,
                os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW,
            )
            runtime_before = os.fstat(runtime_root_descriptor)
            filesystem = os.fstatvfs(runtime_root_descriptor)
            runtime_after = os.fstat(runtime_root_descriptor)
            fragment_size = filesystem.f_frsize
            available_blocks = filesystem.f_bavail
            if (
                not _same_object_identity_v1(runtime_before, runtime_after)
                or type(fragment_size) is not int
                or fragment_size < 1
                or type(available_blocks) is not int
                or available_blocks < 0
                or available_blocks * fragment_size < required
            ):
                raise OSError("content broker capacity")
        except OSError as error:
            raise LocalLauncherFailure("content_task_broker_capacity_unavailable") from error
        finally:
            if runtime_root_descriptor is not None:
                os.close(runtime_root_descriptor)


def verify_content_task_broker_operation_root_v1(root: Path, *, operation_ref: str) -> None:
    """核对受管 broker 根与当前 operation 目录的 owner、mode 与类型。

    参数:
        root（Path）表示受管 broker 根目录。
        operation_ref（str）表示需核验的操作引用。
    """

    if not is_host_absolute_path_v1(root) or not _is_uuidv7_v1(operation_ref):
        raise OSError("content broker operation root path")
    root_identity = os.lstat(root)
    operation_identity = os.lstat(root / operation_ref)
    if (
        not stat.S_ISDIR(root_identity.st_mode)
        or root_identity.st_uid != 0
        or root_identity.st_gid != 0
        or stat.S_IMODE(root_identity.st_mode) != 0o700
        or not stat.S_ISDIR(operation_identity.st_mode)
        or operation_identity.st_uid != 0
        or operation_identity.st_gid != IMPORT_BUILD_WORKER_GID_V1
        or stat.S_IMODE(operation_identity.st_mode) != 0o710
    ):
        raise OSError("content broker operation root identity")


def verify_content_task_broker_mount_source_v1(path: Path, *, source_kind: str) -> None:
    """按三种受管叶子分别核对类型、owner、mode 与链接身份。

    参数:
        path（Path）表示待核验的宿主挂载源。
        source_kind（str）表示挂载源的封闭类别。
    """

    if not is_host_absolute_path_v1(path):
        raise OSError("content broker mount source path")
    value = os.lstat(path)
    common_valid = value.st_uid == 0 and value.st_gid == IMPORT_BUILD_WORKER_GID_V1
    if source_kind == "content_task_broker_socket":
        valid = stat.S_ISSOCK(value.st_mode) and stat.S_IMODE(value.st_mode) == 0o660
    elif source_kind == "document_parser_socket_root":
        valid = stat.S_ISDIR(value.st_mode) and stat.S_IMODE(value.st_mode) == 0o710
    elif source_kind == "import_operation_identity":
        valid = (
            stat.S_ISREG(value.st_mode)
            and value.st_nlink == 1
            and stat.S_IMODE(value.st_mode) == 0o440
            and 0 < value.st_size <= _IDENTITY_MAXIMUM_BYTES
        )
    else:
        raise OSError("content broker mount source kind")
    if not common_valid or not valid:
        raise OSError("content broker mount source identity")


def _require_managed_runtime_root_v1(
    runtime_root: Path,
    *,
    deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
) -> None:
    """只接受生产固定根或持有已批准部署能力的当前实例根。"""

    if deployment_paths.approved_root is not None:
        try:
            if runtime_root != deployment_paths.host_path(CONTENT_TASK_BROKER_PRODUCTION_ROOT_V1):
                raise OSError("content broker runtime path mismatch")
            with deployment_paths.open_host_parent(runtime_root / "sentinel"):
                _require_root_directory_v1(runtime_root, mode=0o700)
            return
        except (OSError, ValueError) as error:
            raise LocalLauncherFailure("content_task_broker_runtime_root_invalid") from error

    if (
        not is_host_absolute_path_v1(runtime_root)
        or runtime_root != Path(os.path.normpath(runtime_root))
        or runtime_root != CONTENT_TASK_BROKER_PRODUCTION_ROOT_V1
    ):
        raise LocalLauncherFailure("content_task_broker_runtime_root_invalid")
    _require_root_anchored_v1(runtime_root)
    _require_root_directory_v1(runtime_root, mode=0o700)


def _require_root_process_capability_v1() -> None:
    """仅 root POSIX launcher 可创建身份、FD 与受管子进程。"""

    if os.name != "posix" or os.geteuid() != 0 or os.getegid() != 0:
        raise LocalLauncherFailure("content_task_broker_process_capability_unavailable")


def _require_launcher_v1(path: Path) -> None:
    """证明 fixed selector 只交给 root 锢定且不可写的可执行 launcher。"""

    try:
        _require_root_anchored_v1(path)
        value = os.lstat(path)
    except OSError as error:
        raise LocalLauncherFailure("content_task_broker_launcher_unavailable") from error
    if (
        not stat.S_ISREG(value.st_mode)
        or value.st_nlink != 1
        or value.st_uid != 0
        or value.st_gid != 0
        or value.st_mode & 0o022
        or not value.st_mode & 0o100
    ):
        raise LocalLauncherFailure("content_task_broker_launcher_unavailable")


def _create_operation_directory_v1(
    path: Path,
    *,
    deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
) -> None:
    """create-new 当前 operation 目录并固定父工作组只可穿越。"""

    if deployment_paths.approved_root is not None:
        with ExitStack() as guard:
            parent, leaf = guard.enter_context(deployment_paths.open_host_parent(path))
            owned_parent = os.dup(parent)
            child: int | None = None
            snapshot: os.stat_result | None = None
            try:
                os.mkdir(leaf, mode=0o700, dir_fd=owned_parent)
                child = os.open(leaf, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=owned_parent)
                snapshot = os.fstat(child)
                os.fchown(child, 0, IMPORT_BUILD_WORKER_GID_V1)
                os.fchmod(child, 0o710)
                guard.close()
            except BaseException:
                if snapshot is not None:
                    named = os.stat(leaf, dir_fd=owned_parent, follow_symlinks=False)
                    if os.path.samestat(snapshot, named):
                        os.rmdir(leaf, dir_fd=owned_parent)
                raise
            finally:
                if child is not None:
                    os.close(child)
                os.close(owned_parent)
        return

    try:
        path.mkdir(mode=0o700, parents=False, exist_ok=False)
    except FileExistsError:
        raise LocalLauncherFailure("broker_runtime_path_exists") from None
    try:
        os.chown(path, 0, IMPORT_BUILD_WORKER_GID_V1)
        os.chmod(path, 0o710)
    except BaseException:
        with suppress(OSError):
            path.rmdir()
        raise


def _write_operation_identity_v1(
    path: Path,
    payload: bytes,
    *,
    deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
) -> None:
    """通过固定部署能力发布一次操作身份，最终根复核也在同 inode 回滚范围内。"""

    if deployment_paths.approved_root is None:
        _write_operation_identity_at_v1(path, payload)
        return
    with ExitStack() as guard:
        parent, leaf = guard.enter_context(deployment_paths.open_host_parent(path))
        owned_parent = os.dup(parent)
        try:
            _write_operation_identity_at_v1(Path(leaf), payload, parent_fd=owned_parent, verify_completed=guard.close)
        finally:
            os.close(owned_parent)


def _write_operation_identity_at_v1(
    path: Path,
    payload: bytes,
    *,
    parent_fd: int | None = None,
    verify_completed: Callable[[], None] | None = None,
) -> None:
    """以 O_NOFOLLOW/O_EXCL 完整写入并固定 root:parent 0440。"""

    descriptor = os.open(
        path,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC | os.O_NOFOLLOW,
        0o440,
        dir_fd=parent_fd,
    )
    created: os.stat_result | None = None
    try:
        try:
            created = os.fstat(descriptor)
            offset = 0
            while offset < len(payload):
                written = os.write(descriptor, payload[offset:])
                if written <= 0:
                    raise OSError("short identity write")
                offset += written
            os.fchown(descriptor, 0, IMPORT_BUILD_WORKER_GID_V1)
            os.fchmod(descriptor, 0o440)
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        if verify_completed is not None:
            verify_completed()
    except BaseException:
        if created is not None:
            with suppress(FileNotFoundError):
                named = os.stat(path, dir_fd=parent_fd, follow_symlinks=False)
                if (named.st_dev, named.st_ino) == (created.st_dev, created.st_ino):
                    os.unlink(path, dir_fd=parent_fd)
        raise


def _read_identity_file_v1(path: Path) -> bytes:
    """稳定读取原 operation 身份，不接受链接、换绑或超界。"""

    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        before = os.fstat(descriptor)
        if (
            not stat.S_ISREG(before.st_mode)
            or before.st_nlink != 1
            or before.st_uid != 0
            or before.st_gid != IMPORT_BUILD_WORKER_GID_V1
            or stat.S_IMODE(before.st_mode) != 0o440
            or not 0 < before.st_size <= _IDENTITY_MAXIMUM_BYTES
        ):
            raise OSError("operation identity")
        payload = os.read(descriptor, before.st_size + 1)
        if len(payload) != before.st_size or not same_file_snapshot_v1(before, os.fstat(descriptor)):
            raise OSError("operation identity changed")
        return payload
    finally:
        os.close(descriptor)


def _open_locked_operation_identity_v1(
    path: Path,
    *,
    expected_runtime_root: os.stat_result,
    expected_operation_directory: os.stat_result,
    expected_snapshot: os.stat_result,
    expected_payload: bytes,
) -> int:
    """在 spawn 前锁住已验真的 path identity，并把同一 OFD 留给 FD5。"""

    runtime_root = path.parent.parent
    runtime_descriptor: int | None = None
    operation_descriptor: int | None = None
    descriptor: int | None = None
    try:
        runtime_descriptor = os.open(
            runtime_root,
            os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW,
        )
        runtime_opened = os.fstat(runtime_descriptor)
        if (
            not _same_object_identity_v1(expected_runtime_root, runtime_opened)
            or not os.path.samestat(runtime_opened, os.lstat(runtime_root))
        ):
            raise LocalLauncherFailure("content_task_broker_operation_identity_changed")
        operation_descriptor = os.open(
            path.parent.name,
            os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW,
            dir_fd=runtime_descriptor,
        )
        operation_opened = os.fstat(operation_descriptor)
        operation_named = os.stat(
            path.parent.name,
            dir_fd=runtime_descriptor,
            follow_symlinks=False,
        )
        if (
            not _same_object_identity_v1(expected_operation_directory, operation_opened)
            or not os.path.samestat(operation_opened, operation_named)
        ):
            raise LocalLauncherFailure("content_task_broker_operation_identity_changed")
        descriptor = os.open(
            path.name,
            os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC,
            dir_fd=operation_descriptor,
        )
        before = os.fstat(descriptor)
        if (
            not _is_exact_identity_file_v1(before)
            or before.st_size != len(expected_payload)
            or not same_file_snapshot_v1(expected_snapshot, before)
            or not _try_lock_operation_identity_v1(descriptor)
            or not hmac.compare_digest(
                _read_identity_descriptor_v1(descriptor, before.st_size),
                expected_payload,
            )
        ):
            raise LocalLauncherFailure("content_task_broker_operation_identity_changed")
        after = os.fstat(descriptor)
        named = os.stat(path.name, dir_fd=operation_descriptor, follow_symlinks=False)
        operation_after = os.fstat(operation_descriptor)
        runtime_after = os.fstat(runtime_descriptor)
        if (
            not same_file_snapshot_v1(before, after)
            or not os.path.samestat(after, named)
            or not _same_object_identity_v1(operation_opened, operation_after)
            or not os.path.samestat(
                operation_after,
                os.stat(path.parent.name, dir_fd=runtime_descriptor, follow_symlinks=False),
            )
            or not _same_object_identity_v1(runtime_opened, runtime_after)
            or not os.path.samestat(runtime_after, os.lstat(runtime_root))
        ):
            raise LocalLauncherFailure("content_task_broker_operation_identity_changed")
    except BaseException:
        close_error = _close_descriptors_v1(
            descriptor,
            operation_descriptor,
            runtime_descriptor,
        )
        if close_error is not None:
            raise LocalLauncherFailure("content_task_broker_cleanup_failed") from close_error
        raise
    close_error = _close_descriptors_v1(operation_descriptor, runtime_descriptor)
    if close_error is not None:
        _close_descriptors_v1(descriptor)
        raise LocalLauncherFailure("content_task_broker_cleanup_failed") from close_error
    if descriptor is None:
        raise LocalLauncherFailure("content_task_broker_operation_identity_changed")
    return descriptor


def _sealed_identity_v1(payload: bytes) -> int:
    """形成无名称、完整写入且带四项不可逆 seals 的 FD3 源。"""

    memfd_create = getattr(os, "memfd_create", None)
    if not callable(memfd_create):
        raise LocalLauncherFailure("content_task_broker_descriptor_capability_unavailable")
    descriptor = int(
        memfd_create(
            "lyraflock-kb-content-task-broker-operation-v1",
            int(getattr(os, "MFD_CLOEXEC", 0)) | int(getattr(os, "MFD_ALLOW_SEALING", 0)),
        )
    )
    try:
        offset = 0
        while offset < len(payload):
            written = os.write(descriptor, payload[offset:])
            if written <= 0:
                raise OSError("short memfd write")
            offset += written
        os.lseek(descriptor, 0, os.SEEK_SET)
        import fcntl as fcntl_module
        required = sum(
            _require_runtime_integer_attribute_v1(fcntl_module, field)
            for field in ("F_SEAL_SEAL", "F_SEAL_SHRINK", "F_SEAL_GROW", "F_SEAL_WRITE")
        )
        fcntl_call = _require_runtime_callable_v1(fcntl_module, "fcntl")
        added = fcntl_call(
            descriptor,
            _require_runtime_integer_attribute_v1(fcntl_module, "F_ADD_SEALS"),
            required,
        )
        observed = fcntl_call(
            descriptor,
            _require_runtime_integer_attribute_v1(fcntl_module, "F_GET_SEALS"),
        )
        if type(added) is not int or type(observed) is not int or observed & required != required:
            raise OSError("memfd seals")
        os.set_inheritable(descriptor, False)
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


@dataclass(frozen=True, slots=True)
class _SpawnedProcessV1:
    """把已创建 PID 与 source FD 关闭结果一并移交给 factory。"""

    pid: int
    source_close_error: OSError | None


@dataclass(frozen=True, slots=True)
class _PosixSpawnOutcomeV1:
    """把已创建 PID 与 glibc spawn 元数据销毁债务一并返回给 handle owner。"""

    pid: int
    file_actions_cleanup_error: OSError | None


def _spawn_v1(
    *,
    operation_directory: Path,
    identity_descriptor: int,
    control_descriptor: int,
    authority_descriptor: int,
    identity_lock_descriptor: int,
    child_signal_mask: set[signal.Signals],
    deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
    executable: Path | None = None,
) -> _SpawnedProcessV1:
    """以 glibc file-actions 设置 cwd、FD3/4/5/6 与 closefrom 后执行固定 zipapp。"""

    if executable is None:
        _require_spawn_platform_v1()
    identity_source: int | None = None
    control_source: int | None = None
    identity_lock_source: int | None = None
    authority_source: int | None = None
    try:
        identity_source = _duplicate_cloexec_v1(identity_descriptor)
        control_source = _duplicate_cloexec_v1(control_descriptor)
        identity_lock_source = _duplicate_cloexec_v1(identity_lock_descriptor)
        authority_source = _duplicate_cloexec_v1(authority_descriptor)
        bindings = (
            (identity_source, _IDENTITY_FD),
            (control_source, _CONTROL_FD),
            (identity_lock_source, _OPERATION_LOCK_FD),
            (authority_source, AUTHORITY_RELAY_DESCRIPTOR_V1),
        )
        if executable is None:
            spawn_outcome = _posix_spawn_with_chdir_v1(
                working_directory=operation_directory, descriptor_bindings=bindings,
                child_signal_mask=child_signal_mask, deployment_paths=deployment_paths,
            )
        else:
            spawn_outcome = _spawn_with_directory_fd(executable, operation_directory, bindings, child_signal_mask)
        process_pid = spawn_outcome.pid
    except BaseException:
        close_error = _close_descriptors_v1(
            authority_source,
            identity_lock_source,
            control_source,
            identity_source,
        )
        if close_error is not None:
            raise LocalLauncherFailure("content_task_broker_descriptor_cleanup_failed") from close_error
        raise
    close_error = _close_descriptors_v1(authority_source, identity_lock_source, control_source, identity_source)
    return _SpawnedProcessV1(
        process_pid,
        spawn_outcome.file_actions_cleanup_error or close_error,
    )


def _spawn_with_directory_fd(
    executable: Path, directory: Path, descriptors: Sequence[tuple[int, int]], signal_mask: set[signal.Signals],
) -> _PosixSpawnOutcomeV1:
    """OCI 制品通过 FD7 接收已打开的工作目录，避免依赖 libc 私有 file-actions ABI。"""
    import fcntl

    fd = os.open(directory, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        source = fcntl.fcntl(fd, fcntl.F_DUPFD_CLOEXEC, 8)
    finally:
        os.close(fd)
    try:
        actions: list[tuple[int, int, int] | tuple[int, int]] = [
            (os.POSIX_SPAWN_DUP2, old, new) for old, new in (*descriptors, (source, 7))
        ]
        for name in os.listdir("/proc/self/fd"):
            number = int(name)
            if number >= 8:
                try:
                    inheritable = os.get_inheritable(number)
                except OSError as error:
                    if error.errno != errno.EBADF:
                        raise
                else:
                    if inheritable:
                        actions.append((os.POSIX_SPAWN_CLOSE, number))
        pid = os.posix_spawn(
            executable, [str(executable), CONTENT_TASK_BROKER_EXEC_SELECTOR_V1], {"PATH": _EXACT_CHILD_PATH},
            file_actions=actions, setsigmask=signal_mask,
        )
        return _PosixSpawnOutcomeV1(pid, None)
    finally:
        os.close(source)


def _require_spawn_platform_v1() -> None:
    """锁定使用提供 chdir/closefrom 扩展的 glibc x86_64。"""

    if os.name != "posix":
        raise LocalLauncherFailure("content_task_broker_process_capability_unavailable")
    try:
        libc_version = os.confstr("CS_GNU_LIBC_VERSION")
        machine = os.uname().machine
    except (AttributeError, OSError, ValueError):
        raise LocalLauncherFailure("content_task_broker_process_capability_unavailable") from None
    if machine != "x86_64" or not isinstance(libc_version, str) or not libc_version.startswith("glibc "):
        raise LocalLauncherFailure("content_task_broker_process_capability_unavailable")


def _duplicate_cloexec_v1(descriptor: int) -> int:
    import fcntl as fcntl_module
    duplicate = _require_runtime_callable_v1(fcntl_module, "fcntl")
    result = duplicate(
        descriptor,
        _require_runtime_integer_attribute_v1(fcntl_module, "F_DUPFD_CLOEXEC"),
        7,
    )
    if type(result) is not int:
        raise LocalLauncherFailure("content_task_broker_process_capability_unavailable")
    return result


def _close_descriptors_v1(*descriptors: int | None) -> OSError | None:
    """尝试关闭完整 source FD 集，并返回首个错误供 owner 裁决。"""

    first_error: OSError | None = None
    for descriptor in descriptors:
        if descriptor is None:
            continue
        try:
            os.close(descriptor)
        except OSError as error:
            if first_error is None:
                first_error = error
    return first_error


def _close_optional_spawn_parent_sources_v1(
    control_child: socket.socket | None,
    identity_descriptor: int | None,
    identity_lock_descriptor: int | None,
) -> OSError | None:
    """依次尝试关闭父进程的控制源、密封身份 FD 与 FD5 同源锁，跳过缺失项并返回首个错误。"""

    first_error: OSError | None = None
    if control_child is not None:
        try:
            control_child.close()
        except OSError as error:
            first_error = error
    descriptor_error = _close_descriptors_v1(identity_descriptor, identity_lock_descriptor)
    return first_error or descriptor_error


def _finish_spawn_ownership_transfer_v1(
    control_child: socket.socket,
    identity_descriptor: int,
    handle: ContentTaskBrokerProcessHandleV1,
    *,
    identity_lock_descriptor: int,
    spawn_source_close_error: OSError | None = None,
) -> None:
    """关闭本地 source；异常时由已接管 PID/FD4/root 的 handle 完整回收。"""

    parent_source_close_error = _close_optional_spawn_parent_sources_v1(
        control_child,
        identity_descriptor,
        identity_lock_descriptor,
    )
    source_close_error = spawn_source_close_error or parent_source_close_error
    if source_close_error is None:
        return
    try:
        handle.close_and_reap()
    except BaseException as handle_cleanup_error:
        raise LocalLauncherFailure("content_task_broker_cleanup_failed") from handle_cleanup_error
    raise LocalLauncherFailure("content_task_broker_descriptor_cleanup_failed") from source_close_error


class _OpaqueSpawnFileActionsV1(ctypes.Union):
    """为锁定 glibc/x86_64 的私有 file-actions 类型提供充分且对齐的存储。"""

    _fields_ = (("alignment", ctypes.c_longdouble), ("storage", ctypes.c_byte * 1_024))


class _OpaqueSpawnAttributesV1(ctypes.Union):
    """为锁定 glibc/x86_64 的私有 spawn attributes 提供对齐存储。"""

    _fields_ = (("alignment", ctypes.c_longdouble), ("storage", ctypes.c_byte * 1_024))


class _GlibcSignalSetV1(ctypes.Structure):
    """锁定 glibc/x86_64 的 1024-bit sigset_t 布局。"""

    _fields_ = (("values", ctypes.c_ulong * 16),)


def _load_checked_c_function_v1(library: object, name: str) -> _CheckedRuntimeFunctionV1:
    """从 libc 读取一个具名函数，并交给统一 ABI 结果校验器。"""

    return _CheckedRuntimeFunctionV1(getattr(library, name, None))


def _posix_spawn_with_chdir_v1(
    *,
    working_directory: Path,
    descriptor_bindings: Sequence[tuple[int, int]],
    child_signal_mask: set[signal.Signals],
    deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
) -> _PosixSpawnOutcomeV1:
    """无 shell spawn，并显式恢复 child 的原始信号 mask。"""

    libc = ctypes.CDLL(None, use_errno=True)
    initialize = _load_checked_c_function_v1(libc, "posix_spawn_file_actions_init")
    destroy = _load_checked_c_function_v1(libc, "posix_spawn_file_actions_destroy")
    add_dup2 = _load_checked_c_function_v1(libc, "posix_spawn_file_actions_adddup2")
    add_chdir = _load_checked_c_function_v1(libc, "posix_spawn_file_actions_addchdir_np")
    add_closefrom = _load_checked_c_function_v1(libc, "posix_spawn_file_actions_addclosefrom_np")
    attributes_initialize = _load_checked_c_function_v1(libc, "posix_spawnattr_init")
    attributes_destroy = _load_checked_c_function_v1(libc, "posix_spawnattr_destroy")
    attributes_setflags = _load_checked_c_function_v1(libc, "posix_spawnattr_setflags")
    attributes_setsigmask = _load_checked_c_function_v1(libc, "posix_spawnattr_setsigmask")
    sigemptyset = _load_checked_c_function_v1(libc, "sigemptyset")
    sigaddset = _load_checked_c_function_v1(libc, "sigaddset")
    spawn = _load_checked_c_function_v1(libc, "posix_spawn")
    initialize.configure(argtypes=(ctypes.c_void_p,), restype=ctypes.c_int)
    destroy.configure(argtypes=(ctypes.c_void_p,), restype=ctypes.c_int)
    add_dup2.configure(argtypes=(ctypes.c_void_p, ctypes.c_int, ctypes.c_int), restype=ctypes.c_int)
    add_chdir.configure(argtypes=(ctypes.c_void_p, ctypes.c_char_p), restype=ctypes.c_int)
    add_closefrom.configure(argtypes=(ctypes.c_void_p, ctypes.c_int), restype=ctypes.c_int)
    attributes_initialize.configure(argtypes=(ctypes.c_void_p,), restype=ctypes.c_int)
    attributes_destroy.configure(argtypes=(ctypes.c_void_p,), restype=ctypes.c_int)
    attributes_setflags.configure(argtypes=(ctypes.c_void_p, ctypes.c_short), restype=ctypes.c_int)
    attributes_setsigmask.configure(argtypes=(ctypes.c_void_p, ctypes.c_void_p), restype=ctypes.c_int)
    sigemptyset.configure(argtypes=(ctypes.c_void_p,), restype=ctypes.c_int)
    sigaddset.configure(argtypes=(ctypes.c_void_p, ctypes.c_int), restype=ctypes.c_int)
    spawn.configure(
        argtypes=(
            ctypes.POINTER(ctypes.c_int),
            ctypes.c_char_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_char_p),
            ctypes.POINTER(ctypes.c_char_p),
        ),
        restype=ctypes.c_int,
    )
    actions = _OpaqueSpawnFileActionsV1()
    actions_pointer = ctypes.byref(actions)
    attributes = _OpaqueSpawnAttributesV1()
    attributes_pointer = ctypes.byref(attributes)
    signal_set = _GlibcSignalSetV1()
    signal_set_pointer = ctypes.byref(signal_set)
    actions_initialized = False
    attributes_initialized = False
    spawn_result = -1
    child_pid = ctypes.c_int(0)
    file_actions_cleanup_error: OSError | None = None
    try:
        _require_spawn_success_v1(initialize(actions_pointer))
        actions_initialized = True
        _require_spawn_success_v1(attributes_initialize(attributes_pointer))
        attributes_initialized = True
        _require_libc_zero_v1(sigemptyset(signal_set_pointer))
        for member in sorted(child_signal_mask, key=int):
            _require_libc_zero_v1(sigaddset(signal_set_pointer, int(member)))
        _require_spawn_success_v1(attributes_setsigmask(attributes_pointer, signal_set_pointer))
        _require_spawn_success_v1(
            attributes_setflags(attributes_pointer, _POSIX_SPAWN_SETSIGMASK),
        )
        for source, target in descriptor_bindings:
            _require_spawn_success_v1(add_dup2(actions_pointer, source, target))
        _require_spawn_success_v1(add_closefrom(actions_pointer, 7))
        _require_spawn_success_v1(add_chdir(actions_pointer, os.fsencode(working_directory)))
        executable_bytes = os.fsencode(deployment_paths.host_path(_LAUNCHER))
        argv = (ctypes.c_char_p * 3)(
            executable_bytes,
            CONTENT_TASK_BROKER_EXEC_SELECTOR_V1.encode("ascii"),
            None,
        )
        environment = (ctypes.c_char_p * 2)(f"PATH={_EXACT_CHILD_PATH}".encode("ascii"), None)
        spawn_result = spawn(
            ctypes.byref(child_pid),
            executable_bytes,
            actions_pointer,
            attributes_pointer,
            argv,
            environment,
        )
        _require_spawn_success_v1(spawn_result)
    finally:
        cleanup_results: list[int] = []
        if attributes_initialized:
            cleanup_results.append(attributes_destroy(attributes_pointer))
        if actions_initialized:
            cleanup_results.append(destroy(actions_pointer))
        if spawn_result == 0 and child_pid.value > 1:
            for cleanup_result in cleanup_results:
                if cleanup_result != 0:
                    # 子进程已经存在，不能在 ctypes finally 内无界 waitpid；把
                    # cleanup 债务与 PID 一并交给普通 handle 的有界关闭路径。
                    file_actions_cleanup_error = OSError(
                        cleanup_result,
                        os.strerror(cleanup_result),
                    )
                    break
    if child_pid.value <= 1:
        raise LocalLauncherFailure("content_task_broker_process_identity_invalid")
    return _PosixSpawnOutcomeV1(child_pid.value, file_actions_cleanup_error)


def _require_spawn_success_v1(result: int) -> None:
    if result != 0:
        raise OSError(result, os.strerror(result))


def _require_libc_zero_v1(result: int) -> None:
    """转换返回 -1 并通过 errno 报错的 libc 信号集函数。"""

    if result == 0:
        return
    error_number = ctypes.get_errno() or errno.EINVAL
    raise OSError(error_number, os.strerror(error_number))


def _require_root_anchored_v1(path: Path) -> None:
    """核对目标不是链接，且除受管 `/tmp` 特例外的全部父目录不可写。"""

    if not is_host_absolute_path_v1(path):
        raise OSError("root anchored path")
    selected = os.lstat(path)
    if not (stat.S_ISREG(selected.st_mode) or stat.S_ISDIR(selected.st_mode)):
        raise OSError("root anchored identity")
    current = path.parent
    while True:
        ancestor = os.lstat(current)
        if (
            not stat.S_ISDIR(ancestor.st_mode)
            or ancestor.st_uid != 0
            or ancestor.st_gid != 0
            or ancestor.st_mode & 0o022
        ):
            raise OSError("root anchored ancestor")
        if current == current.parent:
            return
        current = current.parent


def _require_root_directory_v1(path: Path, *, mode: int) -> None:
    value = os.lstat(path)
    if not stat.S_ISDIR(value.st_mode) or value.st_uid != 0 or value.st_gid != 0 or stat.S_IMODE(value.st_mode) != mode:
        raise OSError("root directory identity")


def _same_object_identity_v1(left: os.stat_result, right: os.stat_result) -> bool:
    fields = ("st_dev", "st_ino", "st_mode", "st_uid", "st_gid")
    return all(getattr(left, field) == getattr(right, field) for field in fields)


def _controlled_stop_grace_ns_v1(
    operation: ImportOperationIdentityV1,
    *,
    current_boottime_ns: int,
) -> int:
    """按操作剩余时间和一次精确子容器清理上界计算自然退出宽限。"""

    if not isinstance(operation, ImportOperationIdentityV1):
        raise LocalLauncherFailure("content_task_broker_operation_identity_invalid")
    current = _uint64_v1(current_boottime_ns)
    remaining = max(0, operation.parent_deadline_boottime_ns - current)
    return min(
        _CONTROLLED_STOP_MAXIMUM_NS,
        remaining + _EXACT_CHILD_CLEANUP_ALLOWANCE_NS,
    )


def _uint64_v1(value: object) -> int:
    if type(value) is not int or not 0 <= value <= (1 << 64) - 1:
        raise LocalLauncherFailure("content_task_broker_time_invalid")
    return value


def _is_uuidv7_v1(value: object) -> bool:
    try:
        parsed = UUID(str(value))
    except (AttributeError, ValueError):
        return False
    return isinstance(value, str) and parsed.version == 7 and str(parsed) == value
