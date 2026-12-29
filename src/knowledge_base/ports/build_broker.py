"""声明控制容器提交资料导入或索引构建权威绑定的窄端口。"""

from __future__ import annotations

from typing import Protocol

from knowledge_base.domain.build.build_broker import ImportBuildIdentityContextBindingV1


class ImportBuildDispatchPort(Protocol):
    """控制容器只可提交数据库解析后的一个资料导入或索引构建绑定。"""

    async def launch(self, binding: ImportBuildIdentityContextBindingV1) -> None:
        """把一个权威绑定交给共用父工作启动边界，按绑定的操作种类分派。

        返回仅表示启动交接成功，不表示资料已经入库或索引已经封存；后续状态由权威仓储读取。

        参数:
            binding（ImportBuildIdentityContextBindingV1）表示经上游校验、待用于建立运行隔离关系的绑定记录。

        副作用:
            启动一次与绑定身份相符的资料导入或索引构建工作；启动失败必须向调用方传播。
        """

        ...
