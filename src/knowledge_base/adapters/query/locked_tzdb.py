"""从已核候选绑定派生唯一受管时区 wheel 路径。"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import PurePosixPath

from agent_contracts.deployment.runtime_layout import KNOWLEDGE_TZDB_ROOT_PATH


def locked_tzdb_wheel_path_v1(binding: Mapping[str, object]) -> str:
    """限制候选路径在固定时区目录下，版本和文件名只取自当前候选。"""

    filename = binding.get("wheel_filename")
    runtime_path = binding.get("runtime_wheel_path")
    if (
        type(filename) is not str
        or not filename.endswith(".whl")
        or filename in {".", ".."}
        or "\\" in filename
        or PurePosixPath(filename).name != filename
        or type(runtime_path) is not str
    ):
        raise ValueError("knowledge_tzdb_wheel_path_invalid")
    expected = KNOWLEDGE_TZDB_ROOT_PATH / filename
    if runtime_path != str(expected):
        raise ValueError("knowledge_tzdb_wheel_path_invalid")
    return str(expected)
