"""绑定实例的私有识别入口。当前权限、模型进程和知识导入各自由原有服务持有。"""

import asyncio
import hashlib
import os
import sys
import time
from dataclasses import asdict
from pathlib import Path

from agent_contracts.foundation.strict_json import canonical_json_bytes, loads_strict_json
from agent_contracts.foundation.visual_index import VISUAL_PIXEL_BYTES, VisualReading
from agent_contracts.knowledge.primitives import require_uuidv7_v1
from app.composition.workbench.installation import knowledge_host, load_bound_installation
from deploy.workbench_host.operation_authority import resolve_operation_authority
from deploy.workbench_host.plugin_management import bound_plugin_client
from knowledge_base.adapters.execution.deployment_paths import bind_isolated_deployment_paths_v1
from knowledge_base.adapters.postgres.contract import PostgresCredentialProfileV1
from knowledge_base.adapters.postgres.credentials import PostgresHostControlBindingV1
from knowledge_base.adapters.postgres.operation_authority import PostgresOperationAuthorityGuardV1
from knowledge_base.domain.governance.management_access_context import ManagementAccessContextV1


async def _serve(installation_file: Path) -> None:
    installation = load_bound_installation(installation_file)
    client = bound_plugin_client(installation)
    with bind_isolated_deployment_paths_v1(**knowledge_host(installation)) as paths:

        class Probe:
            async def resolve(self, *, operation_ref: str, request_digest: str) -> ManagementAccessContextV1 | None:
                return await resolve_operation_authority(
                    {
                        "operation_ref": operation_ref,
                        "request_digest": request_digest,
                        "deployment_identity": paths.input_identity(),
                    },
                    installation_file=installation_file,
                )

        guard = PostgresOperationAuthorityGuardV1(
            endpoints=paths.service_endpoints,
            profile=PostgresCredentialProfileV1.CONTROL_SERVICE,
            probe=Probe(),
            host_control=PostgresHostControlBindingV1(paths),
        )
        bound_operation: str | None = None
        while raw := sys.stdin.buffer.readline(65537):
            if len(raw) > 65536 or not raw.endswith(b"\n"):
                raise ValueError("visual_header_invalid")
            header = loads_strict_json(raw.decode())
            if (
                not isinstance(header, dict)
                or set(header)
                != {
                    "operation_ref",
                    "deployment_identity",
                    "pixel_digest",
                    "size",
                    "describe",
                    "deadline",
                }
                or header["deployment_identity"] != paths.input_identity()
                or type(header["size"]) is not int
                or not 0 < header["size"] <= VISUAL_PIXEL_BYTES
                or type(header["describe"]) is not bool
            ):
                raise ValueError("visual_header_invalid")
            operation = require_uuidv7_v1(header["operation_ref"], field_name="operation_ref")
            if bound_operation not in (None, operation):
                raise ValueError("visual_operation_changed")
            bound_operation = operation
            pixels = sys.stdin.buffer.read(header["size"])
            if (
                len(pixels) != header["size"]
                or "sha256:" + hashlib.sha256(pixels).hexdigest() != header["pixel_digest"]
            ):
                raise ValueError("visual_image_invalid")
            deadline_ns = int(str(header["deadline"]))
            try:
                async with asyncio.timeout((deadline_ns - time.clock_gettime_ns(time.CLOCK_BOOTTIME)) / 1e9):
                    await guard.verify(operation)
                    reading = await client.recognize(pixels, describe=header["describe"], deadline_ns=deadline_ns)
                    await guard.verify(operation)
            except (OSError, RuntimeError, ValueError, TimeoutError):
                reading = VisualReading()
            sys.stdout.buffer.write(canonical_json_bytes(asdict(reading)) + b"\n")
            sys.stdout.buffer.flush()


def main(*, installation_file: Path) -> int:
    """以 Linux root 运行绑定实例的视觉识别会话，并以退出码报告协议或宿主错误。"""
    if sys.platform != "linux" or os.geteuid() != 0 or len(sys.argv) != 1:
        return 2
    try:
        asyncio.run(_serve(installation_file))
    except (EOFError, ValueError, RuntimeError, OSError):
        return 1
    return 0
