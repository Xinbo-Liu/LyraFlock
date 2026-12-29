"""定义仅在同一会话内复用的结构化事实记录，不把它们提升为权威知识、全局事实或长期审计数据。

本模块定义当前会话内部可复用的结构化事实记录。事实只在同一 conversation 内生效，
不代表全局知识库、权威日历或长期审计事实。
"""

from dataclasses import asdict, dataclass, fields
from datetime import datetime


@dataclass(frozen=True)
class ConversationSessionFact:
    """当前会话内的结构化事实。

    字段:
        fact_key（str）表示同一会话内唯一的事实键，由应用层按事实类型生成。
        fact_kind（str）表示事实类别，例如 `holiday_date_correction`。
        fact_payload（dict[str, str]）表示已归一化的事实字段，不保存用户完整原文。
        source_text_hash（str）表示触发该事实的用户消息摘要，用于排查来源但不暴露原文。
        updated_at（datetime）表示事实最近更新时间。
    """

    fact_key: str
    fact_kind: str
    fact_payload: dict[str, str]
    source_text_hash: str
    updated_at: datetime

    def to_object(self) -> dict[str, object]:
        """为同一次消息的持久提交计划投影实际字段，不保存原始用户问题。"""
        return {**asdict(self), "updated_at": self.updated_at.isoformat()}

    @classmethod
    def from_object(cls, value: object) -> "ConversationSessionFact":
        """读取原提交计划中的结构化事实；字段和时间不能由恢复过程补造。"""
        if not isinstance(value, dict) or set(value) != {item.name for item in fields(cls)}:
            raise ValueError("会话事实字段不完整")
        if any(not isinstance(value[name], str) or not value[name]
               for name in ("fact_key", "fact_kind", "source_text_hash", "updated_at")):
            raise ValueError("会话事实身份非法")
        payload = value["fact_payload"]
        if not isinstance(payload, dict) or any(not isinstance(k, str) or not isinstance(v, str)
                                                for k, v in payload.items()):
            raise ValueError("会话事实内容非法")
        updated_at = datetime.fromisoformat(value["updated_at"])
        if updated_at.tzinfo is None:
            raise ValueError("会话事实时间缺少时区")
        return cls(value["fact_key"], value["fact_kind"], dict(payload), value["source_text_hash"], updated_at)
