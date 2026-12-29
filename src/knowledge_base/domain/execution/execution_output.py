"""控制容器与宿主之间的私有执行输出；公开 stdout 保留原字节和换行。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum

from agent_contracts.deployment.container import CONTAINER_EXECUTION_OUTPUT_MAX_BYTES_V1
from agent_contracts.foundation.strict_json import loads_strict_json
from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from knowledge_base.domain.governance.control import background_control_units_v1, require_operation_ref_v1
from knowledge_base.domain.governance.outbox import OutboxTaskTypeV1


class AccessPublicationHintV1(StrEnum):
    """当前调用相关原操作的发布观察，不能代表全库是否仍有待办。"""

    NONE = "none"
    REQUIRED = "required"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True, slots=True)
class KbctlExecutionEnvelopeV1:
    """已认证调用、原公开输出与数据库确认的固定任务类型；不接收服务路径。"""

    invocation_ref: str
    invocation_digest: str
    public_stdout: str
    task_types: tuple[OutboxTaskTypeV1, ...] = ()
    access_publication: AccessPublicationHintV1 = AccessPublicationHintV1.NONE
    build_operation_refs: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        """拒绝非法身份、未装配任务、重复类型及发布提示与阳性事实不一致。"""
        require_operation_ref_v1(self.invocation_ref)
        if (type(self.build_operation_refs) is not tuple
                or self.build_operation_refs != tuple(sorted(set(self.build_operation_refs)))):
            raise ValueError("launcher_execution_output_invalid")
        for reference in self.build_operation_refs:
            require_operation_ref_v1(reference)
        allowed = {item.task_type for item in background_control_units_v1()}
        if (re.fullmatch(r"sha256:[0-9a-f]{64}", self.invocation_digest) is None
                or not isinstance(self.public_stdout, str)
                or type(self.task_types) is not tuple or any(type(item) is not OutboxTaskTypeV1
                                                           or item not in allowed for item in self.task_types)
                or self.task_types != tuple(sorted(set(self.task_types), key=lambda item: item.value))
                or type(self.access_publication) is not AccessPublicationHintV1
                or ((OutboxTaskTypeV1.ACCESS_CHANGE_PUBLISH in self.task_types)
                    != (self.access_publication is AccessPublicationHintV1.REQUIRED))):
            raise ValueError("launcher_execution_output_invalid")

    def encode(self) -> bytes:
        """完整执行结果 JSON 一并受执行器的 4 MiB 上限约束，不截断公开结果。

        计量包括 public_stdout 的字符串转义与末尾换行。
        """
        raw = canonical_json_bytes_v1({
            "schema_version": 1, "invocation_ref": self.invocation_ref, "invocation_digest": self.invocation_digest,
            "public_stdout": self.public_stdout, "task_types": [item.value for item in self.task_types],
            "access_publication": self.access_publication.value,
            "build_operation_refs": list(self.build_operation_refs),
        }) + b"\n"
        if len(raw) > CONTAINER_EXECUTION_OUTPUT_MAX_BYTES_V1:
            raise ValueError("launcher_execution_output_limit")
        return raw

    @classmethod
    def decode(cls, raw: bytes, *, invocation_ref: str, invocation_digest: str) -> KbctlExecutionEnvelopeV1:
        """只接收当前精确调用的一个完整规范执行结果 JSON 对象，拒绝尾随输出及其他调用重放。"""
        if type(raw) is not bytes or not 0 < len(raw) <= CONTAINER_EXECUTION_OUTPUT_MAX_BYTES_V1:
            raise ValueError("launcher_execution_output_invalid")
        value = loads_strict_json(raw.decode("utf-8", errors="strict"))
        if (not isinstance(value, dict) or set(value) != {
            "schema_version", "invocation_ref", "invocation_digest", "public_stdout", "task_types",
            "access_publication", "build_operation_refs",
        } or type(value["schema_version"]) is not int or value["schema_version"] != 1
                or value["invocation_ref"] != invocation_ref or value["invocation_digest"] != invocation_digest
                or not isinstance(value["task_types"], list) or not isinstance(value["build_operation_refs"], list)):
            raise ValueError("launcher_execution_output_invalid")
        result = cls(value["invocation_ref"], value["invocation_digest"], value["public_stdout"],
                     tuple(OutboxTaskTypeV1(item) for item in value["task_types"]),
                     AccessPublicationHintV1(value["access_publication"]), tuple(value["build_operation_refs"]))
        if result.encode() != raw:
            raise ValueError("launcher_execution_output_invalid")
        return result


@dataclass(frozen=True, slots=True)
class LauncherExecutionResultV1:
    """精确清理后的执行结果与宿主完成通知；释放控制槽后才消费，通知不代表业务成功。"""

    exit_code: int
    envelope: KbctlExecutionEnvelopeV1 | None = None
    completed_build_operation_ref: str | None = None

    def __post_init__(self) -> None:
        if type(self.exit_code) is not int or not 0 <= self.exit_code <= 255 or (
            self.exit_code == 0
        ) != isinstance(self.envelope, KbctlExecutionEnvelopeV1):
            raise ValueError("launcher_execution_result_invalid")
        if self.completed_build_operation_ref is not None:
            require_operation_ref_v1(self.completed_build_operation_ref)
            if self.exit_code != 0:
                raise ValueError("launcher_execution_result_invalid")


@dataclass(frozen=True, slots=True)
class AttachedControlOutputV1:
    """有界执行器只收集控制容器 stdout；stderr 保持原通道。"""

    exit_code: int
    stdout: bytes

    def __post_init__(self) -> None:
        if (type(self.exit_code) is not int or not 0 <= self.exit_code <= 255 or type(self.stdout) is not bytes
                or len(self.stdout) > CONTAINER_EXECUTION_OUTPUT_MAX_BYTES_V1):
            raise ValueError("launcher_execution_output_invalid")
