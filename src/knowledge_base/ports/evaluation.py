"""离线执行器的受信运行及只读目录能力；不是应用知识查询端口，不授予 Docker 访问。"""

from __future__ import annotations

from typing import Protocol

from knowledge_base.ports.query import QueryCatalogPort


class EvaluationQueryCatalogPortV1(QueryCatalogPort, Protocol):
    """固定候选查询仅增加原目标有效性检查；资料定义准备使用独立解析目录。"""

    def require_valid(self) -> None:
        """要求本次实际初始化的目标仍有效；失效后不能重绑或继续读取。"""
        ...

    def close(self) -> None:
        """关闭原候选能力；共享该身份的查询和资料读取一起失效。"""
        ...


class EvaluationExecutionIdentityPortV1(Protocol):
    """宿主实际 OCI/容器检查绑定的当前进程锚点，不能从目标声明构造通过值。"""

    async def require_current_manifest_digest(self) -> str:
        """回读同原运行安装事实；重启或锚点失效必须拒绝而非返回缓存通过结论。

        返回:
            str: 当前实际 linux/amd64 镜像 manifest 的带 sha256 前缀摘要。
        """
        ...
