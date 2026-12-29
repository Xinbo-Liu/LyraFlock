"""管理实例发布锁、冻结的操作输入，以及切换和恢复时使用的文件快照。"""

import os
import tempfile
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path

from agent_contracts.deployment.instance_spec import ConfigurationInputError, ConfigurationObject, image_digest
from deploy.control_plane.configuration_plan import SOURCE_FILES, publish_files, read_json, read_sources
from host_filesystem.durability import fsync_directory
from host_filesystem.file_identity import exchange_entries_at_v1, read_exact_regular_file_v1
from host_filesystem.managed_file import replace_file


def registered_lock_path(root: Path) -> Path:
    """读取首装登记的实例部署锁，缺少登记时拒绝任何配置变更。"""
    try:
        owner = read_json(root / "receipts/runtime-owner.json")
    except FileNotFoundError as exc:
        raise ConfigurationInputError("实例部署锁登记缺失，请核查首装记录") from exc
    if (
        not isinstance(owner, dict)
        or set(owner) != {"deployment_lock"}
        or not isinstance(owner["deployment_lock"], str)
    ):
        raise ConfigurationInputError("实例部署锁登记无效")
    return Path(owner["deployment_lock"])


@contextmanager
def deployment_lock(path: Path) -> Iterator[None]:
    """在已登记的锁文件上取得非阻塞排他锁，与同一实例的其他变更互斥。"""
    import fcntl
    import stat
    if not path.is_absolute() or path.resolve() != path:
        raise ConfigurationInputError("实例部署锁路径无效")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022 or info.st_nlink != 1:
            raise ConfigurationInputError("实例部署锁身份无效")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def frozen_sources(root: Path, sha: str, files: tuple[str, ...] = SOURCE_FILES) -> ConfigurationObject:
    directory = root / "generations" / image_digest(sha, "generation")[7:]
    return {key: read_json(directory / ("source-" + key)) for key in files}


def edit_transition(root: Path, before: ConfigurationObject, after: ConfigurationObject) -> None:
    """只交换仍属于本次操作的编辑快照，保留操作开始后写入的独立草稿。"""
    if before == after:
        return
    current = root / "desired"
    def matches(path: Path) -> bool:
        try:
            return ({p.name for p in path.iterdir()} == set(SOURCE_FILES) and read_sources(path) == before)
        except (OSError, ValueError):
            return False
    if not matches(current):
        return
    with tempfile.TemporaryDirectory(dir=root, prefix=".source-") as tmp, ExitStack() as stack:
        stage = Path(tmp) / "desired"
        publish_files(stage, after)
        flags = os.O_DIRECTORY | os.O_NOFOLLOW
        target_fd = os.open(root, flags)
        stack.callback(os.close, target_fd)
        source_fd = os.open(tmp, flags)
        stack.callback(os.close, source_fd)
        exchange_entries_at_v1(source_fd, stage.name, target_fd, current.name)
        if not matches(stage):
            exchange_entries_at_v1(source_fd, stage.name, target_fd, current.name)
        fsync_directory(root)


def snapshot_files(files: dict[Path, int]) -> dict[str, str | None]:
    snapshot: dict[str, str | None] = {}
    for path, mode in files.items():
        try:
            snapshot[str(path)] = read_exact_regular_file_v1(path, owner_uid=0, owner_gid=0, mode=mode,
                                                             maximum_bytes=2 * 1024 * 1024).decode("utf-8")
        except FileNotFoundError:
            snapshot[str(path)] = None
    return snapshot


def restore_files(files: dict[Path, int], before: ConfigurationObject) -> None:
    """在同一部署锁内恢复本次模型配置操作的文件并确认目录持久性。"""
    if set(before) != {str(p) for p in files}:
        raise ConfigurationInputError("模型配置恢复文件集合已变化")
    current = snapshot_files(files)
    for path, mode in files.items():
        value = before[str(path)]
        if value is None:
            if current[str(path)] is not None:
                path.unlink()
            if path.parent.exists():
                fsync_directory(path.parent)
        else:
            replace_file(path, value.encode("utf-8"), mode)
