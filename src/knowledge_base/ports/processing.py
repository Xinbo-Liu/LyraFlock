"""文件处理的有界读取端口；实现必须按当前主体重新核验空间及操作可见性。"""

from typing import Protocol

from knowledge_base.domain.governance.management_access_context import ManagementAccessContextV1
from knowledge_base.domain.governance.processing import ProcessingBucketV1, ProcessingPageV1, ProcessingStagesV1


class ProcessingReaderPortV1(Protocol):
    """聚合业务操作、阶段与既有任务事实，不提供任意 SQL 或宿主查询能力。"""

    async def page(
        self,
        space_ref: str,
        *,
        authority: ManagementAccessContextV1,
        bucket: ProcessingBucketV1,
        command_type: str | None = None,
        source_ref: str | None = None,
        after_ref: str | None = None,
    ) -> ProcessingPageV1:
        """读取指定分组的一页可见操作，筛选发生在分页之前。"""
        ...

    async def stages(
        self,
        operation_ref: str,
        *,
        authority: ManagementAccessContextV1,
        after_ref: str | None = None,
    ) -> ProcessingStagesV1:
        """读取一个可见操作的真实阶段及执行尝试。"""
        ...
