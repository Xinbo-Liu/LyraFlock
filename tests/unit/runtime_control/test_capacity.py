"""用独立 Linux 进程和实际 flock 验证共享容量、原截止和只读绑定身份。"""

import asyncio
import errno
import os
import subprocess
import sys
from pathlib import Path
from time import monotonic

import pytest

from runtime_control.capacity import (
    PosixFileResourceCapacity,
    ResourceCapacityTimeout,
    ResourceCapacityUnavailable,
    resource_capacity_files,
)
from runtime_control.resource_files import _require_existing_member

pytestmark = pytest.mark.skipif(os.name != "posix", reason="实际 POSIX flock 在 Linux 验收")


def _binding(tmp_path: Path) -> tuple[Path, PosixFileResourceCapacity]:
    return _slot_binding(tmp_path, 1)


def test_separate_process_holds_the_same_read_only_inode(tmp_path: Path) -> None:
    """评测或工作台的独立解释器占用同一 inode 时，另一个 owner 不能重发模型工作。"""
    path, capacity = _binding(tmp_path)
    code = (
        "import fcntl,os,sys\n"
        "fd=os.open(sys.argv[1],os.O_RDONLY|os.O_CLOEXEC|os.O_NOFOLLOW)\n"
        "fcntl.flock(fd,fcntl.LOCK_EX)\n"
        "print('held',flush=True)\n"
        "sys.stdin.readline()\n"
        "os.close(fd)\n"
    )
    slot = path.with_name(f"{path.name}.slot-00")
    child = subprocess.Popen([sys.executable, "-I", "-B", "-c", code, str(slot)],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        assert child.stdout is not None and child.stdout.readline().strip() == "held"

        async def blocked() -> None:
            deadline = monotonic() + 0.15
            with pytest.raises(ResourceCapacityTimeout):
                await capacity.acquire("model_resource_test", remaining=lambda: deadline - monotonic(),
                                       closing=lambda: False)

        asyncio.run(blocked())
        assert child.stdin is not None
        child.stdin.write("release\n")
        child.stdin.flush()
        assert child.wait(timeout=3) == 0

        async def available() -> None:
            lease = await capacity.acquire("model_resource_test", remaining=lambda: 2, closing=lambda: False)
            lease.close()
            lease.close()

        asyncio.run(available())
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=3)
        for pipe in (child.stdin, child.stdout, child.stderr):
            if pipe is not None:
                pipe.close()


@pytest.mark.parametrize("change", ["writable", "different_resource", "hard_link", "symlink", "wrong_owner", "fifo"])
def test_binding_changes_fail_closed_before_resource_use(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    """宽权限、另一模型身份、链接和非普通文件均不能取得实际模型许可。"""
    path, capacity = _binding(tmp_path)
    opened_descriptors: list[int] = []
    if change == "writable":
        path.chmod(0o644)
    elif change == "different_resource":
        path.chmod(0o644)
        path.write_bytes(b"model_resource_other\n")
        path.chmod(0o444)
    elif change == "hard_link":
        os.link(path, tmp_path / "another.lock")
    elif change == "symlink":
        target = tmp_path / "real.lock"
        path.rename(target)
        path.symlink_to(target)
    elif change == "fifo":
        path.unlink()
        os.mkfifo(path, 0o444)
        publisher_identity = path.lstat()
        original_open = os.open

        def nonblocking_open(target: Path, flags: int) -> int:
            # 调用真实 open 前先核非阻塞标志，避免 FIFO 回归使测试等待写端。
            assert flags & os.O_NONBLOCK
            descriptor = original_open(target, flags)
            opened_descriptors.append(descriptor)
            return descriptor

        monkeypatch.setattr(os, "open", nonblocking_open)
        with pytest.raises(ResourceCapacityUnavailable, match="resource_capacity_existing_binding_invalid"):
            _require_existing_member(path, b"model_resource_test\n")
        assert path.lstat().st_ino == publisher_identity.st_ino
    else:
        capacity = PosixFileResourceCapacity({"model_resource_test": path}, owner_uid=os.geteuid() + 1)

    async def invalid() -> None:
        with pytest.raises(ResourceCapacityUnavailable):
            await capacity.acquire("model_resource_test", remaining=lambda: 2, closing=lambda: False)

    original_identity = path.lstat()
    asyncio.run(invalid())
    if change == "fifo":
        assert len(opened_descriptors) == 2
        for descriptor in opened_descriptors:
            with pytest.raises(OSError) as captured:
                os.fstat(descriptor)
            assert captured.value.errno == errno.EBADF
        current_identity = path.lstat()
        assert (current_identity.st_dev, current_identity.st_ino) == (
            original_identity.st_dev, original_identity.st_ino,
        )


def test_cancelled_wait_releases_its_fd_without_releasing_the_other_owner(tmp_path: Path) -> None:
    """取消排队者不能释放已有调用；后续仍沿原文件和独立预算等待。"""
    _path, capacity = _binding(tmp_path)

    async def scenario() -> None:
        first = await capacity.acquire("model_resource_test", remaining=lambda: 2, closing=lambda: False)
        waiter = asyncio.create_task(capacity.acquire("model_resource_test", remaining=lambda: 2,
                                                     closing=lambda: False))
        await asyncio.sleep(0)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        with pytest.raises(ResourceCapacityTimeout):
            await capacity.acquire("model_resource_test", remaining=lambda: 0, closing=lambda: False)
        first.close()
        later = await capacity.acquire("model_resource_test", remaining=lambda: 2, closing=lambda: False)
        later.close()

    asyncio.run(scenario())


def _slot_binding(tmp_path: Path, count: int = 2) -> tuple[Path, PosixFileResourceCapacity]:
    """只在临时目录发布测试属主的完整固定清单，不调用生产 root 发布器。"""
    path = tmp_path / "resource.lock"
    for member, body in resource_capacity_files(path, "model_resource_test", count):
        member.write_bytes(body)
        member.chmod(0o444)
    return path, PosixFileResourceCapacity({"model_resource_test": path}, owner_uid=os.geteuid(),
                                          max_concurrency=count)


@pytest.mark.parametrize("slot_count", (2, 4))
def test_two_processes_share_all_slots_without_oversubscription(tmp_path: Path, slot_count: int) -> None:
    """两个进程各占一半槽位后额外请求必须排队，退出后全部容量恢复。"""
    import select

    path, capacity = _slot_binding(tmp_path, slot_count)
    code = (
        "import asyncio,os,sys\n"
        "sys.path.insert(0,sys.argv[2])\n"
        "from pathlib import Path\n"
        "from runtime_control.capacity import PosixFileResourceCapacity\n"
        "async def run():\n"
        " c=PosixFileResourceCapacity({'model_resource_test':Path(sys.argv[1])},"
        "owner_uid=os.geteuid(),max_concurrency=int(sys.argv[3]))\n"
        " leases=[await c.acquire('model_resource_test',remaining=lambda:2,closing=lambda:False)"
        " for _ in range(int(sys.argv[3])//2)]\n"
        " print('held',flush=True)\n"
        " await asyncio.to_thread(sys.stdin.readline)\n"
        " for lease in leases: lease.close()\n"
        "asyncio.run(run())\n"
    )
    child = subprocess.Popen([sys.executable, "-I", "-B", "-c", code, str(path),
                              str(Path(__file__).resolve().parents[3] / "src"), str(slot_count)],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        assert child.stdout is not None and select.select([child.stdout], [], [], 3)[0]
        assert child.stdout.readline().strip() == "held"

        async def scenario() -> None:
            leases = [await capacity.acquire("model_resource_test", remaining=lambda: 2, closing=lambda: False)
                      for _ in range(slot_count // 2)]
            deadline = monotonic() + 0.1
            with pytest.raises(ResourceCapacityTimeout):
                await capacity.acquire("model_resource_test", remaining=lambda: deadline - monotonic(),
                                       closing=lambda: False)
            for lease in leases:
                lease.close()
            assert child.stdin is not None
            child.stdin.write("release\n")
            child.stdin.flush()
            assert await asyncio.to_thread(child.wait, 3) == 0
            recovered = [await capacity.acquire("model_resource_test", remaining=lambda: 2, closing=lambda: False)
                         for _ in range(slot_count)]
            for lease in recovered:
                lease.close()

        asyncio.run(scenario())
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=3)
        for pipe in (child.stdin, child.stdout, child.stderr):
            if pipe is not None:
                pipe.close()


@pytest.mark.parametrize("change", ("capacity", "missing_slot", "slot_replaced", "manifest_replaced"))
def test_capacity_manifest_and_slot_drift_fail_closed(tmp_path: Path, change: str) -> None:
    """同资源不能读取不同容量，也不能在调用间切换清单或槽位 inode。"""
    path, capacity = _slot_binding(tmp_path)

    async def scenario() -> None:
        lease = await capacity.acquire("model_resource_test", remaining=lambda: 2, closing=lambda: False)
        lease.close()
        if change == "capacity":
            other = PosixFileResourceCapacity({"model_resource_test": path}, owner_uid=os.geteuid(),
                                              max_concurrency=3)
        else:
            other = capacity
            target = path if change == "manifest_replaced" else path.with_name(path.name + ".slot-00")
            body = target.read_bytes()
            target.rename(target.with_name(target.name + ".retired"))
            if change != "missing_slot":
                target.write_bytes(body)
                target.chmod(0o444)
        with pytest.raises(ResourceCapacityUnavailable):
            await other.acquire("model_resource_test", remaining=lambda: 2, closing=lambda: False)

    asyncio.run(scenario())
