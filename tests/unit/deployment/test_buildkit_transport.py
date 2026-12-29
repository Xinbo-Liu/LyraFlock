"""验证宿主默认出口、BuildKit 链路与 TCPMSS 的归属及可逆状态。"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path

import pytest

from deploy import buildkit_transport, buildx_identity
from deploy.control_plane.contracts import CompletedCommand, DeploymentControlError


def _route(interface: str, mtu: int = 0) -> str:
    """使用 iproute2 的真实 RTAX_MTU JSON 结构，不以 ADVMSS 代替路由指标。"""
    return json.dumps([{"dst": "default", "gateway": "192.0.2.1", "dev": interface,
        **({"metrics": [{"mtu": mtu}]} if mtu else {})}])


_DEFAULT_RULES = json.dumps([
    {"priority": 0, "src": "all", "table": "local"},
    {"priority": 32766, "src": "all", "table": "main"},
    {"priority": 32767, "src": "all", "table": "default"},
])


class _NestedMtuRunner:
    """模拟单个已闭合 BuildKit 容器内的路由、MTU 与 mangle 状态。"""

    def __init__(
        self,
        *,
        egress_interface: str = "eth0",
        egress_mtu: int = 1372,
        route_mtu: int = 0,
        host_mtu: int = 1500,
        host_route_mtu: int = 0,
        worker_bridge_mtu: int = 1500,
        forward_rules: Sequence[str] = (),
        route_stdout: str | None = None,
        host_route_stdout: str | None = None,
        host_rule_stdout: str = _DEFAULT_RULES,
        container_rule_stdout: str = _DEFAULT_RULES,
        iptables_stdout: str | None = None,
        malformed_route_reads: frozenset[int] = frozenset(),
        fail_insert_interfaces_once: frozenset[str] = frozenset(),
        insert_stdout_after_mutation: str = "",
        insert_exception_after_mutation: BaseException | None = None,
        unrelated_rule_after_insert: str | None = None,
        fail_delete: bool = False,
        delete_stdout_after_mutation: str = "",
        link_stdout_after_mutation: str = "",
        fail_link: bool = False,
        fail_link_restore: bool = False,
        namespace_drift_after_link: bool = False,
    ) -> None:
        """保存可变规则表以及用于后置条件和回滚的确定性故障注入。"""

        self.container_id = "a" * 64
        self.egress_interface = egress_interface
        self.egress_mtu = egress_mtu
        self.route_mtu = route_mtu
        self.host_mtu, self.host_route_mtu = host_mtu, host_route_mtu
        self.worker_bridge_mtu = worker_bridge_mtu
        self.forward_rules = list(forward_rules)
        self.route_stdout = route_stdout
        self.host_route_stdout = host_route_stdout
        self.host_rule_stdout, self.container_rule_stdout = host_rule_stdout, container_rule_stdout
        self.iptables_stdout = iptables_stdout
        self.malformed_route_reads = malformed_route_reads
        self.fail_insert_interfaces_once = set(fail_insert_interfaces_once)
        self.insert_stdout_after_mutation = insert_stdout_after_mutation
        self.insert_exception_after_mutation = insert_exception_after_mutation
        self.unrelated_rule_after_insert = unrelated_rule_after_insert
        self.fail_delete = fail_delete
        self.delete_stdout_after_mutation = delete_stdout_after_mutation
        self.link_stdout_after_mutation = link_stdout_after_mutation
        self.fail_link, self.fail_link_restore = fail_link, fail_link_restore
        self.namespace_drift_after_link = namespace_drift_after_link
        self.namespace_id = "b" * 64
        self.link_writes = 0
        self.route_read_count = 0
        self.commands: list[tuple[str, ...]] = []

    @property
    def namespace_key(self) -> str:
        return "/run/docker/netns/" + self.namespace_id[:12]

    def _ip(self, arguments: tuple[str, ...], *, host: bool) -> str:
        """宿主和目标命名空间各自返回独立路由、规则和接口证据。"""
        if arguments == ("-j", "-4", "route", "show", "table", "main"):
            if host:
                return (self.host_route_stdout if self.host_route_stdout is not None
                        else _route("uplink0", self.host_route_mtu))
            self.route_read_count += 1
            if self.route_read_count in self.malformed_route_reads:
                return "malformed\n"
            return self.route_stdout if self.route_stdout is not None else _route(self.egress_interface, self.route_mtu)
        if arguments == ("-j", "-4", "rule", "show"):
            return self.host_rule_stdout if host else self.container_rule_stdout
        if arguments[:4] == ("-j", "link", "show", "dev"):
            interface = arguments[4]
            if host:
                assert interface == "uplink0"
                index, mtu = 10, self.host_mtu
            elif interface == self.egress_interface:
                index, mtu = 2, self.egress_mtu
            else:
                assert interface == "buildkit0"
                index, mtu = 3, self.worker_bridge_mtu
            return json.dumps([{"ifname": interface, "ifindex": index, "mtu": mtu}])
        raise AssertionError(arguments)

    def run(
        self,
        args: Sequence[str],
        *,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        check: bool = True,
    ) -> CompletedCommand:
        """执行测试登记的容器内只读查询与精确 iptables 变更。"""

        del cwd, env, check
        command = tuple(args)
        self.commands.append(command)
        if command == ("docker", "container", "inspect", "--format", buildkit_transport._SANDBOX_FORMAT,
                       self.container_id):
            return CompletedCommand(command, 0,
                json.dumps([self.container_id, True, self.namespace_id, self.namespace_key]), "")
        if command[0] == "ip":
            return CompletedCommand(command, 0, self._ip(command[1:], host=True), "")
        if command[:4] == ("nsenter", "--net=" + self.namespace_key, "--", "ip"):
            return CompletedCommand(command, 0, self._ip(command[4:], host=False), "")
        prefix = ("docker", "container", "exec", self.container_id)
        if command[:4] != prefix:
            raise AssertionError(command)
        arguments = command[4:]
        if arguments[:7] == ("busybox", "ip", "link", "set", "dev", self.egress_interface, "mtu"):
            self.link_writes += 1
            if self.fail_link or self.fail_link_restore and self.link_writes > 1:
                return CompletedCommand(command, 1, "", "injected")
            self.egress_mtu = int(arguments[7])
            if self.namespace_drift_after_link:
                self.namespace_id = "c" * 64
            return CompletedCommand(command, 0, self.link_stdout_after_mutation, "")
        iptables_prefix = ("iptables", "-w", "5", "-t", "mangle")
        if arguments == (*iptables_prefix, "-S", "FORWARD"):
            output = (
                self.iptables_stdout
                if self.iptables_stdout is not None
                else "\n".join(("-P FORWARD ACCEPT", *self.forward_rules)) + "\n"
            )
            return CompletedCommand(command, 0, output, "")
        if arguments[:7] == (*iptables_prefix, "-D", "FORWARD"):
            rule = "-A FORWARD " + " ".join(arguments[7:])
            if self.fail_delete or rule not in self.forward_rules:
                return CompletedCommand(command, 1, "", "missing")
            self.forward_rules.remove(rule)
            return CompletedCommand(command, 0, self.delete_stdout_after_mutation, "")
        if arguments[:7] == (*iptables_prefix, "-I", "FORWARD"):
            position = int(arguments[7])
            rule_arguments = arguments[8:]
            interface = rule_arguments[rule_arguments.index("-o") + 1]
            if interface in self.fail_insert_interfaces_once:
                self.fail_insert_interfaces_once.remove(interface)
                return CompletedCommand(command, 1, "", "injected")
            rule = "-A FORWARD " + " ".join(rule_arguments)
            self.forward_rules.insert(position - 1, rule)
            if self.unrelated_rule_after_insert is not None:
                self.forward_rules.append(self.unrelated_rule_after_insert)
            if self.insert_exception_after_mutation is not None:
                raise self.insert_exception_after_mutation
            return CompletedCommand(command, 0, self.insert_stdout_after_mutation, "")
        raise AssertionError(command)


def _nested_mtu_mutations(runner: _NestedMtuRunner) -> list[tuple[str, ...]]:
    """返回测试运行器记录的 mangle FORWARD 插入和删除命令。"""

    return [
        command
        for command in runner.commands
        if command[4:10]
        in {
            ("iptables", "-w", "5", "-t", "mangle", "-I"),
            ("iptables", "-w", "5", "-t", "mangle", "-D"),
        }
    ]


def test_nested_mtu_candidate_uses_effective_route_mtu_and_inserts_once() -> None:
    """显式 route MTU 小于链路和 worker 时，只安装一次当前出口首条规则。"""

    runner = _NestedMtuRunner(
        egress_mtu=1500,
        route_mtu=1372,
        worker_bridge_mtu=1500,
    )
    expected = buildkit_transport._normalized_mss_clamp_rule("eth0")

    with pytest.raises(buildx_identity.BuildxIdentityError):
        buildkit_transport.verify_project_builder_nested_mtu(
            runner,
            container_id=runner.container_id,
        )

    buildkit_transport.ensure_project_builder_nested_mtu(
        runner,
        container_id=runner.container_id,
    )
    mutation_count = len(_nested_mtu_mutations(runner))
    buildkit_transport.ensure_project_builder_nested_mtu(
        runner,
        container_id=runner.container_id,
    )
    buildkit_transport.verify_project_builder_nested_mtu(
        runner,
        container_id=runner.container_id,
    )

    assert runner.forward_rules == [expected]
    assert len(_nested_mtu_mutations(runner)) == mutation_count == 1
    assert _nested_mtu_mutations(runner)[0][4:] == (
        "iptables",
        "-w",
        "5",
        "-t",
        "mangle",
        "-I",
        "FORWARD",
        "1",
        *buildkit_transport._mss_clamp_arguments("eth0"),
    )


@pytest.mark.parametrize("worker_bridge_mtu", (1500, 1400), ids=("equal", "smaller"))
def test_nested_mtu_equal_or_smaller_worker_never_installs_a_rule(
    worker_bridge_mtu: int,
) -> None:
    """worker bridge 不大于有效出口 MTU 时，候选与只读检查均保持零变更。"""

    runner = _NestedMtuRunner(
        egress_mtu=1500,
        worker_bridge_mtu=worker_bridge_mtu,
    )

    buildkit_transport.ensure_project_builder_nested_mtu(
        runner,
        container_id=runner.container_id,
    )
    buildkit_transport.verify_project_builder_nested_mtu(
        runner,
        container_id=runner.container_id,
    )

    assert runner.forward_rules == []
    assert _nested_mtu_mutations(runner) == []


def test_nested_mtu_stale_or_nonfirst_rule_fails_without_repair() -> None:
    """接口漂移、顺序漂移与无 mismatch 遗留规则均不进入多步删除重建。"""

    current = buildkit_transport._normalized_mss_clamp_rule("eth0")
    stale = buildkit_transport._normalized_mss_clamp_rule("old0")
    runners = (
        _NestedMtuRunner(forward_rules=(stale,)),
        _NestedMtuRunner(forward_rules=("-A FORWARD -j RETURN", current)),
        _NestedMtuRunner(
            egress_mtu=1500,
            worker_bridge_mtu=1400,
            forward_rules=(current,),
        ),
    )

    for runner in runners:
        baseline = list(runner.forward_rules)
        with pytest.raises(buildx_identity.BuildxIdentityError):
            buildkit_transport.ensure_project_builder_nested_mtu(
                runner,
                container_id=runner.container_id,
            )
        with pytest.raises(buildx_identity.BuildxIdentityError):
            buildkit_transport.verify_project_builder_nested_mtu(
                runner,
                container_id=runner.container_id,
            )
        assert runner.forward_rules == baseline
        assert _nested_mtu_mutations(runner) == []


@pytest.mark.parametrize(
    "forward_rules",
    (
        (
            buildkit_transport._normalized_mss_clamp_rule("eth0"),
            buildkit_transport._normalized_mss_clamp_rule("eth1"),
        ),
        ("-A FORWARD -o eth0 -p tcp -m tcp -j TCPMSS --set-mss 1200",),
        ("-A FORWARD -o eth0 -s 192.0.2.0/24 -p tcp -m tcp " "--tcp-flags SYN,RST SYN -j TCPMSS --clamp-mss-to-pmtu",),
        ("-A FORWARD -o eth0 -p tcp --clamp-mss-to-pmtu -j ACCEPT",),
    ),
)
def test_nested_mtu_rejects_duplicate_and_near_match_tcpmss_rules(
    forward_rules: tuple[str, ...],
) -> None:
    """重复规则、SET-MSS、额外匹配与孤立 clamp 均不得伪装成受管规则。"""

    runner = _NestedMtuRunner(forward_rules=forward_rules)

    with pytest.raises(buildx_identity.BuildxIdentityError):
        buildkit_transport.ensure_project_builder_nested_mtu(
            runner,
            container_id=runner.container_id,
        )

    assert _nested_mtu_mutations(runner) == []


@pytest.mark.parametrize(
    "runner",
    (
        _NestedMtuRunner(
            route_stdout=_route("lo"),
        ),
        _NestedMtuRunner(
            route_stdout=json.dumps([{"dst": "default", "dev": "eth0", "type": "unreachable"}]),
        ),
        _NestedMtuRunner(route_mtu=67),
        _NestedMtuRunner(egress_mtu=65_536),
        _NestedMtuRunner(iptables_stdout="-P FORWARD DROP\n"),
    ),
)
def test_nested_mtu_rejects_malformed_route_mtu_and_policy(
    runner: _NestedMtuRunner,
) -> None:
    """loopback、reject route、越界 MTU 与非 ACCEPT policy 均失败关闭。"""

    with pytest.raises(buildx_identity.BuildxIdentityError):
        buildkit_transport.verify_project_builder_nested_mtu(
            runner,
            container_id=runner.container_id,
        )


@pytest.mark.parametrize(
    "route_stdout",
    (
        json.dumps([{"dst": "192.0.2.0/24", "dev": "eth0"}]),
        json.dumps([{"dst": "default", "dev": "eth0"}, {"dst": "default", "dev": "eth1", "metric": 1}]),
        _route("../bad"),
    ),
    ids=("missing-default", "multiple-defaults", "unsafe-interface"),
)
def test_nested_mtu_requires_one_safe_default_route(route_stdout: str) -> None:
    """缺失、重复或路径不安全的默认路由不得进入接口查询。"""

    runner = _NestedMtuRunner(route_stdout=route_stdout)

    with pytest.raises(buildx_identity.BuildxIdentityError):
        buildkit_transport.verify_project_builder_nested_mtu(
            runner,
            container_id=runner.container_id,
        )

    assert not any(command[0] == "nsenter" and "link" in command for command in runner.commands)


def test_nested_mtu_uncertain_insert_rolls_back_only_exact_observed_delta() -> None:
    """写入回执含输出时，只有完整快照等于单条新增投影才允许精确删除。"""

    runner = _NestedMtuRunner(insert_stdout_after_mutation="unexpected")

    with pytest.raises(buildx_identity.BuildxIdentityError):
        buildkit_transport.ensure_project_builder_nested_mtu(
            runner,
            container_id=runner.container_id,
        )

    assert runner.forward_rules == []
    assert [command[9] for command in _nested_mtu_mutations(runner)] == ["-I", "-D"]


def test_nested_mtu_action_base_exception_is_observed_and_restored() -> None:
    """动作抛出 BaseException 也先观察状态；若仅新增精确规则则回滚后原样重抛。"""

    runner = _NestedMtuRunner(insert_exception_after_mutation=KeyboardInterrupt())

    with pytest.raises(KeyboardInterrupt):
        buildkit_transport.ensure_project_builder_nested_mtu(
            runner,
            container_id=runner.container_id,
        )

    assert runner.forward_rules == []
    assert [command[9] for command in _nested_mtu_mutations(runner)] == ["-I", "-D"]


def test_nested_mtu_runner_diagnostic_survives_observed_restore() -> None:
    """runner 的稳定诊断完成观察式回滚后仍须原样传播，避免丢失根因。"""

    runner_failure = DeploymentControlError()
    runner = _NestedMtuRunner(
        insert_exception_after_mutation=runner_failure,
    )

    with pytest.raises(DeploymentControlError) as captured:
        buildkit_transport.ensure_project_builder_nested_mtu(
            runner,
            container_id=runner.container_id,
        )

    assert captured.value is runner_failure
    assert runner.forward_rules == []
    assert [command[9] for command in _nested_mtu_mutations(runner)] == ["-I", "-D"]


def test_nested_mtu_rollback_failure_has_a_distinct_error() -> None:
    """已唯一归因但精确删除失败时，不得把回滚失败伪装成普通身份漂移。"""

    runner = _NestedMtuRunner(
        insert_stdout_after_mutation="unexpected",
        fail_delete=True,
    )

    with pytest.raises(buildkit_transport.BuildkitNestedMtuRollbackError):
        buildkit_transport.ensure_project_builder_nested_mtu(
            runner,
            container_id=runner.container_id,
        )

    assert runner.forward_rules == [buildkit_transport._normalized_mss_clamp_rule("eth0")]


def test_nested_mtu_nonzero_insert_with_unchanged_baseline_never_deletes() -> None:
    """插入非零且状态仍为 baseline 时报告普通失败，不执行猜测性删除。"""

    runner = _NestedMtuRunner(fail_insert_interfaces_once=frozenset({"eth0"}))

    with pytest.raises(buildx_identity.BuildxIdentityError) as captured:
        buildkit_transport.ensure_project_builder_nested_mtu(
            runner,
            container_id=runner.container_id,
        )

    assert not isinstance(captured.value, buildkit_transport.BuildkitNestedMtuRollbackError)
    assert runner.forward_rules == []
    assert [command[9] for command in _nested_mtu_mutations(runner)] == ["-I"]


def test_nested_mtu_unobservable_post_state_reports_rollback_unknown() -> None:
    """插入后的完整快照不可读时不得猜删，必须暴露恢复状态未知。"""

    runner = _NestedMtuRunner(malformed_route_reads=frozenset({2}))

    with pytest.raises(buildkit_transport.BuildkitNestedMtuRollbackError):
        buildkit_transport.ensure_project_builder_nested_mtu(
            runner,
            container_id=runner.container_id,
        )

    assert runner.forward_rules == [buildkit_transport._normalized_mss_clamp_rule("eth0")]
    assert [command[9] for command in _nested_mtu_mutations(runner)] == ["-I"]


def test_nested_mtu_third_post_state_reports_rollback_unknown() -> None:
    """插入后同时出现其他规则时无法唯一归因，保持现场并报告恢复未知。"""

    unrelated = "-A FORWARD -j RETURN"
    runner = _NestedMtuRunner(unrelated_rule_after_insert=unrelated)

    with pytest.raises(buildkit_transport.BuildkitNestedMtuRollbackError):
        buildkit_transport.ensure_project_builder_nested_mtu(
            runner,
            container_id=runner.container_id,
        )

    assert runner.forward_rules == [
        buildkit_transport._normalized_mss_clamp_rule("eth0"),
        unrelated,
    ]
    assert [command[9] for command in _nested_mtu_mutations(runner)] == ["-I"]


def test_nested_mtu_delete_receipt_is_secondary_to_restored_state() -> None:
    """删除回执异常但完整状态已恢复时，重抛原插入失败而非误报恢复未知。"""

    runner = _NestedMtuRunner(
        insert_stdout_after_mutation="insert-uncertain",
        delete_stdout_after_mutation="delete-uncertain",
    )

    with pytest.raises(buildx_identity.BuildxIdentityError) as captured:
        buildkit_transport.ensure_project_builder_nested_mtu(
            runner,
            container_id=runner.container_id,
        )

    assert not isinstance(captured.value, buildkit_transport.BuildkitNestedMtuRollbackError)
    assert runner.forward_rules == []
    assert [command[9] for command in _nested_mtu_mutations(runner)] == ["-I", "-D"]


def test_nested_mtu_rejects_unbounded_route_mtu_before_integer_conversion() -> None:
    """超长十进制 route MTU 必须统一成为传输漂移，不能泄出 Python int 限制异常。"""

    runner = _NestedMtuRunner(route_stdout='[{"dst":"default","dev":"eth0","metrics":[{"mtu":'
        + "9" * 5000 + '}]}]')

    with pytest.raises(buildx_identity.BuildxIdentityError):
        buildkit_transport.verify_project_builder_nested_mtu(
            runner,
            container_id=runner.container_id,
        )


@pytest.mark.parametrize("host_route_limit", [False, True])
def test_host_default_egress_caps_only_the_owned_builder_and_then_worker(host_route_limit: bool) -> None:
    """宿主 route/link 任一收窄都传到 builder；ADVMSS 不是 RTAX_MTU，重复收敛不再写入。"""
    runner = _NestedMtuRunner(egress_mtu=1500,
        host_mtu=1500 if host_route_limit else 1480, host_route_mtu=1480 if host_route_limit else 0,
        route_stdout=json.dumps([{"dst": "default", "dev": "eth0", "metrics": [{"advmss": 1200}]}]))
    with pytest.raises(buildx_identity.BuildxIdentityError):
        buildkit_transport.verify_project_builder_nested_mtu(runner, container_id=runner.container_id)
    assert runner.link_writes == 0 and _nested_mtu_mutations(runner) == []
    buildkit_transport.ensure_project_builder_nested_mtu(runner, container_id=runner.container_id)
    assert runner.egress_mtu == 1480 and runner.worker_bridge_mtu == 1500
    assert runner.host_mtu == (1500 if host_route_limit else 1480)
    assert runner.forward_rules == [buildkit_transport._normalized_mss_clamp_rule("eth0")]
    buildkit_transport.ensure_project_builder_nested_mtu(runner, container_id=runner.container_id)
    buildkit_transport.verify_project_builder_nested_mtu(runner, container_id=runner.container_id)
    assert runner.link_writes == 1 and len(_nested_mtu_mutations(runner)) == 1
    assert all(command[0] == "docker" for command in _nested_mtu_mutations(runner))


@pytest.mark.parametrize("route_limit", [False, True])
def test_host_default_egress_preserves_a_lower_existing_container_limit(route_limit: bool) -> None:
    """已有更低路由或链路上限无需再改 link，worker 仍按真实 dst_mtu 修正。"""
    runner = _NestedMtuRunner(egress_mtu=1500 if route_limit else 1400,
        route_mtu=1400 if route_limit else 0, host_mtu=1480)
    buildkit_transport.ensure_project_builder_nested_mtu(runner, container_id=runner.container_id)
    assert runner.link_writes == 0 and runner.route_mtu == (1400 if route_limit else 0)
    assert len(_nested_mtu_mutations(runner)) == 1


@pytest.mark.parametrize(("link", "route", "host"), [(1500, 1500, 1480), (1372, 1500, 1500), (1500, 0, 1200)])
def test_link_reduction_requires_effective_route_and_preserves_ipv6_minimum(link: int, route: int, host: int) -> None:
    """高显式 route MTU 不能被 min(link,route) 掩盖，低于 IPv6 最小 MTU 不自动降链路。"""
    runner = _NestedMtuRunner(egress_mtu=link, route_mtu=route, host_mtu=host)
    with pytest.raises(buildx_identity.BuildxIdentityError):
        buildkit_transport.ensure_project_builder_nested_mtu(runner, container_id=runner.container_id)
    assert runner.link_writes == 0 and _nested_mtu_mutations(runner) == []


@pytest.mark.parametrize("location", ["host_rules", "container_rules", "host_defaults", "multipath",
                                      "host_tos", "container_tos"])
def test_default_egress_does_not_guess_policy_routes_or_multiple_next_hops(location: str) -> None:
    """策略、TOS 路由和多出口证据不能作为普通默认出口通过，不在不明路径上修改接口。"""
    runner = _NestedMtuRunner(egress_mtu=1500, host_mtu=1480)
    custom_rules = json.dumps([*json.loads(_DEFAULT_RULES), {"priority": 100, "src": "all", "table": 123}])
    if location == "host_rules":
        runner.host_rule_stdout = custom_rules
    elif location == "container_rules":
        runner.container_rule_stdout = custom_rules
    elif location == "host_defaults":
        runner.host_route_stdout = json.dumps([{"dst": "default", "dev": "uplink0"},
                                              {"dst": "default", "dev": "uplink1"}])
    elif location == "multipath":
        runner.host_route_stdout = json.dumps([{"dst": "default", "dev": "uplink0", "nexthops": [
            {"dev": "uplink0", "gateway": "192.0.2.1"}, {"dev": "uplink1", "gateway": "198.51.100.1"}]}])
    elif location == "host_tos":
        runner.host_route_stdout = json.dumps([{"dst": "default", "dev": "uplink0", "tos": "0x10"}])
    else:
        runner.route_stdout = json.dumps([{"dst": "default", "dev": "eth0", "tos": "0x10"}])
    with pytest.raises(buildx_identity.BuildxIdentityError):
        buildkit_transport.ensure_project_builder_nested_mtu(runner, container_id=runner.container_id)
    assert runner.link_writes == 0 and _nested_mtu_mutations(runner) == []


@pytest.mark.parametrize("failure", ["link", "mss_before", "mss_after"])
def test_default_egress_failure_restores_link_and_exact_rule_delta(failure: str) -> None:
    """link 回执异常或后续 MSS 失败，均只能按可证明差分反序恢复当前容器。"""
    runner = _NestedMtuRunner(egress_mtu=1500, host_mtu=1480,
        link_stdout_after_mutation="uncertain" if failure == "link" else "",
        fail_insert_interfaces_once=frozenset({"eth0"}) if failure == "mss_before" else frozenset(),
        insert_stdout_after_mutation="uncertain" if failure == "mss_after" else "")
    with pytest.raises(buildx_identity.BuildxIdentityError) as captured:
        buildkit_transport.ensure_project_builder_nested_mtu(runner, container_id=runner.container_id)
    assert not isinstance(captured.value, buildkit_transport.BuildkitNestedMtuRollbackError)
    assert runner.egress_mtu == 1500 and runner.forward_rules == [] and runner.link_writes == 2
    assert [command[9] for command in _nested_mtu_mutations(runner)] == (
        [] if failure == "link" else ["-I"] if failure == "mss_before" else ["-I", "-D"])


@pytest.mark.parametrize("namespace_drift", [False, True])
def test_default_egress_uncertain_restore_or_rebound_namespace_is_not_guessed(namespace_drift: bool) -> None:
    """namespace 换绑后不写逆动作；原归属下无法恢复 MTU 也须报告恢复未知。"""
    runner = _NestedMtuRunner(egress_mtu=1500, host_mtu=1480,
        namespace_drift_after_link=namespace_drift, fail_link_restore=not namespace_drift,
        link_stdout_after_mutation="" if namespace_drift else "uncertain")
    with pytest.raises(buildkit_transport.BuildkitNestedMtuRollbackError):
        buildkit_transport.ensure_project_builder_nested_mtu(runner, container_id=runner.container_id)
    assert runner.egress_mtu == 1480 and runner.forward_rules == []
    assert runner.link_writes == (1 if namespace_drift else 2)
