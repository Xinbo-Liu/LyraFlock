"""两个 HTTPS 面的路径和 Host 必须在进入各自认证中间件前隔离。"""

from __future__ import annotations

import asyncio
import sys
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import httpx2 as httpx
import pytest
from fastapi import FastAPI
from starlette.types import Message

import app.main as main_module
import lyraflock_server.combined_application as combined_application
import lyraflock_server.workbench_http as workbench_application
from agent_contracts.deployment.application_data import ApplicationDataLayout
from app.composition.plugins import ApplicationPluginRuntime
from app.composition.runtime import RuntimeApplicationContainer
from app.composition.settings_plan import project_application_runtime_plan
from app.composition.workbench.installation import WorkbenchInstallation
from app.runtime_lifecycle import HardLifecycleDeadlineExceeded, LifecycleTaskSupervisor
from app.schemas.material_readiness import MaterialDomain, MaterialReadinessItem, MaterialReadinessRegistry
from app.settings.config import Settings
from business_workbench import publication
from business_workbench.accounts import AccountStore
from business_workbench.ports import WorkbenchApplicationServices
from business_workbench.uploads import UploadStore
from lyraflock_server.combined_application import create_combined_application
from lyraflock_server.native.workbench_ports import native_workbench_ports
from lyraflock_server.origin_dispatch import OriginDispatch
from lyraflock_server.runtime_storage import runtime_database
from tests.unit.lyraflock_server.installation_support import installation_for


def _dispatch() -> OriginDispatch:
    workbench = FastAPI()

    @workbench.get("/")
    @workbench.get("/business-workbench-api/v1/probe")
    async def workbench_probe() -> dict[str, str]:
        return {"entry": "workbench"}

    return OriginDispatch(
        lifecycle=FastAPI(), workbench=workbench, workbench_host="203.0.113.20:45443",
    )


def test_one_origin_rejects_retired_paths_and_ambiguous_hosts() -> None:
    """只允许当前工作台主机及其公开路径，忽略伪造的身份和转发头。"""

    async def scenario() -> None:
        dispatch = _dispatch()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=dispatch),
            base_url="https://203.0.113.20:45443",
        ) as workbench:
            for path in ("/api/v1/probe", "/internal/v1/auth/probe", "/prod-api/ai-agent/v1",
                         "/api/v1-other/probe", "/_business-workbench/control/shutdown", "/assets-other/probe"):
                for method in ("GET", "POST"):
                    response = await workbench.request(method, path, headers={"Authorization": "Bearer forged"})
                    assert response.status_code == 404
            for host in ("unknown.example:45443", "10.0.0.52:45402"):
                headers = {"Host": host, "X-Forwarded-Host": "203.0.113.20:45443"}
                assert (await workbench.get("/", headers=headers)).status_code == 404
            assert (await workbench.get("/")).json() == {"entry": "workbench"}
            assert (await workbench.get("/business-workbench-api/v1/probe")).json() == {"entry": "workbench"}
            ambiguous_hosts = {"Host": "203.0.113.20:45443, 10.0.0.52:45402"}
            assert (await workbench.get("/", headers=ambiguous_hosts)).status_code == 404
            duplicated_hosts = [("Host", "203.0.113.20:45443"), ("Host", "203.0.113.20:45443")]
            assert (await workbench.get("/", headers=duplicated_hosts)).status_code == 404

    asyncio.run(scenario())


@pytest.mark.parametrize("key", [
    "BUSINESS_TO_AI_PRIVATE_SERVICE_BEARER", "AI_TO_IDENTITY_ACCESS_SERVICE_BEARER",
    "AUTH_POSTGRES_SECRET_FILE", "AI_TOKEN_HMAC_PEPPER", "AI_TOKEN_CUSTODY_KEY",
    "IDENTITY_ACCESS_TARGETS", "BUSINESS_SOURCE_CIDRS",
])
def test_deleted_credentials_cannot_reenable_an_endpoint(tmp_path: Path, key: str) -> None:
    """工作台不需要旧服务身份，残存配置需在启动前指出并拒绝。"""
    from app.settings.loader import load_runtime_settings

    assert isinstance(load_runtime_settings({}, application_root=tmp_path), Settings)
    with pytest.raises(ValueError) as error:
        load_runtime_settings({"LYRAFLOCK_AI_" + key: "discard-this-test-secret"}, application_root=tmp_path)
    assert "discard-this-test-secret" not in str(error.value)


@pytest.mark.parametrize("with_library", (False, True))
def test_combined_factory_shares_runtime_and_bounds_configuration_preparation(
    tmp_path: Path, with_library: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """两个 HTTP 面共享唯一延迟容器；权限预登记超期时不启动资源或开放入口。"""
    preparation: list[str] = []

    async def blocked_preparation(_self: object) -> None:
        preparation.append("started")
        try:
            await asyncio.Event().wait()
        finally:
            preparation.append("cancelled")

    async def unexpected_resource_start(
        _self: object, _resource: object, *, timeout_seconds: float, timeout_reason: str,
    ) -> None:
        pytest.fail("权限预登记尚未完成，不得启动认证、数据库或运行容器")

    monkeypatch.setattr(ApplicationPluginRuntime, "prepare_configuration", blocked_preparation)
    monkeypatch.setattr(main_module, "_HTTP_RUNTIME_STARTUP_TOTAL_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(LifecycleTaskSupervisor, "start", unexpected_resource_start)
    installation = installation_for(
        tmp_path,
        public_origin="https://203.0.113.20:45443",
        https_listen_port=45401,
    )
    if not with_library:
        installation = type(installation).model_validate({
            **installation.model_dump(), "knowledge_root": None, "knowledge_run_ref": None,
            "knowledge_instance_resources": None,
        })
    static_root = installation.static_root
    (static_root / "assets").mkdir(parents=True)
    (static_root / "index.html").write_text("<html></html>", encoding="utf-8")
    layout = ApplicationDataLayout.from_root(installation.data_root)
    settings = Settings.model_validate(
        {
            "conversation_postgres_secret_file": str(installation.application_postgres_secrets.app_core),
            "storage_backup_key_file": str(layout.backup_key_file),
            "storage_generation": installation.storage_generation,
        }
    )
    accounts = AccountStore(runtime_database(installation, "wb_identity"))
    uploads = UploadStore(layout.upload_root, runtime_database(installation, "wb_upload"))
    plan = project_application_runtime_plan(settings, runtime_root=layout.root)
    registry = MaterialReadinessRegistry(
        items=tuple(
            MaterialReadinessItem(
                domain=domain, real_integration_allowed=False, block_reason_code="COMBINED_FACTORY_TEST_BLOCKED"
            )
            for domain in (MaterialDomain.MODEL_SERVICE,)
        )
    )
    before = {str(path.relative_to(layout.root)) for path in layout.root.rglob("*")}
    platform = replace(native_workbench_ports(installation), caller_uid=23180)
    with (
        patch.object(
            publication, "register_publication_routes", wraps=publication.register_publication_routes,
        ) as routes,
        patch.object(
            combined_application, "RuntimeApplicationContainer", wraps=RuntimeApplicationContainer
        ) as runtime_builder,
        patch.object(
            workbench_application,
            "create_business_workbench_application",
            wraps=workbench_application.create_business_workbench_application,
        ) as workbench_factory,
    ):
        app = create_combined_application(
            platform=platform,
            installation=installation,
            settings=settings,
            plan=plan,
            material_registry=registry,
            account_store=accounts,
            upload_store=uploads,
        )
    runtime_builder.assert_called_once()
    workbench_factory.assert_called_once()
    arguments = runtime_builder.call_args.kwargs
    assert arguments["knowledge_authenticator"] is arguments["workbench_execution_identity"]
    assert arguments["knowledge_authenticator"] is workbench_factory.call_args.kwargs["contexts"]
    for name in ("knowledge_runtime_factory", "workbench_uploads", "publication_committed"):
        assert (arguments[name] is not None) is with_library
    assert routes.call_args.kwargs["caller_uid"] == (platform.caller_uid if with_library else None)
    assert workbench_factory.call_args.kwargs["import_preparation"] is (platform.imports if with_library else None)
    assert (workbench_factory.call_args.kwargs["controls"] is not None) is with_library
    workbench_ports = workbench_factory.call_args.kwargs["services"]
    assert isinstance(workbench_ports, WorkbenchApplicationServices)
    runtime = app.state.runtime_container
    assert workbench_ports.conversation is runtime.conversation_service
    assert workbench_ports.capabilities is runtime.capability_service
    assert workbench_ports.readiness is runtime.readiness_service
    assert not hasattr(app.state.workbench_app.state, "runtime_container")
    assert not hasattr(workbench_ports, "astart") and not hasattr(workbench_ports, "aclose")
    assert {str(path.relative_to(layout.root)) for path in layout.root.rglob("*")} == before

    async def startup() -> None:
        events: list[str] = []

        async def receive() -> Message:
            return {"type": "lifespan.startup"}

        async def send(message: Message) -> None:
            events.append(message["type"])

        with pytest.raises(HardLifecycleDeadlineExceeded, match="HTTP_RUNTIME_STARTUP_TIMEOUT"):
            await asyncio.wait_for(app({"type": "lifespan"}, receive, send), timeout=0.5)
        assert events == ["lifespan.startup.failed"]
        assert preparation == ["started", "cancelled"]
        assert runtime.lifecycle_state == "closed"

    asyncio.run(startup())
    (static_root / "index.html").unlink()
    with pytest.raises(ValueError, match="业务工作台静态页面制品不可用"):
        create_combined_application(
            platform=native_workbench_ports(installation),
            installation=installation,
            settings=settings,
            plan=plan,
            material_registry=registry,
            account_store=accounts,
            upload_store=uploads,
        )



@pytest.mark.skipif(sys.platform != "linux", reason="原生 Caddy 安装器仅在 Linux 运行")
def test_gateway_uses_the_same_path_whitelists(tmp_path: Path) -> None:
    """网关只暴露同源工作台，绑定内部 HTTPS 端口并拒绝历史 API。"""
    from deploy.workbench_host.install_linux import _gateway_caddyfile

    def gateway_installation(
        *,
        public_origin: str = "https://kb.example:45443",
        https_listen_host: str | None = None,
    ) -> WorkbenchInstallation:
        return installation_for(
            tmp_path,
            public_origin=public_origin,
            https_listen_host=https_listen_host,
            https_listen_port=45401,
            tls_certificate=tmp_path / "certificate.pem",
            tls_private_key=tmp_path / "key.pem",
        )

    active = _gateway_caddyfile(gateway_installation())
    assert '"https://kb.example:45401" {' in active
    assert '"https://kb.example:45443" {' not in active
    assert '"https://kb.example:45444" {' not in active
    assert "@workbench path / /business-workbench-api /assets/* /business-workbench-api/*" in active
    assert "/api/v1/" not in active and "/internal/v1/" not in active
    assert "/_business-workbench/control/" not in active
    assert active.count("reverse_proxy 127.0.0.1:8090") == 1
    private = _gateway_caddyfile(
        gateway_installation(
            public_origin="https://203.0.113.20:45443",
            https_listen_host="0.0.0.0",
        )
    )
    assert '"https://203.0.113.20:45401" {\n bind 0.0.0.0' in private
    assert '"https://203.0.113.20:45443" {' not in private
