"""对话工具结果的 JSON 路径定位与有界分页。"""

from dataclasses import dataclass
from itertools import islice

from pydantic import JsonValue

from agent_contracts.foundation.strict_json import canonical_json_bytes
from app.application.tasks.models import ExecutionRound

RESULT_PAGE_MAX_BYTES = 64 * 1024
RESULT_PAGE_TOO_LARGE_GUIDANCE = "结果页超过大小上限，请减少每页数量；单项仍超限时请选择更深的结果字段。"


class InvalidResultPage(ValueError):
    """请求路径或分页范围不属于原结果；与持久证据损坏分开处理。"""


class ResultPageTooLarge(InvalidResultPage):
    """请求范围超过结果读取预算；只暴露固定指引，不携带业务数据。"""


@dataclass(frozen=True, slots=True)
class ToolResultLocation:
    """授权前可读的原步骤元数据；不包含业务输入或结果正文。"""

    task_ref: str
    step_ref: str
    round: ExecutionRound
    tool_ref: str
    operation_id: str


def resolve_result_value(value: JsonValue, path: tuple[str | int, ...]) -> JsonValue:
    """按 JSON 类型精确定位；不投影或裁剪业务值。"""
    current = value
    for part in path:
        if isinstance(current, dict):
            if not isinstance(part, str) or part not in current:
                raise ValueError("result_page_path_invalid")
            current = current[part]
        elif isinstance(current, list):
            if type(part) is not int or not 0 <= part < len(current):
                raise ValueError("result_page_path_invalid")
            current = current[part]
        else:
            raise ValueError("result_page_path_invalid")
    return current


def page_result_value(value: JsonValue, path: tuple[str | int, ...], start: int,
                      limit: int) -> tuple[JsonValue, int, int]:
    """按精确路径读取并限制页面字节数；超限要求调用方选择更小的范围。"""
    try:
        current = resolve_result_value(value, path)
    except ValueError as error:
        raise InvalidResultPage("result_page_path_invalid") from error
    total = len(current) if isinstance(current, dict | list | str) else 1
    if type(start) is not int or type(limit) is not int or not 0 <= start <= total or not 1 <= limit <= 16000:
        raise InvalidResultPage("result_page_cursor_invalid")
    end = min(total, start + limit)
    selected: JsonValue
    if isinstance(current, dict):
        selected = dict(islice(current.items(), start, end))
    elif isinstance(current, list | str):
        selected = current[start:end]
    elif start == 0:
        selected = current
    else:
        raise InvalidResultPage("result_page_scalar_cursor_invalid")
    if len(canonical_json_bytes(selected)) > RESULT_PAGE_MAX_BYTES:
        raise ResultPageTooLarge("result_page_too_large")
    return selected, end, total
