"""索引构建工作器分页读取固定输入的窄端口。"""

from __future__ import annotations

from typing import Protocol

from knowledge_base.domain.build.build_input import BuildInputPageV1

__all__ = ["BuildInputReaderPort"]


class BuildInputReaderPort(Protocol):
    """只读取数据库已为当前任务固定的索引构建输入。"""

    async def read_page(
        self,
        *,
        operation_ref: str,
        attempt_ref: str,
        worker_start_ref: str,
        after_material_ref: str | None = None,
    ) -> BuildInputPageV1 | None:
        """从指定材料引用之后读取一页；没有材料时返回 ``None``。

        参数:
            operation_ref（str）表示触发本次索引构建的管理操作 UUIDv7。
            attempt_ref（str）表示本次构建尝试的 UUIDv7。
            worker_start_ref（str）表示当前持有构建认领的工作进程启动 UUIDv7。
            after_material_ref（str | None）表示分页游标之后的材料引用；为空时从首项开始读取。

        返回:
            BuildInputPageV1 | None: 返回稳定游标之后的一页有序记录及后续分页位置。
        """

        ...
