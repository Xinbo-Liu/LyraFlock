"""知识查询与冻结资料分析共用的规范正文读取适配器；只读授权版本树，不读取 CAS 或调用方路径。"""

from __future__ import annotations

import time
import unicodedata
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from functools import partial

from agent_contracts.knowledge.analysis import (
    FrozenKnowledgeAnalysisAccessSnapshotV1,
    KnowledgeAnalysisFailure,
    KnowledgeAnalysisFailureCode,
    KnowledgeAnalysisRangeV1,
)
from agent_contracts.knowledge.evidence import KnowledgeContentBindingV1
from agent_contracts.knowledge.primitives import KnowledgeContractError
from agent_contracts.knowledge.query_request import KnowledgeQueryPlan
from agent_contracts.knowledge.query_result import KnowledgeResultReason
from knowledge_base.adapters.execution.deployment_paths import PRODUCTION_DEPLOYMENT_PATHS_V1, DeploymentPathsV1
from knowledge_base.adapters.filesystem.canonical_evidence import (
    CanonicalEvidenceError,
    read_canonical_object_v1,
)
from knowledge_base.application.query.authorization import QueryAuthorizationContextV1
from knowledge_base.domain.query.models import KnowledgeQueryFailure


class PosixQueryContentReaderV1:
    """按已授权版本和单元绑定读取正文，核验稳定目录、挂载、文件身份及摘要。"""

    def __init__(
        self, *, deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
        run_canonical_read: Callable[[Callable[[], bytes]], Awaitable[bytes]] | None = None,
    ) -> None:
        """路径能力仅由组合根在启动前注入；生产根和容器内目标保持固定。

        参数:
            deployment_paths（DeploymentPathsV1）表示启动时由可信组合根绑定的固定目录能力，不能由业务请求覆盖。
        """
        self._paths = deployment_paths
        self._run_canonical_read = run_canonical_read

    async def read_analysis_unit(
        self, *, authority: FrozenKnowledgeAnalysisAccessSnapshotV1, original_range: KnowledgeAnalysisRangeV1,
        deadline_boottime_ns: int,
    ) -> bytes:
        """只读原构建封存的完整材料；取消后仍等待有界 runner 中的实际文件工作结束。"""
        if self._run_canonical_read is None:
            raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.UNAVAILABLE)
        matches = [item for item in authority.materials if item.material_ref == original_range.material_ref]
        if len(matches) != 1:
            raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
        material = matches[0]
        if original_range != material.document_range:
            raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)

        def check() -> None:
            try:
                authority.require_live(datetime.now(UTC))
            except KnowledgeContractError:
                raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.REVOKED) from None
            if (
                not hasattr(time, "CLOCK_BOOTTIME")
                or time.clock_gettime_ns(time.CLOCK_BOOTTIME) >= deadline_boottime_ns
            ):
                raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.DEADLINE_EXHAUSTED)

        try:
            return await self._run_canonical_read(partial(
                read_canonical_object_v1, deployment_paths=self._paths, space_ref=authority.space_ref,
                knowledge_version_ref=authority.knowledge_version_ref, attempt_ref=authority.attempt_ref,
                content_object_ref=original_range.content_digest,
                expected_size_bytes=original_range.content_size_bytes,
                check=check,
            ))
        except (OSError, CanonicalEvidenceError):
            raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED) from None

    def read(
        self,
        *,
        authorization: QueryAuthorizationContextV1,
        plan: KnowledgeQueryPlan,
        binding: KnowledgeContentBindingV1,
    ) -> str:
        """整段读取已批准单元，完整长度、Unicode 和文件身份通过后才返回正文。

        参数:
            authorization（QueryAuthorizationContextV1）表示同一计划下整批材料已经授权的短期正文读取能力。
            plan（KnowledgeQueryPlan）表示当前调用已经绑定空间、版本、访问修订和原单调截止的查询计划。
            binding（KnowledgeContentBindingV1）表示当前完整证据单元的材料、单元、摘要和字节范围绑定。

        返回:
            str: 完成长度、UTF-8、摘要及文件身份核验后的完整单元正文。
        """
        if not hasattr(time, "CLOCK_BOOTTIME"):
            raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
        try:
            return self._read(authorization, plan, binding)
        except (OSError, UnicodeError, CanonicalEvidenceError) as error:
            raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED) from error

    def _read(
        self,
        authorization: QueryAuthorizationContextV1,
        plan: KnowledgeQueryPlan,
        binding: KnowledgeContentBindingV1,
    ) -> str:
        """每次读取核原计划与许可，稳定文件核验复用唯一规范正文核心。"""
        def check() -> None:
            authorization.require_content(plan, binding, now_boottime_ns=time.clock_gettime_ns(time.CLOCK_BOOTTIME))

        space, version, attempt = authorization.require_content(
            plan, binding, now_boottime_ns=time.clock_gettime_ns(time.CLOCK_BOOTTIME),
        )
        raw = read_canonical_object_v1(
            deployment_paths=self._paths, space_ref=space, knowledge_version_ref=version, attempt_ref=attempt,
            content_object_ref=binding.content_digest,
            expected_size_bytes=binding.byte_range.end_byte_exclusive - binding.byte_range.start_byte, check=check,
        )
        text = raw.decode("utf-8", errors="strict")
        if unicodedata.normalize("NFC", text) != text:
            raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
        check()
        return text
