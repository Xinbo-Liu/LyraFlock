"""流式核对工作台完整保留日志；业务载荷或未知格式会阻止永久清理完成。"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import tempfile
from collections.abc import Callable

from agent_contracts.deployment.native_application import NativeApplicationServiceV1
from agent_contracts.deployment.runtime_layout import (
    HOST_CONTROL_SECURE_PATH_V1,
    HOST_JOURNALCTL_EXECUTABLE_PATH,
    WORKBENCH_DIAGNOSTICS_HELPER_PATH,
    WORKBENCH_EVALUATION_PREPARATION_KIND_V1,
    WORKBENCH_OPERATION_HELPER_PATH,
)
from agent_contracts.foundation.strict_json import loads_strict_json
from agent_contracts.knowledge.primitives import canonical_json_bytes_v1, require_uuidv7_v1
from agent_contracts.observability.retained_streams import RetainedLogInventory
from agent_contracts.observability.service_logs import require_caddy_metadata_v1
from app.composition.workbench.installation import WorkbenchInstallation
from app.composition.workbench.retained_logs import require_workbench_backend_log
from knowledge_base.domain.governance.control import (
    AdministrativeProcessingKindV1,
    background_control_units_v1,
)


def read_native_log_inventory_v1(
    service: NativeApplicationServiceV1, *, installation: WorkbenchInstallation, budget: Callable[[], float]
) -> RetainedLogInventory:
    """不使用 tail、时间裁剪或空日志替代；单行有界，完整历史逐条验证并累积摘要。"""
    digest, total, count = hashlib.sha256(), 0, 0
    with tempfile.TemporaryFile() as errors:
        process = subprocess.Popen(
            [
                str(HOST_JOURNALCTL_EXECUTABLE_PATH),
                "--namespace=" + installation.application_instance_resources.journal_namespace,
                "--quiet",
                "--no-pager",
                "--all",
                "--output=json",
                "--output-fields=MESSAGE,_UID,_COMM",
                "_SYSTEMD_UNIT=" + service.unit_name,
            ],
            stdout=subprocess.PIPE,
            stderr=errors,
            env={"PATH": HOST_CONTROL_SECURE_PATH_V1, "LANG": "C.UTF-8"},
        )
        try:
            if process.stdout is None:
                raise ValueError("workbench_retained_log_stream_missing")
            while True:
                budget()
                raw = process.stdout.readline(262_145)
                if not raw:
                    break
                if len(raw) > 262_144 or not raw.endswith(b"\n"):
                    raise ValueError("workbench_retained_log_record_exceeds_limit")
                row = loads_strict_json(raw.decode("utf-8"))
                if not isinstance(row, dict) or not isinstance(row.get("MESSAGE"), str):
                    raise ValueError("workbench_retained_log_record_invalid")
                message = row["MESSAGE"]
                validate_native_log_message_v1(
                    message,
                    service=service,
                    installation=installation,
                    uid=row.get("_UID"),
                    process_name=row.get("_COMM"),
                )
                digest.update(canonical_json_bytes_v1({key: row.get(key) for key in ("MESSAGE", "_UID", "_COMM")}))
                digest.update(b"\n")
                total += len(message.encode("utf-8")) + 1
                count += 1
            if process.wait(timeout=budget()) != 0 or errors.tell() != 0:
                raise ValueError("workbench_retained_logs_unavailable")
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=1)
            if process.stdout is not None:
                process.stdout.close()
    return RetainedLogInventory("sha256:" + digest.hexdigest(), total, count)


def validate_native_log_message_v1(
    message: str,
    *,
    service: NativeApplicationServiceV1,
    installation: WorkbenchInstallation,
    uid: object,
    process_name: object,
) -> None:
    """应用结构化日志复用原校验；额外格式仅由工作台自己的固定日志语义定义。"""
    if not isinstance(uid, str) or uid not in {str(service.uid), "0"}:
        raise ValueError("workbench_retained_log_owner_invalid")
    try:
        parsed = loads_strict_json(message)
    except ValueError:
        if _system_metadata(
            message, service=service, installation=installation, process_name=process_name
        ):
            return
        raise ValueError("workbench_retained_log_unregistered") from None
    if not isinstance(parsed, dict) or uid != str(service.uid):
        raise ValueError("workbench_retained_log_unregistered")
    if service.service_code == "backend":
        if process_name not in ("python", "(python)"):
            raise ValueError("workbench_retained_log_unregistered")
        expected_start = (
            f"Uvicorn running on http://{installation.listen_host}:{installation.listen_port} (Press CTRL+C to quit)"
        )
        if parsed.get("logger") == "uvicorn.error" and parsed.get("message") == expected_start:
            parsed["message"] = "Uvicorn running on http://0.0.0.0:8000 (Press CTRL+C to quit)"
    else:
        executable = installation.caddy_executable
        if executable is None or process_name != os.fsdecode(os.fsencode(executable.name)[:15]):
            raise ValueError("workbench_retained_log_unregistered")
        require_caddy_metadata_v1(
            parsed,
            certificate_digests=installation.certificate_log_digests,
            config_file=str(installation.application_instance_resources.installation_path.with_name("Caddyfile")),
            storage=f"FileStorage:/run/{installation.application_instance_resources.tls_runtime_directory}/caddy",
            upstream=f"{installation.listen_host}:{installation.listen_port}",
        )
        return
    require_workbench_backend_log(parsed)


def _system_metadata(
    message: str, *, service: NativeApplicationServiceV1, installation: WorkbenchInstallation, process_name: object
) -> bool:
    """按受信安装中的服务路径核对系统元数据，未知路径和正文仍拒绝。"""
    if process_name == "sudo":
        if message in {
            f"pam_unix(sudo:session): session opened for user root(uid=0) by (uid={service.uid})",
            "pam_unix(sudo:session): session closed for user root",
        }:
            return True
        helper_root = re.escape(str(
            installation.application_instance_resources.host_path(WORKBENCH_DIAGNOSTICS_HELPER_PATH).parent
        ))
        matched = re.fullmatch(
            re.escape(installation.application_instance_resources.service("backend")[1])
            + r" : PWD=/ ; USER=root ; COMMAND="
            + helper_root + r"/([a-z-]+)(?: (.*))?",
            message,
        )
        if not matched:
            return False
        program, arguments = matched[1], (matched[2] or "").split(" ")
        if program == WORKBENCH_DIAGNOSTICS_HELPER_PATH.name and arguments in (["overview"], ["events"], ["export"]):
            return True
        if program in {"prepare-import", "read-preview"} and len(arguments) == 1:
            require_uuidv7_v1(arguments[0], field_name="object_ref")
            return True
        if program == WORKBENCH_OPERATION_HELPER_PATH.name:
            if arguments[:1] == ["inspect"]:
                arguments = arguments[1:]
            if len(arguments) == 1 and arguments[0] in {item.unit_code for item in background_control_units_v1()}:
                return True
            if len(arguments) == 2 and arguments[0] in {
                *(kind.value for kind in AdministrativeProcessingKindV1), WORKBENCH_EVALUATION_PREPARATION_KIND_V1,
            }:
                require_uuidv7_v1(arguments[1], field_name="operation_ref")
                return True
    executable = installation.service_executables.get(service.service_code)
    if executable is None:
        return False
    executable_name = os.fsencode(executable.name)
    # Linux 执行后的 comm 最多 15 字节；systemd 执行前以 basename 的末 8 字节加括号命名。
    process_names = {"systemd", os.fsdecode(executable_name[:15]), f"({os.fsdecode(executable_name[-8:])})"}
    return isinstance(process_name, str) and process_name in process_names and re.fullmatch(
        re.escape(service.unit_name + ": ")
        + r"Failed (?:to execute |at step (?:NAMESPACE|EXEC) spawning )"
        + re.escape(str(executable))
        + r": (?:No such file or directory|Permission denied)",
        message,
    ) is not None
