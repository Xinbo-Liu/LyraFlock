"""生成知识任务目录规则，核对恢复材料的持久来源及运行时绑定。"""

from __future__ import annotations

import json
import os
import stat
import subprocess
from pathlib import Path

from agent_contracts.deployment.runtime_layout import (
    HOST_FINDMNT_EXECUTABLE_PATH,
    HOST_MOUNTPOINT_EXECUTABLE_PATH,
    KNOWLEDGE_PERSISTENT_TASK_RUNTIME_BINDINGS_V1,
    KNOWLEDGE_RUNTIME_DIRECTORY_PATHS_V1,
    KNOWLEDGE_RUNTIME_ISOLATED_RELATIVE_ROOT,
    KNOWLEDGE_RUNTIME_ROOT_PATH,
    KNOWLEDGE_SERVICE_GROUP_NAME_V1,
    KNOWLEDGE_STATE_ROOT_PATH,
    KNOWLEDGE_TASK_BROKER_ROOT_PATH,
    WORKBENCH_MANAGED_FILE_HEADER,
)
from deploy.knowledge_base import KnowledgeInstallationError


def render_runtime_tmpfiles_v1(run_root: Path) -> str:
    """安装与旧记录接续共用同一目录布局及权限，不按目录名字另建允许列表。"""
    runtime = run_root / Path(KNOWLEDGE_RUNTIME_ISOLATED_RELATIVE_ROOT)
    service_directory = f"0750 root {KNOWLEDGE_SERVICE_GROUP_NAME_V1}"
    return WORKBENCH_MANAGED_FILE_HEADER + "".join(
        f"d {runtime / path.name} "
        f"{service_directory if path == KNOWLEDGE_TASK_BROKER_ROOT_PATH else '0700 root root'} -\n"
        for path in KNOWLEDGE_RUNTIME_DIRECTORY_PATHS_V1
    )


def persistent_task_mount_paths_v1(run_root: Path) -> tuple[tuple[Path, Path], ...]:
    """从部署布局真源投影当前实例的运行目标和持久来源。"""
    runtime = run_root / Path(KNOWLEDGE_RUNTIME_ISOLATED_RELATIVE_ROOT)
    state = run_root / "state/lyraflock-kb"
    return tuple(
        (runtime / Path(target.relative_to(KNOWLEDGE_RUNTIME_ROOT_PATH)),
         state / Path(source.relative_to(KNOWLEDGE_STATE_ROOT_PATH)))
        for target, source in KNOWLEDGE_PERSISTENT_TASK_RUNTIME_BINDINGS_V1
    )


def require_persistent_task_mounts_v1(run_root: Path) -> None:
    """逐个核对受管 RW bind；缺挂载不能当作空恢复账本。"""
    for target, source in persistent_task_mount_paths_v1(run_root):
        try:
            if source.resolve(strict=True) != source or target.resolve(strict=True) != target:
                raise ValueError("redirected recovery mount")
            for path in (source, *source.parents, target, *target.parents):
                info = path.lstat()
                if info.st_uid != 0 or stat.S_IMODE(info.st_mode) & 0o022:
                    raise ValueError("writable recovery parent")
            source_info, target_info = source.lstat(), target.lstat()
            if (not stat.S_ISDIR(source_info.st_mode) or not stat.S_ISDIR(target_info.st_mode)
                    or (source_info.st_uid, source_info.st_gid) != (0, 0)
                    or (target_info.st_uid, target_info.st_gid) != (0, 0)
                    or stat.S_IMODE(source_info.st_mode) != 0o700
                    or stat.S_IMODE(target_info.st_mode) != 0o700
                    or not os.path.samestat(source_info, target_info)):
                raise ValueError("recovery source identity")
            mounted = subprocess.run(
                (str(HOST_MOUNTPOINT_EXECUTABLE_PATH), "--quiet", str(target)),
                capture_output=True, timeout=10, check=False,
            )
            if mounted.returncode != 0:
                raise ValueError("recovery target unmounted")
            facts = subprocess.run(
                (str(HOST_FINDMNT_EXECUTABLE_PATH), "--json", "--mountpoint", str(target),
                 "--output", "FSTYPE,OPTIONS"),
                capture_output=True, text=True, timeout=10, check=False,
            )
            if facts.returncode != 0:
                raise ValueError("recovery mount unreadable")
            report = json.loads(facts.stdout)
            if not isinstance(report, dict):
                raise ValueError("recovery mount facts")
            rows = report.get("filesystems")
            if (not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict)
                    or set(rows[0]) != {"fstype", "options"}):
                raise ValueError("recovery mount facts")
            row = rows[0]
            if (not isinstance(row["fstype"], str) or not isinstance(row["options"], str)
                    or row["fstype"] in {"tmpfs", "ramfs"}
                    or not {"rw", "nosuid", "nodev", "noexec"}.issubset(set(row["options"].split(",")))):
                raise ValueError("recovery mount options")
        except (OSError, ValueError, RuntimeError, TypeError, subprocess.SubprocessError) as error:
            raise KnowledgeInstallationError("task_recovery_mount_invalid") from error


__all__ = ["persistent_task_mount_paths_v1", "render_runtime_tmpfiles_v1", "require_persistent_task_mounts_v1"]
