"""从运行计划加载上游凭据和提供方，并按材料状态组装独立 readiness 探针。

纯模型配置投影由 model_configuration 拥有；本模块在 lifespan 中读取运行计划授予的凭据，
编译模型计划。启用且准入的上游才建立 TCP/TLS 探针，不创建业务连接池。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from agent_contracts.runtime.readiness import NetworkReachabilitySpec, validate_readiness_check_ref
from app.application.material_integration import MaterialIntegrationGate
from app.infrastructure.model_registration import compile_model_bindings
from app.infrastructure.upstream_readiness import (
    OptionalUpstreamProbeTarget,
    OptionalUpstreamReadinessService,
)
from app.schemas.material_readiness import MaterialReadinessRegistry
from model_gateway.providers.catalog import DEFAULT_MODEL_PROVIDER_REGISTRY
from model_gateway.providers.registry import (
    ModelProviderReadinessContribution,
    ModelProviderRegistry,
    PreparedModelProviderPlan,
)
from model_gateway.runtime import MODEL_GATEWAY_REQUIRED_MATERIALS
from safe_upstream import SafeNetworkReachabilityProbe, SafeNetworkReachabilityTarget

__all__ = (
    "RuntimeUpstreamProfiles",
    "_ProbeSpec",
    "build_optional_upstream_readiness",
    "load_runtime_upstream_profiles",
)

if TYPE_CHECKING:
    from app.composition.plan import RuntimeUpstreamSettings

_DAILY_MODEL_READINESS_NAMESPACE: Final[str] = "model"


@dataclass(frozen=True, slots=True)
class _ProbeSpec:
    """创建独立网络探针前已经完成校验的内部目标规格。

    字段:
        check_ref（str）表示 readiness 对外公开的稳定检查引用，不包含上游地址或模型信息。
        spec（NetworkReachabilitySpec）表示具体注册项贡献的规范 host、明确端口、已解析网段和 TLS 要求。
    """

    check_ref: str
    spec: NetworkReachabilitySpec

    def __post_init__(self) -> None:
        """在创建探针资源前校验公开引用与中立网络目标。

        异常:
            ValueError: 公开检查引用不安全，或网络目标不是 ``NetworkReachabilitySpec`` 时抛出。
        """

        validate_readiness_check_ref(self.check_ref)
        if not isinstance(self.spec, NetworkReachabilitySpec):
            raise ValueError("可选上游 readiness 网络目标类型非法")


@dataclass(frozen=True, slots=True)
class RuntimeUpstreamProfiles:
    """lifespan 一次性编译的日常模型计划；业务插件拥有自己的配置生命周期。"""

    models: tuple[PreparedModelProviderPlan, ...]


def load_runtime_upstream_profiles(
    upstreams: RuntimeUpstreamSettings,
    *,
    registry: ModelProviderRegistry = DEFAULT_MODEL_PROVIDER_REGISTRY,
) -> RuntimeUpstreamProfiles:
    """在 lifespan 的阻塞 I/O 边界读取模型凭证，编译唯一模型计划。"""

    from app.composition.plan import RuntimeUpstreamSettings

    if not isinstance(upstreams, RuntimeUpstreamSettings):
        raise TypeError("上游 profile 加载必须接收 RuntimeUpstreamSettings")
    return RuntimeUpstreamProfiles(models=compile_model_bindings(upstreams.models, registry=registry))


def build_optional_upstream_readiness(
    material_registry: MaterialReadinessRegistry,
    *,
    provider_profiles: RuntimeUpstreamProfiles,
) -> OptionalUpstreamReadinessService | None:
    """为已准入模型生成独立网络探针；插件就绪由其生命周期资源上报。"""

    gate = MaterialIntegrationGate(material_registry)
    specs: list[_ProbeSpec] = []
    for index, model in enumerate(provider_profiles.models, start=1):
        if model.provider_enabled and gate.check(*MODEL_GATEWAY_REQUIRED_MATERIALS).allowed:
            namespace = _DAILY_MODEL_READINESS_NAMESPACE if index == 1 else f"model{index}"
            _extend_model_probe_contributions(specs, namespace, model.readiness_contributions)
    if not specs:
        return None
    _require_unique_probe_check_refs(specs)
    targets = tuple((spec.check_ref, _safe_probe_target(spec.spec)) for spec in specs)
    probe = SafeNetworkReachabilityProbe()
    return OptionalUpstreamReadinessService(
        tuple(
            OptionalUpstreamProbeTarget(
                check_ref=check_ref,
                target=target,
                probe=probe,
            )
            for check_ref, target in targets
        ),
        deadline_seconds=3.0,
    )


def _require_unique_probe_check_refs(specs: list[_ProbeSpec]) -> None:
    """在创建探针资源前拒绝模型提供方 的全局引用冲突。

    参数:
        specs（list[_ProbeSpec]）表示已通过各注册边界并添加用例命名空间的全部目标。

    异常:
        ValueError: 任意两个组件贡献相同公开 ``check_ref`` 时抛出。

    安全不变量:
        该校验先于 ``SafeNetworkReachabilityProbe`` 构造，配置冲突不会创建探针或触发网络活动。
    """

    check_refs = tuple(spec.check_ref for spec in specs)
    if len(check_refs) != len(set(check_refs)):
        raise ValueError("可选上游 readiness 检查引用必须跨组件全局唯一")


def _extend_model_probe_contributions(
    target: list[_ProbeSpec],
    use_case_namespace: str,
    contributions: tuple[ModelProviderReadinessContribution, ...],
) -> None:
    """为模型 provider 局部具名贡献添加稳定用例命名空间。

    参数:
        target（list[_ProbeSpec]）表示当前组合根正在构造的探测规格列表。
        use_case_namespace（str）表示模型用例的固定公开命名空间；当前日常模型使用 ``model``。
        contributions（tuple[ModelProviderReadinessContribution, ...]）表示注册项从同一 compiled profile
            贡献、且已按局部 ``check_ref`` 规范排序的具名目标集合。

    副作用:
        把 ``<use_case_namespace>_<provider-local-check_ref>`` 追加到 ``target``。公开身份只由用例和局部
        名称决定，与贡献位置无关，也不公开 provider、协议、host 或模型标识。
    """

    for contribution in contributions:
        target.append(
            _ProbeSpec(
                f"{use_case_namespace}_{contribution.check_ref}",
                contribution.target,
            )
        )


def _safe_probe_target(spec: NetworkReachabilitySpec) -> SafeNetworkReachabilityTarget:
    """把中立网络贡献等值映射为 SafeUpstream TCP/TLS 探测目标。

    参数:
        spec（NetworkReachabilitySpec）表示具体注册项已经校验并解析网段的无资源网络贡献。

    返回:
        SafeNetworkReachabilityTarget: 与 DTO 使用相同 host、端口、网段对象和 TLS 标志的安全目标。

    边界:
        本函数不解析 URL、path 或 CIDR 文本，不补默认端口，也不创建网络资源。
    """

    return SafeNetworkReachabilityTarget(
        host=spec.host,
        port=spec.port,
        allowed_ip_networks=spec.allowed_ip_networks,
        use_tls=spec.use_tls,
    )
