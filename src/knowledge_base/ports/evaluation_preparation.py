"""评测拟稿沿原操作接受、独占执行和接续，不拥有另一个任务调度器。"""

from contextlib import AbstractAsyncContextManager
from typing import Protocol

from knowledge_base.domain.governance.management_access_context import ManagementAccessContextV1
from knowledge_base.evaluation.dataset_assets import EvaluationDatasetDefinitionV1
from knowledge_base.evaluation.preparation import (
    EvaluationPreparationClaimV1,
    EvaluationPreparationRequestV1,
    EvaluationPreparationResultV1,
)


class EvaluationPreparationWorkPortV1(Protocol):
    """绑定原操作与独占连接；定义登记和收尾不能逃离领取范围。"""

    @property
    def value(self) -> EvaluationPreparationClaimV1:
        """本次领取的不可变请求及已有保存结果。"""
        ...

    async def bind_definition(
        self, definition: EvaluationDatasetDefinitionV1, result: EvaluationPreparationResultV1
    ) -> None:
        """登记定义与操作结果身份，分批正文写入中断后仍能找到原草稿。"""
        ...

    async def finish(self, *, failure_code: str | None = None, unknown: bool = False) -> None:
        """在独占连接内登记实际结果；连接失效后不得覆盖后续执行。"""
        ...


class EvaluationPreparationRepositoryPortV1(Protocol):
    """准备描述与原操作状态由同一知识控制库负责，账户关联仍由调用方维护。"""

    async def accept(
        self, request: EvaluationPreparationRequestV1, *, caller_uid: int,
        authority: ManagementAccessContextV1 | None = None,
    ) -> None:
        """同一规范请求重复接受不新建操作；相同引用换输入必须冲突。"""
        ...

    def claim(self, operation_ref: str) -> AbstractAsyncContextManager[EvaluationPreparationWorkPortV1 | None]:
        """原操作独占到上下文退出；当前其他执行者或终态返回空，不重跑已完成结果。"""
        ...

    async def read(
        self,
        operation_ref: str,
        *,
        organization_context_ref: str,
        effective_scope_refs: tuple[str, ...] = (),
    ) -> tuple[EvaluationPreparationRequestV1, EvaluationPreparationResultV1 | None]:
        """返回不含正文的原准备范围及结果；只有操作成功才表示准备结果完整。"""
        ...
