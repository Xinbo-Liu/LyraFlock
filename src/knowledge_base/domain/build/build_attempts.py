"""知识版本索引构建任务的数据库领取与阶段结果值对象。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum

from agent_contracts.knowledge.primitives import KnowledgeContractError
from agent_contracts.knowledge.primitives import require_uuidv7_v1 as _require_uuidv7
from knowledge_base.domain.build.vector_build import BuildAttemptIdentityV1
from knowledge_base.domain.foundation.collection_identity import retrieval_collection_ref

__all__ = [
    "BuildAttemptClaimV1",
    "BuildAttemptFailureStateV1",
    "BuildAttemptPhaseResultV1",
]

_FAILURE_CODE = re.compile(r"[a-z][a-z0-9_]{0,127}")


@dataclass(frozen=True, slots=True)
class BuildAttemptClaimV1:
    """数据库领取时确认的任务身份与心跳快照；构造时不判断当前租约是否仍有效。"""

    identity: BuildAttemptIdentityV1
    knowledge_version_ref: str
    created_operation_ref: str
    heartbeat_boottime_ns: int

    def __post_init__(self) -> None:
        """校验身份值对象、版本与操作引用及正整数心跳；续持资格由权威端口判断。"""

        if not isinstance(self.identity, BuildAttemptIdentityV1):
            raise KnowledgeContractError("构建任务领取结果缺少已核对任务身份")
        _require_uuidv7(self.knowledge_version_ref, field_name="knowledge_version_ref")
        _require_uuidv7(self.created_operation_ref, field_name="created_operation_ref")
        if type(self.heartbeat_boottime_ns) is not int or self.heartbeat_boottime_ns <= 0:
            raise KnowledgeContractError("构建任务心跳必须为正整数纳秒")


class BuildAttemptFailureStateV1(StrEnum):
    """失败清理完成后数据库允许写入的 failed 与 orphaned。"""

    FAILED = "failed"
    ORPHANED = "orphaned"


@dataclass(frozen=True, slots=True)
class BuildAttemptPhaseResultV1:
    """完成函数返回并按状态不变量核对后的十四列构建任务。"""

    space_ref: str
    attempt_ref: str
    knowledge_version_ref: str
    state: str
    collection_ref: str
    writer_credential_ref: str
    credential_expires_at: datetime
    worker_start_ref: str
    heartbeat_boottime_ns: int
    retrieval_manifest_ref: str | None
    failure_code: str | None
    created_operation_ref: str
    started_at: datetime
    finished_at: datetime | None

    def __post_init__(self) -> None:
        """核对公共身份以及运行中、撤销中、成功和失败状态的字段组合。"""

        space_ref = _require_uuidv7(self.space_ref, field_name="space_ref")
        attempt_ref = _require_uuidv7(self.attempt_ref, field_name="attempt_ref")
        _require_uuidv7(self.knowledge_version_ref, field_name="knowledge_version_ref")
        _require_uuidv7(self.writer_credential_ref, field_name="writer_credential_ref")
        _require_uuidv7(self.worker_start_ref, field_name="worker_start_ref")
        _require_uuidv7(self.created_operation_ref, field_name="created_operation_ref")
        expected_collection = retrieval_collection_ref(space_ref, attempt_ref)
        if self.collection_ref != expected_collection:
            raise KnowledgeContractError("构建完成结果 collection_ref 与任务身份不一致")
        started_at = _require_utc(self.started_at, field_name="started_at")
        credential_expires_at = _require_utc(
            self.credential_expires_at,
            field_name="credential_expires_at",
        )
        if credential_expires_at != started_at + timedelta(hours=24):
            raise KnowledgeContractError("构建完成结果凭据截止必须等于开始时间后 24 小时")
        if type(self.heartbeat_boottime_ns) is not int or self.heartbeat_boottime_ns <= 0:
            raise KnowledgeContractError("构建完成结果心跳必须为正整数纳秒")
        if self.retrieval_manifest_ref is not None:
            _require_uuidv7(self.retrieval_manifest_ref, field_name="retrieval_manifest_ref")
        if self.failure_code is not None and _FAILURE_CODE.fullmatch(self.failure_code) is None:
            raise KnowledgeContractError("构建完成结果 failure_code 非法")
        if self.finished_at is not None:
            _require_utc(self.finished_at, field_name="finished_at")

        if self.state in {"running", "revoking"}:
            if self.retrieval_manifest_ref is not None or self.failure_code is not None or self.finished_at is not None:
                raise KnowledgeContractError("running 或 revoking 构建任务不得出现检索清单、失败代码或结束时间")
        elif self.state == "succeeded":
            if self.retrieval_manifest_ref is None or self.failure_code is not None or self.finished_at is None:
                raise KnowledgeContractError("成功构建任务缺少检索清单或结束时间")
        elif self.state in {item.value for item in BuildAttemptFailureStateV1}:
            if self.retrieval_manifest_ref is not None or self.failure_code is None or self.finished_at is None:
                raise KnowledgeContractError("failed 或 orphaned 构建任务的完成字段组合非法")
        else:
            raise KnowledgeContractError("构建完成结果包含非运行期完成状态")


def _require_utc(value: object, *, field_name: str) -> datetime:
    """返回偏移为零的 UTC 时间。"""

    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() != timedelta(0):
        raise KnowledgeContractError(f"{field_name} 必须为 UTC 时间")
    return value.astimezone(UTC)
