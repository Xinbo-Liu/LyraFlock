"""OCR 测试共享身份、图片请求、真实插件与存储生命周期。"""

import asyncio
import struct
import zlib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from ipaddress import ip_address
from pathlib import Path

import httpx2

from agent_contracts.foundation.strict_json import dumps_canonical_json
from agent_contracts.knowledge.primitives import new_uuidv7_v1
from agent_contracts.plugins.models import PluginConfiguration, PluginToolContribution
from agent_contracts.plugins.ocr import OCR_RESULT_CONTRACT, OCR_SCOPE
from app.application.plugins.manager import PluginManager
from app.infrastructure.async_io import BoundedBlockingIoRunner
from app.infrastructure.postgres import PostgresDatabase
from app.infrastructure.storage.recovery.contracts import StorageLineage, TombstoneLedgerData
from app.infrastructure.storage.recovery.tombstone_ledger import write_tombstone_ledger
from app.schemas.plugin_configuration import PluginConfigurationRevision
from app.schemas.workbench import OcrLimits
from business_workbench.account_contracts import AccountRole
from business_workbench.accounts import OperationActor
from business_workbench.ocr.contracts import BatchRequest, ImageRequest
from business_workbench.ocr.journal import OcrDeletionJournal
from business_workbench.ocr.store import OcrStore
from internal_plugins.ocr.configuration import OcrModelDeployment
from internal_plugins.ocr.models import (
    NativeOcrParameters,
    OcrExecutionSelection,
    OcrModelPolicy,
    OcrPluginConfiguration,
    OcrRuntimeCatalog,
)
from internal_plugins.ocr.provider import IMPLEMENTATION_REF, OcrProvider, ocr_tool_spec, result_schema_json
from safe_upstream import SafeUpstreamJsonClient

ACTOR = OperationActor("account_a", "organization_a", "partition_a", "department_a", AccountRole.MEMBER,
                       frozenset({OCR_SCOPE}))
NATIVE_MODEL = OcrModelDeployment(model_ref="native", title="专用 OCR", adapter="unlimited",
    model_id="Unlimited-OCR-2", model_revision="a" * 40, runtime_revision="b" * 64,
    preprocessing_revision="unlimited-single-image-rgb-exif-v1", endpoint="http://ocr.invalid",
    allowed_hosts=("ocr.invalid",), allowed_ip_cidrs=("10.20.0.0/16",), credential_key="service_token")
SELECTION = OcrExecutionSelection(configuration_revision=1, model=NATIVE_MODEL.identity(),
                                   mode="off", parameters=NativeOcrParameters())
BINDING = PluginToolContribution("ocr", ocr_tool_spec(), OCR_RESULT_CONTRACT, result_schema_json(),
    OcrRuntimeCatalog(deployment_revision="c" * 64, models=(SELECTION.model,),
                      availability={"native": "ready"}).model_dump_json(), model_callable=False)


async def accepted_execution() -> tuple[PluginToolContribution, OcrExecutionSelection]:
    """存储测试显式提供受理时的执行选择，不隐式读取或补造配置。"""
    return BINDING, SELECTION


async def ocr_configuration() -> PluginConfigurationRevision:
    """当前测试实例只配置专用模型，参数与选择来自相同合同。"""
    return PluginConfigurationRevision(plugin_id="ocr", revision=1, created_at=datetime.now(UTC), modified_by="fixture",
        configuration=OcrPluginConfiguration(default_model="native",
            models=(OcrModelPolicy(model_ref="native", parameters=NativeOcrParameters()),)))


def png() -> bytes:
    """自制一像素无敏感信息的完整 PNG；不依赖模型或图像库。"""
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)) + (
        chunk(b"IDAT", zlib.compress(b"\x00\xff\xff\xff")) + chunk(b"IEND", b""))


def request(count: int = 1) -> BatchRequest:
    return BatchRequest(request_ref=new_uuidv7_v1(), configuration_revision=1, model_ref="native", mode="off", images=[
        ImageRequest(filename=f"fixture-{index}.png", media_type="image/png", size_bytes=len(png()))
        for index in range(count)])


@dataclass
class OcrPluginRuntime:
    """真实插件使用合成上游响应；事件控制模型调用的进入与返回。"""

    plugins: PluginManager
    started: asyncio.Event
    release: asyncio.Event
    calls: int = 0


@asynccontextmanager
async def running_plugins() -> AsyncIterator[OcrPluginRuntime]:
    identity = {"model_revision": "a" * 40, "runtime_revision": "b" * 64,
                "preprocessing_revision": "unlimited-single-image-rgb-exif-v1", "parameters_json": "{}"}
    started, release = asyncio.Event(), asyncio.Event()
    release.set()

    async def response(upstream: httpx2.Request) -> httpx2.Response:
        if upstream.url.path == "/v1/info":
            return httpx2.Response(200, json=identity)
        current.calls += 1
        started.set()
        await release.wait()
        assert upstream.content == png()
        return httpx2.Response(200, json={"identity": {**identity,
            "parameters_json": upstream.headers["x-ocr-parameters"]}, "text":
            '<PAGE><BLOCK>table[1,1,990,990]<FORK><table><tr><th colspan="2">金额</th></tr>'
            '<tr><td>&lt;script&gt;alert(1)&lt;/script&gt;</td><td>(1,234.00)</td></tr></table>',
            "finish_reason": "stop", "num_pages_out": 1, "expected_pages": 1, "elapsed_seconds": 0.1})

    async def resolver(_host: str, _port: int) -> object:
        return (ip_address("10.20.0.8"),)

    provider = OcrProvider(lambda _reference: "synthetic-token", lambda: SafeUpstreamJsonClient(
        resolver=resolver, transport=httpx2.MockTransport(response)))
    current = OcrPluginRuntime(PluginManager((provider,)), started, release)
    configuration = PluginConfiguration("ocr", IMPLEMENTATION_REF, True, dumps_canonical_json({
        "models": [NATIVE_MODEL.model_dump(mode="json")]}), '{"service_token":"fixture"}')
    try:
        await current.plugins.start((configuration,))
        yield current
    finally:
        release.set()
        await current.plugins.aclose()


@asynccontextmanager
async def opened(root: Path, database: PostgresDatabase, *, limits: OcrLimits | None = None
                 ) -> AsyncIterator[tuple[OcrStore, list[float]]]:
    key, ledger = root / "backup.key", root / "ledger"
    key.write_bytes(b"k" * 32)
    key.chmod(0o600)
    now = datetime(2026, 11, 7, tzinfo=UTC)
    clock = [now.timestamp()]
    binding: StorageLineage = {
        "database_id": database.profile.database_id, "storage_generation": database.profile.storage_generation,
    }
    write_tombstone_ledger(ledger, b"k" * 32, TombstoneLedgerData(now, now, (), **binding), replace_existing=False)
    runner = BoundedBlockingIoRunner(max_workers=1)
    store = OcrStore(database, OcrDeletionJournal(ledger, key, runner, **binding),
                     limits=limits, clock=lambda: clock[0])
    try:
        async with database:
            await store.astart()
            yield store, clock
    finally:
        await runner.aclose()
