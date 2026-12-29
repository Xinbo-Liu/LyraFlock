"""按宿主所选 IPv4 默认出口上限收窄专用 BuildKit 链路，并核验嵌套 MSS。

只接受已闭合的容器 ID；宿主与容器须使用默认 IPv4 路由规则和唯一默认路由。只读查询使用宿主
iproute2，容器查询只进入网络命名空间。修改仅作用于该容器出口链路及精确 TCPMSS 规则，不改变
共享 bridge。非默认目的地、IPv6 与远端路径 MTU 不属于本地默认出口证明。
"""

from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass, replace
from pathlib import PurePosixPath
from typing import Final

from agent_contracts.foundation.strict_json import dumps_canonical_json, loads_strict_json
from deploy.buildx_identity import BuildxIdentityCommandRunner, BuildxIdentityError

_MAX_NETWORK_EVIDENCE_BYTES: Final[int] = 64 * 1024
_WORKER_BRIDGE_INTERFACE: Final[str] = "buildkit0"
_INTERFACE_NAME_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"[A-Za-z0-9][A-Za-z0-9_.-]{0,14}"
)
_MIN_IPV4_MTU: Final[int] = 68
_MAX_INTERFACE_MTU: Final[int] = 65_535
# 链路降低不能使同一接口的 IPv6 因低于协议最小 MTU 而停用。
_MIN_DUAL_STACK_LINK_MTU: Final[int] = 1280
_MANGLE_FORWARD_CHAIN: Final[str] = "FORWARD"
_IPTABLES_WAIT_SECONDS: Final[str] = "5"
_FULL_CONTAINER_ID_PATTERN: Final[re.Pattern[str]] = re.compile(r"[0-9a-f]{64}")
_SANDBOX_FORMAT: Final[str] = (
    "[{{json .Id}},{{json .State.Running}},{{json .NetworkSettings.SandboxID}},"
    "{{json .NetworkSettings.SandboxKey}}]"
)


class BuildkitNestedMtuRollbackError(BuildxIdentityError):
    """链路或规则动作后无法证明恢复到原默认路由、接口和规则快照。"""


@dataclass(frozen=True, slots=True)
class _DefaultEgress:
    """真实路由指标、出口接口与默认路由规则；接口 MTU 不覆盖显式路由 MTU。"""

    interface: str
    route_mtu: int | None
    link_index: int
    link_mtu: int
    routes: str
    rules: str

    @property
    def mtu(self) -> int:
        """内核 dst_mtu 优先采用显式 RTAX_MTU，否则使用接口 MTU。"""
        return self.route_mtu or self.link_mtu


@dataclass(frozen=True, slots=True)
class _NestedMtuEvidence:
    """冻结 namespace 归属、宿主默认出口、容器链路和 FORWARD 顺序。"""

    namespace: tuple[str, str]
    host: _DefaultEgress
    egress: _DefaultEgress
    worker_bridge_index: int
    worker_bridge_mtu: int
    forward_rules: tuple[str, ...]
    managed_rule_interface: str | None
    managed_rule_position: int | None
    managed_rule_count: int

    @property
    def egress_interface(self) -> str:
        return self.egress.interface

    @property
    def egress_mtu(self) -> int:
        return self.egress.mtu

    @property
    def host_limit(self) -> int:
        """宿主所选默认路由与实际出口链路共同给出的本地上限。"""
        return min(self.host.link_mtu, self.host.mtu)

    @property
    def clamp_required(self) -> bool:
        """返回 worker bridge 是否大于默认路由的有效出口 MTU。"""

        return self.worker_bridge_mtu > self.egress_mtu

    @property
    def mss_compliant(self) -> bool:
        """容器内部收窄时须有唯一首条规则，无收窄时不应遗留规则。"""

        if not self.clamp_required:
            return self.managed_rule_count == 0
        return (
            self.managed_rule_count == 1
            and self.managed_rule_interface == self.egress_interface
            and self.managed_rule_position == 1
        )

    @property
    def compliant(self) -> bool:
        return self.egress_mtu <= self.host_limit and self.mss_compliant


def _transport_error() -> BuildxIdentityError:
    """生成不回显路由、接口、MTU 或规则正文的稳定校验异常。"""

    return BuildxIdentityError("BuildKit 与宿主所选 IPv4 默认出口的 MTU、路由或 MSS 证据不可验证")


def _rollback_error() -> BuildkitNestedMtuRollbackError:
    """生成与普通漂移可区分、但不泄露现场正文的恢复异常。"""

    return BuildkitNestedMtuRollbackError("BuildKit 链路或 MSS 动作后无法证明恢复到原始快照")


def _container_exec_command(container_id: str, *arguments: str) -> tuple[str, ...]:
    """从完整容器 ID 和固定参数生成无 shell ``docker container exec`` 命令。"""

    if _FULL_CONTAINER_ID_PATTERN.fullmatch(container_id) is None or not arguments:
        raise _transport_error()
    return ("docker", "container", "exec", container_id, *arguments)


def _read_stdout(runner: BuildxIdentityCommandRunner, command: tuple[str, ...]) -> str:
    """只接纳成功、无 stderr 且有界的证据，不把底层正文带入公开错误。"""
    result = runner.run(command, check=False)
    if (
        result.returncode != 0
        or result.stderr
        or len(result.stdout.encode("utf-8")) > _MAX_NETWORK_EVIDENCE_BYTES
    ):
        raise _transport_error()
    return result.stdout


def _read_json(runner: BuildxIdentityCommandRunner, command: tuple[str, ...]) -> object:
    try:
        return loads_strict_json(_read_stdout(runner, command))
    except ValueError as error:
        raise _transport_error() from error


def _read_objects(runner: BuildxIdentityCommandRunner, command: tuple[str, ...]) -> list[dict[str, object]]:
    value = _read_json(runner, command)
    if not isinstance(value, list) or any(not isinstance(item, dict) for item in value):
        raise _transport_error()
    return value


def _namespace_binding(runner: BuildxIdentityCommandRunner, container_id: str) -> tuple[str, str]:
    """Docker 当前 sandbox 身份前后相等，才能将只读 netlink 证据归于指定容器。"""
    if _FULL_CONTAINER_ID_PATTERN.fullmatch(container_id) is None:
        raise _transport_error()
    value = _read_json(runner, ("docker", "container", "inspect", "--format", _SANDBOX_FORMAT, container_id))
    if (not isinstance(value, list) or len(value) != 4 or value[0] != container_id or value[1] is not True
            or not isinstance(value[2], str) or _FULL_CONTAINER_ID_PATTERN.fullmatch(value[2]) is None
            or not isinstance(value[3], str) or len(value[3]) > 4096):
        raise _transport_error()
    key = PurePosixPath(value[3])
    if not key.is_absolute() or str(key) != value[3] or ".." in key.parts or key.name != value[2][:12]:
        raise _transport_error()
    return value[2], value[3]


def _valid_mtu(value: object) -> int:
    if type(value) is not int or not _MIN_IPV4_MTU <= value <= _MAX_INTERFACE_MTU:
        raise _transport_error()
    return value


def _interface(
    runner: BuildxIdentityCommandRunner, prefix: tuple[str, ...], interface: str,
) -> tuple[int, int]:
    """接口索引与 MTU 一同冻结，避免同名接口重建后仍被当成原链路。"""
    if _INTERFACE_NAME_PATTERN.fullmatch(interface) is None:
        raise _transport_error()
    values = _read_objects(runner, (*prefix, "ip", "-j", "link", "show", "dev", interface))
    if len(values) != 1 or values[0].get("ifname") != interface:
        raise _transport_error()
    index = values[0].get("ifindex")
    if type(index) is not int or index <= 0:
        raise _transport_error()
    return index, _valid_mtu(values[0].get("mtu"))


def _default_egress(runner: BuildxIdentityCommandRunner, prefix: tuple[str, ...]) -> _DefaultEgress:
    """通过 netlink 的 RTAX_MTU 指标、默认规则和链路读取唯一默认出口。"""
    routes = _read_objects(runner, (*prefix, "ip", "-j", "-4", "route", "show", "table", "main"))
    defaults = [route for route in routes if route.get("dst") in ("default", "0.0.0.0/0")]
    if len(defaults) != 1:
        raise _transport_error()
    route = defaults[0]
    interface = route.get("dev")
    if (not isinstance(interface, str) or interface in {"lo", _WORKER_BRIDGE_INTERFACE}
            or _INTERFACE_NAME_PATTERN.fullmatch(interface) is None
            or route.get("type", "unicast") != "unicast"
            or route.get("table", "main") not in ("main", 254)
            or any(field in route for field in ("nexthops", "nhid", "encap", "via", "tos"))
            or route.get("flags", []) not in ([], ["onlink"])):
        raise _transport_error()
    if "gateway" in route:
        try:
            ipaddress.IPv4Address(str(route["gateway"]))
        except ipaddress.AddressValueError as error:
            raise _transport_error() from error
    metrics = route.get("metrics", [])
    if not isinstance(metrics, list) or len(metrics) > 1 or metrics and not isinstance(metrics[0], dict):
        raise _transport_error()
    metric = metrics[0].get("mtu") if metrics else None
    route_mtu = _valid_mtu(metric) if metric is not None else None
    rules = _read_objects(runner, (*prefix, "ip", "-j", "-4", "rule", "show"))
    if len(rules) != 3:
        raise _transport_error()
    priority = -1
    for rule, (table, number) in zip(rules, (("local", 255), ("main", 254), ("default", 253)), strict=True):
        current_priority = rule.get("priority")
        if (set(rule) - {"priority", "src", "table", "protocol"} or rule.get("src") != "all"
                or rule.get("table") not in (table, number) or type(current_priority) is not int
                or current_priority <= priority):
            raise _transport_error()
        priority = current_priority
    index, mtu = _interface(runner, prefix, interface)
    return _DefaultEgress(interface, route_mtu, index, mtu,
                          dumps_canonical_json(routes), dumps_canonical_json(rules))


def _mss_clamp_arguments(egress_interface: str) -> tuple[str, ...]:
    """形成只匹配当前安全出口接口 TCP SYN 的规范 TCPMSS 参数。"""

    if _INTERFACE_NAME_PATTERN.fullmatch(egress_interface) is None:
        raise _transport_error()
    return (
        "-o",
        egress_interface,
        "-p",
        "tcp",
        "-m",
        "tcp",
        "--tcp-flags",
        "SYN,RST",
        "SYN",
        "-j",
        "TCPMSS",
        "--clamp-mss-to-pmtu",
    )


def _normalized_mss_clamp_rule(egress_interface: str) -> str:
    """返回 ``iptables -S`` 对受管 TCPMSS 规则的精确规范行。"""

    return f"-A {_MANGLE_FORWARD_CHAIN} " + " ".join(
        _mss_clamp_arguments(egress_interface)
    )


def _mss_clamp_rule_state(
    runner: BuildxIdentityCommandRunner,
    *,
    container_id: str,
) -> tuple[tuple[str, ...], str | None, int | None, int]:
    """读取完整 FORWARD 顺序，并识别所有安全接口上的受管规则形状。

    任一独立 ``-j TCPMSS`` 或 ``--clamp-mss-to-pmtu`` 若不是唯一精确规范行即失败；其他
    FORWARD 规则保持原顺序参与快照，但不被本模块解释或修改。
    """

    value = _read_stdout(
        runner,
        _container_exec_command(
            container_id,
            "iptables",
            "-w",
            _IPTABLES_WAIT_SECONDS,
            "-t",
            "mangle",
            "-S",
            _MANGLE_FORWARD_CHAIN,
        ),
    )
    lines = value.splitlines()
    if not lines or lines[0] != f"-P {_MANGLE_FORWARD_CHAIN} ACCEPT":
        raise _transport_error()
    for index, line in enumerate(lines):
        if (
            not line
            or line != line.strip()
            or len(line) > 4096
            or any(ord(character) < 32 or ord(character) == 127 for character in line)
            or (index > 0 and not line.startswith(f"-A {_MANGLE_FORWARD_CHAIN} "))
        ):
            raise _transport_error()
    forward_rules = tuple(lines[1:])
    managed_suffix = (
        " -p tcp -m tcp --tcp-flags SYN,RST SYN "
        "-j TCPMSS --clamp-mss-to-pmtu"
    )
    managed_prefix = f"-A {_MANGLE_FORWARD_CHAIN} -o "
    managed_matches: list[tuple[int, str]] = []
    for position, line in enumerate(forward_rules, start=1):
        tokens = line.split()
        has_tcpmss_jump = any(
            token == "-j" and index + 1 < len(tokens) and tokens[index + 1] == "TCPMSS"
            for index, token in enumerate(tokens)
        )
        has_pmtu_clamp = "--clamp-mss-to-pmtu" in tokens
        if not has_tcpmss_jump and not has_pmtu_clamp:
            continue
        if not line.startswith(managed_prefix) or not line.endswith(managed_suffix):
            raise _transport_error()
        interface = line[len(managed_prefix) : -len(managed_suffix)]
        if (
            _INTERFACE_NAME_PATTERN.fullmatch(interface) is None
            or line != _normalized_mss_clamp_rule(interface)
        ):
            raise _transport_error()
        managed_matches.append((position, interface))
    if len(managed_matches) > 1:
        raise _transport_error()
    if not managed_matches:
        return forward_rules, None, None, 0
    position, interface = managed_matches[0]
    return forward_rules, interface, position, 1


def _resolve_nested_mtu_evidence(
    runner: BuildxIdentityCommandRunner,
    *,
    container_id: str,
) -> _NestedMtuEvidence:
    """冻结宿主默认出口和同一 sandbox 的真实路由、接口与规则。"""
    namespace = _namespace_binding(runner, container_id)
    host = _default_egress(runner, ())
    prefix = ("nsenter", "--net=" + namespace[1], "--")
    egress = _default_egress(runner, prefix)
    if egress.mtu > egress.link_mtu:
        raise _transport_error()
    bridge_index, bridge_mtu = _interface(runner, prefix, _WORKER_BRIDGE_INTERFACE)
    forward_rules, managed_interface, managed_position, managed_count = (
        _mss_clamp_rule_state(
            runner,
            container_id=container_id,
        )
    )
    if _namespace_binding(runner, container_id) != namespace:
        raise _transport_error()
    return _NestedMtuEvidence(
        namespace=namespace,
        host=host,
        egress=egress,
        worker_bridge_index=bridge_index,
        worker_bridge_mtu=bridge_mtu,
        forward_rules=forward_rules,
        managed_rule_interface=managed_interface,
        managed_rule_position=managed_position,
        managed_rule_count=managed_count,
    )


def verify_project_builder_nested_mtu(
    runner: BuildxIdentityCommandRunner,
    *,
    container_id: str,
) -> None:
    """readiness/status 只读核验默认出口上限与唯一首条 MSS，不代表远端路径 MTU。"""

    if not _resolve_nested_mtu_evidence(
        runner,
        container_id=container_id,
    ).compliant:
        raise _transport_error()


def _command_failure(runner: BuildxIdentityCommandRunner, command: tuple[str, ...]) -> BaseException | None:
    """动作回执只记录失败；恢复和成功仍由动作后的快照证明。"""
    try:
        result = runner.run(command, check=False)
        return _transport_error() if result.returncode != 0 or result.stdout or result.stderr else None
    except BaseException as error:
        return error


def _restore_and_verify_baseline(
    runner: BuildxIdentityCommandRunner,
    *,
    container_id: str,
    baseline: _NestedMtuEvidence,
    inverse: tuple[str, ...],
) -> None:
    """仅对唯一归因的差分执行逆动作，恢复结果以原快照为准。"""
    failure = _command_failure(runner, inverse)
    try:
        restored = _resolve_nested_mtu_evidence(
            runner,
            container_id=container_id,
        )
    except BaseException as observation_exc:
        raise _rollback_error() from observation_exc
    if restored != baseline:
        raise _rollback_error() from failure


def _raise_action_failure(action_failure: BaseException | None) -> None:
    """原样传播 runner 的稳定异常；仅把非法命令回执转换成传输错误。"""

    if action_failure is None:
        raise _transport_error()
    raise action_failure


def _apply_expected_change(
    runner: BuildxIdentityCommandRunner,
    *,
    container_id: str,
    baseline: _NestedMtuEvidence,
    expected: _NestedMtuEvidence,
    command: tuple[str, ...],
    inverse: tuple[str, ...],
) -> None:
    """链路调整与规则插入共用基线、唯一差分、未知状态三分判断。"""
    action_failure = _command_failure(runner, command)
    try:
        observed = _resolve_nested_mtu_evidence(
            runner,
            container_id=container_id,
        )
    except BaseException as observation_exc:
        raise _rollback_error() from observation_exc
    if observed == baseline:
        _raise_action_failure(action_failure)
    if observed != expected:
        raise _rollback_error()
    if action_failure is None:
        return
    _restore_and_verify_baseline(runner, container_id=container_id, baseline=baseline, inverse=inverse)
    _raise_action_failure(action_failure)


def _ensure_mss_clamp(
    runner: BuildxIdentityCommandRunner, container_id: str, baseline: _NestedMtuEvidence,
) -> None:
    if baseline.mss_compliant:
        return
    if not baseline.clamp_required or baseline.managed_rule_count != 0:
        raise _transport_error()
    expected = replace(baseline,
        forward_rules=(_normalized_mss_clamp_rule(baseline.egress_interface), *baseline.forward_rules),
        managed_rule_interface=baseline.egress_interface, managed_rule_position=1, managed_rule_count=1)
    prefix = ("iptables", "-w", _IPTABLES_WAIT_SECONDS, "-t", "mangle")
    arguments = _mss_clamp_arguments(baseline.egress_interface)
    _apply_expected_change(runner, container_id=container_id, baseline=baseline, expected=expected,
        command=_container_exec_command(container_id, *prefix, "-I", _MANGLE_FORWARD_CHAIN, "1", *arguments),
        inverse=_container_exec_command(container_id, *prefix, "-D", _MANGLE_FORWARD_CHAIN, *arguments))


def _link_mtu_command(container_id: str, interface: str, mtu: int) -> tuple[str, ...]:
    return _container_exec_command(container_id, "busybox", "ip", "link", "set", "dev", interface, "mtu", str(mtu))


def ensure_project_builder_nested_mtu(
    runner: BuildxIdentityCommandRunner,
    *,
    container_id: str,
) -> None:
    """仅降低专用容器出口，再补缺失 MSS；失败按已证明的反序差分恢复。

    显式路由 MTU 若高于宿主上限，降低 link 不能约束 dst_mtu，故在动作前拒绝。保留更低已有
    限制；不足 IPv6 最小链路 MTU 的降幅不自动执行。重复、错位与陈旧 MSS 规则仍不自动重排。
    """
    baseline = _resolve_nested_mtu_evidence(runner, container_id=container_id)
    if baseline.compliant:
        return
    if not baseline.mss_compliant and (not baseline.clamp_required or baseline.managed_rule_count != 0):
        raise _transport_error()
    prepared = baseline
    if baseline.egress_mtu > baseline.host_limit:
        if baseline.egress.route_mtu is not None or baseline.host_limit < _MIN_DUAL_STACK_LINK_MTU:
            raise _transport_error()
        prepared = replace(baseline, egress=replace(baseline.egress, link_mtu=baseline.host_limit))
        _apply_expected_change(runner, container_id=container_id, baseline=baseline, expected=prepared,
            command=_link_mtu_command(container_id, baseline.egress_interface, baseline.host_limit),
            inverse=_link_mtu_command(container_id, baseline.egress_interface, baseline.egress.link_mtu))
    try:
        _ensure_mss_clamp(runner, container_id, prepared)
    except BaseException as error:
        if prepared == baseline:
            raise
        try:
            observed = _resolve_nested_mtu_evidence(runner, container_id=container_id)
        except BaseException as observation_error:
            raise _rollback_error() from observation_error
        if observed != prepared:
            raise _rollback_error() from error
        _restore_and_verify_baseline(runner, container_id=container_id, baseline=baseline,
            inverse=_link_mtu_command(container_id, baseline.egress_interface, baseline.egress.link_mtu))
        raise


__all__ = [
    "BuildkitNestedMtuRollbackError",
    "ensure_project_builder_nested_mtu",
    "verify_project_builder_nested_mtu",
]
