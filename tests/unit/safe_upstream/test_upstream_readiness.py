"""可选上游 readiness 脱敏、降级与资源关闭测试。"""

from __future__ import annotations

from ipaddress import ip_network

import pytest

from agent_contracts.runtime.readiness import NetworkReachabilitySpec
from app.infrastructure.upstream_readiness import (
    OptionalUpstreamProbeTarget,
    OptionalUpstreamReadinessService,
)
from app.schemas.health import ReadinessStatus
from safe_upstream import (
    SafeNetworkReachabilityTarget,
    SafeUpstreamError,
    SafeUpstreamErrorReason,
)

_HOST = "upstream.invalid"
_NETWORK_TARGET = SafeNetworkReachabilityTarget(
    host=_HOST,
    port=4317,
    allowed_ip_networks=(ip_network("192.0.2.0/24"),),
    use_tls=False,
)


def test_network_reachability_spec_requires_explicit_port_and_parsed_networks() -> None:
    """传输中立契约必须拒绝缺省端口、字符串 CIDR 与非布尔 TLS 标志。"""

    with pytest.raises(ValueError, match="port"):
        NetworkReachabilitySpec(
            host=_HOST,
            # 负向类型测试：传入空端口以验证网络目标失败关闭
            port=None,  # type: ignore[arg-type]
            allowed_ip_networks=(ip_network("192.0.2.0/24"),),
            use_tls=False,
        )
    with pytest.raises(ValueError, match="已解析"):
        NetworkReachabilitySpec(
            host=_HOST,
            port=4317,
            # 负向类型测试：传入字符串网段以验证解析结果类型校验
            allowed_ip_networks=("192.0.2.0/24",),  # type: ignore[arg-type]
            use_tls=False,
        )
    with pytest.raises(ValueError, match="use_tls"):
        NetworkReachabilitySpec(
            host=_HOST,
            port=4317,
            allowed_ip_networks=(ip_network("192.0.2.0/24"),),
            # 负向类型测试：传入整数 TLS 标志以验证布尔类型校验
            use_tls=1,  # type: ignore[arg-type]
        )


class _Probe:
    """记录调用并可注入安全失败或代码异常的探测替身。"""

    def __init__(self, failure: BaseException | None = None) -> None:
        """初始化可注入探测失败并记录调用与关闭次数的替身。

        参数:
            failure（BaseException | None）表示探测时原样抛出的预设失败；为空表示成功。
        """

        self.failure = failure
        self.calls: list[tuple[SafeNetworkReachabilityTarget, float]] = []
        self.close_calls = 0

    async def probe(
        self,
        target: SafeNetworkReachabilityTarget,
        *,
        deadline_seconds: float = 3.0,
    ) -> None:
        """记录传输中立目标与时限，并注入可选失败。

        参数:
            target（SafeNetworkReachabilityTarget）表示探针收到且必须保持传输中立的网络可达性目标。
            deadline_seconds（float）表示本次探测允许消耗的总时限秒数。
        """

        self.calls.append((target, deadline_seconds))
        if self.failure is not None:
            raise self.failure

    async def aclose(self) -> None:
        """记录资源关闭次数。"""

        self.close_calls += 1


def _target(check_ref: str, probe: _Probe) -> OptionalUpstreamProbeTarget:
    """构造不包含真实地址的固定探测目标。

    参数:
        check_ref（str）表示可选上游探测贡献使用的稳定检查引用。
        probe（_Probe）表示执行网络可达性探测并记录调用的替身端口。

    返回:
        OptionalUpstreamProbeTarget: 构造不包含真实地址的固定探测目标。
    """

    return OptionalUpstreamProbeTarget(check_ref, _NETWORK_TARGET, probe)


@pytest.mark.anyio
async def test_optional_upstream_readiness_returns_ready_and_degraded_without_target_details() -> None:
    """可达和不可达可选上游应分别 ready/degraded，公开结果不得含 URL 或内部原因。"""

    ready_probe = _Probe()
    failed_probe = _Probe(SafeUpstreamError(SafeUpstreamErrorReason.NETWORK_ERROR))
    service = OptionalUpstreamReadinessService(
        (_target("model_upstream", ready_probe), _target("recognition_upstream", failed_probe)),
        deadline_seconds=2.5,
    )

    data = await service.check_readiness()
    payload = data.model_dump_json()

    assert data.status is ReadinessStatus.DEGRADED
    assert [item.reason_code for item in data.checks] == [
        "OPTIONAL_UPSTREAM_REACHABLE",
        "OPTIONAL_UPSTREAM_UNAVAILABLE",
    ]
    assert all(item.required is False for item in data.checks)
    assert ready_probe.calls == [(_NETWORK_TARGET, 2.5)]
    assert _HOST not in payload
    assert "network_error" not in payload


@pytest.mark.anyio
async def test_optional_upstream_readiness_propagates_code_fault_and_closes_unique_clients_once() -> None:
    """非安全边界代码异常必须传播；共享 client 在关闭时只处理一次。"""

    failed_probe = _Probe(RuntimeError("injected-code-fault"))
    service = OptionalUpstreamReadinessService(
        (_target("first_upstream", failed_probe), _target("second_upstream", failed_probe))
    )

    with pytest.raises(RuntimeError, match="injected-code-fault"):
        await service.check_readiness()
    await service.aclose()

    assert failed_probe.close_calls == 1


@pytest.mark.parametrize(
    "targets, deadline, message",
    (
        ((), 3.0, "至少需要一个目标"),
        ((_target("duplicate", _Probe()), _target("duplicate", _Probe())), 3.0, "不得重复"),
        ((_target("single", _Probe()),), 0.0, "0..30"),
        ((_target("single", _Probe()),), 31.0, "0..30"),
    ),
)
def test_optional_upstream_readiness_rejects_empty_duplicate_and_invalid_deadline(
    targets: tuple[OptionalUpstreamProbeTarget, ...],
    deadline: float,
    message: str,
) -> None:
    """组合根不得构造空目标、重复检查引用或无界探测时限。"""

    with pytest.raises(ValueError, match=message):
        OptionalUpstreamReadinessService(targets, deadline_seconds=deadline)


@pytest.mark.parametrize(
    ("check_ref", "target"),
    (("bad ref", _NETWORK_TARGET), ("valid_ref", object())),
)
def test_optional_upstream_probe_target_rejects_unsafe_ref_or_target_type(
    check_ref: str,
    target: object,
) -> None:
    """公开检查引用必须安全，内部目标必须经过 SafeUpstream 强类型校验。"""

    with pytest.raises(ValueError):
        OptionalUpstreamProbeTarget(
            check_ref,
            # 负向类型测试：传入任意对象以验证探测目标协议校验
            target,  # type: ignore[arg-type]
            _Probe(),
        )
