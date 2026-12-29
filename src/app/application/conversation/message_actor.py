"""消息持久化只消费来源明确的 owner、幂等分区和 Scope，不制造认证会话。"""

from dataclasses import dataclass
from hashlib import sha256

from app.schemas.context import TrustedContext


@dataclass(frozen=True, slots=True)
class MessageActor:
    """由真实 HTTP 认证或已受理操作权威投影的最小消息身份；自身不授予执行权。"""

    authorization_space_ref: str
    idempotency_scope_ref: str
    scope_refs: tuple[str, ...]
    account_rate_key: str

    def __post_init__(self) -> None:
        """身份、幂等分区和限流主体必须明确，权限只接受规范闭集。"""
        if any(not isinstance(value, str) or not value for value in (
            self.authorization_space_ref, self.idempotency_scope_ref, self.account_rate_key,
        )):
            raise ValueError("消息身份需要明确 owner 与幂等分区")
        if (type(self.scope_refs) is not tuple
                or any(not isinstance(value, str) or not value for value in self.scope_refs)
                or self.scope_refs != tuple(sorted(set(self.scope_refs)))):
            raise ValueError("消息 Scope 必须是规范有序闭集")


def http_message_actor(context: TrustedContext) -> MessageActor:
    """按已认证的稳定 owner 划分 HTTP 消息幂等；凭据换发不改变原请求归属。"""
    if not isinstance(context, TrustedContext):
        raise TypeError("HTTP 消息需要真实 TrustedContext 投影")
    # 账号引用由平台分配。换登录会话、调岗或从协作分支发送时不再产生额外额度。
    account = sha256(context.identity.principal_id.encode()).hexdigest()
    return MessageActor(context.authorization_space_ref, context.authorization_space_ref,
                        tuple(sorted(context.effective_scope.scope_refs)), "workbench_account:" + account)
