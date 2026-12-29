"""校验日志查询、投影有界脱敏事件，采集并回收容器日志进程。"""

from __future__ import annotations

import heapq
import json
import queue
import re
import subprocess
import sys
import threading
import time
from collections.abc import Generator, Iterable, Mapping, Sequence
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass, field
from typing import Final, Literal

from agent_contracts.deployment.container import DEPLOYMENT_SERVICE_ROLES, DeploymentServiceRole
from agent_contracts.foundation.references import is_safe_trace_reference
from agent_contracts.observability.diagnostics import (
    DiagnosticEventName,
    diagnostic_event_level_v1,
    sanitize_diagnostic_value,
    stronger_log_level_v1,
)
from agent_contracts.observability.http import HTTP_LOG_LEVEL_VALUES
from agent_contracts.observability.service_logs import caddy_access_event_v1
from deploy.control_plane.contracts import LOG_EVENT_SCHEMA, DeploymentControlError
from deploy.control_plane.diagnostics import control_error
from deploy.evidence_contracts import normalize_evidence_rfc3339_timestamp
from deploy.json_contract import canonical_json_bytes
from scripts.operations.edge_security.runtime import EdgeSecurityError, resolve_host_control_executable

_MAX_LOG_EVENT_BYTES: Final[int] = 4 * 1024 * 1024
_JSON_STRUCTURE = re.compile(r'[][{}]|"[^"\\]*+(?:\\.[^"\\]*+)*+(?:"|\\?\Z)', re.DOTALL)
_JSON_FIELD_SEPARATOR = re.compile(r"[ \t\r\n]*:[ \t\r\n]*")
MAX_LOG_TAIL: Final[int] = 5000
_MAX_RAW_LOG_LINE_BYTES: Final[int] = 4 * 1024 * 1024
_MAX_RAW_LOG_TOTAL_BYTES: Final[int] = 512 * 1024 * 1024
LOG_READ_CHUNK_BYTES: Final[int] = 64 * 1024
LOG_CLEANUP_TIMEOUT_SECONDS: Final[float] = 5.0
FINITE_LOG_TIMEOUT_SECONDS: Final[int] = 60
_LOG_PROCESS_TERMINATE_GRACE_SECONDS: Final[float] = 0.1
_LOG_DURATION_PATTERN: Final[re.Pattern[str]] = re.compile(r"(?:(?:0|[1-9][0-9]{0,9})(?:h|m|s)){1,3}")
_LOG_DURATION_COMPONENT_PATTERN: Final[re.Pattern[str]] = re.compile(r"(?P<count>0|[1-9][0-9]{0,9})(?P<unit>h|m|s)")
_LOG_DURATION_UNIT_SECONDS: Final[Mapping[str, int]] = {
    "h": 60 * 60,
    "m": 60,
    "s": 1,
}
_MAX_GO_DURATION_SECONDS: Final[int] = ((1 << 63) - 1) // 1_000_000_000
_DOCKER_TIMESTAMP_PATTERN_TEXT: Final[str] = r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,9})?Z"
_DOCKER_LOG_TIMESTAMP_PATTERN: Final[re.Pattern[str]] = re.compile(
    rf"(?P<timestamp>{_DOCKER_TIMESTAMP_PATTERN_TEXT}) (?P<message>.*)",
    re.DOTALL,
)


@dataclass(slots=True)
class _RawLogBudget:
    """保存有限多服务查询共享的原始字节上限与已消费量。

    有限归并由同一线程推进，因此无需锁；持续跟随不使用此预算。"""

    maximum_bytes: int
    consumed_bytes: int = 0


@dataclass(frozen=True, slots=True)
class _DockerLogChunk:
    """在线程与调用方之间传递一个有界日志块或流终态。"""

    process: subprocess.Popen[bytes]
    kind: Literal["data", "eof", "error"]
    payload: bytes = b""


def validate_log_arguments(
    *,
    tail: int | None,
    since: str | None,
    trace_id: str | None,
    until: str | None = None,
) -> None:
    """验证历史范围、事件数和关联标识。

    参数:
        tail 表示筛选前的最近行数。按号查询有起点的有限时间窗允许省略取尾。
        since（str | None）表示可选的非零 h/m/s 降序整数组合或带时区 RFC3339 起点。
        trace_id 表示后端或网关响应中可查询的 Trace。
        until（str | None）表示仅供有限读取使用的可选 RFC3339 终点。
    """

    if not (tail is None and since is not None) and (
        type(tail) is not int or not 1 <= tail <= MAX_LOG_TAIL
    ):
        raise control_error(
            "LOG_TAIL_INVALID",
            "tail",
            "日志行数必须位于 1 到 5000",
            "使用有效的 --tail 参数",
        )
    if since is not None and not _valid_log_since(since):
        raise control_error(
            "LOG_SINCE_INVALID",
            "since",
            "日志时间范围格式不受支持",
            "使用非零 h/m/s 降序整数组合（如 1h30m）或带时区 RFC3339 时间",
        )
    if until is not None:
        try:
            normalize_evidence_rfc3339_timestamp(until)
        except ValueError as exc:
            raise control_error(
                "LOG_UNTIL_INVALID",
                "until",
                "日志时间终点格式不受支持",
                "使用带显式时区的 RFC3339 时间",
            ) from exc
    if trace_id is not None and not is_safe_trace_reference(trace_id):
        raise control_error(
            "LOG_TRACE_ID_INVALID",
            "trace-id",
            "trace ID 格式无效",
            "使用后端返回的完整 trace ID",
        )


def _valid_log_since(value: str) -> bool:
    """判断日志起点是否属于受控 duration 或有效 RFC3339 时刻。

    参数:
        value（str）表示 CLI 收到的日志查询起点。

    返回:
        bool: 非零且单位降序的 duration 组合，或真实存在且带时区的 RFC3339 时刻返回 ``True``。
    """

    if _valid_log_duration(value):
        return True
    try:
        normalize_evidence_rfc3339_timestamp(value)
    except ValueError:
        return False
    return True


def _valid_log_duration(value: str) -> bool:
    """判断文本是否属于 Docker 可解析的正整数 Go duration 子集。

    只开放运维有意义的 ``h``、``m``、``s``，支持如 ``1h30m`` 的降序组合；不接受 Go 标准库未定义的
    ``d``/``w``，也不让纳秒总量越过有符号 64 位 ``time.Duration`` 上限。

    参数:
        value（str）表示日志查询的相对时间起点。

    返回:
        bool: 语法规范、单位严格降序、低位分量小于 60 且总时长非零有界时返回 ``True``。
    """

    if _LOG_DURATION_PATTERN.fullmatch(value) is None:
        return False
    components = tuple(
        (int(matched.group("count")), matched.group("unit"))
        for matched in _LOG_DURATION_COMPONENT_PATTERN.finditer(value)
    )
    order = tuple("hms".index(unit) for _count, unit in components)
    if order != tuple(sorted(set(order))):
        return False
    if len(components) > 1 and any(count >= 60 for count, _unit in components[1:]):
        return False
    total_seconds = sum(count * _LOG_DURATION_UNIT_SECONDS[unit] for count, unit in components)
    return 0 < total_seconds <= _MAX_GO_DURATION_SECONDS


def _validated_log_roles(
    roles: Iterable[DeploymentServiceRole],
) -> tuple[DeploymentServiceRole, ...]:
    """在容器查询前取得非空、唯一、已登记且保持请求顺序的服务职责；非法输入给出稳定诊断。"""

    try:
        selected = tuple(roles)
    except TypeError as exc:
        raise control_error(
            "LOG_SERVICE_INVALID",
            "service",
            "日志服务职责不是可枚举闭集",
            "选择登记服务职责",
        ) from exc
    if (
        not selected
        or any(role not in DEPLOYMENT_SERVICE_ROLES for role in selected)
        or len(selected) != len(set(selected))
    ):
        raise control_error(
            "LOG_SERVICE_INVALID",
            "service",
            "日志服务职责必须非空、唯一且全部已经登记",
            "选择登记服务职责",
        )
    return selected


def _bounded_text(value: str) -> tuple[str, bool]:
    """以替换策略规范化 UTF-8，按单事件字节预算截断，并返回文本与截断标记。"""

    raw = value.encode("utf-8", errors="replace")
    normalized = raw.decode("utf-8")
    if len(raw) <= _MAX_LOG_EVENT_BYTES:
        return normalized, False
    return raw[:_MAX_LOG_EVENT_BYTES].decode("utf-8", errors="ignore"), True


def _large_log_has_trace(line: str, trace_id: str) -> bool:
    """跳过大行的嵌套内容，只比较最后一个顶层 Trace；完整 JSON 由命中后的解码器核验。"""
    def equals(token: re.Match[str], expected: str) -> bool:
        # 一个 ASCII 字符在 JSON 中最长写作六个字符的 Unicode 转义。
        start, end = token.span()
        if end - start == len(expected) + 2 and line.startswith(expected, start + 1):
            return True
        if end - start > len(expected) * 6 + 2 or line.find("\\", start, end) < 0:
            return False
        try:
            return bool(json.loads(line[start:end]) == expected)
        except ValueError:
            return False

    depth = 0
    value_at = -1
    matched = False
    for token in _JSON_STRUCTURE.finditer(line):
        symbol = line[token.start()]
        if symbol in "{[":
            depth += 1
        elif symbol in "}]":
            depth -= 1
        elif depth == 1:
            if token.start() == value_at:
                matched = equals(token, trace_id)
            elif equals(token, "trace_id"):
                separator = _JSON_FIELD_SEPARATOR.match(line, token.end())
                if separator is not None:
                    value_at = separator.end()
                    matched = False
    return matched


def _operator_log_message_text(value: object) -> str:
    """应用中央凭据脱敏后，字符串保留为消息，其他值转为紧凑规范 JSON。"""

    sanitized = sanitize_diagnostic_value(value)
    if isinstance(sanitized, str):
        return sanitized
    return canonical_json_bytes(sanitized).decode("utf-8")


def redacted_log_payload(
    raw_line: str, trace_id: str | None, *, gateway: bool = False,
) -> tuple[dict[str, object], bool] | None:
    """按顶层 Trace 筛选服务日志，返回脱敏事件和截断标记。"""

    line = raw_line.rstrip("\r\n")
    if trace_id is not None and len(line) >= LOG_READ_CHUNK_BYTES and not _large_log_has_trace(line, trace_id):
        return None
    try:
        decoded = json.loads(line)
    except (ValueError, RecursionError):
        decoded = None
    if trace_id is not None and (not isinstance(decoded, dict) or decoded.get("trace_id") != trace_id):
        return None
    if gateway:
        gateway_event = caddy_access_event_v1(decoded)
        if gateway_event is not None:
            if trace_id is not None and "trace_id" not in gateway_event:
                return None
            return {**gateway_event, "message": "边缘 HTTP 调用结束"}, False
    elif isinstance(decoded, dict):
        payload = _typed_backend_log_projection(decoded)
        if trace_id is not None and payload.get("trace_id") != trace_id:
            return None
        return payload, False
    if trace_id is not None:
        return None
    message = decoded.get("msg") if gateway and isinstance(decoded, dict) else line
    bounded_message, truncated = _bounded_text(_operator_log_message_text(message))
    return {"message": bounded_message}, truncated


def _redacted_log_event(
    role: DeploymentServiceRole,
    raw_line: str,
    *,
    docker_timestamp: str,
    release_id: str,
    trace_id: str | None,
) -> Mapping[str, object] | None:
    """把 Docker 日志行投影为有界脱敏事件，绑定安全 release 引用及已核 UTC 时间。

    按后端或网关合同处理字段；按 Trace 查询时，大行先定位顶层字段以控制内存。
    未命中的事件返回 None；超限事件优先保留有界定位字段并明确标记截断。"""

    projected = redacted_log_payload(raw_line, trace_id, gateway=role == "gateway")
    if projected is None:
        return None
    payload, truncated = projected
    if role == "backend":
        payload.setdefault("message", "<缺少消息字段>")
    return bounded_log_document(
        {"schema": LOG_EVENT_SCHEMA, "release_id": release_id, "service": role, "docker_timestamp": docker_timestamp},
        payload, truncated,
    )


def bounded_log_document(
    identity: dict[str, object], payload: dict[str, object], truncated: bool,
) -> Mapping[str, object]:
    """限制包含来源字段的完整日志事件，超限时优先保留定位字段。"""

    document = {**identity, "event": payload, "truncated": truncated}
    encoded = canonical_json_bytes(document)
    if len(encoded) <= _MAX_LOG_EVENT_BYTES:
        return document

    message = payload.get("message")
    if isinstance(message, str):
        message_bytes = message.encode("utf-8", errors="replace")
        excess = len(encoded) - _MAX_LOG_EVENT_BYTES
        retained_bytes = max(0, len(message_bytes) - excess - 128)
        payload["message"] = message_bytes[:retained_bytes].decode(
            "utf-8",
            errors="ignore",
        )
        document["truncated"] = True
        if len(canonical_json_bytes(document)) <= _MAX_LOG_EVENT_BYTES:
            return document

    # 极端结构化事件可能把尺寸用在 logger 等字段而不是 message。此时只保留对定位最有价值且
    # 逐项有界的时间、级别和 trace，再以固定消息明确说明截断，避免任何单事件突破 4 MiB。
    compact: dict[str, object] = {}
    for key in ("timestamp", "level", "event_name", "trace_id", "span_id", "operation_id", "status"):
        value = payload.get(key)
        if isinstance(value, str):
            compact[key] = value.encode("utf-8", errors="replace")[:256].decode(
                "utf-8",
                errors="ignore",
            )
    compact["message"] = "<日志事件因尺寸上限截断>"
    document["event"] = compact
    document["truncated"] = True
    if len(canonical_json_bytes(document)) > _MAX_LOG_EVENT_BYTES:
        raise RuntimeError("日志事件尺寸收口失败")
    return document


def _typed_backend_log_projection(decoded: Mapping[str, object]) -> dict[str, object]:
    """投影后端内部结构化日志，保留有效字段并应用中央凭据脱敏规则。"""

    projected = sanitize_diagnostic_value(decoded)
    if not isinstance(projected, dict):
        raise ValueError("后端日志事件无法序列化")
    for field_name in ("event_name", "operation_id", "status", "logger"):
        if field_name in projected and not isinstance(projected[field_name], str):
            projected.pop(field_name)
    level = projected.get("level")
    normalized = level.lower() if isinstance(level, str) else None
    if normalized is not None and normalized in HTTP_LOG_LEVEL_VALUES:
        projected["level"] = normalized
        event, status, context = projected.get("event_name"), projected.get("status"), projected.get("context")
        if (projected.get("logger") == "app.observability.diagnostic" and isinstance(event, str)
                and event in DiagnosticEventName and isinstance(status, str) and isinstance(context, Mapping)):
            effective = stronger_log_level_v1(normalized, diagnostic_event_level_v1(event, status, context))
            if effective != normalized:
                projected.update(level=effective, recorded_level=normalized)
    else:
        projected.pop("level", None)
    if not isinstance(projected.get("message"), str):
        projected.pop("message", None)
    trace_id = projected.get("trace_id")
    if trace_id is not None and not is_safe_trace_reference(trace_id):
        projected.pop("trace_id")
    return projected


def _docker_log_arguments(
    container_id: str,
    *,
    tail: int | None,
    since: str | None,
    follow: bool,
    until: str | None = None,
) -> tuple[str, ...]:
    """以精确容器 ID 构造无 shell 的 docker logs 参数，ID 固定为末项。

    时间与行数由调用方校验；时间终点只允许有限读取，不能与持续跟随并用。"""

    arguments = ["docker", "logs", "--timestamps"]
    if tail is not None:
        arguments.extend(("--tail", str(tail)))
    if since is not None:
        arguments.extend(("--since", since))
    if until is not None:
        if follow:
            raise ValueError("持续日志不得设置时间终点")
        arguments.extend(("--until", until))
    if follow:
        arguments.append("--follow")
    arguments.append(container_id)
    return tuple(arguments)


@dataclass(slots=True)
class LogLineBuffer:
    """保存单个服务未完成行及原始字节计数。

    有限查询使用共享预算或单流上限；持续跟随可不设累计上限，单行限制仍生效。"""

    role: str
    pending: bytearray = field(default_factory=bytearray)
    total_bytes: int = 0
    maximum_total_bytes: int | None = field(default_factory=lambda: _MAX_RAW_LOG_TOTAL_BYTES)
    shared_budget: _RawLogBudget | None = None
    limit_code: str = "DOCKER_LOG_RAW_LIMIT_EXCEEDED"

    def _limit_error(self) -> DeploymentControlError:
        """超出单行或累计字节预算时标记发生问题的来源。"""

        return control_error(self.limit_code, self.role, "日志原始单行或本次读取总量超过上限",
                           "缩短 --since 或 --tail 范围，或核对该服务的单条日志尺寸")

    def feed(self, payload: bytes) -> tuple[str, ...]:
        """增量拆分有界字节块，在解码前核对原始单行及累计读取预算。

        已完成行按 UTF-8 替换解码并返回，尾部留在状态中；超限抛出稳定诊断。"""

        if not payload:
            return ()
        if self.shared_budget is not None:
            self.shared_budget.consumed_bytes += len(payload)
            if self.shared_budget.consumed_bytes > self.shared_budget.maximum_bytes:
                raise self._limit_error()
        elif self.maximum_total_bytes is not None:
            self.total_bytes += len(payload)
            if self.total_bytes > self.maximum_total_bytes:
                raise self._limit_error()
        self.pending.extend(payload)
        lines: list[str] = []
        cursor = 0
        while True:
            line_end = self.pending.find(b"\n", cursor)
            if line_end < 0:
                break
            if line_end - cursor > _MAX_RAW_LOG_LINE_BYTES:
                raise self._limit_error()
            raw_line = bytes(self.pending[cursor:line_end]).removesuffix(b"\r")
            lines.append(raw_line.decode("utf-8", errors="replace"))
            cursor = line_end + 1
        if cursor:
            del self.pending[:cursor]
        if len(self.pending) > _MAX_RAW_LOG_LINE_BYTES:
            raise self._limit_error()
        return tuple(lines)

    def finish(self) -> tuple[str, ...]:
        """EOF 时按单行上限及 UTF-8 替换策略消费无换行尾行并清空缓冲；空缓冲返回空元组。"""

        if not self.pending:
            return ()
        if len(self.pending) > _MAX_RAW_LOG_LINE_BYTES:
            raise self._limit_error()
        raw_line = bytes(self.pending).removesuffix(b"\r")
        self.pending.clear()
        return (raw_line.decode("utf-8", errors="replace"),)


def _put_log_chunk(
    messages: queue.Queue[_DockerLogChunk],
    chunk: _DockerLogChunk,
    stopped: threading.Event,
) -> None:
    """向共享有界队列投递数据或终态；主流程停止后结束重试，避免读取线程滞留。"""

    while not stopped.is_set():
        try:
            messages.put(chunk, timeout=0.1)
            return
        except queue.Full:
            continue


def _read_docker_log_pipe(
    process: subprocess.Popen[bytes],
    messages: queue.Queue[_DockerLogChunk],
    stopped: threading.Event,
) -> None:
    """从二进制合并管道逐块读取，不等待填满块或保存完整输出。

    数据、EOF 和读取失败经共享有界队列投递。停止信号只在读取与投递边界生效；
    阻塞读取配合进程和管道清理结束。"""

    stream = process.stdout
    if stream is None:
        _put_log_chunk(
            messages,
            _DockerLogChunk(process=process, kind="error"),
            stopped,
        )
        return
    try:
        while not stopped.is_set():
            payload = stream.read(LOG_READ_CHUNK_BYTES)
            if not payload:
                _put_log_chunk(
                    messages,
                    _DockerLogChunk(process=process, kind="eof"),
                    stopped,
                )
                return
            _put_log_chunk(
                messages,
                _DockerLogChunk(process=process, kind="data", payload=payload),
                stopped,
            )
    except (OSError, ValueError):
        _put_log_chunk(
            messages,
            _DockerLogChunk(process=process, kind="error"),
            stopped,
        )


def _open_docker_log_process(
    role: DeploymentServiceRole,
    command: tuple[str, ...],
    control_environment: Mapping[str, str],
) -> subprocess.Popen[bytes]:
    """使用策略冻结的宿主环境启动只读 Docker 日志进程，在 OS 层合并 stdout/stderr。

    命令必须是 docker logs，否则抛出 ValueError；可执行文件信任或启动失败时，
    以登记服务为位置给出 DeploymentControlError。"""

    if command[:2] != ("docker", "logs"):
        raise ValueError("Docker 日志命令必须固定使用 docker logs")
    docker_arguments = command[1:]
    try:
        docker_executable = resolve_host_control_executable(
            control_environment,
            "docker",
        )
        return subprocess.Popen(
            (docker_executable.as_posix(), *docker_arguments),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=dict(control_environment),
            text=False,
            shell=False,
            bufsize=0,
        )
    except EdgeSecurityError as exc:
        raise control_error(
            "CONTROL_EXECUTABLE_UNTRUSTED",
            role,
            "Docker CLI 不能证明来自 root 独占的登记 PATH",
            "恢复 runtime-policy 登记目录和 Docker CLI 的 root 所有权与不可写权限",
            human_locations=exc.diagnostic_paths,
        ) from exc
    except OSError as exc:
        raise control_error(
            "DOCKER_LOGS_FAILED",
            role,
            "Docker 日志进程无法启动",
            "核对 Docker CLI 与登记容器状态后重试",
        ) from exc


def _terminate_docker_log_processes(
    processes: Iterable[subprocess.Popen[bytes]],
    *,
    deadline: float,
) -> bool:
    """在共享清理期限内终止所属日志进程，并关闭输出管道。

    先向各进程发送 terminate 并给予短宽限，再向未回收者发送 kill，随后共享剩余预算 wait。
    各进程均须经 poll 或 wait 确认回收，且所有管道关闭，才返回 True；不为单个进程重开期限。"""

    selected = tuple(processes)
    reaped: set[subprocess.Popen[bytes]] = set()
    for process in selected:
        try:
            if process.poll() is not None:
                reaped.add(process)
                continue
        except OSError:
            pass
        # terminate 失败仍进入 kill + wait/reap 阶段，不能把信号失败误当作已经回收。
        with suppress(OSError):
            process.terminate()
    for process in selected:
        if process in reaped:
            continue
        wait_seconds = min(
            _LOG_PROCESS_TERMINATE_GRACE_SECONDS,
            _remaining_log_process_wait(deadline),
        )
        if wait_seconds <= 0:
            break
        try:
            process.wait(timeout=wait_seconds)
            reaped.add(process)
        except (OSError, subprocess.TimeoutExpired):
            pass
    # 阶段 2：先向全部顽固进程发出 kill，再让 wait/reap 并行退出后的进程共享剩余清理预算。
    for process in selected:
        if process in reaped:
            continue
        try:
            if process.poll() is not None:
                reaped.add(process)
                continue
        except OSError:
            pass
        with suppress(OSError):
            process.kill()
    for process in selected:
        if process in reaped:
            continue
        try:
            if process.poll() is not None:
                reaped.add(process)
                continue
        except OSError:
            pass
        wait_seconds = _remaining_log_process_wait(deadline)
        if wait_seconds <= 0:
            continue
        try:
            process.wait(timeout=wait_seconds)
            reaped.add(process)
        except (OSError, subprocess.TimeoutExpired):
            pass
    streams_closed = True
    for process in selected:
        stream = process.stdout
        if stream is not None:
            try:
                stream.close()
            except (OSError, ValueError):
                streams_closed = False
    return len(reaped) == len(selected) and streams_closed


def _join_docker_log_threads(
    threads: Sequence[threading.Thread],
    *,
    deadline: float,
) -> bool:
    """在与进程回收共享的期限内等待已启动线程；全部结束才返回 True。"""

    for thread in threads:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        thread.join(timeout=remaining)
    return all(not thread.is_alive() for thread in threads)


def _cleanup_docker_log_runtime(
    processes: Mapping[subprocess.Popen[bytes], DeploymentServiceRole],
    *,
    threads: Sequence[threading.Thread] = (),
    stopped: threading.Event | None = None,
    deadline: float,
) -> None:
    """在唯一清理期限内停止投递、回收所属日志进程、关闭管道并等待已启动线程。

    任何资源未能按期收口时，给出稳定脱敏的 DeploymentControlError 清理诊断。"""

    if not processes and not threads:
        return
    if stopped is not None:
        stopped.set()
    processes_finished = _terminate_docker_log_processes(
        processes,
        deadline=deadline,
    )
    threads_finished = _join_docker_log_threads(threads, deadline=deadline)
    if processes_finished and threads_finished:
        return
    first_role = next(iter(processes.values()), "backend")
    raise control_error(
        "DOCKER_LOGS_CLEANUP_FAILED",
        first_role,
        "Docker 日志子进程或读取线程未能在固定清理期限内收口",
        "核对 Docker CLI 进程状态并清理异常宿主进程后重试",
    ) from None


def _remaining_log_process_wait(deadline: float | None) -> float:
    """计算单进程收尾可用的等待时间，不越过共享单调时钟期限。

    未提供期限时最多等待五秒；有期限时取剩余额度与五秒的较小值，已过期返回零。"""

    if deadline is None:
        return 5.0
    return min(5.0, max(0.0, deadline - time.monotonic()))


@contextmanager
def _preserve_log_failure() -> Generator[None, None, None]:
    """清理日志来源时保留主失败，并把固定清理诊断附为原因。

    用于日志流的 ``finally`` 边界；正常结束或显式关闭没有主失败，清理异常直接报告。
    ``GeneratorExit`` 只表示提前关闭，不据此忽略清理失败。
    """

    failure = sys.exception()
    try:
        yield
    except Exception as cleanup_error:
        if failure is None or isinstance(failure, GeneratorExit):
            raise
        if isinstance(cleanup_error, DeploymentControlError):
            failure.__cause__ = cleanup_error


def _iter_docker_log_lines(
    processes: Iterable[tuple[subprocess.Popen[bytes], DeploymentServiceRole]],
    *,
    data_deadline: float | None,
    cleanup_deadline: float | None,
    maximum_total_bytes: int | None,
    shared_budget: _RawLogBudget | None = None,
) -> Generator[tuple[DeploymentServiceRole, str], None, None]:
    """接管按需启动的日志进程，并发读取有界原始行，在同一边界内回收。

    参数:
        processes（Iterable）表示惰性产出日志进程与职责绑定的来源；未推进时不启动进程。
        data_deadline（float | None）表示有限数据读取提前让出清理预算后的绝对期限；持续跟随时为空。
        cleanup_deadline（float | None）表示有限读取独立的清理截止点；持续跟随关闭时才建立固定期限。
        maximum_total_bytes（int | None）表示未提供共享预算时的每进程累计原始字节上限。
        shared_budget（_RawLogBudget | None）表示有限多服务查询共享的全局扫描预算；持续跟随时为空。

    产出:
        tuple[DeploymentServiceRole, str]: 服务职责及一个已经通过原始字节上限的日志行。
    """

    owned_processes: dict[subprocess.Popen[bytes], DeploymentServiceRole] = {}
    started_threads: list[threading.Thread] = []
    stopped: threading.Event | None = None
    try:
        stopped = threading.Event()
        for process, role in processes:
            owned_processes[process] = role
        if not owned_processes:
            return
        messages: queue.Queue[_DockerLogChunk] = queue.Queue(maxsize=max(8, len(owned_processes) * 4))
        states = {
            process: LogLineBuffer(
                role=role,
                maximum_total_bytes=maximum_total_bytes,
                shared_budget=shared_budget,
            )
            for process, role in owned_processes.items()
        }
        threads = tuple(
            threading.Thread(
                target=_read_docker_log_pipe,
                args=(process, messages, stopped),
                name=f"lyraflock-docker-logs-{role}",
                daemon=True,
            )
            for process, role in owned_processes.items()
        )
        active = set(owned_processes)
        # Popen 所有权已经提交；线程启动失败也必须进入同一个 kill/reap/join 清理边界。
        for thread in threads:
            thread.start()
            started_threads.append(thread)
        while active:
            wait_seconds = 1.0
            if data_deadline is not None:
                remaining = data_deadline - time.monotonic()
                if remaining <= 0:
                    first_role = owned_processes[next(iter(active))]
                    raise control_error(
                        "DOCKER_LOGS_TIMEOUT",
                        first_role,
                        "Docker 有限日志读取超过固定期限",
                        "缩短 --since 或 --tail 范围后重试",
                    )
                wait_seconds = min(wait_seconds, remaining)
            try:
                chunk = messages.get(timeout=wait_seconds)
            except queue.Empty:
                continue
            if chunk.process not in active:
                continue
            state = states[chunk.process]
            if chunk.kind == "data":
                for line in state.feed(chunk.payload):
                    yield owned_processes[chunk.process], line
                continue
            if chunk.kind == "error":
                raise control_error(
                    "DOCKER_LOGS_FAILED",
                    state.role,
                    "Docker 日志管道读取失败",
                    "核对 Docker CLI 与登记容器状态后重试",
                )
            for line in state.finish():
                yield owned_processes[chunk.process], line
            try:
                wait_seconds = _remaining_log_process_wait(data_deadline)
                if data_deadline is not None and wait_seconds <= 0:
                    raise subprocess.TimeoutExpired("docker logs", 0)
                returncode = chunk.process.wait(timeout=wait_seconds)
            except subprocess.TimeoutExpired as exc:
                if data_deadline is not None and time.monotonic() >= data_deadline:
                    raise control_error(
                        "DOCKER_LOGS_TIMEOUT",
                        state.role,
                        "Docker 有限日志读取超过固定期限",
                        "缩短 --since 或 --tail 范围后重试",
                    ) from exc
                raise control_error(
                    "DOCKER_LOGS_FAILED",
                    state.role,
                    "Docker 日志进程未能正常结束",
                    "核对 Docker CLI 与登记容器状态后重试",
                ) from exc
            except OSError as exc:
                raise control_error(
                    "DOCKER_LOGS_FAILED",
                    state.role,
                    "Docker 日志进程未能正常结束",
                    "核对 Docker CLI 与登记容器状态后重试",
                ) from exc
            if returncode != 0:
                raise control_error(
                    "DOCKER_LOGS_FAILED",
                    state.role,
                    "Docker 未能读取登记容器日志",
                    "核对登记容器状态；不得直接读取 Docker 内部日志文件",
                )
            active.remove(chunk.process)
    finally:
        runtime_cleanup_deadline = (
            cleanup_deadline if cleanup_deadline is not None else time.monotonic() + LOG_CLEANUP_TIMEOUT_SECONDS
        )
        with _preserve_log_failure():
            _cleanup_docker_log_runtime(
                owned_processes,
                threads=started_threads,
                stopped=stopped,
                deadline=runtime_cleanup_deadline,
            )


def _split_timestamped_docker_log_line(
    value: str,
    *,
    role: DeploymentServiceRole,
) -> tuple[str, str]:
    """验证 Docker RFC3339Nano UTC 前缀，返回补足九位小数的时间键与原始消息。

    无效格式或日历时刻按登记服务给出稳定诊断。"""

    matched = _DOCKER_LOG_TIMESTAMP_PATTERN.fullmatch(value.rstrip("\r\n"))
    if matched is None:
        raise control_error(
            "DOCKER_LOG_TIMESTAMP_INVALID",
            role,
            "Docker 日志缺少可验证的 UTC 时间前缀",
            "保持日志原文件不变并核对 Docker CLI 版本",
        )
    timestamp = matched.group("timestamp")
    try:
        normalize_evidence_rfc3339_timestamp(timestamp)
    except ValueError as exc:
        raise control_error(
            "DOCKER_LOG_TIMESTAMP_INVALID",
            role,
            "Docker 日志 UTC 时间前缀不是有效日历时刻",
            "保持日志原文件不变并核对 Docker CLI 版本",
        ) from exc
    prefix, _separator, fraction = timestamp.removesuffix("Z").partition(".")
    return f"{prefix}.{fraction.ljust(9, '0')}Z", matched.group("message")


def _merge_finite_log_records(
    streams: Sequence[Generator[tuple[str, int, int, Mapping[str, object]], None, None]],
) -> Generator[Mapping[str, object], None, None]:
    """每路只保留一个前瞻事件，按 Docker 时间、中央服务顺序和流内行号稳定归并。

    输入须在各服务内按时间有序；正常结束、提前关闭或任一来源失败时均关闭全部来源。"""

    try:
        for _timestamp, _role_order, _line_index, event in heapq.merge(
            *streams,
            key=lambda item: item[:3],
        ):
            yield event
    finally:
        with _preserve_log_failure(), ExitStack() as cleanup:
            for stream in streams:
                cleanup.callback(stream.close)
