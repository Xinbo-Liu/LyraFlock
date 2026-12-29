"""可选上游按运行开关和材料准入编译唯一实现计划、延迟创建资源的测试。"""

from __future__ import annotations

import pytest

from app.composition.upstream import build_optional_upstream_readiness
from tests.settings_test_support import build_test_settings
from tests.unit.composition.composition_upstream_test_support import (
    _enabled_settings,
    _load_test_runtime_upstream_profiles,
    _registry,
    _runtime_upstream_settings,
)


@pytest.mark.anyio
async def test_optional_upstream_composition_creates_component_only_after_material_admission() -> None:
    """相同真实开关下，材料 false 不得创建网络探针，材料 ready 才装配并可关闭组件。"""

    settings = _enabled_settings()
    profiles = _load_test_runtime_upstream_profiles(_runtime_upstream_settings(settings))
    blocked_registry = _registry(allowed=False)
    ready_registry = _registry(allowed=True)
    assert build_optional_upstream_readiness(blocked_registry, provider_profiles=profiles) is None
    component = build_optional_upstream_readiness(ready_registry, provider_profiles=profiles)

    assert component is not None
    await component.aclose()


def test_optional_upstream_composition_returns_none_when_all_real_switches_are_off() -> None:
    """默认关闭真实集成时，即使材料 ready 也不得创建网络探测资源。"""

    settings = build_test_settings()

    assert (
        build_optional_upstream_readiness(
            _registry(allowed=True),
            provider_profiles=_load_test_runtime_upstream_profiles(_runtime_upstream_settings(settings)),
        )
        is None
    )
