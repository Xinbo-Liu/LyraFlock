"""日常模型 Settings 投影闭包、DTO 漂移拒绝和 readiness 身份测试。"""

from __future__ import annotations

from dataclasses import fields
from types import SimpleNamespace

import pytest

from agent_contracts.runtime.credentials import SensitiveCredential
from app.composition import upstream as composition_upstream_module
from app.composition.upstream import build_optional_upstream_readiness
from app.infrastructure import model_registration
from app.infrastructure.model_registration import (
    model_gateway_provider_settings_from_runtime,
    model_provider_setting_bindings,
)
from app.settings.config import ConfigProjectionNamespace, ConfigProjectionSourceKind
from model_gateway.settings import ModelProviderRuntimeSettings
from safe_upstream import SafeNetworkReachabilityTarget
from tests.unit.composition.composition_upstream_test_support import (
    _enabled_settings,
    _load_test_runtime_upstream_profiles,
    _registry,
    _runtime_upstream_settings,
)


def test_daily_model_provider_settings_projection_is_closed() -> None:
    """日常模型投影必须由字段元数据精确覆盖中立 DTO。"""

    daily_bindings = model_provider_setting_bindings(ConfigProjectionNamespace.MODEL_DAILY)
    dto_fields = {field.name for field in fields(ModelProviderRuntimeSettings)}
    assert {binding.provider_field for binding in daily_bindings} == dto_fields
    assert tuple(
        binding.provider_field
        for binding in daily_bindings
        if binding.source_kind is ConfigProjectionSourceKind.CREDENTIAL_FILE
    ) == ("credential",)

    base_settings = _enabled_settings()
    settings = base_settings.model_copy(
        update={
            "model_gateway_provider_options": base_settings.model_gateway_provider_options + ";region=daily",
            "model_gateway_temperature": 0.7,
        }
    )
    credential = SensitiveCredential("daily-projection-secret")
    daily = model_gateway_provider_settings_from_runtime(settings, credential=credential)

    assert daily.provider_ref == settings.model_gateway_provider_ref
    assert daily.timeout_seconds == settings.model_gateway_timeout_seconds
    assert daily.temperature == 0.7
    assert dict(daily.provider_options) == {
        "allowed_ip_cidrs": ".".join(("10", "20", "0", "0")) + "/16",
        "endpoint_url": "https://model.invalid/invoke",
        "region": "daily",
    }
    assert daily.credential is credential


def test_model_provider_projection_fails_when_dto_gains_unbound_field(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """中立 DTO 新增字段却没有 Settings 投影时必须失败。"""

    real_fields = fields(ModelProviderRuntimeSettings)
    monkeypatch.setattr(
        model_registration,
        "dataclass_fields",
        lambda _model: (*real_fields, SimpleNamespace(name="future_provider_field")),
    )

    with pytest.raises(RuntimeError, match="未精确覆盖"):
        model_provider_setting_bindings(ConfigProjectionNamespace.MODEL_DAILY)


@pytest.mark.anyio
async def test_daily_model_readiness_uses_stable_public_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    """日常问答模型 readiness 暴露稳定身份并保留受控目标。"""

    class _ReadyProbe:
        """不访问网络且记录组合根传入目标的就绪探针。"""

        def __init__(self) -> None:
            self.targets: list[SafeNetworkReachabilityTarget] = []

        async def probe(
            self,
            target: SafeNetworkReachabilityTarget,
            *,
            deadline_seconds: float = 3.0,
        ) -> None:
            """记录一个已添加用例命名空间的模型目标。"""

            assert deadline_seconds == 3.0
            self.targets.append(target)

        async def aclose(self) -> None:
            """关闭无资源测试探针。"""

    probe = _ReadyProbe()
    monkeypatch.setattr(composition_upstream_module, "SafeNetworkReachabilityProbe", lambda: probe)
    profiles = _load_test_runtime_upstream_profiles(_runtime_upstream_settings(_enabled_settings()))
    material_registry = _registry(allowed=True)
    component = build_optional_upstream_readiness(
        material_registry,
        provider_profiles=profiles,
    )
    assert component is not None

    readiness = await component.check_readiness()
    await component.aclose()

    assert [item.check_ref for item in readiness.checks] == ["model_upstream"]
    assert [target.host for target in probe.targets] == ["model.invalid"]
