"""调用安装声明绑定的宿主维护助手，并核验原生服务身份。"""

from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Mapping
from contextlib import suppress
from typing import BinaryIO

from agent_contracts.deployment.container_application import ContainerApplicationRuntimeBindingV4
from agent_contracts.deployment.native_application import (
    NativeApplicationProcessesV1,
    NativeApplicationProcessV1,
    NativeApplicationRuntimeBindingV1,
)
from agent_contracts.foundation.strict_json import loads_strict_json
from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from agent_contracts.observability.failure_location import is_failure_location_record_v1
from agent_contracts.observability.retained_streams import observation_header
from knowledge_base.adapters.governance.application_binding import BoundApplicationRuntimeV1


def native_request_v1(
    binding: BoundApplicationRuntimeV1, action: str, *, payload: Mapping[str, object] | None = None, seconds: int = 30,
    retained_file: BinaryIO | None = None,
) -> Mapping[str, object]:
    """仅执行原安装已核对的固定助手，在原时限内读取合计最多 4 MiB 输出。

    stderr 非空即拒绝；不超过 64 KiB 时仅从严格 UTF-8 JSON 转发安全位置记录。
    """
    installation = binding.installation
    if (
        not isinstance(installation, NativeApplicationRuntimeBindingV1 | ContainerApplicationRuntimeBindingV4)
        or action not in {"inspect", "inventory", "purge-uploads", "purge-core", "observe-core"}
        or type(seconds) is not int
        or not 1 <= seconds <= 300
    ):
        raise ValueError("native_application_control_invalid")
    if isinstance(installation, ContainerApplicationRuntimeBindingV4) and action not in {"purge-core", "observe-core"}:
        raise ValueError("container_application_control_invalid")
    encode = observation_header if retained_file is not None else canonical_json_bytes_v1
    request = encode(
        {"installation_digest": binding.installation_digest, "seconds": seconds, "payload": payload}
    )
    from knowledge_base.adapters.execution.launcher_host_observation import communicate_host_process_v1

    try:
        with subprocess.Popen(
            [installation.control_helper, action],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            cwd="/",
            env={
                "PATH": "/usr/sbin:/usr/bin:/sbin:/bin",
                "LANG": "C.UTF-8",
                "PYTHONUTF8": "1",
                "PYTHONDONTWRITEBYTECODE": "1",
            },
        ) as process:
            completed = communicate_host_process_v1(
                process,
                input_bytes=request,
                input_tail=retained_file,
                timeout_seconds=seconds,
                maximum_output_bytes=4_194_304,
            )
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise ValueError("native_application_control_failed") from error
    if completed.returncode != 0 or completed.stderr:
        if len(completed.stderr) <= 65_536:
            with suppress(Exception):
                diagnostic = loads_strict_json(completed.stderr.decode("utf-8"))
                if is_failure_location_record_v1(diagnostic):
                    sys.stderr.write(json.dumps(diagnostic) + "\n")
        raise ValueError("native_application_control_failed")
    result = json.loads(completed.stdout)
    if not isinstance(result, dict) or canonical_json_bytes_v1(result) != completed.stdout:
        raise ValueError("native_application_control_response_invalid")
    return result


def inspect_native_application_v1(
    binding: BoundApplicationRuntimeV1, *, seconds: int = 30
) -> NativeApplicationProcessesV1:
    """分别读取安装声明中的两个单元，返回实际进程状态。"""
    value = native_request_v1(binding, "inspect", seconds=seconds)
    if set(value) != {"backend", "gateway"}:
        raise ValueError("native_application_inspection_invalid")
    return NativeApplicationProcessesV1(
        binding.installation_digest,
        NativeApplicationProcessV1.from_object(value["backend"]),
        NativeApplicationProcessV1.from_object(value["gateway"]),
    )


def require_native_identity_v1(
    expected: NativeApplicationProcessesV1,
    actual: NativeApplicationProcessesV1,
    *,
    status: str | None = None,
) -> None:
    """安装、单元、配置与原启动身份必须相等；已退出服务可没有当前启动身份。"""
    if expected.installation_digest != actual.installation_digest:
        raise ValueError("native_application_installation_changed")
    for original, observed in ((expected.backend, actual.backend), (expected.gateway, actual.gateway)):
        if (
            (original.service_code, original.service_unit, original.configuration_digest)
            != (observed.service_code, observed.service_unit, observed.configuration_digest)
            or (status is not None and observed.status != status)
            or (original.invocation_id != observed.invocation_id and not (
                observed.status == "exited" and observed.invocation_id in {"", "0" * 32}
            ))
        ):
            raise ValueError("native_application_runtime_changed")
