"""验证相同服务的聊天和视觉不会各占一份容量。"""

import asyncio
from pathlib import Path

import pytest

from agent_contracts.runtime.model_configuration import model_resource_ref
from app.composition.model_admission import build_model_resource_admission
from model_gateway.admission import ModelAdmissionTimeout


@pytest.mark.anyio
async def test_single_model_capacity_is_shared_and_released() -> None:
    """两处独立装配使用同一物理身份，等待超时、取消和热更新不夺走在用槽位。"""
    ref = model_resource_ref("https://chat.invalid", "same-service")
    assert ref == model_resource_ref("https://ocr.invalid", "same-service")
    chat = build_model_resource_admission(ref, "")
    vision = build_model_resource_admission(ref, "")
    entered = asyncio.Event()

    async def wait() -> None:
        entered.set()
        async with vision.exclusive(resource_ref=ref, timeout_seconds=5):
            pytest.fail("等候中的视觉调用不应准入")

    try:
        async with chat.exclusive(resource_ref=ref, timeout_seconds=5):
            with pytest.raises(ModelAdmissionTimeout):
                async with vision.exclusive(resource_ref=ref, timeout_seconds=0.04):
                    pytest.fail("同一物理服务不能重入")
            task = asyncio.create_task(wait())
            await entered.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        await chat.aclose()
        async with vision.exclusive(resource_ref=ref, timeout_seconds=1):
            pass
    finally:
        await chat.aclose()
        await vision.aclose()


def test_vision_capacity_without_chat(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """独立视觉服务也必须申领共享槽位，同一服务的不同模型只占一个资源条目。"""
    from agent_contracts.deployment.configuration import runtime_config_environment_name as key
    from agent_contracts.plugins.models import PluginDeploymentBinding
    from agent_contracts.plugins.ocr_capabilities import RecognitionCapabilities
    from app.infrastructure.plugins.configuration import PluginDeploymentStore
    from deploy.workbench_host.runtime_settings import application_capacity, application_plugin_file
    from internal_plugins.ocr.configuration import (
        OCR_IMPLEMENTATION_REF,
        STANDARD_VISION_PREPROCESSING_REVISION,
        OcrDeploymentConfiguration,
        OcrModelDeployment,
    )

    endpoint = "https://vision.invalid/v1/chat/completions"
    config = OcrDeploymentConfiguration(models=tuple(
        OcrModelDeployment(
            model_ref=name, title=name, adapter="vision_chat", model_id=name,
            capabilities=RecognitionCapabilities(True, False, False),
            model_revision="v1", runtime_revision="a" * 64,
            preprocessing_revision=STANDARD_VISION_PREPROCESSING_REVISION,
            endpoint=endpoint, allowed_hosts=("vision.invalid",),
            allowed_ip_cidrs=("10.20.0.0/16",), resource_identity="physical-vision",
        ) for name in ("reader", "reader-alt")
    ))
    binding = PluginDeploymentBinding("ocr", OCR_IMPLEMENTATION_REF, config.model_dump_json())
    monkeypatch.setattr(PluginDeploymentStore, "load", lambda _: (binding,))
    env = {key("plugin_configuration_file"): "plugins.json", key("model_gateway_max_concurrency"): "2"}
    plugin = application_plugin_file(env, tmp_path)
    assert plugin == tmp_path / "plugins.json"
    assert application_capacity(env, None) == {}
    with pytest.raises(ValueError, match="capacity_directory_required"):
        application_capacity(env, plugin)
    env[key("model_resource_lock_directory")] = str(tmp_path)
    assert application_capacity(env, plugin) == {model_resource_ref(endpoint, "physical-vision"): (tmp_path, 2)}
