"""使用调用方提供的配置和预置槽位文件，通过内核锁限制跨进程资源容量。"""

from __future__ import annotations

import asyncio
import json
import os
import stat
from collections.abc import Callable, Mapping
from hashlib import sha256
from pathlib import Path
from threading import Lock
from typing import Protocol, TypedDict
from weakref import WeakValueDictionary

from agent_contracts.runtime.model_configuration import MAX_MODEL_RESOURCE_SLOTS


class ResourceCapacityUnavailable(RuntimeError):
    """资源绑定缺失、改变或调用方已关闭；不能降级为进程内许可。"""


class ResourceCapacityTimeout(TimeoutError):
    """只表示等待容量耗尽，不表示已派发的外部工作超时。"""


def resource_lock_path(directory: Path, resource_ref: str) -> Path:
    """文件名只由中立资源引用派生；内容保存引用，不能用另一个资源替换同一绑定。"""
    if not directory.is_absolute() or not isinstance(resource_ref, str) or not resource_ref or len(resource_ref) > 512:
        raise ValueError("resource_capacity_identity_invalid")
    if not resource_ref.isascii() or any(ord(character) < 33 or ord(character) > 126 for character in resource_ref):
        raise ValueError("resource_capacity_reference_invalid")
    return directory / (sha256(resource_ref.encode("ascii")).hexdigest() + ".lock")


def resource_capacity_files(path: Path, resource_ref: str, max_concurrency: int) -> tuple[tuple[Path, bytes], ...]:
    """为每一档容量生成同样格式的清单和可独占槽位。"""
    if type(max_concurrency) is not int or not 1 <= max_concurrency <= MAX_MODEL_RESOURCE_SLOTS:
        raise ValueError("模型资源并发容量必须为 1 到 64 的整数")
    resource_lock_path(path.parent, resource_ref)
    slots = tuple(path.with_name(f"{path.name}.slot-{index:02d}") for index in range(max_concurrency))
    manifest = json.dumps({"schema": "model-resource-capacity/1", "resource_ref": resource_ref,
                           "capacity": max_concurrency, "slots": [slot.name for slot in slots]},
                          sort_keys=True, separators=(",", ":")).encode("ascii") + b"\n"
    return ((path, manifest), *((slot, f"{resource_ref}\n{max_concurrency}\n{index}\n".encode("ascii"))
                               for index, slot in enumerate(slots)))


def capacity_selector_path(path: Path) -> Path:
    return path.with_suffix(".capacity.json")


def capacity_member_path(path: Path, slots: int) -> Path:
    """一个容量值对应唯一的不可变槽位清单。"""
    return path.with_name(f"{path.name}.capacity-{slots}")


class CapacitySelector(TypedDict):
    slots: int


def read_capacity_selector(path: Path) -> CapacitySelector:
    """调用端和部署回读按同一合同解释已经选中的物理槽位组。"""
    from host_filesystem.model_projection import read_model_projection
    raw = read_model_projection(capacity_selector_path(path), maximum=256)
    selector = json.loads(raw)
    if (not isinstance(selector, dict) or set(selector) != {"slots"}
            or type(selector["slots"]) is not int
            or not 1 <= selector["slots"] <= MAX_MODEL_RESOURCE_SLOTS
            or raw != json.dumps(selector, separators=(",", ":")).encode("ascii") + b"\n"):
        raise ResourceCapacityUnavailable("resource_capacity_projection_invalid")
    return {"slots": selector["slots"]}


class ResourceLease(Protocol):
    """调用的资源许可由真实工作 owner 关闭，可延续到调用者已返回之后。"""

    def close(self) -> None:
        """归还一次许可，重复关闭不再操作底层资源。"""


class ResourceCapacityPort(Protocol):
    """组合根注入资源身份绑定；执行层只提交原截止与关闭状态。"""

    async def acquire(self, resource_ref: str, *, remaining: Callable[[], float],
                      closing: Callable[[], bool]) -> ResourceLease:
        """等待同一实际资源的一个槽位，未取得许可不能派发工作。"""


class _ProcessLease:
    """归还进程内的一份容量，晚到的真实调用结束前不能复用。"""

    def __init__(self, release: Callable[[], None]) -> None:
        self._release: Callable[[], None] | None = release

    def close(self) -> None:
        """重复清理不会影响下一个持有者。"""
        if self._release is not None:
            release, self._release = self._release, None
            release()


class ProcessResourceCapacity:
    """无跨进程锁目录时，同一进程内的聊天、图片识别和热更新共用单槽。"""

    def __init__(self, resource_ref: str) -> None:
        self._resource_ref = resource_ref
        self._slot = Lock()

    async def acquire(self, resource_ref: str, *, remaining: Callable[[], float],
                      closing: Callable[[], bool]) -> ResourceLease:
        """在原截止内非阻塞等候，跨事件循环的调用也不能同时占用同一槽位。"""
        if resource_ref != self._resource_ref:
            raise ResourceCapacityUnavailable("resource_capacity_binding_missing")
        while not closing():
            seconds = remaining()
            if seconds <= 0:
                raise ResourceCapacityTimeout("resource_capacity_timeout")
            if self._slot.acquire(blocking=False):
                return _ProcessLease(self._slot.release)
            await asyncio.sleep(min(seconds, 0.01))
        raise ResourceCapacityUnavailable("resource_capacity_closed")


_PROCESS_CAPACITIES: WeakValueDictionary[str, ProcessResourceCapacity] = WeakValueDictionary()
_PROCESS_REGISTRY_LOCK = Lock()


def shared_process_capacity(resource_ref: str) -> ProcessResourceCapacity:
    """仅共享容量，关闭某个适配器的生命周期不会关闭其他入口。"""
    with _PROCESS_REGISTRY_LOCK:
        capacity = _PROCESS_CAPACITIES.get(resource_ref)
        if capacity is None:
            capacity = ProcessResourceCapacity(resource_ref)
            _PROCESS_CAPACITIES[resource_ref] = capacity
        return capacity


class _FileLease:
    """只持有本次打开的文件描述符；关闭释放其内核 flock。"""

    def __init__(self, fd: int) -> None:
        self._fd: int | None = fd

    def close(self) -> None:
        fd, self._fd = self._fd, None
        if fd is not None:
            os.close(fd)


class _GatedLease:
    def __init__(self, slot: ResourceLease, gate: int) -> None:
        self.slot = slot
        self.gate: int | None = gate

    def close(self) -> None:
        gate, self.gate = self.gate, None
        if gate is not None:
            try:
                self.slot.close()
            finally:
                os.close(gate)


class _FileBindings:
    """在同一进程内固定门锁、清单及槽位的设备号与文件身份。"""

    def __init__(self, owner_uid: int) -> None:
        self._owner_uid = owner_uid
        self._identities: dict[Path, tuple[int, int]] = {}

    def require(self, fd: int, path: Path, body: bytes) -> None:
        """实际打开的只读普通文件、路径与身份必须一致，链接或替换不能获得另一把锁。"""
        info = os.fstat(fd)
        current = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != self._owner_uid
                or stat.S_IMODE(info.st_mode) != 0o444 or info.st_nlink != 1
                or (info.st_dev, info.st_ino) != (current.st_dev, current.st_ino)
                or not stat.S_ISREG(current.st_mode) or path.resolve() != path
                or os.pread(fd, len(body) + 1, 0) != body):
            raise ResourceCapacityUnavailable("resource_capacity_binding_changed")
        identity = (info.st_dev, info.st_ino)
        if self._identities.setdefault(path, identity) != identity:
            raise ResourceCapacityUnavailable("resource_capacity_binding_changed")


class PosixFileResourceCapacity:
    """多个进程读取相同固定清单并竞争槽位 inode；调用方不能更改容量或创建锁。"""

    def __init__(self, bindings: Mapping[str, Path], *, owner_uid: int = 0, max_concurrency: int = 1) -> None:
        if os.name != "posix":
            raise ResourceCapacityUnavailable("resource_capacity_platform_unavailable")
        self._bindings = dict(bindings)
        self._files = _FileBindings(owner_uid)
        self._max_concurrency = max_concurrency
        for resource_ref, path in self._bindings.items():
            if not resource_ref or len(resource_ref) > 512 or not resource_ref.isascii() or "\n" in resource_ref:
                raise ValueError("resource_capacity_reference_invalid")
            if not path.is_absolute():
                raise ValueError("resource_capacity_path_not_absolute")
            resource_capacity_files(path, resource_ref, max_concurrency)

    async def acquire(self, resource_ref: str, *, remaining: Callable[[], float],
                      closing: Callable[[], bool]) -> ResourceLease:
        """非阻塞 flock 等待消费调用者预算；取消、超时和身份失败均关闭本次 fd。"""
        import fcntl

        path = self._bindings.get(resource_ref)
        if path is None:
            raise ResourceCapacityUnavailable("resource_capacity_binding_missing")
        descriptors: list[tuple[int, Path, bytes]] = []
        transferred: int | None = None
        try:
            members = resource_capacity_files(path, resource_ref, self._max_concurrency)
            for member, body in members:
                fd = os.open(member, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK)
                descriptors.append((fd, member, body))
                self._files.require(fd, member, body)
            slots = descriptors[1:]
            while True:
                if closing():
                    raise ResourceCapacityUnavailable("resource_capacity_closed")
                seconds = remaining()
                if seconds <= 0:
                    raise ResourceCapacityTimeout("resource_capacity_deadline_exhausted")
                # 每次扫描和取得槽位后均复核整组绑定；清单或任何槽位漂移都拒绝派发。
                for fd, member, body in descriptors:
                    self._files.require(fd, member, body)
                for fd, _member, _body in slots:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        continue
                    for check_fd, member, body in descriptors:
                        self._files.require(check_fd, member, body)
                    if closing():
                        raise ResourceCapacityUnavailable("resource_capacity_closed")
                    if remaining() <= 0:
                        raise ResourceCapacityTimeout("resource_capacity_deadline_exhausted")
                    transferred = fd
                    return _FileLease(fd)
                await asyncio.sleep(min(seconds, 0.05))
        except ResourceCapacityTimeout:
            raise
        except OSError:
            raise ResourceCapacityUnavailable("resource_capacity_binding_unavailable") from None
        finally:
            for fd, _member, _body in descriptors:
                if fd != transferred:
                    os.close(fd)


class SwitchableFileCapacity:
    """每个调用持共享门锁直至实际结束。容量变更取得排他门锁后再选择已验证的槽位组。"""

    def __init__(self, resource_ref: str, path: Path) -> None:
        if os.name != "posix":
            raise ResourceCapacityUnavailable("resource_capacity_platform_unavailable")
        if resource_lock_path(path.parent, resource_ref) != path:
            raise ValueError("resource_capacity_path_mismatch")
        self.ref, self.path = resource_ref, path
        self._gate_identity = _FileBindings(0)
        self.layouts: dict[int, PosixFileResourceCapacity] = {}

    async def acquire(self, resource_ref: str, *, remaining: Callable[[], float],
                      closing: Callable[[], bool]) -> ResourceLease:
        import fcntl

        if resource_ref != self.ref:
            raise ResourceCapacityUnavailable("resource_capacity_binding_missing")
        gate_body = (resource_ref + "\n").encode("ascii")
        fd = -1
        try:
            fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
            self._gate_identity.require(fd, self.path, gate_body)
            while True:
                if closing():
                    raise ResourceCapacityUnavailable("resource_capacity_closed")
                budget = remaining()
                if budget <= 0:
                    raise ResourceCapacityTimeout("resource_capacity_deadline_exhausted")
                try:
                    fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    await asyncio.sleep(min(budget, .05))
            self._gate_identity.require(fd, self.path, gate_body)
            selector = read_capacity_selector(self.path)
            slots = selector["slots"]
            if slots not in self.layouts:
                self.layouts[slots] = PosixFileResourceCapacity(
                    {resource_ref: capacity_member_path(self.path, slots)}, max_concurrency=slots
                )
            lease = await self.layouts[slots].acquire(resource_ref, remaining=remaining, closing=closing)
            try:
                self._gate_identity.require(fd, self.path, gate_body)
                if read_capacity_selector(self.path) != selector:
                    raise ResourceCapacityUnavailable("resource_capacity_projection_changed")
                result = _GatedLease(lease, fd)
            except BaseException:
                lease.close()
                raise
            fd = -1
            return result
        except (OSError, ValueError) as error:
            if isinstance(error, ResourceCapacityTimeout):
                raise
            raise ResourceCapacityUnavailable("resource_capacity_projection_unavailable") from None
        finally:
            if fd >= 0:
                os.close(fd)
