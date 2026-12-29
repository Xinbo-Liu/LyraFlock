"""仅向同一网络命名空间的回环探针提供存活和就绪快照。"""

import asyncio
from typing import TYPE_CHECKING

from fastapi import FastAPI
from starlette.responses import JSONResponse
from starlette.types import Scope

from agent_contracts.runtime.readiness import PROCESS_HEALTH_PATH, STORAGE_READINESS_PATH
from app.schemas.health import (
    HealthData,
    HealthStatus,
    ReadinessCheck,
    ReadinessCheckStatus,
    ReadinessData,
    ReadinessStatus,
    aggregate_readiness_status,
)

if TYPE_CHECKING:
    from app.application.readiness import ReadinessServicePort
    from app.infrastructure.postgres import PostgresDatabase
    from app.settings.models import Settings


def accepts_local_probe(scope: Scope) -> bool:
    """只接受直连本机回环的固定 GET 请求，拒绝代理头与浏览器来源。"""
    client = scope.get("client")
    server = scope.get("server")
    path = scope.get("path", "")
    if not (client and server and client[0] == "127.0.0.1" and server[0] == "127.0.0.1"
            and scope.get("method") == "GET" and path in (PROCESS_HEALTH_PATH, STORAGE_READINESS_PATH)
            and not scope.get("query_string") and scope.get("raw_path", path.encode()) == path.encode()):
        return False
    hosts = []
    for key, value in scope.get("headers", ()):
        name = key.lower()
        if name == b"host":
            hosts.append(value)
        if name in {b"forwarded", b"origin", b"referer", b"authorization", b"cookie", b"x-real-ip"} or (
            name.startswith((b"x-forwarded-", b"sec-fetch-"))
        ):
            return False
    return hosts == [f"127.0.0.1:{server[1]}".encode("ascii")]


async def _check_database(database: "PostgresDatabase", reference: str) -> ReadinessCheck:
    """读取当前库发布状态。账号、文件与识别的独立连接池必须全部可读。"""
    try:
        async with asyncio.timeout(2), database.transaction(read_only=True) as connection:
            record = await connection.fetch_one("SELECT state FROM app_ops.database_identity WHERE singleton=1")
            ready = record is not None and record["state"] == "ready"
    except Exception:
        ready = False
    return ReadinessCheck(check_ref=reference, required=True,
                          status=ReadinessCheckStatus.READY if ready else ReadinessCheckStatus.NOT_READY,
                          reason_code="ready" if ready else "storage_unavailable")


def register_local_probes(
    app: FastAPI, settings: "Settings", runtime: "ReadinessServicePort",
    databases: tuple[tuple[str, "PostgresDatabase"], ...],
) -> None:
    """安装进程探针与业务就绪探针，模型单项降级沿用运行时的能力判断。"""
    def reply(snapshot: HealthData | ReadinessData, status: int = 200) -> JSONResponse:
        return JSONResponse(snapshot.model_dump(mode="json"), status_code=status, headers={"Cache-Control": "no-store"})

    @app.get(PROCESS_HEALTH_PATH, include_in_schema=False)
    async def health() -> JSONResponse:
        return reply(HealthData(service=settings.service_code, version=settings.app_version,
                                build_commit=settings.build_commit[:12], build_time=settings.build_time,
                                status=HealthStatus.OK))

    @app.get(STORAGE_READINESS_PATH, include_in_schema=False)
    async def readiness() -> JSONResponse:
        try:
            async with asyncio.timeout(8):
                core = await runtime.check_readiness()
                stores = await asyncio.gather(*(_check_database(db, ref) for ref, db in databases))
                checks = (*core.checks, *stores)
                snapshot = ReadinessData(status=aggregate_readiness_status(checks), checks=checks)
        except Exception:
            snapshot = ReadinessData(status=ReadinessStatus.NOT_READY, checks=(ReadinessCheck(
                check_ref="runtime", required=True, status=ReadinessCheckStatus.NOT_READY,
                reason_code="runtime_unavailable",
            ),))
        return reply(snapshot, 503 if snapshot.status is ReadinessStatus.NOT_READY else 200)
