"""校验工作器失败回执并传递有界异常位置，滤除异常正文、局部变量、绝对路径和业务载荷。"""

from __future__ import annotations

import json
import re
import sys
from contextlib import suppress
from pathlib import PurePath
from typing import Any, TypeGuard

_TASK_FAILURE_CODE = re.compile(r"[a-zA-Z][a-zA-Z0-9_.-]{0,127}")


def is_task_failure_code_v1(value: object) -> bool:
    """识别工作器回执中最长 128 字符的 ASCII 机器码。"""
    return isinstance(value, str) and _TASK_FAILURE_CODE.fullmatch(value) is not None


def is_task_failure_receipt_v1(value: object) -> TypeGuard[dict[str, Any]]:
    """核对工作器失败回执的完整字段、整数版本与机器码。"""
    return (
        isinstance(value, dict)
        and set(value) == {"schema_version", "state", "failure_code"}
        and type(value["schema_version"]) is int
        and value["schema_version"] == 1
        and value["state"] == "failed"
        and is_task_failure_code_v1(value["failure_code"])
    )


def failure_location_record_v1(error: BaseException) -> dict[str, object]:
    """只提取最多六个原因的最内层位置与系统错误号。"""
    causes: list[dict[str, object]] = []
    pending: list[BaseException] = [error]
    visited: set[int] = set()
    while pending and len(visited) < 6:
        current = pending.pop()
        if id(current) in visited:
            continue
        visited.add(id(current))
        frame = current.__traceback__
        if frame is not None:
            while frame.tb_next is not None:
                frame = frame.tb_next
            item: dict[str, object] = {
                "exception_type": type(current).__name__, "module": PurePath(frame.tb_frame.f_code.co_filename).name,
                "function": frame.tb_frame.f_code.co_name, "line": frame.tb_lineno,
            }
            if isinstance(current, OSError) and type(current.errno) is int and 0 <= current.errno <= 65535:
                item["errno"] = current.errno
            sqlstate = getattr(current, "sqlstate", None)
            if isinstance(sqlstate, str) and re.fullmatch(r"[0-9A-Z]{5}", sqlstate):
                item["sqlstate"] = sqlstate
            causes.append(item)
        if isinstance(current, BaseExceptionGroup):
            pending.extend(reversed(current.exceptions[:6 - len(visited)]))
        cause = current.__cause__ or (None if current.__suppress_context__ else current.__context__)
        if cause is not None:
            pending.append(cause)
    return {"diagnostic": "runtime_failure_location", "causes": causes}


def is_failure_location_record_v1(value: object) -> TypeGuard[dict[str, Any]]:
    """接收端只转发严格位置记录，拒绝额外字段及伪装成位置的正文。"""
    if not isinstance(value, dict) or set(value) != {"diagnostic", "causes"}:
        return False
    if value["diagnostic"] != "runtime_failure_location" or not isinstance(value["causes"], list):
        return False
    causes = value["causes"]
    if len(causes) > 6:
        return False
    required = {"exception_type", "module", "function", "line"}
    for item in causes:
        if not isinstance(item, dict) or not required.issubset(item) or set(item) - required - {"errno", "sqlstate"}:
            return False
        for name in ("exception_type", "module", "function"):
            if not isinstance(item[name], str) or re.fullmatch(r"[A-Za-z0-9_.<>]{1,160}", item[name]) is None:
                return False
        if type(item["line"]) is not int or not 1 <= item["line"] <= 100000:
            return False
        if "errno" in item and (type(item["errno"]) is not int or not 0 <= item["errno"] <= 65535):
            return False
        if "sqlstate" in item and (
            not isinstance(item["sqlstate"], str) or re.fullmatch(r"[0-9A-Z]{5}", item["sqlstate"]) is None
        ):
            return False
    return True


def write_failure_location_v1(error: BaseException) -> None:
    """输出一条安全诊断；构造和输出的普通异常不改变业务结果，进程中断继续传播。"""
    with suppress(Exception):
        sys.stderr.write(json.dumps(failure_location_record_v1(error)) + "\n")
