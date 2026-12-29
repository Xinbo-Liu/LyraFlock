"""创建并拥有一次性容器；按完整对象身份启动，在独立预算内回收并证明缺席。"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping, MutableMapping, Sequence
from contextlib import ExitStack
from dataclasses import dataclass, replace
from typing import Any

from agent_contracts.deployment.release import DEPLOYMENT_QUERY_EXTERNAL_COMMAND_TIMEOUT_SECONDS
from deploy.control_plane.contracts import (
    CommandExecutionPolicy,
    CommandRunner,
    CompletedCommand,
    DeploymentControlError,
    Diagnostic,
)
from deploy.control_plane.diagnostics import (
    control_error,
)
from deploy.control_plane.local_io import (
    SHA256_HEX_PATTERN,
)


def _require_container_id(container_id: object) -> str:
    """只接受 Docker 返回或 journal 保存的规范完整对象身份。"""
    if not isinstance(container_id, str) or SHA256_HEX_PATTERN.fullmatch(container_id) is None:
        raise control_error(
            "TEMPORARY_CONTAINER_IDENTITY_INVALID", "temporary container",
            "临时容器创建或登记缺少唯一完整对象身份", "核对原创建回执或 journal，不按名称猜测对象",
        )
    return container_id


def pending_temporary_container_id(journal: Mapping[str, Any]) -> str | None:
    """读取尚未证明缺席的完整容器 ID；空槽不授予任何容器的清理权限。"""
    container_id = journal.get("temporary_container_id")
    return None if container_id is None else _require_container_id(container_id)


class TemporaryContainerCleanupError(DeploymentControlError):
    """保留已确认的完整容器定位；机器诊断仍只包含固定原因与处置说明。"""

    def __init__(self, container_id: str) -> None:
        self.container_id = _require_container_id(container_id)
        super().__init__(
            Diagnostic(
                "TEMPORARY_CONTAINER_CLEANUP_FAILED", "temporary container",
                "临时容器清理尚未完成", "保留原 journal 或完整容器 ID，确认对象缺席后再继续操作",
            ),
            human_locations=(f"容器 ID：{self.container_id}",),
        )

    def __str__(self) -> str:
        """向操作者提供已登记容器定位，便于核实清理结果。"""
        return f"{super().__str__()}；容器 ID：{self.container_id}"


@dataclass(frozen=True, slots=True)
class TemporaryContainerOwner:
    """在调用方独占的 journal 中登记单个临时容器，确认缺席后才解除归属。"""

    journal: MutableMapping[str, Any]
    persist: Callable[[], None]

    def require_available(self) -> None:
        """已有待清理身份时拒绝创建下一对象，避免覆盖恢复所需的唯一 ID。"""
        if pending_temporary_container_id(self.journal) is not None:
            raise control_error(
                "TEMPORARY_CONTAINER_PENDING", "temporary container",
                "原临时容器尚未完成清理", "先从同一 journal 按完整 ID 恢复清理，再继续原操作",
            )

    def register(self, container_id: str) -> None:
        """启动前保存创建回执；持久化失败仍保留内存身份供当前调用方清理。"""
        self.require_available()
        self.journal["temporary_container_id"] = _require_container_id(container_id)
        self.persist()

    def clear(self, container_id: str) -> None:
        """解除已证明缺席的同一对象；写入失败保守恢复内存登记。"""
        if pending_temporary_container_id(self.journal) != container_id:
            raise control_error(
                "TEMPORARY_CONTAINER_IDENTITY_INVALID", "temporary container",
                "待清理容器身份与原登记不一致", "保留原 journal，仅核对其登记的完整容器 ID",
            )
        self.journal["temporary_container_id"] = None
        try:
            self.persist()
        except BaseException:
            self.journal["temporary_container_id"] = container_id
            raise

    def recover(self, runner: CommandRunner) -> None:
        """按原登记完整 ID 回收对象；独立清理预算不消费已耗尽的业务期限。"""
        container_id = pending_temporary_container_id(self.journal)
        if container_id is not None:
            _cleanup_temporary_container(container_id, runner=runner, owner=self)


def _cleanup_temporary_container(
    container_id: str, *, runner: CommandRunner, owner: TemporaryContainerOwner | None,
) -> None:
    """在独立查询预算内删除并证明缺席，成功时还原调用方原失败证据。"""
    deadline = time.monotonic() + DEPLOYMENT_QUERY_EXTERNAL_COMMAND_TIMEOUT_SECONDS

    def remaining() -> float:
        seconds = deadline - time.monotonic()
        if seconds < 1:
            raise control_error(
                "TEMPORARY_CONTAINER_CLEANUP_FAILED", "temporary container",
                "临时容器清理预算已耗尽", "保留失败证据并核对原容器状态，不按名称采用或删除其他对象",
            )
        return seconds

    try:
        limiter = getattr(runner, "limit_command_timeout", None)
        preserve = getattr(runner, "preserve_failure_evidence", None)
        with ExitStack() as cleanup:
            if callable(limiter):
                cleanup.enter_context(limiter(remaining))
            if callable(preserve):
                cleanup.enter_context(preserve())
            runner.run(
                ("docker", "container", "rm", "--force", container_id), check=False,
                execution_policy=CommandExecutionPolicy(hard_timeout_seconds=int(remaining())),
            )
            absent = runner.run(
                ("docker", "container", "ls", "--all", "--quiet", "--no-trunc", "--filter", f"id={container_id}"),
                check=False,
                execution_policy=CommandExecutionPolicy(hard_timeout_seconds=int(remaining())),
            )
            if absent.returncode != 0 or absent.stdout.strip() or time.monotonic() >= deadline:
                raise control_error(
                    "TEMPORARY_CONTAINER_CLEANUP_FAILED", "temporary container",
                    "临时容器退出后未能证明原对象已清理", "保留失败证据并核对完整容器 ID 的停止与删除状态",
                )
            if owner is not None:
                owner.clear(container_id)
    except BaseExceptionGroup:
        raise
    except Exception as exc:
        raise TemporaryContainerCleanupError(container_id) from exc


def run_temporary_container(
    create_args: Sequence[str],
    *,
    runner: CommandRunner,
    execution_policy: CommandExecutionPolicy,
    owner: TemporaryContainerOwner | None = None,
    check: bool = True,
) -> CompletedCommand:
    """创建与附着启动共用期限；完整 ID 一经取得，全部退出路径均回收该对象。

    提供 journal 所有者时，创建后先持久化 ID，再启动。清理使用独立查询预算，并暂时覆盖执行器的
    事务预算提供器。成功清理保留原失败证据和异常；真实清理失败直接交付，不包装控制异常或完整异常组。
    """
    if owner is not None:
        owner.require_available()
    deadline = time.monotonic() + execution_policy.hard_timeout_seconds

    def remaining() -> float:
        """整数命令预算不足一秒时不再启动。"""
        seconds = deadline - time.monotonic()
        if seconds < 1:
            raise control_error(
                "TEMPORARY_CONTAINER_TIMEOUT", "temporary container", "临时容器执行预算已耗尽",
                "保留失败证据并核对原容器状态，不按名称采用或删除其他对象",
            )
        return seconds

    created = runner.run(tuple(create_args), check=True, execution_policy=execution_policy)
    container_id = _require_container_id(created.stdout.removesuffix("\n"))
    try:
        if owner is not None:
            owner.register(container_id)
        seconds = int(remaining())
        completed = runner.run(
            ("docker", "start", "--attach", container_id), check=check,
            execution_policy=replace(
                execution_policy,
                hard_timeout_seconds=seconds,
                inactivity_timeout_seconds=(
                    None if execution_policy.inactivity_timeout_seconds is None
                    else min(seconds, execution_policy.inactivity_timeout_seconds)
                ),
            ),
        )
        if time.monotonic() >= deadline:
            remaining()
        return completed
    finally:
        _cleanup_temporary_container(container_id, runner=runner, owner=owner)
