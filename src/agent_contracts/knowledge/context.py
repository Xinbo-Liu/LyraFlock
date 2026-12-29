"""知识请求范围、当前访问快照与调用截止等进程内上下文合同。"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Literal, NoReturn, SupportsIndex

from agent_contracts.knowledge._validation import _digest, _reference, _reference_tuple, _uint64, _utc
from agent_contracts.knowledge.primitives import (
    KnowledgeContractError,
    KnowledgeReadUnavailable,
    canonical_json_bytes_v1,
    decode_canonical_json_object_v1,
)
from agent_contracts.knowledge.purpose import require_knowledge_use_context_v1


class KnowledgeAudienceKind(StrEnum):
    """单次知识请求只选择一个组织私有或平台公共范围。"""

    ORGANIZATION_PRIVATE = "organization_private"
    PLATFORM_PUBLIC = "platform_public"


# 由认证入口从当前角色授予；资料请求和 ACL 内容不能自行赋予这些能力。
KNOWLEDGE_ORGANIZATION_ADMIN_SCOPE_V1 = "knowledge.organization.admin"
KNOWLEDGE_PLATFORM_ADMIN_SCOPE_V1 = "knowledge.platform.admin"


def knowledge_scope_managed_v1(
    scope: KnowledgeScopeV1, organization_context_ref: str, effective_scope_refs: Collection[str],
) -> bool:
    """平台管理员管理全部空间，组织管理员只管理本组织私有空间。"""
    return KNOWLEDGE_PLATFORM_ADMIN_SCOPE_V1 in effective_scope_refs or (
        KNOWLEDGE_ORGANIZATION_ADMIN_SCOPE_V1 in effective_scope_refs
        and scope.audience_kind is KnowledgeAudienceKind.ORGANIZATION_PRIVATE
        and scope.organization_context_ref == organization_context_ref
    )


def knowledge_scope_accessible_v1(
    scope: KnowledgeScopeV1, organization_context_ref: str, effective_scope_refs: Collection[str],
) -> bool:
    """核对空间边界；进入空间后仍需核资料状态、使用条件和具体读取许可。"""
    return scope.organization_context_ref in (None, organization_context_ref) or (
        KNOWLEDGE_PLATFORM_ADMIN_SCOPE_V1 in effective_scope_refs
    )


@dataclass(frozen=True, slots=True)
class KnowledgeScopeV1:
    """由服务端身份和本次选择确定的空间解析输入，不保存授权结论。

    字段:
        audience_kind（KnowledgeAudienceKind）表示唯一选择的私有或公共受众。
        organization_context_ref（str | None）表示私有空间实际归属的组织，公共范围固定为空。
        schema_version（int）固定为 1，未知版本不能解释为普通聊天。
        use_context（str）表示显式用途身份，完整参与范围绑定；产品支持范围由受信装配核验。
    """

    audience_kind: KnowledgeAudienceKind
    organization_context_ref: str | None
    schema_version: int = 1
    use_context: str = field(kw_only=True)

    def __post_init__(self) -> None:
        """校验完整范围，拒绝公共组织值、私有空值和未知固定字段。"""
        if type(self.schema_version) is not int or self.schema_version != 1:
            raise KnowledgeContractError("knowledge_scope_schema_invalid")
        if type(self.audience_kind) is not KnowledgeAudienceKind:
            raise KnowledgeContractError("knowledge_scope_invalid")
        require_knowledge_use_context_v1(self.use_context)
        if self.audience_kind is KnowledgeAudienceKind.ORGANIZATION_PRIVATE:
            _reference(self.organization_context_ref, "organization_context_ref")
        elif self.organization_context_ref is not None:
            raise KnowledgeContractError("public_knowledge_scope_has_organization")

    def canonical_bytes(self) -> bytes:
        """编码可持久化的实际知识范围，显式保留公共组织空值。

        返回:
            bytes: 唯一 RFC 8785 范围对象，不含空间、版本或准入状态。
        """
        return canonical_json_bytes_v1(_scope_object(self))

    @classmethod
    def from_canonical_bytes(cls, raw: bytes) -> KnowledgeScopeV1:
        """只解码已有会话内的完整规范范围，不能修补未知字段或非规范字节。

        参数:
            raw（bytes）表示存储范围的完整 UTF-8 字节；普通会话空值由仓储处理。

        返回:
            KnowledgeScopeV1: 与原始字节逐字对应的不可变范围。
        """
        value = decode_canonical_json_object_v1(raw, field_name="knowledge_scope")
        if set(value) != {"schema_version", "audience_kind", "organization_context_ref", "use_context"}:
            raise KnowledgeContractError("knowledge_scope_fields_invalid")
        if type(value["schema_version"]) is not int or value["schema_version"] != 1:
            raise KnowledgeContractError("knowledge_scope_schema_invalid")
        if not isinstance(value["audience_kind"], str):
            raise KnowledgeContractError("knowledge_scope_invalid")
        use_context = require_knowledge_use_context_v1(value["use_context"])
        organization = value["organization_context_ref"]
        if organization is not None and not isinstance(organization, str):
            raise KnowledgeContractError("knowledge_scope_organization_invalid")
        try:
            audience = KnowledgeAudienceKind(value["audience_kind"])
        except ValueError as error:
            raise KnowledgeContractError("knowledge_scope_audience_invalid") from error
        return cls(audience_kind=audience, organization_context_ref=organization, use_context=use_context)

class _EphemeralKnowledgeValue:
    """禁止进程内成员访问快照和执行请求进入 pickle；子类不生成字段式 repr。"""

    __slots__ = ()

    def __reduce_ex__(self, protocol: SupportsIndex) -> NoReturn:
        """拒绝把一次执行的敏感关联对象编码为可复用持久对象。

        参数:
            protocol（SupportsIndex）表示 pickle 请求的协议版本，任何版本均拒绝。
        """
        raise TypeError("ephemeral_knowledge_value_is_not_serializable")

@dataclass(frozen=True, slots=True, repr=False)
class CurrentUserAccessSnapshotV1(_EphemeralKnowledgeValue):
    """从服务端当前身份与权限事实产生的短期快照，本对象本身不证明身份或材料授权有效。

    字段:
        identity_source（Literal["workbench"]）表示实际认证来源。
        user_account_ref（str）表示认证源提供的稳定成员引用；工作台采用账户引用。
        organization_context_ref（str）表示当前身份的组织，公共范围也不清空此值。
        department_refs（tuple[str, ...]）表示规范 UTF-8 排序去重的部门引用。
        position_refs（tuple[str, ...]）表示同规则的岗位引用。
        effective_scope_refs（tuple[str, ...]）表示本次请求已裁决的有效范围。
        auth_session_ref（str）表示当前授权通道的非秘密引用：前台会话、原任务委托或已受理评测操作。
        created_at（datetime）表示适配器本次读取当前权限事实的 UTC 时间。
        expires_at（datetime）由对应身份读取器限定有效期，DTO 要求晚于创建且不超过创建后 60 秒。
        canonical_digest（str）由完整字段规范字节计算，不能由调用者指定。
    """

    user_account_ref: str
    organization_context_ref: str
    department_refs: tuple[str, ...]
    position_refs: tuple[str, ...]
    effective_scope_refs: tuple[str, ...]
    auth_session_ref: str
    created_at: datetime
    expires_at: datetime
    identity_source: Literal["workbench"] = field(kw_only=True)
    canonical_digest: str = field(init=False)

    def __post_init__(self) -> None:
        """拒绝可变数组、引用和时间错误，形成包含完整空数组的快照摘要。"""
        identity_source: object = self.identity_source
        if type(identity_source) is not str or identity_source not in {"workbench"}:
            raise KnowledgeContractError("identity_source_invalid")
        for name in ("user_account_ref", "organization_context_ref"):
            _reference(getattr(self, name), name)
        _reference(self.auth_session_ref, "auth_session_ref")
        for name in ("department_refs", "position_refs", "effective_scope_refs"):
            _reference_tuple(getattr(self, name), name)
        _utc(self.created_at)
        _utc(self.expires_at)
        if not self.created_at < self.expires_at <= self.created_at + timedelta(seconds=60):
            raise KnowledgeContractError("user_access_snapshot_time_invalid")
        object.__setattr__(self, "canonical_digest", _digest(_snapshot_object(self)))

    def verify_at(self, now: datetime) -> None:
        """重算快照摘要与时效；会话、委托或评测操作的当前授权及材料策略仍由各自读取器核验。

        参数:
            now（datetime）表示当前读取边界重新取得的 UTC 时间。
        """
        _utc(now)
        if not self.created_at <= now < self.expires_at or _digest(_snapshot_object(self)) != self.canonical_digest:
            raise KnowledgeContractError("user_access_snapshot_unavailable")

    def has_same_subject_and_session(self, other: CurrentUserAccessSnapshotV1) -> bool:
        """比较两份快照的主体、权限范围与授权通道，不要求创建时间或摘要相同。

        参数:
            other（CurrentUserAccessSnapshotV1）表示待比较的另一份身份快照；时效与授权需调用方另行核验。

        返回:
            bool: 认证来源、成员、组织、部门、岗位、有效范围及通道引用逐项相同才为真；不表达授权允许。
        """
        return (type(other) is CurrentUserAccessSnapshotV1
                and _snapshot_subject_object(self) == _snapshot_subject_object(other))

    @property
    def subject_and_session_digest(self) -> str:
        """摘要绑定主体、权限范围和同一授权通道；不含快照时间，也不代替当前授权检查。"""
        return _digest(_snapshot_subject_object(self))

@dataclass(frozen=True, slots=True)
class KnowledgeCallerDeadlineV1:
    """调用方提供的 UTC 截止与宿主单调时钟截止，不创建或延长预算。

    字段:
        expires_at（datetime）表示服务端为原应用调用固定的 UTC 截止。
        deadline_boottime_ns（int）表示同次时钟采样绑定的单调截止，单位为纳秒。
    """

    expires_at: datetime
    deadline_boottime_ns: int

    def __post_init__(self) -> None:
        """构造时验证原截止格式；使用时按同次 UTC 与 BOOTTIME 观测核验。"""
        _utc(self.expires_at)
        _uint64(self.deadline_boottime_ns, "caller_deadline", minimum=1)

    def verify_at(self, now: datetime, boottime_ns: int) -> None:
        """无效时钟属于合同错误，原截止耗尽属于读取超时，不延长任何预算。"""
        _utc(now)
        _uint64(boottime_ns, "caller_clock")
        if now >= self.expires_at or boottime_ns >= self.deadline_boottime_ns:
            raise KnowledgeReadUnavailable(timed_out=True)

def _scope_object(scope: KnowledgeScopeV1) -> dict[str, object]:
    """只为范围持久化和规范摘要形成固定四字段投影。"""
    return {
        "schema_version": scope.schema_version,
        "audience_kind": scope.audience_kind.value,
        "organization_context_ref": scope.organization_context_ref,
        "use_context": scope.use_context,
    }

def _snapshot_object(snapshot: CurrentUserAccessSnapshotV1) -> dict[str, object]:
    """仅在当前栈为身份摘要投影快照，不形成外部序列化接口。"""
    return _snapshot_subject_object(snapshot) | {
        "created_at": _utc(snapshot.created_at),
        "expires_at": _utc(snapshot.expires_at),
    }

def _snapshot_subject_object(snapshot: CurrentUserAccessSnapshotV1) -> dict[str, object]:
    """主体比较与摘要共用同组字段，刷新快照不掩盖权限或授权通道变化。"""
    return {
        "identity_source": snapshot.identity_source,
        "user_account_ref": snapshot.user_account_ref,
        "organization_context_ref": snapshot.organization_context_ref,
        "department_refs": snapshot.department_refs,
        "position_refs": snapshot.position_refs,
        "effective_scope_refs": snapshot.effective_scope_refs,
        "auth_session_ref": snapshot.auth_session_ref,
    }
