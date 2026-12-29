"""将服务端认证的有效权限限制在会话创建时授权的上限内。"""

from app.schemas.context import EffectiveScope, TrustedContext


def narrow_trusted_context_to_conversation_scope(
    context: TrustedContext,
    scope_ceiling_refs: tuple[str, ...] | None,
) -> TrustedContext:
    """把当前认证入口的有效 Scope 收窄到会话创建时的显式候选上限。

    参数:
        context（TrustedContext）表示本次请求由实际认证入口投影的可信上下文。
        scope_ceiling_refs（tuple[str, ...] | None）表示会话创建时显式 ``requested_scope`` 的规范闭集；
            ``None`` 表示创建请求未声明持久上限，空元组表示显式禁止任何候选 Scope。

    返回:
        TrustedContext: 未声明上限时返回原对象；否则返回有效 Scope 为“当前认证 Scope 与会话上限交集”
        的不可变副本，身份、组织、授权空间、工具可见闭集和权限版本保持不变。

    安全:
        会话上限只能缩小当前认证当前身份与授权状态，不能恢复已撤销 Scope，也不能因凭据换发或权限扩大而
        自动放宽创建时显式收窄的模型、RAG 与工具候选上下文。
    """

    if scope_ceiling_refs is None:
        return context
    effective_scopes = frozenset(context.effective_scope.scope_refs).intersection(scope_ceiling_refs)
    return context.model_copy(
        update={"effective_scope": EffectiveScope(scope_refs=sorted(effective_scopes))},
        deep=True,
    )
