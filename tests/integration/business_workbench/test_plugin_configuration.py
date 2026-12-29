"""真实实例策略存储与管理员接口；并发修订和授权失败不能覆盖已有配置。"""

import asyncio
from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from typing import cast

import httpx2
import pytest
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse

from app.application.plugins.configuration import (
    PluginConfigurationService,
)
from app.application.plugins.configuration_policy import (
    PluginConfigurationConflict,
    PluginConfigurationInvalid,
    PluginConfigurationUnavailable,
)
from app.infrastructure.plugins.policies import PostgresPluginPolicyStore
from app.infrastructure.postgres import PostgresDatabase
from app.schemas.mcp_configuration import McpAdmission, McpPluginConfiguration
from app.schemas.plugin_configuration import PluginActivationConfiguration
from app.schemas.time_calibration import TIME_CALIBRATION_PLUGIN_ID, TimeCalibrationConfiguration
from business_workbench.accounts import AccountError, AccountService, AccountStore
from business_workbench.context import BusinessWorkbenchRequestContextProvider
from business_workbench.plugins import register_plugin_routes
from business_workbench.ports import WorkbenchConversationPort

pytestmark = [pytest.mark.integration, pytest.mark.anyio, pytest.mark.usefixtures("prevalidated_windows_private_acl")]


async def test_policy_cas_authorization_and_unavailable_configuration(
    postgres_test_databases: dict[str, PostgresDatabase],
) -> None:
    """两个调用者争用原修订只接受一次；成员不能写配置，损坏数据不会被默认值遮盖。"""
    async with postgres_test_databases["app_core"] as core, postgres_test_databases["wb_identity"] as identity:
        store = PostgresPluginPolicyStore(core)
        admission = McpAdmission.model_validate({
            "targets": [{"target_id": "primary", "host": "mcp.example.com"}],
            "auth_profiles": {"reader": {"authentication_subject": "public-reader",
                "allowed_target_ids": ["primary"], "allow_anonymous": True}},
            "permissions": {"records.read": {"remote_tools": ["read_records"], "required_scopes": ["records.read"]}},
        })
        admission_reads: list[str] = []

        def read_admission(plugin_id: str) -> McpAdmission:
            """记录真正进入配置用例的实例身份，权限拒绝不得提前读取部署选项。"""
            admission_reads.append(plugin_id)
            return admission

        service = PluginConfigurationService(store, mcp_admission=read_admission)
        draft = McpPluginConfiguration(admission_profile_ref="research")
        registered = await asyncio.gather(*(PluginConfigurationService(store).transition(
            "research", draft, action="register", expected_revision=0, operation_id=f"registration_{number}")
            for number in range(2)), return_exceptions=True)
        assert sum(isinstance(value, PluginConfigurationConflict) for value in registered) == 1
        assert (await service.current("research")).revision == 1
        with pytest.raises(PluginConfigurationInvalid):
            await service.update("research", PluginActivationConfiguration(enabled=False),
                                 expected_revision=1, modified_by="fixture")
        async with core.transaction(read_only=True) as transaction:
            history = await transaction.fetch_all(
                "SELECT revision,configuration_json::json->>'kind' AS kind "
                "FROM app_core.plugin_configuration_revisions WHERE plugin_id='research' ORDER BY revision")
        assert [(row["revision"], row["kind"]) for row in history] == [(1, "mcp")]

        original = await service.resolve_time()
        changed = TimeCalibrationConfiguration(timezone="US/Eastern")
        results = await asyncio.gather(*(PluginConfigurationService(store).update(
            TIME_CALIBRATION_PLUGIN_ID, changed, expected_revision=1, modified_by="fixture") for _ in range(2)),
            return_exceptions=True)
        assert sum(isinstance(value, PluginConfigurationConflict) for value in results) == 1
        assert (await service.current(TIME_CALIBRATION_PLUGIN_ID)).revision == 2
        assert original.revision == 1 and original.configuration.timezone == "Asia/Shanghai"
        async with identity.transaction() as tx:
            for role in ("platform_admin", "member"):
                await tx.execute("INSERT INTO account VALUES(%s,%s,'org','dept',%s,1,'space','unused',1,1,0,0)",
                                 (role, role, role))
        accounts = AccountStore(identity)
        sessions = {role: (await accounts.issue_session(role, 1, 1))[1] for role in ("platform_admin", "member")}
        app = FastAPI()

        @app.middleware("http")
        async def authenticated(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
            request.state.workbench_session = sessions[request.headers.get("fixture-role", "member")]
            request.state.trace_id = "trc_" + "a" * 32
            return await call_next(request)

        @app.exception_handler(AccountError)
        async def account_error(_request: Request, error: AccountError) -> JSONResponse:
            return JSONResponse({"reason": error.reason}, status_code=error.status)

        register_plugin_routes(app, cast(WorkbenchConversationPort, SimpleNamespace(plugin_configuration=service)),
                               AccountService(accounts), cast(BusinessWorkbenchRequestContextProvider, None))
        path = "/business-workbench-api/v1/plugins/" + TIME_CALIBRATION_PLUGIN_ID + "/configuration"
        configuration = changed.model_dump(mode="json")
        body = {"expected_revision": 2, "configuration": configuration}
        async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app), base_url="https://fixture") as client:
            assert (await client.get(path)).status_code == 403
            assert (await client.put(path, json=body)).status_code == 403
            plugin_path = "/business-workbench-api/v1/plugins/" + TIME_CALIBRATION_PLUGIN_ID
            assert (await client.post(plugin_path + "/validate", json=body)).status_code == 403
            denied_probe = await client.post(plugin_path + "/probe", json={"expected_revision": 2,
                "configuration": {"connection": {"endpoint": "https://mcp.example.com/mcp", "auth_profile": "reader"}},
                "operation_id": "probe_denied"})
            assert denied_probe.status_code == 403
            assert (await client.get(plugin_path + "/probe/probe_denied")).status_code == 403
            admin = {"fixture-role": "platform_admin"}
            admission_path = "/business-workbench-api/v1/plugins/research/mcp-admission"
            assert (await client.get(admission_path)).status_code == 403
            assert not admission_reads
            permitted = await client.get(admission_path, headers=admin)
            assert permitted.status_code == 200 and permitted.json()["data"] == admission.model_dump(mode="json")
            assert admission_reads == ["research"]
            timezone_path = "/business-workbench-api/v1/plugins/timezones"
            assert (await client.get(timezone_path)).status_code == 403
            candidates = await client.get(timezone_path, headers=admin)
            assert candidates.status_code == 200
            timezones = candidates.json()["data"]["timezones"]
            assert timezones == sorted(set(timezones)) and {"UTC", "Asia/Shanghai", "US/Eastern"} <= set(timezones)
            assert "localtime" not in timezones
            saved = await client.put(path, json=body, headers=admin)
            assert saved.status_code == 200 and saved.json()["data"]["revision"] == 3
            assert saved.json()["data"]["configuration"]["timezone"] == "US/Eastern"
            conflict = await client.put(path, json=body, headers=admin)
            assert conflict.status_code == 409 and conflict.json() == {"reason": "plugin_configuration_conflict"}
            assert conflict.headers["X-Trace-Id"] == "trc_" + "a" * 32
            for timezone in ("invalid/zone", "localtime"):
                invalid = {"expected_revision": 3, "configuration": {**configuration, "timezone": timezone}}
                assert (await client.put(path, json=invalid, headers=admin)).status_code == 422
            current = await service.current(TIME_CALIBRATION_PLUGIN_ID)
            assert current.revision == 3 and current.configuration == changed
        async with core.transaction() as tx:
            await tx.execute("UPDATE plugin_configuration_revisions SET configuration_json='{}' "
                             "WHERE plugin_id=%s AND revision=3", (TIME_CALIBRATION_PLUGIN_ID,))
        with pytest.raises(PluginConfigurationUnavailable):
            await service.resolve_time()
        with pytest.raises(PluginConfigurationUnavailable):
            await service.current("missing")
