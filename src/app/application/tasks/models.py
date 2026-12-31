"""会话任务、执行轮及业务结果投影；私有原生快照与公开展示字段分开保存。"""

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, JsonValue, TypeAdapter, field_validator, model_validator

from agent_contracts.foundation.strict_json import dumps_canonical_json
from agent_contracts.runtime.execution_dispatch import ExternalCallDispatch
from agent_contracts.runtime.model_configuration import TaskModelBinding
from agent_contracts.runtime.native_model import ModelUsage
from agent_contracts.tasks.models import (
    TaskAnswer,
    TaskAskUser,
    TaskQuestionOption,
    TaskUserInput,
)
from agent_contracts.tasks.sources import TaskSourceBinding
from agent_runtime.state import RuntimeLimits
from app.application.auth.task_identity_models import TaskExecutionIdentity, task_execution_source
from app.application.collaboration.execution import branch_receipt
from app.application.tasks.errors import TaskToolsRequired
from app.application.tasks.history import decode_task_source_bindings
from app.application.tasks.materials import AttachmentSelection, KnowledgeSelection
from app.application.tasks.policy import DEFAULT_RUNTIME_CONFIGURATION
from app.schemas.agents import AgentIdentity
from app.schemas.attachments import MessageAttachment
from app.schemas.collaboration import BranchSummary
from app.schemas.collaboration_message import BranchReceipt
from app.schemas.time_calibration import TimeCalibrationSnapshot

_PLUGIN_IDS = TypeAdapter(list[str])


class TaskModel(BaseModel):
    """应用持久对象的严格形状；框架依赖只位于应用层，不进入中立合同。"""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


@dataclass(frozen=True, slots=True, kw_only=True)
class TaskQuestionOutcome(TaskAskUser):
    """根任务索件时可同时交付已核验的阶段报告；独立问题只记录补答内容。"""

    report: TaskAnswer | None = None


QUESTION_OUTCOME = TypeAdapter(TaskQuestionOutcome)


class TaskState(StrEnum):
    """任务公开生命周期；等待输入与后台执行分开，撤权可以覆盖已有结果。"""

    QUEUED = "queued"
    RUNNING = "running"
    WAITING_INPUT = "waiting_input"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    REVOKED = "revoked"
    FAILED = "failed"

    @property
    def terminal(self) -> bool:
        """终态停止新调度；已经完成的任务仍可被当前授权撤销。"""
        return self in {self.COMPLETED, self.CANCELLED, self.REVOKED, self.FAILED}


class TaskProgressEvent(TaskModel):
    """当前轮的安全进展；不携带工具名称、错误文本、参数、结果或模型正文。"""

    sequence: int = Field(ge=1)
    round_number: int = Field(ge=1)
    kind: Literal["model", "tool", "delegation", "validation"]
    state: Literal["dispatched", "completed", "unknown"]
    created_at: datetime
    completed_at: datetime | None = None


class TaskControlDecision(TaskModel):
    """用户决定的时间和关联身份，原问题与正文仍留在原轮。"""

    kind: Literal["user_cancelled", "task_superseded", "continue_task", "answer_task", "amend_task"]
    at: datetime
    round_number: int = Field(ge=1)
    previous_reason: str | None
    successor_task_ref: str | None


class TaskProgressSnapshot(TaskModel):
    """本人任务的窄进度快照；不载入来源正文、执行身份或私有续接状态。"""

    task_ref: str
    conversation_id: str
    goal: str
    state: TaskState
    revision: int = Field(ge=1)
    created_at: datetime
    updated_at: datetime
    round_number: int = Field(ge=1)
    model_calls: int = Field(ge=0)
    tool_calls: int = Field(ge=0)
    requires_input: bool
    reason: str | None = None
    trace_id: str | None = None
    web_enabled: bool = False
    events_truncated: bool = False
    latest_event: TaskProgressEvent | None = None
    agent: AgentIdentity | None = None
    branch: BranchSummary | None = None
    parallel: bool = False
    model_binding: TaskModelBinding | None = None
    mcp_plugin_ids: tuple[str, ...] = ()
    control_decision: TaskControlDecision | None = None


class TaskAttachmentInput(TaskModel):
    """独立任务的原始提交时刻与显式附件，用于同会话的有界回看。"""

    task_ref: str
    created_at: datetime
    attachment_refs: tuple[str, ...] = ()


class TaskOwner(TaskModel):
    """稳定成员归属；不包含登录 token、凭据或完整 TrustedContext。"""

    source: Literal["workbench"]
    namespace: str = Field(min_length=1, max_length=256)
    principal_id: str = Field(min_length=1, max_length=256)


class TaskTokenUsage(TaskModel):
    """仅累计提供方已报告的 token；覆盖调用数使缺失或部分计量可与真实零值区分。"""

    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    input_reported_calls: int = Field(default=0, ge=0)
    output_reported_calls: int = Field(default=0, ge=0)

    def with_reports(self, reports: Sequence[ModelUsage]) -> "TaskTokenUsage":
        """按方向累计每份新回执，真实零值也计入已报告的调用次数。"""
        if not reports:
            return self
        totals = self.model_dump()
        for report in reports:
            for direction in ("input", "output"):
                field = direction + "_tokens"
                count = getattr(report, field)
                if count is not None:
                    totals[field] += count
                    totals[direction + "_reported_calls"] += 1
        return TaskTokenUsage.model_validate(totals)


class TaskConsumption(TaskModel):
    """单轮或跨轮的调用与 token 汇总；预算限制由执行轮单独保存。"""

    model_calls: int = Field(default=0, ge=0)
    tool_calls: int = Field(default=0, ge=0)
    delegation_tasks: int = Field(default=0, ge=0)
    token_usage: TaskTokenUsage = Field(default_factory=TaskTokenUsage)


class ExecutionRound(TaskModel):
    """一次明确受理的绝对截止和累计额度；子任务直接消耗同一个对象。"""

    number: int = Field(ge=1)
    started_at: datetime
    deadline_at: datetime
    model_calls: int = Field(default=0, ge=0)
    tool_calls: int = Field(default=0, ge=0)
    delegation_tasks: int = Field(default=0, ge=0)
    token_usage: TaskTokenUsage = Field(default_factory=TaskTokenUsage)
    timeout_seconds: int = Field(default=DEFAULT_RUNTIME_CONFIGURATION.timeout_seconds, ge=1)
    limits: RuntimeLimits = Field(default_factory=RuntimeLimits)
    execution_identity: TaskExecutionIdentity | None = None
    tool_catalog_json: str | None = Field(default=None, repr=False)
    time_calibration: TimeCalibrationSnapshot

    @model_validator(mode="after")
    def valid_budget(self) -> "ExecutionRound":
        """绝对时间须带时区，计数不能越过受理时的额度。"""
        if self.started_at.utcoffset() is None or self.deadline_at.utcoffset() is None:
            raise ValueError("任务执行轮必须使用有时区时间")
        if not 0 < (self.deadline_at - self.started_at).total_seconds() <= self.timeout_seconds:
            raise ValueError("任务执行轮超过受理时配置的绝对时限")
        if (
            self.model_calls > self.limits.model_calls
            or self.tool_calls > self.limits.tool_calls
            or self.delegation_tasks > self.limits.delegations
        ):
            raise ValueError("任务执行轮消耗超过受理额度")
        if self.execution_identity is not None and (
            self.execution_identity.round_number != self.number
            or self.execution_identity.admitted_at != self.started_at
            or self.execution_identity.deadline_at != self.deadline_at
        ):
            raise ValueError("任务执行身份必须绑定原轮次与原截止")
        return self


def task_identity_field(
    metadata: Mapping[str, object], field: Literal["conversation_id", "user_message_id"],
) -> str | None:
    """按原值读取会话或用户消息标识。独立任务缺少该字段或值为 None 时返回 None。

    非字符串和空白字符串会触发 ValueError。检索所需的两个标识是否齐全、
    格式是否符合 SafeRef，由知识工具在发起查询前检查。
    """
    value = metadata.get(field)
    if value is not None and (not isinstance(value, str) or not value.strip()):
        raise ValueError(f"task_{field}_invalid")
    return value


@dataclass(frozen=True, slots=True)
class TaskOrigin:
    """保留任务受理时的跟踪标识和身份引用。授权服务另行核验本轮委托和当前用户。"""

    trace_id: str | None
    parent_span: str | None
    identity: dict[str, JsonValue] | None

    @classmethod
    def read(cls, metadata: Mapping[str, JsonValue]) -> "TaskOrigin":
        """从任务元数据中读取原始身份和跟踪信息，缺失或类型不符的字段记为 None。"""
        trace, span, identity = metadata.get("trace_id"), metadata.get("request_span_id"), metadata.get("identity_ref")
        return cls(trace if isinstance(trace, str) else None, span if isinstance(span, str) else None,
                   identity if isinstance(identity, dict) else None)

    def authorization_input(self) -> dict[str, JsonValue]:
        """只向实时核权端口提供原身份和跟踪标识。"""
        return {"identity_ref": self.identity, "trace_id": self.trace_id}


class TaskRun(TaskModel):
    """保存任务目标与执行轮快照，附带业务上下文、已授权历史和可恢复身份引用。

    metadata 可包含业务正文。校验递归拒绝凭据、完整身份及推理相关的已登记字段名；
    实际输入由应用入口显式选择，不对任意别名字段或字符串进行秘密内容探测。
    """

    task_ref: str = Field(min_length=1, max_length=128)
    owner: TaskOwner
    request_key: str = Field(min_length=1, max_length=256)
    input_digest: str = Field(min_length=1, max_length=128)
    goal: str = Field(min_length=1, max_length=16000)
    created_at: datetime
    updated_at: datetime
    state: TaskState = TaskState.QUEUED
    revision: int = Field(default=1, ge=1)
    round: ExecutionRound
    model_binding: TaskModelBinding | None = None
    metadata: dict[str, JsonValue] = Field(default_factory=dict)
    source_scope: tuple[str, ...] = ()
    user_inputs: tuple[TaskUserInput, ...] = ()
    claim_ref: str | None = None
    lease_expires_at: datetime | None = None
    result: TaskAnswer | None = None
    question: str | None = None
    question_options: tuple[TaskQuestionOption, ...] = ()
    question_step_ref: str | None = None
    reason: str | None = None
    runtime_state: str | None = Field(default=None, repr=False)
    total_usage: TaskConsumption | None = None

    @property
    def conversation_id(self) -> str | None:
        """读取任务原来所属的会话。补答或恢复时不改用当前请求的会话。"""
        return task_identity_field(self.metadata, "conversation_id")

    @property
    def user_message_id(self) -> str | None:
        """返回受理任务时记录的用户消息标识，未关联消息时返回 None。"""
        return task_identity_field(self.metadata, "user_message_id")

    @property
    def origin(self) -> TaskOrigin:
        """返回任务的原始身份和跟踪信息，供后续授权与诊断使用。"""
        return TaskOrigin.read(self.metadata)

    @property
    def attachments(self) -> AttachmentSelection:
        """区分候选附件与用户已同意本轮读取的附件。"""
        return AttachmentSelection.read(self.metadata)

    @property
    def knowledge(self) -> KnowledgeSelection:
        """返回任务记录的知识范围和选材方式。读取时还要核验当前权限。"""
        return KnowledgeSelection.read(self.metadata)

    @property
    def receipt(self) -> BranchReceipt | None:
        """读取协作分支回执。未关联分支时返回 None。"""
        return branch_receipt(self.metadata)

    @property
    def inherited_bindings(self) -> tuple[TaskSourceBinding, ...]:
        """按记录还原继承的来源，避免从当前权限反推历史依据。"""
        return decode_task_source_bindings(self.metadata.get("inherited_bindings", []))

    @property
    def plugin_ids(self) -> tuple[str, ...]:
        """读取任务选择的插件标识，未选择时返回空元组。实际可用性由工具目录判定。"""
        return tuple(_PLUGIN_IDS.validate_python(self.metadata.get("mcp_plugin_ids", []), strict=True))

    def require_conversation_id(self) -> str:
        """会话专属操作不能接受缺少会话的独立任务。"""
        value = self.conversation_id
        if value is None:
            raise ValueError("task_conversation_id_missing")
        return value

    def require_model_capabilities(self) -> None:
        """依据本轮明确请求校验工具能力，不按问题措辞或历史附件推断。"""
        if self.model_binding is None or self.model_binding.tools:
            return
        if (self.knowledge.requires_tools or self.attachments.selected or self.plugin_ids
                or "web_selection_v1" in self.metadata):
            raise TaskToolsRequired("model_tools_required")

    @model_validator(mode="after")
    def bound_execution_identity(self) -> "TaskRun":
        """持久委托属于唯一任务、认证来源与原主体，不能复制到另一任务或归属。"""
        grant = self.round.execution_identity
        if grant is not None and (
            self.owner.source != task_execution_source(grant)
            or grant.task_ref != self.task_ref
            or grant.authorization_space_ref != self.owner.namespace
            or grant.principal_id != self.owner.principal_id
        ):
            raise ValueError("执行委托与原任务归属不一致")
        return self

    @field_validator("metadata")
    @classmethod
    def no_secrets(cls, value: dict[str, JsonValue]) -> dict[str, JsonValue]:
        """递归拒绝已登记的敏感字段名；业务内容与可恢复引用由应用入口显式选择。"""
        task_identity_field(value, "conversation_id")
        task_identity_field(value, "user_message_id")
        forbidden = {
            "token",
            "access_token",
            "refresh_token",
            "secret",
            "password",
            "cookie",
            "trusted_context",
            "authorization",
            "system_prompt",
            "thinking",
            "reasoning",
        }

        def check(item: JsonValue) -> None:
            """递归检查嵌套配置，避免把凭据藏进元数据子对象。"""
            if isinstance(item, dict):
                if any(key.lower() in forbidden for key in item):
                    raise ValueError("任务元数据不能包含凭据、完整身份或隐藏推理")
                for child in item.values():
                    check(child)
            elif isinstance(item, list):
                for child in item:
                    check(child)

        check(value)
        return value


_DEPENDENCY_RECOVERY = "dependency_recovery"


class TaskStep(TaskModel):
    """保存步骤身份、执行状态与可恢复的结构化输入和结果。

    模型步骤保存完整中立输入和 assistant 轮次；工具步骤保存业务参数、观察及派发身份。
    模型、工具和根任务最终核验分别记录开始和结果；其他控制结果直接保存完成事实。
    私有续接内容只用于恢复，公开事件不投影输入和结果 JSON；不保存厂商原始响应体或凭据。
    """

    task_ref: str
    round_number: int = Field(ge=1)
    sequence: int = Field(ge=1)
    step_ref: str
    kind: Literal["model", "tool", "delegation", "validation"]
    state: Literal["dispatched", "completed", "unknown"]
    created_at: datetime
    updated_at: datetime
    parent_step_ref: str | None = None
    input_json: str
    # 从原轮合同与调用参数派生，不另存第二份事实；原合同缺失时不能借用当前目录。
    knowledge_operation: bool | None = Field(default=None, repr=False, exclude=True)
    result_json: str | None = None
    error_code: str | None = None
    dispatches: tuple[ExternalCallDispatch, ...] = ()
    model_usage: dict[str, ModelUsage] = Field(default_factory=dict)

    @classmethod
    def dependency_retry(cls, run: TaskRun, sequence: int, *, now: datetime, reason: str,
                         attempt: int, parent_step_ref: str | None) -> "TaskStep":
        """记录依赖重试的执行进展，沿用该成员的步骤序列。"""
        return cls(task_ref=run.task_ref, round_number=run.round.number, sequence=sequence,
                   step_ref="step_" + uuid4().hex, kind="validation", state="completed", created_at=now, updated_at=now,
                   parent_step_ref=parent_step_ref, error_code=reason, input_json=dumps_canonical_json(
                       {"action": _DEPENDENCY_RECOVERY, "attempt": attempt, "reason_code": reason}))

    @property
    def is_dependency_retry(self) -> bool:
        """只有已登记且不携带核验结果的依赖重试可以跨过。"""
        if (self.kind != "validation" or self.state != "completed"
                or self.result_json is not None or not self.error_code):
            return False
        try:
            details = json.loads(self.input_json)
        except ValueError:
            return False
        return isinstance(details, dict) and details.get("action") == _DEPENDENCY_RECOVERY

    def interrupted(self, now: datetime) -> "TaskStep":
        """只闭合未采用事实；实际派发登记不能被异常名或恢复动作撤回。"""
        if self.state != "dispatched":
            return self
        not_dispatched = self.kind == "model" and not self.dispatches
        return self.model_copy(
            update={
                "state": "completed" if not_dispatched else "unknown",
                "updated_at": now,
                "error_code": (
                    "model_not_dispatched"
                    if not_dispatched
                    else "model_result_unknown"
                    if self.kind == "model"
                    else "result_unknown"
                ),
            }
        )


TaskControlAction = Literal["cancel", "revoke", "continue", "wait"]


class TaskRoundSnapshot(TaskModel):
    """每轮公开结果的授权投影；结束的轮次不随下一轮改写。"""

    task_ref: str
    round_number: int = Field(ge=1)
    revision: int = Field(ge=1)
    state: TaskState
    updated_at: datetime
    result: TaskAnswer | None = None
    question: str | None = None
    question_options: tuple[TaskQuestionOption, ...] = ()
    question_step_ref: str | None = None
    reason: str | None = None

    @classmethod
    def from_run(cls, run: TaskRun) -> "TaskRoundSnapshot":
        """只投影本轮展示需要的字段，不复制历史、目标或执行身份。"""
        return cls(
            task_ref=run.task_ref,
            round_number=run.round.number,
            revision=run.revision,
            state=run.state,
            updated_at=run.updated_at,
            result=run.result,
            question=run.question,
            question_options=run.question_options,
            question_step_ref=run.question_step_ref,
            reason=run.reason,
        )


class TaskInputReceipt(TaskModel):
    """补答受理的稳定回执；不含问题、答案或资料正文。"""

    task_ref: str
    request_key: str
    input_digest: str
    question_step_ref: str | None
    answered_round_number: int = Field(ge=1)
    accepted_round_number: int = Field(ge=2)
    accepted_revision: int = Field(ge=1)
    user_message_id: str | None = None


class TaskContinuationReceipt(TaskModel):
    """显式重试的固定受理身份，不随后续进度或再次重试改变。"""

    action: Literal["continue_task"] = "continue_task"
    task_ref: str
    request_key: str
    input_digest: str
    previous_round_number: int = Field(ge=1)
    accepted_round_number: int = Field(ge=2)
    accepted_revision: int = Field(ge=1)


class TaskMessageCommit(TaskModel):
    """任务受理需要一并提交的消息及前台幂等绑定，不承载任务执行逻辑。"""

    conversation_id: str
    message_id: str
    text: str
    created_at: datetime
    attachments: tuple[MessageAttachment, ...] = ()
    execution_ref: str
    trace_id: str | None = None
    idempotency_key_ref: str | None = None
    request_hash: str | None = None
