"""构建撤权后，控制面只读快照与版本规范正文核验所需端口。"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import AbstractAsyncContextManager, AbstractContextManager
from typing import Protocol

from agent_contracts.knowledge.primitives import KnowledgeContractError


class BuildFinalizationInvalidated(KnowledgeContractError):
    """成功候选的权利、治理或正文确定失效；连接和未知结果错误不得使用此分类。"""


class BuildFinalizationDeferred(Exception):
    """同一尝试的已登记撤权或清理任务仍在执行，等待任务终态唤醒。"""


class BuildWakeAcknowledgerPort(Protocol):
    """权威操作终态回读后，通过同 invocation broker 确认持久唤醒。"""

    async def acknowledge(self, *, operation_ref: str, operation_state: str) -> None:
        """只接受已核对的构建操作终态；失败保留宿主标记。"""

        ...

    async def defer(self, *, operation_ref: str) -> None:
        """清理尚在执行时延后已见过的唤醒代次，不覆盖新完成事件。"""

        ...

    def close(self) -> None:
        """处理入口退出时关闭共享连接，包括结果尚未进入终态和未知故障分支。"""
        ...


class BuildFinalizationSnapshotPort(Protocol):
    """同一只读可重复读事务内的固定上下文与有界分页集合。"""

    @property
    def context(self) -> Mapping[str, object]:
        """返回持久仓储绑定的尝试、版本、撤权和清理状态。"""

        ...

    def evidence(self) -> AsyncIterator[Mapping[str, object]]:
        """按证据 UUID 顺序读取本次尝试全部证据，供完整清单摘要计算。

        返回:
            AsyncIterator[Mapping[str, object]]: 按固定顺序分页产生的完整证据元数据。
        """

        ...

    def coverage_evidence(self) -> AsyncIterator[Mapping[str, object]]:
        """按材料 UUID、证据 UUID 顺序分页，供覆盖核验与材料流合并消费。

        返回:
            AsyncIterator[Mapping[str, object]]: 全部证据；无证据材料仍由独立材料流核验。
        """

        ...

    def materials(self) -> AsyncIterator[Mapping[str, object]]:
        """读取已接受材料原对象、父节点位置及同文档完整长度，不读取正文。

        返回:
            AsyncIterator[Mapping[str, object]]: 已接受材料对象、父节点位置及文档长度的元数据。
        """

        ...

    def documents(self) -> AsyncIterator[Mapping[str, object]]:
        """读取有效来源全部已接受规范文档，防止整文档材料缺失被其他文档掩盖。

        返回:
            AsyncIterator[Mapping[str, object]]: 有效来源全部已接受规范文档的元数据。
        """

        ...

    def sources(self) -> AsyncIterator[Mapping[str, object]]:
        """按 UUID 顺序读取本空间当前可读来源及权利起止时刻。

        返回:
            AsyncIterator[Mapping[str, object]]: 本空间当前可读来源及权利起止时刻的元数据。
        """

        ...

    def lineages(self) -> AsyncIterator[Mapping[str, object]]:
        """读取影响有效来源的完整已接受关系图，包含传入和未来边。

        返回:
            AsyncIterator[Mapping[str, object]]: 包含传入及未来关系的完整已接受声明。
        """

        ...


class BuildFinalizationReaderPort(Protocol):
    """只接受已登记操作和尝试身份，不接受自由 SQL、路径或筛选表达式。"""

    def open_snapshot(
        self, *, operation_ref: str, attempt_ref: str
    ) -> AbstractAsyncContextManager[BuildFinalizationSnapshotPort]:
        """在调用者完成全部分页前持有同一只读持久快照。

        参数:
            operation_ref（str）表示持久操作记录中的构建操作 UUIDv7 引用。
            attempt_ref（str）表示已领取并须完整匹配的构建尝试 UUIDv7 引用。

        返回:
            AbstractAsyncContextManager[BuildFinalizationSnapshotPort]: 在上下文退出前保持打开的同一只读持久快照。
        """

        ...


class CanonicalEvidenceVerifierPort(Protocol):
    """控制消费者独立验证已发布的只读版本树。"""

    def verify(
        self, *, space_ref: str, knowledge_version_ref: str, attempt_ref: str, expected_objects: Mapping[str, int]
    ) -> None:
        """要求正文摘要、长度、权限和精确全集均与数据库证据吻合。

        参数:
            space_ref（str）表示当前独立知识库空间的 UUIDv7 引用。
            knowledge_version_ref（str）表示本次核验或累计所绑定的知识版本 UUIDv7 引用。
            attempt_ref（str）表示已领取并须完整匹配的构建尝试 UUIDv7 引用。
            expected_objects（Mapping[str, int]）表示数据库登记的完整对象摘要到字节长度映射，必须与版本树逐项相等。
        """

        ...

    def open_materials(
        self, *, space_ref: str, knowledge_version_ref: str, attempt_ref: str,
    ) -> AbstractContextManager[Callable[[str, int], bytes]]:
        """在指定封存尝试的读取期内，按对象摘要和长度逐次返回已核验的原字节。"""
        ...


class KnowledgeBuildFinalizerPort(Protocol):
    """复用内部构建命令恢复已进入撤权阶段的同一尝试。"""

    async def finalize(self, *, operation_ref: str, attempt_ref: str) -> None:
        """回读清理和规范正文后完成数据库采用；未就绪保持可恢复状态。

        参数:
            operation_ref（str）表示持久操作记录中的构建操作 UUIDv7 引用。
            attempt_ref（str）表示已领取并须完整匹配的构建尝试 UUIDv7 引用。
        """

        ...
