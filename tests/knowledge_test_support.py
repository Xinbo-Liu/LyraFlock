"""为非知识路径测试补齐显式拒绝的知识端口，意外分流必须立刻失败。"""

from typing import NoReturn


class UnexpectedKnowledgeSnapshot:
    """普通认证替身若被用于知识快照读取，明确失败而不伪造当前授权。"""

    async def current_knowledge_access_snapshot(self, *args: object, **kwargs: object) -> NoReturn:
        """拒绝普通认证用例意外进入知识重新授权。"""
        raise AssertionError("该用例不得读取知识授权快照")
