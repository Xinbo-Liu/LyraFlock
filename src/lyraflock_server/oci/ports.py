"""工作台 Web 进程只通过实例内的角色套接字读取日志、交接资料和接续操作。"""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import asdict
from typing import Literal

import httpx2 as httpx
from pydantic import TypeAdapter

from agent_contracts.foundation.strict_json import loads_strict_json
from agent_contracts.knowledge.primitives import require_uuidv7_v1
from agent_contracts.observability.runtime_logs import RUNTIME_DIAGNOSTICS_RESPONSE_MAX_BYTES_V1, RuntimeLogQueryV1
from app.composition.workbench.oci_configuration import OciPortRole, oci_port_socket
from business_workbench.management_contracts import KnowledgeManagementError
from business_workbench.ports import DiagnosticQueryInvalid
from business_workbench.preview_io import MaterialContentReadError, OriginalContent
from business_workbench.upload_contracts import MAX_UPLOAD_BYTES
from knowledge_base.domain.governance.operation_continuation import OperationContinuationActionV1
from lyraflock_server.material_reader import PlatformMaterialReader
from lyraflock_server.operation_dispatch import (
    OperationCommand,
    OperationDispatcher,
    OperationReceiverUnavailable,
)
from lyraflock_server.workbench_composition import WorkbenchPlatformPorts


@asynccontextmanager
async def _post(role: OciPortRole, action: str, body: object) -> AsyncIterator[httpx.Response]:
    transport = httpx.AsyncHTTPTransport(uds=str(oci_port_socket(role)), retries=0, trust_env=False)
    timeout = httpx.Timeout(30 if role == "imports" else 10, connect=2)
    try:
        async with (
            httpx.AsyncClient(transport=transport, timeout=timeout, trust_env=False) as client,
            client.stream("POST", f"http://localhost/{action}", json=body, headers={"accept-encoding": "identity"})
            as response,
        ):
            if response.status_code == 422 and role == "diagnostics":
                raise DiagnosticQueryInvalid("diagnostics_query_invalid")
            if response.status_code != 200 or response.headers.get("content-encoding", "identity") != "identity":
                raise OSError(f"workbench_{role}_response_invalid")
            yield response
    except (httpx.ConnectError, httpx.ConnectTimeout) as error:
        if role == "operations":
            raise OperationReceiverUnavailable("workbench_operations_receiver_unavailable") from error
        raise OSError(f"workbench_{role}_unavailable") from error
    except httpx.HTTPError as error:
        raise OSError(f"workbench_{role}_unavailable") from error


async def _json(role: OciPortRole, action: str, body: object, *, maximum: int) -> object:
    async with asyncio.timeout(30 if role == "imports" else 12), _post(role, action, body) as response:
        raw = bytearray()
        async for block in response.aiter_raw(65536):
            if len(raw) + len(block) > maximum:
                raise OSError(f"workbench_{role}_response_too_large")
            raw.extend(block)
        return loads_strict_json(raw.decode("utf-8"))


class _Diagnostics:
    async def read[T](
        self, action: Literal["overview", "events", "export"], result_type: type[T], query: RuntimeLogQueryV1,
    ) -> T:
        data = await _json("diagnostics", action, TypeAdapter(RuntimeLogQueryV1).dump_python(query, mode="json"),
                           maximum=RUNTIME_DIAGNOSTICS_RESPONSE_MAX_BYTES_V1)
        return TypeAdapter(result_type).validate_python(data)


async def _exchange_operation(command: OperationCommand, action: OperationContinuationActionV1) -> object:
    return await _json("operations", command, asdict(action), maximum=4096)


class _Imports:
    async def prepare(self, upload_ref: str) -> str:
        require_uuidv7_v1(upload_ref, field_name="upload_ref")
        try:
            value = await _json("imports", "prepare", {"upload_ref": upload_ref}, maximum=128)
        except (OSError, ValueError) as error:
            raise KnowledgeManagementError("upload_handoff_unavailable", 503) from error
        if not isinstance(value, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", value):
            raise KnowledgeManagementError("upload_handoff_invalid", 503)
        return value


async def _material_batch(space_ref: str, request: dict[str, object]) -> object:
    try:
        return await _json("materials", "batch", {"space_ref": space_ref, "request": request}, maximum=1024 * 1024)
    except (OSError, ValueError) as error:
        raise MaterialContentReadError("source_preview_content_unavailable") from error


@asynccontextmanager
async def _original(space_ref: str, digest: str) -> AsyncIterator[OriginalContent]:
    try:
        async with _post("materials", "original", {"space_ref": space_ref, "digest": digest}) as response:
            size = int(response.headers["content-length"])
            if not 0 < size <= MAX_UPLOAD_BYTES or response.headers.get("x-content-digest") != digest:
                raise MaterialContentReadError("source_preview_content_invalid")

            async def chunks() -> AsyncIterator[bytes]:
                count, checksum = 0, hashlib.sha256()
                async for block in response.aiter_raw(65536):
                    count += len(block)
                    checksum.update(block)
                    if count > size or count == size and "sha256:" + checksum.hexdigest() != digest:
                        raise MaterialContentReadError("source_preview_content_invalid")
                    yield block
                if count != size:
                    raise MaterialContentReadError("source_preview_content_invalid")

            yield OriginalContent(size, chunks())
    except (KeyError, OSError, ValueError) as error:
        raise MaterialContentReadError("source_preview_content_unavailable") from error


def oci_workbench_ports(*, knowledge: bool) -> WorkbenchPlatformPorts:
    """固定 Web 容器可见的四个端口；部署清单决定各套接字连接的单一实例。"""
    if not knowledge:
        return WorkbenchPlatformPorts(diagnostics=_Diagnostics())
    return WorkbenchPlatformPorts(
        _Diagnostics(), OperationDispatcher(_exchange_operation), PlatformMaterialReader(_material_batch, _original),
        _Imports(), os.getuid(),
    )


__all__ = ['oci_workbench_ports']
