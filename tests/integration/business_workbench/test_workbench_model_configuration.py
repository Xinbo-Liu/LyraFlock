"""工作台真实账户授权及模型配置 HTTP 合同。"""

import asyncio
from dataclasses import replace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from agent_contracts.runtime.model_configuration import TextCheckResult
from app.composition.model_profiles import RuntimeModelCompiler
from app.infrastructure.model_configuration import PostgresModelConfigurationStore
from app.infrastructure.model_deployment import ModelDeploymentBinding
from app.infrastructure.postgres import PostgresDatabase
from model_gateway.providers.vllm import compile_vllm_model_provider_profile
from model_gateway.settings import build_model_provider_settings
from tests.integration.business_workbench.workbench_api_support import (
    _application,
    _initialize_accounts,
    _plan,
    _static_root,
    isolate_task_dependencies,
)

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("prevalidated_windows_private_acl")]


def test_model_administration_uses_current_account_and_revision(
    tmp_path: Path, postgres_test_databases: dict[str, PostgresDatabase], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """普通成员只能查询档位；管理员保存和恢复必须比较修订，非法值不产生记录。"""
    isolate_task_dependencies(monkeypatch)
    plan = _plan(Path(__file__).resolve().parents[3], tmp_path / "state", postgres_test_databases)
    plan = replace(plan, upstreams=replace(plan.upstreams, models=(ModelDeploymentBinding(build_model_provider_settings(
        provider_ref="vllm_chat_http_v1", timeout_seconds=300, temperature=1,
        provider_options={"endpoint_url": "http://127.0.0.1:18134/v1/chat/completions", "model_id": "test",
                          "allowed_hosts": "127.0.0.1:18134", "allowed_ip_cidrs": "127.0.0.1/32",
                          "tools": "true", "structured_output": "true",
                          "template_profile": "qwen", "context_length": "65536"})),)))
    password = "independent model configuration test password"
    accounts = _initialize_accounts(postgres_test_databases["wb_identity"], "admin", password,
                                    organization_context_ref="org_test", department_ref="ops")
    origin, api = "https://workbench.example.internal", "/business-workbench-api/v1"
    description = RuntimeModelCompiler(
        compile_vllm_model_provider_profile(plan.upstreams.models[0].settings)
    ).description
    ref = description.model_ref

    async def prepare() -> None:
        async with postgres_test_databases["app_core"] as database:
            await PostgresModelConfigurationStore(database).prepare((description.initial_registration(),))

    asyncio.run(prepare())
    path = api + "/models/" + ref + "/configuration"
    diagnostic = api + "/models/" + ref + "/text-check"
    checks: list[str] = []

    async def check(compiler: RuntimeModelCompiler) -> TextCheckResult:
        checks.append(compiler.description.model_ref)
        return TextCheckResult.INCOMPLETE

    monkeypatch.setattr(RuntimeModelCompiler, "check_text", check)
    with TestClient(_application(plan, accounts, _static_root(tmp_path)), base_url=origin) as client:
        assert client.get(path).status_code == 401
        assert client.post(diagnostic, headers={"Origin": origin}).status_code == 401
        session = client.post(api + "/account/login", headers={"Origin": origin},
                              json={"username": "admin", "password": password}).json()
        headers = {"Origin": origin, session["csrf_header"]: session["csrf_token"]}
        directory = client.get(api + "/models").json()["data"]
        assert directory["active_model_ref"] == ref and [m["name"] for m in directory["models"]] == ["test"]
        assert not checks and directory["models"][0].get("last_text_check") is None
        assert client.post(diagnostic, headers={"Origin": origin}).status_code == 403
        assert not checks
        response = client.post(diagnostic, headers=headers)
        assert response.status_code == 200, response.text
        receipt = response.json()["data"]
        assert set(receipt) == {"result", "checked_at"} and receipt["result"] == "stream_incomplete"
        assert client.get(api + "/models").json()["data"]["models"][0]["last_text_check"] == receipt
        initial = client.get(path).json()["data"]
        assert initial["revision"] == 1
        config = initial["configuration"]
        config["default_mode"] = "low"
        update = {"expected_revision": 1, "configuration": config}
        assert client.put(path, headers={"Origin": origin}, json=update).status_code == 403
        saved = client.put(path, headers=headers, json=update)
        assert saved.status_code == 200, saved.text
        assert saved.json()["data"]["revision"] == 2
        conflict = client.put(path, headers=headers, json=update)
        assert conflict.status_code == 409 and conflict.json()["error"]["code"] == "MODEL_CONFIGURATION_CONFLICT"
        exhausted = client.put(path, headers=headers,
            json={"expected_revision": 2**53 - 1, "configuration": config})
        assert exhausted.status_code == 400, exhausted.text
        config["profiles"][0]["generation"]["seed"] = True
        invalid = client.put(path, headers=headers, json={"expected_revision": 2, "configuration": config})
        assert invalid.status_code == 400, invalid.text
        assert client.get(path + "/history", params={"before": 2**64}).status_code == 400
        invalid_target = client.post(path + "/restore", headers=headers,
                                     json={"expected_revision": 2, "target_revision": 2**64})
        assert invalid_target.status_code == 400, invalid_target.text
        missing_target = client.post(path + "/restore", headers=headers,
                                     json={"expected_revision": 2, "target_revision": 999})
        assert missing_target.status_code == 400, missing_target.text
        restored = client.post(path + "/restore", headers=headers,
                               json={"expected_revision": 2, "target_revision": 1})
        assert restored.status_code == 200, restored.text
        assert restored.json()["data"]["revision"] == 3
        assert client.get(api + "/model-profiles").json()["data"]["default_mode"] == "medium"
        created = client.post(api + "/account/accounts", headers=headers, json={
            "username": "member", "password": password, "organization_context_ref": "org_test",
            "department_ref": "research", "role": "member",
        })
        assert created.status_code == 201, created.text
        client.post(api + "/account/logout", headers=headers)
        session = client.post(api + "/account/login", headers={"Origin": origin},
                              json={"username": "member", "password": password}).json()
        headers = {"Origin": origin, session["csrf_header"]: session["csrf_token"]}
        assert client.get(api + "/model-profiles").status_code == 200
        assert client.get(api + "/models").status_code == 403
        assert client.get(api + "/models/registration-services").status_code == 403
        assert client.post(api + "/models", headers=headers, json={
            "generation": "sha256:" + "a" * 64, "service_ref": "generation", "model_id": "short-model",
        }).status_code == 403
        assert (
            client.put(api + f"/models/{ref}/activation", headers=headers, json={"expected_model_ref": ref}).status_code
            == 403
        )
        assert client.get(path).status_code == 403
        assert client.post(diagnostic, headers=headers).status_code == 403
        assert checks == [ref]
        assert client.get(path + "/history").status_code == 403
        assert client.post(path + "/restore", headers=headers,
                           json={"expected_revision": 3, "target_revision": 1}).status_code == 403
