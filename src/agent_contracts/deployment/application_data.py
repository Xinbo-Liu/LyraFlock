"""应用实例的受管文件目录与备份密钥路径。"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

APPLICATION_STORAGE_GENERATION = "storage_generation_application"
APPLICATION_STATE_FILE_NAMES = ("backup.key",)


@dataclass(frozen=True, slots=True)
class ApplicationDataLayout:
    """从受管实例根派生两个入口共用的文件路径。"""

    root: Path
    durable_state_root: Path
    backup_key_file: Path

    @classmethod
    def from_root(cls, data_root: Path) -> ApplicationDataLayout:
        """只接受已选定的规范绝对根，不读取或创建现场目录。"""
        if (
            not isinstance(data_root, Path)
            or not data_root.is_absolute()
            or data_root != Path(os.path.normpath(data_root))
        ):
            raise ValueError("应用数据根必须是规范绝对路径")
        state = data_root / "state"
        return cls(
            root=data_root,
            durable_state_root=state,
            backup_key_file=state / "backup.key",
        )

    @property
    def upload_root(self) -> Path:
        """上传接收正文与导入清单位于同一受管目录。"""
        return self.root / "uploads"

    @property
    def state_file_names(self) -> tuple[str, ...]:
        """供安装绑定与维护检查共用的固定状态文件闭集。"""
        return APPLICATION_STATE_FILE_NAMES

    def script_projection(self) -> dict[str, str]:
        """向安装命令提供定位路径，不读取或输出密钥正文。"""
        return {
            "state_root": str(self.root),
            "durable_state_root": str(self.durable_state_root),
            "backup_key_file": str(self.backup_key_file),
        }


__all__ = (
    "APPLICATION_STATE_FILE_NAMES",
    "APPLICATION_STORAGE_GENERATION",
    "ApplicationDataLayout",
)
