"""在应用 lifespan 中装配知识检索、授权目录与原文读取，并连接当前认证、双时钟和锁定时区数据。"""

import hashlib
import json
from collections.abc import AsyncIterator, Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from pathlib import Path
from typing import Protocol

from agent_contracts.deployment.runtime_layout import KNOWLEDGE_CANDIDATE_LOCK_PATH
from agent_contracts.knowledge.primitives import new_uuidv7_v1
from agent_contracts.knowledge.purpose import GENERAL_KNOWLEDGE_POLICY_V1
from app.application.conversation.knowledge_runtime import KnowledgeConversationRuntime
from app.application.knowledge_access import CurrentKnowledgeAccessReaderPort
from app.infrastructure.async_io import BlockingIoRunnerPort
from app.infrastructure.knowledge_clock import sample_knowledge_clock
from app.infrastructure.knowledge_dates import LockedKnowledgeDatesV1
from host_filesystem.trusted_posix_path import read_trusted_root_regular_v1
from knowledge_base.adapters.filesystem.version_baseline import KnowledgeContractBaselineResolverV1
from knowledge_base.adapters.query.locked_tzdb import locked_tzdb_wheel_path_v1
from knowledge_base.composition import build_production_knowledge_conversation_services_v1


class KnowledgeRuntimeFactory(Protocol):
    """由组合根绑定一套完整知识服务。用户设置、插件和模型均不能选择入口。"""

    def __call__(
        self, authenticator: CurrentKnowledgeAccessReaderPort, dates: LockedKnowledgeDatesV1,
        *, startup_remaining_seconds: float, blocking_io_runner: BlockingIoRunnerPort,
    ) -> AbstractAsyncContextManager[KnowledgeConversationRuntime]:
        """沿用已核对的调用身份、时钟和启动预算。"""
        ...


def load_production_knowledge_dates_v1() -> LockedKnowledgeDatesV1:
    """仅从同一当前候选和 root 固定只读 wheel 装载时区，不同步环境或在线下载。

    返回:
        LockedKnowledgeDatesV1: 从完整已核制品创建的固定 TZif 日期呈现者。
    """
    baseline = KnowledgeContractBaselineResolverV1().resolve()
    raw = read_trusted_root_regular_v1(Path(KNOWLEDGE_CANDIDATE_LOCK_PATH), mode=0o444,
                                      maximum_bytes=1_048_576)
    if "sha256:" + hashlib.sha256(raw).hexdigest() != baseline.candidate_lock_digest:
        raise ValueError("knowledge_timezone_candidate_changed")
    candidate = json.loads(raw)
    binding = candidate["fixed_policies"]["import_package_processing"]["tzdb"]
    if not isinstance(binding, Mapping):
        raise ValueError("knowledge_timezone_binding_invalid")
    try:
        path = Path(locked_tzdb_wheel_path_v1(binding))
    except ValueError as error:
        raise ValueError("knowledge_timezone_runtime_path_invalid") from error
    wheel = read_trusted_root_regular_v1(path, mode=0o444, maximum_bytes=binding["wheel_size_bytes"])
    return LockedKnowledgeDatesV1(
        wheel, expected_sha256=binding["wheel_sha256"], expected_size=binding["wheel_size_bytes"],
        zoneinfo_root=binding["zoneinfo_root"], expected_count=binding["zone_inventory_count"],
    )


@asynccontextmanager
async def production_knowledge_conversation_runtime_v1(
    authenticator: CurrentKnowledgeAccessReaderPort, dates: LockedKnowledgeDatesV1,
    *, startup_remaining_seconds: float, blocking_io_runner: BlockingIoRunnerPort,
) -> AsyncIterator[KnowledgeConversationRuntime]:
    """在原应用启动预算内装配会话知识依赖，所装配客户端随上下文退出而关闭。

    参数:
        authenticator（CurrentKnowledgeAccessReaderPort）表示由组合根选定的当前身份状态读取者。
        dates（LockedKnowledgeDatesV1）表示已在启动阶段通过有界 I/O 装载的固定 TZif 资产。
        startup_remaining_seconds（float）表示原应用启动截止的剩余秒数，供本次知识装配沿用。
        blocking_io_runner（BlockingIoRunnerPort）表示应用共用的有界阻塞 I/O runner，承担规范正文读取。

    返回:
        AsyncIterator[KnowledgeConversationRuntime]: 提供知识查询、授权目录与原文读取，
            以及单次来源重核资源范围的会话依赖。
    """
    _, boottime = sample_knowledge_clock()
    async with build_production_knowledge_conversation_services_v1(
        startup_deadline_boottime_ns=boottime + int(max(0, startup_remaining_seconds) * 1_000_000_000),
        run_canonical_read=blocking_io_runner.run,
    ) as services:
        yield KnowledgeConversationRuntime(
            services.query, authenticator, sample_knowledge_clock, new_uuidv7_v1, dates,
            analysis=services.analysis, read_scope=services.read_scope, active_sources=services.active_sources,
            use_policy=GENERAL_KNOWLEDGE_POLICY_V1,
        )
