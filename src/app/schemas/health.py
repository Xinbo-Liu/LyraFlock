"""定义 liveness 和 readiness 的脱敏响应，只允许服务身份、稳定检查引用、状态与原因码。

本模块只允许返回脱敏的服务标识、版本和稳定原因码，不允许把 URL、文件路径、CIDR、模型名、
数据库大小或 Secret 写入公开探测结果。
"""

from enum import StrEnum
from typing import Final, Literal

from pydantic import Field, field_validator, model_validator

from agent_contracts.runtime.readiness import (
    READINESS_CHECK_REF_MAX_LENGTH,
    READINESS_CHECKS_MAX_COUNT,
    validate_readiness_check_ref,
)
from app.schemas.common import StrictSchema, WireDateTime, now_utc, validate_safe_reference_text

HEALTH_PUBLIC_METADATA_MAX_LENGTH: Final[int] = 80


class HealthStatus(StrEnum):
    """脱敏健康状态枚举。"""

    OK = "ok"
    DEGRADED = "degraded"
    UNAVAILABLE = "unavailable"


class HealthData(StrictSchema):
    """健康检查 `data` 结构。

    字段:
        service（str）表示脱敏服务标识。
        version（str）表示当前应用版本。
        build_commit（str）表示当前运行版本的短提交号。
        build_time（str）表示构建时间；未注入时为空字符串。
        status（HealthStatus）表示服务健康状态。
        checked_at（datetime）表示服务端生成的 UTC 检查时间。
    """

    service: str = Field(
        min_length=1,
        max_length=HEALTH_PUBLIC_METADATA_MAX_LENGTH,
        description="脱敏服务标识",
    )
    version: str = Field(
        min_length=1,
        max_length=HEALTH_PUBLIC_METADATA_MAX_LENGTH,
        description="应用版本",
    )
    build_commit: str = Field(
        default="local",
        min_length=1,
        max_length=HEALTH_PUBLIC_METADATA_MAX_LENGTH,
        description="短提交号",
    )
    build_time: str = Field(
        default="",
        min_length=0,
        max_length=HEALTH_PUBLIC_METADATA_MAX_LENGTH,
        description="构建时间",
    )
    status: Literal[HealthStatus.OK] = Field(description="健康状态")
    checked_at: WireDateTime = Field(default_factory=now_utc, description="检查时间")

    @field_validator("service", "version", "build_commit")
    @classmethod
    def _validate_safe_refs(cls, value: str, info: object) -> str:
        """校验健康检查引用字段不包含真实环境信息。

        参数:
            value（str）表示健康检查中的服务、版本或提交号。
            info（object）表示 Pydantic 字段上下文。

        返回:
            str: 通过安全引用校验后的字段值。
        """

        field_name = getattr(info, "field_name", "field")
        return validate_safe_reference_text(value, field_name)

    @field_validator("build_time")
    @classmethod
    def _validate_build_time(cls, value: str) -> str:
        """校验构建时间不包含真实环境引用。

        参数:
            value（str）表示构建时间文本。

        返回:
            str: 原构建时间文本；空值表示未注入。
        """

        if not value:
            return value
        if "://" in value or "/" in value or "\\" in value:
            raise ValueError("build_time 不得包含 URL 或路径")
        return value


class ReadinessStatus(StrEnum):
    """服务整体就绪状态枚举。"""

    READY = "ready"
    DEGRADED = "degraded"
    NOT_READY = "not_ready"


class ReadinessCheckStatus(StrEnum):
    """单项就绪检查状态枚举。"""

    READY = "ready"
    DEGRADED = "degraded"
    NOT_READY = "not_ready"


class ReadinessCheck(StrictSchema):
    """单项脱敏就绪检查。

    字段:
        check_ref（str）表示稳定检查引用，不包含依赖名称、地址或路径。
        status（ReadinessCheckStatus）表示当前检查状态。
        required（bool）表示该检查为 ``not_ready`` 时是否使整体状态同为 ``not_ready``。
        reason_code（str）表示稳定脱敏原因码，不包含动态异常消息。
    """

    check_ref: str = Field(
        min_length=1,
        max_length=READINESS_CHECK_REF_MAX_LENGTH,
        description="脱敏检查引用",
    )
    status: ReadinessCheckStatus = Field(description="检查状态")
    required: bool = Field(description="是否属于必需检查")
    reason_code: str = Field(min_length=1, max_length=64, description="脱敏原因码")

    @field_validator("check_ref")
    @classmethod
    def _validate_check_ref(cls, value: str) -> str:
        """按中立 readiness 契约校验公开检查身份。

        参数:
            value（str）表示待公开的稳定检查引用。

        返回:
            str: 通过安全文本与统一 64 字符上限校验的引用。
        """

        return validate_readiness_check_ref(value)

    @field_validator("reason_code")
    @classmethod
    def _validate_reason_code(cls, value: str) -> str:
        """校验就绪原因码不包含环境信息。

        参数:
            value（str）表示稳定原因码。

        返回:
            str: 通过安全引用校验的原字段值。
        """

        return validate_safe_reference_text(value, "reason_code")


class ReadinessData(StrictSchema):
    """服务就绪探测 ``data`` 结构。

    字段:
        status（ReadinessStatus）表示全部检查聚合后的服务就绪状态。
        checked_at（datetime）表示服务端生成的 UTC 检查时间。
        checks（tuple[ReadinessCheck, ...]）表示有界、脱敏且顺序稳定的依赖检查集合。
    """

    status: ReadinessStatus = Field(description="服务就绪状态")
    checked_at: WireDateTime = Field(default_factory=now_utc, description="检查时间")
    checks: tuple[ReadinessCheck, ...] = Field(
        min_length=1,
        max_length=READINESS_CHECKS_MAX_COUNT,
        description="脱敏检查集合",
    )

    @model_validator(mode="after")
    def validate_aggregate_status(self) -> "ReadinessData":
        """校验整体状态与检查项严格一致。

        返回:
            ReadinessData: 聚合状态和检查项一致的就绪数据对象。

        异常:
            ValueError: 必需检查失败却未标记 ``not_ready``，或聚合状态夸大/贬低实际状态时抛出。
        """

        check_refs = tuple(check.check_ref for check in self.checks)
        if len(check_refs) != len(set(check_refs)):
            raise ValueError("checks 的 check_ref 必须全局唯一")
        expected = aggregate_readiness_status(self.checks)
        if self.status is not expected:
            raise ValueError(f"status 必须与 checks 聚合结果一致: {expected.value}")
        return self


def aggregate_readiness_status(checks: tuple[ReadinessCheck, ...]) -> ReadinessStatus:
    """按必需性聚合脱敏就绪检查状态。

    参数:
        checks（tuple[ReadinessCheck, ...]）表示需要聚合的检查项；非空校验由 ``ReadinessData`` 负责。

    返回:
        ReadinessStatus: 必需检查 ``not_ready`` 时返回 ``NOT_READY``；其余非 ready 项返回
        ``DEGRADED``；所有项 ready 时返回 ``READY``。
    """

    if any(check.required and check.status is ReadinessCheckStatus.NOT_READY for check in checks):
        return ReadinessStatus.NOT_READY
    if any(check.status is not ReadinessCheckStatus.READY for check in checks):
        return ReadinessStatus.DEGRADED
    return ReadinessStatus.READY
