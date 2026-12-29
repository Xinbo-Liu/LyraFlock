"""聚合进程、内部 HTTP 边界、来源、材料、上游与存储检查，生成公开 ``ReadinessData``。

HTTPS 入口由 Caddy 终止 TLS；容器部署的内部 HTTP 位于 Compose 私网，工作台宿主部署默认使用回环地址。
backend 进程无法独立证明宿主 TLS/ACL 的实际状态，因此 transport 项保守报告内部明文边界。
该检查不表示宿主公开端口接受 HTTP。
本模块只接收构造期冻结值和窄端口，不读取环境、不探测任意 URL，也不把路径、CIDR、模型名、容量
或异常文本写入公开响应。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final, Protocol, TypeGuard

from agent_contracts.runtime.materials import validate_material_domain_tuple
from agent_contracts.runtime.readiness import READINESS_CHECKS_MAX_COUNT, validate_readiness_check_ref
from app.application.material_integration import MaterialIntegrationGate
from app.schemas.health import ReadinessCheck, ReadinessCheckStatus, ReadinessData, aggregate_readiness_status
from app.schemas.material_readiness import MaterialDomain, MaterialReadinessRegistry

INTERNAL_TRANSPORT_READINESS_CHECK_REF: Final[str] = "transport"

__all__ = (
    "INTERNAL_TRANSPORT_READINESS_CHECK_REF",
    "ReadinessComponentPort",
    "ReadinessServicePort",
    "RuntimeReadinessPolicy",
    "RuntimeReadinessService",
    "_validate_component_check_refs",
)


class ReadinessServicePort(Protocol):
    """就绪路由依赖的应用检查端口。

    职责:
        向 HTTP 路由提供一次有界、已聚合的运行依赖检查。

    边界:
        路由只依赖本端口，不直接访问数据库、材料登记、上游客户端或环境配置。

    实现约束:
        实现只能返回 ``ReadinessData`` 中允许的稳定引用和原因码，不得把底层异常、地址、路径、
        容量值或 Secret 作为公开诊断数据。
    """

    async def check_readiness(self) -> ReadinessData:
        """执行一次有界就绪检查。

        返回:
            ReadinessData: 已聚合且完成脱敏的检查结果。
        """


class ReadinessComponentPort(Protocol):
    """可向运行时聚合器贡献脱敏就绪检查的窄端口。

    职责:
        把单个基础设施边界的内部状态转换为稳定检查引用、状态、必需性和原因码。

    边界:
        不返回 URL、路径、CIDR、模型名、容量数值、Secret 或原始异常文本。

    实现约束:
        检查必须有界；内部异常应失败关闭为必需检查或向统一错误边界传播。
    """

    @property
    def check_refs(self) -> tuple[str, ...]:
        """返回构造期即可声明、与运行结果顺序一致的检查身份闭集。

        返回:
            tuple[str, ...]: 非空、不可变且内部唯一的公开检查引用。
        """

    async def check_readiness(self) -> ReadinessData:
        """返回内部已聚合且只含稳定原因码的一组检查。

        返回:
            ReadinessData: 只包含公开安全字段的组件就绪结果。
        """


@dataclass(frozen=True, slots=True)
class RuntimeReadinessPolicy:
    """组合根冻结的就绪策略输入。

    字段:
        required_material_domains（tuple[MaterialDomain, ...]）表示由实际 prepared plan 与 adapter 注册契约
            合并出的 canonical 材料域；空元组表示没有请求真实集成。

    安全不变量:
        来源列表不能为空、不能重复、不能包含 ``/0``。管理员配置非 loopback 网段只产生 degraded，
        不阻断启动；backend 无法自行证明外层 Caddy TLS/宿主 ACL，内部 HTTP transport 固定公开为
        degraded。
    """

    required_material_domains: tuple[MaterialDomain, ...] = ()
    direct_tls: bool = False

    def __post_init__(self) -> None:
        """验证来源网段结构并阻断空值、重复和全网范围。

        异常:
            ValueError: 来源 CIDR 为空、重复，或包含 IPv4/IPv6 全网范围时抛出。
        """

        validate_material_domain_tuple(
            self.required_material_domains,
            "RuntimeReadinessPolicy.required_material_domains",
            allow_empty=True,
        )


class RuntimeReadinessService:
    """聚合固定运行边界、材料门禁和可选基础设施检查。"""

    def __init__(
        self,
        policy: RuntimeReadinessPolicy,
        material_registry: MaterialReadinessRegistry,
        *,
        components: tuple[ReadinessComponentPort, ...] = (),
    ) -> None:
        """保存不可变策略、材料快照和已装配检查端口。

        参数:
            policy（RuntimeReadinessPolicy）表示组合根冻结的入口和真实集成开关。
            material_registry（MaterialReadinessRegistry）表示启动期唯一材料策略快照。
            components（tuple[ReadinessComponentPort, ...]）表示存储等基础设施的脱敏检查端口。
        """

        if not isinstance(components, tuple):
            raise ValueError("readiness components 必须是不可变 tuple")
        fixed_refs = ["process", INTERNAL_TRANSPORT_READINESS_CHECK_REF]
        material_refs = tuple(f"material_{domain.value}" for domain in policy.required_material_domains)
        component_contracts: list[tuple[ReadinessComponentPort, tuple[str, ...]]] = []
        declared_refs = [*fixed_refs, *material_refs]
        for component in components:
            component_refs = _validate_component_check_refs(component.check_refs)
            component_contracts.append((component, component_refs))
            declared_refs.extend(component_refs)
        for check_ref in declared_refs:
            validate_readiness_check_ref(check_ref)
        if len(declared_refs) > READINESS_CHECKS_MAX_COUNT:
            raise ValueError("readiness 声明检查数量超过公开契约上限")
        if len(declared_refs) != len(set(declared_refs)):
            raise ValueError("readiness 声明的 check_ref 必须跨组件全局唯一")
        self._policy = policy
        self._material_gate = MaterialIntegrationGate(material_registry)
        self._component_contracts = tuple(component_contracts)

    async def check_readiness(self) -> ReadinessData:
        """执行一次有界检查并按必需性聚合状态。

        返回:
            ReadinessData: 无法由 backend 自证的边缘 transport 或非 loopback 来源为 ``degraded``；
            请求启用真实 adapter 但对应材料未准入、存储不可用或维护失败时为 ``not_ready``。
        """

        checks: list[ReadinessCheck] = [
            ReadinessCheck(
                check_ref="process", status=ReadinessCheckStatus.READY, required=True,
                reason_code="PROCESS_RESPONSIVE",
            ),
            ReadinessCheck(
                check_ref=INTERNAL_TRANSPORT_READINESS_CHECK_REF,
                status=(ReadinessCheckStatus.READY if self._policy.direct_tls else ReadinessCheckStatus.DEGRADED),
                required=False,
                reason_code="TLS_ACTIVE" if self._policy.direct_tls else "PLAINTEXT_HTTP",
            ),
        ]
        checks.extend(
            self._material_check(f"material_{domain.value}", domain)
            for domain in self._policy.required_material_domains
        )
        for component, declared_refs in self._component_contracts:
            component_data = await component.check_readiness()
            actual_refs = tuple(check.check_ref for check in component_data.checks)
            if actual_refs != declared_refs:
                raise ValueError("readiness 组件运行结果与构造期身份闭集不一致")
            checks.extend(component_data.checks)
        frozen_checks = tuple(checks)
        return ReadinessData(status=aggregate_readiness_status(frozen_checks), checks=frozen_checks)

    def _material_check(self, check_ref: str, domain: MaterialDomain) -> ReadinessCheck:
        """把单个材料域裁决转换为不泄露缺失域详情的必需检查。

        参数:
            check_ref（str）表示公开稳定检查引用。
            domain（MaterialDomain）表示当前真实 adapter 必须准入的材料域。

        返回:
            ReadinessCheck: 材料允许时 ready，否则 not_ready；原因只使用门禁稳定枚举。
        """

        result = self._material_gate.check(domain)
        status = ReadinessCheckStatus.READY if result.allowed else ReadinessCheckStatus.NOT_READY
        return ReadinessCheck(check_ref=check_ref, status=status, required=True, reason_code=result.reason_code.value)


def _is_text_tuple(value: object) -> TypeGuard[tuple[str, ...]]:
    """验证未信任值是只含文本的 tuple，以便校验后继续复用原对象。

    参数:
        value（object）表示基础设施组件声明的未信任检查引用集合。

    返回:
        TypeGuard[tuple[str, ...]]: 值是 tuple 且每项均为文本时返回 ``True``，否则返回 ``False``。
    """

    return isinstance(value, tuple) and all(isinstance(item, str) for item in value)


def _validate_component_check_refs(check_refs: object) -> tuple[str, ...]:
    """校验基础设施组件在执行探测前声明的稳定身份闭集。

    参数:
        check_refs（object）表示组件按运行输出顺序声明的未信任公开检查引用集合。

    返回:
        tuple[str, ...]: 内容未修改且已通过不可变、非空、安全文本及内部唯一校验的引用闭集。

    异常:
        ValueError: 声明不是 tuple、为空、含非法引用或内部重复时抛出。
    """

    if not _is_text_tuple(check_refs) or not check_refs:
        raise ValueError("readiness 组件必须声明非空 check_refs tuple")
    for check_ref in check_refs:
        validate_readiness_check_ref(check_ref)
    if len(check_refs) != len(set(check_refs)):
        raise ValueError("readiness 组件声明的 check_ref 不得重复")
    return check_refs
