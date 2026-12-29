"""可选上游 readiness 命名闭集、非 HTTP 探测规格和失败后完整关闭测试。"""

from __future__ import annotations

from ipaddress import ip_network

import pytest

from agent_contracts.runtime.model import ModelProviderFailure, ModelProviderRequest, ModelProviderResponse
from agent_contracts.runtime.readiness import ExternalDependencyReadinessObligation, NetworkReachabilitySpec
from app.composition import upstream as composition_upstream_module
from app.composition.upstream import (
    RuntimeUpstreamProfiles,
    build_optional_upstream_readiness,
)
from app.infrastructure.upstream_readiness import (
    OptionalUpstreamProbeTarget,
    OptionalUpstreamReadinessService,
)
from model_gateway.providers.registry import (
    ModelProviderReadinessContribution,
    ModelProviderRegistration,
    ModelProviderRegistry,
    prepare_model_provider_plan,
)
from model_gateway.settings import ModelProviderRuntimeSettings, build_model_provider_settings
from safe_upstream import SafeNetworkReachabilityTarget
from tests.unit.composition.composition_upstream_test_support import (
    _registry,
    _TestModelProfile,
)


class _UnusedModelProvider:
    """为只读取注册元数据的 readiness 测试提供不可执行的最小模型端口。"""

    async def astart(self) -> None:
        """阻止 readiness 元数据测试意外启动模型资源。"""

        raise AssertionError("readiness 元数据测试不得启动模型 provider")

    async def generate(
        self,
        request: ModelProviderRequest,
    ) -> ModelProviderResponse | ModelProviderFailure:
        """阻止 readiness 元数据测试意外发起模型调用。

        参数:
            request（ModelProviderRequest）表示调用方交给测试替身记录或校验的中立请求对象。

        返回:
            ModelProviderResponse | ModelProviderFailure: 本替身在返回前固定抛出断言。
        """

        del request
        raise AssertionError("readiness 元数据测试不得调用模型 provider")

    async def aclose(self) -> None:
        """阻止 readiness 元数据测试意外关闭未创建的模型资源。"""

        raise AssertionError("readiness 元数据测试不得关闭模型 provider")


@pytest.mark.anyio
async def test_optional_upstream_composition_probes_custom_tcp_spec_without_http_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """自定义 provider 可只贡献 4317/TCP 端点，组合根不得要求 URL、path 或字符串 CIDR。"""

    class _RecordingProbe:
        """记录组合根传入的强类型 TCP/TLS 目标。"""

        def __init__(self) -> None:
            self.calls: list[tuple[SafeNetworkReachabilityTarget, float]] = []

        async def probe(
            self,
            target: SafeNetworkReachabilityTarget,
            *,
            deadline_seconds: float = 3.0,
        ) -> None:
            """记录探测目标，不访问真实网络。"""

            self.calls.append((target, deadline_seconds))

        async def aclose(self) -> None:
            """关闭无资源测试探针。"""

    probe = _RecordingProbe()
    monkeypatch.setattr(
        composition_upstream_module,
        "SafeNetworkReachabilityProbe",
        lambda: probe,
    )
    network = ip_network("192.0.2.0/24")
    custom_spec = NetworkReachabilitySpec(
        host="grpc-upstream.invalid",
        port=4317,
        allowed_ip_networks=(network,),
        use_tls=False,
    )
    provider_ref = "custom_grpc_model_v1"

    def compile_profile(profile_settings: ModelProviderRuntimeSettings) -> _TestModelProfile:
        """生成不含 HTTP 字段、只用于多目标 readiness 的测试 profile。"""

        return _TestModelProfile(
            provider_ref=profile_settings.provider_ref,
            model_config_ref="model_config_custom_grpc",
            timeout_seconds=float(profile_settings.timeout_seconds),
            temperature=float(profile_settings.temperature),
            region="test",
        )

    registry = ModelProviderRegistry(
        (
            ModelProviderRegistration(
                provider_ref=provider_ref,
                factory=lambda _profile: _UnusedModelProvider(),
                profile_compiler=compile_profile,
                readiness_probe_factory=lambda _profile: (
                    ModelProviderReadinessContribution("grpc_primary", custom_spec),
                ),
                readiness_obligation=ExternalDependencyReadinessObligation.NETWORK,
            ),
        )
    )
    plan = prepare_model_provider_plan(
        build_model_provider_settings(
            provider_ref=provider_ref,
            timeout_seconds=2,
            temperature=0,
        ),
        registry=registry,
    )
    custom_profiles = RuntimeUpstreamProfiles(
        models=(plan,),
    )

    component = build_optional_upstream_readiness(
        _registry(allowed=True),
        provider_profiles=custom_profiles,
    )

    assert component is not None
    readiness = await component.check_readiness()
    await component.aclose()
    assert [item.check_ref for item in readiness.checks] == ["model_grpc_primary"]
    assert probe.calls == [
        (
            SafeNetworkReachabilityTarget(
                host="grpc-upstream.invalid",
                port=4317,
                allowed_ip_networks=(network,),
                use_tls=False,
            ),
            3.0,
        )
    ]


@pytest.mark.anyio
async def test_optional_upstream_readiness_attempts_every_close_after_failure() -> None:
    """一个探针关闭失败时，其余唯一探针仍必须全部释放。"""

    class _ClosingProbe:
        """记录关闭次数并可选择抛出异常的探测端口。"""

        def __init__(self, *, fail: bool) -> None:
            self.fail = fail
            self.close_count = 0

        @staticmethod
        async def probe(
            target: SafeNetworkReachabilityTarget,
            *,
            deadline_seconds: float = 3.0,
        ) -> None:
            """本测试不执行实际探测。"""

            _ = (target, deadline_seconds)

        async def aclose(self) -> None:
            """记录释放并按配置模拟失败。"""

            self.close_count += 1
            if self.fail:
                raise RuntimeError("probe close failed")

    reachability_target = SafeNetworkReachabilityTarget(
        host="probe.invalid",
        port=4317,
        allowed_ip_networks=(ip_network("192.0.2.0/24"),),
        use_tls=False,
    )
    good = _ClosingProbe(fail=False)
    failing = _ClosingProbe(fail=True)
    service = OptionalUpstreamReadinessService(
        (
            OptionalUpstreamProbeTarget("probe_good", reachability_target, good),
            OptionalUpstreamProbeTarget("probe_bad", reachability_target, failing),
        )
    )

    with pytest.raises(BaseExceptionGroup, match="readiness 资源关闭失败"):
        await service.aclose()
    await service.aclose()

    assert good.close_count == 1
    assert failing.close_count == 1
