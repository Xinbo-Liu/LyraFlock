"""模型写入回执与只读部署目录的故障边界。"""

import json
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from httpx2 import ASGITransport, AsyncClient

from agent_runtime.ports import ModelPort
from app.application.auth.catalog import AuthorizationCatalogState
from app.application.model_configuration.service import (
    ModelConfigurationConflict,
    ModelConfigurationService,
    ModelConfigurationStore,
    ModelConfigurationUnavailable,
)
from app.application.plugins.configuration import (
    PluginConfigurationService,
)
from app.application.plugins.configuration_policy import (
    PluginConfigurationNotFound,
    PluginConfigurationUnavailable,
)
from app.application.storage_errors import StorageCommitOutcomeUnknown, StorageUnavailableError
from app.composition.model_profiles import RuntimeModelCompiler
from app.schemas.model_catalog import DeploymentModelCatalog, DeploymentModelService, ModelUse
from app.schemas.model_configuration import (
    ChatModelDirectory,
    ModelConfigurationRevision,
    RegisteredChatModel,
    initial_model_configuration,
)
from app.schemas.plugin_configuration import PluginConfigurationRevision
from business_workbench import model_catalog
from business_workbench.accounts import CSRF_HEADER, SESSION_COOKIE, AccountError, AccountService, AccountSession
from business_workbench.context import BusinessWorkbenchRequestContextProvider
from business_workbench.ports import WorkbenchApplicationServices, WorkbenchConversationPort
from business_workbench.transport import BUSINESS_WORKBENCH_MODELS_PATH
from host_filesystem.model_projection import model_projection_generation
from internal_plugins.ocr.models import NativeOcrParameters, OcrModelPolicy, OcrPluginConfiguration
from lyraflock_server.workbench_http import create_business_workbench_schema_application
from model_gateway.providers.vllm import compile_vllm_model_provider_profile
from model_gateway.settings import build_model_provider_settings


@pytest.fixture
def projected_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> tuple[ChatModelDirectory, Mock, Path]:
    """使用真实 JSON 与公开值对象，文件身份和数据库分别位于独立端口。"""
    monkeypatch.setattr(model_catalog, "read_model_projection", lambda path, *, maximum: path.read_bytes())
    directory = ChatModelDirectory(models=(RegisteredChatModel(
        model_ref="chat", name="Chat", provider_ref="vllm_chat_http_v1", managed=True,
    ),), active_model_ref="chat")
    catalog = DeploymentModelCatalog(configuration_digest="sha256:" + "a" * 64, services=(DeploymentModelService(
        service_ref="multimodal", node="inference", owner="managed", role="multimodal", capacity_ref="gpu",
        admission="runtime", slots=1, bindings=(
            ModelUse(binding_ref="chat", purpose="chat", adapter="vllm_chat_http_v1", model_id="multimodal",
                     policy_ref="chat", credential_reference_assigned=True),
            ModelUse(binding_ref="ocr", purpose="ocr", adapter="unlimited", model_id="ocr",
                     policy_ref="ocr-primary", credential_reference_assigned=False),
        ),
    ),))
    (tmp_path / "model-catalog.json").write_text(catalog.model_dump_json(), encoding="utf-8")
    (tmp_path / "model-generation.json").write_text(json.dumps(model_projection_generation(
        catalog.model_dump_json().encode(), catalog.configuration_digest)), encoding="utf-8")
    (tmp_path / "model-checks.json").write_text(json.dumps({
        "configuration_digest": catalog.configuration_digest,
        "checks": {key: {"checked_at": "2026-01-01T00:00:00Z", "result": "verified"} for key in ("chat", "ocr")},
    }), encoding="utf-8")
    conversations = Mock(spec=WorkbenchConversationPort)
    conversations.model_configuration = AsyncMock(spec=ModelConfigurationService)
    conversations.model_configuration.current.return_value = ModelConfigurationRevision(
        model_ref="chat", revision=3, configuration=initial_model_configuration(),
        created_at=datetime(2026, 1, 1, tzinfo=UTC), modified_by="administrator",
    )
    conversations.plugin_configuration = AsyncMock(spec=PluginConfigurationService)
    conversations.plugin_configuration.current.return_value = PluginConfigurationRevision(
        plugin_id="ocr", revision=7, created_at=datetime(2026, 1, 1, tzinfo=UTC), modified_by="administrator",
        configuration=OcrPluginConfiguration(default_model="ocr-primary", models=(
            OcrModelPolicy(model_ref="ocr-primary", parameters=NativeOcrParameters()),
        )),
    )
    return directory, conversations, tmp_path / "plugins.json"


@pytest.mark.anyio
@pytest.mark.parametrize("failure", ("unconfigured", "absent", "missing", "missing_broken_marker",
                                    "malformed", "schema", "unreadable"))
async def test_catalog_failure_preserves_authoritative_directory(
    projected_directory: tuple[ChatModelDirectory, Mock, Path], monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    """缺失或无效的部署文件不阻断独立策略入口，也不伪造空策略。"""
    directory, conversations, plugin_file = projected_directory
    catalog_file = plugin_file.with_name("model-catalog.json")
    if failure in {"absent", "missing", "missing_broken_marker"}:
        catalog_file.unlink()
        if failure == "absent":
            plugin_file.with_name("model-generation.json").unlink()
            plugin_file.with_name("model-checks.json").unlink()
        elif failure == "missing_broken_marker":
            plugin_file.with_name("model-generation.json").write_text("{")
    elif failure in {"malformed", "schema"}:
        catalog_file.write_text("{" if failure == "malformed" else "{}", encoding="utf-8")
    elif failure == "unreadable":
        monkeypatch.setattr(model_catalog, "read_model_projection", Mock(side_effect=PermissionError("private path")))
    result = await model_catalog.with_deployment(
        directory, None if failure == "unconfigured" else plugin_file, conversations,
    )
    assert result.models == directory.models and result.active_model_ref == directory.active_model_ref
    assert result.deployment is None
    missing = failure in {"unconfigured", "absent"}
    assert result.deployment_status == ("not_deployed" if missing else "unavailable")
    assert result.deployment_checks_status == ("not_checked" if missing else "unavailable")
    conversations.plugin_configuration.current.assert_not_awaited()
    conversations.model_configuration.current.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize("checks", ("current", "missing", "malformed", "schema", "invalid_digest", "stale",
                                  "partial", "extra"))
async def test_checks_failure_keeps_catalog_and_policy_revisions(
    projected_directory: tuple[ChatModelDirectory, Mock, Path], checks: str,
) -> None:
    """只有同摘要的有效协议回执进入展示，坏回执不隐藏可管理的当前策略。"""
    directory, conversations, plugin_file = projected_directory
    check_file = plugin_file.with_name("model-checks.json")
    if checks == "missing":
        check_file.unlink()
    elif checks == "malformed":
        check_file.write_text("{", encoding="utf-8")
    elif checks == "schema":
        check_file.write_text(check_file.read_text(encoding="utf-8").replace("verified", "unknown"), encoding="utf-8")
    elif checks == "invalid_digest":
        check_file.write_text(json.dumps({"configuration_digest": None, "checks": {}}), encoding="utf-8")
    elif checks == "stale":
        check_file.write_text(check_file.read_text(encoding="utf-8").replace("a" * 64, "b" * 64), encoding="utf-8")
    elif checks in {"partial", "extra"}:
        document = json.loads(check_file.read_bytes())
        chat = document["checks"].pop("chat")
        if checks == "extra":
            document["checks"]["unknown"] = chat
        check_file.write_text(json.dumps(document), encoding="utf-8")
    result = await model_catalog.with_deployment(directory, plugin_file, conversations)
    assert result.deployment_status == "available" and result.deployment is not None
    expected_status = {"current": "available", "missing": "not_checked", "stale": "stale"}
    assert result.deployment_checks_status == expected_status.get(checks, "unavailable")
    chat, ocr = result.deployment.services[0].bindings
    assert (chat.policy_revision, chat.policy_enabled) == (3, True)
    assert (ocr.policy_revision, ocr.policy_enabled) == (7, True)
    assert (ocr.latest_check is not None) is (checks in {"current", "partial"})


@pytest.mark.anyio
@pytest.mark.parametrize("failure", ("missing", "malformed", "old_pair", "changed_bytes", "switching"))
async def test_only_the_selected_generation_can_supply_verified_observations(
    projected_directory: tuple[ChatModelDirectory, Mock, Path], failure: str,
) -> None:
    """旧目录与旧回执彼此一致也须核当前发布证明；切换期间不展示已验证结果。"""
    directory, conversations, plugin_file = projected_directory
    marker, catalog = (plugin_file.with_name(name) for name in ("model-generation.json", "model-catalog.json"))
    if failure == "missing":
        marker.unlink()
    elif failure == "malformed":
        marker.write_text("{}", encoding="utf-8")
    elif failure == "old_pair":
        current = catalog.read_bytes().replace(b"a" * 64, b"b" * 64)
        marker.write_text(json.dumps(model_projection_generation(current, "sha256:" + "b" * 64)), encoding="utf-8")
    elif failure == "changed_bytes":
        catalog.write_bytes(catalog.read_bytes() + b"\n")
    else:
        plugin_file.with_name("model-drain.json").write_text('{"operation":"switch","scopes":["ocr:ocr-primary"]}')
    result = await model_catalog.with_deployment(directory, plugin_file, conversations)
    assert result.deployment_checks_status == "unavailable" and result.models == directory.models
    if failure == "switching":
        assert result.deployment is not None and result.deployment_status == "available"
        assert all(use.latest_check is None for service in result.deployment.services for use in service.bindings)
    else:
        assert result.deployment is None
        assert result.deployment_status == {"missing": "unprepared", "malformed": "unavailable"}.get(failure, "stale")
        conversations.plugin_configuration.current.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize("policy", ("missing", "unbound", "disabled", "unreadable"))
async def test_policy_absence_is_not_disabled_and_storage_failure_is_not_projection_failure(
    projected_directory: tuple[ChatModelDirectory, Mock, Path], policy: str,
) -> None:
    """未登记和未绑定没有启用结论；权威读取异常仍按原故障向上返回。"""
    directory, conversations, plugin_file = projected_directory
    reader = conversations.plugin_configuration.current
    if policy == "missing":
        reader.side_effect = PluginConfigurationNotFound("尚未登记")
    elif policy == "unreadable":
        reader.side_effect = PluginConfigurationUnavailable("private policy failure")
        with pytest.raises(PluginConfigurationUnavailable):
            await model_catalog.with_deployment(directory, plugin_file, conversations)
        return
    else:
        configuration = OcrPluginConfiguration(enabled=policy != "disabled", default_model="ocr-other", models=(
            OcrModelPolicy(model_ref="ocr-other", parameters=NativeOcrParameters()),
            OcrModelPolicy(model_ref="ocr-primary", parameters=NativeOcrParameters()),
        ) if policy == "disabled" else (OcrModelPolicy(model_ref="ocr-other", parameters=NativeOcrParameters()),))
        reader.return_value = reader.return_value.model_copy(update={"configuration": configuration})
    result = await model_catalog.with_deployment(directory, plugin_file, conversations)
    assert result.deployment is not None
    ocr = result.deployment.services[0].bindings[1]
    assert ocr.policy_enabled is (False if policy == "disabled" else None)
    assert ocr.policy_revision == (None if policy == "missing" else 7)


def _compiler(name: str) -> RuntimeModelCompiler:
    """使用真实参数编译器，仅替代本测试不会调用的远端模型端口。"""
    return RuntimeModelCompiler(compile_vllm_model_provider_profile(build_model_provider_settings(
        provider_ref="vllm_chat_http_v1", timeout_seconds=300, temperature=1,
        provider_options={"endpoint_url": "http://127.0.0.1:18134/v1/chat/completions", "model_id": name,
                          "allowed_hosts": "127.0.0.1:18134", "allowed_ip_cidrs": "127.0.0.1/32",
                          "tools": "true", "structured_output": "true",
                          "template_profile": "qwen", "context_length": "65536"})), gateway=Mock(spec=ModelPort))


@pytest.mark.anyio
async def test_activation_receipt_survives_unavailable_post_commit_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    authorized_session: tuple[AccountService, AccountSession, str, AsyncMock],
) -> None:
    """真实路由和用例提交一次；后续目录、策略、存储故障不会改写该次回执。"""
    accounts, session, token, _ = authorized_session
    first, second = _compiler("first"), _compiler("second")
    original, target = first.description.model_ref, second.description.model_ref
    selected = original
    commits = 0
    store = AsyncMock(spec=ModelConfigurationStore)
    store.latest.return_value = ModelConfigurationRevision(
        model_ref=target, revision=7, configuration=initial_model_configuration(),
        created_at=datetime(2026, 1, 1, tzinfo=UTC), modified_by="administrator",
    )

    async def commit(model_ref: str, expected: str) -> None:
        nonlocal selected, commits
        if selected != expected:
            raise ModelConfigurationConflict("默认模型已变化")
        selected, commits = model_ref, commits + 1

    store.activate.side_effect = commit
    store.active.side_effect = ModelConfigurationUnavailable("private authoritative read failure")
    manager = ModelConfigurationService(store, {original: first, target: second})
    services = Mock(spec=WorkbenchApplicationServices)
    services.conversation.model_configuration = manager
    projection = AsyncMock(side_effect=ModelConfigurationUnavailable("private projection failure"))
    monkeypatch.setattr("business_workbench.model_configuration.with_deployment", projection)
    (tmp_path / "assets").mkdir()
    (tmp_path / "index.html").write_text("<!doctype html>", encoding="utf-8")
    app = create_business_workbench_schema_application(
        services=services,
        contexts=BusinessWorkbenchRequestContextProvider(accounts.store, AuthorizationCatalogState()),
        account_store=accounts.store, static_root=tmp_path, base_url="https://workbench.example.internal",
    )
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="https://workbench.example.internal",
        cookies={SESSION_COOKIE: token},
    ) as client:
        headers = {"Origin": str(client.base_url).rstrip("/"), CSRF_HEADER: session.csrf_token}
        path = f"{BUSINESS_WORKBENCH_MODELS_PATH}/{target}/activation"
        body = {"expected_model_ref": original}
        response = await client.put(path, headers=headers, json=body)
        assert response.status_code == 200, response.text
        assert response.json()["data"]["active_model_ref"] == selected == target
        assert response.json()["data"]["deployment"] is None
        assert commits == 1
        store.active.assert_not_awaited()
        projection.assert_not_awaited()

        # 独立重读仍如实返回权威存储故障，过期选择仍被拒绝。
        assert (await client.get(BUSINESS_WORKBENCH_MODELS_PATH)).status_code == 503
        stale = await client.put(path, headers=headers, json=body)
        assert stale.status_code == 409 and commits == 1
        assert stale.json()["error"]["code"] == "MODEL_CONFIGURATION_CONFLICT"

        for failure, status in ((StorageUnavailableError, 503), (StorageCommitOutcomeUnknown, 500)):
            store.activate.side_effect = failure("private storage failure")
            failed = await client.put(path, headers=headers, json=body)
            assert failed.status_code == status and "private" not in failed.text
        store.activate.reset_mock()
        store.latest.side_effect = ModelConfigurationUnavailable("private policy failure")
        assert (await client.put(path, headers=headers, json=body)).status_code == 503
        store.activate.assert_not_awaited()

        monkeypatch.setattr(accounts.store, "administrator_context", Mock(side_effect=AccountError("forbidden", 403)))
        assert (await client.put(path, headers=headers, json=body)).status_code == 403
        store.activate.assert_not_awaited()
