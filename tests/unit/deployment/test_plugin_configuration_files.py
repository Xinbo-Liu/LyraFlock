"""插件配置的宿主元数据预检只接受可独立原子轮换的普通私密文件。"""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from agent_contracts.deployment.runtime_layout import RUNTIME_GID, RUNTIME_UID
from deploy.plugin_configuration_files import require_plugin_configuration_files


def _configuration(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """使用真实文件形状与权限，仅投影固定部署属主；父链权限由 Linux 运维验收验证。"""
    monkeypatch.setattr("deploy.plugin_configuration_files.validate_root_exclusive_directory_chain", lambda *_: None)
    read_metadata = Path.lstat

    def lstat(candidate: Path) -> os.stat_result:
        """保留样本的实时元数据，只隔离本用例不验证的宿主 UID/GID 分配。"""
        metadata = read_metadata(candidate)
        if candidate.is_relative_to(tmp_path):
            owner = (0, 0) if stat.S_ISDIR(metadata.st_mode) else (RUNTIME_UID, RUNTIME_GID)
            return os.stat_result((*metadata[:4], *owner, *metadata[6:]))
        return metadata

    monkeypatch.setattr(Path, "lstat", lstat)
    path = tmp_path / "plugins.json"
    path.write_text('{"schema_version":1,"plugins":[]}', encoding="utf-8")
    if os.name == "posix":
        path.chmod(0o400)
        tmp_path.chmod(0o755)
    return path


def test_plugin_configuration_accepts_separate_readable_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """配置文件无需可写权限即可供 backend 加载和 root 原子替换。"""
    path = _configuration(tmp_path, monkeypatch)
    path.chmod(0o600)
    path.write_bytes(b" " * (512 * 1024))
    assert require_plugin_configuration_files(path) == 1


@pytest.mark.parametrize("case", [
    "empty", "hardlink", "secret_directory", "wrong_name", "deployment_size", "secret_size",
])
def test_plugin_configuration_rejects_uncontrolled_file_shapes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    """预检拒绝空文件、硬链接、秘密子目录和非规范文件名。"""
    path = _configuration(tmp_path, monkeypatch)
    if case == "empty":
        path.chmod(0o600)
        path.write_bytes(b"")
    elif case == "hardlink":
        path.with_name("alias.json").hardlink_to(path)
    elif case == "secret_directory":
        (tmp_path / "secrets" / "unexpected").mkdir(parents=True)
    elif case == "deployment_size":
        path.chmod(0o600)
        path.write_bytes(b" " * (512 * 1024 + 1))
    elif case == "secret_size":
        (tmp_path / "secrets").mkdir(mode=0o755)
        secret = tmp_path / "secrets" / "access"
        secret.write_bytes(b"x" * 8193)
        secret.chmod(0o600)
    else:
        changed = tmp_path / "configuration.json"
        path.rename(changed)
        path = changed
    with pytest.raises(ValueError, match="plugin_configuration"):
        require_plugin_configuration_files(path)
