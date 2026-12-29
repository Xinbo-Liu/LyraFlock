"""后台采用结果前核对原受理主体；认证事实仍由各入口自己的身份源提供。"""

from typing import Protocol

from knowledge_base.domain.governance.management_access_context import ManagementAccessContextV1


class OperationAuthorityUnavailable(RuntimeError):
    """当前身份读取或共享权限核验暂不可用；不作为确定失权或授权通过。"""

    def __init__(self) -> None:
        super().__init__("operation_authority_unavailable")


class OperationAuthorityRevoked(RuntimeError):
    """原主体停用、分区变化或当前职责不足；与身份源暂不可用分开处理。"""

    def __init__(self) -> None:
        super().__init__("operation_actor_unavailable")


class OperationAuthorityGuardPortV1(Protocol):
    """共享导入与构建只请求核验原操作，不选择账号、组织或管理员。"""

    async def verify(self, operation_ref: str) -> None:
        """确定失权抛出 Revoked，读取或核验故障抛出 Unavailable；均不允许采用结果。"""
        ...


class OperationAuthorityProbePortV1(Protocol):
    """宿主认证适配器接收原操作与数据库摘要，不接受客户端自报身份。"""

    async def resolve(self, *, operation_ref: str, request_digest: str) -> ManagementAccessContextV1 | None:
        """交付原主体的当前权限交集，失权返回 None；不交付会话、凭据或其他账号资料。"""
        ...
