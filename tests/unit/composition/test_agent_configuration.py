"""核对 agent 资源在 Settings、应用装配和隔离评测配置之间保持同一受理值。"""

import json
from pathlib import Path

import pytest

from agent_runtime.configuration import RuntimeConfiguration
from app.application.conversation.memory_store import InMemoryConversationStore
from app.application.runtime_resources import AsyncClosePort
from app.composition.model_admission import build_model_resource_admission
from app.composition.model_configuration import task_model_configuration
from app.composition.services import build_conversation_services
from app.composition.settings_plan import project_application_runtime_plan
from app.composition.upstream import load_runtime_upstream_profiles
from model_gateway.providers.catalog import DEFAULT_MODEL_PROVIDER_REGISTRY
from model_gateway.providers.planning import prepare_model_provider_plan
from tests.settings_test_support import build_test_settings
from tests.unit.composition.composition_upstream_test_support import _registry


def test_configured_multi_concurrency_cannot_fall_back_to_process_local_admission() -> None:
    """多进程试验缺少共享目录时失败关闭，不能在每进程各放行四路。"""
    with pytest.raises(ValueError, match="共享容量目录"):
        build_model_resource_admission("model_trial", "", max_concurrency=4)
    assert build_model_resource_admission("model_trial", "", max_concurrency=1) is not None


def test_resource_configuration_reaches_application_and_installed_evaluation(tmp_path: Path) -> None:
    """单模型调用可配置，评测和在线应用使用同一份中立额度，不混入厂商参数。"""
    lock_directory = tmp_path / "locks"
    lock_directory.mkdir()
    settings = build_test_settings(
        conversation_postgres_secret_file=str(tmp_path / "core-profile.json"),
        storage_backup_key_file=str(tmp_path / "backup.key"),
        task_timeout_seconds=90, task_model_call_limit=1, task_tool_call_limit=4,
        task_delegation_limit=0, task_delegation_depth=0, task_active_children=1,
        task_input_limit_bytes=65536, model_gateway_provider_ref="ollama_native_http_v2",
        model_resource_lock_directory=str(lock_directory),
        model_gateway_max_concurrency=4,
        model_gateway_provider_options="endpoint_url=http://127.0.0.1:11434/api/chat;model_id=fixture-model;"
                                       "allowed_hosts=127.0.0.1:11434;allowed_ip_cidrs=127.0.0.1/32;task_thinking=false",
    )
    plan = project_application_runtime_plan(settings, runtime_root=tmp_path)
    config = plan.runtime_configuration
    assert plan.upstreams.model_gateway_max_concurrency == 4
    assert config.timeout_seconds == 90 and config.limits.model_calls == 1
    assert config.limits.tool_calls == 4 and config.limits.delegations == 0
    raw, credential = task_model_configuration(settings)
    assert credential == b""
    application = json.loads(raw)["application"]
    assert application["model_resource_lock_directory"] == str(lock_directory)
    assert application["model_gateway_max_concurrency"] == 4
    installed = application["agent_runtime"]
    assert installed == {"timeout_seconds": 90, "limits": {
        "model_calls": 1, "tool_calls": 4, "delegations": 0, "delegation_depth": 0,
        "active_children": 1, "input_bytes": 65536}}


def test_default_resources_have_no_answer_step_quota(tmp_path: Path) -> None:
    """组合默认值继承唯一 core 配置；受理参数仅约束资源而不保留修复或综合字段。"""
    settings = build_test_settings(conversation_postgres_secret_file=str(tmp_path / "core-profile.json"),
                                   storage_backup_key_file=str(tmp_path / "backup.key"))
    assert project_application_runtime_plan(settings, runtime_root=tmp_path).runtime_configuration == (
        RuntimeConfiguration())


def test_vllm_application_startup_reuses_the_prepared_provider(tmp_path: Path) -> None:
    """启动入口复用用途目录编译的提供方合同并装配原生任务服务。"""
    settings = build_test_settings(conversation_postgres_secret_file=str(tmp_path / "core-profile.json"),
        storage_backup_key_file=str(tmp_path / "backup.key"), model_gateway_provider_ref="vllm_chat_http_v1",
        model_gateway_provider_options="endpoint_url=http://127.0.0.1:18134/v1/chat/completions;model_id=unit;"
            "allowed_hosts=127.0.0.1:18134;allowed_ip_cidrs=127.0.0.1/32;context_length=65536")
    runtime = project_application_runtime_plan(settings, runtime_root=tmp_path)
    profiles = load_runtime_upstream_profiles(runtime.upstreams)
    agent = prepare_model_provider_plan(profiles.models[0].settings, registry=DEFAULT_MODEL_PROVIDER_REGISTRY)
    assert agent.compiled_contract == profiles.models[0].compiled_contract
    resources: list[AsyncClosePort] = []
    assert build_conversation_services(plan=runtime, store=InMemoryConversationStore(),
        material_registry=_registry(allowed=True), runtime_resources=resources) is not None
