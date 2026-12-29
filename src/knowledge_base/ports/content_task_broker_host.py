"""宿主内容任务 broker 驱动固定 Docling/ClamAV 子任务的窄端口。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Final, Protocol

if TYPE_CHECKING:
    from knowledge_base.domain.import_processing.document_parser import DocumentParserActionV1
    from knowledge_base.ports.document_processing import MalwareScanStageV1

__all__ = [
    "CONTENT_TASK_BROKER_EXEC_SELECTOR_V1",
    "CONTENT_TASK_BROKER_NESTED_OWNER_DIRECTORY_V1",
    "ContentBrokerChildHandleV1",
    "ContentBrokerLockedProfileV1",
    "ContentBrokerMalwareExecutionV1",
    "ContentBrokerMalwareLaunchV1",
    "ContentBrokerMalwareOutcomeV1",
    "ContentBrokerParentIdentityV1",
    "ContentBrokerParserLaunchV1",
    "ContentBrokerSignatureFileV1",
    "ContentBrokerSignatureSnapshotV1",
    "ContentTaskBrokerHostPort",
]


CONTENT_TASK_BROKER_EXEC_SELECTOR_V1: Final[str] = "__lyraflock_kb_content_task_broker_once_v1__"
CONTENT_TASK_BROKER_NESTED_OWNER_DIRECTORY_V1: Final[str] = "nested-container-owner"


@dataclass(frozen=True, slots=True)
class ContentBrokerLockedProfileV1:
    """从 ``release/current`` 单一真源解析并验真的 broker 固定身份。"""

    candidate_lock_digest: str
    version_manifest_digest: str
    resolved_input_digest: str
    verifier_identity_digest: str
    scanner_identity_digest: str
    docling_image_manifest_digest: str
    docling_parser_policy_digest: str


@dataclass(frozen=True, slots=True)
class ContentBrokerParentIdentityV1:
    """launcher 在父容器启动前经私有控制对交付的精确身份。"""

    operation_ref: str
    operation_identity_digest: str
    parent_container_id: str
    parent_image_manifest_digest: str
    parent_service_code: str


@dataclass(frozen=True, slots=True)
class ContentBrokerSignatureFileV1:
    """操作级 ClamAV 快照中一个固定官方特征文件的身份。"""

    relative_path: str
    sha256: str
    size_bytes: int


@dataclass(frozen=True, slots=True)
class ContentBrokerSignatureSnapshotV1:
    """本操作绑定的已验签安装目录、成员摘要和构建时间。"""

    candidate_lock_digest: str
    version_manifest_digest: str
    resolved_input_digest: str
    verifier_identity_digest: str
    scanner_identity_digest: str
    signature_snapshot_identity_digest: str
    signature_build_at: datetime
    signature_file_inventory_digest: str
    signature_files: tuple[ContentBrokerSignatureFileV1, ...]


@dataclass(frozen=True, slots=True)
class ContentBrokerChildHandleV1:
    """只能由宿主端口返回并按完整容器 ID 操作的一次性子任务。"""

    container_id: str
    task_code: str
    task_ref: str


@dataclass(frozen=True, slots=True)
class ContentBrokerParserLaunchV1:
    """broker 内部生成的解析任务身份和固定宿主文件，不含任意 Docker 参数。"""

    operation_ref: str
    task_ref: str
    action: DocumentParserActionV1
    launch_deadline_boottime_ns: int
    expected_image_manifest_digest: str
    expected_parser_policy_digest: str
    lifecycle_control_descriptor: int
    parent_connection_descriptor: int
    operation_root_descriptor: int
    task_directory: Path
    socket_directory: Path
    invocation_file: Path
    credential_file: Path
    expected_socket: Path


class ContentBrokerMalwareOutcomeV1(StrEnum):
    """ClamAV 固定退出语义；端口不得把失败伪装成业务拒绝。"""

    CLEAN = "clean"
    CONTENT_REJECTED = "content_rejected"


@dataclass(frozen=True, slots=True)
class ContentBrokerMalwareLaunchV1:
    """broker 已稳定复制并复核的单次扫描输入。"""

    operation_ref: str
    scan_ref: str
    stage: MalwareScanStageV1
    lifecycle_control_descriptor: int
    parent_connection_descriptor: int
    operation_root_descriptor: int
    staged_input: Path
    expected_input_digest: str
    expected_input_size_bytes: int
    expected_scanner_identity_digest: str
    expected_signature_snapshot_identity_digest: str
    deadline_boottime_ns: int


@dataclass(frozen=True, slots=True)
class ContentBrokerMalwareExecutionV1:
    """单次扫描客户端退出后经宿主核对的引擎、输入和结果。"""

    child: ContentBrokerChildHandleV1
    outcome: ContentBrokerMalwareOutcomeV1
    exit_code: int
    input_digest: str
    input_size_bytes: int
    container_mount_execution_digest: str
    signature_root_identity_digest: str


class ContentTaskBrokerHostPort(Protocol):
    """只暴露父进程与原主体身份读取、Docling 和 ClamAV 的固定动作。"""


    def load_locked_profile(
        self,
        *,
        operation_ref: str,
        operation_root_descriptor: int,
        deadline_boottime_ns: int,
        lifecycle_control_descriptor: int,
    ) -> ContentBrokerLockedProfileV1:
        """从 ``release/current`` 唯一入口验真冻结 baseline、Docling 与 ClamAV 身份。

        参数:
            operation_ref（str）表示本次资料包处理操作的 UUIDv7。
            operation_root_descriptor（int）表示已验证身份且只允许相对访问当前操作目录的根描述符。
            deadline_boottime_ns（int）表示基于系统启动时钟的绝对截止纳秒值。
            lifecycle_control_descriptor（int）表示由启动器保管、用于检测父生命周期结束的描述符。

        返回:
            ContentBrokerLockedProfileV1: 返回与当前冻结版本、解析镜像和扫描镜像一致的运行配置。
        """

        ...

    def verify_parent_launch(
        self,
        identity: ContentBrokerParentIdentityV1,
        *,
        deadline_boottime_ns: int,
        lifecycle_control_descriptor: int,
    ) -> None:
        """在 ACK 前用 live Docker inspect 核对预创建父容器全部身份。

        参数:
            identity（ContentBrokerParentIdentityV1）表示预创建父容器必须满足的完整镜像、网络和挂载身份。
            deadline_boottime_ns（int）表示基于系统启动时钟的绝对截止纳秒值。
            lifecycle_control_descriptor（int）表示由启动器保管、用于检测父生命周期结束的描述符。

        副作用:
            读取 Docker 身份与授权状态和生命周期描述符；任何漂移均在发送 ACK 前失败关闭。
        """

        ...

    def verify_parent_connection(
        self,
        identity: ContentBrokerParentIdentityV1,
        *,
        deadline_boottime_ns: int,
        host_pid: int,
        lifecycle_control_descriptor: int,
        parent_connection_descriptor: int,
    ) -> None:
        """核对连接 PID 的 cgroup 与当前父容器 live inspect 仍等于启动身份。

        参数:
            identity（ContentBrokerParentIdentityV1）表示已在启动阶段验真的父容器完整身份。
            deadline_boottime_ns（int）表示基于系统启动时钟的绝对截止纳秒值。
            host_pid（int）表示本机套接字取得且必须属于该父容器 cgroup 的对端进程号。
            lifecycle_control_descriptor（int）表示由启动器保管、用于检测父生命周期结束的描述符。
            parent_connection_descriptor（int）表示由 broker 保管、用于检测父连接断开的描述符。

        副作用:
            读取对端进程 cgroup、Docker 身份与授权状态和生命周期描述符，不修改父容器。
        """

        ...

    def initialize_signature_snapshot(
        self,
        *,
        operation_ref: str,
        operation_directory: Path,
        operation_root_descriptor: int,
        lifecycle_control_descriptor: int,
        parent_connection_descriptor: int,
        deadline_boottime_ns: int,
    ) -> ContentBrokerSignatureSnapshotV1:
        """将本操作绑定到已安装并逐文件验签的只读特征库。

        凭据须与候选锁、扫描镜像和三个单链接文件的当前身份一致。
        构建时间来自已绑定 daily.cvd 的前 512 字节。两个扫描各自复核只读挂载。
        生命周期描述符仅用于观察父连接和截止时间，所有权由调用方持有。

        参数:
            operation_ref（str）表示本次资料包处理操作的 UUIDv7。
            operation_directory（Path）表示当前操作独占、位于稳定根句柄下的工作目录路径。
            operation_root_descriptor（int）表示已验证身份且只允许相对访问当前操作目录的根描述符。
            lifecycle_control_descriptor（int）表示由启动器保管、用于检测父生命周期结束的描述符。
            parent_connection_descriptor（int）表示由 broker 保管、用于检测父连接断开的描述符。
            deadline_boottime_ns（int）表示基于系统启动时钟的绝对截止纳秒值。

        返回:
            ContentBrokerSignatureSnapshotV1: 返回三份签名文件、构建时间与容器挂载身份相互一致的快照证明。
        """

        ...

    def launch_parser(self, launch: ContentBrokerParserLaunchV1) -> ContentBrokerChildHandleV1:
        """只用锁定 Docling profile 启动一个无网络子任务并等 parser.sock 就绪。

        实现自行固定镜像、入口、资源、挂载与环境；``launch`` 中的宿主文件均已由
        broker 创建，不能被解释成调用方可选 Docker 参数。Docker socket 身份须在
        精确子任务操作前后稳定，失败时实现须保留可由 ``abort_active_child`` 精确
        清理的完整容器 ID。两个生命周期 FD 只允许轮询 HUP/ERR，不能读取协议字节。

        参数:
            launch（ContentBrokerParserLaunchV1）表示包含父子身份与期限约束的一次启动请求。

        返回:
            ContentBrokerChildHandleV1: 返回包含完整容器 ID、任务引用与启动身份的活动解析器句柄。
        """

        ...

    def finish_parser(
        self,
        child: ContentBrokerChildHandleV1,
        *,
        deadline_boottime_ns: int,
        lifecycle_control_descriptor: int,
        parent_connection_descriptor: int,
    ) -> int:
        """等待精确 Docling 子任务退出、删除容器并证明不存在，返回退出码。

        参数:
            child（ContentBrokerChildHandleV1）表示当前受控生命周期内启动的子进程句柄。
            deadline_boottime_ns（int）表示基于系统启动时钟的绝对截止纳秒值。
            lifecycle_control_descriptor（int）表示由启动器保管、用于检测父生命周期结束的描述符。
            parent_connection_descriptor（int）表示由 broker 保管、用于检测父连接断开的描述符。

        返回:
            int: 返回已删除并证明不存在的解析器容器退出码。
        """

        ...

    def scan_malware(
        self,
        launch: ContentBrokerMalwareLaunchV1,
    ) -> ContentBrokerMalwareExecutionV1:
        """将本次完整输入交给相应阶段的 ClamAV 引擎扫描。

        代理在官方镜像内运行固定的 ``clamdscan --fdpass`` 客户端，并在前后核对
        阶段引擎的实际进程、验签库和私有 socket 身份。客户端只读本次文件，精确
        删除后才返回。每次扫描都产生独立证据。
        stdout/stderr 必须按锁定上限截断且禁止持久化；退出 0/1 分别是 clean 与
        content_rejected，退出 2、其他退出、信号、超时或 OOM 一律作为任务失败。

        参数:
            launch（ContentBrokerMalwareLaunchV1）表示包含父子身份与期限约束的一次启动请求。

        返回:
            ContentBrokerMalwareExecutionV1: 返回与扫描器身份和输入摘要绑定的恶意内容判定。
        """

        ...

    def abort_active_child(
        self,
        *,
        expected: ContentBrokerChildHandleV1 | None,
    ) -> None:
        """断连、超时或异常时按已知完整 ID 停止子任务并证明不存在。

        ``expected`` 为 ``None`` 时实现只能依据当前 operation 根内 create 前已发布的
        唯一 owner 记录，清理一个尚未返回句柄的 in-flight 子任务，或证明没有活动
        子任务；不得按名称、部分 label 或无 owner 的全局枚举搜索。

        参数:
            expected（ContentBrokerChildHandleV1 | None）表示调用方声明并需与权威观测逐项比对的期望值。

        副作用:
            精确停止并删除当前操作拥有的一个活动子容器，并证明该完整 ID 不再存在。
        """

        ...

    def cleanup_operation(
        self,
        *,
        operation_ref: str,
        operation_directory: Path,
        operation_root_descriptor: int,
    ) -> None:
        """清理操作独占的容器和临时项，释放对已安装特征库的观察。

        参数:
            operation_ref（str）表示需要精确清理的资料包处理操作 UUIDv7。
            operation_directory（Path）表示当前操作独占且必须与根描述符指向同一对象的工作目录。
            operation_root_descriptor（int）表示已验证身份且只允许相对清理当前操作目录的根描述符。

        副作用:
            仅删除当前操作 owner 记录证明归属的容器与临时文件，并在返回前验证零残留。
        """

        ...
