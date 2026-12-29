"""自动规划的单次只读生成。与执行任务共享模型档位、资源准入和宿主推理信号量。"""

import asyncio
import json
from dataclasses import dataclass
from time import monotonic
from typing import Protocol

from agent_contracts.runtime.execution_budget import ExecutionBudget, bind_execution_budget
from agent_contracts.runtime.execution_dispatch import (
    DispatchRecorder,
    ExternalCallDispatch,
    ModelUsageRecorder,
    bind_dispatch_recorder,
)
from agent_contracts.runtime.native_model import ModelRequest, ModelTurn, ModelUsage, StructuredModelRequest
from agent_runtime.ports import ModelPort
from app.application.model_configuration.service import ModelConfigurationUnavailable, TaskModelConfiguration
from app.application.tasks.models import TaskOwner
from app.schemas.model_configuration import ModelProfileSelection
from app.schemas.planning import PlanningResult


def _planning_format(request: ModelRequest) -> StructuredModelRequest:
    """将已获支持的规划请求投影到无引用的对象结构，权限和拓扑仍由应用层校验。"""
    numbers = {"type": "array", "items": {"type": "integer"}}
    step = {
        "type": "object", "additionalProperties": False,
        "properties": {"agent": {"type": "integer"}, "goal": {"type": "string"},
                       "needs": numbers, "files": numbers},
        "required": ["agent", "goal", "needs", "files"],
    }
    question = {
        "type": "object", "additionalProperties": False,
        "properties": {"question": {"type": "string"}}, "required": ["question"],
    }
    plan = {
        "type": "object", "additionalProperties": False,
        "properties": {"steps": {"type": "array", "items": step, "minItems": 1, "maxItems": 6}},
        "required": ["steps"],
    }
    schema = {
        "type": "object", "additionalProperties": False,
        "properties": {"decision": {"anyOf": [question, plan]}}, "required": ["decision"],
    }
    return StructuredModelRequest(
        trace_id=request.trace_id, messages=request.messages, max_input_bytes=request.max_input_bytes,
        response_schema_json=json.dumps(schema, separators=(",", ":")),
    )


@dataclass(frozen=True, slots=True)
class PlanningKey:
    """同一工作台主体、会话及操作共同确定原计划。"""

    owner: TaskOwner
    conversation: str
    operation: str
    digest: str


class PlanningJournal(Protocol):
    """只允许首次登记派发，未知提交时按原操作读取。"""

    async def begin(self, key: PlanningKey) -> PlanningResult | None:
        """返回持久化的上次结果，或为本次预留一次规划调用。"""

    async def dispatch(self, key: PlanningKey, call: ExternalCallDispatch) -> None:
        """在模型网关实际外呼前落盘。"""

    async def record_usage(self, key: PlanningKey, invocation: str, usage: ModelUsage) -> None:
        """按实际调用引用登记源端报告的用量。"""

    async def finish(self, key: PlanningKey, result: PlanningResult) -> None:
        """只保存已校验的计划、澄清问题或人工入口。"""


@dataclass(frozen=True, slots=True)
class PlanningModel:
    """规划没有工具调用、嵌套调度或模型自动重试能力。"""

    fallback: ModelPort
    configuration: TaskModelConfiguration | None
    semaphore: asyncio.Semaphore
    timeout: float

    async def propose(self, request: ModelRequest, profile: ModelProfileSelection | None,
                      dispatch: DispatchRecorder, usage: ModelUsageRecorder) -> ModelTurn:
        """容量等待计入本次生成预算，模型服务与普通任务一致。"""
        if request.tools:
            raise ValueError("禁止规划器调用工具")
        gateway, timeout = self.fallback, self.timeout
        if self.configuration is not None:
            binding = await self.configuration.resolve(profile)
            gateway, timeout = self.configuration.bind(binding), binding.timeout_seconds
            if binding.structured_output:
                request = _planning_format(request)
        elif profile is not None:
            raise ModelConfigurationUnavailable("未开启模型档位选择")
        duration = min(timeout, 90.0)
        with bind_execution_budget(ExecutionBudget(monotonic() + duration)), bind_dispatch_recorder(
                dispatch, model_usage_recorder=usage):
            async with asyncio.timeout(duration), self.semaphore:
                gateway.validate_request(request)
                return await gateway.generate_turn(request)
