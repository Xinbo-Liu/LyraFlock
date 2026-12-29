"""声明应用、部署与治理工具共用的类型化运行目录契约。

本模块保存跨应用与部署共用的稳定宿主路径，以及仓库或实例根下的相对路径、属主、目录/锁权限和
Compose 挂载语义，不读取环境、当前目录或文件系统。Settings 默认值、应用路径边界、Compose 校验、
宿主目录初始化和 Git/Docker 排除规则均从这里投影。安装与维护命令共用受管文件头。跨语言配置文件保留语法必须承载的字面值，
并由相应检查器核对。
"""

from __future__ import annotations

import posixpath
import re
from dataclasses import dataclass
from enum import StrEnum
from pathlib import PurePosixPath
from typing import Final

CONTROL_UID: Final[int] = 0
CONTROL_GID: Final[int] = 0
RUNTIME_UID: Final[int] = 10001
RUNTIME_GID: Final[int] = 10001
RUNTIME_DIRECTORY_MODE: Final[int] = 0o700
RUNTIME_LOCK_FILE_MODE: Final[int] = 0o640
HOST_BUSCTL_EXECUTABLE_PATH: Final[PurePosixPath] = PurePosixPath("/usr/bin/busctl")
HOST_DOCKER_EXECUTABLE_PATH: Final[PurePosixPath] = PurePosixPath("/usr/bin/docker")
DEPLOYMENT_BUILDX_TOOL_ROOT: Final[PurePosixPath] = PurePosixPath("/opt/lyraflock-deployment-tools/buildx")
HOST_FINDMNT_EXECUTABLE_PATH: Final[PurePosixPath] = PurePosixPath("/usr/bin/findmnt")
HOST_GROUPADD_EXECUTABLE_PATH: Final[PurePosixPath] = PurePosixPath("/usr/sbin/groupadd")
HOST_JOURNALCTL_EXECUTABLE_PATH: Final[PurePosixPath] = PurePosixPath("/usr/bin/journalctl")
HOST_IP_EXECUTABLE_PATH: Final[PurePosixPath] = PurePosixPath("/usr/sbin/ip")
HOST_MOUNT_EXECUTABLE_PATH: Final[PurePosixPath] = PurePosixPath("/usr/bin/mount")
HOST_MOUNTPOINT_EXECUTABLE_PATH: Final[PurePosixPath] = PurePosixPath("/usr/bin/mountpoint")
HOST_NOLOGIN_SHELL_PATH: Final[PurePosixPath] = PurePosixPath("/usr/sbin/nologin")
HOST_NVIDIA_CTK_EXECUTABLE_PATH: Final[PurePosixPath] = PurePosixPath("/usr/bin/nvidia-ctk")
KNOWLEDGE_HOST_PYTHON_ROOT_PATH: Final[PurePosixPath] = PurePosixPath("/opt/lyraflock-kb/python")
KNOWLEDGE_HOST_PYTHON_STDLIB_ARCHIVE_PATH: Final[PurePosixPath] = KNOWLEDGE_HOST_PYTHON_ROOT_PATH / "lib/python312.zip"
HOST_PYTHON312_EXECUTABLE_PATH: Final[PurePosixPath] = KNOWLEDGE_HOST_PYTHON_ROOT_PATH / "bin/python3.12"
KNOWLEDGE_HOST_PYTHON_ISOLATION_ARGUMENT_V1: Final[str] = "-IBSXpycache_prefix=/dev/null"
HOST_RUNUSER_EXECUTABLE_PATH: Final[PurePosixPath] = PurePosixPath("/usr/sbin/runuser")
HOST_SETPRIV_EXECUTABLE_PATH: Final[PurePosixPath] = PurePosixPath("/usr/bin/setpriv")
HOST_SUDO_EXECUTABLE_PATH: Final[PurePosixPath] = PurePosixPath("/usr/bin/sudo")
HOST_CONTROL_SECURE_PATH_V1: Final[str] = "/usr/sbin:/usr/bin:/sbin:/bin"
HOST_SYSTEMCTL_EXECUTABLE_PATH: Final[PurePosixPath] = PurePosixPath("/usr/bin/systemctl")
HOST_SYSTEMD_ANALYZE_EXECUTABLE_PATH: Final[PurePosixPath] = PurePosixPath("/usr/bin/systemd-analyze")
HOST_SYSTEMD_ESCAPE_EXECUTABLE_PATH: Final[PurePosixPath] = PurePosixPath("/usr/bin/systemd-escape")
HOST_SYSTEMD_TMPFILES_EXECUTABLE_PATH: Final[PurePosixPath] = PurePosixPath("/usr/bin/systemd-tmpfiles")
HOST_UMOUNT_EXECUTABLE_PATH: Final[PurePosixPath] = PurePosixPath("/usr/bin/umount")
HOST_USERADD_EXECUTABLE_PATH: Final[PurePosixPath] = PurePosixPath("/usr/sbin/useradd")
HOST_USERMOD_EXECUTABLE_PATH: Final[PurePosixPath] = PurePosixPath("/usr/sbin/usermod")
HOST_VISUDO_EXECUTABLE_PATH: Final[PurePosixPath] = PurePosixPath("/usr/sbin/visudo")
SYSTEMD_CONFIG_ROOT_PATH: Final[PurePosixPath] = PurePosixPath("/etc/systemd")
SYSTEMD_UNIT_ROOT_PATH: Final[PurePosixPath] = SYSTEMD_CONFIG_ROOT_PATH / "system"
COMPOSE_TRANSPORT_STATE_ROOT_PATH: Final[PurePosixPath] = PurePosixPath("/var/lib/lyraflock-compose-transport")
SUDOERS_DROPIN_ROOT_PATH: Final[PurePosixPath] = PurePosixPath("/etc/sudoers.d")
KNOWLEDGE_KBCTL_SUDOERS_PATH: Final[PurePosixPath] = SUDOERS_DROPIN_ROOT_PATH / "lyraflock-kb-kbctl"
TMPFILES_CONFIG_ROOT_PATH: Final[PurePosixPath] = PurePosixPath("/etc/tmpfiles.d")
WORKBENCH_CONFIG_ROOT_PATH: Final[PurePosixPath] = PurePosixPath("/etc/lyraflock-workbench")
WORKBENCH_OCI_CONFIG_PATH: Final[PurePosixPath] = PurePosixPath("/run/lyraflock/workbench.json")
WORKBENCH_OCI_EXECUTOR_REGISTRATION: Final[PurePosixPath] = PurePosixPath("/run/lyraflock/task-executor.json")
WORKBENCH_OCI_EXECUTION_INSTANCE: Final[PurePosixPath] = PurePosixPath("/run/lyraflock/execution-instance.json")
WORKBENCH_OCI_MAINTENANCE_RESOURCES: Final[PurePosixPath] = PurePosixPath("/run/lyraflock/workbench-maintenance.json")
WORKBENCH_OCI_PORT_ROOT: Final[PurePosixPath] = PurePosixPath("/run/lyraflock/ports")
MODEL_CATALOG_FILENAME: Final[str] = "model-catalog.json"
MODEL_CHECKS_FILENAME: Final[str] = "model-checks.json"
MODEL_GENERATION_FILENAME: Final[str] = "model-generation.json"
PLUGIN_CONFIGURATION_RUNTIME_ROOT: Final[PurePosixPath] = PurePosixPath("/run/plugin-config")
PLUGIN_CONFIGURATION_RUNTIME_FILE: Final[PurePosixPath] = PLUGIN_CONFIGURATION_RUNTIME_ROOT / "plugins.json"
MODEL_RESOURCE_LOCK_DIRECTORY_PATH: Final[PurePosixPath] = PurePosixPath("/etc/lyraflock-model-gateway/resource-locks")
WORKBENCH_PYTHON_ENVIRONMENT_ROOT_PATH: Final[PurePosixPath] = PurePosixPath("/opt/lyraflock-ai-workbench/venv")
WORKBENCH_FRONTEND_ARTIFACT_ROOT_PATH: Final[PurePosixPath] = PurePosixPath(
    "/opt/lyraflock-ai-workbench/frontend"
)
WORKBENCH_LIBEXEC_ROOT_PATH: Final[PurePosixPath] = PurePosixPath("/usr/local/libexec/lyraflock-workbench")
KNOWLEDGE_LIBEXEC_ROOT_PATH: Final[PurePosixPath] = PurePosixPath("/usr/local/libexec/lyraflock-kb")
KNOWLEDGE_VISUAL_BACKFILL_PATH: Final[PurePosixPath] = KNOWLEDGE_LIBEXEC_ROOT_PATH / "visual-backfill"
KNOWLEDGE_VISUAL_RECOGNITION_HELPER_PATH: Final[PurePosixPath] = KNOWLEDGE_LIBEXEC_ROOT_PATH / "visual-recognition"
KNOWLEDGE_OPERATION_AUTHORITY_HELPER_PATH: Final[PurePosixPath] = KNOWLEDGE_LIBEXEC_ROOT_PATH / "operation-authority"
KNOWLEDGE_EVALUATION_CONTROL_HELPER_PATH: Final[PurePosixPath] = KNOWLEDGE_LIBEXEC_ROOT_PATH / "evaluation-control"
WORKBENCH_INSTALLATION_PATH: Final[PurePosixPath] = WORKBENCH_CONFIG_ROOT_PATH / "installation.json"
WORKBENCH_CADDYFILE_PATH_V1: Final[PurePosixPath] = WORKBENCH_CONFIG_ROOT_PATH / "Caddyfile"
WORKBENCH_TLS_RUNTIME_DIRECTORY_V1: Final[str] = "lyraflock-workbench-tls"
WORKBENCH_APPLICATION_STARTUP_BUDGET_SECONDS_V1: Final[float] = 45.0
WORKBENCH_IMPORT_PREPARATION_HELPER_PATH: Final[PurePosixPath] = WORKBENCH_LIBEXEC_ROOT_PATH / "prepare-import"
WORKBENCH_PREVIEW_HELPER_PATH: Final[PurePosixPath] = WORKBENCH_LIBEXEC_ROOT_PATH / "read-preview"
WORKBENCH_DIAGNOSTICS_HELPER_PATH: Final[PurePosixPath] = WORKBENCH_LIBEXEC_ROOT_PATH / "read-diagnostics"
WORKBENCH_MAINTENANCE_HELPER_PATH: Final[PurePosixPath] = WORKBENCH_LIBEXEC_ROOT_PATH / "maintain-application"
WORKBENCH_OPERATION_HELPER_PATH: Final[PurePosixPath] = WORKBENCH_LIBEXEC_ROOT_PATH / "wake-operation"
WORKBENCH_NATIVE_SERVICES_V1: Final[tuple[tuple[str, str, str], ...]] = (
    ("backend", "lyraflock-workbench.service", "lyraflock_workbench"),
    ("gateway", "lyraflock-workbench-https.service", "lyraflock_workbench_tls"),
)
WORKBENCH_SERVICE_UNITS_V1: Final[tuple[str, ...]] = tuple(
    unit for _role, unit, _account in WORKBENCH_NATIVE_SERVICES_V1
)


def workbench_native_service_v1(role: str) -> tuple[str, str]:
    """按语义角色解析唯一工作台 systemd unit 与账户，禁止依赖登记顺序。"""

    matches = tuple(
        (unit, account)
        for registered_role, unit, account in WORKBENCH_NATIVE_SERVICES_V1
        if registered_role == role
    )
    if len(matches) != 1:
        raise ValueError("workbench native service role invalid")
    return matches[0]


def workbench_frontend_artifact_path_v1(source_commit: str, artifact_digest: str) -> PurePosixPath:
    """按当前候选提交与静态闭包摘要定位不可变工作台页面制品。"""

    if re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", source_commit) is None:
        raise ValueError("workbench frontend source commit invalid")
    match = re.fullmatch(r"sha256:([0-9a-f]{64})", artifact_digest)
    if match is None:
        raise ValueError("workbench frontend artifact digest invalid")
    return WORKBENCH_FRONTEND_ARTIFACT_ROOT_PATH / source_commit / match.group(1)


def managed_nonlogin_account_add_command_v1(name: str) -> tuple[str, ...]:
    """创建无登录账号；原生应用读者使用与正式后端一致的固定 UID。"""
    if not isinstance(name, str) or re.fullmatch(r"[a-z_][a-z0-9_]*", name) is None:
        raise ValueError("managed account name invalid")
    uid = ("--uid", str(RUNTIME_UID)) if name == workbench_native_service_v1("backend")[1] else ()
    return (
        str(HOST_USERADD_EXECUTABLE_PATH), "--system", *uid, "--user-group", "--no-create-home",
        "--home-dir", "/nonexistent", "--shell", str(HOST_NOLOGIN_SHELL_PATH), name,
    )


KNOWLEDGE_KBCTL_UID_V1: Final[int] = 10031
# 固定 UID/GID 对应的宿主主体是跨实例 ABI；产品改名不能改名占用同一数值身份。
KNOWLEDGE_MAINTENANCE_ACCOUNT_NAME_V1: Final[str] = "lyraflock_kb_maintenance"
KNOWLEDGE_MAINTENANCE_UID_V1: Final[int] = 10034
KNOWLEDGE_SERVICE_GROUP_NAME_V1: Final[str] = "lyraflock_kb_service"
KNOWLEDGE_SERVICE_GID_V1: Final[int] = 10100
EVALUATION_EXECUTION_UID_V1: Final[int] = 10030
EVALUATION_EXECUTION_GID_V1: Final[int] = KNOWLEDGE_SERVICE_GID_V1
KNOWLEDGE_OPERATOR_GROUP_NAME_V1: Final[str] = "lyraflock_kb_operator"
KNOWLEDGE_OPERATOR_GID_V1: Final[int] = 10101
KNOWLEDGE_CONTROL_BINDING_FILE_MODE_V1: Final[int] = 0o440
KNOWLEDGE_KBCTL_CONTAINER_USER_V1: Final[str] = f"{KNOWLEDGE_KBCTL_UID_V1}:{KNOWLEDGE_SERVICE_GID_V1}"
KNOWLEDGE_PERSISTENT_UNIT_PREFIX_V1: Final[str] = "lyraflock-workbench-kb-"
KNOWLEDGE_PERSISTENT_SERVICE_UNITS_V1: Final[tuple[tuple[str, str], ...]] = (
    ("postgres", KNOWLEDGE_PERSISTENT_UNIT_PREFIX_V1 + "postgres.service"),
    ("qdrant", KNOWLEDGE_PERSISTENT_UNIT_PREFIX_V1 + "qdrant.service"),
    ("tei", KNOWLEDGE_PERSISTENT_UNIT_PREFIX_V1 + "tei.service"),
)
KNOWLEDGE_PERSISTENT_SERVICE_PATTERN_V1: Final[str] = KNOWLEDGE_PERSISTENT_UNIT_PREFIX_V1 + "*.service"
KNOWLEDGE_SYSTEMD_TARGET_UNIT_V1: Final[str] = "lyraflock-workbench-knowledge.target"
KNOWLEDGE_MANAGED_UNIT_PREFIX_V1: Final[str] = "lyraflock-kb-"
KNOWLEDGE_RUNTIME_SERVICE_UNIT_V1: Final[str] = KNOWLEDGE_MANAGED_UNIT_PREFIX_V1 + "runtime.service"
KNOWLEDGE_MANAGED_SERVICE_PATTERN_V1: Final[str] = KNOWLEDGE_MANAGED_UNIT_PREFIX_V1 + "*.service"
KNOWLEDGE_MANAGED_TIMER_PATTERN_V1: Final[str] = KNOWLEDGE_MANAGED_UNIT_PREFIX_V1 + "*.timer"
WORKBENCH_EVALUATION_PREPARATION_UNIT_PREFIX_V1: Final[str] = "lyraflock-workbench-evaluation-prepare@"
WORKBENCH_EVALUATION_PREPARATION_KIND_V1: Final[str] = "evaluation-prepare"
KNOWLEDGE_CONFIG_ROOT_PATH: Final[PurePosixPath] = PurePosixPath("/etc/lyraflock-kb")
KNOWLEDGE_STATE_ROOT_PATH: Final[PurePosixPath] = PurePosixPath("/var/lib/lyraflock-kb")
KNOWLEDGE_TZDB_ROOT_PATH: Final[PurePosixPath] = PurePosixPath("/opt/lyraflock-kb/tzdb")
KNOWLEDGE_MODEL_ROOT_PATH: Final[PurePosixPath] = PurePosixPath("/data/lyraflock-kb/models")
KNOWLEDGE_RESTORE_ROOT_PATH: Final[PurePosixPath] = PurePosixPath("/srv/lyraflock-kb-restore")
KNOWLEDGE_DATA_ROOT_PATH: Final[PurePosixPath] = PurePosixPath("/srv/lyraflock-kb")
KNOWLEDGE_RUNTIME_ROOT_PATH: Final[PurePosixPath] = PurePosixPath("/run/lyraflock-kb")
CONTAINER_SECRET_ROOT_PATH: Final[PurePosixPath] = PurePosixPath("/run/secrets")
POSTGRES_MIGRATOR_CREDENTIAL_PATH: Final[PurePosixPath] = CONTAINER_SECRET_ROOT_PATH / "postgres_migrator_credentials"
APPLICATION_EVALUATION_POSTGRES_SECRET_ID: Final[str] = "application_evaluation_postgres"
KNOWLEDGE_EVALUATION_POSTGRES_BINDING_PATH: Final[PurePosixPath] = (
    KNOWLEDGE_CONFIG_ROOT_PATH / "evaluation-postgres.json"
)
APPLICATION_EVALUATION_POSTGRES_SECRET_PATH: Final[PurePosixPath] = (
    CONTAINER_SECRET_ROOT_PATH / APPLICATION_EVALUATION_POSTGRES_SECRET_ID
)
KNOWLEDGE_APPLICATION_BINDING_PATH: Final[PurePosixPath] = KNOWLEDGE_CONFIG_ROOT_PATH / "application-binding.json"
KNOWLEDGE_APPLICATION_READER_PATH: Final[PurePosixPath] = KNOWLEDGE_CONFIG_ROOT_PATH / "application-reader.json"
KNOWLEDGE_EVALUATION_POLICY_PATH: Final[PurePosixPath] = KNOWLEDGE_CONFIG_ROOT_PATH / "evaluation-policy.json"
KNOWLEDGE_BINDING_RECORD_ROOT_PATH: Final[PurePosixPath] = KNOWLEDGE_STATE_ROOT_PATH / "binding-validation-records"
KNOWLEDGE_DOCLING_RUNTIME_VERIFICATION_RECORD_PATH: Final[PurePosixPath] = (
    KNOWLEDGE_STATE_ROOT_PATH / "image-build-verification-records" / "docling-worker-runtime-check.json"
)
KNOWLEDGE_BUILD_STAGING_ROOT_PATH: Final[PurePosixPath] = KNOWLEDGE_DATA_ROOT_PATH / "build"
KNOWLEDGE_INBOX_ROOT_PATH: Final[PurePosixPath] = KNOWLEDGE_DATA_ROOT_PATH / "inbox"
KNOWLEDGE_SFTP_BINDING_PATH: Final[PurePosixPath] = KNOWLEDGE_CONFIG_ROOT_PATH / "sftp-binding.json"
KNOWLEDGE_STORAGE_CAPACITY_PATH: Final[PurePosixPath] = KNOWLEDGE_CONFIG_ROOT_PATH / "storage-capacity.json"
KNOWLEDGE_VERSION_MANIFEST_SOURCE_PATH: Final[PurePosixPath] = KNOWLEDGE_CONFIG_ROOT_PATH / "SHA256SUMS.txt"
KNOWLEDGE_DOCUMENT_PARSER_SOCKET_ROOT_PATH: Final[PurePosixPath] = KNOWLEDGE_RUNTIME_ROOT_PATH / "document-parser"
KNOWLEDGE_DOCUMENT_PROCESSING_RUNTIME_BINDING_PATH: Final[PurePosixPath] = (
    KNOWLEDGE_RUNTIME_ROOT_PATH / "document-processing-runtime-binding.json"
)
KNOWLEDGE_STATIC_SECRET_ROOT_PATH: Final[PurePosixPath] = KNOWLEDGE_CONFIG_ROOT_PATH / "secrets"
KNOWLEDGE_CANDIDATE_LOCK_PATH: Final[PurePosixPath] = KNOWLEDGE_CONFIG_ROOT_PATH / "candidate-lock.json"
KNOWLEDGE_EMBEDDING_INSTANCE_PATH: Final[PurePosixPath] = KNOWLEDGE_CONFIG_ROOT_PATH / "embedding-instance.json"
KNOWLEDGE_QUERY_READER_MOUNTS_PATH: Final[PurePosixPath] = KNOWLEDGE_CONFIG_ROOT_PATH / "query-reader-mounts.json"
# 查询者跨维护继续读取自己的一代配置和安装证明；业务目录、Secret 与恢复账本仍属于实例。
KNOWLEDGE_GENERATION_INPUT_PATHS_V1: Final[tuple[PurePosixPath, ...]] = (
    KNOWLEDGE_CANDIDATE_LOCK_PATH,
    KNOWLEDGE_EMBEDDING_INSTANCE_PATH,
    KNOWLEDGE_VERSION_MANIFEST_SOURCE_PATH,
    KNOWLEDGE_APPLICATION_READER_PATH,
    KNOWLEDGE_STORAGE_CAPACITY_PATH,
    KNOWLEDGE_QUERY_READER_MOUNTS_PATH,
    KNOWLEDGE_BINDING_RECORD_ROOT_PATH,
)
KNOWLEDGE_BINDING_PROBE_PATH: Final[PurePosixPath] = KNOWLEDGE_LIBEXEC_ROOT_PATH / "kb-binding-probe"
KNOWLEDGE_KBCTL_LAUNCH_PATH: Final[PurePosixPath] = KNOWLEDGE_LIBEXEC_ROOT_PATH / "kbctl-launch"
KNOWLEDGE_SSH_RESTIC_HELPER_PATH: Final[PurePosixPath] = KNOWLEDGE_LIBEXEC_ROOT_PATH / "ssh-restic-v1"
TASK_MODEL_CONFIGURATION_PATH: Final[PurePosixPath] = KNOWLEDGE_CONFIG_ROOT_PATH / "task-model-provider.json"
# 包含至多 64 KiB 原始日历的 JSON 字符串转义，以及已准入模型参数与运行字段。
TASK_MODEL_CREDENTIALS_MAX_BYTES: Final[int] = 1 << 20
TASK_MODEL_CONFIGURATION_MAX_BYTES: Final[int] = 256 * 1024
TASK_MODEL_CREDENTIAL_ID: Final[str] = "task_model_provider_credential"
TASK_MODEL_CREDENTIAL_PATH: Final[PurePosixPath] = PurePosixPath("/run/secrets") / TASK_MODEL_CREDENTIAL_ID
KNOWLEDGE_CANONICAL_ROOT_PATH: Final[PurePosixPath] = KNOWLEDGE_DATA_ROOT_PATH / "canonical"
KNOWLEDGE_CAS_ROOT_PATH: Final[PurePosixPath] = KNOWLEDGE_DATA_ROOT_PATH / "cas"
KNOWLEDGE_SNAPSHOT_STAGING_BUILD_ROOT_PATH: Final[PurePosixPath] = (
    KNOWLEDGE_DATA_ROOT_PATH / "snapshot-staging" / "build"
)
KNOWLEDGE_RUNTIME_ISOLATED_RELATIVE_ROOT: Final[PurePosixPath] = PurePosixPath("runtime/lyraflock-kb")
KNOWLEDGE_ISOLATED_HOST_PREFIX_MAPPINGS_V1: Final[
    tuple[tuple[PurePosixPath, PurePosixPath], ...]
] = (
    (KNOWLEDGE_TZDB_ROOT_PATH, PurePosixPath("config/tzdb")),
    (KNOWLEDGE_MODEL_ROOT_PATH, PurePosixPath("data/lyraflock-kb/models")),
    (KNOWLEDGE_RESTORE_ROOT_PATH, PurePosixPath("restore/lyraflock-kb")),
    (KNOWLEDGE_STATE_ROOT_PATH, PurePosixPath("state/lyraflock-kb")),
    (KNOWLEDGE_CONFIG_ROOT_PATH, PurePosixPath("config/lyraflock-kb")),
    (KNOWLEDGE_RUNTIME_ROOT_PATH, KNOWLEDGE_RUNTIME_ISOLATED_RELATIVE_ROOT),
    (KNOWLEDGE_DATA_ROOT_PATH, PurePosixPath("data/lyraflock-kb")),
)
KNOWLEDGE_KBCTL_REQUEST_ROOT_PATH: Final[PurePosixPath] = KNOWLEDGE_RUNTIME_ROOT_PATH / "kbctl-request"
KNOWLEDGE_KBCTL_CONTEXT_ROOT_PATH: Final[PurePosixPath] = KNOWLEDGE_RUNTIME_ROOT_PATH / "kbctl-context"
KNOWLEDGE_SECRET_TMPFS_ROOT_PATH: Final[PurePosixPath] = KNOWLEDGE_RUNTIME_ROOT_PATH / "secrets"
KNOWLEDGE_TASK_INPUT_ROOT_PATH: Final[PurePosixPath] = KNOWLEDGE_RUNTIME_ROOT_PATH / "task-input"
KNOWLEDGE_TASK_RESULT_ROOT_PATH: Final[PurePosixPath] = KNOWLEDGE_RUNTIME_ROOT_PATH / "task-result"
KNOWLEDGE_TASK_BROKER_ROOT_PATH: Final[PurePosixPath] = KNOWLEDGE_RUNTIME_ROOT_PATH / "task-broker"
KNOWLEDGE_TASK_BROKER_STATE_ROOT_PATH: Final[PurePosixPath] = KNOWLEDGE_RUNTIME_ROOT_PATH / "task-broker-state"
KNOWLEDGE_CONTENT_TASK_BROKER_ROOT_PATH: Final[PurePosixPath] = KNOWLEDGE_RUNTIME_ROOT_PATH / "content-task-broker"
# 对账账本、原密封输入及结果必须跨正常停服保留。运行路径保持合同不变，
# 安装器将三个子目录分别绑定到本实例的持久 state 根；Secret 和临时目录仍在 tmpfs。
KNOWLEDGE_PERSISTENT_TASK_RUNTIME_BINDINGS_V1: Final[
    tuple[tuple[PurePosixPath, PurePosixPath], ...]
] = (
    (KNOWLEDGE_TASK_BROKER_STATE_ROOT_PATH, KNOWLEDGE_STATE_ROOT_PATH / "task-broker-state"),
    (KNOWLEDGE_TASK_INPUT_ROOT_PATH, KNOWLEDGE_STATE_ROOT_PATH / "task-input"),
    (KNOWLEDGE_TASK_RESULT_ROOT_PATH, KNOWLEDGE_STATE_ROOT_PATH / "task-result"),
)
KNOWLEDGE_ACCESS_CHANGE_TASK_ROOT_PATH: Final[PurePosixPath] = KNOWLEDGE_RUNTIME_ROOT_PATH / "access-change-task"
KNOWLEDGE_QDRANT_TASK_ROOT_PATH: Final[PurePosixPath] = KNOWLEDGE_RUNTIME_ROOT_PATH / "qdrant-task"
KNOWLEDGE_ACCESS_CHANGE_RECORD_ROOT_PATH: Final[PurePosixPath] = KNOWLEDGE_RUNTIME_ROOT_PATH / "access-change"
KNOWLEDGE_REQUEST_TARGET_PATH: Final[PurePosixPath] = KNOWLEDGE_RUNTIME_ROOT_PATH / "request.json"
KNOWLEDGE_ONE_SHOT_INPUT_PATH: Final[PurePosixPath] = KNOWLEDGE_RUNTIME_ROOT_PATH / "input.json"
KNOWLEDGE_IMPORT_BUILD_TASK_INPUT_PATH: Final[PurePosixPath] = KNOWLEDGE_RUNTIME_ROOT_PATH / "import-build-task.json"
KNOWLEDGE_PRODUCER_CONTEXT_PATH: Final[PurePosixPath] = KNOWLEDGE_RUNTIME_ROOT_PATH / "producer-context.json"
KNOWLEDGE_PRODUCED_SECRET_ROOT_PATH: Final[PurePosixPath] = KNOWLEDGE_RUNTIME_ROOT_PATH / "produced-secrets"
KNOWLEDGE_AUTHORITATIVE_OBSERVATION_REQUEST_PATH: Final[PurePosixPath] = (
    KNOWLEDGE_RUNTIME_ROOT_PATH / "authoritative-observation-request.json"
)
KNOWLEDGE_APPLICATION_PRODUCER_RESULT_PATH: Final[PurePosixPath] = (
    KNOWLEDGE_RUNTIME_ROOT_PATH / "application-producer-result.json"
)
KNOWLEDGE_APPLICATION_HOST_OBSERVATION_PATH: Final[PurePosixPath] = (
    KNOWLEDGE_RUNTIME_ROOT_PATH / "application-host-observation.json"
)
KNOWLEDGE_VERSION_BASELINE_RUNTIME_PATH: Final[PurePosixPath] = KNOWLEDGE_RUNTIME_ROOT_PATH / "version-baseline.json"
KNOWLEDGE_BUILD_FINALIZATION_TOKENIZER_BINDING_PATH: Final[PurePosixPath] = (
    KNOWLEDGE_RUNTIME_ROOT_PATH / "build-finalization-tokenizer.json"
)
KNOWLEDGE_RUNTIME_DIRECTORY_PATHS_V1: Final[tuple[PurePosixPath, ...]] = (
    KNOWLEDGE_KBCTL_REQUEST_ROOT_PATH,
    KNOWLEDGE_KBCTL_CONTEXT_ROOT_PATH,
    KNOWLEDGE_SECRET_TMPFS_ROOT_PATH,
    KNOWLEDGE_TASK_INPUT_ROOT_PATH,
    KNOWLEDGE_TASK_RESULT_ROOT_PATH,
    KNOWLEDGE_QDRANT_TASK_ROOT_PATH,
    KNOWLEDGE_ACCESS_CHANGE_TASK_ROOT_PATH,
    KNOWLEDGE_TASK_BROKER_ROOT_PATH,
    KNOWLEDGE_TASK_BROKER_STATE_ROOT_PATH,
    KNOWLEDGE_CONTENT_TASK_BROKER_ROOT_PATH,
)
ISOLATED_KNOWLEDGE_RUN_LABEL: Final[str] = "com.lyraflock-workbench.knowledge-run"
WORKBENCH_JOURNAL_NAMESPACE: Final[str] = "lyraflock-workbench"


@dataclass(frozen=True, slots=True)
class JournalRetentionPolicyV1:
    """journal 的容量上限和最长保留期；不承诺实际可查范围。"""

    maximum_age_seconds: int
    history_budget_bytes: int
    file_budget_bytes: int
    rotation_seconds: int


WORKBENCH_JOURNAL_RETENTION_V1: Final[JournalRetentionPolicyV1] = JournalRetentionPolicyV1(
    7 * 24 * 3600, 1024**3, 32 * 1024**2, 3600,
)
WORKBENCH_MANAGED_FILE_HEADER: Final[str] = "# LyraFlock internal workbench managed\n"
WORKBENCH_JOURNAL_CONFIG: Final[str] = (
    "[Journal]\nStorage=persistent\nSplitMode=none\n"
    f"SystemMaxUse={WORKBENCH_JOURNAL_RETENTION_V1.history_budget_bytes}\n"
    f"SystemMaxFileSize={WORKBENCH_JOURNAL_RETENTION_V1.file_budget_bytes}\n"
    f"MaxRetentionSec={WORKBENCH_JOURNAL_RETENTION_V1.maximum_age_seconds}s\n"
    f"MaxFileSec={WORKBENCH_JOURNAL_RETENTION_V1.rotation_seconds}s\n"
    "ForwardToSyslog=no\nForwardToKMsg=no\nForwardToConsole=no\nForwardToWall=no\n"
)


class RuntimeRootRole(StrEnum):
    """区分仓库与实例根下各类稳定运行根。"""

    BACKUP = "backup"
    CONTROL = "control"
    DEPLOYMENT_STORAGE = "deployment_storage"
    SENSITIVE_FILES = "sensitive_files"
    STATE = "state"


class RuntimeDirectoryRole(StrEnum):
    """区分正式宿主布局中的目录职责。"""

    CONTROL = "control"
    STORAGE_GENERATION_CONTROL = "storage_generation_control"
    BACKUP = "backup"
    DEPLOYMENT_STORAGE = "deployment_storage"


class ComposeRuntimeSourceKind(StrEnum):
    """声明 Compose 写挂载如何取得宿主 source。"""

    INSTANCE_ROOT = "instance_root"
    APPLICATION_STATE = "application_state"


CONTAINER_APPLICATION_ROOT: Final[PurePosixPath] = PurePosixPath("/app")


@dataclass(frozen=True, slots=True)
class RuntimeApplicationPathBoundary:
    """声明一个应用根内路径是固定根还是可配置子树。

    字段:
        relative_path（PurePosixPath）表示相对应用根的规范目录边界。
        allow_descendants（bool）表示配置可否选择该边界的更深子目录；为假时必须精确等于登记根。
    """

    relative_path: PurePosixPath
    allow_descendants: bool

    def __post_init__(self) -> None:
        """拒绝绝对路径、点段和非布尔模式，保证所有消费者取得同一可执行边界。"""

        if (
            not isinstance(self.relative_path, PurePosixPath)
            or self.relative_path.is_absolute()
            or not self.relative_path.parts
            or any(part in {"", ".", ".."} for part in self.relative_path.parts)
            or type(self.allow_descendants) is not bool
        ):
            raise ValueError("应用路径边界必须是规范相对目录和显式子目录模式")


def resolve_runtime_application_posix_path(
    value: object,
    *,
    application_root: PurePosixPath,
    boundary: RuntimeApplicationPathBoundary,
) -> PurePosixPath | None:
    """按容器 POSIX 路径风格解析并验证一个应用目录配置。

    参数:
        value（object）表示 resolved env 或预检 Settings 中的未信任路径文本。
        application_root（PurePosixPath）表示中央运行布局推导出的容器应用根。
        boundary（RuntimeApplicationPathBoundary）表示候选必须满足的固定根或子树合同。

    返回:
        PurePosixPath | None: 规范化候选满足边界时返回绝对容器路径；类型、控制字符、反斜杠、URL、
        独立相对锚点或目录归属非法时返回 ``None``。

    边界:
        本函数只执行纯词法 POSIX 解析，不访问宿主文件系统。部署 preflight 与 evidence 宿主映射
        共同使用，避免对 ``.`` / ``..`` 和 exact/descendants 形成两种解释。
    """

    if (
        not isinstance(value, str)
        or not value
        or value != value.strip()
        or any(character in value for character in "\x00\r\n\\")
        or "://" in value
        or not isinstance(application_root, PurePosixPath)
        or not application_root.is_absolute()
        or not isinstance(boundary, RuntimeApplicationPathBoundary)
    ):
        return None
    raw_candidate = PurePosixPath(value)
    candidate = PurePosixPath(
        posixpath.normpath(
            str(raw_candidate if raw_candidate.is_absolute() else application_root / raw_candidate)
        )
    )
    allowed_root = application_root / boundary.relative_path
    if not boundary.allow_descendants:
        return candidate if candidate == allowed_root else None
    try:
        candidate.relative_to(allowed_root)
    except ValueError:
        return None
    return candidate


@dataclass(frozen=True)
class RuntimeRootSpec:
    """描述一个稳定运行根的角色与相对路径。"""

    role: RuntimeRootRole
    relative_path: PurePosixPath

    def __post_init__(self) -> None:
        """校验角色类型及单层、相对且无点段的运行根。"""

        if (
            not isinstance(self.role, RuntimeRootRole)
            or not isinstance(self.relative_path, PurePosixPath)
            or self.relative_path.is_absolute()
            or len(self.relative_path.parts) != 1
        ):
            raise ValueError("运行根必须是单层相对目录")
        if self.relative_path.name in {"", ".", ".."}:
            raise ValueError("运行根名称非法")


@dataclass(frozen=True)
class RuntimeDirectorySpec:
    """描述正式宿主目录、属主及其可选 Compose 写挂载。"""

    role: RuntimeDirectoryRole
    relative_path: PurePosixPath
    owner_uid: int
    owner_gid: int
    compose_source_kind: ComposeRuntimeSourceKind | None = None
    compose_target: PurePosixPath | None = None
    parent_role: RuntimeDirectoryRole | None = None

    def __post_init__(self) -> None:
        """校验宿主目录身份、属主、父角色和 Compose 挂载语义。"""

        if (
            not isinstance(self.role, RuntimeDirectoryRole)
            or not isinstance(self.relative_path, PurePosixPath)
            or self.relative_path.is_absolute()
            or any(part in {"", ".", ".."} for part in self.relative_path.parts)
        ):
            raise ValueError("宿主运行目录必须是规范相对路径")
        if (
            type(self.owner_uid) is not int
            or type(self.owner_gid) is not int
            or self.owner_uid < 0
            or self.owner_gid < 0
        ):
            raise ValueError("宿主运行目录属主必须是非负数值身份")
        if self.compose_source_kind is not None and not isinstance(
            self.compose_source_kind,
            ComposeRuntimeSourceKind,
        ):
            raise ValueError("Compose source 类型非法")
        if (self.compose_source_kind is None) != (self.compose_target is None):
            raise ValueError("Compose source 类型与 target 必须同时声明或同时省略")
        if self.compose_target is not None and (
            not isinstance(self.compose_target, PurePosixPath)
            or not self.compose_target.is_absolute()
            or ".." in self.compose_target.parts
        ):
            raise ValueError("Compose target 必须是规范绝对容器路径")
        if self.parent_role is not None and not isinstance(
            self.parent_role,
            RuntimeDirectoryRole,
        ):
            raise ValueError("宿主运行目录父角色类型非法")
        if self.parent_role is self.role:
            raise ValueError("宿主运行目录不能把自身声明为父目录")

    def require_compose_binding(
        self,
    ) -> tuple[ComposeRuntimeSourceKind, PurePosixPath]:
        """返回该目录完整的 Compose source 类型和容器 target。

        返回:
            tuple[ComposeRuntimeSourceKind, PurePosixPath]: 已由目录契约成对校验的 Compose 绑定。

        异常:
            ValueError: 该目录没有登记 Compose 挂载语义时抛出。
        """

        if self.compose_source_kind is None or self.compose_target is None:
            raise ValueError("宿主运行目录未登记 Compose 绑定")
        return self.compose_source_kind, self.compose_target


RUNTIME_ROOT_SPECS: Final[tuple[RuntimeRootSpec, ...]] = (
    RuntimeRootSpec(RuntimeRootRole.BACKUP, PurePosixPath(".local_backups")),
    RuntimeRootSpec(RuntimeRootRole.CONTROL, PurePosixPath(".local_control")),
    RuntimeRootSpec(
        RuntimeRootRole.DEPLOYMENT_STORAGE,
        PurePosixPath(".local_storage"),
    ),
    RuntimeRootSpec(RuntimeRootRole.SENSITIVE_FILES, PurePosixPath(".local_secrets")),
    RuntimeRootSpec(RuntimeRootRole.STATE, PurePosixPath(".local_state")),
)
_RUNTIME_ROOT_SPECS_BY_ROLE: Final[dict[RuntimeRootRole, RuntimeRootSpec]] = {
    spec.role: spec for spec in RUNTIME_ROOT_SPECS
}
if len(_RUNTIME_ROOT_SPECS_BY_ROLE) != len(RUNTIME_ROOT_SPECS):
    raise RuntimeError("运行根角色重复")
if len({spec.relative_path for spec in RUNTIME_ROOT_SPECS}) != len(RUNTIME_ROOT_SPECS):
    raise RuntimeError("运行根路径重复")


def runtime_root_path(role: RuntimeRootRole) -> PurePosixPath:
    """返回角色登记的稳定运行根。

    参数:
        role（RuntimeRootRole）表示需要查询的运行根职责。

    返回:
        PurePosixPath: 该职责唯一登记的单层相对路径。
    """

    return _RUNTIME_ROOT_SPECS_BY_ROLE[role].relative_path


LOCAL_BACKUP_PATH: Final[str] = runtime_root_path(RuntimeRootRole.BACKUP).as_posix()
LOCAL_CONTROL_PATH: Final[str] = runtime_root_path(RuntimeRootRole.CONTROL).as_posix()
LOCAL_SECRET_PATH: Final[str] = runtime_root_path(RuntimeRootRole.SENSITIVE_FILES).as_posix()
LOCAL_STATE_PATH: Final[str] = runtime_root_path(RuntimeRootRole.STATE).as_posix()

LOCAL_TOOL_ARTIFACT_PATH: Final[str] = ".tool_artifacts"
_LOCAL_TOOL_ARTIFACT_ROOT: Final[PurePosixPath] = PurePosixPath(LOCAL_TOOL_ARTIFACT_PATH)
if (
    _LOCAL_TOOL_ARTIFACT_ROOT.is_absolute()
    or len(_LOCAL_TOOL_ARTIFACT_ROOT.parts) != 1
    or not _LOCAL_TOOL_ARTIFACT_ROOT.name.startswith(".")
    or _LOCAL_TOOL_ARTIFACT_ROOT.name in {".", ".."}
):
    raise RuntimeError("本地工具产物根必须是隐藏的单段仓库相对路径")
STORAGE_BACKUP_KEY_PATH: Final[str] = f"{LOCAL_SECRET_PATH}/storage_backup.key"
STORAGE_TOMBSTONE_LEDGER_FILE_NAME: Final[str] = "deletion-tombstones.aesgcm"
STORAGE_TOMBSTONE_LEDGER_PATH: Final[str] = f"{LOCAL_BACKUP_PATH}/{STORAGE_TOMBSTONE_LEDGER_FILE_NAME}"
STORAGE_UPLOAD_CLEANUP_LOCK_NAME: Final[str] = "upload-cleanup.lock"
STORAGE_GENERATION_CONTROL_PATH: Final[str] = f"{LOCAL_CONTROL_PATH}/storage-generation"
OPERATION_LOCK_FILE_NAME: Final[str] = "operation.lock"
OPERATION_LOCK_RUNTIME_TARGET: Final[PurePosixPath] = PurePosixPath("/run/lyraflock-ai-operation.lock")

RUNTIME_DIRECTORY_SPECS: Final[tuple[RuntimeDirectorySpec, ...]] = (
    RuntimeDirectorySpec(
        RuntimeDirectoryRole.CONTROL,
        PurePosixPath(LOCAL_CONTROL_PATH),
        CONTROL_UID,
        CONTROL_GID,
    ),
    RuntimeDirectorySpec(
        RuntimeDirectoryRole.STORAGE_GENERATION_CONTROL,
        PurePosixPath(STORAGE_GENERATION_CONTROL_PATH),
        CONTROL_UID,
        CONTROL_GID,
        parent_role=RuntimeDirectoryRole.CONTROL,
    ),
    RuntimeDirectorySpec(
        RuntimeDirectoryRole.BACKUP,
        PurePosixPath(LOCAL_BACKUP_PATH),
        RUNTIME_UID,
        RUNTIME_GID,
        ComposeRuntimeSourceKind.INSTANCE_ROOT,
        CONTAINER_APPLICATION_ROOT / LOCAL_BACKUP_PATH,
    ),
    RuntimeDirectorySpec(
        RuntimeDirectoryRole.DEPLOYMENT_STORAGE,
        PurePosixPath(LOCAL_STATE_PATH),
        RUNTIME_UID,
        RUNTIME_GID,
        ComposeRuntimeSourceKind.APPLICATION_STATE,
        CONTAINER_APPLICATION_ROOT / LOCAL_STATE_PATH,
    ),

)
_RUNTIME_DIRECTORY_SPECS_BY_ROLE: Final[dict[RuntimeDirectoryRole, RuntimeDirectorySpec]] = {
    spec.role: spec for spec in RUNTIME_DIRECTORY_SPECS
}
if len(_RUNTIME_DIRECTORY_SPECS_BY_ROLE) != len(RUNTIME_DIRECTORY_SPECS):
    raise RuntimeError("宿主运行目录角色重复")
if len({spec.relative_path for spec in RUNTIME_DIRECTORY_SPECS}) != len(RUNTIME_DIRECTORY_SPECS):
    raise RuntimeError("宿主运行目录路径重复")
_compose_runtime_targets = tuple(
    spec.compose_target for spec in RUNTIME_DIRECTORY_SPECS if spec.compose_target is not None
)
if len(set(_compose_runtime_targets)) != len(_compose_runtime_targets):
    raise RuntimeError("Compose 运行目录 target 重复")
for _runtime_directory_spec in RUNTIME_DIRECTORY_SPECS:
    if _runtime_directory_spec.parent_role is None:
        if len(_runtime_directory_spec.relative_path.parts) != 1:
            raise RuntimeError("未声明父角色的宿主运行目录必须位于实例根")
        continue
    _parent_runtime_directory_spec = _RUNTIME_DIRECTORY_SPECS_BY_ROLE.get(_runtime_directory_spec.parent_role)
    if (
        _parent_runtime_directory_spec is None
        or _runtime_directory_spec.relative_path.parent != _parent_runtime_directory_spec.relative_path
    ):
        raise RuntimeError("宿主运行目录父角色与路径层级不一致")


def compose_runtime_directory_specs(
    specs: tuple[RuntimeDirectorySpec, ...] = RUNTIME_DIRECTORY_SPECS,
) -> tuple[RuntimeDirectorySpec, ...]:
    """投影登记了 Compose 写挂载的宿主目录。

    参数:
        specs（tuple[RuntimeDirectorySpec, ...]）表示待投影的类型化宿主目录集合。

    返回:
        tuple[RuntimeDirectorySpec, ...]: 按登记顺序保留 source 类型和容器 target 均完整的目录。
    """

    return tuple(spec for spec in specs if spec.compose_source_kind is not None)


def compose_application_root_path() -> PurePosixPath:
    """返回容器应用工作根的中央登记。

    返回:
        PurePosixPath: backend、operations、运行目录挂载与部署探针共用的绝对应用根。

    边界:
        部署预检据此解释应用内相对路径；调用方不得从某个卷 target 的父目录反推应用根，也不得
        复制 ``/app`` 字面值。
    """

    return CONTAINER_APPLICATION_ROOT


__all__ = [
    "APPLICATION_EVALUATION_POSTGRES_SECRET_ID",
    "POSTGRES_MIGRATOR_CREDENTIAL_PATH",
    "APPLICATION_EVALUATION_POSTGRES_SECRET_PATH",
    "ComposeRuntimeSourceKind",
    "CONTAINER_APPLICATION_ROOT",
    "HOST_BUSCTL_EXECUTABLE_PATH",
    "HOST_DOCKER_EXECUTABLE_PATH",
    "DEPLOYMENT_BUILDX_TOOL_ROOT",
    "HOST_FINDMNT_EXECUTABLE_PATH",
    "HOST_GROUPADD_EXECUTABLE_PATH",
    "HOST_JOURNALCTL_EXECUTABLE_PATH",
    "HOST_MOUNT_EXECUTABLE_PATH",
    "HOST_IP_EXECUTABLE_PATH",
    "HOST_MOUNTPOINT_EXECUTABLE_PATH",
    "HOST_NOLOGIN_SHELL_PATH",
    "HOST_NVIDIA_CTK_EXECUTABLE_PATH",
    "HOST_PYTHON312_EXECUTABLE_PATH",
    "KNOWLEDGE_HOST_PYTHON_ISOLATION_ARGUMENT_V1",
    "KNOWLEDGE_HOST_PYTHON_ROOT_PATH",
    "KNOWLEDGE_HOST_PYTHON_STDLIB_ARCHIVE_PATH",
    "HOST_RUNUSER_EXECUTABLE_PATH",
    "HOST_SETPRIV_EXECUTABLE_PATH",
    "HOST_SUDO_EXECUTABLE_PATH",
    "HOST_CONTROL_SECURE_PATH_V1",
    "HOST_SYSTEMCTL_EXECUTABLE_PATH",
    "HOST_SYSTEMD_ANALYZE_EXECUTABLE_PATH",
    "HOST_SYSTEMD_ESCAPE_EXECUTABLE_PATH",
    "HOST_SYSTEMD_TMPFILES_EXECUTABLE_PATH",
    "HOST_UMOUNT_EXECUTABLE_PATH",
    "HOST_USERADD_EXECUTABLE_PATH",
    "HOST_USERMOD_EXECUTABLE_PATH",
    "HOST_VISUDO_EXECUTABLE_PATH",
    "managed_nonlogin_account_add_command_v1",
    "ISOLATED_KNOWLEDGE_RUN_LABEL",
    "KNOWLEDGE_ACCESS_CHANGE_RECORD_ROOT_PATH",
    "KNOWLEDGE_ACCESS_CHANGE_TASK_ROOT_PATH",
    "KNOWLEDGE_APPLICATION_BINDING_PATH",
    "KNOWLEDGE_APPLICATION_HOST_OBSERVATION_PATH",
    "KNOWLEDGE_APPLICATION_PRODUCER_RESULT_PATH",
    "KNOWLEDGE_APPLICATION_READER_PATH",
    "KNOWLEDGE_AUTHORITATIVE_OBSERVATION_REQUEST_PATH",
    "KNOWLEDGE_BINDING_PROBE_PATH",
    "KNOWLEDGE_BINDING_RECORD_ROOT_PATH",
    "KNOWLEDGE_GENERATION_INPUT_PATHS_V1",
    "KNOWLEDGE_QUERY_READER_MOUNTS_PATH",
    "KNOWLEDGE_BUILD_FINALIZATION_TOKENIZER_BINDING_PATH",
    "KNOWLEDGE_BUILD_STAGING_ROOT_PATH",
    "KNOWLEDGE_CANDIDATE_LOCK_PATH",
    "KNOWLEDGE_EMBEDDING_INSTANCE_PATH",
    "KNOWLEDGE_KBCTL_LAUNCH_PATH",
    "KNOWLEDGE_KBCTL_CONTAINER_USER_V1",
    "KNOWLEDGE_KBCTL_UID_V1",
    "KNOWLEDGE_KBCTL_SUDOERS_PATH",
    "KNOWLEDGE_MAINTENANCE_ACCOUNT_NAME_V1",
    "KNOWLEDGE_MAINTENANCE_UID_V1",
    "KNOWLEDGE_OPERATOR_GID_V1",
    "KNOWLEDGE_OPERATOR_GROUP_NAME_V1",
    "KNOWLEDGE_SERVICE_GID_V1",
    "EVALUATION_EXECUTION_UID_V1",
    "EVALUATION_EXECUTION_GID_V1",
    "KNOWLEDGE_SERVICE_GROUP_NAME_V1",
    "KNOWLEDGE_CONTROL_BINDING_FILE_MODE_V1",
    "KNOWLEDGE_KBCTL_CONTEXT_ROOT_PATH",
    "KNOWLEDGE_KBCTL_REQUEST_ROOT_PATH",
    "KNOWLEDGE_CONTENT_TASK_BROKER_ROOT_PATH",
    "KNOWLEDGE_CONFIG_ROOT_PATH",
    "KNOWLEDGE_DATA_ROOT_PATH",
    "KNOWLEDGE_CANONICAL_ROOT_PATH",
    "KNOWLEDGE_CAS_ROOT_PATH",
    "KNOWLEDGE_DOCLING_RUNTIME_VERIFICATION_RECORD_PATH",
    "KNOWLEDGE_DOCUMENT_PARSER_SOCKET_ROOT_PATH",
    "KNOWLEDGE_DOCUMENT_PROCESSING_RUNTIME_BINDING_PATH",
    "KNOWLEDGE_EVALUATION_POLICY_PATH",
    "KNOWLEDGE_IMPORT_BUILD_TASK_INPUT_PATH",
    "KNOWLEDGE_INBOX_ROOT_PATH",
    "KNOWLEDGE_ISOLATED_HOST_PREFIX_MAPPINGS_V1",
    "KNOWLEDGE_MODEL_ROOT_PATH",
    "KNOWLEDGE_ONE_SHOT_INPUT_PATH",
    "KNOWLEDGE_PRODUCED_SECRET_ROOT_PATH",
    "KNOWLEDGE_QDRANT_TASK_ROOT_PATH",
    "KNOWLEDGE_PERSISTENT_TASK_RUNTIME_BINDINGS_V1",
    "KNOWLEDGE_SFTP_BINDING_PATH",
    "KNOWLEDGE_SSH_RESTIC_HELPER_PATH",
    "KNOWLEDGE_STATE_ROOT_PATH",
    "KNOWLEDGE_STATIC_SECRET_ROOT_PATH",
    "KNOWLEDGE_STORAGE_CAPACITY_PATH",
    "KNOWLEDGE_TZDB_ROOT_PATH",
    "KNOWLEDGE_VERSION_MANIFEST_SOURCE_PATH",
    "KNOWLEDGE_SNAPSHOT_STAGING_BUILD_ROOT_PATH",
    "KNOWLEDGE_RUNTIME_DIRECTORY_PATHS_V1",
    "KNOWLEDGE_RUNTIME_ISOLATED_RELATIVE_ROOT",
    "KNOWLEDGE_RUNTIME_ROOT_PATH",
    "KNOWLEDGE_SECRET_TMPFS_ROOT_PATH",
    "KNOWLEDGE_TASK_BROKER_ROOT_PATH",
    "KNOWLEDGE_TASK_BROKER_STATE_ROOT_PATH",
    "KNOWLEDGE_TASK_INPUT_ROOT_PATH",
    "KNOWLEDGE_TASK_RESULT_ROOT_PATH",
    "KNOWLEDGE_VERSION_BASELINE_RUNTIME_PATH",
    "KNOWLEDGE_MANAGED_SERVICE_PATTERN_V1",
    "KNOWLEDGE_MANAGED_TIMER_PATTERN_V1",
    "KNOWLEDGE_MANAGED_UNIT_PREFIX_V1",
    "KNOWLEDGE_PERSISTENT_SERVICE_PATTERN_V1",
    "KNOWLEDGE_PERSISTENT_SERVICE_UNITS_V1",
    "KNOWLEDGE_PERSISTENT_UNIT_PREFIX_V1",
    "KNOWLEDGE_RUNTIME_SERVICE_UNIT_V1",
    "KNOWLEDGE_SYSTEMD_TARGET_UNIT_V1",
    "LOCAL_BACKUP_PATH",
    "LOCAL_CONTROL_PATH",
    "LOCAL_SECRET_PATH",
    "LOCAL_STATE_PATH",
    "LOCAL_TOOL_ARTIFACT_PATH",
    "OPERATION_LOCK_FILE_NAME",
    "MODEL_RESOURCE_LOCK_DIRECTORY_PATH",
    "PLUGIN_CONFIGURATION_RUNTIME_ROOT",
    "MODEL_CATALOG_FILENAME",
    "MODEL_CHECKS_FILENAME",
    "MODEL_GENERATION_FILENAME",
    "PLUGIN_CONFIGURATION_RUNTIME_FILE",
    "OPERATION_LOCK_RUNTIME_TARGET",
    "RUNTIME_DIRECTORY_MODE",
    "RUNTIME_DIRECTORY_SPECS",
    "RUNTIME_LOCK_FILE_MODE",
    "RUNTIME_ROOT_SPECS",
    "RuntimeDirectoryRole",
    "RuntimeDirectorySpec",
    "RuntimeRootRole",
    "RuntimeRootSpec",
    "RuntimeApplicationPathBoundary",
    "STORAGE_BACKUP_KEY_PATH",
    "STORAGE_GENERATION_CONTROL_PATH",
    "STORAGE_TOMBSTONE_LEDGER_FILE_NAME",
    "STORAGE_TOMBSTONE_LEDGER_PATH",
    "STORAGE_UPLOAD_CLEANUP_LOCK_NAME",
    "TASK_MODEL_CONFIGURATION_PATH",
    "TASK_MODEL_CONFIGURATION_MAX_BYTES",
    "TASK_MODEL_CREDENTIALS_MAX_BYTES",
    "TASK_MODEL_CREDENTIAL_ID",
    "TASK_MODEL_CREDENTIAL_PATH",
    "compose_runtime_directory_specs",
    "compose_application_root_path",
    "resolve_runtime_application_posix_path",
    "runtime_root_path",
    "WORKBENCH_DIAGNOSTICS_HELPER_PATH",
    "WORKBENCH_FRONTEND_ARTIFACT_ROOT_PATH",
    "WORKBENCH_PYTHON_ENVIRONMENT_ROOT_PATH",
    "WORKBENCH_INSTALLATION_PATH",
    "WORKBENCH_OCI_CONFIG_PATH",
    "WORKBENCH_OCI_EXECUTOR_REGISTRATION",
    "WORKBENCH_OCI_EXECUTION_INSTANCE",
    "WORKBENCH_OCI_MAINTENANCE_RESOURCES",
    "WORKBENCH_OCI_PORT_ROOT",
    "WORKBENCH_CADDYFILE_PATH_V1",
    "WORKBENCH_TLS_RUNTIME_DIRECTORY_V1",
    "WORKBENCH_APPLICATION_STARTUP_BUDGET_SECONDS_V1",
    "WORKBENCH_JOURNAL_CONFIG",
    "WORKBENCH_MANAGED_FILE_HEADER",
    "WORKBENCH_JOURNAL_RETENTION_V1",
    "JournalRetentionPolicyV1",
    "WORKBENCH_JOURNAL_NAMESPACE",
    "WORKBENCH_MAINTENANCE_HELPER_PATH",
    "WORKBENCH_OPERATION_HELPER_PATH",
    "KNOWLEDGE_OPERATION_AUTHORITY_HELPER_PATH",
    "KNOWLEDGE_VISUAL_BACKFILL_PATH",
    "KNOWLEDGE_VISUAL_RECOGNITION_HELPER_PATH",
    "KNOWLEDGE_EVALUATION_CONTROL_HELPER_PATH",
    "WORKBENCH_NATIVE_SERVICES_V1",
    "WORKBENCH_SERVICE_UNITS_V1",
    "WORKBENCH_EVALUATION_PREPARATION_UNIT_PREFIX_V1",
    "WORKBENCH_EVALUATION_PREPARATION_KIND_V1",
    "workbench_frontend_artifact_path_v1",
]
