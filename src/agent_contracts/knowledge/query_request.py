"""知识检索的请求、路由、资源预算与已校验执行计划合同。"""

from __future__ import annotations

import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from types import MappingProxyType

from agent_contracts.knowledge._validation import _digest, _reference, _require_digest, _uint64, _utc
from agent_contracts.knowledge.context import (
    CurrentUserAccessSnapshotV1,
    KnowledgeCallerDeadlineV1,
    KnowledgeScopeV1,
    _EphemeralKnowledgeValue,
    _scope_object,
    _snapshot_object,
)
from agent_contracts.knowledge.primitives import (
    KnowledgeContractError,
    require_scalar_unicode_v1,
    require_uuidv7_v1,
)

MAX_SELECTED_SOURCE_REFS_V1 = 50
KNOWLEDGE_METADATA_DEADLINE_MS_V1 = 3_000

KNOWLEDGE_QUERY_RESOURCE_POLICY_V1: Mapping[str, int] = MappingProxyType(
    {
        "global_concurrency": 4,
        "space_concurrency": 2,
        "queue_capacity": 16,
        "queue_wait_milliseconds": 1000,
        "total_deadline_milliseconds": 10_000,
        "plan_preflight_milliseconds": 500,
        "retrieval_milliseconds": 8_000,
        "relations_acl_content_milliseconds": 1000,
        "packing_milliseconds": 500,
    }
)

@dataclass(frozen=True, slots=True, repr=False)
class KnowledgeQueryRequest(_EphemeralKnowledgeValue):
    """调用方提交的一次知识检索请求；所选空间和文件只收窄范围，不授予权限。

    字段:
        request_ref（str）表示本次调用唯一 UUIDv7。
        conversation_id（str）是必填的会话标识。应用负责核实会话，离线评测使用临时标识。
        user_message_id（str）是必填的原用户消息标识。独立任务使用原请求的关联标识，
            离线评测使用临时标识。仅凭此字段无法断定聊天记录中存在对应消息。
        query_text（str）表示本次完整检索文本，可由模型按目标组织；DTO 仅规范化为 NFC，不裁剪或截断。
        knowledge_scope（KnowledgeScopeV1）表示服务端为本次调用确定的不可变范围。
        current_user_access_snapshot（CurrentUserAccessSnapshotV1）表示本次新取得的成员访问快照。
        caller_deadline（KnowledgeCallerDeadlineV1）表示原应用调用的双时钟截止。
        expected_space_ref（str | None）表示已验证选择的空间一致性约束，不授予访问权。
        source_refs（tuple[str, ...]）表示已验证且排序去重的来源过滤，最多 50 份。
        expected_knowledge_version_ref（str | None）表示已选知识版本的一致性约束，不提供历史版本选择。
        material_refs_filter（tuple[str, ...]）表示文档目录已冻结的完整材料范围，只收窄候选，不授予读取权限。
        schema_version（int）固定为 1。
    """

    request_ref: str
    conversation_id: str
    user_message_id: str
    query_text: str
    knowledge_scope: KnowledgeScopeV1
    current_user_access_snapshot: CurrentUserAccessSnapshotV1
    caller_deadline: KnowledgeCallerDeadlineV1
    schema_version: int = 1
    expected_space_ref: str | None = None
    source_refs: tuple[str, ...] = ()
    expected_knowledge_version_ref: str | None = None
    material_refs_filter: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        """校验请求字段和两个关联标识的格式。调用方另行核验身份、会话归属和资料范围。"""
        require_uuidv7_v1(self.request_ref, field_name="request_ref")
        _reference(self.conversation_id, "conversation_id")
        _reference(self.user_message_id, "user_message_id")
        if type(self.schema_version) is not int or self.schema_version != 1:
            raise KnowledgeContractError("knowledge_query_schema_invalid")
        if (
            type(self.knowledge_scope) is not KnowledgeScopeV1
            or type(self.current_user_access_snapshot) is not CurrentUserAccessSnapshotV1
            or type(self.caller_deadline) is not KnowledgeCallerDeadlineV1
        ):
            raise KnowledgeContractError("knowledge_query_input_invalid")
        if not isinstance(self.query_text, str) or not self.query_text.strip():
            raise KnowledgeContractError("knowledge_query_text_invalid")
        require_scalar_unicode_v1(self.query_text, field_name="query_text")
        object.__setattr__(self, "query_text", unicodedata.normalize("NFC", self.query_text))
        if self.expected_space_ref is not None:
            require_uuidv7_v1(self.expected_space_ref, field_name="expected_space_ref")
        if self.expected_knowledge_version_ref is not None:
            require_uuidv7_v1(self.expected_knowledge_version_ref, field_name="expected_knowledge_version_ref")
        _require_source_selection(self.source_refs)
        _require_material_filter(self.material_refs_filter)

    @property
    def request_digest(self) -> str:
        """由同一次请求的全部固定字段计算身份，不公开或持久化快照正文。

        返回:
            str: 包含问题、范围、完整当前快照及原应用双时钟截止的规范摘要。
        """
        snapshot = _snapshot_object(self.current_user_access_snapshot)
        snapshot["canonical_digest"] = self.current_user_access_snapshot.canonical_digest
        return _digest(
            {
                "schema_version": self.schema_version,
                "request_ref": self.request_ref,
                "conversation_id": self.conversation_id,
                "user_message_id": self.user_message_id,
                "query_text": self.query_text,
                "knowledge_scope": _scope_object(self.knowledge_scope),
                "expected_space_ref": self.expected_space_ref,
                "source_refs": self.source_refs,
                **(
                    {}
                    if self.expected_knowledge_version_ref is None
                    else {
                        "expected_knowledge_version_ref": self.expected_knowledge_version_ref,
                    }
                ),
                **({} if not self.material_refs_filter else {"material_refs_filter": self.material_refs_filter}),
                "current_user_access_snapshot": snapshot,
                "caller_deadline": {
                    "expires_at": _utc(self.caller_deadline.expires_at),
                    "deadline_boottime_ns": str(self.caller_deadline.deadline_boottime_ns),
                },
            }
        )

class KnowledgeQueryRoute(StrEnum):
    """服务端唯一选择的精确标识或混合检索路由，不允许失败后切换。"""

    EXACT_IDENTIFIER = "exact_identifier"
    HYBRID = "hybrid"
    DOCUMENT_SCOPE = "document_scope"

@dataclass(frozen=True, slots=True)
class KnowledgeQueryBudgetsV1:
    """合同四阶段预算只能按原调用剩余时间收紧，不接受用户调大。

    字段:
        plan_preflight_milliseconds（int）表示计划与预检上限，最多 500 毫秒。
        retrieval_milliseconds（int）表示包含查询向量计算的检索上限，最多 8,000 毫秒。
        relations_acl_content_milliseconds（int）表示完整元数据、授权及正文上限，最多 1000 毫秒。
        packing_milliseconds（int）表示装包上限，最多 500 毫秒。
    """

    plan_preflight_milliseconds: int = KNOWLEDGE_QUERY_RESOURCE_POLICY_V1["plan_preflight_milliseconds"]
    retrieval_milliseconds: int = KNOWLEDGE_QUERY_RESOURCE_POLICY_V1["retrieval_milliseconds"]
    relations_acl_content_milliseconds: int = KNOWLEDGE_QUERY_RESOURCE_POLICY_V1["relations_acl_content_milliseconds"]
    packing_milliseconds: int = KNOWLEDGE_QUERY_RESOURCE_POLICY_V1["packing_milliseconds"]

    def __post_init__(self) -> None:
        """拒绝负数、布尔值和阶段预算扩大，零值表示已经没有该阶段预算。"""
        for name in self.__dataclass_fields__:
            maximum = KNOWLEDGE_QUERY_RESOURCE_POLICY_V1[name]
            value = getattr(self, name)
            if type(value) is not int or not 0 <= value <= maximum:
                raise KnowledgeContractError("knowledge_query_budget_invalid")

@dataclass(frozen=True, slots=True, repr=False)
class KnowledgeQueryPlan(_EphemeralKnowledgeValue):
    """同一次查询实际使用的完整不可变计划；未形成计划的失败结果不得构造占位实例。

    字段:
        request_digest（str）表示完整规范请求摘要。
        query_text（str）表示本次完整的 NFC 规范化检索文本，可按原目标组织，不截断，也不假定逐字等于用户消息原文。
        knowledge_scope（KnowledgeScopeV1）表示应用依据本次已验证消息选项或会话默认值确定的不可变请求范围，不假定已经持久化在会话中。
        user_access_snapshot_digest（str）表示查询开始时实际核对的快照摘要。
        space_ref（str）表示从范围唯一解析出的 UUIDv7 空间。
        access_revision（int）表示同事务读取的空间访问版本。
        route（KnowledgeQueryRoute）表示本次唯一检索路由。
        identifier_values（tuple[str, ...]）表示精确路由的唯一规范标识；混合路由为空。
        effective_time（datetime）表示计划形成时 PostgreSQL 事务内的 UTC 时间。
        knowledge_version_ref（str）表示同一空间当时启用的知识版本。
        freshness_snapshot_ref（str）表示该版本绑定的资料时效快照。
        budgets（KnowledgeQueryBudgetsV1）表示从固定上限收紧的阶段预算。
        deadline_boottime_ns（int）表示原调用截止和接收后 3 秒的较早值。
        schema_version（int）固定为 1。
        query_plan_digest（str）由固定规范映射排除自身后计算，空材料过滤不写入该映射，不接收外部指定值。
        source_refs（tuple[str, ...]）表示同原请求的来源过滤，空集合仍进入计划摘要。
        material_refs_filter（tuple[str, ...]）表示同原请求绑定的可检索材料闭集；空值保留原查询范围。
    """

    request_digest: str
    query_text: str
    knowledge_scope: KnowledgeScopeV1
    user_access_snapshot_digest: str
    space_ref: str
    access_revision: int
    route: KnowledgeQueryRoute
    identifier_values: tuple[str, ...]
    effective_time: datetime
    knowledge_version_ref: str
    freshness_snapshot_ref: str
    budgets: KnowledgeQueryBudgetsV1
    deadline_boottime_ns: int
    schema_version: int = 1
    query_plan_digest: str = field(init=False)
    source_refs: tuple[str, ...] = ()
    material_refs_filter: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        """拒绝不完整计划与路由矛盾，不从缺失字段生成默认空间或哨兵身份。"""
        if type(self.schema_version) is not int or self.schema_version != 1:
            raise KnowledgeContractError("knowledge_query_plan_schema_invalid")
        for value in (self.request_digest, self.user_access_snapshot_digest):
            _require_digest(value)
        for name in ("space_ref", "knowledge_version_ref", "freshness_snapshot_ref"):
            require_uuidv7_v1(getattr(self, name), field_name=name)
        if type(self.knowledge_scope) is not KnowledgeScopeV1 or type(self.budgets) is not KnowledgeQueryBudgetsV1:
            raise KnowledgeContractError("knowledge_query_plan_input_invalid")
        _uint64(self.access_revision, "access_revision", minimum=1)
        _uint64(self.deadline_boottime_ns, "deadline_boottime_ns", minimum=1)
        _utc(self.effective_time)
        if not isinstance(self.query_text, str) or not self.query_text.strip():
            raise KnowledgeContractError("knowledge_query_plan_text_invalid")
        require_scalar_unicode_v1(self.query_text, field_name="query_text")
        if unicodedata.normalize("NFC", self.query_text) != self.query_text:
            raise KnowledgeContractError("knowledge_query_plan_text_not_canonical")
        if type(self.route) is not KnowledgeQueryRoute or type(self.identifier_values) is not tuple:
            raise KnowledgeContractError("knowledge_query_plan_route_invalid")
        expected_count = 1 if self.route is KnowledgeQueryRoute.EXACT_IDENTIFIER else 0
        if len(self.identifier_values) != expected_count:
            raise KnowledgeContractError("knowledge_query_plan_route_invalid")
        for identifier in self.identifier_values:
            _reference(identifier, "identifier_value")
        _require_source_selection(self.source_refs)
        _require_material_filter(self.material_refs_filter)
        object.__setattr__(self, "query_plan_digest", _digest(_plan_object(self)))

    def verify_request(self, request: KnowledgeQueryRequest) -> None:
        """核对同一次请求及原截止；此处不复用查询授权，也不延长成员访问快照时效。

        参数:
            request（KnowledgeQueryRequest）表示执行者保留的原始调用对象。
        """
        if (
            self.request_digest != request.request_digest
            or self.query_text != request.query_text
            or self.knowledge_scope is not request.knowledge_scope
            or self.source_refs != request.source_refs
            or self.material_refs_filter != request.material_refs_filter
            or (request.expected_space_ref is not None and self.space_ref != request.expected_space_ref)
            or (
                request.expected_knowledge_version_ref is not None
                and self.knowledge_version_ref != request.expected_knowledge_version_ref
            )
            or self.user_access_snapshot_digest != request.current_user_access_snapshot.canonical_digest
            or self.deadline_boottime_ns > request.caller_deadline.deadline_boottime_ns
            or _digest(_plan_object(self)) != self.query_plan_digest
        ):
            raise KnowledgeContractError("knowledge_query_plan_request_mismatch")

def _plan_object(plan: KnowledgeQueryPlan) -> dict[str, object]:
    """为同一计划摘要投影固定字段与预算，不创建公开计划序列化入口。"""
    return {
        "schema_version": plan.schema_version,
        "request_digest": plan.request_digest,
        "query_text": plan.query_text,
        "knowledge_scope": _scope_object(plan.knowledge_scope),
        "user_access_snapshot_digest": plan.user_access_snapshot_digest,
        "space_ref": plan.space_ref,
        "access_revision": str(plan.access_revision),
        "route": plan.route.value,
        "identifier_values": plan.identifier_values,
        "source_refs": plan.source_refs,
        **({} if not plan.material_refs_filter else {"material_refs_filter": plan.material_refs_filter}),
        "effective_time": _utc(plan.effective_time),
        "knowledge_version_ref": plan.knowledge_version_ref,
        "freshness_snapshot_ref": plan.freshness_snapshot_ref,
        "budgets": {
            "plan_preflight_milliseconds": plan.budgets.plan_preflight_milliseconds,
            "retrieval_milliseconds": plan.budgets.retrieval_milliseconds,
            "relations_acl_content_milliseconds": plan.budgets.relations_acl_content_milliseconds,
            "packing_milliseconds": plan.budgets.packing_milliseconds,
        },
        "deadline_boottime_ns": str(plan.deadline_boottime_ns),
    }

def _require_source_selection(references: tuple[str, ...]) -> None:
    """文件选择至多 50 份，只接受规范、排序且去重的来源引用。"""
    if type(references) is not tuple or len(references) > MAX_SELECTED_SOURCE_REFS_V1:
        raise KnowledgeContractError("knowledge_source_selection_invalid")
    for reference in references:
        require_uuidv7_v1(reference, field_name="source_ref")
    if tuple(sorted(set(references))) != references:
        raise KnowledgeContractError("knowledge_source_selection_invalid")

def _require_material_filter(references: tuple[str, ...]) -> None:
    """完整文档可能跨多个材料页，内部闭集只接受排序去重 UUID，不借用检索 topK 限制。"""
    if type(references) is not tuple:
        raise KnowledgeContractError("knowledge_material_filter_invalid")
    for reference in references:
        require_uuidv7_v1(reference, field_name="material_ref_filter")
    if tuple(sorted(set(references))) != references:
        raise KnowledgeContractError("knowledge_material_filter_invalid")
