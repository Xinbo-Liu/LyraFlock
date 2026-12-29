"""宿主独占评测暂存库；固定 root helper 完成清理，工作器不能选择维护配置。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path

from agent_contracts.deployment.evaluation_postgres import require_evaluation_postgres_profile_bytes
from agent_contracts.deployment.runtime_layout import KNOWLEDGE_EVALUATION_POSTGRES_BINDING_PATH
from agent_contracts.foundation.exceptions import await_owned_task, create_boundary_task
from agent_contracts.foundation.strict_json import loads_strict_json
from host_filesystem.trusted_posix_path import read_trusted_root_regular_v1
from knowledge_base.adapters.execution.deployment_paths import DeploymentPathsV1


def _registration(paths: DeploymentPathsV1) -> tuple[dict[str, object], str]:
    """只读取本知识实例的固定 root 配置，不从工作器 Secret 或参数推导入口。"""
    path = paths.host_path(Path(KNOWLEDGE_EVALUATION_POSTGRES_BINDING_PATH))
    raw = read_trusted_root_regular_v1(path, mode=0o600, maximum_bytes=65536, approved_root=paths.approved_root)
    value = loads_strict_json(raw.decode("utf-8"))
    if (not isinstance(value, dict) or value.get("format") != "lyraflockEvaluationPostgres/v1"
            or value.get("registration_file") != str(path) or value.get("retention") != "execution_only"
            or value.get("backup_policy") != "forbidden"):
        raise ValueError("evaluation_postgres_registration_invalid")
    for name in ("helper_file", "operation_lock", "runtime_secret_file"):
        member = value.get(name)
        if not isinstance(member, str) or not Path(member).is_absolute():
            raise ValueError("evaluation_postgres_registration_invalid")
    helper = Path(str(value["helper_file"]))
    content = read_trusted_root_regular_v1(
        helper, mode=0o700, maximum_bytes=65536,
    )
    if hashlib.sha256(content).hexdigest() != value.get("helper_sha256"):
        raise ValueError("evaluation_postgres_helper_changed")
    return value, hashlib.sha256(raw).hexdigest()


def _invoke(value: dict[str, object], digest: str, action: str, *, descriptor: int | None = None,
            container_id: str | None = None, timeout_seconds: float = 330) -> None:
    """固定程序只接收绑定摘要、原容器 ID 与继承锁，输出只保留固定成功字段。"""
    request = {"registration_sha256": digest, "container_id": container_id, "lock_fd": descriptor}
    result = subprocess.run(
        [str(value["helper_file"]), action], input=json.dumps(request).encode(),
        capture_output=True, timeout=timeout_seconds, check=False,
        pass_fds=() if descriptor is None else (descriptor,),
        env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"},
    )
    if result.returncode != 0 or result.stdout != b'{"status":"ok"}':
        raise ValueError("evaluation_postgres_lifecycle_failed")


def require_registered_evaluation_postgres_secret(
    paths: DeploymentPathsV1, raw: bytes, *, timeout_seconds: float = 330,
) -> None:
    """两个宿主交付入口都要求已安装消费者、定时恢复和精确 Secret，后缀不能代替登记。"""
    require_evaluation_postgres_profile_bytes(raw)
    value, digest = _registration(paths)
    if hashlib.sha256(raw).hexdigest() != value.get("runtime_secret_sha256"):
        raise ValueError("evaluation_postgres_secret_changed")
    _invoke(value, digest, "verify", timeout_seconds=timeout_seconds)


@dataclass(slots=True)
class EvaluationPostgresLease:
    """一个宿主执行持续持有同一内核锁；清理失败保持 pending，释放锁供恢复单元续接。"""

    value: dict[str, object]
    digest: str
    descriptor: int
    container_id: str
    finished: bool = False

    def finish(self) -> None:
        """真实容器停止、逻辑清空及物理退休全部成功后才允许发布执行回执。"""
        if not self.finished:
            _invoke(self.value, self.digest, "finish", descriptor=self.descriptor, container_id=self.container_id)
            self.finished = True

    def close(self) -> None:
        """取消或异常也尝试清理；失败不清 fence，内核锁最后释放。"""
        if self.descriptor < 0:
            return
        try:
            self.finish()
        finally:
            os.close(self.descriptor)
            self.descriptor = -1


def acquire_evaluation_postgres_lease(paths: DeploymentPathsV1, container_id: str, *,
                                      action: str = "begin") -> EvaluationPostgresLease:
    """原容器创建后、首次启动前建立独占和持久 fence；未完成旧义务不能放行新执行。"""
    import fcntl

    value, digest = _registration(paths)
    path = Path(str(value["operation_lock"]))
    read_trusted_root_regular_v1(path, mode=0o600, maximum_bytes=1, allow_empty=True)
    descriptor = os.open(path, os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC)
    info = os.fstat(descriptor)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != 0 or info.st_mode & 0o077:
        os.close(descriptor)
        raise ValueError("evaluation_postgres_lock_invalid")
    lease = EvaluationPostgresLease(value, digest, descriptor, container_id)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        _invoke(value, digest, action, descriptor=descriptor, container_id=container_id)
        lease.finished = action == "finish"
        return lease
    except BaseException:
        os.close(descriptor)
        raise


async def acquire_evaluation_postgres_lease_async(
    paths: DeploymentPathsV1, container_id: str,
) -> EvaluationPostgresLease:
    """取消不能丢失仍在后台获得的锁句柄；完成清理后才把取消交回监督者。"""
    task = create_boundary_task(asyncio.to_thread(acquire_evaluation_postgres_lease, paths, container_id))
    try:
        return await _complete_postgres_operation(task)
    except asyncio.CancelledError as cancellation:
        lease = task.result()
        try:
            await close_evaluation_postgres_lease(lease)
        except asyncio.CancelledError:
            raise cancellation from None
        except BaseException as failure:
            raise BaseExceptionGroup("evaluation_postgres_cleanup_failed", [cancellation, failure]) from None
        raise cancellation


async def close_evaluation_postgres_lease(lease: EvaluationPostgresLease) -> None:
    """等待真实维护进程退出后释放句柄，不让协程取消留下后台维护或无主锁。"""
    await _complete_postgres_operation(create_boundary_task(asyncio.to_thread(lease.close)))


async def finish_evaluation_postgres_lease(lease: EvaluationPostgresLease) -> None:
    """发布前清理同样等待实际维护停止，取消不能与 finally 的恢复同时执行。"""
    await _complete_postgres_operation(create_boundary_task(asyncio.to_thread(lease.finish)))


async def _complete_postgres_operation[T](task: asyncio.Task[T]) -> T:
    """等待维护线程终止，并同时交付等待者取消与真实失败；失败租约不被记为完成。"""
    try:
        return await await_owned_task(task)
    except BaseException as interruption:
        if task.done() and not task.cancelled():
            failure = task.exception()
            if failure is not None:
                if isinstance(interruption, asyncio.CancelledError):
                    raise BaseExceptionGroup("evaluation_postgres_lifecycle_failed", [interruption, failure]) from None
                raise failure from None
        raise


def finish_interrupted_evaluation_postgres(paths: DeploymentPathsV1, container_id: str) -> None:
    """原宿主已退出后的回执续接也先收口暂存义务，不能仅凭旧 PG 评分结果发布成功。"""
    lease = acquire_evaluation_postgres_lease(paths, container_id, action="finish")
    lease.close()
