"""对材料已准入的固定 TCP/TLS 目标执行 DNS 与网络边界探测，并只输出脱敏 readiness 原因码。

本模块只接收组合根已按材料策略准入的固定 TCP/TLS 目标。每项探测通过 ``safe_upstream`` 重新裁决
DNS 全部候选并固定已批准 IP，不创建 HTTP 连接池或发送应用协议请求；短暂不可达只贡献非必需
``degraded``，配置或材料冲突仍由启动校验与材料必需检查负责 ``not_ready``。公开结果不包含 host、
IP、端口、网段、TLS 模式或模型名。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Protocol

from agent_contracts.runtime.readiness import validate_readiness_check_ref
from app.application.runtime_resources import AsyncStartPort
from app.schemas.health import ReadinessCheck, ReadinessCheckStatus, ReadinessData, ReadinessStatus
from safe_upstream import SafeNetworkReachabilityTarget, SafeUpstreamError


class UpstreamReachabilityPort(Protocol):
    """可选上游 readiness 依赖的安全固定目标连接端口。

    职责:
        在统一安全目标策略内完成 DNS 校验、固定 IP 连接及可选 TLS 握手，报告目标是否可达。

    边界:
        本端口不接收 HTTP URL/path、不发送应用协议请求，也不向 readiness 暴露 host、IP 或端口。

    实现约束:
        每次探测都必须重新执行 DNS 全候选和网段校验，并在同一总预算内固定到已验证 IP；
        ``aclose`` 必须幂等且释放端口持有的全部连接资源。
    """

    async def probe(
        self,
        target: SafeNetworkReachabilityTarget,
        *,
        deadline_seconds: float = 3.0,
    ) -> None:
        """探测固定目标的 TCP/TLS 可达性，不发送业务 HTTP 请求。

        参数:
            target（SafeNetworkReachabilityTarget）表示组合根冻结的 host、明确端口、已解析网段和 TLS 要求。
            deadline_seconds（float）表示从本次调用开始的 DNS、连接及 TLS 握手总预算秒数。

        异常:
            SafeUpstreamError: 目标违反安全策略、解析候选不可信、连接失败或超过总时限时抛出。

        安全:
            成功只表示网络可达，不读取或推断上游业务健康状态。
        """

    async def aclose(self) -> None:
        """关闭探测端口持有的连接资源；重复调用必须幂等。

        副作用:
            释放内部连接池与网络句柄；关闭后不得遗留后台连接任务。
        """


@dataclass(frozen=True, slots=True)
class OptionalUpstreamProbeTarget:
    """组合根冻结的单个可选上游探测目标。

    字段:
        check_ref（str）表示公开稳定检查引用，不得包含环境路径或地址。
        target（SafeNetworkReachabilityTarget）表示仅在进程内部使用的 TCP/TLS 目标，绝不进入公开结果。
        probe（UpstreamReachabilityPort）表示执行 DNS、固定 IP、TCP 与可选 TLS 裁决的独立探针。
    """

    check_ref: str
    target: SafeNetworkReachabilityTarget
    probe: UpstreamReachabilityPort

    def __post_init__(self) -> None:
        """校验公开检查引用与内部目标类型，不重复解析或放宽网段。

        异常:
            ValueError: 检查引用不安全，或目标不是受支持的 TCP/TLS 或自定义探针规格时抛出。
        """

        validate_readiness_check_ref(self.check_ref)
        if not isinstance(self.target, SafeNetworkReachabilityTarget):
            raise ValueError("可选上游探测目标类型非法")


class OptionalUpstreamReadinessService:
    """并行执行已准入可选上游探测并生成脱敏非必需检查。

    职责:
        聚合所有已通过材料门禁的可选上游连接探测，并转换为 ready 或 degraded 检查。

    边界:
        只输出固定 ``check_ref/status/required/reason_code``；配置矛盾和材料缺失由必需检查负责。

    实现约束:
        预期的 ``SafeUpstreamError`` 只能降级当前非必需检查；代码异常必须继续传播到统一 500 边界。
    """

    def __init__(
        self,
        targets: tuple[OptionalUpstreamProbeTarget, ...],
        *,
        deadline_seconds: float = 3.0,
    ) -> None:
        """保存固定探测目标和单轮总连接时限。

        参数:
            targets（tuple[OptionalUpstreamProbeTarget, ...]）表示至少一个已通过材料门禁的固定目标。
            deadline_seconds（float）表示每个目标 DNS、连接和 TLS 握手的总秒数，必须位于 ``0..30``。

        异常:
            ValueError: 目标为空、检查引用重复，或时限非法时抛出。
        """

        if not targets:
            raise ValueError("可选上游 readiness 至少需要一个目标")
        check_refs = tuple(item.check_ref for item in targets)
        if len(check_refs) != len(set(check_refs)):
            raise ValueError("可选上游 readiness 检查引用不得重复")
        if not 0 < deadline_seconds <= 30:
            raise ValueError("可选上游 readiness 时限必须位于 0..30 秒")
        self._targets = targets
        self._check_refs = check_refs
        self._deadline_seconds = deadline_seconds
        self._closed = False

    @property
    def check_refs(self) -> tuple[str, ...]:
        """返回构造期冻结且与实际目标一一对应的公开检查身份。

        返回:
            tuple[str, ...]: 保持目标顺序的稳定引用，供运行聚合器在启动前验证全局闭集。
        """

        return self._check_refs

    async def astart(self) -> None:
        """在入口开放前启动需要资源的自定义探针；内建网络探针不创建连接池。

        异常:
            RuntimeError: readiness 资源已经关闭时拒绝重新启动。
        """

        if self._closed:
            raise RuntimeError("可选上游 readiness 已关闭")
        started_probe_ids: set[int] = set()
        for target in self._targets:
            probe_id = id(target.probe)
            if probe_id in started_probe_ids:
                continue
            started_probe_ids.add(probe_id)
            if isinstance(target.probe, AsyncStartPort):
                await target.probe.astart()

    async def check_readiness(self) -> ReadinessData:
        """并行执行所有目标检查并聚合 ready 或 degraded。

        返回:
            ReadinessData: 可达项为非必需 ready，安全探测的预期失败为非必需 degraded；仅含固定引用、
            状态、必需性和稳定原因码。

        异常:
            Exception: 非 ``SafeUpstreamError`` 的代码异常向统一 readiness 500 边界传播，不伪装为上游故障。
        """

        checks = tuple(await asyncio.gather(*(self._check_target(item) for item in self._targets)))
        status = (
            ReadinessStatus.DEGRADED
            if any(item.status is ReadinessCheckStatus.DEGRADED for item in checks)
            else ReadinessStatus.READY
        )
        return ReadinessData(status=status, checks=checks)

    async def aclose(self) -> None:
        """按逆序关闭每个唯一探针，重复关闭由探针自身保持幂等。

        副作用:
            以对象身份去重后释放所有目标持有的连接资源，共享探针只关闭一次。
        """

        if self._closed:
            return
        self._closed = True
        closed_probe_ids: set[int] = set()
        failures: list[BaseException] = []
        for target in reversed(self._targets):
            probe_id = id(target.probe)
            if probe_id in closed_probe_ids:
                continue
            closed_probe_ids.add(probe_id)
            try:
                await target.probe.aclose()
            except BaseException as exc:
                failures.append(exc)
        if failures:
            raise BaseExceptionGroup("可选上游 readiness 资源关闭失败", failures)

    async def _check_target(self, target: OptionalUpstreamProbeTarget) -> ReadinessCheck:
        """把单个安全探测转换为不泄露失败原因细节的公开检查。

        参数:
            target（OptionalUpstreamProbeTarget）表示组合根冻结的检查引用、内部 TCP/TLS 目标和独立探针。

        返回:
            ReadinessCheck: 可达时返回非必需 ready；安全边界或连接失败时返回非必需 degraded。

        异常:
            Exception: 非 ``SafeUpstreamError`` 的实现缺陷或意外异常保持向上传播。
        """

        try:
            await target.probe.probe(
                target.target,
                deadline_seconds=self._deadline_seconds,
            )
        except SafeUpstreamError:
            return ReadinessCheck(
                check_ref=target.check_ref,
                status=ReadinessCheckStatus.DEGRADED,
                required=False,
                reason_code="OPTIONAL_UPSTREAM_UNAVAILABLE",
            )
        return ReadinessCheck(
            check_ref=target.check_ref,
            status=ReadinessCheckStatus.READY,
            required=False,
            reason_code="OPTIONAL_UPSTREAM_REACHABLE",
        )
