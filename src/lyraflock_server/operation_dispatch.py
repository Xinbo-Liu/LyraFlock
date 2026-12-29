"""按知识控制计划唤醒和观察任务。传输只交付单个动作，不解释业务状态。"""

import asyncio
from collections.abc import Awaitable, Callable
from typing import Literal

from business_workbench.operation_contracts import OperationExecution
from knowledge_base.domain.execution.storage_capacity import ImportWaitReason
from knowledge_base.domain.governance.control import AdministrativeProcessingKindV1
from knowledge_base.domain.governance.operation_continuation import (
    OperationContinuationActionV1,
    OperationProcessingActionV1,
)

type OperationCommand = Literal["wake", "inspect"]
type OperationExchange = Callable[[OperationCommand, OperationContinuationActionV1], Awaitable[object]]


class OperationReceiverUnavailable(OSError):
    """建立任务连接失败，本次请求尚未交给接收端。"""


class OperationDispatcher:
    def __init__(self, exchange: OperationExchange):
        self._exchange = exchange

    async def wake(self, actions: tuple[OperationContinuationActionV1, ...]) -> ImportWaitReason | None:
        for action in actions:
            is_import = (
                isinstance(action, OperationProcessingActionV1) and action.kind == AdministrativeProcessingKindV1.IMPORT
            )
            try:
                value = await self._exchange("wake", action)
            except OperationReceiverUnavailable:
                if is_import:
                    return ImportWaitReason.EXECUTOR_UNAVAILABLE
                raise
            if value is None:
                continue
            if not is_import or not isinstance(value, str):
                raise OSError("workbench_operation_receipt_invalid")
            try:
                return ImportWaitReason(value)
            except (TypeError, ValueError) as error:
                raise OSError("workbench_operation_receipt_invalid") from error
        return None

    async def inspect(self, actions: tuple[OperationContinuationActionV1, ...]) -> list[OperationExecution]:
        async def observe(action: OperationContinuationActionV1) -> OperationExecution:
            try:
                return OperationExecution.model_validate(await self._exchange("inspect", action))
            except (OSError, ValueError):
                scope: Literal["operation", "maintenance"] = (
                    "operation" if isinstance(action, OperationProcessingActionV1) else "maintenance"
                )
                return OperationExecution(scope=scope, state="unknown", reason="background_observation_unavailable")

        return list(await asyncio.gather(*(observe(action) for action in actions)))
