"""安装器和导入代理共用的 ClamAV 特征库、阶段配置和实例内路径。"""

from pathlib import PurePosixPath
from typing import Final

from agent_contracts.deployment.runtime_layout import (
    KNOWLEDGE_CONFIG_ROOT_PATH,
    KNOWLEDGE_MANAGED_UNIT_PREFIX_V1,
    KNOWLEDGE_STATE_ROOT_PATH,
)

CLAMAV_SCANNER_UID_V1: Final[int] = 10022
CLAMAV_SCANNER_GID_V1: Final[int] = 10022
CLAMAV_SIGNATURE_MEMBER_NAMES_V1: Final[tuple[str, ...]] = ("bytecode.cvd", "daily.cvd", "main.cvd")
CLAMAV_ENGINE_UNITS_V1: Final = tuple(
    ("clamav-" + stage, KNOWLEDGE_MANAGED_UNIT_PREFIX_V1 + "clamav-" + stage + ".service")
    for stage in ("raw", "canonical")
)
CLAMAV_GENERATION_ENV_V1: Final = "LYRAFLOCK_CLAMAV_VERIFICATION"
CLAMAV_PROTOCOL_V1: Final = "stage_clamd_unix_fdpass_v1"
CLAMAV_ENGINE_CONFIG_TARGET_V1: Final = "/stage.conf"
CLAMAV_CHANNEL_TARGET_V1: Final = "/channel"
CLAMAV_SOCKET_TARGET_V1: Final = "/channel/scan.sock"
CLAMAV_CLIENT_COMMAND_V1: Final = (
    "/usr/bin/clamdscan", "--config-file=/stage.conf", "--fdpass", "--no-summary", "/scan/input",
)


def clamav_engine_paths_v1(stage: str) -> tuple[PurePosixPath, PurePosixPath]:
    """返回指定阶段只读配置文件和仅供该实例引擎创建套接字的目录。"""
    if stage not in ("raw", "canonical"):
        raise ValueError("clamav_stage_invalid")
    return KNOWLEDGE_CONFIG_ROOT_PATH / "clamav" / (stage + ".conf"), KNOWLEDGE_STATE_ROOT_PATH / "clamav" / stage


def clamav_engine_config_v1(stage: str) -> bytes:
    """生成完整的阶段配置。引擎每次都扫描收到的文件描述符，不保留清洁结果。"""
    limits = {"raw": (1024, 100), "canonical": (512, 500)}
    scan_mib, file_mib = limits[stage]
    return (
        f"Foreground yes\nLocalSocket {CLAMAV_SOCKET_TARGET_V1}\nLocalSocketMode 0600\nFixStaleSocket yes\n"
        "DatabaseDirectory /var/lib/clamav\nTemporaryDirectory /tmp\nOfficialDatabaseOnly yes\n"
        "Bytecode yes\nBytecodeUnsigned no\nScanArchive yes\nAlertExceedsMax yes\nDisableCache yes\n"
        "FollowDirectorySymlinks no\nFollowFileSymlinks no\nCrossFilesystems no\n"
        "MaxRecursion 16\nMaxFiles 10000\nMaxScanTime 110000\nMaxThreads 1\n"
        "SelfCheck 0\nConcurrentDatabaseReload no\nEnableReloadCommand no\nEnableShutdownCommand no\n"
        "EnableStatsCommand no\nLogFile /tmp/clamd.log\nLogClean no\n"
        f"MaxScanSize {scan_mib}M\nMaxFileSize {file_mib}M\nPCREMaxFileSize {file_mib}M\n"
    ).encode("ascii")

__all__ = [
    "CLAMAV_CHANNEL_TARGET_V1",
    "CLAMAV_CLIENT_COMMAND_V1",
    "CLAMAV_ENGINE_CONFIG_TARGET_V1",
    "CLAMAV_ENGINE_UNITS_V1",
    "CLAMAV_GENERATION_ENV_V1",
    "CLAMAV_PROTOCOL_V1",
    "CLAMAV_SCANNER_GID_V1",
    "CLAMAV_SCANNER_UID_V1",
    "CLAMAV_SIGNATURE_MEMBER_NAMES_V1",
    "CLAMAV_SOCKET_TARGET_V1",
    "clamav_engine_config_v1",
    "clamav_engine_paths_v1",
]
