"""从宿主工作台后端的 systemd journal 读取历史并持续跟随脱敏日志。"""

from __future__ import annotations

import hashlib
import json
import os
import re
import selectors
import subprocess
import time
import tomllib
from collections.abc import Callable, Iterator, Mapping
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path

from agent_contracts.deployment.runtime_layout import HOST_JOURNALCTL_EXECUTABLE_PATH
from agent_contracts.observability.journal_cursor import JOURNAL_POSITION, decode_journal_cursor, encode_journal_cursor
from deploy import log_streams
from deploy.control_plane.contracts import WORKBENCH_LOG_EVENT_SCHEMA, CommandRunner, DeploymentControlError
from deploy.control_plane.diagnostics import control_error
from deploy.evidence_contracts import evidence_utc_text, normalize_evidence_rfc3339_timestamp
from scripts.common.repository_layout import REPOSITORY_ROOT
from scripts.common.repository_outputs import read_required_repository_text_file

_SERVICE_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.@:-]*\.service")


def _journal_selection(runner: CommandRunner) -> tuple[str, str]:
    """用发布配置选定 unit，再从 systemd 的同次观察取得规范名称和日志命名空间。"""

    try:
        source = read_required_repository_text_file(REPOSITORY_ROOT, Path("pyproject.toml"))
        unit = tomllib.loads(source)["tool"]["lyraflock"]["operator"]["workbench-log-unit"]
        if not isinstance(unit, str) or not _SERVICE_NAME.fullmatch(unit):
            raise ValueError
    except (KeyError, OSError, TypeError, ValueError) as exc:
        raise control_error("WORKBENCH_LOG_UNIT_INVALID", "workbench", "工作台日志服务配置无效",
                          "核对 tool.lyraflock.operator.workbench-log-unit") from exc
    result = runner.run(("systemctl", "show", "--property=LoadState,Id,LogNamespace", "--", unit), check=False)
    fields = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
    namespace = fields.get("LogNamespace", "")
    canonical_unit = fields.get("Id", "")
    if (
        result.returncode or result.stdout_truncated or fields.get("LoadState") != "loaded"
        or not _SERVICE_NAME.fullmatch(canonical_unit) or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", namespace)
    ):
        raise control_error("WORKBENCH_JOURNAL_UNAVAILABLE", "workbench", "工作台服务或专用日志命名空间不可用",
                          "核对配置的 systemd 服务与 LogNamespace")
    return canonical_unit, namespace


def _journal_event(
    row: Mapping[str, object], trace_id: str | None,
) -> Mapping[str, object] | None:
    """将 journal 微秒时间与应用消息投影到工作台事件，保留同一来源的 Trace 筛选。"""

    try:
        micros = row["__REALTIME_TIMESTAMP"]
        if not isinstance(micros, str) or not re.fullmatch(r"[0-9]{1,20}", micros):
            raise ValueError
        timestamp = datetime(1970, 1, 1, tzinfo=UTC) + timedelta(microseconds=int(micros))
        message = row["MESSAGE"]
        if isinstance(message, list):
            message = bytes(message).decode("utf-8", errors="replace")
        if not isinstance(message, str):
            raise ValueError
    except (KeyError, TypeError, ValueError, OverflowError, RecursionError) as exc:
        raise control_error("WORKBENCH_JOURNAL_RECORD_INVALID", "workbench", "无法解析工作台 journal 事件",
                          "核对该服务的 journal 时间和 MESSAGE 字段") from exc
    projected = log_streams.redacted_log_payload(message, trace_id)
    if projected is None:
        return None
    return log_streams.bounded_log_document(
        {"schema": WORKBENCH_LOG_EVENT_SCHEMA, "service": "workbench",
         "journal_timestamp": evidence_utc_text(timestamp)},
        *projected,
    )


def workbench_log_events(
    runner: CommandRunner, *, tail: int | None, since: str | None, follow: bool, trace_id: str | None,
    until: str | None = None, after_cursor: str | None = None,
) -> Iterator[Mapping[str, object]]:
    """一次打开目标 journal，以相同的筛选和脱敏规则连续读取历史与新增记录。"""

    log_streams.validate_log_arguments(tail=tail, since=since, until=until, trace_id=trace_id)
    unit, namespace = _journal_selection(runner)
    resume = None
    anchor = None
    if tail is None and not follow and since is not None:
        identity = hashlib.sha256(json.dumps([unit, namespace, trace_id, since, until]).encode()).hexdigest()
        if after_cursor is not None:
            try:
                page = decode_journal_cursor(after_cursor, query=identity, direction="newer")
                until = evidence_utc_text(normalize_evidence_rfc3339_timestamp(page["until"]))
                anchor = page["cursor"]
            except ValueError as exc:
                raise control_error("WORKBENCH_LOG_CURSOR_INVALID", "workbench", "续查游标与查询条件不匹配",
                                  "使用原来源、反馈号和时间参数") from exc
        until = until or evidence_utc_text(datetime.now(UTC))
        resume = partial(encode_journal_cursor, query=identity, since=since, until=until, direction="newer")
    arguments = [str(HOST_JOURNALCTL_EXECUTABLE_PATH), "--no-pager", "--all", "--output=json",
                 "--output-fields=__CURSOR,MESSAGE", f"--namespace={namespace}"]
    if tail is not None:
        arguments.append(f"--lines={tail}")
    # 有起点时 journalctl 从窗口首行计数。反向读取才能选出最近的 N 行。
    reverse = tail is not None and since is not None and not follow
    if reverse:
        arguments.append("--reverse")
    if until is not None:
        arguments.append("--until=" + normalize_evidence_rfc3339_timestamp(until).strftime("%Y-%m-%d %H:%M:%S.%f UTC"))
    if anchor is not None:
        arguments.append("--cursor=" + anchor)
    elif since is not None:
        start = ("-" + since if since[-1] in "hms" else
                 normalize_evidence_rfc3339_timestamp(since).strftime("%Y-%m-%d %H:%M:%S.%f UTC"))
        arguments.append("--since=" + start)
    if follow:
        arguments.append("--follow")
    arguments.append("_SYSTEMD_UNIT=" + unit)
    try:
        with subprocess.Popen(arguments, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              env=runner.control_environment) as process:
            try:
                events = _read_journal(process, follow, trace_id, anchor=anchor, resume=resume)
                if reverse:
                    newest_first: list[Mapping[str, object]] = []
                    try:
                        newest_first.extend(events)
                    except (DeploymentControlError, OSError, subprocess.TimeoutExpired):
                        yield from reversed(newest_first)
                        raise
                    yield from reversed(newest_first)
                else:
                    yield from events
            finally:
                if process.poll() is None:
                    process.kill()
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise _journal_read_error() from exc


def _journal_read_error() -> DeploymentControlError:
    """归一化宿主读取错误，避免将工具标准错误中的现场数据写入诊断。"""

    return control_error("WORKBENCH_JOURNAL_READ_FAILED", "workbench", "读取工作台 journal 失败",
                       "核对 journalctl、工作台日志权限与存储状态")


def _read_journal(
    process: subprocess.Popen[bytes], follow: bool, trace_id: str | None, *,
    anchor: str | None, resume: Callable[[str], str] | None,
) -> Iterator[Mapping[str, object]]:
    """在有限读取期限内分块拆行；跟随期间保留单行上限并单独处理工具错误。"""

    assert process.stdout is not None and process.stderr is not None
    state = log_streams.LogLineBuffer("workbench", limit_code="WORKBENCH_JOURNAL_LIMIT_EXCEEDED")
    deadline = None if follow else time.monotonic() + log_streams.FINITE_LOG_TIMEOUT_SECONDS
    if follow:
        state.maximum_total_bytes = None
    last: str | None = None

    def limited() -> DeploymentControlError:
        action = ("在原命令追加 --after-cursor " + resume(last) if resume and last
                  else "缩短起止时间范围后重试")
        return control_error("WORKBENCH_JOURNAL_WINDOW_PARTIAL", "workbench", "时间窗读取达到预算", action)

    def lost() -> DeploymentControlError:
        return control_error("WORKBENCH_JOURNAL_CURSOR_LOST", "workbench", "原日志位置已不可见",
                           "缩小时间范围重新查询，原位置之前的保留覆盖未知")

    with selectors.DefaultSelector() as selector:
        selector.register(process.stdout, selectors.EVENT_READ)
        selector.register(process.stderr, selectors.EVENT_READ)
        while selector.get_map():
            remaining = None if deadline is None else deadline - time.monotonic()
            if remaining is not None and remaining <= 0:
                raise limited()
            for key, _events in selector.select(remaining):
                chunk = os.read(key.fd, log_streams.LOG_READ_CHUNK_BYTES)
                if not chunk:
                    selector.unregister(key.fd)
                    continue
                if key.fileobj is process.stderr:
                    raise _journal_read_error()
                try:
                    lines = state.feed(chunk)
                except DeploymentControlError:
                    if state.maximum_total_bytes is not None and state.total_bytes > state.maximum_total_bytes:
                        raise limited() from None
                    raise
                for line in lines:
                    try:
                        row = json.loads(line)
                        if not isinstance(row, dict):
                            raise ValueError
                    except (ValueError, RecursionError) as exc:
                        raise _journal_read_error() from exc
                    raw = row.get("__CURSOR")
                    if anchor is not None:
                        if raw != anchor:
                            raise lost()
                        anchor = None
                        last = raw
                        continue
                    event = _journal_event(row, trace_id)
                    last = raw if isinstance(raw, str) and JOURNAL_POSITION.fullmatch(raw) else None
                    if event is not None:
                        yield event
    if anchor is not None:
        raise lost()
    if state.pending or process.wait(timeout=log_streams.LOG_CLEANUP_TIMEOUT_SECONDS) != 0:
        raise _journal_read_error()
