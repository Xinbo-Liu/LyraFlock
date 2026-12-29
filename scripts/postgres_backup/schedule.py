"""渲染每日全量备份、每周真实恢复的固定计划，不自动安装或启动任何单元。"""

import hashlib
from pathlib import Path

from scripts.common.python_layout import repository_python_module_command
from scripts.postgres_backup.config import ManagedBackupBinding


def _argument(value: str) -> str:
    """按 systemd 规则引用单个参数，拒绝换行和 NUL。"""
    if any(char in value for char in "\r\n\x00"):
        raise ValueError("postgres_backup_schedule_argument_invalid")
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%") + '"'


def render_schedule(binding: ManagedBackupBinding, binding_file: Path) -> dict[str, str]:
    """生成每日备份和每周恢复的 systemd 单元，使用绑定中登记的 Python。"""
    if not binding_file.is_absolute() or not binding.python_executable.is_absolute():
        raise ValueError("postgres_backup_schedule_absolute_paths_required")
    prefix = "lyraflock-pg-backup-" + hashlib.sha256(binding.instance_id.encode()).hexdigest()[:16]
    result: dict[str, str] = {}
    for suffix, action, calendar, description in (
        ("daily", "create", "*-*-* 02:00:00 UTC", "Daily encrypted PostgreSQL full backup"),
        ("weekly", "restore-rehearsal", "Sun *-*-* 03:00:00 UTC", "Weekly isolated PostgreSQL restore rehearsal"),
    ):
        name = prefix + "-" + suffix
        arguments = repository_python_module_command(
            binding.python_executable,
            binding.code_root,
            "scripts.postgres_backup",
            "--binding",
            str(binding_file),
            action,
        )
        result[name + ".service"] = (
            "[Unit]\nDescription=" + description + "\nAfter=network-online.target docker.service\n"
            "Wants=network-online.target\n\n[Service]\nType=oneshot\nUser=root\nUMask=0077\n"
            "Environment=PYTHONDONTWRITEBYTECODE=1\nExecStart=:"
            + " ".join(_argument(item) for item in arguments)
            + "\nTimeoutStartSec="
            + str(binding.command_timeout_seconds * 12 + 300)
            + "\nKillMode=control-group\nStandardOutput=journal\nStandardError=journal\n"
        )
        result[name + ".timer"] = (
            "[Unit]\nDescription="
            + description
            + " schedule\n\n[Timer]\nOnCalendar="
            + calendar
            + "\nPersistent=true\nAccuracySec=60s\nUnit="
            + name
            + ".service\n\n[Install]\nWantedBy=timers.target\n"
        )
    return result
