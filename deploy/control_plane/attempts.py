"""核验候选与正式部署尝试的身份、状态转换与重试条件。"""

from __future__ import annotations

import datetime as dt
from collections.abc import Mapping
from typing import Any, Final, TypedDict

from deploy.control_plane.contracts import (
    DeploymentRunStatus,
)
from deploy.control_plane.diagnostics import (
    control_error,
)
from deploy.control_plane.phase_journal import initialize_promotion, promotion_untouched

_CANDIDATE_VALIDATION_ATTEMPT_SCHEMA: Final[str] = "lyraflockDeploymentCandidateValidationAttempt/v1"
_PROMOTION_ATTEMPT_SCHEMA: Final[str] = "lyraflockDeploymentPromotionAttempt/v1"


def utc_now() -> str:
    """返回当前 UTC 时刻的规范 RFC 3339 文本（str）。"""

    return dt.datetime.now(dt.UTC).isoformat().replace("+00:00", "Z")


def valid_readiness_timestamp(value: object) -> bool:
    """判断发布检查时间是否为含时区的合法文本。

    参数:
        value（object）表示 journal 中未知的发布检查时间字段。

    返回:
        bool: 值是可解析且包含 UTC 偏移的 ISO 8601 文本时返回 ``True``。
    """

    if not isinstance(value, str):
        return False
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    return parsed.utcoffset() is not None


class _AttemptIdentity(TypedDict):
    """定义候选验收与正式发布尝试共享的强类型身份字段。"""

    schema: str
    sequence: int
    started_at: str


def _validated_attempt_identity(
    value: object,
    *,
    schema: str,
    error_code: str,
    error_key: str,
    error_reason: str,
) -> _AttemptIdentity | None:
    """校验发布与候选验收尝试的共同结构，保留各自 Schema 和诊断。"""

    if value is None:
        return None
    if isinstance(value, Mapping) and set(value) == {"schema", "sequence", "started_at"}:
        sequence = value.get("sequence")
        started_at = value.get("started_at")
        if not (
            value.get("schema") != schema
            or isinstance(sequence, bool)
            or not isinstance(sequence, int)
            or sequence <= 0
            or not isinstance(started_at, str)
            or not started_at
        ):
            return {"schema": schema, "sequence": sequence, "started_at": started_at}
    raise control_error(error_code, error_key, error_reason, "保持服务状态并核对原始 run journal")


def validated_promotion_attempt(value: object) -> _AttemptIdentity | None:
    """验证当前正式发布尝试身份，允许 candidate 尚未开始 promotion。

    参数:
        value（object）表示 run journal 中尚未信任的正式发布尝试文档。

    返回:
        _AttemptIdentity | None: 字段闭合且序号为正整数的尝试身份；未提供身份时返回 ``None``，
        由调用方按当前阶段判断是否允许缺失。

    异常:
        DeploymentControlError: 已存在文档的 Schema、字段、序号或起点非法时抛出。
    """

    return _validated_attempt_identity(
        value,
        schema=_PROMOTION_ATTEMPT_SCHEMA,
        error_code="PROMOTION_JOURNAL_DRIFT",
        error_key="promotion attempt",
        error_reason="正式发布尝试身份结构非法",
    )


def new_promotion_attempt_document(sequence: int) -> _AttemptIdentity:
    """按紧跟归档历史的单调序号和当前 UTC 起点创建正式发布尝试身份。"""

    return {
        "schema": _PROMOTION_ATTEMPT_SCHEMA,
        "sequence": sequence,
        "started_at": utc_now(),
    }


def validated_candidate_validation_attempt(
    value: object,
) -> _AttemptIdentity | None:
    """验证候选动态验收与正式发布尝试共享的单调身份。

    参数:
        value（object）表示 run journal 中尚未信任的候选验收尝试文档。

    返回:
        _AttemptIdentity | None: 字段闭合且序号为正整数的身份；未提供身份时返回 ``None``。

    异常:
        DeploymentControlError: 已存在文档的 Schema、字段、序号或起点非法时抛出。
    """

    return _validated_attempt_identity(
        value,
        schema=_CANDIDATE_VALIDATION_ATTEMPT_SCHEMA,
        error_code="CANDIDATE_VALIDATION_ATTEMPT_DRIFT",
        error_key="candidate validation attempt",
        error_reason="候选动态验收尝试身份结构非法",
    )


def new_candidate_validation_attempt_document(
    sequence: int,
) -> _AttemptIdentity:
    """用候选验收与正式发布共享的单调序号、当前 UTC 起点创建候选动态验收身份。"""

    return {
        "schema": _CANDIDATE_VALIDATION_ATTEMPT_SCHEMA,
        "sequence": sequence,
        "started_at": utc_now(),
    }


def require_candidate_validation_attempt(run: Mapping[str, Any]) -> None:
    """要求原候选验收身份紧跟归档历史，并与已登记正式发布尝试共享序号。"""

    promotion_attempt = validated_promotion_attempt(run.get("promotion_attempt"))
    candidate_attempt = validated_candidate_validation_attempt(
        run.get("candidate_validation_attempt"),
    )
    if (
        candidate_attempt is None
        or candidate_attempt["sequence"] != 1
        or (promotion_attempt is not None and promotion_attempt["sequence"] != 1)
    ):
        raise control_error(
            "CANDIDATE_VALIDATION_ATTEMPT_DRIFT",
            "candidate validation attempt",
            "原候选动态验收身份缺失，或未与首装尝试闭合",
            "保持服务状态并核对原始 run journal",
        )


def ensure_promotion_attempt(run: dict[str, Any]) -> bool:
    """只为尚无发布记录的首次候选通过态创建身份；续跑与重验必须保留原尝试身份。

    修改当前 plan 独占的 journal；新建正式发布身份时返回 True，候选验收身份必须已存在。
    已开始的尝试缺失身份、候选态残留正式阶段或尝试序号不闭合时抛出 DeploymentControlError。
    """

    from deploy.control_plane.contracts import validate_persisted_operational_warning_fields

    try:
        validate_persisted_operational_warning_fields(run)
    except ValueError as exc:
        raise control_error(
            "PROMOTION_JOURNAL_DRIFT", "promotion warnings", "安装告警证据无效", "核对原始安装记录",
        ) from exc
    attempt = validated_promotion_attempt(run.get("promotion_attempt"))
    if run.get("status") == DeploymentRunStatus.CANDIDATE_PASSED.value and not promotion_untouched(run):
        raise control_error(
            "PROMOTION_JOURNAL_DRIFT",
            "deployment run status",
            "候选通过状态携带正式发布阶段残留",
            "不要覆盖 journal；核对原 plan 的正式阶段残留与运行对象",
        )
    if attempt is None:
        if (
            run.get("status") != DeploymentRunStatus.CANDIDATE_PASSED.value
            or run.get("promotion_readiness") is not None
            or run.get("promotion_confirmation") is not None
        ):
            raise control_error(
                "PROMOTION_JOURNAL_DRIFT",
                "promotion attempt",
                "已开始的正式发布或候选重验缺少原尝试身份",
                "保持服务状态并核对原始 run journal",
            )
    elif int(attempt["sequence"]) != 1:
        raise control_error(
            "PROMOTION_JOURNAL_DRIFT",
            "promotion attempt",
            "每个安装计划仅允许一次正式发布尝试",
            "保持服务状态并核对原始 run journal",
        )
    require_candidate_validation_attempt(run)
    if attempt is None:
        initialize_promotion(run)
        run["promotion_attempt"] = new_promotion_attempt_document(1)
    return attempt is None
