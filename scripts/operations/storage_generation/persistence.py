"""应用存储代次状态的校验摘要、进程间互斥与原子 CAS 持久化。

状态文件位于操作员显式给出的私有控制目录。写入先在同目录独占创建高熵临时文件、完成文件 ``fsync``，
再在短生命周期互斥文件保护下替换正式状态并 ``fsync`` 目录。遗留锁不会自动猜测为过期；操作员必须
先证明没有存活写者再处理，保证崩溃后失败关闭。
"""

from __future__ import annotations

import hashlib
import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from secrets import token_hex

from agent_contracts.deployment.storage.generation import (
    STORAGE_GENERATION_LOCK_FILE_NAME,
    STORAGE_GENERATION_STATE_FILE_NAME,
    STORAGE_GENERATION_STATE_FORMAT_VERSION,
    STORAGE_GENERATION_STATE_MAX_BYTES,
    StorageGenerationStateValidationError,
    canonical_storage_generation_json_bytes,
    canonical_storage_generation_state_payload,
    parse_storage_generation_state_bytes,
)
from host_filesystem.durability import fsync_directory as _fsync_directory
from host_filesystem.file_identity import same_file_snapshot_v1
from host_filesystem.path_safety import has_redirect_path_component, normalize_absolute_path
from scripts.common.descriptor_io import write_all_bytes
from scripts.common.stable_file_input import StableFileInputError, open_stable_regular_file_descriptor
from scripts.operations.storage_generation.models import StorageGenerationState


class StorageStateError(RuntimeError):
    """表示状态目录、状态内容或原子持久化不满足安全合同。"""


class StorageStateConflict(StorageStateError):
    """表示 CAS revision 或进程间互斥发生竞争。"""


class StorageStateRepository:
    """在一个私有控制目录内提供严格读取与 revision CAS。

    属性:
        control_root（Path）表示状态、锁与临时文件唯一允许存在的绝对私有目录。
    """

    def __init__(self, control_root: Path) -> None:
        """规范化并只读验证已经由运行卷布局初始化的受控状态目录。

        参数:
            control_root（Path）表示操作员显式提供的绝对目录。
        异常:
            StorageStateError: 路径非绝对、目录缺失、包含链接/联接或权限不符合合同时抛出。

        副作用:
            构造阶段只读取目录元数据，不创建目录，也不执行 ``chmod``/``chown``。目录初始化唯一入口为
            ``scripts.operations.runtime.volume_layout``。
        """

        try:
            normalized = normalize_absolute_path(control_root, field_name="storage_generation_control_root")
            self._control_root = _validate_existing_control_root(normalized)
        except (OSError, ValueError) as exc:
            raise StorageStateError("应用存储代次控制目录不安全") from exc

    @property
    def control_root(self) -> Path:
        """返回经过只读验证与规范化的控制目录。

        返回:
            Path: 本仓库实例唯一控制目录绝对路径。
        """

        return self._control_root

    @property
    def state_path(self) -> Path:
        """返回固定状态文件路径。

        返回:
            Path: 由当前状态格式版本派生的固定 JSON 文件路径。
        """

        return self._control_root / STORAGE_GENERATION_STATE_FILE_NAME

    def read(self) -> StorageGenerationState:
        """读取并验证状态；当前文件缺失且没有其他状态材料时返回 revision 0 初始状态。

        返回:
            StorageGenerationState: 摘要、格式与状态不变量均通过的不可变模型。

        异常:
            StorageStateError: 文件是链接/硬链接、过大、权限不安全、JSON 非规范、摘要不匹配或模型非法
                时抛出。
        """

        path = self.state_path
        try:
            if not path.exists() and not path.is_symlink():
                if any(item.name != STORAGE_GENERATION_LOCK_FILE_NAME for item in self._control_root.iterdir()):
                    raise StorageStateError("当前 PostgreSQL 状态文件缺失，但控制目录含有其他状态材料")
                return StorageGenerationState.initial()
        except OSError as exc:
            raise StorageStateError("应用存储代次状态目录不可读取") from exc
        raw = _read_private_regular_file(path)
        try:
            projection = parse_storage_generation_state_bytes(raw)
            return StorageGenerationState.model_validate(projection, from_attributes=True)
        except StorageGenerationStateValidationError as exc:
            if exc.category == "digest":
                raise StorageStateError("应用存储代次状态摘要不一致") from exc
            raise StorageStateError("应用存储代次状态格式非法") from exc
        except ValueError as exc:
            raise StorageStateError("应用存储代次状态格式非法") from exc

    def compare_and_swap(
        self,
        *,
        expected_revision: int,
        next_state: StorageGenerationState,
    ) -> StorageGenerationState:
        """在独占锁内发布下一修订，回读与摘要均核对同一份嵌套状态快照。

        已有写者、当前 revision 漂移或下一 revision 未恰好递增一时抛出 StorageStateConflict。
        状态经同目录原子替换和目录同步后回读，文件写入或写后核验失败时抛出 StorageStateError。
        """

        if type(expected_revision) is not int or expected_revision < 0 or next_state.revision != expected_revision + 1:
            raise StorageStateConflict("应用存储代次下一 revision 必须恰好递增一")
        with self._exclusive_lock():
            current = self.read()
            if current.revision != expected_revision:
                raise StorageStateConflict("应用存储代次状态 revision 已漂移")
            payload = next_state.model_dump(mode="json")
            self._write_state(payload)
            verified = self.read()
            if verified.model_dump(mode="json") != payload:
                raise StorageStateError("应用存储代次状态写后回读不一致")
            return verified

    @contextmanager
    def _exclusive_lock(self) -> Iterator[None]:
        """独占创建短生命周期状态写锁。

        产出:
            锁存在期间向调用方让出执行权。

        异常:
            StorageStateConflict: 锁文件已存在或无法安全创建时抛出。

        副作用:
            正常及异常退出均删除本次创建的锁并持久化目录；进程被强杀留下的锁不会自动清理。
        """

        lock_path = self._control_root / STORAGE_GENERATION_LOCK_FILE_NAME
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        descriptor = -1
        created = False
        try:
            descriptor = os.open(lock_path, flags, 0o600)
            created = True
            os.fsync(descriptor)
            os.close(descriptor)
            descriptor = -1
            metadata = lock_path.stat(follow_symlinks=False)
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
                raise StorageStateConflict("应用存储代次状态锁身份非法")
        except FileExistsError as exc:
            raise StorageStateConflict("应用存储代次状态已有写者或遗留锁") from exc
        except OSError as exc:
            raise StorageStateConflict("应用存储代次状态锁无法安全创建") from exc
        else:
            yield
        finally:
            if descriptor >= 0:
                os.close(descriptor)
            if created:
                try:
                    lock_path.unlink()
                    _fsync_directory(self._control_root)
                except OSError as exc:
                    raise StorageStateError("应用存储代次状态锁无法安全清理") from exc

    def _write_state(self, payload: dict[str, object]) -> None:
        """对同一状态快照计算摘要并原子写入，随后同步控制目录。"""
        encoded = canonical_storage_generation_json_bytes({
            "envelope_version": STORAGE_GENERATION_STATE_FORMAT_VERSION,
            "payload_sha256": hashlib.sha256(canonical_storage_generation_state_payload(payload)).hexdigest(),
            "payload": payload,
        })
        temporary = self._control_root / f".{STORAGE_GENERATION_STATE_FILE_NAME}.{token_hex(8)}.partial"
        descriptor = -1
        owns_temporary = False
        try:
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
            descriptor = os.open(temporary, flags, 0o600)
            owns_temporary = True
            write_all_bytes(descriptor, encoded, no_progress_error="应用存储代次状态写入未取得进展")
            os.fsync(descriptor)
            os.close(descriptor)
            descriptor = -1
            os.chmod(temporary, 0o600)
            os.replace(temporary, self.state_path)
            owns_temporary = False
            _fsync_directory(self._control_root)
        except OSError as exc:
            raise StorageStateError("应用存储代次状态原子写入失败") from exc
        finally:
            if descriptor >= 0:
                os.close(descriptor)
            if owns_temporary:
                with suppress(OSError):
                    temporary.unlink()


def _read_private_regular_file(path: Path) -> bytes:
    """通过稳定句柄读取有界单硬链接私有状态文件，前后核对内容与权限身份。

    参数:
        path（Path）表示固定控制目录内状态文件。

    返回:
        bytes: 循环读取至打开时文件大小、且读后身份保持不变的状态字节。

    异常:
        StorageStateError: 链接、类型、链接数、POSIX 权限、大小、打开身份、读取漂移或读取失败时抛出。
    """

    descriptor = -1
    try:
        descriptor = open_stable_regular_file_descriptor(path)
        opened = os.fstat(descriptor)
        named = path.stat(follow_symlinks=False)
        if (
            not stat.S_ISREG(opened.st_mode)
            or opened.st_nlink != 1
            or not same_file_snapshot_v1(opened, named)
            or opened.st_size > STORAGE_GENERATION_STATE_MAX_BYTES
        ):
            raise StorageStateError("应用存储代次状态文件身份非法")
        if os.name != "nt" and stat.S_IMODE(opened.st_mode) & 0o077:
            raise StorageStateError("应用存储代次状态文件不得向组或其他用户开放权限")
        content = _read_bounded_descriptor(descriptor, opened_size=opened.st_size)
        if os.name == "posix":
            # 同一时钟刻度内的等长覆盖可能不改变时间快照。用同一描述符复读有上限的控制文件。
            os.lseek(descriptor, 0, os.SEEK_SET)
            if _read_bounded_descriptor(descriptor, opened_size=opened.st_size) != content:
                raise StorageStateError("应用存储代次状态文件身份非法")
        opened_after = os.fstat(descriptor)
        named_after = path.stat(follow_symlinks=False)
        if (
            not same_file_snapshot_v1(opened, opened_after)
            or not same_file_snapshot_v1(opened_after, named_after)
        ):
            raise StorageStateError("应用存储代次状态文件身份非法")
        if len(content) != opened.st_size:
            raise OSError("应用存储代次状态文件读取长度与打开快照不一致")
        return content
    except StorageStateError:
        raise
    except (OSError, StableFileInputError) as exc:
        raise StorageStateError("应用存储代次状态文件不可安全读取") from exc
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def _read_bounded_descriptor(descriptor: int, *, opened_size: int) -> bytes:
    """循环读取已打开普通文件在初始大小快照内的字节。

    参数:
        descriptor（int）表示已完成文件身份准入检查的只读描述符。
        opened_size（int）表示已通过大小上限检查的打开时 ``st_size``。

    返回:
        bytes: 读到初始 ``st_size`` 或描述符 EOF 时累积的字节。

    异常:
        OSError: 底层读取失败时交由状态文件入口转译。

    约束:
        ``os.read`` 只承诺返回本次实际取得的字节；合法短读必须继续，不得把一次
        返回误当作完整文件。读取后的身份和长度一致性由调用方使用同一描述符复核。
    """

    remaining = opened_size
    chunks: list[bytes] = []
    while remaining > 0:
        chunk = os.read(descriptor, remaining)
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _validate_existing_control_root(path: Path) -> Path:
    """只读验证 status 使用的既有 root-only 控制目录。

    参数:
        path（Path）表示已经规范化的控制目录绝对路径。

    返回:
        Path: 无重定向、普通目录且生产平台身份和权限精确成立的原路径。

    异常:
        StorageStateError: 目录缺失、包含链接、类型、owner 或 mode 不符合合同时抛出。

    副作用:
        仅执行 ``lstat/stat`` 类读取；不会创建目录、修改权限或修复 owner。
    """

    try:
        if not path.exists() or path.is_symlink() or has_redirect_path_component(path):
            raise StorageStateError("应用存储代次控制目录不安全")
        metadata = path.stat(follow_symlinks=False)
        if not stat.S_ISDIR(metadata.st_mode):
            raise StorageStateError("应用存储代次控制目录不安全")
        if os.name != "nt":
            get_effective_uid = vars(os).get("geteuid")
            if (
                not callable(get_effective_uid)
                or metadata.st_uid != int(get_effective_uid())
                or stat.S_IMODE(metadata.st_mode) != 0o700
            ):
                raise StorageStateError("应用存储代次控制目录身份不安全")
        return path
    except StorageStateError:
        raise
    except OSError as exc:
        raise StorageStateError("应用存储代次控制目录不安全") from exc
