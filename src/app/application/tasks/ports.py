"""任务执行依赖的异步端口；持久状态采用必须原子校验 owner、revision 和执行 claim。"""

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from pydantic import JsonValue

from agent_contracts.plugins.web import WebSearchBatch
from agent_contracts.runtime.tool_catalog import ToolSpec
from agent_contracts.tasks.models import TaskAnswer, TaskObservation, TaskQuestionResponse
from agent_contracts.tasks.sources import TaskSourceBinding, unique_task_source_bindings
from app.application.auth.task_identity_models import TaskExecutionIdentity
from app.application.tasks.answer_stream import AnswerStreamHead, AnswerStreamPage
from app.application.tasks.foreground import TaskForeground
from app.application.tasks.history_views import TaskHistoryEvents, TaskHistoryPage
from app.application.tasks.materials import AttachmentSelection
from app.application.tasks.models import (
    ExecutionRound,
    TaskAttachmentInput,
    TaskContinuationReceipt,
    TaskControlAction,
    TaskInputReceipt,
    TaskMessageCommit,
    TaskOrigin,
    TaskOwner,
    TaskProgressEvent,
    TaskProgressSnapshot,
    TaskRoundSnapshot,
    TaskRun,
    TaskStep,
)
from app.application.tasks.tool_results import ToolResultLocation
from app.application.tasks.upload_questions import UploadQuestionState
from app.schemas.context import TrustedContext
from app.schemas.model_configuration import ModelProfileSelection


@dataclass(frozen=True, slots=True)
class TaskReadGuard:
    """单次授权读取的安全元数据与来源快照；边界比较忽略进度 revision，不保存授权结论。"""

    inspected: TaskRun
    source_bindings: tuple[TaskSourceBinding, ...]
    through_round: int | None = None

    @classmethod
    def capture(
        cls, inspected: TaskRun, source_bindings: tuple[TaskSourceBinding, ...], *, through_round: int | None = None,
    ) -> "TaskReadGuard":
        """复制短读检查的不可变输入，避免调用方随后修改嵌套元数据。"""
        if through_round is not None and (
            type(through_round) is not int or not 1 <= through_round <= inspected.round.number
        ):
            raise ValueError("task_read_round_scope_invalid")
        return cls(inspected.model_copy(deep=True), tuple(source_bindings), through_round)

    def permits(self, round_number: int | None) -> bool:
        """轮次许可只覆盖该轮及此前来源，不能被用于读取完整任务或后续轮正文。"""
        return self.through_round is None or (
            type(round_number) is int and 1 <= round_number <= self.through_round
        )

    def matches(self, current: TaskRun, source_bindings: tuple[TaskSourceBinding, ...]) -> bool:
        """核授权依赖和轮次边界；忽略 revision、状态与调用计数等正常进度。"""
        baseline = self.inspected
        task_fields = (
            "task_ref", "owner", "request_key", "input_digest", "goal", "created_at", "metadata", "source_scope",
        )
        round_fields = (
            "number", "started_at", "deadline_at", "timeout_seconds", "limits",
            "execution_identity",
            "tool_catalog_json",
        )
        return (
            all(getattr(current, name) == getattr(baseline, name) for name in task_fields)
            and all(getattr(current.round, name) == getattr(baseline.round, name) for name in round_fields)
            and frozenset(unique_task_source_bindings(source_bindings))
            == frozenset(unique_task_source_bindings(self.source_bindings))
        )


class TaskStorePort(Protocol):
    """同一数据库中的任务 journal；实现必须拒绝失权写入，不得只依赖进程内锁。"""

    binds_model_on_admission: bool

    async def probe_answer_stream(self, owner: TaskOwner, task_ref: str, round_number: int,
                                  cursor: str | None) -> AnswerStreamHead:
        """核任务归属、会话可见性和轮次，只探测流头，不读取正文或来源绑定。"""

    async def write_answer_stream(
        self, owner: TaskOwner, task_ref: str, *, round_number: int, claim_ref: str,
        draft_ref: str, action: str, text: str = "",
    ) -> None:
        """在有效 claim 内写本轮草稿。begin 可同时提交首批正文，reset 只撤回匹配的尝试。"""

    async def read_answer_stream(self, guard: TaskReadGuard, round_number: int,
                                 cursor: str | None) -> AnswerStreamPage:
        """核同一来源 guard 并读取有界正文页，不复用旧允许结论。"""

    async def admit(self, run: TaskRun, *, message: TaskMessageCommit | None = None,
                    expected_control_version: str | None = None,
                    model_profile: ModelProfileSelection | None = None,
                    selected_task_ref: str | None = None) -> TaskRun:
        """重放优先于控制版本；消息、新任务和旧前台结束在同一事务提交。"""

    async def foreground(self, owner: TaskOwner, conversation_id: str) -> TaskForeground:
        """按原消息序号核前台并收束已证明被取代的旧待答；独立作业不参与。"""

    async def find_request(self, owner: TaskOwner, request_key: str) -> TaskRun | None:
        """重试先查询原受理身份，不重新生成历史快照或执行委托。"""

    async def message_binding(
        self, owner: TaskOwner, conversation_id: str, user_message_id: str, request_digest: str,
        idempotency_key_ref: str,
    ) -> tuple[str, int] | None:
        """按原用户消息精确查询新任务或补答的已受理轮，不读取结果正文。"""

    async def input_receipt(self, owner: TaskOwner, task_ref: str,
                            request_key: str) -> TaskInputReceipt | TaskContinuationReceipt | None:
        """读取归属匹配的用户操作回执，正文始终走独立授权读取。"""

    async def answer_input(
        self, owner: TaskOwner, task_ref: str, *, request_key: str, input_digest: str,
        expected_revision: int | None, round_number: int, question_step_ref: str | None, answer: str,
        now: datetime, new_round: ExecutionRound, message: TaskMessageCommit | None = None,
        selected_option_id: str | None = None, attachment_refs: tuple[str, ...] = (),
    ) -> TaskInputReceipt:
        """同事务重放或核原问题并提交消息、补答与新轮，重放优先于版本比较。"""

    async def round_snapshot_authorized(
        self, guard: TaskReadGuard, round_number: int,
    ) -> TaskRoundSnapshot:
        """在授权边界仍匹配的同一短读事务中读取指定轮次。"""

    async def read_round_authorized(
        self, guard: TaskReadGuard, round_number: int,
    ) -> tuple[TaskRun, TaskRoundSnapshot, TaskQuestionResponse | None]:
        """原子返回当前安全元数据与指定历史轮，避免拼接两个读取时点。"""

    async def round_metadata_authorized(self, guard: TaskReadGuard, round_number: int) -> TaskRun:
        """同一短事务核来源和原轮身份，只交付当前安全元数据，不读取答案或问题。"""

    async def inspect(self, owner: TaskOwner, task_ref: str) -> TaskRun:
        """只读取授权所需元数据，去除结果、问题和 pending 正文。"""

    async def history_rounds(self, owner: TaskOwner, task_ref: str, *,
                             before_round: int | None = None) -> TaskHistoryPage:
        """按轮次倒序返回本人任务的安全目录，不加载正文。"""

    async def history_events(
        self, owner: TaskOwner, task_ref: str, round_number: int, *,
        before_sequence: int | None = None, after_sequence: int | None = None,
    ) -> TaskHistoryEvents:
        """按序号分页返回指定轮次的安全执行事实，不解析原始模型账本。"""

    async def inspect_progress(
        self, owner: TaskOwner, task_ref: str, *, include_events: bool = True,
    ) -> tuple[TaskProgressSnapshot, tuple[TaskProgressEvent, ...]]:
        """同一短事务读取本人安全元数据，按需附带当前轮有界事件；不读取派生正文或步骤输入结果。"""

    async def inspect_sources(
        self, owner: TaskOwner, task_ref: str, *, through_round: int | None = None,
    ) -> tuple[TaskRun, tuple[TaskSourceBinding, ...]]:
        """同一短读事务取得无正文元数据和截至指定轮的来源；续问保留此前依赖，排除后续轮。"""

    async def get(self, owner: TaskOwner, task_ref: str, *, expected_revision: int | None = None) -> TaskRun:
        """返回当前 owner 的完整任务；调用方必须先核资料权限。"""

    async def read_authorized(self, guard: TaskReadGuard) -> TaskRun:
        """授权后在同一读事务内复核边界并读取任务正文。"""

    async def list(self, owner: TaskOwner, limit: int = 50, *,
                   conversation_id: str | None = None, before_task_ref: str | None = None,
                   active_only: bool = False) -> tuple[TaskRun, ...]:
        """返回稳定创建时刻游标的 owner 有界任务页，不含派生结果正文。"""

    async def conversation_candidates(self, owner: TaskOwner, conversation_id: str) -> tuple[TaskRun, ...]:
        """读取原会话关联任务的安全元数据，供软删除提交后终止本机等待。"""

    async def recent_standalone_inputs(
        self, owner: TaskOwner, conversation_id: str, *, limit: int,
    ) -> tuple[TaskAttachmentInput, ...]:
        """按创建时刻读取独立提交的短窗，只投影原选件。"""

    async def history_candidates(
        self, owner: TaskOwner, conversation_id: str, *, limit: int,
        excluded_rounds: tuple[tuple[str, int], ...] = (),
    ) -> tuple[TaskRun, ...]:
        """按当前轮内容更新时间读取有界历史候选，先排除已代表轮次，不加载结果或问题正文。"""

    async def bindings(self, owner: TaskOwner, task_ref: str) -> tuple[TaskSourceBinding, ...]:
        """独立读取来源授权依赖，不能先加载 observation 正文再抽取。"""

    async def steps(
        self, owner: TaskOwner, task_ref: str, *, expected_revision: int | None = None,
    ) -> tuple[TaskStep, ...]:
        """按 sequence 读取原步骤；调用方须先核全部来源依赖。"""

    async def steps_authorized(self, guard: TaskReadGuard) -> tuple[TaskStep, ...]:
        """授权后在同一读事务内复核来源边界并读取步骤日志。"""

    async def result_card_metadata_authorized(
        self, guard: TaskReadGuard, result_refs: tuple[str, ...],
    ) -> dict[str, dict[str, JsonValue]]:
        """一次读取已采用结果的名称、状态和数量，不读取供应商数据。"""

    async def find_tool_result(self, owner: TaskOwner, conversation_id: str,
                               result_ref: str) -> ToolResultLocation:
        """只定位本人原会话内已采用结果的安全元数据，不加载输入或结果正文。"""

    async def tool_result_authorized(self, guard: TaskReadGuard, step_ref: str) -> TaskStep:
        """按已经核权的原轮 guard 读取一个已采用步骤；不能跨轮或读取迟到结果。"""

    async def citation_bindings_authorized(
        self, guard: TaskReadGuard, step_refs: tuple[str, ...],
    ) -> dict[str, tuple[TaskSourceBinding, ...]]:
        """批量读取引用原步骤的来源身份，不加载模型响应或观察正文。"""

    async def record_recovery(
        self, owner: TaskOwner, task_ref: str, *, expected_revision: int, claim_ref: str | None,
        now: datetime, reason: str, attempt: int, parent_step_ref: str | None = None,
    ) -> tuple[TaskRun, TaskStep]:
        """只更新安全恢复事实并追加原步骤日志，返回元数据，不读取或替换历史正文。"""

    async def renew_execution(
        self, owner: TaskOwner, task_ref: str, *, expected_revision: int, claim_ref: str,
        now: datetime, reason: str | None,
    ) -> TaskRun:
        """在原有效租约和轮次内续租，仅更新安全标量并返回元数据。"""

    async def claim(
        self, owner: TaskOwner, task_ref: str, *, expected_revision: int,
        claim_ref: str, now: datetime, lease_expires_at: datetime,
    ) -> TaskRun:
        """以 CAS 取得 queued 任务执行权并增加 revision，拒绝已有活跃 claim。"""

    async def save(
        self, run: TaskRun, *, expected_revision: int, claim_ref: str | None,
        step: TaskStep | None = None,
    ) -> TaskRun:
        """同事务更新任务及一个步骤；复核旧 revision/claim 后使 revision 增加一。"""

    async def control(
        self, owner: TaskOwner, task_ref: str, *, expected_revision: int,
        action: TaskControlAction, now: datetime, new_round: ExecutionRound | None = None,
        reason: str | None = None,
        continuation_receipt: TaskContinuationReceipt | None = None,
        web_local_only: tuple[str, int] | None = None,
    ) -> TaskRun:
        """取消、撤权或等待均受 CAS 约束；只有显式继续在此创建新轮。"""

    async def recover(self, owner: TaskOwner, task_ref: str, *, now: datetime) -> TaskRun:
        """回收过期租约或暂停截止已耗尽的排队任务；保留原轮截止与消耗，仅返回授权前元数据。"""

    async def advance_upload_question(
        self, owner: TaskOwner, task_ref: str, *, expected_revision: int, now: datetime, outcome: UploadQuestionState,
    ) -> TaskRun:
        """在原会话和等待修订下更新等待原因、启动执行轮或记录失败。"""

    async def recovery_candidates(
        self, *, now: datetime, limit: int = 100, after_ref: str | None = None,
    ) -> tuple[TaskRun, ...]:
        """枚举可调度的 queued 或过期 claim 元数据，不返回任何结果正文。"""


@dataclass(frozen=True, slots=True)
class TaskToolAccess:
    """一次身份核验得到的工具叶权限和业务 Scope，不包含凭据，也不扩大原轮上限。"""

    tool_refs: frozenset[str] = frozenset()
    scope_refs: frozenset[str] = frozenset()
    permission_epoch: str | None = None

    @classmethod
    def from_context(cls, context: TrustedContext) -> "TaskToolAccess":
        """只保留本次可信身份核验返回的授权集合。"""
        return cls(frozenset(context.visible_tool_refs), frozenset(context.effective_scope.scope_refs),
                   context.permission_epoch)

    def covers(self, previous: "TaskToolAccess") -> bool:
        """判断当前工具叶权限与业务 Scope 是否都包含上次核验的集合。"""
        return previous.tool_refs <= self.tool_refs and previous.scope_refs <= self.scope_refs


class TaskAuthorizationPort(Protocol):
    """从任务非秘密身份引用重建当前权限；每次读正文和提交前都重新检查。"""

    async def authorize(
        self, run: TaskRun, *, source_bindings: tuple[TaskSourceBinding, ...] = (),
    ) -> TaskToolAccess | None:
        """核验当前身份与来源。返回本次可用的工具叶权限及 Scope，未返回集合时按空授权处理。"""


class TaskRoundAdmissionPort(Protocol):
    """明确受理时冻结独立执行身份；与任务或新轮一起提交，不发布孤立委托。"""

    async def prepare_round(self, run: TaskRun) -> ExecutionRound:
        """只有当前前台认证可受理新轮，自动恢复不得调用此入口。"""


class TaskUploadObservationPort(Protocol):
    """上传提问等待资料时的短观察能力；独立于普通任务轮次受理。"""

    async def observe_uploads(self, run: TaskRun) -> UploadQuestionState:
        """在短观察内读取原账户与目标来源的持久状态，不领取模型执行权。"""


class TaskAnswerValidatorPort(Protocol):
    """可注入的事实/数值核对；不能要求答案照固定原文片段拼接。"""

    async def validate(self, answer: TaskAnswer, observations: tuple[TaskObservation, ...]) -> tuple[str, ...]:
        """返回有限稳定修正原因；空 tuple 表示结构、引用及可复核数值通过。"""


@dataclass(frozen=True, slots=True)
class TaskToolContext:
    """保存本轮工具调用的截止时间、可选来源和已有观察。

    任务按工具类型补充上下文。独立任务可以没有会话或消息标识，
    但 knowledge.search 发起检索前必须同时取得两个有效标识。
    执行身份由宿主提供，模型不能指定身份或延长本轮时限。
    """

    task_ref: str
    step_ref: str
    owner: TaskOwner
    source_scope: tuple[str, ...]
    deadline_at: datetime
    observations: tuple[TaskObservation, ...] = ()
    conversation_id: str | None = None
    attachments: AttachmentSelection = AttachmentSelection()
    user_message_id: str | None = None
    knowledge_scope: dict[str, JsonValue] | None = None
    space_ref: str | None = None
    origin: TaskOrigin = TaskOrigin(None, None, None)
    plugin_tools: tuple[str, ...] = ()
    web: WebSearchBatch | None = None
    execution_identity: TaskExecutionIdentity | None = None


class TaskToolPort(Protocol):
    """只读业务能力，沿用原执行轮预算与来源范围。"""

    @property
    def definition(self) -> ToolSpec:
        """返回真实能力的参数合同和说明，read_only 必须为 True。"""

    async def execute(self, arguments: dict[str, JsonValue], context: TaskToolContext) -> TaskObservation:
        """执行已校验参数并返回来源观察，不能写业务状态或自行提交任务。"""
