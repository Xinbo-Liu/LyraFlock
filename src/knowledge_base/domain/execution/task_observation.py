"""定义一次性任务权威读回的不可变领域快照。

本模块只负责冻结外部系统读回的身份和规范结果字节；它不知道应用层的任务结果
成功谓词，也不读取文件、网络或 broker。这样应用核验器与基础设施适配器可以
共同依赖同一份向下合同，避免端口层反向引用应用实现。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field

from agent_contracts.knowledge.primitives import (
    KnowledgeContractError,
    canonical_json_bytes_v1,
    decode_canonical_json_object_v1,
)


class TaskObservationContractError(RuntimeError):
    """权威读回快照不满足不可变领域合同。"""


@dataclass(frozen=True, slots=True, init=False)
class AuthoritativeTaskObservationV1:
    """保存登记外部系统为一个已领取任务重新读取的固定字段记录。

    ``result_fields`` 必须来自适配器的独立读回，不得复制工作器结果记录。恢复任务
    的任意长度清单只能通过 ``verified_persistence_bytes`` 交付。
    """

    outbox_ref: str
    operation_ref: str
    task_code: str
    task_result_profile_id: str
    verified_persistence_bytes: bytes | None
    _result_bytes: bytes = field(repr=False)

    def __init__(
        self,
        *,
        outbox_ref: str,
        operation_ref: str,
        task_code: str,
        task_result_profile_id: str,
        result_fields: Mapping[str, object],
        verified_persistence_bytes: bytes | None = None,
    ) -> None:
        """冻结 observation 身份和结果快照，阻止返回后原地篡改。

        参数:
            outbox_ref（str）表示产生该外部结果的 outbox 任务 UUIDv7。
            operation_ref（str）表示该任务所属管理操作的 UUIDv7。
            task_code（str）表示冻结工作者清单中的任务类型机器码。
            task_result_profile_id（str）表示冻结任务清单中声明结果字段和验证器的画像标识。
            result_fields（Mapping[str, object]）表示外部结果中允许进入身份摘要的固定字段集合。
            verified_persistence_bytes（bytes | None）表示已验证外部持久化事实的规范字节；
                不存在独立持久化证明时为空。
        """

        if not isinstance(result_fields, Mapping) or not all(isinstance(key, str) for key in result_fields):
            raise TaskObservationContractError("producer_result_observation_invalid")
        if verified_persistence_bytes is not None and not isinstance(verified_persistence_bytes, bytes):
            raise TaskObservationContractError("producer_result_observation_invalid")
        try:
            result_bytes = canonical_json_bytes_v1(result_fields)
        except KnowledgeContractError:
            raise TaskObservationContractError("producer_result_observation_invalid") from None
        object.__setattr__(self, "outbox_ref", outbox_ref)
        object.__setattr__(self, "operation_ref", operation_ref)
        object.__setattr__(self, "task_code", task_code)
        object.__setattr__(self, "task_result_profile_id", task_result_profile_id)
        object.__setattr__(self, "verified_persistence_bytes", verified_persistence_bytes)
        object.__setattr__(self, "_result_bytes", result_bytes)

    def result_object(self) -> dict[str, object]:
        """返回全新外部状态结果对象，避免核验过程共享可变状态。

        返回:
            dict[str, object]: 返回由内部规范字节重新解码的权威结果字段副本。
        """

        try:
            result = decode_canonical_json_object_v1(
                self._result_bytes,
                field_name="authoritative observation result",
            )
        except KnowledgeContractError:
            raise TaskObservationContractError("producer_result_observation_invalid") from None
        return dict(result)


__all__ = ["AuthoritativeTaskObservationV1", "TaskObservationContractError"]
