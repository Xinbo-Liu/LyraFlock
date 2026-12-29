"""验证宿主输入、持久策略和模型可调用声明，不依赖 OCR 名称过滤。"""

import asyncio
import json
from dataclasses import replace
from typing import Any, cast

import pytest

from agent_contracts.plugins.models import (
    PluginBinaryResource,
    PluginCallContext,
    PluginConfiguration,
    parse_plugin_contribution,
)
from app.application.plugins.configuration_policy import PluginConfigurationUnavailable
from app.application.plugins.manager import PluginManager
from app.application.plugins.snapshots import RoundPluginCatalog, decode_round_catalog
from app.application.tasks.tools import TaskToolBindings
from app.infrastructure.plugins.policies import _revision
from app.schemas.plugin_configuration import PluginConfigurationUpdate
from app.schemas.time_calibration import TimeCalibrationConfiguration
from internal_plugins.ocr.models import NativeOcrParameters, OcrModelPolicy, OcrPluginConfiguration, VisionOcrParameters
from tests.plugin_test_support import Provider, Runtime, authorized, call_context, configuration


@pytest.mark.parametrize("missing", ["time_enabled", "ocr_model_enabled", "ocr_output"])
def test_persisted_policy_rejects_missing_defaults_but_editor_inputs_remain_valid(missing: str) -> None:
    """原修订拒绝补造顶层或嵌套值；编辑默认经完整序列化后仍可保存和读取。"""
    policy = (
        TimeCalibrationConfiguration(enabled=False, timezone="UTC", template="fixture {timestamp}")
        if missing == "time_enabled" else OcrPluginConfiguration(
            default_model="native",
            models=(
                OcrModelPolicy(model_ref="native", parameters=NativeOcrParameters(max_new_tokens=1024)),
                OcrModelPolicy(model_ref="vision", enabled=False, parameters=VisionOcrParameters(temperature=0.2)),
            ),
        )
    )
    row = {
        "plugin_id": "time_calibration" if missing == "time_enabled" else "ocr", "revision": 3,
        "configuration_json": policy.model_dump_json(), "created_at": 1794412800000000, "modified_by": "fixture",
    }
    original = _revision(row)
    assert original.revision == 3 and original.configuration == policy
    document = policy.model_dump(mode="json")
    if missing == "time_enabled":
        document.pop("enabled")
    elif missing == "ocr_model_enabled":
        document["models"][1].pop("enabled")
    else:
        document["models"][0]["parameters"].pop("max_new_tokens")
    candidate = dict(document)
    if isinstance(policy, OcrPluginConfiguration):
        candidate.pop("enabled")
        candidate["kind"] = "ocr_models"
    edited = PluginConfigurationUpdate.model_validate({"expected_revision": 3, "configuration": candidate})
    complete = OcrPluginConfiguration.model_validate({
        **policy.model_dump(mode="json"), **edited.configuration.model_dump(mode="json", exclude={"kind"}),
    }) if isinstance(policy, OcrPluginConfiguration) else edited.configuration
    assert _revision({**row, "configuration_json": complete.model_dump_json()}).configuration == complete
    with pytest.raises(PluginConfigurationUnavailable, match="插件配置无法读取"):
        _revision({**row, "configuration_json": json.dumps(document)})


def test_persisted_policy_rejects_duplicate_keys_without_exposing_configuration() -> None:
    """重复启用字段不能覆盖原停用值，失败只返回固定的配置不可用说明。"""
    policy = TimeCalibrationConfiguration(enabled=False, template="fixture private template")
    raw = policy.model_dump_json().replace('"enabled":false', '"enabled":false,"enabled":true')
    with pytest.raises(PluginConfigurationUnavailable, match="插件配置无法读取") as failure:
        _revision({
            "plugin_id": "time_calibration", "revision": 3, "configuration_json": raw,
            "created_at": 1794412800000000, "modified_by": "fixture",
        })
    assert "fixture private template" not in str(failure.value)


def test_binary_inputs_are_bounded_immutable_and_omitted_from_repr() -> None:
    """资源总量及引用唯一性在上下文创建时落实，字节不会被常规对象日志输出。"""
    resource = PluginBinaryResource("image_1", "image/png", b"private-image-bytes")
    context = replace(call_context(), resources=(resource,))
    assert context.resources[0].content == resource.content
    assert "private-image" not in repr(resource) + repr(context)
    with pytest.raises(ValueError, match="plugin_call_resources_invalid"):
        replace(context, resources=(resource, resource))
    with pytest.raises(ValueError, match="plugin_call_resources_invalid"):
        replace(context, resources=(PluginBinaryResource("a", "image/png", b"a" * (6 * 1024 * 1024)),
                                    PluginBinaryResource("b", "image/png", b"b" * (6 * 1024 * 1024))))
    for invalid in (b"", bytearray(b"mutable"), b"a" * (10 * 1024 * 1024 + 1)):
        with pytest.raises(ValueError, match="plugin_binary_size_invalid"):
            PluginBinaryResource("image_1", "image/png", cast("Any", invalid))
    assert PluginCallContext("call", "trace", 10).resources == ()


def test_host_only_contribution_invokes_through_manager_but_never_binds_to_model() -> None:
    """同一管理器供宿主调用；可见性声明在模型目录和轮次快照前生效。"""
    class HostProvider(Provider):
        async def open(self, config: PluginConfiguration) -> Runtime:
            runtime = await super().open(config)
            runtime.contributions = tuple(replace(item, model_callable=False) for item in runtime.contributions)
            return runtime

    async def scenario() -> None:
        provider = HostProvider()
        manager = PluginManager((provider,))
        await manager.start((configuration(),))
        try:
            def forbidden_factory(_item: object) -> Any:
                pytest.fail("宿主专用贡献不能创建模型任务工具")
            bindings = TaskToolBindings((), plugins=manager, plugin_tool_factory=forbidden_factory)
            assert "sample.query" not in {spec.tool_ref for spec in bindings.catalog.specs}
            frozen = bindings.capture({})
            assert not decode_round_catalog(frozen).plugins
            result = await manager.invoke(manager.snapshot()[0], "{}", call_context(), authorize=authorized)
            assert result.status == "success" and provider.resources[0].called.is_set()
            forged = RoundPluginCatalog(
                (*bindings.catalog.specs, manager.snapshot()[0].spec), manager.snapshot()).encode()
            with pytest.raises(ValueError, match="round_plugin_not_model_callable"):
                bindings.for_round(forged)
        finally:
            await manager.aclose()
    asyncio.run(scenario())


def test_round_catalog_requires_explicit_model_visibility() -> None:
    """代码声明可省略默认值，持久合同缺失声明不能把宿主能力恢复为模型可调用。"""
    contribution = Runtime(configuration()).contributions[0]
    current = RoundPluginCatalog((contribution.spec,), (contribution,)).encode()
    recovered = decode_round_catalog(current)
    assert recovered.plugins == (contribution,) and recovered.plugins[0].model_callable
    hidden = replace(contribution, model_callable=False)
    incomplete = json.loads(RoundPluginCatalog((hidden.spec,), (hidden,)).encode())
    incomplete["plugins"][0].pop("model_callable")
    with pytest.raises(RuntimeError, match="round_tool_catalog_invalid"):
        decode_round_catalog(json.dumps(incomplete))
    full = hidden.document(include_presentations=True)
    assert parse_plugin_contribution(full, include_presentations=True) == hidden
    full.pop("model_callable")
    with pytest.raises(ValueError):
        parse_plugin_contribution(full, include_presentations=True)
