"""评测任务复用模型注册表、生命周期和冻结的应用配置。"""

import asyncio
import base64
import json
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from agent_contracts.deployment.runtime_layout import (
    MODEL_RESOURCE_LOCK_DIRECTORY_PATH,
    TASK_MODEL_CREDENTIAL_ID,
)
from agent_contracts.knowledge.primitives import canonical_json_bytes_v1, decode_canonical_json_object_v1
from agent_contracts.runtime.model_configuration import TaskModelBinding
from agent_contracts.runtime.timezone import PROJECT_DISPLAY_TIMEZONE
from app.composition import evaluation_model
from app.composition.model_configuration import task_model_configuration
from app.composition.model_profiles import RuntimeModelCompiler
from app.infrastructure import model_registration
from app.settings.config import Settings
from deploy.bounded_subprocess import BoundedProcessResult
from deploy.knowledge_base import install_query
from knowledge_base.adapters.execution import linux_task_engine, task_profiles
from model_gateway.admission import ModelResourceAdmission
from model_gateway.runtime import ConfiguredChatModelGateway, build_model_gateway_runtime
from tests.settings_test_support import build_test_settings


def _binding(settings: Settings) -> TaskModelBinding:
    """受理快照独立于安装制品，执行时不再读取当前策略。"""
    (plan,) = model_registration.compile_model_bindings(model_registration.registered_model_bindings(settings))
    assert plan.compiled_profile is not None
    return RuntimeModelCompiler(plan.compiled_profile).compile(None, None)


def test_evaluation_selects_only_the_credential_of_the_admitted_model(monkeypatch: pytest.MonkeyPatch) -> None:
    """两项登记即使共享物理资源，也按快照还原各自的提供方参数和凭据。"""
    from agent_contracts.runtime.credentials import SensitiveCredential
    from app.schemas.model_configuration import initial_model_configuration

    options = {"endpoint_url": "http://127.0.0.1:18134/v1/chat/completions", "allowed_hosts": "127.0.0.1:18134",
               "allowed_ip_cidrs": "127.0.0.1/32", "context_length": "65536", "template_profile": "qwen",
               "tools": "true", "structured_output": "true"}
    names = ("model_b", "qwen")
    files = {name: str(Path.cwd() / (name + ".secret")) for name in names}
    values = {path: SensitiveCredential("test-" + name) for name, path in files.items()}
    monkeypatch.setattr(model_registration, "read_upstream_credential", lambda path, **_: values[path])
    settings = build_test_settings(model_gateway_provider_ref="vllm_chat_http_v1",
        model_resource_lock_directory=str(MODEL_RESOURCE_LOCK_DIRECTORY_PATH),
        model_gateway_credential_file=files[names[0]], model_gateway_provider_options=";".join(
            f"{key}={value}" for key, value in {**options, "model_id": names[0]}.items()),
        model_gateway_additional_models=json.dumps([{"provider_ref": "vllm_chat_http_v1",
            "provider_options": {**options, "model_id": names[1]}, "credential_file": files[names[1]]}]))
    public, private = task_model_configuration(settings)
    assert all(secret.reveal().encode() not in public for secret in values.values())
    monkeypatch.setattr(evaluation_model, "read_backend_binding_file_v1", lambda *_, **kwargs: (public, None))
    monkeypatch.setattr(evaluation_model, "read_private_text", lambda *_, **kwargs: private.decode())
    plans = model_registration.compile_model_bindings(model_registration.registered_model_bindings(settings))
    resources = set()
    for name, plan in zip(names, plans, strict=True):
        assert plan.compiled_profile is not None
        binding = RuntimeModelCompiler(plan.compiled_profile).compile(
            initial_model_configuration().profiles[2].generation, 1
        )
        installed = evaluation_model.load_evaluation_task_runtime_plan_v1(binding)
        assert installed.model.settings.credential == values[files[name]]
        assert installed.model.settings.provider_options["model_id"] == name
        resources.add(binding.resource_ref)
    assert len(resources) == 1


@pytest.mark.parametrize("identity_changed", [False, True])
@pytest.mark.parametrize("timeout_seconds", [30.0, 180.0, 600.0])
def test_evaluation_uses_current_task_provider_and_closes_gateway_on_identity_change(
    monkeypatch: pytest.MonkeyPatch, identity_changed: bool, timeout_seconds: float,
) -> None:
    """真实 provider 计划与客户端沿应用装配；候选身份变化在启动前拒绝并关闭资源。"""
    settings = build_test_settings(model_gateway_provider_ref="ollama_native_http_v2",
        model_gateway_timeout_seconds=timeout_seconds,
        model_resource_lock_directory=str(MODEL_RESOURCE_LOCK_DIRECTORY_PATH),
        model_gateway_provider_options=("endpoint_url=http://172.28.245.1:18002/api/chat;"
            "model_id=qwen3.8:27b;allowed_hosts=172.28.245.1:18002"))
    configuration, credential = task_model_configuration(settings)
    assert credential == b""
    loader = Mock(return_value=(configuration, None))
    monkeypatch.setattr(evaluation_model, "read_backend_binding_file_v1", loader)
    monkeypatch.setattr(evaluation_model, "read_private_text", lambda *args, **kwargs: "")
    admission_bindings: list[tuple[str | None, str]] = []

    def build_test_admission(
        resource_ref: str | None, lock_directory: str, *, max_concurrency: int = 1,
    ) -> ModelResourceAdmission:
        """记录组合根传入的容量绑定；本用例只测试评测网关生命周期。"""
        admission_bindings.append((resource_ref, lock_directory))
        return ModelResourceAdmission(max_concurrency=max_concurrency)

    monkeypatch.setattr(evaluation_model, "build_model_resource_admission", build_test_admission)
    created: list[ConfiguredChatModelGateway] = []
    closed: list[AsyncMock] = []

    def build(*args: object, **kwargs: object) -> ConfiguredChatModelGateway:
        """不替代 builder，仅观察本节点所建网关的清理行为。"""
        # 故障注入替身：mock透传真实builder参数，仅截获aclose以核身份漂移时的资源释放。
        gateway = build_model_gateway_runtime(*args, **kwargs)  # type: ignore[arg-type]
        assert isinstance(gateway, ConfiguredChatModelGateway)
        close = AsyncMock(wraps=gateway.aclose)
        monkeypatch.setattr(gateway, "aclose", close)
        created.append(gateway)
        closed.append(close)
        return gateway

    monkeypatch.setattr(evaluation_model, "build_model_gateway_runtime", build)
    identity = Mock()
    identity.require_current_manifest_digest = AsyncMock(side_effect=[
        "sha256:" + "a" * 64,
        ValueError("original execution changed") if identity_changed else "sha256:" + "a" * 64,
    ])

    async def scenario() -> None:
        """只启动无请求客户端，不访问实际模型。"""
        async with evaluation_model.production_evaluation_model_gateway_v1(identity, _binding(settings)) as runtime:
            assert runtime.model_binding == _binding(settings)
            assert runtime.identity.provider_ref == settings.model_gateway_provider_ref
            assert runtime.identity.model_config_ref and runtime.identity.resource_ref
            assert runtime.identity.execution_manifest_digest == "sha256:" + "a" * 64

    if identity_changed:
        with pytest.raises(ValueError, match="original execution changed"):
            asyncio.run(scenario())
    else:
        asyncio.run(scenario())
    assert len(created) == 1 and closed[0].await_count == 1
    assert identity.require_current_manifest_digest.await_count == 2
    assert loader.call_count == 1
    assert created[0]._task_gateway is not None
    projected_resource_ref = json.loads(configuration)["models"][_binding(settings).model_ref]["resource_ref"]
    assert admission_bindings == [(projected_resource_ref, str(MODEL_RESOURCE_LOCK_DIRECTORY_PATH))]


@pytest.mark.parametrize("lock_directory", ("", "/tmp/alternate-model-resource-locks"))
def test_evaluation_rejects_missing_or_noncanonical_model_resource_lock_directory(
    monkeypatch: pytest.MonkeyPatch, lock_directory: str,
) -> None:
    """离线评测只能使用共享资源锁目录，缺省或另一路径不能退化为本进程许可。"""
    settings = build_test_settings(
        model_gateway_provider_ref="ollama_native_http_v2",
        model_resource_lock_directory=lock_directory,
        model_gateway_provider_options=("endpoint_url=http://172.28.245.1:18002/api/chat;"
            "model_id=qwen3.8:27b;allowed_hosts=172.28.245.1:18002"),
    )
    configuration, _ = task_model_configuration(settings)
    monkeypatch.setattr(evaluation_model, "read_backend_binding_file_v1", lambda *args, **kwargs: (configuration, None))
    monkeypatch.setattr(evaluation_model, "read_private_text", lambda *args, **kwargs: "")

    with pytest.raises(ValueError, match="evaluation_task_model_capacity_binding_invalid"):
        evaluation_model.load_evaluation_task_runtime_plan_v1(_binding(settings))


def test_evaluation_rejects_unconfigured_task_model() -> None:
    """未配置任务模型时拒绝生成评测配置。"""
    with pytest.raises(ValueError, match="evaluation_task_model_unconfigured"):
        task_model_configuration(build_test_settings())


def test_only_registered_task_model_secret_can_be_empty_or_utf8() -> None:
    """无认证 provider 的空值可交付；其他凭据仍非空，模型凭据仍拒绝控制字符。"""
    profile = task_profiles.ResolvedSecretFileV1(
        TASK_MODEL_CREDENTIAL_ID, "host_static", "/unused", "/unused",
        "upstream_provider_credential_utf8", None)
    for value in (b"", "模型凭据".encode()):
        linux_task_engine._require_registered_secret_bytes_v1(bytearray(value), profile=profile, sftp_binding=None)
    for value in (b" padded", b"line\nbreak", b"\xff", b"x" * 8193):
        with pytest.raises((ValueError, UnicodeDecodeError)):
            linux_task_engine._require_registered_secret_bytes_v1(
                bytearray(value), profile=profile, sftp_binding=None)
    with pytest.raises(OSError):
        linux_task_engine._require_registered_secret_bytes_v1(bytearray(),
            profile=replace(profile, secret_id="postgres_query_reader_credentials"), sftp_binding=None)


@pytest.mark.usefixtures("prevalidated_windows_private_acl")
def test_evaluation_freezes_timezone_without_host_calendar_dependency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """评测快照保留时区和独占容量绑定，不允许注入已移除的部署字段。"""
    settings = build_test_settings(environment="test", model_gateway_provider_ref="ollama_native_http_v2",
        model_resource_lock_directory=str(MODEL_RESOURCE_LOCK_DIRECTORY_PATH),
        model_gateway_provider_options=("endpoint_url=http://172.28.245.1:18002/api/chat;"
            "model_id=qwen3.8:27b;allowed_hosts=172.28.245.1:18002"))
    configuration, _ = task_model_configuration(settings)
    encoded = json.dumps({"configuration": base64.b64encode(configuration).decode(), "credential": ""}).encode()

    def project(*_args: object, maximum_stdout_bytes: int, **_kwargs: object) -> BoundedProcessResult:
        """只替代进程传输，保留实际捕获上限和截断标志。"""
        return BoundedProcessResult(0, encoded[:maximum_stdout_bytes], b"",
                                    len(encoded) > maximum_stdout_bytes, False, False, True)

    monkeypatch.setattr(install_query, "run_bounded_process", project)
    received, credential = install_query._query_model_projection(
        {}, application_root=tmp_path, application_account=None)
    assert received == configuration and credential == b""
    assert str(tmp_path).encode() not in configuration

    def read_configuration(*_args: object, maximum: int, **_kwargs: object) -> tuple[bytes, None]:
        assert len(configuration) <= maximum
        return configuration, None

    monkeypatch.setattr(evaluation_model, "read_backend_binding_file_v1", read_configuration)
    monkeypatch.setattr(evaluation_model, "read_private_text", lambda *args, **kwargs: "")
    plan = evaluation_model.load_evaluation_task_runtime_plan_v1(_binding(settings))
    assert plan.display_timezone == PROJECT_DISPLAY_TIMEZONE
    value = decode_canonical_json_object_v1(configuration, field_name="test")
    application = value["application"]
    assert isinstance(application, dict)
    assert "development_calendar" not in application
    assert application["model_resource_lock_directory"] == str(MODEL_RESOURCE_LOCK_DIRECTORY_PATH)
    application["development_calendar_digest"] = "sha256:" + "f" * 64
    configuration = canonical_json_bytes_v1(value)
    with pytest.raises(ValueError, match="evaluation_task_application_configuration_invalid"):
        evaluation_model.load_evaluation_task_runtime_plan_v1(_binding(settings))
