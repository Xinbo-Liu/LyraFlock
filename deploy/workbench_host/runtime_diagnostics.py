"""从项目 journal 和已安装状态有界读取安全诊断；不参与业务结果裁决或宿主修改。"""

from __future__ import annotations

import hashlib
import os
import re
import selectors
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from agent_contracts.deployment.runtime_layout import (
    HOST_JOURNALCTL_EXECUTABLE_PATH,
    HOST_SYSTEMCTL_EXECUTABLE_PATH,
    KNOWLEDGE_MANAGED_UNIT_PREFIX_V1,
    KNOWLEDGE_RUNTIME_SERVICE_UNIT_V1,
    WORKBENCH_CADDYFILE_PATH_V1,
    WORKBENCH_DIAGNOSTICS_HELPER_PATH,
    WORKBENCH_EVALUATION_PREPARATION_KIND_V1,
    WORKBENCH_EVALUATION_PREPARATION_UNIT_PREFIX_V1,
    WORKBENCH_IMPORT_PREPARATION_HELPER_PATH,
    WORKBENCH_OPERATION_HELPER_PATH,
    WORKBENCH_PREVIEW_HELPER_PATH,
    workbench_native_service_v1,
)
from agent_contracts.foundation.strict_json import loads_strict_json
from agent_contracts.observability.diagnostics import stronger_log_level_v1
from agent_contracts.observability.journal_cursor import JOURNAL_POSITION
from agent_contracts.observability.runtime_logs import (
    RUNTIME_DIAGNOSTICS_REQUEST_INVALID_EXIT_CODE_V1,
    RUNTIME_DIAGNOSTICS_RESPONSE_MAX_BYTES_V1,
    RUNTIME_DIAGNOSTICS_SOURCE_UNAVAILABLE_EXIT_CODE_V1,
    RUNTIME_LOG_UNITS_V1,
    RUNTIME_NORMAL_SUMMARY_EVENTS_V1,
    LogReadStateV1,
    LogSourceV1,
    RuntimeCapacityV1,
    RuntimeComponentV1,
    RuntimeDiagnosticExportV1,
    RuntimeEvaluationPreparationComponentV1,
    RuntimeLogEventV1,
    RuntimeLogPageV1,
    RuntimeLogQueryV1,
    RuntimeMaintenanceSummaryV1,
    RuntimeOperationComponentV1,
    RuntimeOverviewV1,
    RuntimePersistentComponentV1,
    RuntimeScheduledComponentV1,
    RuntimeServiceSummaryV1,
    RuntimeWorkerFailureV1,
    project_source_runtime_log_message_v1,
    runtime_log_source_v1,
)
from agent_contracts.observability.systemd import (
    SERVICE_OBSERVATION_PROPERTIES_V1,
    TIMER_OBSERVATION_PROPERTIES_V1,
    service_observation_v1,
    timer_observation_v1,
)
from app.composition.workbench.installation import WorkbenchInstallation, load_bound_installation
from deploy.workbench_host.evaluation_readiness import (
    evaluation_calibration_ready,
    require_evaluation_runtime_ready,
)
from host_filesystem.trusted_posix_path import read_trusted_root_regular_v1
from knowledge_base.adapters.execution.deployment_paths import bind_isolated_deployment_paths_v1
from knowledge_base.adapters.execution.storage_capacity import (
    PosixHostDataStorageCapacityV1,
    read_installed_capacity_profile_v1,
)
from knowledge_base.domain.execution.storage_capacity import StorageCapacityProfileV1
from knowledge_base.domain.governance.control import (
    AdministrativeProcessingKindV1,
    InternalControlCommandV1,
    InternalControlTaskResultV1,
    InternalDueTaskSetV1,
    OperationCommandTypeV1,
    OperationStateV1,
    OperationStatusDetailV1,
    OperationStatusV1,
    background_control_units_v1,
)
from lyraflock_server.diagnostic_query import (
    CAPACITY_NAMES,
    ResponseBudget,
    decode_cursor,
    encode_cursor,
    json_bytes,
    match_event,
)

_LEVELS = ("critical", "critical", "critical", "error", "warning", "info", "info", "debug")
_FIELDS = "__CURSOR,__REALTIME_TIMESTAMP,_SYSTEMD_UNIT,_SYSTEMD_INVOCATION_ID,_UID,_COMM,PRIORITY,MESSAGE"
_INSPECT_ARGUMENTS = "|".join(re.escape(item.unit_code) for item in background_control_units_v1())
_PROCESSING_ARGUMENTS = "|".join(re.escape(kind) for kind in (
    *(item.value for item in AdministrativeProcessingKindV1), WORKBENCH_EVALUATION_PREPARATION_KIND_V1,
))
_ROUTINE_UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}"


def _privilege_pattern(installation: WorkbenchInstallation) -> re.Pattern[str]:
    resources = installation.application_instance_resources
    helpers = [re.escape(str(resources.host_path(path))) for path in (
        WORKBENCH_DIAGNOSTICS_HELPER_PATH, WORKBENCH_OPERATION_HELPER_PATH,
        WORKBENCH_IMPORT_PREPARATION_HELPER_PATH, WORKBENCH_PREVIEW_HELPER_PATH,
    )]
    return re.compile(
        r"pam_unix\(sudo:session\): session (?:opened for user root\(uid=0\) by \(uid="
        + str(resources.backend_uid) + r"\)|closed for user root)"
        + r"|" + re.escape(resources.service("backend")[1]) + r" : PWD=/ ; USER=root ; COMMAND=(?:"
        + helpers[0] + r" (?:overview|events|export)|" + helpers[1]
        + r" (?:inspect )?(?:(?:" + _INSPECT_ARGUMENTS + r")|(?:" + _PROCESSING_ARGUMENTS
        + r") " + _ROUTINE_UUID + r")|" + helpers[2] + r" " + _ROUTINE_UUID
        + r"|" + helpers[3] + r" " + _ROUTINE_UUID + r")"
    )


_MAINTENANCE_COMMANDS = {
    KNOWLEDGE_MANAGED_UNIT_PREFIX_V1 + item.unit_code + ".service": (item.unit_code, item.arguments[1])
    for item in background_control_units_v1()
}
# 容器输出可由 Docker 直写，也可由固定宿主 launcher 重发；两类结果读取共用来源判断。
_CONTROL_STDOUT_COMMS = ("docker", "kbctl-launch", "python", "(python)")


def _operation_status_projection(row: dict[str, Any]) -> dict[str, Any] | None:
    """只识别原导入/构建单元的完整 CLI 状态合同，不返回 status_detail 正文。"""

    unit, message = row.get("_SYSTEMD_UNIT"), row.get("MESSAGE")
    if (row.get("_COMM") not in _CONTROL_STDOUT_COMMS
            or not isinstance(unit, str) or not isinstance(message, str)):
        return None
    if not any(unit.startswith(KNOWLEDGE_MANAGED_UNIT_PREFIX_V1 + kind.template_unit_code)
               for kind in AdministrativeProcessingKindV1):
        return None
    try:
        value = loads_strict_json(message)
    except (TypeError, ValueError):
        return {"parse_status": "malformed"} if message.lstrip().startswith("{") else None
    if not isinstance(value, dict) or "status_detail" not in value:
        return None
    try:
        if set(value) != set(OperationStatusV1.__dataclass_fields__) or not isinstance(value["status_detail"], dict):
            raise ValueError("operation_status_shape_invalid")
        digest = value["result_digest"]
        if digest is not None and (not isinstance(digest, str)
                                   or re.fullmatch(r"sha256:[0-9a-f]{64}", digest) is None):
            raise ValueError("operation_status_digest_invalid")
        accepted_at, observed_at = value["accepted_at"], value["observed_at"]
        completed_at = value["completed_at"]
        if (not isinstance(accepted_at, str) or not isinstance(observed_at, str)
                or completed_at is not None and not isinstance(completed_at, str)):
            raise ValueError("operation_status_time_invalid")
        status = OperationStatusV1(
            value["operation_ref"], value["space_ref"], OperationCommandTypeV1(value["command_type"]),
            OperationStateV1(value["state"]), None if digest is None else bytes.fromhex(digest[7:]),
            value["failure_code"], datetime.fromisoformat(accepted_at),
            None if completed_at is None else datetime.fromisoformat(completed_at),
            OperationStatusDetailV1(value["status_detail"]), datetime.fromisoformat(observed_at),
        )
        if status.command_type is OperationCommandTypeV1.IMPORT_PACKAGE_ACCEPT:
            kind = AdministrativeProcessingKindV1.IMPORT
        elif status.command_type is OperationCommandTypeV1.KNOWLEDGE_VERSION_BUILD:
            kind = AdministrativeProcessingKindV1.BUILD
        else:
            kind = None
        if (kind is None or unit != KNOWLEDGE_MANAGED_UNIT_PREFIX_V1 + kind.template_unit_code
                + status.operation_ref + ".service" or value != status.to_json_object()):
            raise ValueError("operation_status_unit_invalid")
    except (KeyError, TypeError, ValueError, OverflowError):
        return {"parse_status": "malformed"}
    failed = status.state in {OperationStateV1.FAILED_RETRYABLE, OperationStateV1.FAILED_TERMINAL}
    return {
        "event": "operation_status", "parse_status": "registered",
        "level": "error" if failed else "warning" if status.state is OperationStateV1.RESULT_UNKNOWN else "info",
        "operation_ref": status.operation_ref, "state": status.state.value,
        **({"reason": status.failure_code} if failed else {}),
    }


def _verified_failure_text(value: object) -> str:
    """领域结果已核失败字段合同；返回前再核字符串类型，不以断言或隐式转换掩盖错误。"""
    if not isinstance(value, str):
        raise ValueError("maintenance_failure_text_invalid")
    return value


def _maintenance_projection(row: dict[str, Any]) -> tuple[bool, dict[str, Any]] | None:
    """仅合并固定维护单元的合法空转结果；异常和正处理数仍逐条展示。"""

    unit = row.get("_SYSTEMD_UNIT")
    if (not isinstance(unit, str) or unit not in _MAINTENANCE_COMMANDS
            or row.get("_COMM") not in _CONTROL_STDOUT_COMMS):
        return None
    try:
        value = loads_strict_json(row["MESSAGE"])
    except (KeyError, TypeError, ValueError):
        message = row.get("MESSAGE")
        return ((False, {"parse_status": "malformed"})
                if isinstance(message, str) and message.lstrip().startswith(("{", "[")) else None)
    if not isinstance(value, dict) or set(value) != {
        "command", "processed_count", "result_digest", "worker_failures",
    }:
        return ((False, {"parse_status": "malformed"})
                if isinstance(value, dict) and value.get("command") == _MAINTENANCE_COMMANDS[unit][1] else None)
    try:
        digest = value["result_digest"]
        if (value["command"] != _MAINTENANCE_COMMANDS[unit][1] or not isinstance(digest, str)
                or re.fullmatch(r"sha256:[0-9a-f]{64}", digest) is None
                or not isinstance(value["worker_failures"], list)):
            raise ValueError("maintenance_summary_invalid")
        result = InternalControlTaskResultV1(
            InternalControlCommandV1(value["command"]), value["processed_count"],
            bytes.fromhex(digest.removeprefix("sha256:")), tuple(value["worker_failures"]),
        )
    except (KeyError, TypeError, ValueError):
        return False, {"parse_status": "malformed"}
    priority = row.get("PRIORITY")
    # 空结果若以告警或错误优先级写入，仍须逐条呈现其实际级别。
    level = (
        _LEVELS[int(priority)]
        if isinstance(priority, str) and len(priority) == 1 and "0" <= priority <= "7" else "unknown"
    )
    if result.processed_count == 0 and not result.worker_failures and level in {"info", "debug"}:
        return True, {}
    return False, {
        "event": "maintenance_result", "parse_status": "registered",
        "level": stronger_log_level_v1(level, "error") if result.worker_failures else level,
        "processed_count": result.processed_count,
        "worker_failure_count": len(result.worker_failures),
        "worker_failures": [RuntimeWorkerFailureV1(
            operation_ref=_verified_failure_text(item["operation_ref"]),
            outbox_ref=_verified_failure_text(item["outbox_ref"]),
            task_type=_verified_failure_text(item["task_type"]), phase=_verified_failure_text(item["phase"]),
            failure_code=_verified_failure_text(item["failure_code"]), attempt_count=str(item["attempt_count"]),
        ) for item in result.worker_failures],
    }


def _physical_unit(unit: str, installation: WorkbenchInstallation) -> str:
    """仅映射已登记的应用或知识角色；未知角色不得回落到活动名称。"""
    app = installation.application_instance_resources
    for role in ("backend", "gateway"):
        if unit == workbench_native_service_v1(role)[0]:
            return app.service(role)[0]
    if unit.startswith(WORKBENCH_EVALUATION_PREPARATION_UNIT_PREFIX_V1):
        return app.evaluation_unit_prefix + unit.removeprefix(WORKBENCH_EVALUATION_PREPARATION_UNIT_PREFIX_V1)
    return installation.knowledge_resources.unit(unit)


def _logical_unit(unit: str, installation: WorkbenchInstallation) -> str:
    app = installation.application_instance_resources
    for role in ("backend", "gateway"):
        if unit == app.service(role)[0]:
            return workbench_native_service_v1(role)[0]
    if unit.startswith(app.evaluation_unit_prefix):
        return WORKBENCH_EVALUATION_PREPARATION_UNIT_PREFIX_V1 + unit.removeprefix(app.evaluation_unit_prefix)
    return installation.knowledge_resources.logical_unit(unit)


_JOURNAL_ROOTS = (Path("/var/log/journal"), Path("/run/log/journal"))


def _journal_files(installation: WorkbenchInstallation, source: LogSourceV1 | None) -> tuple[list[str], list[str]]:
    """按请求所需来源发现持久、运行中及轮转文件。任务记录可能来自两个命名空间。"""
    groups = {}
    if source in {None, "workbench", "https", "task"}:
        groups["workbench"] = installation.application_instance_resources.journal_namespace
    if installation.knowledge_instance_resources is not None and source not in {"workbench", "https"}:
        groups["knowledge"] = installation.knowledge_resources.journal_namespace
    files: set[str] = set()
    missing = []
    for group, namespace in groups.items():
        matches = {str(path) for root in _JOURNAL_ROOTS for path in root.glob(f"*.{namespace}/*.journal*")
                   if path.name.endswith((".journal", ".journal~"))}
        files.update(matches)
        if not matches:
            missing.append(group)
    return sorted(files), missing


def _journal_arguments(
    *arguments: str, installation: WorkbenchInstallation, files: list[str] | None = None
) -> list[str]:
    """journalctl 只合并已登记的文件，并按安装的实际单元查询。"""
    if files is None:
        files, _ = _journal_files(installation, None)
    if not files:
        raise OSError("journal_unavailable")
    if installation.knowledge_instance_resources is None:
        units = tuple(unit for _role, unit, _account in installation.application_instance_resources.services)
    else:
        units = tuple(_physical_unit(unit, installation) for unit in RUNTIME_LOG_UNITS_V1)
    return [*("--file=" + path for path in files), "--no-pager", "--quiet",
            "--all", "--output=json", "--output-fields=" + _FIELDS,
            *(argument for unit in units for argument in ("--unit", unit)), *arguments]


@contextmanager
def _journal_rows(arguments: list[str], *, deadline: float) -> Iterator[Iterator[dict[str, Any]]]:
    """按行流式读取并共享绝对预算；时间、单行或字节预算触顶即终止子进程。"""

    process = subprocess.Popen([str(HOST_JOURNALCTL_EXECUTABLE_PATH), *arguments],
                               stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                               env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"})
    assert process.stdout is not None
    stream = process.stdout
    selector = selectors.DefaultSelector()
    selector.register(process.stdout, selectors.EVENT_READ)

    def rows() -> Iterator[dict[str, Any]]:
        pending = bytearray()
        total = 0
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not selector.select(remaining):
                raise TimeoutError("collection_budget_reached")
            chunk = os.read(stream.fileno(), 65536)
            if not chunk:
                if pending or process.wait(timeout=max(0.01, deadline - time.monotonic())) != 0:
                    raise OSError("journal_unavailable")
                return
            total += len(chunk)
            if total > 16 * 1024 * 1024:
                raise TimeoutError("collection_byte_budget_reached")
            pending.extend(chunk)
            while (end := pending.find(b"\n")) >= 0:
                raw = bytes(pending[:end])
                del pending[:end + 1]
                if len(raw) > 262144:
                    raise OSError("journal_record_too_large")
                row = loads_strict_json(raw.decode("utf-8"))
                if not isinstance(row, dict):
                    raise OSError("journal_record_invalid")
                yield row
            if len(pending) > 262144:
                raise OSError("journal_record_too_large")

    try:
        yield rows()
    finally:
        selector.close()
        if process.poll() is None:
            process.kill()
        process.wait(timeout=1)
        process.stdout.close()


def _routine_privilege_metadata(row: dict[str, Any], installation: WorkbenchInstallation) -> bool:
    """只略去本服务账户的固定 sudo 调用审计；调用记录不证明业务成功，完整 journal 仍保留。"""
    priority = row.get("PRIORITY")
    if (row.get("_SYSTEMD_UNIT") != installation.application_instance_resources.service("backend")[0]
            or not isinstance(priority, str) or re.fullmatch("[0-7]", priority) is None
            or _LEVELS[int(priority)] not in {"info", "debug"}):
        return False
    uid = row.get("_UID")
    if row.get("_COMM") != "sudo" or uid != str(installation.application_instance_resources.backend_uid):
        return False
    message = row.get("MESSAGE")
    return isinstance(message, str) and _privilege_pattern(installation).fullmatch(message) is not None


def read_events(
    installation: WorkbenchInstallation, query: RuntimeLogQueryV1, *, deadline: float | None = None,
    overview: RuntimeOverviewV1 | None = None,
) -> RuntimeLogPageV1:
    """默认最近 24 小时、最多 7 天和 1000 条；达到预算返回扫描游标及明确部分结果。"""

    started = time.monotonic()
    deadline = min(started + 5, deadline) if deadline is not None else started + 5
    now = datetime.now(UTC)
    cursor = decode_cursor(query)
    anchor_only = cursor is not None and cursor["cursor"] == "empty"
    since = (datetime.fromisoformat(cursor["until"] if anchor_only else cursor["since"])
             if cursor else query.since or now - timedelta(hours=24))
    until = datetime.fromisoformat(cursor["until"]) if cursor and query.direction == "older" else query.until or now
    if cursor and query.direction == "newer":
        since = max(since, now - timedelta(days=7))
    if (since.utcoffset() is None or until.utcoffset() is None or since > until
            or until - since > timedelta(days=7, seconds=5) or until > now + timedelta(seconds=5)):
        raise ValueError("diagnostics_time_range_invalid")
    since = max(since, now - timedelta(days=7))
    if since > until:
        return RuntimeLogPageV1([], "cursor_expired", since, until, reason="journal_cursor_reclaimed")
    # journalctl 的 --cursor 与 --since 互斥；续页从索引游标定位，再在流中守住原窗口下界。
    arguments = ["--until=@" + str(until.timestamp())]
    if cursor is None or anchor_only:
        arguments.append("--since=@" + str(since.timestamp()))
    if query.direction == "older":
        arguments.append("--reverse")
    if cursor and not anchor_only:
        arguments.append("--cursor=" + cursor["cursor"])
    page = RuntimeLogPageV1([], "empty", since, until)
    budget = ResponseBudget(page, query, overview, maximum=RUNTIME_DIAGNOSTICS_RESPONSE_MAX_BYTES_V1)
    app_resources = installation.application_instance_resources
    executable = installation.caddy_executable
    caddy_process_name = None if executable is None else os.fsdecode(os.fsencode(executable.name)[:15])
    host, port = installation.listen_host, installation.listen_port
    caddy_upstream = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
    last: str | None = None
    newest: str | None = None
    count = 0
    idle_maintenance: dict[tuple[str, str], tuple[int, datetime, datetime]] = {}
    normal_services: dict[tuple[str, str, str, str], RuntimeServiceSummaryV1] = {}
    reason: str | None = None
    try:
        files, missing = _journal_files(installation, query.source)
        page.missing_sources.extend(missing)
        with _journal_rows(
            _journal_arguments(*arguments, installation=installation, files=files), deadline=deadline
        ) as rows:
            for row in rows:
                if time.monotonic() >= deadline:
                    reason = "collection_budget_reached"
                    break
                if count >= 10000:
                    reason = "scan_limit_reached"
                    break
                raw = row.get("__CURSOR")
                if not isinstance(raw, str) or JOURNAL_POSITION.fullmatch(raw) is None:
                    raise OSError("journal_cursor_missing")
                try:
                    stamp = datetime.fromtimestamp(int(row["__REALTIME_TIMESTAMP"]) / 1_000_000, UTC)
                except (ValueError, KeyError, TypeError, OverflowError):
                    raise OSError("journal_record_invalid") from None
                if cursor is not None and not anchor_only and count == 0 and last is None:
                    if raw != cursor["cursor"] or stamp < since:
                        return replace(page, state="cursor_expired", reason="journal_cursor_reclaimed")
                    last = raw
                    newest = raw
                    continue
                if stamp < since:
                    break
                count += 1
                previous_last, previous_newest = last, newest
                last = raw
                if newest is None or query.direction == "newer":
                    newest = raw
                if _routine_privilege_metadata(row, installation):
                    continue
                unit = row.get("_SYSTEMD_UNIT")
                if not isinstance(unit, str):
                    continue
                logical_unit = _logical_unit(unit, installation)
                logical_row = {**row, "_SYSTEMD_UNIT": logical_unit}
                source = runtime_log_source_v1(logical_unit)
                if source is None:
                    continue
                try:
                    raw_priority = row.get("PRIORITY")
                    priority = (int(raw_priority)
                                if isinstance(raw_priority, str) and re.fullmatch("[0-7]", raw_priority) else -1)
                    process_name = row.get("_COMM")
                    if (source == "https" and unit == app_resources.service("gateway")[0]
                            and caddy_process_name is not None and process_name == caddy_process_name):
                        process_name = "caddy"
                    projected = project_source_runtime_log_message_v1(
                        row.get("MESSAGE"), source=source, process_name=process_name,
                        caddy_config_file=str(app_resources.host_path(WORKBENCH_CADDYFILE_PATH_V1)),
                        caddy_storage=f"FileStorage:/run/{app_resources.tls_runtime_directory}/caddy",
                        caddy_upstream=caddy_upstream,
                        caddy_certificate_digests=installation.certificate_log_digests,
                    )
                except (ValueError, KeyError, TypeError, OverflowError):
                    raise OSError("journal_record_invalid") from None
                # 启动装饰与容器名只在已核正常优先级下参与摘要；异常记录逐条保留。
                if projected.get("event") in {"qdrant_greeting", "docker_container_name"} and priority not in {6, 7}:
                    projected = {}
                maintenance = _maintenance_projection(logical_row) if source == "task" else None
                if maintenance is not None:
                    idle, maintenance_event = maintenance
                    if idle:
                        if (query.source in {None, "task"} and query.level in {None, _LEVELS[priority]}
                                and query.operation_ref is None and query.task_ref is None
                                and query.agent_task_ref is None and query.state is None
                                and query.trace_id is None):
                            unit_code, command = _MAINTENANCE_COMMANDS[logical_unit]
                            key = unit_code, command
                            previous = idle_maintenance.get(key)
                            candidate = (
                                (previous[0] + 1 if previous else 1),
                                min(previous[1], stamp) if previous else stamp,
                                max(previous[2], stamp) if previous else stamp,
                            )
                            size = len(json_bytes(RuntimeMaintenanceSummaryV1(
                                "task", unit_code, command, candidate[0], candidate[1], candidate[2],
                            )))
                            old_size = len(json_bytes(RuntimeMaintenanceSummaryV1(
                                "task", unit_code, command, previous[0], previous[1], previous[2],
                            ))) \
                                if previous else -int(bool(idle_maintenance))
                            if not budget.include(size - old_size):
                                last, newest = previous_last, previous_newest
                                reason = "collection_byte_budget_reached"
                                break
                            idle_maintenance[key] = candidate
                        continue
                    projected = maintenance_event
                if source == "task":
                    operation = _operation_status_projection(logical_row)
                    if operation is not None:
                        projected = operation
                # 操作单元名由 systemd 模板绑定；即使异常记录没有引用也可以回到原操作。
                ref = unit.partition("@")[2].removesuffix(".service")
                if re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}", ref):
                    projected.setdefault("operation_ref", ref)
                safe_level = projected.get("level")
                level = (safe_level if safe_level is not None else
                         _LEVELS[priority] if projected.get("parse_status") == "registered"
                         and source in {"workbench", "task"} and 0 <= priority < 8 else "unknown")
                if 0 <= priority < 5:
                    level = stronger_log_level_v1(level, _LEVELS[priority])
                event = RuntimeLogEventV1(
                    event_id=hashlib.sha256(raw.encode()).hexdigest()[:24], timestamp=stamp, source=source,
                    unit=unit, invocation_id=row.get("_SYSTEMD_INVOCATION_ID")
                    if isinstance(row.get("_SYSTEMD_INVOCATION_ID"), str)
                    and re.fullmatch(r"[0-9a-f]{32}", row["_SYSTEMD_INVOCATION_ID"])
                    and row["_SYSTEMD_INVOCATION_ID"] != "0" * 32 else None,
                    **{**projected, "level": level},
                )
                matching = match_event(event, query)
                if matching is not None:
                    if (matching.parse_status == "registered"
                            and (matching.level == "info" or matching.level == "debug")
                            and matching.event in RUNTIME_NORMAL_SUMMARY_EVENTS_V1
                            and not any((matching.operation_ref, matching.task_ref, matching.agent_task_ref,
                                         matching.trace_id, matching.worker_failures))):
                        service_key = matching.source, unit, matching.event, matching.level
                        previous_service = normal_services.get(service_key)
                        candidate_summary = RuntimeServiceSummaryV1(
                            matching.source, unit, matching.event, matching.level,
                            previous_service.count + 1 if previous_service else 1,
                            min(previous_service.first_at, stamp) if previous_service else stamp,
                            max(previous_service.last_at, stamp) if previous_service else stamp,
                        )
                        size = len(json_bytes(candidate_summary))
                        old_size = (len(json_bytes(previous_service)) if previous_service
                                    else -int(bool(normal_services)))
                        if not budget.include(size - old_size):
                            last, newest = previous_last, previous_newest
                            reason = "collection_byte_budget_reached"
                            break
                        normal_services[service_key] = candidate_summary
                        continue
                    if not budget.include(len(json_bytes(matching)) + int(bool(page.events))):
                        last, newest = previous_last, previous_newest
                        reason = "collection_byte_budget_reached"
                        break
                    page.events.append(matching)
                if len(page.events) >= query.limit:
                    reason = "page_limit_reached"
                    break
    except TimeoutError as error:
        reason = "collection_byte_budget_reached" if str(error) == "collection_byte_budget_reached" \
            else "collection_budget_reached"
    except (OSError, ValueError, subprocess.SubprocessError):
        reason = "journal_unavailable"
    if cursor and not anchor_only and last is None and reason is None and not page.missing_sources:
        return replace(page, state="cursor_expired", reason="journal_cursor_reclaimed")
    summaries = [
        RuntimeMaintenanceSummaryV1("task", unit_code, command, amount, first, last)
        for (unit_code, command), (amount, first, last) in sorted(idle_maintenance.items())
    ]
    state: LogReadStateV1 = (
        "partial" if reason else "available" if page.events or summaries or normal_services else "empty"
    )
    if reason == "journal_unavailable" and not page.events and not summaries and not normal_services:
        state = "unavailable"
    return replace(page, state="partial" if page.missing_sources and state != "unavailable" else state,
                   reason=reason or ("journal_source_missing" if page.missing_sources else None), scanned_count=count,
                   maintenance_summaries=summaries, service_summaries=list(normal_services.values()),
                   elapsed_ms=int((time.monotonic() - started) * 1000),
                   next_cursor=encode_cursor(last, query=query, since=since, until=until, direction=query.direction)
                   if reason and last else None,
                   follow_cursor=encode_cursor(newest, query=query, since=since, until=until, direction="newer")
                   if newest else encode_cursor("empty", query=query, since=since, until=until, direction="newer")
                   if reason is None else query.cursor if query.direction == "newer" else None)


def _retained_edge(
    installation: WorkbenchInstallation, *, newest: bool, deadline: float
) -> datetime | None:
    """利用 journal 索引只读取端点一条，不计算目录大小或遍历历史事件。"""

    arguments = ["--reverse"] if newest else []
    with _journal_rows(_journal_arguments(*arguments, installation=installation), deadline=deadline) as rows:
        row = next(rows, None)
        return None if row is None else datetime.fromtimestamp(int(row["__REALTIME_TIMESTAMP"]) / 1_000_000, UTC)


def _observe_components(
    installation: WorkbenchInstallation, *, knowledge_configured: bool, deadline: float,
) -> list[RuntimeComponentV1]:
    """固定目录来自安装 Owner，动态模板来自命令 Owner，日志匹配模式只用于 journal。"""
    persistent = [workbench_native_service_v1(role)[0] for role in ("backend", "gateway")]
    scheduled = {}
    dynamic = []
    if knowledge_configured:
        from deploy.workbench_host.native_installation import persistent_knowledge_units

        persistent.extend(persistent_knowledge_units(installation))
        persistent.append(KNOWLEDGE_RUNTIME_SERVICE_UNIT_V1)
        scheduled = {KNOWLEDGE_MANAGED_UNIT_PREFIX_V1 + item.unit_code + ".service":
                     KNOWLEDGE_MANAGED_UNIT_PREFIX_V1 + item.unit_code + ".timer"
                     for item in background_control_units_v1()}
        dynamic = [KNOWLEDGE_MANAGED_UNIT_PREFIX_V1 + kind.template_unit_code + "*.service"
                   for kind in AdministrativeProcessingKindV1]
        dynamic.append(WORKBENCH_EVALUATION_PREPARATION_UNIT_PREFIX_V1 + "*.service")
    persistent = [_physical_unit(unit, installation) for unit in persistent]
    scheduled = {_physical_unit(unit, installation): _physical_unit(timer, installation)
                 for unit, timer in scheduled.items()}
    dynamic = [_physical_unit(unit, installation) for unit in dynamic]
    fixed = [*persistent, *scheduled, *scheduled.values()]
    properties = tuple(dict.fromkeys((*SERVICE_OBSERVATION_PROPERTIES_V1, *TIMER_OBSERVATION_PROPERTIES_V1)))
    fields_by_unit = {}
    try:
        observed = subprocess.run(
            [str(HOST_SYSTEMCTL_EXECUTABLE_PATH), "show", *fixed, *dynamic, "--all",
             "--property=" + ",".join(properties)], capture_output=True, text=True,
            timeout=max(0.01, deadline - time.monotonic()), check=False,
            env={"PATH": "/usr/bin:/bin", "LC_ALL": "C", "TZ": "UTC"},
        )
        if len(observed.stdout) > 262144:
            raise OSError("component_observation_unavailable")
        # systemctl 可因缺失的固定 unit 返回非零；完整输出中的其他组件仍可独立观察。
        for block in observed.stdout.strip().split("\n\n"):
            fields = dict(line.split("=", 1) for line in block.splitlines() if "=" in line)
            unit = fields.get("Id")
            if (unit in fixed or unit is not None
                    and _dynamic_component_kind(_logical_unit(unit, installation)) is not None):
                if unit in fields_by_unit:
                    raise ValueError("component_observation_duplicate")
                fields_by_unit[unit] = fields
    except (OSError, ValueError, subprocess.SubprocessError):
        fields_by_unit = {}
    result: list[RuntimeComponentV1] = [RuntimePersistentComponentV1(
        unit, service_observation_v1(unit, fields_by_unit.get(unit)), "persistent_service",
    ) for unit in persistent]
    result.extend(RuntimeScheduledComponentV1(
        unit, service_observation_v1(unit, fields_by_unit.get(unit)),
        timer_observation_v1(timer, fields_by_unit.get(timer)), "scheduled_task",
    ) for unit, timer in scheduled.items())
    for unit, fields in sorted(fields_by_unit.items()):
        kind = _dynamic_component_kind(_logical_unit(unit, installation))
        if kind == "operation_task":
            result.append(RuntimeOperationComponentV1(unit, service_observation_v1(unit, fields), "operation_task"))
        elif kind == "evaluation_preparation":
            result.append(RuntimeEvaluationPreparationComponentV1(
                unit, service_observation_v1(unit, fields), "evaluation_preparation",
            ))
    return result


def _dynamic_component_kind(unit: str) -> str | None:
    """只接受实际模板及 UUIDv7 实例，target 和任意同前缀单元不进入组件合同。"""
    for kind in AdministrativeProcessingKindV1:
        prefix = KNOWLEDGE_MANAGED_UNIT_PREFIX_V1 + kind.template_unit_code
        if re.fullmatch(re.escape(prefix) + _ROUTINE_UUID + r"\.service", unit):
            return "operation_task"
    if re.fullmatch(re.escape(WORKBENCH_EVALUATION_PREPARATION_UNIT_PREFIX_V1) + _ROUTINE_UUID + r"\.service", unit):
        return "evaluation_preparation"
    return None


def read_overview(installation: WorkbenchInstallation, *, deadline: float | None = None) -> RuntimeOverviewV1:
    """精确观察固定服务、调度与已加载任务，再读取两个 journal 索引端点。"""

    deadline = deadline if deadline is not None else time.monotonic() + 5
    components: list[RuntimeComponentV1] = []
    capacity = None
    source_commit = deployment_ref = None
    resources = installation.knowledge_resources if installation.knowledge_instance_resources is not None else None
    root, deployment_ref = installation.knowledge_root, installation.knowledge_run_ref
    try:
        if root is not None and deployment_ref is not None:
            with bind_isolated_deployment_paths_v1(
                approved_test_root=Path(root), run_ref=deployment_ref, instance_resources=resources,
            ) as paths:
                try:
                    profile = read_installed_capacity_profile_v1(paths)
                    snapshot = PosixHostDataStorageCapacityV1(
                        deployment_paths=paths, profile=profile
                    ).observe_capacity()
                    capacity = RuntimeCapacityV1(
                        ("production" if profile is StorageCapacityProfileV1.PRODUCTION else "development_workbench"),
                        snapshot.available_bytes, snapshot.available_inodes,
                        CAPACITY_NAMES[snapshot.tier.name], profile.thresholds_gib,
                    )
                except (OSError, ValueError, TypeError, KeyError):
                    pass
                service = loads_strict_json(read_trusted_root_regular_v1(
                    Path(root) / "service-installation.json", mode=0o600, maximum_bytes=32768,
                    approved_root=paths.approved_root,
                ).decode("utf-8"))
                if not isinstance(service, dict):
                    raise ValueError("diagnostic_service_installation_invalid")
                candidate = service.get("source_commit")
                if isinstance(candidate, str) and re.fullmatch(r"[0-9a-f]{40,64}", candidate):
                    source_commit = candidate
    except (OSError, ValueError, TypeError, KeyError):
        pass

    components = _observe_components(installation, knowledge_configured=resources is not None, deadline=deadline)

    # 评测启用条件与宿主启动共用只读校准核验；调度状态独立观察，诊断不启动任务。
    evaluation_unit = None if resources is None else resources.unit(
        KNOWLEDGE_MANAGED_UNIT_PREFIX_V1 + InternalDueTaskSetV1.EVALUATION.unit_code + ".service",
    )
    for index, component in enumerate(components):
        if (component.unit == evaluation_unit and isinstance(component, RuntimeScheduledComponentV1)
                and component.service.load_state == "loaded" and component.timer.load_state == "loaded"):
            try:
                observed = replace(component, activation_blocker=(
                    None if evaluation_calibration_ready(installation.model_dump(mode="json"))
                    else "evaluation_calibration_required"
                ))
            except (OSError, ValueError, TypeError, KeyError, RuntimeError):
                observed = replace(component, activation_blocker="evaluation_calibration_unavailable")
            if observed.activation_blocker is None:
                try:
                    require_evaluation_runtime_ready(
                        installation.model_dump(mode="json"), timeout_seconds=deadline - time.monotonic(),
                    )
                except ValueError:
                    observed = replace(component, activation_blocker="evaluation_runtime_unavailable")
            components[index] = observed

    try:
        first, last = _retained_edge(installation, newest=False, deadline=deadline), _retained_edge(
            installation, newest=True, deadline=deadline,
        )
        log_state: LogReadStateV1 = "available" if first else "empty"
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        first = last = None
        log_state = "unavailable"
    return RuntimeOverviewV1(
        datetime.now(UTC), source_commit, deployment_ref, components, capacity,
        installation.application_instance_resources.journal_namespace, log_state, first, last,
        knowledge_binding="configured" if root is not None else "not_configured",
    )


def main(*, installation_file: Path) -> int:
    """固定 root 读取入口，仅接受 overview/events/export 和有界 JSON 筛选，无任意程序或路径参数。"""

    try:
        if os.geteuid() != 0 or len(sys.argv) != 2 or sys.argv[1] not in {"overview", "events", "export"}:
            return RUNTIME_DIAGNOSTICS_REQUEST_INVALID_EXIT_CODE_V1
        raw = sys.stdin.buffer.read(8193)
        if len(raw) > 8192:
            return RUNTIME_DIAGNOSTICS_REQUEST_INVALID_EXIT_CODE_V1
        fields = loads_strict_json((raw or b"{}").decode("utf-8"))
        if not isinstance(fields, dict):
            return RUNTIME_DIAGNOSTICS_REQUEST_INVALID_EXIT_CODE_V1
        for key in ("since", "until"):
            if fields.get(key) is not None:
                fields[key] = datetime.fromisoformat(fields[key])
        query = RuntimeLogQueryV1(**fields)
        try:
            installation = load_bound_installation(installation_file)
        except (OSError, ValueError, TypeError):
            sys.stderr.write("diagnostics_request_unavailable\n")
            return RUNTIME_DIAGNOSTICS_SOURCE_UNAVAILABLE_EXIT_CODE_V1
        deadline = time.monotonic() + 5
        action = sys.argv[1]
        result: RuntimeOverviewV1 | RuntimeLogPageV1 | RuntimeDiagnosticExportV1
        if action == "overview":
            result = read_overview(installation, deadline=deadline)
        elif action == "events":
            result = read_events(installation, query, deadline=deadline)
        else:
            overview = read_overview(installation, deadline=deadline)
            result = RuntimeDiagnosticExportV1(
                overview, read_events(installation, query, deadline=deadline, overview=overview),
            )
        sys.stdout.write(json_bytes(result).decode("utf-8") + "\n")
        return 0
    except (ValueError, TypeError):
        sys.stderr.write("diagnostics_query_invalid\n")
        return RUNTIME_DIAGNOSTICS_REQUEST_INVALID_EXIT_CODE_V1
    except OSError:
        sys.stderr.write("diagnostics_request_unavailable\n")
        return RUNTIME_DIAGNOSTICS_SOURCE_UNAVAILABLE_EXIT_CODE_V1
