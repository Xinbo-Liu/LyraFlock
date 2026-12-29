"""为 OCI 控制端和独立任务提供同一个宿主可见的私有 tmpfs。"""

import os
from pathlib import Path

from agent_contracts.deployment.knowledge_instance import shared_knowledge_host_path
from agent_contracts.deployment.runtime_layout import (
    KNOWLEDGE_SECRET_TMPFS_ROOT_PATH,
    SYSTEMD_UNIT_ROOT_PATH,
    WORKBENCH_MANAGED_FILE_HEADER,
)
from deploy.knowledge_base.install_support import run_install_command, write_install_file
from deploy.knowledge_base.instance_directory import knowledge_run
from host_filesystem.trusted_posix_path import read_trusted_root_regular_v1
from knowledge_base.adapters.execution.root_tmpfs import require_root_tmpfs_directory_v1


def configure_task_storage(root: Path, owner: tuple[str, str], *, daemon_unit: str, remove: bool) -> None:
    """采用已有合格挂载，或安装随宿主启动的实例挂载。只撤销本入口创建的单元。"""
    with knowledge_run(root, instance=owner[0], run_ref=owner[1]) as (run, _):
        target = Path(shared_knowledge_host_path(run, KNOWLEDGE_SECRET_TMPFS_ROOT_PATH))
        if any(ch.isspace() or ch in '%"\\' for ch in str(target)):
            raise ValueError("task_mount_path_invalid")
        name = run_install_command("/usr/bin/systemd-escape", "--path", str(target)).strip() + ".mount"
        unit = Path(SYSTEMD_UNIT_ROOT_PATH) / name
        raw = (WORKBENCH_MANAGED_FILE_HEADER + f"[Unit]\nDescription=Knowledge task storage {owner[0]}\n"
               f"Before={daemon_unit}\n[Mount]\nWhat=tmpfs\nWhere={target}\nType=tmpfs\n"
               "Options=rw,nodev,noexec,nosuid,mode=0700,size=64m\n[Install]\nWantedBy=local-fs.target\n").encode()
        previous = (read_trusted_root_regular_v1(unit, mode=0o644, maximum_bytes=16384)
                    if os.path.lexists(unit) else None)
        owned = previous == raw
        if remove:
            if owned:
                # 有签发中的写凭据或尚未核对的控制工作区时，保留恢复材料。
                if any(p.name not in {"contexts", "requests"} or not p.is_dir() or any(p.iterdir())
                       for p in target.iterdir()):
                    raise ValueError("knowledge_task_storage_in_use")
                run_install_command("/usr/bin/systemctl", "stop", name)
                run_install_command("/usr/bin/systemctl", "disable", name)
                unit.unlink()
                run_install_command("/usr/bin/systemctl", "daemon-reload")
            return
        if not os.path.ismount(target):
            if (os.path.lexists(unit) and not owned) or any(target.iterdir()):
                raise ValueError("knowledge_task_storage_conflict")
            write_install_file(unit, raw, mode=0o644)
            run_install_command("/usr/bin/systemctl", "daemon-reload")
            run_install_command("/usr/bin/systemctl", "enable", name)
            run_install_command("/usr/bin/systemctl", "start", name)
        require_root_tmpfs_directory_v1(target)
