"""统一运维证据查询的时间、数量和公开文档合同。

本模块只定义纯数据合同，不读取宿主文件、PostgreSQL 或 Docker。所有机器输出都使用 UTC，详细查询必须
由安全 ``trace_id`` 锚定；汇总查询不允许借由任意字段扩大到业务明细检索。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final, Literal

from agent_contracts.foundation.references import is_safe_trace_reference, is_wire_safe_reference
from agent_contracts.foundation.safety import validate_safe_reference_text
from agent_contracts.observability.audit import AUDIT_RETENTION_SECONDS

EVIDENCE_QUERY_SCHEMA: Final[str] = "lyraflockEvidenceQuery/v7"
EVIDENCE_OTLP_SCHEMA: Final[str] = "lyraflockEvidenceOtlp/v1"
EVIDENCE_SUMMARY_SCHEMA: Final[str] = "lyraflockEvidenceSummary/v7"
EVIDENCE_EMISSION_GUARANTEE: Final[str] = "best_effort"

DEFAULT_EVIDENCE_SINCE: Final[str] = "24h"
DEFAULT_EVIDENCE_LIMIT: Final[int] = 500
MAX_EVIDENCE_LIMIT: Final[int] = 1000
MAX_EVIDENCE_WINDOW: Final[timedelta] = timedelta(days=7)
MAX_EVIDENCE_DETAIL_BYTES: Final[int] = 28 * 1024 * 1024

EvidenceSourceStatus = Literal["complete", "partial", "unavailable", "disabled", "not_applicable"]

_DURATION_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"^(?:(?P<days>[1-9][0-9]?)d)?(?:(?P<hours>[1-9][0-9]{0,3})h)?"
    r"(?:(?P<minutes>[1-9][0-9]?)m)?(?:(?P<seconds>[1-9][0-9]?)s)?$"
)
_RFC3339_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]{1,9})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])$"
)


class EvidenceRequestError(ValueError):
    """携带稳定错误码、且不保存未信任参数原文的查询合同错误。"""

    def __init__(self, code: str) -> None:
        """保存固定错误码。

        参数:
            code（str）表示 CLI 可稳定分类的证据查询错误码。
        """

        self.code = code
        super().__init__(code)


@dataclass(frozen=True, slots=True)
class ActiveEvidenceRuntimeConfig:
    """活动 resolved env 中的 PostgreSQL 审计保留期；无法证明的值表示为 ``None``。"""

    audit_retention_seconds: int | None

    def __post_init__(self) -> None:
        """拒绝非整数或偏离固定七天的 PostgreSQL 保留期。"""

        value = self.audit_retention_seconds
        if value is not None and (type(value) is not int or value != AUDIT_RETENTION_SECONDS):
            raise ValueError("PostgreSQL evidence 审计保留期必须精确等于固定七天")


@dataclass(frozen=True, slots=True)
class EvidenceRequest:
    """一次已闭合的证据查询窗口。

    ``trace_id`` 为空仅表示聚合查询；详细事件查询必须在构造时要求非空。
    """

    trace_id: str | None
    since: datetime
    until: datetime
    limit: int

    @property
    def since_text(self) -> str:
        """返回规范 UTC 起点文本。

        返回:
            str: 不损失微秒边界、以 ``Z`` 结尾的查询起点。
        """

        return evidence_utc_text(self.since)

    @property
    def until_text(self) -> str:
        """返回规范 UTC 终点文本。

        返回:
            str: 不损失微秒边界、以 ``Z`` 结尾的查询终点。
        """

        return evidence_utc_text(self.until)

    @property
    def docker_since(self) -> str:
        """返回可直接交给已治理 Docker 日志边界的 RFC3339 起点。

        返回:
            str: 与证据窗口起点一致的规范 UTC 文本。
        """

        return self.since_text


def build_evidence_request(
    *,
    trace_id: str | None,
    since: str | None,
    until: str | None,
    limit: int,
    require_trace: bool,
    now: datetime | None = None,
) -> EvidenceRequest:
    """验证并规范化一次证据查询。

    参数:
        trace_id（str | None）表示详细查询唯一允许的业务关联锚点。
        since（str | None）表示 ``d/h/m/s`` 相对窗口或 RFC3339 起点。
        until（str | None）表示可选 RFC3339 终点；省略时使用当前 UTC。
        limit（int）表示最终公开事件上限。
        require_trace（bool）表示当前入口是否为详细事件查询。
        now（datetime | None）表示测试可冻结的当前时刻。

    返回:
        EvidenceRequest: UTC、窗口和数量均闭合的不可变查询。

    异常:
        EvidenceRequestError: trace、时间、窗口或数量不符合公开合同时抛出。
    """

    if require_trace and trace_id is None:
        raise EvidenceRequestError("EVIDENCE_TRACE_REQUIRED")
    if trace_id is not None and not is_safe_trace_reference(trace_id):
        raise EvidenceRequestError("EVIDENCE_TRACE_INVALID")
    if type(limit) is not int or not 1 <= limit <= MAX_EVIDENCE_LIMIT:
        raise EvidenceRequestError("EVIDENCE_LIMIT_INVALID")

    current = _aware_utc(now or datetime.now(UTC), code="EVIDENCE_NOW_INVALID")
    end = current if until is None else _parse_rfc3339(until, code="EVIDENCE_UNTIL_INVALID")
    start_value = DEFAULT_EVIDENCE_SINCE if since is None else since
    duration = _parse_duration(start_value)
    try:
        start = end - duration if duration is not None else _parse_rfc3339(start_value, code="EVIDENCE_SINCE_INVALID")
    except OverflowError as exc:
        raise EvidenceRequestError("EVIDENCE_WINDOW_INVALID") from exc
    if start >= end:
        raise EvidenceRequestError("EVIDENCE_WINDOW_INVALID")
    if end - start > MAX_EVIDENCE_WINDOW:
        raise EvidenceRequestError("EVIDENCE_WINDOW_TOO_LARGE")
    if end > current:
        raise EvidenceRequestError("EVIDENCE_UNTIL_IN_FUTURE")
    return EvidenceRequest(trace_id=trace_id, since=start, until=end, limit=limit)


def source_status_document(
    status: EvidenceSourceStatus,
    *,
    code: str | None = None,
    scanned: int = 0,
    matched: int = 0,
    truncated: bool = False,
) -> dict[str, object]:
    """构造字段闭合的单来源读取状态。

    参数:
        status（EvidenceSourceStatus）表示来源读取的闭集结果；不可用与关闭不会伪装成完成。
        code（str | None）表示 partial、unavailable 或 disabled 的稳定原因码；正常完成时省略。
        scanned（int）表示来源实际检查的行、文件或日志文档数量。
        matched（int）表示当前投影口径内命中的记录数量。
        truncated（bool）表示来源自身是否因保留或读取上限而无法覆盖完整窗口。

    返回:
        dict[str, object]: 仅含状态、稳定码、两个计数和截断标志的机器文档。

    异常:
        ValueError: 状态、计数、截断标志或原因码不符合闭集合同时抛出。
    """

    if status not in {"complete", "partial", "unavailable", "disabled", "not_applicable"}:
        raise ValueError("证据来源状态不在闭集")
    if type(scanned) is not int or scanned < 0 or type(matched) is not int or matched < 0:
        raise ValueError("证据来源计数必须是非负整数")
    if type(truncated) is not bool:
        raise ValueError("证据来源截断标记必须是 bool")
    if code is not None and not is_wire_safe_reference(code, maximum=128):
        raise ValueError("证据来源错误码不是安全引用")
    return {
        "status": status,
        "code": code,
        "scanned": scanned,
        "matched": matched,
        "truncated": truncated,
    }


def is_evidence_safe_reference(
    value: object,
    *,
    maximum: int = 256,
) -> bool:
    """判断通用来源引用同时满足 SafeRef 与中央凭据形态拒绝规则。

    参数:
        value（object）表示来自 release、PostgreSQL 或 stdout 的未信任引用候选。
        maximum（int）表示当前通用引用允许的最大长度，必须位于中央 Wire SafeRef 上限内。

    返回:
        bool: 值同时满足字符/长度边界且不具 token、JWT、URL、路径或连接材料形态时返回 ``True``。

    异常:
        ValueError: ``maximum`` 不是中央 Wire SafeRef 允许的长度时由同一合同抛出。

    边界:
        字段已有更强类型前缀时，调用方仍须先使用对应中央 validator；本函数只负责没有专属
        identity 合同的 plan、service 或稳定状态引用。
    """

    if not is_wire_safe_reference(value, maximum=maximum):
        return False
    try:
        validate_safe_reference_text(value, "evidence_reference")
    except ValueError:
        return False
    return True


def _parse_duration(value: str) -> timedelta | None:
    """解析公开证据查询使用的正整数 ``d/h/m/s`` duration。

    参数:
        value（str）表示可能是相对时长、也可能是 RFC3339 起点的原始 ``since`` 值。

    返回:
        timedelta | None: 合法相对时长返回时间差；非 duration 形态返回 ``None`` 交由时间解析器处理。

    异常:
        EvidenceRequestError: duration 形态存在但分钟、秒或总窗口越界时抛出。
    """

    if not isinstance(value, str):
        raise EvidenceRequestError("EVIDENCE_SINCE_INVALID")
    matched = _DURATION_PATTERN.fullmatch(value)
    if matched is None or not any(matched.groupdict().values()):
        return None
    days = int(matched.group("days") or 0)
    hours = int(matched.group("hours") or 0)
    minutes = int(matched.group("minutes") or 0)
    seconds = int(matched.group("seconds") or 0)
    if minutes >= 60 or seconds >= 60:
        raise EvidenceRequestError("EVIDENCE_SINCE_INVALID")
    duration = timedelta(days=days, hours=hours, minutes=minutes, seconds=seconds)
    if duration <= timedelta(0) or duration > MAX_EVIDENCE_WINDOW:
        raise EvidenceRequestError("EVIDENCE_WINDOW_TOO_LARGE")
    return duration


def _parse_rfc3339(value: str, *, code: str) -> datetime:
    """解析带显式时区的 RFC3339 文本并统一为 UTC。

    参数:
        value（str）表示待解析且必须携带 ``Z`` 或数字偏移的时间文本。
        code（str）表示解析失败时返回给调用入口的稳定分类码。

    返回:
        datetime: 已转换为 UTC 的有时区时间。

    异常:
        EvidenceRequestError: 文本形态、日历值或时区不合法时抛出。
    """

    try:
        return normalize_evidence_rfc3339_timestamp(value)
    except ValueError as exc:
        raise EvidenceRequestError(code) from exc


def normalize_evidence_rfc3339_timestamp(value: object) -> datetime:
    """按 RFC3339 合同解析来源与查询时间。

    参数:
        value（object）表示查询参数、stdout 或 PostgreSQL 中的未信任时间候选。

    返回:
        datetime: 转换到 UTC 并规范到微秒精度；7–9 位小数由标准库稳定截断。

    异常:
        ValueError: 文本、日历或时区非法，或对应 UTC 时间超出可表示范围时抛出。
    """

    if not isinstance(value, str) or len(value) > 64 or _RFC3339_PATTERN.fullmatch(value) is None:
        raise ValueError("evidence timestamp 必须是带时区 RFC3339")
    normalized = f"{value[:-1]}+00:00" if value.endswith("Z") else value
    parsed = datetime.fromisoformat(normalized)
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("evidence timestamp 必须携带有效时区")
    try:
        return parsed.astimezone(UTC)
    except OverflowError as exc:
        raise ValueError("timestamp 对应的 UTC 时间超出可表示范围") from exc


def _aware_utc(value: datetime, *, code: str) -> datetime:
    """要求有时区时间并转换到 UTC。

    参数:
        value（datetime）表示待规范化的时间对象。
        code（str）表示缺失有效时区时使用的稳定错误码。

    返回:
        datetime: 保持同一瞬时、时区统一为 UTC 的时间对象。

    异常:
        EvidenceRequestError: 输入是朴素时间或无法计算 UTC 偏移时抛出。
    """

    if value.tzinfo is None or value.utcoffset() is None:
        raise EvidenceRequestError(code)
    return value.astimezone(UTC)


def evidence_utc_text(value: datetime) -> str:
    """返回保留已解析微秒精度、以 ``Z`` 结尾的 UTC 文本。

    参数:
        value（datetime）表示已经具备有效时区的查询边界。

    返回:
        str: 适用于证据机器合同与 Docker 时间参数的规范文本；有微秒时完整保留，整秒不追加
        无意义小数位。
    """

    utc_value = value.astimezone(UTC)
    timespec = "microseconds" if utc_value.microsecond else "seconds"
    return utc_value.isoformat(timespec=timespec).replace("+00:00", "Z")


__all__ = [
    "ActiveEvidenceRuntimeConfig",
    "DEFAULT_EVIDENCE_LIMIT",
    "DEFAULT_EVIDENCE_SINCE",
    "EVIDENCE_EMISSION_GUARANTEE",
    "EVIDENCE_QUERY_SCHEMA",
    "EVIDENCE_OTLP_SCHEMA",
    "EVIDENCE_SUMMARY_SCHEMA",
    "EvidenceRequest",
    "EvidenceRequestError",
    "MAX_EVIDENCE_LIMIT",
    "MAX_EVIDENCE_WINDOW",
    "build_evidence_request",
    "evidence_utc_text",
    "is_evidence_safe_reference",
    "normalize_evidence_rfc3339_timestamp",
    "source_status_document",
]
