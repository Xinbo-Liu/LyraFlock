"""知识端口的中立读取和提交失败，恢复动作由实际调用阶段决定。"""

from enum import StrEnum


class KnowledgeReadFailureV1(StrEnum):
    """读取没有提交副作用：缺行、不可用与损坏分别表达，均需要刷新当前事实。"""

    NOT_FOUND = "not_found"
    UNAVAILABLE = "unavailable"
    INTEGRITY_FAILED = "integrity_failed"


class KnowledgeReadError(RuntimeError):
    """知识读取 Port 的固定失败，不公开存储协议、SQL 或读取值。"""

    def __init__(self, reason: KnowledgeReadFailureV1) -> None:
        """绑定读取阶段的明确失败种类。

        参数:
            reason（KnowledgeReadFailureV1）表示缺行、不可用或损坏。
        """
        self.reason = reason
        super().__init__(reason.value)


class KnowledgeCommandFailureV1(StrEnum):
    """命令仅明确拒绝可以重新修订，其他失败须先查询原操作。"""

    REJECTED = "rejected"
    UNAVAILABLE = "unavailable"
    EXECUTION_FAILED = "execution_failed"


class KnowledgeCommandError(RuntimeError):
    """知识提交 Port 的固定失败及原受控业务拒绝码，不能代替原操作结果。"""

    def __init__(self, reason: KnowledgeCommandFailureV1, *, failure_code: str | None = None) -> None:
        """绑定命令阶段失败，拒绝码只由受控 adapter 提供。

        参数:
            reason（KnowledgeCommandFailureV1）表示明确拒绝、环境不可用或执行失败。
            failure_code（str | None）表示数据库已允许公开的业务拒绝码；非拒绝错误为空。
        """
        self.reason = reason
        self.failure_code = failure_code
        super().__init__(reason.value)
