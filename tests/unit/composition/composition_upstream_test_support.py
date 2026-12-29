"""可选模型组合根测试共享的注册表、配置、材料快照和实现替身。"""

from __future__ import annotations

from dataclasses import dataclass
from ipaddress import ip_network
from urllib.parse import urlsplit

from agent_contracts.runtime.model import (
    ModelProviderFailure,
    ModelProviderPort,
    ModelProviderRequest,
    ModelProviderResponse,
)
from agent_contracts.runtime.readiness import ExternalDependencyReadinessObligation, NetworkReachabilitySpec
from app.composition.plan import RuntimeUpstreamSettings
from app.composition.upstream import RuntimeUpstreamProfiles, load_runtime_upstream_profiles
from app.infrastructure.model_deployment import ModelDeploymentBinding
from app.infrastructure.model_registration import model_gateway_provider_settings_from_runtime
from app.schemas.material_readiness import (
    MaterialDomain,
    MaterialReadinessItem,
    MaterialReadinessRegistry,
)
from app.settings.config import Settings
from model_gateway.providers.registry import (
    CompiledModelProviderProfile,
    ModelProviderReadinessContribution,
    ModelProviderRegistration,
    ModelProviderRegistry,
)
from model_gateway.settings import ModelProviderRuntimeSettings
from tests.settings_test_support import build_test_settings

_MODEL_GATEWAY_ENDPOINT_URL = "https://model.invalid/invoke"
_TEST_MODEL_PROVIDER_REF = "test_model_provider_v1"


@dataclass(frozen=True, slots=True)
class _TestModelProfile:
    """组合测试本地模型 provider 使用的最小 compiled profile。"""

    provider_ref: str
    model_config_ref: str
    timeout_seconds: float
    temperature: float
    region: str
    resource_ref: str = "model_resource_composition"
    readiness_target: NetworkReachabilitySpec | None = None


class _UnusedTestModelProvider:
    """只承担组合 lifespan 的本地模型端口，任何生成调用都视为测试越界。"""

    async def astart(self) -> None:
        """启动无资源测试端口。"""

    async def generate(
        self,
        request: ModelProviderRequest,
    ) -> ModelProviderResponse | ModelProviderFailure:
        """拒绝组合测试意外执行模型生成。

        参数:
            request（ModelProviderRequest）表示不应到达本地 lifespan 替身的中立请求。

        返回:
            ModelProviderResponse | ModelProviderFailure: 本替身固定在返回前抛出断言。
        """

        del request
        raise AssertionError("组合 fixture 不得执行模型生成")

    async def aclose(self) -> None:
        """关闭无资源测试端口。"""


def _compile_test_model_provider_profile(settings: ModelProviderRuntimeSettings) -> _TestModelProfile:
    """把本地测试设置编译为不含具体模型协议的网络 profile。"""

    endpoint_url = settings.provider_options["endpoint_url"]
    parsed = urlsplit(endpoint_url)
    if parsed.scheme not in {"http", "https"} or parsed.hostname is None:
        raise ValueError("测试模型 endpoint 非法")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    target = NetworkReachabilitySpec(
        host=parsed.hostname,
        port=port,
        allowed_ip_networks=tuple(
            ip_network(item, strict=True) for item in settings.provider_options["allowed_ip_cidrs"].split(",")
        ),
        use_tls=parsed.scheme == "https",
    )
    return _TestModelProfile(
        provider_ref=settings.provider_ref,
        model_config_ref="model_config_test_provider",
        timeout_seconds=float(settings.timeout_seconds),
        temperature=float(settings.temperature),
        region=settings.provider_options.get("region", "test"),
        readiness_target=target,
    )


def _build_test_model_provider(profile: CompiledModelProviderProfile) -> ModelProviderPort:
    """只接受本 fixture 编译的 profile，并返回无外部资源端口。"""

    if not isinstance(profile, _TestModelProfile):
        raise ValueError("组合 fixture 收到未知模型 profile")
    return _UnusedTestModelProvider()


def _test_model_readiness(
    profile: CompiledModelProviderProfile,
) -> tuple[ModelProviderReadinessContribution, ...]:
    """从本地测试 profile 贡献一个中立 TCP/TLS readiness 目标。"""

    if not isinstance(profile, _TestModelProfile) or profile.readiness_target is None:
        raise ValueError("组合 fixture 模型 profile 缺少 readiness 目标")
    return (ModelProviderReadinessContribution("upstream", profile.readiness_target),)


_TEST_MODEL_PROVIDER_REGISTRY = ModelProviderRegistry(
    (
        ModelProviderRegistration(
            provider_ref=_TEST_MODEL_PROVIDER_REF,
            factory=_build_test_model_provider,
            profile_compiler=_compile_test_model_provider_profile,
            readiness_probe_factory=_test_model_readiness,
            readiness_obligation=ExternalDependencyReadinessObligation.NETWORK,
            option_keys=frozenset({"endpoint_url", "allowed_ip_cidrs", "region"}),
            required_option_keys=frozenset({"endpoint_url", "allowed_ip_cidrs"}),
        ),
    )
)


def _registry(*, allowed: bool) -> MaterialReadinessRegistry:
    """构造模型与识别域同时准入或同时阻断的材料登记。

    参数:
        allowed（bool）表示模型与识别两个材料域是否同时通过准入。

    返回:
        MaterialReadinessRegistry: 构造模型与识别域同时准入或同时阻断的材料登记。
    """

    return _registry_by_domain(model_allowed=allowed)


def _registry_by_domain(
    *,
    model_allowed: bool,
) -> MaterialReadinessRegistry:
    """按域分别构造材料登记，验证扩展 adapter 的 all-of 语义。

    参数:
        model_allowed（bool）表示模型服务材料是否准入。

    返回:
        MaterialReadinessRegistry: 同时登记两个域且各自状态独立的不可变测试快照。
    """

    allowance_by_domain = {
        MaterialDomain.MODEL_SERVICE: model_allowed,
    }
    return MaterialReadinessRegistry(
        items=tuple(
            MaterialReadinessItem(
                domain=domain,
                real_integration_allowed=allowance_by_domain[domain],
                block_reason_code=None
                if allowance_by_domain[domain]
                else f"{domain.value.upper()}_AUTHORITATIVE_EVIDENCE_MISSING",
            )
            for domain in (MaterialDomain.MODEL_SERVICE,)
        ),
    )


def _enabled_settings() -> Settings:
    """构造仅启用日常模型的统一配置；业务插件使用独立受控文件。

    返回:
        Settings: 日常模型启用且地址策略合法的统一配置。
    """

    return build_test_settings(
        model_gateway_provider_ref=_TEST_MODEL_PROVIDER_REF,
        model_gateway_provider_options=(
            f"endpoint_url={_MODEL_GATEWAY_ENDPOINT_URL};" f"allowed_ip_cidrs={'.'.join(('10', '20', '0', '0'))}/16"
        ),
    )


def _runtime_upstream_settings(settings: Settings) -> RuntimeUpstreamSettings:
    """把测试 Settings 显式收窄为真实 lifespan 消费的中立上游 DTO。

    参数:
        settings（Settings）表示组合测试构造的完整设置。

    返回:
        RuntimeUpstreamSettings: 仅含上游设置的运行配置。
    """

    return RuntimeUpstreamSettings(
        models=(
            ModelDeploymentBinding(
                model_gateway_provider_settings_from_runtime(settings), settings.model_gateway_credential_file
            ),
        ),
    )


def _load_test_runtime_upstream_profiles(
    upstreams: RuntimeUpstreamSettings,
) -> RuntimeUpstreamProfiles:
    """用显式本地 provider 注册表加载组合测试上游计划。"""

    return load_runtime_upstream_profiles(
        upstreams,
        registry=_TEST_MODEL_PROVIDER_REGISTRY,
    )
