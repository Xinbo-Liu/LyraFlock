"""索引构建任务领取、心跳和阶段提交使用的窄端口。"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Protocol

from knowledge_base.domain.build.build_attempts import (
    BuildAttemptClaimV1,
    BuildAttemptFailureStateV1,
    BuildAttemptPhaseResultV1,
)
from knowledge_base.domain.build.build_execution import BuildNonRetrievableSegmentV1
from knowledge_base.domain.build.build_reuse import BuildReuseSummaryV1
from knowledge_base.domain.build.cas_publication import CasPublicationObjectV1

__all__ = ["BuildAttemptAuthorityPort", "BuildAttemptCompletionPort", "BuildAttemptWriteRejected"]


class BuildAttemptWriteRejected(RuntimeError):
    """数据库明确拒绝且事务已退出；允许按原失败清理路径撤权，不代表结果未知。"""


class BuildAttemptAuthorityPort(Protocol):
    """只经数据库受控函数领取任务，并延长同一工作器的持有状态。"""

    async def claim(
        self,
        *,
        space_ref: str,
        attempt_ref: str,
        worker_start_ref: str,
        heartbeat_boottime_ns: int,
    ) -> BuildAttemptClaimV1:
        """首次绑定工作器启动标识和当前 ``CLOCK_BOOTTIME`` 纳秒值。

        参数:
            space_ref（str）表示待构建知识空间的 UUIDv7。
            attempt_ref（str）表示该空间中本次构建尝试的 UUIDv7。
            worker_start_ref（str）表示本次工作进程启动身份的 UUIDv7，用于拒绝旧进程续租。
            heartbeat_boottime_ns（int）表示 ``heartbeat_boottime_ns`` 对应启动时钟上的纳秒值，禁止与墙上时钟混用。

        返回:
            BuildAttemptClaimV1: 返回延长心跳时刻、但保持同一工作器身份的最新认领。
        """

        ...

    async def heartbeat(
        self,
        *,
        claim: BuildAttemptClaimV1,
        heartbeat_boottime_ns: int,
    ) -> BuildAttemptClaimV1:
        """至少间隔 30 秒、且在 300 秒失效前更新同一任务。

        参数:
            claim（BuildAttemptClaimV1）表示当前工作者持有且仍需验证有效期的排他认领。
            heartbeat_boottime_ns（int）表示 ``heartbeat_boottime_ns`` 对应启动时钟上的纳秒值，禁止与墙上时钟混用。

        返回:
            BuildAttemptClaimV1: 返回绑定空间、构建任务、工作器启动身份与心跳期限的权威认领。
        """

        ...


class BuildAttemptCompletionPort(Protocol):
    """限定构建批次发布登记、证据追加、撤权及最终结果提交的端口。"""

    async def register_publication(
        self,
        *,
        claim: BuildAttemptClaimV1,
        publication_ref: str,
        objects: Sequence[CasPublicationObjectV1],
    ) -> None:
        """独立耐久登记已经生成的批次，完整回执之后才开始 CAS 写入。"""
        ...

    async def append_file_receipts(self, *, claim: BuildAttemptClaimV1, receipts: Mapping[str, str]) -> None:
        """按物理包的点身份记录本发布重新绑定的实际写入摘要。"""
        ...

    async def append_evidence_batch(
        self,
        *,
        claim: BuildAttemptClaimV1,
        evidence_units: Sequence[Mapping[str, object]],
        publication_ref: str,
        reuse_summary: BuildReuseSummaryV1,
    ) -> BuildAttemptPhaseResultV1:
        """规范编码一批证据单元并原子追加到当前构建任务。

        参数:
            claim（BuildAttemptClaimV1）表示当前工作者持有且仍需验证有效期的排他认领。
            evidence_units（Sequence[Mapping[str, object]]）表示按规范顺序待原子追加的证据单元固定字段对象。
            publication_ref（str）表示原批次已耐久登记的发布组，目录追加在同一事务核对并采用该集合。
            reuse_summary（BuildReuseSummaryV1）表示本批证据的复用与重算计数，与目录采用同事务结算。

        返回:
            BuildAttemptPhaseResultV1: 返回数据库确认追加数量与当前构建状态的阶段结果。
        """

        ...

    async def request_success_revoke(
        self,
        *,
        claim: BuildAttemptClaimV1,
        non_retrievable_segments: tuple[BuildNonRetrievableSegmentV1, ...] = (),
    ) -> BuildAttemptPhaseResultV1:
        """索引完成前请求撤销写凭据和临时资源。

        参数:
            claim（BuildAttemptClaimV1）表示当前工作者持有且仍需验证有效期的排他认领。
            non_retrievable_segments（tuple[BuildNonRetrievableSegmentV1, ...]）表示全部完整超长结构的位置记录。

        返回:
            BuildAttemptPhaseResultV1: 返回已登记成功清理请求、但尚未终结构建的阶段结果。
        """

        ...

    async def request_failure_revoke(
        self,
        *,
        claim: BuildAttemptClaimV1,
        failure_code: str,
    ) -> BuildAttemptPhaseResultV1:
        """失败后请求撤销集合、凭据和全部临时资源。

        参数:
            claim（BuildAttemptClaimV1）表示当前工作者持有且仍需验证有效期的排他认领。
            failure_code（str）表示进入失败终态时写入的稳定机器码。

        返回:
            BuildAttemptPhaseResultV1: 返回已登记失败清理请求、但尚待核验资源消失的阶段结果。
        """

        ...

    async def request_finalization_failure(
        self, *, claim: BuildAttemptClaimV1, failure_code: str
    ) -> BuildAttemptPhaseResultV1:
        """控制面只对同身份 revoking 尝试追加失败义务，不接管仍运行的工作器。

        参数:
            claim（BuildAttemptClaimV1）表示已撤权尝试的完整数据库领取身份。
            failure_code（str）表示独立回读确定的失效原因，不能用于数据库连接故障。

        返回:
            BuildAttemptPhaseResultV1: 数据库再次核验同尝试后登记失败清理义务的结果。
        """

        ...

    async def finalize_success(
        self,
        *,
        claim: BuildAttemptClaimV1,
        retrieval_manifest: Mapping[str, object],
        freshness_snapshot: Mapping[str, object],
        index_finalization_record: Mapping[str, object],
    ) -> BuildAttemptPhaseResultV1:
        """清理核验后原子写入检索清单、时效快照并结束构建。

        参数:
            claim（BuildAttemptClaimV1）表示当前工作者持有且仍需验证有效期的排他认领。
            retrieval_manifest（Mapping[str, object]）表示全部索引对象及身份摘要组成的检索清单。
            freshness_snapshot（Mapping[str, object]）表示完成时来源和访问修订的时效快照。
            index_finalization_record（Mapping[str, object]）表示 Qdrant 集合完成优化与写凭据撤销的证明记录。

        返回:
            BuildAttemptPhaseResultV1: 返回清单、时效和索引收尾在同一事务落库后的成功结果。
        """

        ...

    async def finalize_failure(
        self,
        *,
        claim: BuildAttemptClaimV1,
        terminal_state: BuildAttemptFailureStateV1,
        failure_code: str,
    ) -> BuildAttemptPhaseResultV1:
        """全部失败清理核验后写入 failed 或 orphaned。

        参数:
            claim（BuildAttemptClaimV1）表示当前工作者持有且仍需验证有效期的排他认领。
            terminal_state（BuildAttemptFailureStateV1）表示任务完成后必须写入的允许终态。
            failure_code（str）表示进入失败终态时写入的稳定机器码。

        返回:
            BuildAttemptPhaseResultV1: 返回资源清理核验与失败终态一并提交后的结果。
        """

        ...
