"""外部服务完整安全日志语义；路径与上游身份由安装适配器提供。"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping
from ipaddress import ip_address
from sys import float_info
from typing import Any

from agent_contracts.foundation.references import is_safe_trace_reference
from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from agent_contracts.observability.http import (
    HTTP_EDGE_COMPLETED_STATUS,
    HTTP_EDGE_REQUEST_COMPLETED_EVENT,
    MAX_STRUCTURED_LOG_INTEGER,
    expected_edge_http_level_v1,
    is_valid_gateway_edge_http_event,
)
from agent_contracts.observability.http_envelope import (
    require_private_log_exception_v1,
    require_structured_log_base_v1,
)

POSTGRES_DRIVER_LOGGERS_V1 = frozenset({
    "psycopg", "psycopg.pool", "psycopg.transaction", "psycopg.waiting",
    "psycopg_pool.sched", "psycopg_pool.sched_async",
})
POSTGRES_DRIVER_EVENT_V1 = "postgres_driver_event"
NETWORK_SDK_LOGGERS_V1 = frozenset({"mcp", "httpx2", "httpcore2"})
NETWORK_SDK_EVENT_V1 = "network_sdk_event"


def is_uvicorn_request_warning_v1(value: Mapping[str, object]) -> bool:
    """Uvicorn 的协议解析告警只携带固定消息、级别及带时区的时间。"""
    if (value.get("logger") != "uvicorn.error" or value.get("message") != "Invalid HTTP request received."
            or value.get("level") != "warning" or set(value) != {"timestamp", "level", "logger", "message"}):
        return False
    try:
        require_structured_log_base_v1(value)
    except ValueError:
        return False
    return True


def _incomplete_response_error(error: object) -> bool:
    """只识别已登记的传输原因。TCP 写入重置须包含两个合法套接字端点。"""
    if error in ("writing: http2: stream closed", "reading: context canceled"):
        return True
    if not isinstance(error, str):
        return False
    endpoint = r"(\[[0-9a-fA-F:.]{2,45}\]|[0-9.]{7,15}):([1-9][0-9]{0,4})"
    match = re.fullmatch(rf"writing: write tcp {endpoint}->{endpoint}: write: connection reset by peer", error)
    if match is None:
        return False
    for host, port in ((match[1], match[2]), (match[3], match[4])):
        try:
            address = ip_address(host.strip("[]"))
        except ValueError:
            return False
        if (address.version == 6) != host.startswith("[") or int(port) > 65535:
            return False
    return True


def third_party_log_identity_v1(logger_name: object, *, source_path: object = None) -> tuple[str, str] | None:
    """为驱动和网络 SDK 选择受控来源与事件；网络模块名只保留包身份。"""
    if not isinstance(logger_name, str):
        return None
    if logger_name in POSTGRES_DRIVER_LOGGERS_V1:
        return logger_name, POSTGRES_DRIVER_EVENT_V1
    # SDK 会话使用无命名空间的 client，只按实际代码来源归入网络日志。
    if (logger_name == "client" and isinstance(source_path, str)
            and source_path.replace("\\", "/").rsplit("/", 3)[-3:] == ["mcp", "client", "session.py"]):
        return "mcp", NETWORK_SDK_EVENT_V1
    package = logger_name.partition(".")[0]
    if package in NETWORK_SDK_LOGGERS_V1:
        return package, NETWORK_SDK_EVENT_V1
    return None


def require_third_party_metadata_v1(value: Mapping[str, object]) -> None:
    """核验输出边界形成的固定事件；连接、响应正文、参数和任意附加字段不能作为保留日志。"""
    require_structured_log_base_v1(value)
    fields = {"timestamp", "level", "logger", "message"}
    identity = third_party_log_identity_v1(value.get("logger"))
    if (set(value) not in (fields, fields | {"exception"})
            or identity is None or (value.get("logger"), value.get("message")) != identity):
        raise ValueError("third_party_log_unregistered")
    if "exception" in value:
        require_private_log_exception_v1(value["exception"])


def caddy_access_event_v1(value: object) -> dict[str, object] | None:
    """将 Caddy 访问记录映射为登记的 HTTP 终态，仅纳入有效的 Trace。"""
    if not isinstance(value, Mapping) or value.get("event_name") != HTTP_EDGE_REQUEST_COMPLETED_EVENT:
        return None
    status, duration = value.get("status"), value.get("duration")
    if (type(status) is not int or isinstance(duration, bool) or not isinstance(duration, int | float)
            or not 0 <= duration <= MAX_STRUCTURED_LOG_INTEGER):
        return None
    event: dict[str, object] = {
        "logger": "caddy.access", "event_name": HTTP_EDGE_REQUEST_COMPLETED_EVENT,
        "direction": value.get("direction"), "http_method": value.get("http_method"),
        "route_class": value.get("route_class"), "status": HTTP_EDGE_COMPLETED_STATUS,
        "level": expected_edge_http_level_v1(status), "http_status": status,
        "duration_ms": int(duration * 1000),
        "request_bytes": value.get("bytes_read"), "response_bytes": value.get("size"),
    }
    if is_safe_trace_reference(value.get("trace_id")):
        event["trace_id"] = value["trace_id"]
    return event if is_valid_gateway_edge_http_event(event) else None


def caddy_certificate_log_digest(names: list[str], not_after: int) -> str:
    """摘要绑定证书登记的完整名称顺序和到期秒数，只用于日志来源核对。"""
    return "sha256:" + hashlib.sha256(canonical_json_bytes_v1({"names": names, "not_after": not_after})).hexdigest()


def require_caddy_metadata_v1(
    value: Mapping[str, object], *, config_file: str = "/etc/caddy/Caddyfile",
    storage: str = "FileStorage:/data/caddy", upstream: str | None = None, certificate_digests: tuple[str, ...] = (),
    server_names: tuple[str, ...] = ("srv0",), autosave_file: str | None = None,
) -> None:
    """要求完整原始行符合登记的 Caddy 日志语义。"""
    project_caddy_metadata_v1(
        value, config_file=config_file, storage=storage, upstream=upstream, certificate_digests=certificate_digests,
        server_names=server_names, autosave_file=autosave_file,
    )


def project_caddy_metadata_v1(
    value: Mapping[str, object], *, config_file: str = "/etc/caddy/Caddyfile",
    storage: str = "FileStorage:/data/caddy", upstream: str | None = None, certificate_digests: tuple[str, ...] = (),
    server_names: tuple[str, ...] = ("srv0",), autosave_file: str | None = None,
) -> dict[str, Any]:
    """校验完整 Caddy 行，并从同一次事件识别提取安全的登记字段。"""
    ts = value.get("ts")
    if not isinstance(ts, int | float) or isinstance(ts, bool) or not 0 < ts <= float_info.max:
        raise ValueError("application_gateway_log_time_invalid")
    if value.get("event_name") == HTTP_EDGE_REQUEST_COMPLETED_EVENT:
        required = {"level", "ts", "logger", "msg", "event_name", "direction", "http_method", "route_class",
                    "status", "duration", "bytes_read", "size"}
        mapped = caddy_access_event_v1(value)
        duration = value.get("duration")
        if (not required <= value.keys() <= required | {"trace_id"}
                or value["logger"] != "http.log.access.access" or value["msg"] != "handled request"
                or value["level"] not in ("info", "error") or mapped is None
                or ("trace_id" in value and "trace_id" not in mapped)
                or not isinstance(duration, int | float) or duration > (2**53 - 1) / 1000):
            raise ValueError("application_gateway_access_log_invalid")
        return {"event": mapped["event_name"], "parse_status": "registered", "level": mapped["level"],
                "http_status": mapped["http_status"], "duration_ms": mapped["duration_ms"],
                **({"trace_id": mapped["trace_id"]} if "trace_id" in mapped else {})}
    registered = {"event": "service_lifecycle", "parse_status": "registered",
                  "level": "warning" if value.get("level") == "warn" else value.get("level")}
    base = {"level", "ts", "msg"}
    message = value.get("msg")
    if certificate_digests and message in ("unmanaged certificate expires within 1 day",
                                            "unmanaged certificate has expired"):
        expiry, names = value.get("not_after"), value.get("sans")
        if (set(value) == base | {"logger", "not_after", "sans"}
                and value["logger"] == "tls" and value["level"] == "warn"
                and isinstance(expiry, int | float) and not isinstance(expiry, bool)
                and 0 < expiry <= 2**53 - 1 and int(expiry) == expiry
                and isinstance(names, list) and names and all(isinstance(name, str) for name in names)
                and caddy_certificate_log_digest(names, int(expiry)) in certificate_digests
                and (ts >= expiry if message == "unmanaged certificate has expired" else 0 <= expiry - ts <= 86400)):
            return registered
        raise ValueError("application_gateway_certificate_log_invalid")
    if (isinstance(message, str) and re.fullmatch(r"maxprocs: Leaving GOMAXPROCS=[1-9][0-9]{0,5}: CPU quota undefined",
                                                message) and set(value) == base and value["level"] == "info"):
        return registered
    if (isinstance(message, str) and message in {"shutting down apps, then terminating", "exiting; byeee!! 👋"}
            and set(value) == base | {"signal"} and value["signal"] in {"SIGTERM", "SIGINT"}
            and value["level"] in {"info", "warn"}):
        return registered
    if (message == "servers shutting down with eternal grace period" and set(value) == base | {"logger"}
            and value["logger"] == "http" and value["level"] == "info"):
        return registered
    if (message == "shutdown complete" and set(value) == base | {"signal", "exit_code"}
            and value["signal"] in {"SIGTERM", "SIGINT"} and type(value["exit_code"]) is int
            and 0 <= value["exit_code"] <= 255 and value["level"] == "info"):
        return {**registered, "exit_status": value["exit_code"], "level": "error" if value["exit_code"] else "info"}
    fixed: dict[str, dict[str, object]] = {
        "maxprocs: Updating GOMAXPROCS=1: using minimum allowed GOMAXPROCS": {},
        "using config from file": {"file": config_file},
        "adapted config to JSON": {"adapter": "caddyfile"},
        "admin endpoint disabled": {"logger": "admin"},
        "serving initial configuration": {},
        "cleaning storage unit": {"logger": "tls", "storage": storage},
        "finished cleaning storage units": {"logger": "tls"},
    }
    if autosave_file is not None:
        fixed["autosaved config (load with --resume flag)"] = {"file": autosave_file}
        if (isinstance(message, str) and set(value) == base and value["level"] == "info"
                and re.fullmatch(r"maxprocs: Updating GOMAXPROCS=[1-9][0-9]{0,5}: determined from CPU quota", message)):
            return registered
    if isinstance(message, str) and message in fixed:
        fields = fixed[message]
        if (set(value) == base | set(fields) and all(value[key] == member for key, member in fields.items())
                and value["level"] == ("warn" if message == "admin endpoint disabled" else "info")):
            if message == "admin endpoint disabled":
                registered["event"] = "caddy_admin_endpoint_disabled"
            return registered
    # 只允许原安装配置实际登记的监听器名。
    if (message == "automatic HTTPS is completely disabled for server"
            and set(value) == base | {"logger", "server_name"} and value["level"] == "info"
            and value["logger"] == "http.auto_https" and value["server_name"] in server_names):
        return registered
    if (message == "server running" and set(value) == base | {"logger", "name", "protocols"}
            and value["level"] == "info" and value["logger"] == "http.log"
            and value["name"] in server_names and value["protocols"] == ["h1", "h2"]):
        return registered
    if (message == "GOMEMLIMIT is updated" and set(value) == base | {"GOMEMLIMIT", "previous"}
            and value["level"] == "info" and all(_positive_int64(value[key]) for key in ("GOMEMLIMIT", "previous"))):
        return registered
    if (isinstance(message, str)
            and message in {"started background certificate maintenance", "stopped background certificate maintenance"}
            and set(value) == base | {"logger", "cache"}
            and value["level"] == "info" and value["logger"] == "tls.cache.maintenance"
            and isinstance(value["cache"], str) and re.fullmatch(r"0x[0-9a-f]{1,16}", value["cache"])):
        return registered
    if (message == "storage cleaning happened too recently; skipping for now"
            and set(value) == base | {"logger", "storage", "instance", "try_again", "try_again_in"}
            and value["level"] == "info" and value["logger"] == "tls"
            and value["storage"] == storage
            and isinstance(value["instance"], str)
            and re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", value["instance"])
            and all(isinstance(number, int | float) and not isinstance(number, bool)
                    and 0 <= number <= float_info.max
                    for number in (value["try_again"], value["try_again_in"]))):
        return registered
    # 响应复制中断属于 Caddy 上游处理日志；只登记已核固定错误，不能据此裁定业务任务取消。
    if (upstream is not None and set(value) == base | {"logger", "duration", "error", "upstream"}
            and message == "aborting with incomplete response" and value["level"] == "warn"
            and value["logger"] == "http.handlers.reverse_proxy" and value["upstream"] == upstream
            and _incomplete_response_error(value["error"])
            and isinstance(value["duration"], int | float) and not isinstance(value["duration"], bool)
            and 0 <= value["duration"] <= (2**53 - 1) / 1000):
        return {**registered, "event": "caddy_upstream_response_incomplete",
                "duration_ms": int(value["duration"] * 1000)}
    if (upstream is not None and set(value) == {"level", "ts", "logger", "msg", "duration", "err_id", "status"}
            and value["level"] == "error" and value["logger"] == "http.log.error"
            and message in ("EOF", f"dial tcp {upstream}: connect: connection refused")
            and type(value["status"]) is int and value["status"] == 502
            and isinstance(value["err_id"], str) and re.fullmatch(r"[a-z0-9]{6,32}", value["err_id"])
            and isinstance(value["duration"], int | float) and not isinstance(value["duration"], bool)
            and 0 <= value["duration"] <= (2**53 - 1) / 1000):
        event = "caddy_upstream_eof" if message == "EOF" else "caddy_upstream_connection_refused"
        return {**registered, "event": event,
                "http_status": value["status"], "duration_ms": int(value["duration"] * 1000)}
    raise ValueError("application_gateway_log_schema_unregistered")


def _positive_int64(value: object) -> bool:
    """仅用于实际 Caddy 内存计数，布尔值和自由文本不算计数。"""
    return type(value) is int and 0 < value <= 2**63 - 1
