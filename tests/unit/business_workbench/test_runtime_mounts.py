"""任务恢复账本的运行路径必须绑定到可跨停服保留的受管目录。"""

from __future__ import annotations

import json
import os
import stat
import subprocess
from pathlib import Path

import pytest

from deploy.knowledge_base import KnowledgeInstallationError, runtime_mounts


@pytest.mark.parametrize("fault", (None, "unmounted", "wrong_inode", "read_only", "tmpfs", "invalid_report"))
def test_recovery_bindings_require_exact_persistent_read_write_mounts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str | None,
) -> None:
    """缺挂载、错绑、只读或内存盘均不能被解释为空账本。"""
    bindings = runtime_mounts.persistent_task_mount_paths_v1(tmp_path)
    assert {target.name for target, _source in bindings} == {"task-broker-state", "task-input", "task-result"}
    for target, source in bindings:
        target.mkdir(parents=True)
        source.mkdir(parents=True)
        assert target.is_relative_to(tmp_path / "runtime/lyraflock-kb")
        assert source.is_relative_to(tmp_path / "state/lyraflock-kb")

    original_lstat = Path.lstat
    identities = {
        path: (index + (100 if fault == "wrong_inode" and path == target else 0))
        for index, (target, source) in enumerate(bindings, start=1)
        for path in (source, target)
    }

    def owned_directory(path: Path) -> os.stat_result:
        original = original_lstat(path)
        return os.stat_result((
            stat.S_IFDIR | 0o700, identities.get(path, original.st_ino), original.st_dev,
            original.st_nlink, 0, 0, original.st_size, original.st_atime, original.st_mtime,
            original.st_ctime,
        ))

    monkeypatch.setattr(Path, "lstat", owned_directory)
    inspected: list[Path] = []

    def mounts(arguments: tuple[str, ...], **_options: object) -> subprocess.CompletedProcess[str]:
        target = Path(arguments[-1]) if "--quiet" in arguments else Path(arguments[3])
        if "--quiet" in arguments:
            inspected.append(target)
            return subprocess.CompletedProcess(arguments, 32 if fault == "unmounted" else 0)
        if fault == "invalid_report":
            return subprocess.CompletedProcess(arguments, 0, stdout='{"filesystems":[null]}')
        return subprocess.CompletedProcess(arguments, 0, stdout=json.dumps({
            "filesystems": [{
                "fstype": "tmpfs" if fault == "tmpfs" else "ext4",
                "options": "ro,nosuid,nodev,noexec" if fault == "read_only" else "rw,nosuid,nodev,noexec",
            }],
        }))

    monkeypatch.setattr(subprocess, "run", mounts)
    if fault is None:
        runtime_mounts.require_persistent_task_mounts_v1(tmp_path)
        assert inspected == [target for target, _source in bindings]
    else:
        with pytest.raises(KnowledgeInstallationError, match="task_recovery_mount_invalid"):
            runtime_mounts.require_persistent_task_mounts_v1(tmp_path)


@pytest.mark.skipif(os.name != "posix", reason="挂载单元路径采用 POSIX 语法")
def test_child_mount_unit_orders_parent_and_creates_mountpoint_inside_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """父 tmpfs 会隐藏底层占位；子 bind unit 必须依赖父挂载并让 systemd 创建新目标。"""
    from deploy.knowledge_base import install_tasks

    runtime = tmp_path / "runtime/lyraflock-kb"
    source = tmp_path / "state/lyraflock-kb/task-broker-state"
    source.mkdir(parents=True)
    units: list[str] = []

    def directory(path: Path, **_options: object) -> Path:
        path.mkdir(parents=True, exist_ok=True)
        return path

    monkeypatch.setattr(install_tasks, "ensure_directory", directory)
    monkeypatch.setattr(install_tasks, "require_trusted_input", lambda _path: None)
    monkeypatch.setattr(install_tasks, "run_install_command", lambda *_args: "runtime.mount")
    monkeypatch.setattr(install_tasks, "write_install_file", lambda _path, raw, **_options: units.append(raw.decode()))
    monkeypatch.setattr(subprocess, "run", lambda arguments, **_options:
                        subprocess.CompletedProcess(arguments, 32))
    original_lstat = Path.lstat

    def root_source(path: Path) -> os.stat_result:
        value = original_lstat(path)
        if path != source:
            return value
        return os.stat_result((stat.S_IFDIR | 0o700, value.st_ino, value.st_dev,
                               value.st_nlink, 0, 0, value.st_size, value.st_atime,
                               value.st_mtime, value.st_ctime))

    monkeypatch.setattr(Path, "lstat", root_source)
    target = runtime / "task-broker-state"
    install_tasks._mount_unit(target, source=source, persistent_write=True, parent_unit="runtime.mount")
    assert target.is_dir()  # 仅是底层占位；真正目录由父挂载后的 DirectoryMode 创建。
    assert "Requires=runtime.mount\nAfter=runtime.mount\n" in units[0]
    assert f"Where={target}\n" in units[0]
    assert "Options=bind,rw,nosuid,nodev,noexec\nDirectoryMode=0700\nReadWriteOnly=yes\n" in units[0]
