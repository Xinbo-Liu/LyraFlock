"""应用 PostgreSQL 撤权维护的对象绑定与范围匹配；不接收路径、消息正文或授权开关。"""

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from agent_contracts.knowledge.primitives import KnowledgeContractError, require_uuidv7_v1

_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")


@dataclass(frozen=True, slots=True, repr=False)
class ApplicationKnowledgeDeletionBindingV1:
    """由组合根转换原访问变更或版本删除受理依据，应用定位对应的派生内容。

    访问变更按实际来源或材料绑定定位任务；版本删除按知识版本定位任务。维护清除任务答案、澄清、历史上下文与步骤正文，
    同时擦除关联消息和幂等回执中的派生投影；保留用户原文以及稳定消息引用。
    数据库按备份历史决定是否必须具备异机回读，应用不读取备份配置或自行放宽该条件。
    """

    space_ref: str
    obligation_ref: str
    governance_operation_ref: str
    trigger_object_kind: str
    trigger_object_ref: str
    target_kind: str
    target_ref: str
    effect_kind: str
    effect_ref: str
    effect_digest: str
    effect_revision: int
    effective_at: datetime
    change_object_kind: str
    change_object_ref: str
    schema_version: int = field(default=1, init=False)

    def __post_init__(self) -> None:
        """核对十五字段与原受理对象的关联；版本删除只接受 grounded_answer，修订归原版本。"""
        for name in ("space_ref", "obligation_ref", "governance_operation_ref", "trigger_object_ref",
                     "effect_ref", "change_object_ref"):
            require_uuidv7_v1(getattr(self, name), field_name=name)
        _require_digest(self.effect_digest)
        _require_utc(self.effective_at)
        if (
            self.target_kind not in {"cache", "grounded_answer"}
            or self.target_ref != self.trigger_object_ref or self.effect_kind != (
                "version_delete_accepted" if self.trigger_object_kind == "knowledge_version"
                else "committed_access_change"
            )
            or type(self.effect_revision) is not int or not 1 <= self.effect_revision <= 9_007_199_254_740_991
        ):
            raise KnowledgeContractError("application_deletion_binding_invalid")
        if self.trigger_object_kind == "space":
            valid = (self.space_ref == self.trigger_object_ref == self.change_object_ref
                     and self.change_object_kind == "space")
        elif self.trigger_object_kind == "source_lineage":
            valid = self.trigger_object_ref == self.change_object_ref and self.change_object_kind == "source"
        elif self.trigger_object_kind == "source_version":
            valid = self.change_object_kind == "source"
        elif self.trigger_object_kind == "operation":
            valid = (
                self.trigger_object_ref == self.governance_operation_ref
                and self.change_object_kind in {"material", "source"}
            )
        elif self.trigger_object_kind == "knowledge_version":
            valid = (
                self.target_kind == "grounded_answer" and self.effect_ref == self.governance_operation_ref
                and self.change_object_kind == "knowledge_version" and self.change_object_ref == self.trigger_object_ref
            )
        else:
            valid = False
        if not valid:
            raise KnowledgeContractError("application_deletion_binding_scope_invalid")

    def affects_material(self, *, space_ref: str, source_ref: str, source_version_ref: str, material_ref: str) -> bool:
        """用原生效对象匹配内部绑定；整份来源覆盖其所有版本，操作引用不充当内容引用。

        参数:
            space_ref（str）表示原知识绑定的空间。
            source_ref（str）表示原绑定的来源谱系。
            source_version_ref（str）表示原绑定的来源版本。
            material_ref（str）表示原绑定的具体材料。

        返回:
            bool: 本义务是否覆盖该完整材料身份；不代表当前成员的访问许可。
        """
        if space_ref != self.space_ref:
            return False
        return {
            "space": space_ref == self.trigger_object_ref,
            "source_lineage": source_ref == self.trigger_object_ref,
            "source_version": source_version_ref == self.trigger_object_ref,
            "operation": (
                source_ref == self.change_object_ref if self.change_object_kind == "source"
                else material_ref == self.change_object_ref
            ),
            "knowledge_version": False,
        }[self.trigger_object_kind]


def _require_digest(value: object) -> None:
    """拒绝空值、不同算法和非规范十六进制摘要。"""
    if not isinstance(value, str) or _DIGEST.fullmatch(value) is None:
        raise KnowledgeContractError("application_deletion_digest_invalid")


def _require_utc(value: object) -> datetime:
    """固定接受有时区 UTC，不自动为无时区或错误偏移的观测补时间。"""
    if not isinstance(value, datetime) or value.utcoffset() != timedelta(0):
        raise KnowledgeContractError("application_deletion_time_invalid")
    return value
