"""边缘 TLS/ACL 策略、Docker 容器身份和 systemd 生命周期的失败关闭测试。"""

from __future__ import annotations

import copy
import ipaddress
import json
import os
import shlex
import socket
import stat
import subprocess
import sys
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from types import MappingProxyType
from typing import Literal, cast
from unittest.mock import Mock

import pytest

from agent_contracts.deployment.configuration import DEPLOYMENT_TLS_BINDINGS
from agent_contracts.deployment.layout import DeploymentReleaseLayout
from agent_contracts.deployment.release import deployment_release_input_specs_by_digest_key
from agent_contracts.deployment.runtime_layout import RUNTIME_GID, RUNTIME_UID
from scripts.operations.edge_security import local_bind, runtime
from scripts.operations.edge_security.install import render_systemd_units
from scripts.operations.edge_security.runtime import (
    EdgeRuntimeConfig,
    EdgeRuntimePolicy,
    EdgeSecurityError,
    ProductionEdgeExposureError,
    ProductionEdgeExposureField,
    TlsFileRequirement,
    _container_ids,
    _inspect_container,
    _mapping,
    _read_json,
    _run,
    _validate_tls_file_modes,
    _verify_backend_healthy,
    apply_acl,
    expected_acl_rules,
    expected_mss_clamp_rule,
    gateway_check,
    gateway_start,
    gateway_stop,
    gateway_wait_ready,
    host_control_environment,
    load_edge_runtime_config,
    load_edge_runtime_policy,
    parse_deployment_environment,
    read_stable_bounded_file,
    remove_acl,
    resolve_gateway_container,
    resolve_host_control_executable,
    resolve_release_pointer,
    validate_host_control_environment,
    validate_release,
    validate_root_controlled_directory,
    verify_acl,
)

ROOT = Path(__file__).resolve().parents[3]
POLICY_PATH = ROOT / "deploy/runtime-policy.json"


@pytest.fixture(autouse=True)
def isolated_host_coordination(monkeypatch: pytest.MonkeyPatch) -> None:
    """进程内命令替身不访问宿主协调文件；真实锁由 Linux 隔离验收覆盖。"""

    monkeypatch.setattr(runtime, "host_mutation_lock", nullcontext)


def test_mss_clamp_lifecycle_preserves_other_subnets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """独立入口与正式实例共用规范规则；重复安装和回收不改写其他子网。"""

    network = ipaddress.IPv4Network("172.29.44.0/24")
    other = expected_mss_clamp_rule(ipaddress.IPv4Network("172.29.45.0/24"))
    own = expected_mss_clamp_rule(network)
    before = (other, "-A FORWARD -j ACCEPT")
    after = (other, own, "-A FORWARD -j ACCEPT")
    current: tuple[str, ...] = before
    following: tuple[str, ...] = after
    payloads: list[str] = []
    control_path = (Path("/usr/sbin"), Path("/usr/bin"))

    def snapshot(path: tuple[Path, ...]) -> tuple[str, ...]:
        assert path == control_path
        return current

    def restore(
        arguments: tuple[str, ...], *, control_path: tuple[Path, ...], input_text: str,
    ) -> subprocess.CompletedProcess[str]:
        nonlocal current
        assert arguments == ("iptables-restore", "--wait", "5", "--noflush")
        assert control_path == (Path("/usr/sbin"), Path("/usr/bin"))
        payloads.append(input_text)
        current = following
        return _completed(arguments)

    monkeypatch.setattr(runtime, "_effective_user_id", lambda: 0)
    monkeypatch.setattr(runtime, "_iptables_mangle_snapshot", snapshot)
    monkeypatch.setattr(runtime, "_run", restore)
    runtime.configure_mss_clamp(network, control_path=control_path, action="apply")
    runtime.configure_mss_clamp(network, control_path=control_path, action="check")
    runtime.configure_mss_clamp(network, control_path=control_path, action="apply")
    assert len(payloads) == 1
    assert payloads[0] == "\n".join(("*mangle", own.replace("-A FORWARD", "-I FORWARD 2"), "COMMIT", ""))
    following = before
    runtime.configure_mss_clamp(network, control_path=control_path, action="remove")
    runtime.configure_mss_clamp(network, control_path=control_path, action="remove")
    assert payloads[1:] == ["\n".join(("*mangle", own.replace("-A ", "-D ", 1), "COMMIT", ""))]
    assert current == before


@pytest.mark.parametrize("action", ("apply", "check"))
@pytest.mark.parametrize("drift", ("duplicate", "preceding_unknown", "preceding_overlap"))
def test_mss_clamp_rejects_ambiguous_rules_before_mutation(
    monkeypatch: pytest.MonkeyPatch, action: Literal["apply", "check"], drift: str,
) -> None:
    """共有入口拒绝重复、被未知规则遮挡和重叠子网，不能先删改后报告。"""

    network = ipaddress.IPv4Network("172.29.44.0/24")
    own = expected_mss_clamp_rule(network)
    preceding = {
        "duplicate": own,
        "preceding_unknown": "-A FORWARD -j ACCEPT",
        "preceding_overlap": expected_mss_clamp_rule(ipaddress.IPv4Network("172.29.0.0/16")),
    }[drift]
    monkeypatch.setattr(runtime, "_effective_user_id", lambda: 0)
    monkeypatch.setattr(runtime, "_iptables_mangle_snapshot", lambda _path: (preceding, own))
    run = Mock()
    monkeypatch.setattr(runtime, "_run", run)
    with pytest.raises(EdgeSecurityError, match="MSS"):
        runtime.configure_mss_clamp(network, control_path=(Path("/usr/sbin"),), action=action)
    run.assert_not_called()


@pytest.mark.parametrize("drift", ("duplicate", "preceding_unknown", "preceding_overlap"))
def test_mss_clamp_removal_recovers_misplaced_rules_but_rejects_duplicates(
    monkeypatch: pytest.MonkeyPatch, drift: str,
) -> None:
    """错位不能阻止精确回收；前置未知或重叠规则仍完整保留，重复归属必须拒绝。"""

    network = ipaddress.IPv4Network("172.29.44.0/24")
    own = expected_mss_clamp_rule(network)
    preceding = {
        "duplicate": own,
        "preceding_unknown": "-A FORWARD -j ACCEPT",
        "preceding_overlap": expected_mss_clamp_rule(ipaddress.IPv4Network("172.29.0.0/16")),
    }[drift]
    snapshot = Mock(side_effect=((preceding, own), (preceding,)))
    monkeypatch.setattr(runtime, "_effective_user_id", lambda: 0)
    monkeypatch.setattr(runtime, "_iptables_mangle_snapshot", snapshot)
    run = Mock(return_value=_completed(("iptables-restore",)))
    monkeypatch.setattr(runtime, "_run", run)
    if drift == "duplicate":
        with pytest.raises(EdgeSecurityError, match="重复"):
            runtime.configure_mss_clamp(network, control_path=(Path("/usr/sbin"),), action="remove")
        run.assert_not_called()
    else:
        runtime.configure_mss_clamp(network, control_path=(Path("/usr/sbin"),), action="remove")
        run.assert_called_once_with(
            ("iptables-restore", "--wait", "5", "--noflush"), control_path=(Path("/usr/sbin"),),
            input_text="\n".join(("*mangle", own.replace("-A ", "-D ", 1), "COMMIT", "")),
        )


@pytest.mark.parametrize("action", ("apply", "remove"))
def test_mss_clamp_verifies_kernel_state_after_write(
    monkeypatch: pytest.MonkeyPatch, action: Literal["apply", "remove"],
) -> None:
    """命令退出成功但内核规则未达目标时，应用和回收均不能报告成功。"""

    network = ipaddress.IPv4Network("172.29.44.0/24")
    unchanged = () if action == "apply" else (expected_mss_clamp_rule(network),)
    monkeypatch.setattr(runtime, "_effective_user_id", lambda: 0)
    monkeypatch.setattr(runtime, "_iptables_mangle_snapshot", lambda _path: unchanged)
    run = Mock(return_value=_completed(("iptables-restore",)))
    monkeypatch.setattr(runtime, "_run", run)
    with pytest.raises(EdgeSecurityError, match="MSS"):
        runtime.configure_mss_clamp(network, control_path=(Path("/usr/sbin"),), action=action)
    run.assert_called_once()


def test_mss_clamp_checks_actual_state_and_root_before_writing(monkeypatch: pytest.MonkeyPatch) -> None:
    """只读检查不能把规则缺失当通过；非 root 写操作不能触及宿主。"""

    network = ipaddress.IPv4Network("172.29.44.0/24")
    snapshot = Mock(return_value=())
    monkeypatch.setattr(runtime, "_iptables_mangle_snapshot", snapshot)
    monkeypatch.setattr(runtime, "_effective_user_id", lambda: 1000)
    with pytest.raises(EdgeSecurityError, match="缺少"):
        runtime.configure_mss_clamp(network, control_path=(Path("/usr/sbin"),), action="check")
    snapshot.reset_mock()
    with pytest.raises(EdgeSecurityError, match="root"):
        runtime.configure_mss_clamp(network, control_path=(Path("/usr/sbin"),), action="apply")
    snapshot.assert_not_called()


def test_instance_acl_preserves_other_instances_and_rejects_preceding_bypass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """不同目标实例的 ACL/MSS 可共存，前置未知 ACCEPT 或重叠目标不可被忽略。"""

    base_policy, other_config = _load_config(tmp_path)
    other_policy = replace(base_policy, acl=replace(base_policy.acl, managed_chain="LYRAFLOCK_I_FEDCBA9876543210"))
    policy = replace(base_policy, acl=replace(base_policy.acl, managed_chain="LYRAFLOCK_I_0123456789ABCDEF"))
    config = replace(
        other_config,
        exposure=replace(other_config.exposure, bindings=((other_config.exposure.bindings[0][0], 19182),)),
        container_network=ipaddress.IPv4Network("172.29.44.0/24"),
    )
    other_jump = f"-A DOCKER-USER -j {other_policy.acl.managed_chain}"
    jump = f"-A DOCKER-USER -j {policy.acl.managed_chain}"
    snapshot = (
        f":{other_policy.acl.managed_chain} - [0:0]", f":{policy.acl.managed_chain} - [0:0]",
        other_jump, jump, "-A DOCKER-USER -j RETURN",
        *expected_acl_rules(other_policy, other_config), *expected_acl_rules(policy, config),
    )
    mangle = (
        expected_mss_clamp_rule(other_config.container_network), expected_mss_clamp_rule(config.container_network),
    )
    monkeypatch.setattr(runtime, "_iptables_snapshot", lambda _policy: snapshot)
    monkeypatch.setattr(runtime, "_iptables_mangle_snapshot", lambda _policy: mangle)
    verify_acl(policy, config)
    assert runtime._acl_insertion_index(snapshot, policy, config) == 1
    assert runtime.mss_clamp_insertion_index(mangle, config.container_network) == 1
    bypass = tuple("-A DOCKER-USER -j ACCEPT" if line == jump else line for line in snapshot)
    bypass = (*bypass, jump)
    monkeypatch.setattr(runtime, "_iptables_snapshot", lambda _policy: bypass)
    with pytest.raises(EdgeSecurityError, match="前存在"):
        verify_acl(policy, config)
    conflicting = replace(config, exposure=other_config.exposure)
    with pytest.raises(EdgeSecurityError, match="未证明安全"):
        runtime._acl_insertion_index(snapshot, policy, conflicting)


def test_instance_acl_publication_inserts_after_protected_rules_without_rewriting_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同批发布本实例新链与跳转；已有跳转前的未知链在写入前拒绝。"""

    base_policy, original = _load_config(tmp_path)
    other_policy = replace(base_policy, acl=replace(base_policy.acl, managed_chain="LYRAFLOCK_I_FEDCBA9876543210"))
    policy = replace(base_policy, acl=replace(base_policy.acl, managed_chain="LYRAFLOCK_I_ABCDEF0123456789"))
    config = replace(
        original,
        exposure=replace(original.exposure, bindings=((original.exposure.bindings[0][0], 19182),)),
        container_network=ipaddress.IPv4Network("172.29.44.0/24"),
    )
    other_jump = f"-A DOCKER-USER -j {other_policy.acl.managed_chain}"
    snapshot = (other_jump, "-A DOCKER-USER -j ACCEPT", *expected_acl_rules(other_policy, original))
    monkeypatch.setattr(runtime, "_iptables_snapshot", lambda _policy: snapshot)
    monkeypatch.setattr(
        runtime, "_iptables_mangle_snapshot", lambda _path: (expected_mss_clamp_rule(original.container_network),)
    )
    monkeypatch.setattr(runtime, "_effective_user_id", lambda: 0)
    monkeypatch.setattr(runtime, "verify_acl", lambda *_args: None)
    payloads: list[str] = []

    def run(
        arguments: list[str] | tuple[str, ...], *, input_text: str | None = None, **_kwargs: object,
    ) -> subprocess.CompletedProcess[str]:
        if input_text is not None:
            payloads.append(input_text)
        return subprocess.CompletedProcess(arguments, 1 if arguments[-1] == policy.acl.managed_chain else 0, "", "")

    monkeypatch.setattr(runtime, "_run", run)
    apply_acl(policy, config)
    assert len(payloads) == 1
    assert f"-N {policy.acl.managed_chain}\n" in payloads[0]
    assert f"-I DOCKER-USER 2 -j {policy.acl.managed_chain}\n" in payloads[0]
    assert "-I FORWARD 2 -s 172.29.44.0/24" in payloads[0]
    assert other_policy.acl.managed_chain not in payloads[0]
    assert str(original.container_network) not in payloads[0]
    monkeypatch.setattr(runtime, "_iptables_snapshot", lambda _policy: (
        other_jump, f"-A DOCKER-USER -j {policy.acl.managed_chain}",
    ))
    with pytest.raises(EdgeSecurityError, match="未证明安全"):
        apply_acl(policy, config)
    assert len(payloads) == 1


@pytest.mark.parametrize("drift", ("foreign_rule", "conditional_jump", "foreign_goto"))
def test_instance_acl_removal_rejects_unproven_rules_and_references_before_mutation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, drift: str,
) -> None:
    """回收前核验完整链和所有引用，未知内容不能先被清空再等待内核拒绝删链。"""

    base_policy, original = _load_config(tmp_path)
    policy = replace(base_policy, acl=replace(base_policy.acl, managed_chain="LYRAFLOCK_I_ABCDEF0123456789"))
    config = replace(
        original,
        exposure=replace(original.exposure, bindings=((original.exposure.bindings[0][0], 19182),)),
        container_network=ipaddress.IPv4Network("172.29.44.0/24"),
    )
    chain = policy.acl.managed_chain
    extra = {
        "foreign_rule": f"-A {chain} -j DROP",
        "conditional_jump": f"-A DOCKER-USER -s 192.0.2.1/32 -j {chain}",
        "foreign_goto": f"-A FORWARD -g {chain}",
    }[drift]
    snapshot = (
        f":{chain} - [0:0]", f"-A DOCKER-USER -j {chain}", *expected_acl_rules(policy, config), extra,
    )
    monkeypatch.setattr(runtime, "_effective_user_id", lambda: 0)
    monkeypatch.setattr(runtime, "_container_ids", lambda _policy, **_kwargs: ("gateway-id",))
    monkeypatch.setattr(
        runtime, "resolve_gateway_container", lambda *_args: ("gateway-id", {"State": {"Running": False}})
    )
    monkeypatch.setattr(runtime, "_iptables_snapshot", lambda _policy: snapshot)
    monkeypatch.setattr(
        runtime, "_iptables_mangle_snapshot", lambda _path: (expected_mss_clamp_rule(config.container_network),)
    )
    mutations: list[tuple[str, ...]] = []

    def run(arguments: list[str] | tuple[str, ...], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        if "-S" not in arguments:
            mutations.append(tuple(arguments))
        return _completed(arguments)

    monkeypatch.setattr(runtime, "_run", run)
    with pytest.raises(EdgeSecurityError):
        remove_acl(policy, config)
    assert mutations == []


def _observe_private_key_owner(
    monkeypatch: pytest.MonkeyPatch,
    config: EdgeRuntimeConfig,
    *,
    uid: int = RUNTIME_UID,
) -> None:
    """只投影容器检查持有的私钥路径属主；release 重载后的文件元数据保持真实。"""

    original_stat = Path.stat

    def metadata(path: Path, *, follow_symlinks: bool = True) -> os.stat_result:
        status = original_stat(path, follow_symlinks=follow_symlinks)
        if path is not config.private_key_host_file:
            return status
        values = list(status)
        values[stat.ST_UID] = uid
        fields = {name: getattr(status, name) for name in dir(status) if name.startswith("st_")}
        fields["st_uid"] = uid
        return os.stat_result(values, fields)

    monkeypatch.setattr(Path, "stat", metadata)


def _completed(
    arguments: list[str] | tuple[str, ...],
    *,
    returncode: int = 0,
    stdout: str = "",
) -> subprocess.CompletedProcess[str]:
    """构造不启动外部进程的文本 CompletedProcess。

    参数:
        arguments（list[str] | tuple[str, ...]）表示合成命令参数。
        returncode（int）表示合成退出码。
        stdout（str）表示合成标准输出。

    返回:
        subprocess.CompletedProcess[str]: 可供运行时边界消费的结果。
    """

    return subprocess.CompletedProcess(arguments, returncode, stdout, "")


def _posix_metadata(mode: int, *, uid: int = 0, gid: int = 0, nlink: int = 1) -> os.stat_result:
    """构造只包含宿主信任验证所需字段的 POSIX 元数据。"""

    return os.stat_result((mode, 1, 1, nlink, uid, gid, 0, 0, 0, 0))


def _install_posix_host_filesystem(
    monkeypatch: pytest.MonkeyPatch,
    *,
    entries: dict[str, os.stat_result],
    links: dict[str, str],
) -> None:
    """把合成 no-follow 元数据与链接目标装入宿主解析边界。

    参数:
        monkeypatch（pytest.MonkeyPatch）表示 pytest 提供的属性替换器。
        entries（dict[str, os.stat_result]）表示按规范绝对路径索引的 no-follow 元数据。
        links（dict[str, str]）表示按链接路径索引的原始 readlink 文本。
    """

    def metadata(path: str) -> os.stat_result:
        try:
            return entries[path]
        except KeyError:
            raise FileNotFoundError(path) from None

    monkeypatch.setattr(runtime, "_POSIX_HOST", True)
    monkeypatch.setattr("scripts.operations.edge_security.runtime.os.lstat", metadata)
    monkeypatch.setattr(
        "scripts.operations.edge_security.runtime.os.readlink",
        lambda path: links[path],
    )


def _record_command(
    commands: list[tuple[str, ...]],
    arguments: list[str] | tuple[str, ...],
) -> subprocess.CompletedProcess[str]:
    """记录命令并返回成功结果。

    参数:
        commands（list[tuple[str, ...]]）表示调用方持有的命令记录。
        arguments（list[str] | tuple[str, ...]）表示当前命令参数。

    返回:
        subprocess.CompletedProcess[str]: 合成成功结果。
    """

    commands.append(tuple(arguments))
    return _completed(arguments)


def _write_release(
    tmp_path: Path,
    *,
    source_cidrs: str = "198.51.100.44/32",
    destination_ipv4: str = "192.0.2.52",
    destination_port: str = "19181",
) -> Path:
    """写入最小、闭合且不含 Secret 的边缘 release。

    参数:
        tmp_path（Path）表示 pytest 独占目录。
        source_cidrs（str）表示网关允许的来源 CIDR 文本。
        destination_ipv4（str）表示正式宿主绑定地址文本。
        destination_port（str）表示正式端口文本。

    返回:
        Path: 绝对 release 根目录。
    """

    release = tmp_path / "release"
    target_layout = DeploymentReleaseLayout(release)
    deploy = target_layout.deployment_directory
    deploy.mkdir(parents=True)
    (deploy / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
    target_layout.production_compose_override.write_text(
        "networks: {}\n",
        encoding="utf-8",
    )
    target_layout.knowledge_compose.write_text('{"services": {}}\n', encoding="utf-8")
    topology_spec = deployment_release_input_specs_by_digest_key()["runtime_topology_digest"]
    target_topology = release / topology_spec.relative_path
    target_topology.parent.mkdir(parents=True, exist_ok=True)
    target_topology.write_text(
        (ROOT / topology_spec.relative_path).read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    release_identity_spec = deployment_release_input_specs_by_digest_key()["release_identity_digest"]
    target_release_identity = release / release_identity_spec.relative_path
    target_release_identity.parent.mkdir(parents=True, exist_ok=True)
    target_release_identity.write_text(
        (ROOT / release_identity_spec.relative_path).read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    certificate = deploy / ".edge-tls/server.crt"
    private_key = deploy / ".edge-tls/server.key"
    certificate.parent.mkdir()
    certificate.write_text("certificate", encoding="utf-8")
    private_key.write_text("private-key", encoding="utf-8")
    os.chmod(certificate, 0o444)
    os.chmod(private_key, 0o400)
    values = {
        "APP_COMPOSE_PROJECT_NAME": "itsa-test",
        "EDGE_ALLOWED_SOURCE_CIDRS": source_cidrs,
        "APP_PUBLIC_BINDINGS": json.dumps([{"bind_ipv4": destination_ipv4,
                                          "port": int(destination_port) if destination_port.isdecimal()
                                          and str(int(destination_port)) == destination_port else destination_port}]),
        "EDGE_TLS_SERVER_CERT_HOST_FILE": ".edge-tls/server.crt",
        "EDGE_TLS_SERVER_KEY_HOST_FILE": ".edge-tls/server.key",
    }
    target_layout.resolved_environment.write_text(
        "".join(f"{name}='{value}'\n" for name, value in values.items()),
        encoding="utf-8",
        newline="\n",
    )
    return release


def _load_config(tmp_path: Path) -> tuple[EdgeRuntimePolicy, EdgeRuntimeConfig]:
    """加载测试策略和一份有效 release 配置。

    参数:
        tmp_path（Path）表示 pytest 独占目录。

    返回:
        tuple[EdgeRuntimePolicy, EdgeRuntimeConfig]: 策略与运行配置。
    """

    policy = load_edge_runtime_policy(POLICY_PATH)
    release = _write_release(tmp_path)
    return policy, load_edge_runtime_config(policy, release)


def test_installed_edge_runtime_remains_standalone(tmp_path: Path) -> None:
    """复制后的宿主入口在无仓库、无 site-packages 环境仍可启动，阻止反向运行依赖。"""
    installed = tmp_path / "edge-runtime.py"
    installed.write_bytes(Path(runtime.__file__).read_bytes())
    # -I 不继承 PYTHONIOENCODING；显式固定两端编码，避免 Windows 中文帮助依赖父进程 locale。
    completed = subprocess.run([sys.executable, "-I", "-S", "-X", "utf8", "-B", str(installed), "--help"],
                               capture_output=True, text=True, encoding="utf-8", cwd=tmp_path, check=False, timeout=10)
    assert completed.returncode == 0, completed.stderr
    assert "usage:" in completed.stdout


def test_multiple_bindings_and_sources_preserve_exact_pairs_and_acl_isolation(tmp_path: Path) -> None:
    """同 IP 异端口及异 IP 同端口只生成登记对，每对包含共同白名单和末尾拒绝。"""
    policy, single = _load_config(tmp_path)
    policy = replace(policy, acl=replace(policy.acl, managed_chain="LYRAFLOCK_I_FEDCBA9876543210"))
    exposure = runtime.ProductionEdgeExposure.parse(
        public_bindings='[{"bind_ipv4":"192.0.2.52","port":19181},'
                        '{"bind_ipv4":"192.0.2.52","port":19182},'
                        '{"bind_ipv4":"192.0.2.53","port":19182}]',
        source_cidr="198.51.100.44/32 198.51.100.45/32",
    )
    config = replace(single, exposure=exposure)
    rules = expected_acl_rules(policy, config)
    assert len(rules) == 10
    assert sum(rule.endswith("-j ACCEPT") for rule in rules) == 6
    assert sum(rule.endswith("-j DROP") for rule in rules) == 3
    assert not any("--ctorigdst 192.0.2.53 --ctorigdstport 19181" in rule for rule in rules)
    other_policy = replace(policy, acl=replace(policy.acl, managed_chain="LYRAFLOCK_I_0123456789ABCDEF"))
    other = replace(single, exposure=runtime.ProductionEdgeExposure.parse(
        public_bindings='[{"bind_ipv4":"192.0.2.54","port":19181}]', source_cidr="198.51.100.44/32"))
    assert runtime._safe_preceding_acl_chain(policy.acl.managed_chain, rules, other_policy, other)
    assert not runtime._safe_preceding_acl_chain(policy.acl.managed_chain, rules, other_policy, config)


def test_registered_host_source_is_allowed_only_for_exact_listening_endpoint(tmp_path: Path) -> None:
    """本机与远端来源共用显式白名单，来源等于监听地址不扩大目标或其他来源的权限。"""
    policy = load_edge_runtime_policy(POLICY_PATH)
    release = _write_release(tmp_path, source_cidrs="198.51.100.44/32 192.0.2.52/32")
    config = load_edge_runtime_config(policy, release)
    rules = expected_acl_rules(policy, config)
    match = "-p tcp -m conntrack --ctorigdst 192.0.2.52 --ctorigdstport 19181 --ctdir ORIGINAL"
    assert rules == (
        f"-A {policy.acl.managed_chain} -s 198.51.100.44/32 {match} -j ACCEPT",
        f"-A {policy.acl.managed_chain} -s 192.0.2.52/32 {match} -j ACCEPT",
        f"-A {policy.acl.managed_chain} {match} -j DROP",
        f"-A {policy.acl.managed_chain} -j RETURN",
    )


@pytest.mark.parametrize("bindings", [
    '[]', '[{"bind_ipv4":"0.0.0.0","port":19181}]',
    '[{"bind_ipv4":"192.0.2.52","port":19181},{"bind_ipv4":"192.0.2.52","port":19181}]',
    '[{"bind_ipv4":"192.0.2.52","port":true}]', '[{"bind_ipv4":"::1","port":19181}]',
])
def test_invalid_multiple_bindings_fail_closed(bindings: str) -> None:
    """通配、重复、IPv6 和非整数端口不能扩大监听范围。"""
    with pytest.raises(ProductionEdgeExposureError):
        runtime.ProductionEdgeExposure.parse(public_bindings=bindings, source_cidr="198.51.100.44/32")


def _gateway_inspect(
    config: EdgeRuntimeConfig,
    policy: EdgeRuntimePolicy,
    *,
    running: bool,
) -> dict[str, object]:
    """构造与当前 release 精确对应的 gateway inspect。

    参数:
        config（EdgeRuntimeConfig）表示当前 release 配置。
        policy（EdgeRuntimePolicy）表示 TLS 容器路径真源。
        running（bool）表示合成容器运行状态。

    返回:
        dict[str, object]: Docker inspect 合成对象。
    """

    return {
        "Config": {
            "User": f"{RUNTIME_UID}:{RUNTIME_GID}",
            "Labels": {
                "com.docker.compose.project": config.project_name,
                "com.docker.compose.service": config.gateway_service,
                "com.docker.compose.project.working_dir": str(config.compose_file.parent),
                "com.docker.compose.project.config_files": ",".join(
                    str(path) for path in config.compose_files
                ),
            },
        },
        "HostConfig": {
            "RestartPolicy": {"Name": "no"},
            "PortBindings": {
                f"{config.gateway_container_port}/tcp": [
                    {
                        "HostIp": str(config.exposure.bindings[0][0]),
                        "HostPort": str(config.exposure.bindings[0][1]),
                    }
                ]
            },
        },
        "Mounts": [
            {
                "Destination": policy.tls.certificate_container_path,
                "Source": str(config.certificate_host_file),
                "RW": False,
            },
            {
                "Destination": policy.tls.private_key_container_path,
                "Source": str(config.private_key_host_file),
                "RW": False,
            },
        ],
        "State": {"Running": running},
    }


def test_policy_release_and_acl_rules_are_closed_and_exact(tmp_path: Path) -> None:
    """有效策略必须生成唯一来源、精确原目标和最终 RETURN 的稳定规则。"""

    policy, config = _load_config(tmp_path)

    assert config.project_name == "itsa-test"
    assert config.compose_files == (
        config.release_root / policy.compose.compose_file,
        config.release_root / policy.compose.knowledge_query_file,
        config.release_root / policy.compose.production_override_file,
    )
    topology = json.loads(
        (ROOT / policy.compose.topology_file).read_text(encoding="utf-8")
    )
    expected_container_network = ipaddress.ip_network(
        topology["network"]["subnet"],
        strict=True,
    )
    assert str(config.exposure.source_networks[0]) == "198.51.100.44/32"
    assert config.container_network == expected_container_network
    assert config.exposure.bindings[0][1] == 19181
    assert expected_acl_rules(policy, config) == (
        "-A LYRAFLOCK_AI_EDGE -s 198.51.100.44/32 -p tcp -m conntrack "
        "--ctorigdst 192.0.2.52 --ctorigdstport 19181 --ctdir ORIGINAL -j ACCEPT",
        "-A LYRAFLOCK_AI_EDGE -p tcp -m conntrack "
        "--ctorigdst 192.0.2.52 --ctorigdstport 19181 --ctdir ORIGINAL -j DROP",
        "-A LYRAFLOCK_AI_EDGE -j RETURN",
    )
    assert expected_mss_clamp_rule(config.container_network) == (
        f"-A FORWARD -s {expected_container_network} -p tcp -m tcp "
        "--tcp-flags SYN,RST SYN -j TCPMSS --clamp-mss-to-pmtu"
    )
    validate_release(policy, config.release_root)


def test_release_validation_requires_every_policy_declared_compose_file(
    tmp_path: Path,
) -> None:
    """边缘验收必须读取策略投影出的完整 Compose 文件序列。"""

    policy, config = _load_config(tmp_path)
    config.compose_files[-1].unlink()

    with pytest.raises(EdgeSecurityError, match="Compose 文件不可读取"):
        validate_release(policy, config.release_root)


@pytest.mark.parametrize(
    ("driver", "subnet"),
    (
        ("overlay", "192.0.2.0/24"),
        ("bridge", "2001:db8::/64"),
        ("bridge", "192.0.2.1/24"),
    ),
)
def test_runtime_topology_requires_canonical_ipv4_bridge_network(
    tmp_path: Path,
    driver: str,
    subnet: str,
) -> None:
    """MSS 真源必须是正式拓扑中的规范 IPv4 bridge 子网。

    参数:
        tmp_path（Path）表示 pytest 独占 release 目录。
        driver（str）表示注入的 Docker 网络驱动。
        subnet（str）表示注入的容器子网。
    """

    policy = load_edge_runtime_policy(POLICY_PATH)
    release = _write_release(tmp_path)
    topology_path = release / policy.compose.topology_file
    topology = json.loads(topology_path.read_text(encoding="utf-8"))
    topology["network"].update(driver=driver, subnet=subnet)
    topology_path.write_text(json.dumps(topology), encoding="utf-8")

    with pytest.raises(EdgeSecurityError, match="拓扑"):
        load_edge_runtime_config(policy, release)


def _tls_requirements() -> tuple[TlsFileRequirement, ...]:
    """把权威 TLS 绑定投影为边缘运行时只读要求。

    返回:
        tuple[TlsFileRequirement, ...]: 与中央绑定顺序和权限字段一致的测试要求。
    """

    return tuple(
        TlsFileRequirement(
            role=binding.role,
            host_environment_name=binding.host_environment_name,
            container_path=binding.container_path,
            host_mode=binding.host_mode,
            requires_gateway_user_owner=binding.requires_gateway_user_owner,
            max_bytes=binding.max_bytes,
        )
        for binding in DEPLOYMENT_TLS_BINDINGS
    )


@pytest.mark.parametrize(
    "changed_environment_name",
    tuple(binding.host_environment_name for binding in DEPLOYMENT_TLS_BINDINGS),
)
def test_tls_file_modes_reject_any_central_binding_drift(
    changed_environment_name: str,
) -> None:
    """任一 TLS 文件权限偏离中央绑定都必须失败关闭。"""

    requirements = _tls_requirements()
    actual = {requirement.host_environment_name: requirement.host_mode for requirement in requirements}
    actual[changed_environment_name] ^= 0o004

    with pytest.raises(EdgeSecurityError):
        _validate_tls_file_modes(
            actual_modes=actual,
            requirements=requirements,
        )


def test_tls_file_modes_accept_central_runtime_contract() -> None:
    """边缘运行时必须直接接受中央 TLS 绑定投影。"""

    requirements = _tls_requirements()
    _validate_tls_file_modes(
        actual_modes={requirement.host_environment_name: requirement.host_mode for requirement in requirements},
        requirements=requirements,
    )


def test_local_bind_primitive_only_binds_and_closes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """本地端点原语只能短暂 bind，不得建立连接或监听。

    参数:
        monkeypatch（pytest.MonkeyPatch）表示替换 raw socket 构造器的测试夹具。
    """

    candidate = Mock()
    socket_factory = Mock(return_value=candidate)
    monkeypatch.setattr(socket, "socket", socket_factory)
    address = ipaddress.IPv4Address("192.0.2.52")

    local_bind.assert_tcp_endpoint_bindable(address, 19_181)

    socket_factory.assert_called_once_with(
        socket.AF_INET,
        socket.SOCK_STREAM,
    )
    candidate.bind.assert_called_once_with((str(address), 19_181))
    candidate.close.assert_called_once_with()
    assert not candidate.connect.called
    assert not candidate.listen.called


def test_local_bind_primitive_closes_and_sanitizes_bind_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """本地 bind 失败必须关闭 socket 且不透传底层地址信息。

    参数:
        monkeypatch（pytest.MonkeyPatch）表示替换 raw socket 构造器的测试夹具。
    """

    candidate = Mock()
    candidate.bind.side_effect = OSError("synthetic private endpoint")
    monkeypatch.setattr(socket, "socket", Mock(return_value=candidate))

    with pytest.raises(local_bind.LocalEndpointBindError) as captured:
        local_bind.assert_tcp_endpoint_bindable(
            ipaddress.IPv4Address("192.0.2.52"),
            19_181,
        )

    candidate.close.assert_called_once_with()
    assert "synthetic" not in str(captured.value)


@pytest.mark.parametrize(
    ("source", "target", "port", "expected_field"),
    (
        (
            "198.51.100.44/32 198.51.100.44/32",
            "192.0.2.52",
            "19181",
            ProductionEdgeExposureField.SOURCE_CIDR,
        ),
        (
            "198.51.100.0/24",
            "192.0.2.52",
            "19181",
            ProductionEdgeExposureField.SOURCE_CIDR,
        ),
        (
            "127.0.0.1/32",
            "192.0.2.52",
            "19181",
            ProductionEdgeExposureField.SOURCE_CIDR,
        ),
        (
            "198.51.100.44/32",
            "0.0.0.0",
            "19181",
            ProductionEdgeExposureField.DESTINATION_IPV4,
        ),
        (
            "198.51.100.44/32",
            "not-an-ipv4",
            "19181",
            ProductionEdgeExposureField.DESTINATION_IPV4,
        ),
        (
            "198.51.100.44/32",
            "192.0.2.52",
            "019181",
            ProductionEdgeExposureField.BINDINGS,
        ),
        (
            "198.51.100.44/32",
            "192.0.2.52",
            "70000",
            ProductionEdgeExposureField.DESTINATION_PORT,
        ),
        (
            "not-a-cidr",
            "192.0.2.52",
            "19181",
            ProductionEdgeExposureField.SOURCE_CIDR,
        ),
    ),
)
def test_release_rejects_non_exact_source_target_and_port(
    tmp_path: Path,
    source: str,
    target: str,
    port: str,
    expected_field: ProductionEdgeExposureField,
) -> None:
    """重复来源、网段、回环来源、通配目标和非规范端口都必须失败。

    参数:
        tmp_path（Path）表示 pytest 独占目录。
        source（str）表示单一缺陷来源文本。
        target（str）表示单一缺陷目标文本。
        port（str）表示单一缺陷端口文本。
        expected_field（ProductionEdgeExposureField）表示应承担该缺陷的边缘输入职责。
    """

    policy = load_edge_runtime_policy(POLICY_PATH)
    release = _write_release(
        tmp_path,
        source_cidrs=source,
        destination_ipv4=target,
        destination_port=port,
    )
    with pytest.raises(ProductionEdgeExposureError) as captured:
        load_edge_runtime_config(policy, release)

    assert captured.value.field is expected_field
    assert captured.value.reason
    assert captured.value.remediation


@pytest.mark.parametrize(
    "content",
    (
        "DUP='one'\nDUP='two'\n",
        "lower='value'\n",
        "BROKEN='value\n",
        "BAD='control\x01'\n",
    ),
)
def test_environment_parser_rejects_execution_ambiguity(
    tmp_path: Path,
    content: str,
) -> None:
    """重复键、非法名称、不闭合引号和控制字符不得进入运行配置。

    参数:
        tmp_path（Path）表示 pytest 独占目录。
        content（str）表示只含一种语法缺陷的 env 内容。
    """

    path = tmp_path / ".env"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(EdgeSecurityError):
        parse_deployment_environment(path)


def test_environment_parser_ignores_comments_and_blank_lines(
    tmp_path: Path,
) -> None:
    """部署 env 应忽略说明行和空行，同时保留合法的引号内空格。

    参数:
        tmp_path（Path）表示 pytest 独占目录。
    """

    path = tmp_path / ".env"
    path.write_text(
        "\n# deployment note\nPLAIN=value\nQUOTED='two words'\n",
        encoding="utf-8",
    )

    assert parse_deployment_environment(path) == {
        "PLAIN": "value",
        "QUOTED": "two words",
    }


def test_verify_acl_requires_first_unique_jump_and_exact_managed_rules(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """DOCKER-USER 非首跳、重复跳转或受管规则漂移均必须拒绝。

    参数:
        tmp_path（Path）表示 pytest 独占 release 目录。
        monkeypatch（pytest.MonkeyPatch）表示隔离内核规则快照。
    """

    policy, config = _load_config(tmp_path)
    jump = "-A DOCKER-USER -j LYRAFLOCK_AI_EDGE"
    valid = (
        ":DOCKER-USER - [0:0]",
        ":LYRAFLOCK_AI_EDGE - [0:0]",
        jump,
        *expected_acl_rules(policy, config),
    )
    monkeypatch.setattr(runtime, "_iptables_snapshot", lambda policy: valid)
    monkeypatch.setattr(
        runtime,
        "_iptables_mangle_snapshot",
        lambda policy: (
            ":FORWARD ACCEPT [0:0]",
            expected_mss_clamp_rule(config.container_network),
        ),
    )
    verify_acl(policy, config)

    for invalid in (
        (
            ":DOCKER-USER - [0:0]",
            ":LYRAFLOCK_AI_EDGE - [0:0]",
            "-A DOCKER-USER -j RETURN",
            jump,
            *expected_acl_rules(policy, config),
        ),
        (*valid, jump),
        (*valid[:-1],),
    ):
        monkeypatch.setattr(runtime, "_iptables_snapshot", lambda policy, value=invalid: value)
        with pytest.raises(EdgeSecurityError):
            verify_acl(policy, config)

    monkeypatch.setattr(runtime, "_iptables_snapshot", lambda policy: valid)
    for invalid_mangle in (
        (),
        (
            ":FORWARD ACCEPT [0:0]",
            "-A FORWARD -j RETURN",
            expected_mss_clamp_rule(config.container_network),
        ),
        (
            ":FORWARD ACCEPT [0:0]",
            expected_mss_clamp_rule(config.container_network),
            expected_mss_clamp_rule(config.container_network),
        ),
    ):
        monkeypatch.setattr(
            runtime,
            "_iptables_mangle_snapshot",
            lambda policy, value=invalid_mangle: value,
        )
        with pytest.raises(EdgeSecurityError, match="MSS"):
            verify_acl(policy, config)


def test_apply_acl_creates_chain_installs_first_jump_and_rechecks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """首次应用必须创建链、原子提交首跳并在成功前调用完整复核。

    参数:
        tmp_path（Path）表示 pytest 独占 release 目录。
        monkeypatch（pytest.MonkeyPatch）表示隔离 root、iptables 和复核调用。
    """

    policy, config = _load_config(tmp_path)
    calls: list[tuple[tuple[str, ...], str | None, bool]] = []

    def fake_run(
        arguments: list[str] | tuple[str, ...],
        *,
        control_path: object,
        input_text: str | None = None,
        check: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        """记录 ACL 命令并模拟链尚未存在。

        参数:
            arguments（list[str] | tuple[str, ...]）表示命令参数。
            control_path（object）表示本测试不读取的策略 PATH。
            input_text（str | None）表示 restore 输入。
            check（bool）表示调用方失败策略。

        返回:
            subprocess.CompletedProcess[str]: 合成命令结果。
        """

        normalized = tuple(arguments)
        calls.append((normalized, input_text, check))
        if normalized[-2:] == ("-S", "LYRAFLOCK_AI_EDGE"):
            return _completed(normalized, returncode=1)
        return _completed(normalized)

    verified: list[bool] = []
    monkeypatch.setattr(runtime, "_effective_user_id", lambda: 0)
    monkeypatch.setattr(runtime, "_run", fake_run)
    monkeypatch.setattr(runtime, "_iptables_snapshot", lambda policy: ())
    monkeypatch.setattr(runtime, "_iptables_mangle_snapshot", lambda policy: ())
    monkeypatch.setattr(runtime, "verify_acl", lambda policy, config: verified.append(True))

    apply_acl(policy, config)

    assert any("-N LYRAFLOCK_AI_EDGE\n" in (call[1] or "") for call in calls)
    restore = next(call for call in calls if call[0][0] == "iptables-restore")
    assert restore[1] is not None
    assert "-I DOCKER-USER 1 -j LYRAFLOCK_AI_EDGE" in restore[1]
    assert "--ctdir ORIGINAL" in restore[1]
    assert "*mangle" in restore[1]
    assert (
        f"-I FORWARD 1 -s {config.container_network} -p tcp -m tcp "
        "--tcp-flags SYN,RST SYN -j TCPMSS --clamp-mss-to-pmtu"
    ) in restore[1]
    assert verified == [True]


def test_apply_acl_rejects_non_root_missing_system_chain_and_duplicate_jump(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """非 root、缺失 DOCKER-USER 或重复跳转必须在规则提交前失败。

    参数:
        tmp_path（Path）表示 pytest 独占 release 目录。
        monkeypatch（pytest.MonkeyPatch）表示隔离宿主身份与命令结果。
    """

    policy, config = _load_config(tmp_path)
    monkeypatch.setattr(runtime, "_effective_user_id", lambda: 1000)
    with pytest.raises(EdgeSecurityError, match="root"):
        apply_acl(policy, config)

    monkeypatch.setattr(runtime, "_effective_user_id", lambda: 0)
    monkeypatch.setattr(
        runtime,
        "_run",
        lambda arguments, **kwargs: _completed(arguments, returncode=1),
    )
    with pytest.raises(EdgeSecurityError, match="DOCKER-USER"):
        apply_acl(policy, config)

    def chain_exists(
        arguments: list[str] | tuple[str, ...],
        **kwargs: object,
    ) -> subprocess.CompletedProcess[str]:
        """模拟系统链与受管链均存在。

        参数:
            arguments（list[str] | tuple[str, ...]）表示命令参数。
            kwargs（object）表示未使用的运行选项。

        返回:
            subprocess.CompletedProcess[str]: 成功结果。
        """

        return _completed(arguments)

    monkeypatch.setattr(runtime, "_run", chain_exists)
    monkeypatch.setattr(
        runtime,
        "_iptables_snapshot",
        lambda policy: (
            "-A DOCKER-USER -j LYRAFLOCK_AI_EDGE",
            "-A DOCKER-USER -j LYRAFLOCK_AI_EDGE",
        ),
    )
    with pytest.raises(EdgeSecurityError, match="重复"):
        apply_acl(policy, config)


def test_apply_acl_adopts_existing_first_mss_rule_without_duplicate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """重启恢复时已有首条 MSS 规则应保持幂等，不重复写入 mangle 表。

    参数:
        tmp_path（Path）表示 pytest 独占 release 目录。
        monkeypatch（pytest.MonkeyPatch）表示隔离 root 与 iptables。
    """

    policy, config = _load_config(tmp_path)
    restore_inputs: list[str] = []

    def fake_run(
        arguments: list[str] | tuple[str, ...],
        *,
        control_path: object,
        input_text: str | None = None,
        check: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        """记录 restore 输入并模拟已有 filter 链。

        参数:
            arguments（list[str] | tuple[str, ...]）表示命令参数。
            control_path（object）表示本测试不读取的策略 PATH。
            input_text（str | None）表示可选 restore 输入。
            check（bool）表示调用方失败策略。

        返回:
            subprocess.CompletedProcess[str]: 合成成功结果。
        """

        if input_text is not None:
            restore_inputs.append(input_text)
        return _completed(arguments)

    monkeypatch.setattr(runtime, "_effective_user_id", lambda: 0)
    monkeypatch.setattr(runtime, "_run", fake_run)
    monkeypatch.setattr(
        runtime,
        "_iptables_snapshot",
        lambda policy: ("-A DOCKER-USER -j LYRAFLOCK_AI_EDGE",),
    )
    monkeypatch.setattr(
        runtime,
        "_iptables_mangle_snapshot",
        lambda policy: (
            expected_mss_clamp_rule(config.container_network),
            "-A FORWARD -j RETURN",
        ),
    )
    monkeypatch.setattr(runtime, "verify_acl", lambda policy, config: None)

    apply_acl(policy, config)

    assert len(restore_inputs) == 1
    assert "*filter" in restore_inputs[0]
    assert "*mangle" not in restore_inputs[0]


@pytest.mark.parametrize(
    "mangle_rules",
    (
        (
            "-A FORWARD -j RETURN",
            "{expected}",
        ),
        (
            "{expected}",
            "{expected}",
        ),
    ),
)
def test_apply_acl_rejects_nonfirst_or_duplicate_mss_rule(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mangle_rules: tuple[str, ...],
) -> None:
    """单例策略的 MSS 规则非首条或重复时必须在 restore 前失败关闭。

    参数:
        tmp_path（Path）表示 pytest 独占 release 目录。
        monkeypatch（pytest.MonkeyPatch）表示隔离 root 与 iptables。
        mangle_rules（tuple[str, ...]）表示待注入的 mangle FORWARD 规则。
    """

    policy, config = _load_config(tmp_path)
    expected = expected_mss_clamp_rule(config.container_network)
    normalized = tuple(rule.format(expected=expected) for rule in mangle_rules)
    monkeypatch.setattr(runtime, "_effective_user_id", lambda: 0)
    monkeypatch.setattr(
        runtime,
        "_run",
        lambda arguments, **kwargs: _completed(arguments),
    )
    monkeypatch.setattr(
        runtime,
        "_iptables_snapshot",
        lambda policy: ("-A DOCKER-USER -j LYRAFLOCK_AI_EDGE",),
    )
    monkeypatch.setattr(
        runtime,
        "_iptables_mangle_snapshot",
        lambda policy: normalized,
    )

    with pytest.raises(EdgeSecurityError, match="MSS"):
        apply_acl(policy, config)


def test_gateway_container_identity_and_lifecycle_are_systemd_owned(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """gateway 只有在 ACL/backend 合格且 Docker restart=no 时才可被 attach 启动。

    参数:
        tmp_path（Path）表示 pytest 独占 release 目录。
        monkeypatch（pytest.MonkeyPatch）表示隔离 Docker 和 ACL。
    """

    policy, config = _load_config(tmp_path)
    _observe_private_key_owner(monkeypatch, config)
    stopped = _gateway_inspect(config, policy, running=False)
    running = _gateway_inspect(config, policy, running=True)
    commands: list[tuple[str, ...]] = []
    monkeypatch.setattr(runtime, "_container_ids", lambda policy, **kwargs: ("gateway-id",))
    monkeypatch.setattr(runtime, "_inspect_container", lambda policy, identifier: stopped)
    monkeypatch.setattr(runtime, "verify_acl", lambda policy, config: None)
    monkeypatch.setattr(runtime, "_verify_backend_healthy", lambda policy, config: None)
    monkeypatch.setattr(
        runtime,
        "_run",
        lambda arguments, **kwargs: _record_command(commands, arguments),
    )

    identifier, _ = resolve_gateway_container(policy, config)
    assert identifier == "gateway-id"
    gateway_start(policy, config)
    assert commands == [("docker", "start", "--attach", "gateway-id")]

    monkeypatch.setattr(runtime, "_inspect_container", lambda policy, identifier: running)
    gateway_check(policy, config)
    gateway_stop(policy, config)
    assert commands[-1] == ("docker", "stop", "--timeout", "15", "gateway-id")
    with pytest.raises(EdgeSecurityError, match="生命周期所有者"):
        gateway_start(policy, config)


def test_gateway_wait_ready_rechecks_until_container_is_running(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """systemd 启动后检查必须容忍短暂 attach 竞态但仍在固定窗口失败关闭。

    参数:
        tmp_path（Path）表示 pytest 独占 release 目录。
        monkeypatch（pytest.MonkeyPatch）表示隔离 ACL、backend、Docker 和等待。
    """

    policy, config = _load_config(tmp_path)
    stopped = _gateway_inspect(config, policy, running=False)
    running = _gateway_inspect(config, policy, running=True)
    inspections = iter((stopped, running))
    sleeps: list[float] = []
    monkeypatch.setattr(runtime, "verify_acl", lambda policy, config: None)
    monkeypatch.setattr(runtime, "_verify_backend_healthy", lambda policy, config: None)
    monkeypatch.setattr(
        runtime,
        "resolve_gateway_container",
        lambda policy, config: ("gateway-id", next(inspections)),
    )
    monkeypatch.setattr(
        "scripts.operations.edge_security.runtime.time.sleep",
        lambda seconds: sleeps.append(seconds),
    )

    gateway_wait_ready(policy, config)

    assert sleeps == [1.0]


@pytest.mark.parametrize(
    "mutation",
    (
        lambda inspect: inspect["HostConfig"]["RestartPolicy"].update(Name="always"),
        lambda inspect: inspect["HostConfig"]["PortBindings"].clear(),
        lambda inspect: inspect["Mounts"][0].update(RW=True),
        lambda inspect: inspect["Config"]["Labels"].update(**{"com.docker.compose.project": "other"}),
        lambda inspect: inspect["Config"].update(User="0:0"),
        lambda inspect: inspect["Config"].update(User=None),
        lambda inspect: inspect["Config"].update(User="2147483648:1"),
    ),
)
def test_gateway_container_rejects_user_restart_port_mount_and_label_drift(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mutation: object,
) -> None:
    """root 用户、自动重启、端口、TLS 挂载或 release 标签漂移必须失败关闭。

    参数:
        tmp_path（Path）表示 pytest 独占 release 目录。
        monkeypatch（pytest.MonkeyPatch）表示隔离 Docker 查询。
        mutation（object）表示向 inspect 注入单一缺陷的可调用对象。
    """

    policy, config = _load_config(tmp_path)
    _observe_private_key_owner(monkeypatch, config)
    inspect = _gateway_inspect(config, policy, running=False)
    assert callable(mutation)
    mutation(inspect)
    monkeypatch.setattr(runtime, "_container_ids", lambda policy, **kwargs: ("gateway-id",))
    monkeypatch.setattr(runtime, "_inspect_container", lambda policy, identifier: inspect)
    with pytest.raises(EdgeSecurityError):
        resolve_gateway_container(policy, config)


@pytest.mark.skipif(os.name != "posix", reason="需要 POSIX 文件所有者语义")
def test_gateway_container_rejects_private_key_owned_by_other_uid(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """私钥不是实际 gateway 容器 UID 所有时，即使 mode 为 0400 也必须失败关闭。

    参数:
        tmp_path（Path）表示 pytest 独占 release 目录。
        monkeypatch（pytest.MonkeyPatch）表示隔离 Docker 查询。
    """

    policy, config = _load_config(tmp_path)
    _observe_private_key_owner(monkeypatch, config, uid=RUNTIME_UID + 1)
    inspect = _gateway_inspect(config, policy, running=False)
    monkeypatch.setattr(runtime, "_container_ids", lambda policy, **kwargs: ("gateway-id",))
    monkeypatch.setattr(runtime, "_inspect_container", lambda policy, identifier: inspect)

    with pytest.raises(EdgeSecurityError, match="TLS 受保护文件所有者"):
        resolve_gateway_container(policy, config)


def test_gateway_start_rechecks_release_before_acl_or_docker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """systemd 每次启动 gateway 前都必须重新拒绝已变成多链接身份的 TLS 私钥。

    参数:
        tmp_path（Path）表示 pytest 独占 release 目录。
        monkeypatch（pytest.MonkeyPatch）表示记录不应到达的 ACL 边界。
    """

    policy, config = _load_config(tmp_path)
    hardlink = config.private_key_host_file.with_name("server-key-hardlink")
    hardlink.hardlink_to(config.private_key_host_file)
    acl_checked = False

    def record_acl_check(policy: EdgeRuntimePolicy, config: EdgeRuntimeConfig) -> None:
        """记录错误路径是否越过 release 文件预检。

        参数:
            policy（EdgeRuntimePolicy）表示本测试的边缘策略。
            config（EdgeRuntimeConfig）表示本测试的运行配置。
        """

        nonlocal acl_checked
        acl_checked = True

    monkeypatch.setattr(runtime, "verify_acl", record_acl_check)
    with pytest.raises(EdgeSecurityError, match="单链接普通文件"):
        gateway_start(policy, config)
    assert acl_checked is False


@pytest.mark.parametrize("remaining", (False, True))
def test_remove_early_acl_requires_empty_project_when_gateway_was_never_created(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, remaining: bool,
) -> None:
    """启动失败且尚无网关时，先证明包括残留服务在内的项目为空，才回收提前安装的规则。"""

    policy, config = _load_config(tmp_path)
    monkeypatch.setattr(runtime, "_effective_user_id", lambda: 0)
    monkeypatch.setattr(runtime, "_iptables_snapshot", lambda _policy: ())
    monkeypatch.setattr(
        runtime, "_iptables_mangle_snapshot", lambda _path: (expected_mss_clamp_rule(config.container_network),)
    )
    mutations: list[str] = []
    queries: list[tuple[str, ...]] = []

    def run(arguments: list[str] | tuple[str, ...], **kwargs: object) -> subprocess.CompletedProcess[str]:
        command = tuple(arguments)
        if command[:2] == ("docker", "ps"):
            queries.append(command)
            assert f"label=com.docker.compose.project={config.project_name}" in command
            assert "-a" in command
            is_project = not any(value.startswith("label=com.docker.compose.service=") for value in command)
            return subprocess.CompletedProcess(command, 0, "orphan-id\n" if remaining and is_project else "", "")
        mutations.append(str(kwargs["input_text"]))
        return _completed(command)

    monkeypatch.setattr(runtime, "_run", run)
    if remaining:
        with pytest.raises(EdgeSecurityError, match="gateway"):
            remove_acl(policy, config)
        assert mutations == []
    else:
        remove_acl(policy, config)
        assert mutations == ["\n".join((
            "*mangle", expected_mss_clamp_rule(config.container_network).replace("-A ", "-D ", 1), "COMMIT", "",
        ))]
    assert not any(value.startswith("label=com.docker.compose.service=") for value in queries[0])


@pytest.mark.parametrize("misplaced", (False, True))
def test_remove_acl_requires_stopped_gateway_and_removes_managed_chain(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    misplaced: bool,
) -> None:
    """停止 gateway 后精确回收 ACL/MSS；未知前置规则不能阻止错位恢复。

    参数:
        tmp_path（Path）表示 pytest 独占 release 目录。
        monkeypatch（pytest.MonkeyPatch）表示隔离 root、Docker 与 iptables。
        misplaced（bool）表示 MSS 规则是否被未知前置规则遮挡。
    """

    policy, config = _load_config(tmp_path)
    stopped = _gateway_inspect(config, policy, running=False)
    commands: list[tuple[str, ...]] = []
    payloads: list[str] = []
    monkeypatch.setattr(runtime, "_effective_user_id", lambda: 0)
    monkeypatch.setattr(runtime, "_container_ids", lambda _policy, **_kwargs: ("gateway-id",))
    monkeypatch.setattr(
        runtime,
        "resolve_gateway_container",
        lambda policy, config: ("gateway-id", stopped),
    )
    monkeypatch.setattr(
        runtime,
        "_iptables_snapshot",
        lambda policy: (
            ":LYRAFLOCK_AI_EDGE - [0:0]",
            "-A DOCKER-USER -j LYRAFLOCK_AI_EDGE",
            *expected_acl_rules(policy, config),
        ),
    )
    monkeypatch.setattr(
        runtime,
        "_iptables_mangle_snapshot",
        lambda _path: (
            *(("-A FORWARD -j ACCEPT",) if misplaced else ()),
            expected_mss_clamp_rule(config.container_network),
        ),
    )
    def run(
        arguments: list[str] | tuple[str, ...], *, input_text: str | None = None, **_kwargs: object,
    ) -> subprocess.CompletedProcess[str]:
        assert input_text is not None
        payloads.append(input_text)
        return _record_command(commands, arguments)

    monkeypatch.setattr(runtime, "_run", run)

    remove_acl(policy, config)

    assert commands == [("iptables-restore", "--wait", "5", "--noflush")]
    assert payloads == [
        "\n".join(
            (
                "*filter",
                "-D DOCKER-USER -j LYRAFLOCK_AI_EDGE",
                *(rule.replace("-A ", "-D ", 1) for rule in expected_acl_rules(policy, config)),
                "-X LYRAFLOCK_AI_EDGE",
                "COMMIT",
                "*mangle",
                expected_mss_clamp_rule(config.container_network).replace("-A ", "-D ", 1),
                "COMMIT",
                "",
            )
        )
    ]


def test_remove_acl_removes_mss_rule_when_filter_chain_is_already_absent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """filter 链先前已移除时，停止流程仍必须独立清理 MSS 规则。

    参数:
        tmp_path（Path）表示 pytest 独占 release 目录。
        monkeypatch（pytest.MonkeyPatch）表示隔离 root、Docker 与 iptables。
    """

    policy, config = _load_config(tmp_path)
    stopped = _gateway_inspect(config, policy, running=False)
    commands: list[tuple[str, ...]] = []
    payloads: list[str] = []

    def fake_run(
        arguments: list[str] | tuple[str, ...],
        **kwargs: object,
    ) -> subprocess.CompletedProcess[str]:
        """记录受控命令及表内回收事务。

        参数:
            arguments（list[str] | tuple[str, ...]）表示命令参数。
            kwargs（object）包含事务输入文本。

        返回:
            subprocess.CompletedProcess[str]: 模拟成功的有限命令结果。
        """

        normalized = tuple(arguments)
        commands.append(normalized)
        payloads.append(str(kwargs.get("input_text", "")))
        return _completed(normalized)

    monkeypatch.setattr(runtime, "_effective_user_id", lambda: 0)
    monkeypatch.setattr(runtime, "_container_ids", lambda _policy, **_kwargs: ("gateway-id",))
    monkeypatch.setattr(
        runtime,
        "resolve_gateway_container",
        lambda policy, config: ("gateway-id", stopped),
    )
    monkeypatch.setattr(runtime, "_run", fake_run)
    monkeypatch.setattr(runtime, "_iptables_snapshot", lambda _policy: ())
    monkeypatch.setattr(
        runtime,
        "_iptables_mangle_snapshot",
        lambda policy: (expected_mss_clamp_rule(config.container_network),),
    )

    remove_acl(policy, config)

    assert commands == [("iptables-restore", "--wait", "5", "--noflush")]
    assert payloads == ["\n".join((
        "*mangle", expected_mss_clamp_rule(config.container_network).replace("-A ", "-D ", 1), "COMMIT", "",
    ))]


def test_systemd_graph_starts_gateway_only_after_acl_success() -> None:
    """策略渲染的 unit 必须把 ACL 完成放在 gateway 之前，并让 Docker 停止反向传播。"""

    policy = load_edge_runtime_policy(POLICY_PATH)
    units = render_systemd_units(policy)
    acl = units[policy.systemd.unit_directory / policy.systemd.acl_unit].content.decode("utf-8")
    gateway = units[policy.systemd.unit_directory / policy.systemd.gateway_unit].content.decode("utf-8")
    runtime_command = (
        f"{policy.systemd.runtime_executable.as_posix()} " f"--policy {policy.systemd.policy_path.as_posix()}"
    )

    assert f"Before={policy.systemd.gateway_unit}" in acl
    assert f"ExecStartPost={runtime_command} acl-check" in acl
    assert f"ExecStop={runtime_command} acl-remove" in acl
    assert f"Requires=docker.service {policy.systemd.acl_unit}" in gateway
    assert f"BindsTo={policy.systemd.acl_unit}" in gateway
    assert f"After=docker.service {policy.systemd.acl_unit}" in gateway
    assert "PartOf=docker.service" in acl
    assert "PartOf=docker.service" in gateway
    assert f"ExecStart={runtime_command} gateway-start" in gateway
    assert f"ExecStartPost={runtime_command} gateway-wait-ready" in gateway
    assert "Restart=always" in gateway


def test_policy_loader_rejects_schema_unknown_key_and_algorithm_drift(
    tmp_path: Path,
) -> None:
    """策略 Schema、闭集和 PKI 算法任何漂移都必须阻断部署。

    参数:
        tmp_path（Path）表示 pytest 独占策略目录。
    """

    original = json.loads(POLICY_PATH.read_text(encoding="utf-8"))
    mutations = []
    missing_query = copy.deepcopy(original)
    missing_query["compose"].pop("knowledge_query_file")
    mutations.append(missing_query)
    mixed_query = copy.deepcopy(original)
    mixed_query["schema"] = "lyraflockEdgeRuntimePolicy/v7"
    mutations.append(mixed_query)
    schema = copy.deepcopy(original)
    schema["schema"] = "unsupported"
    mutations.append(schema)
    extra = copy.deepcopy(original)
    extra["unexpected"] = True
    mutations.append(extra)
    weak = copy.deepcopy(original)
    weak["pki"]["server_rsa_bits"] = 2048
    mutations.append(weak)
    reused_environment = copy.deepcopy(original)
    reused_environment["compose"]["project_environment"] = reused_environment["acl"]["source_cidr_environment"]
    mutations.append(reused_environment)
    unsafe_systemd_path = copy.deepcopy(original)
    unsafe_systemd_path["systemd"]["runtime_executable"] = "/usr/local/bin/%N"
    mutations.append(unsafe_systemd_path)
    noncanonical_systemd_path = copy.deepcopy(original)
    noncanonical_systemd_path["systemd"]["policy_path"] = "/etc/lyraflock-ai-edge-security//runtime-policy.json"
    mutations.append(noncanonical_systemd_path)
    template_unit = copy.deepcopy(original)
    template_unit["systemd"]["gateway_unit"] = "custom-gateway@.service"
    mutations.append(template_unit)
    noncanonical_repository_path = copy.deepcopy(original)
    noncanonical_repository_path["systemd"]["runtime_source"] = "scripts//operations/edge_security/runtime.py"
    mutations.append(noncanonical_repository_path)
    missing_current_operator = copy.deepcopy(original)
    missing_current_operator["systemd"]["operator_source"] = None
    mutations.append(missing_current_operator)

    for index, document in enumerate(mutations):
        path = tmp_path / f"policy-{index}.json"
        path.write_text(json.dumps(document), encoding="utf-8")
        with pytest.raises(EdgeSecurityError):
            load_edge_runtime_policy(path)


@pytest.mark.parametrize("directory", (
    pytest.param("LyraFlock Agent", id="spaces"),
    pytest.param("测试资料", id="unicode"),
))
def test_systemd_policy_preserves_literal_paths_in_exec_arguments(tmp_path: Path, directory: str) -> None:
    """本机规范路径在策略回读及 unit 命令中保留身份，空格不能拆出额外参数。"""

    root = tmp_path / directory
    document = json.loads(POLICY_PATH.read_text(encoding="utf-8"))
    paths = {
        "unit_directory": root / "systemd",
        "runtime_executable": root / "bin/edge-runtime",
        "policy_path": root / "etc/policy.json",
        "release_pointer_path": root / "current-release",
    }
    document["systemd"].update({field: path.as_posix() for field, path in paths.items()})
    policy_file = tmp_path / "policy.json"
    policy_file.write_text(json.dumps(document), encoding="utf-8")
    policy = load_edge_runtime_policy(policy_file)
    assert all(getattr(policy.systemd, field) == path for field, path in paths.items())

    units = render_systemd_units(policy)
    for unit, actions in (
        (policy.systemd.acl_unit, ("acl-apply", "acl-check", "acl-remove")),
        (policy.systemd.gateway_unit, ("gateway-start", "gateway-wait-ready", "gateway-stop")),
    ):
        source = units[paths["unit_directory"] / unit].content.decode("utf-8")
        commands = [
            shlex.split(line.partition("=")[2]) for line in source.splitlines()
            if line.startswith(("ExecStart=", "ExecStartPost=", "ExecStop="))
        ]
        assert commands == [
            [paths["runtime_executable"].as_posix(), "--policy", paths["policy_path"].as_posix(), action]
            for action in actions
        ]


@pytest.mark.parametrize("field", ("runtime_executable", "policy_path"))
@pytest.mark.parametrize("path", (
    pytest.param("/custom/%N", id="specifier"),
    pytest.param("/custom/$ROOT", id="environment"),
    pytest.param('/custom/with"quote', id="double-quote"),
    pytest.param("/custom/with'quote", id="single-quote"),
    pytest.param("/custom/line\nbreak", id="newline"),
    pytest.param("/custom/tab\tbreak", id="tab"),
    pytest.param("/custom/tool;other", id="command-separator"),
    pytest.param("/custom/../other", id="parent-segment"),
))
def test_systemd_policy_rejects_path_expansion_and_argument_injection(field: str, path: str) -> None:
    """允许文件名包含空格不授予变量、specifier、引号或命令分隔符的解释权。"""

    document = json.loads(POLICY_PATH.read_text(encoding="utf-8"))
    document["systemd"][field] = path
    with pytest.raises(EdgeSecurityError):
        runtime.parse_edge_runtime_policy_document(document)


def test_systemd_file_paths_do_not_expand_the_trusted_command_search_path() -> None:
    """安装文件的空格支持不改变宿主控制 PATH 的固定目录语法。"""

    document = json.loads(POLICY_PATH.read_text(encoding="utf-8"))
    document["systemd"]["control_path"].append("/custom tools")
    with pytest.raises(EdgeSecurityError):
        runtime.parse_edge_runtime_policy_document(document)
    with pytest.raises(EdgeSecurityError):
        host_control_environment((Path("/custom tools"),))


@pytest.mark.parametrize("version", (7, 8))
def test_runtime_rejects_retired_policy_versions(tmp_path: Path, version: int) -> None:
    """宿主脚本也只接受与当前部署入口相同的最新策略。"""
    document = json.loads(POLICY_PATH.read_text(encoding="utf-8"))
    document["schema"] = f"lyraflockEdgeRuntimePolicy/v{version}"
    path = tmp_path / "policy.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(EdgeSecurityError, match="Schema"):
        load_edge_runtime_policy(path)


def test_policy_loader_accepts_supported_values_without_default_identity_copies(
    tmp_path: Path,
) -> None:
    """当前 TLS、PKI 与 systemd 值应由策略决定，不由运行入口复制默认值。

    参数:
        tmp_path（Path）表示 pytest 独占策略目录。
    """

    document = json.loads(POLICY_PATH.read_text(encoding="utf-8"))
    document["tls"]["minimum_version"] = "tls1.3"
    document["tls"]["maximum_version"] = "tls1.3"
    document["tls"]["application_protocols"] = ["h2"]
    document["pki"]["signature_hash"] = "sha384"
    document["systemd"].update(
        {
            "acl_unit": "custom-acl.service",
            "gateway_unit": "custom-gateway.service",
            "unit_directory": "/custom/systemd",
            "runtime_source": "custom/runtime.py",
            "runtime_executable": "/custom/bin/runtime",
            "operator_source": "custom/operator.py",
            "operator_executable": "/custom/bin/lyfk",
            "policy_path": "/custom/etc/policy.json",
            "release_pointer_path": "/custom/etc/current",
            "control_path": ["/custom/sbin", "/custom/bin"],
        }
    )
    path = tmp_path / "policy.json"
    path.write_text(json.dumps(document), encoding="utf-8")

    policy = load_edge_runtime_policy(path)

    assert policy.tls.minimum_version == "tls1.3"
    assert policy.tls.maximum_version == "tls1.3"
    assert policy.tls.application_protocols == ("h2",)
    assert policy.pki.signature_hash == "sha384"
    assert policy.systemd.acl_unit == "custom-acl.service"
    assert policy.systemd.runtime_source == Path("custom/runtime.py")
    assert policy.systemd.operator_source == Path("custom/operator.py")
    assert policy.systemd.operator_executable == Path("/custom/bin/lyfk")
    assert policy.systemd.control_path == (Path("/custom/sbin"), Path("/custom/bin"))
    assert host_control_environment(policy.systemd.control_path)["PATH"] == "/custom/sbin:/custom/bin"


def test_host_control_environment_rejects_incomplete_or_noncanonical_mappings() -> None:
    """宿主命令环境必须完整等于唯一生成器输出，不能缺字段或夹带调用方变量。"""

    expected = host_control_environment((Path("/usr/bin"),))
    assert validate_host_control_environment(expected) == expected

    with pytest.raises(EdgeSecurityError, match="字段非法"):
        validate_host_control_environment({})

    with pytest.raises(EdgeSecurityError, match="唯一策略生成器"):
        validate_host_control_environment({**expected, "DOCKER_HOST": "tcp://127.0.0.1:2375"})


def test_host_control_environment_validation_does_not_read_host_filesystem(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """环境结构校验不得提前绑定 POSIX 目录事实；宿主命令解析才承担 root 信任证明。"""

    expected = host_control_environment((Path("/policy/bin"),))
    filesystem_probe = Mock(side_effect=AssertionError("unexpected host filesystem read"))
    monkeypatch.setattr(runtime, "_POSIX_HOST", True)
    monkeypatch.setattr("scripts.operations.edge_security.runtime.os.lstat", filesystem_probe)

    assert validate_host_control_environment(expected) == expected
    filesystem_probe.assert_not_called()


@pytest.mark.parametrize(
    ("directory_metadata", "accepted"),
    (
        (_posix_metadata(stat.S_IFDIR | 0o755), True),
        (_posix_metadata(stat.S_IFDIR | 0o775), False),
        (_posix_metadata(stat.S_IFDIR | 0o757), False),
        (_posix_metadata(stat.S_IFDIR | 0o644), False),
        (_posix_metadata(stat.S_IFDIR | 0o755, uid=1000), False),
        (_posix_metadata(stat.S_IFLNK | 0o777), False),
    ),
    ids=(
        "trusted",
        "group-writable",
        "world-writable",
        "not-searchable",
        "non-root",
        "symlink",
    ),
)
def test_root_controlled_directory_validates_every_real_ancestor(
    monkeypatch: pytest.MonkeyPatch,
    directory_metadata: os.stat_result,
    accepted: bool,
) -> None:
    """PATH 末级目录的所有权、写权限或形态不受信时必须在执行前失败。"""

    entries = {
        "/": _posix_metadata(stat.S_IFDIR | 0o755),
        "/usr": _posix_metadata(stat.S_IFDIR | 0o755),
        "/usr/bin": directory_metadata,
    }

    def metadata(path: str) -> os.stat_result:
        try:
            return entries[path]
        except KeyError:
            raise FileNotFoundError(path) from None

    monkeypatch.setattr("scripts.operations.edge_security.runtime.os.lstat", metadata)
    if accepted:
        assert validate_root_controlled_directory(Path("/usr/bin")).as_posix() == "/usr/bin"
    else:
        with pytest.raises(EdgeSecurityError) as captured:
            validate_root_controlled_directory(Path("/usr/bin"))
        assert captured.value.diagnostic_paths == ("/usr/bin",)


def test_host_executable_resolver_accepts_only_root_controlled_link_chain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """安全 alternatives 链返回首入口，任一最终文件权限漂移仍被拒绝。"""

    directory = _posix_metadata(stat.S_IFDIR | 0o755)
    symbolic = _posix_metadata(stat.S_IFLNK | 0o777)
    executable = _posix_metadata(stat.S_IFREG | 0o755)
    entries = {
        "/": directory,
        "/usr": directory,
        "/usr/bin": directory,
        "/etc": directory,
        "/etc/alternatives": directory,
        "/usr/bin/docker": symbolic,
        "/etc/alternatives/docker": symbolic,
        "/usr/bin/docker-real": executable,
    }
    links = {
        "/usr/bin/docker": "/etc/alternatives/docker",
        "/etc/alternatives/docker": "/usr/bin/docker-real",
    }

    def metadata(path: str) -> os.stat_result:
        try:
            return entries[path]
        except KeyError:
            raise FileNotFoundError(path) from None

    monkeypatch.setattr(runtime, "_POSIX_HOST", True)
    monkeypatch.setattr("scripts.operations.edge_security.runtime.os.lstat", metadata)
    monkeypatch.setattr(
        "scripts.operations.edge_security.runtime.os.readlink",
        lambda path: links[path],
    )
    environment = host_control_environment((Path("/usr/bin"),))

    assert resolve_host_control_executable(environment, "docker").as_posix() == "/usr/bin/docker"

    entries["/usr/bin/docker-real"] = _posix_metadata(stat.S_IFREG | 0o775)
    with pytest.raises(EdgeSecurityError, match="可执行普通文件"):
        resolve_host_control_executable(environment, "docker")


def test_host_executable_resolver_accepts_root_controlled_merged_usr_alias(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ubuntu merged-/usr 目录别名必须规范解析到已登记的真实 PATH 目标。"""

    directory = _posix_metadata(stat.S_IFDIR | 0o755)
    symbolic = _posix_metadata(stat.S_IFLNK | 0o777)
    executable = _posix_metadata(stat.S_IFREG | 0o755)
    entries = {
        "/": directory,
        "/usr": directory,
        "/usr/sbin": directory,
        "/usr/bin": directory,
        "/usr/sbin/ip": symbolic,
        "/bin": symbolic,
        "/usr/bin/ip": executable,
    }
    links = {
        "/usr/sbin/ip": "/bin/ip",
        "/bin": "usr/bin",
    }

    _install_posix_host_filesystem(monkeypatch, entries=entries, links=links)
    environment = host_control_environment((Path("/usr/sbin"), Path("/usr/bin")))

    assert resolve_host_control_executable(environment, "ip").as_posix() == "/usr/sbin/ip"

    # Ubuntu 的策略也会同时列出传统入口；它们的目标已在登记 PATH 内。
    entries["/sbin"] = symbolic
    links["/sbin"] = "usr/sbin"
    declared = host_control_environment(tuple(Path(p) for p in ("/usr/sbin", "/usr/bin", "/sbin", "/bin")))
    assert resolve_host_control_executable(declared, "ip").as_posix() == "/usr/sbin/ip"
    links["/sbin"] = "usr/bin"
    with pytest.raises(EdgeSecurityError, match="别名"):
        resolve_host_control_executable(declared, "ip")


def test_host_executable_resolver_rejects_untrusted_merged_usr_aliases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """merged-/usr 别名不受信、逃离登记目录或循环时不得回退到后续 PATH。"""

    directory = _posix_metadata(stat.S_IFDIR | 0o755)
    symbolic = _posix_metadata(stat.S_IFLNK | 0o777)
    entries = {
        "/": directory,
        "/usr": directory,
        "/usr/sbin": directory,
        "/usr/bin": directory,
        "/usr/sbin/ip": symbolic,
        "/bin": _posix_metadata(stat.S_IFLNK | 0o777, uid=1000),
        "/usr/bin/ip": _posix_metadata(stat.S_IFREG | 0o755),
    }
    links = {
        "/usr/sbin/ip": "/bin/ip",
        "/bin": "usr/bin",
    }

    _install_posix_host_filesystem(monkeypatch, entries=entries, links=links)
    environment = host_control_environment((Path("/usr/sbin"), Path("/usr/bin")))

    with pytest.raises(EdgeSecurityError, match="链接必须由 root 所有"):
        resolve_host_control_executable(environment, "ip")

    entries["/bin"] = symbolic
    entries["/unsafe"] = _posix_metadata(stat.S_IFDIR | 0o775)
    links["/usr/sbin/ip"] = "/unsafe/bin/ip"
    with pytest.raises(EdgeSecurityError, match="目标目录链"):
        resolve_host_control_executable(environment, "ip")

    del entries["/unsafe"]
    entries["/opt"] = directory
    entries["/opt/bin"] = directory
    entries["/opt/bin/ip"] = _posix_metadata(stat.S_IFREG | 0o755)
    links["/usr/sbin/ip"] = "/opt/bin/ip"
    with pytest.raises(EdgeSecurityError, match="最终目标不在登记 PATH"):
        resolve_host_control_executable(environment, "ip")

    links["/usr/sbin/ip"] = "/bin/ip"
    links["/bin"] = "/sbin"
    links["/sbin"] = "/bin"
    entries["/sbin"] = symbolic
    with pytest.raises(EdgeSecurityError, match="链接链形成循环"):
        resolve_host_control_executable(environment, "ip")


def test_host_executable_resolver_preserves_symlink_target_path_semantics(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """链接目标的点段、缺失组件和终止目录要求必须按内核次序验证。"""

    directory = _posix_metadata(stat.S_IFDIR | 0o755)
    symbolic = _posix_metadata(stat.S_IFLNK | 0o777)
    executable = _posix_metadata(stat.S_IFREG | 0o755)
    entries = {
        "/": directory,
        "/usr": directory,
        "/usr/sbin": directory,
        "/usr/bin": directory,
        "/usr/sbin/ip": symbolic,
        "/pivot": symbolic,
        "/var": directory,
        "/var/lib": directory,
        "/var/usr": directory,
        "/var/usr/bin": directory,
        "/var/usr/bin/ip-real": executable,
        "/usr/bin/ip-real": executable,
    }
    links = {
        "/usr/sbin/ip": "/pivot/../usr/bin/ip-real",
        "/pivot": "/var/lib",
    }
    _install_posix_host_filesystem(monkeypatch, entries=entries, links=links)
    environment = host_control_environment((Path("/usr/sbin"), Path("/usr/bin")))

    with pytest.raises(EdgeSecurityError, match="最终目标不在登记 PATH"):
        resolve_host_control_executable(environment, "ip")

    links["/usr/sbin/ip"] = "/missing/../usr/bin/ip-real"
    with pytest.raises(EdgeSecurityError, match="链接目标不可读取"):
        resolve_host_control_executable(environment, "ip")

    for target in (
        "/usr/bin/ip-real/",
        "/usr/bin/ip-real/.",
        "//usr/bin/ip-real",
    ):
        links["/usr/sbin/ip"] = target
        with pytest.raises(EdgeSecurityError):
            resolve_host_control_executable(environment, "ip")


@pytest.mark.parametrize(
    ("hop_count", "accepted"),
    ((40, True), (41, False)),
    ids=("maximum", "over-limit"),
)
def test_host_executable_resolver_bounds_combined_symlink_hops(
    monkeypatch: pytest.MonkeyPatch,
    hop_count: int,
    accepted: bool,
) -> None:
    """可执行目标全部链接共用 40 hop 上限，超过后必须失败关闭。"""

    directory = _posix_metadata(stat.S_IFDIR | 0o755)
    symbolic = _posix_metadata(stat.S_IFLNK | 0o777)
    final = "/usr/bin/docker-real"
    entries = {
        "/": directory,
        "/usr": directory,
        "/usr/bin": directory,
        "/links": directory,
        "/usr/bin/docker": symbolic,
        final: _posix_metadata(stat.S_IFREG | 0o755),
    }
    links: dict[str, str] = {}
    previous = "/usr/bin/docker"
    for index in range(hop_count - 1):
        target = f"/links/{index}"
        entries[target] = symbolic
        links[previous] = target
        previous = target
    links[previous] = final
    _install_posix_host_filesystem(monkeypatch, entries=entries, links=links)
    environment = host_control_environment((Path("/usr/bin"),))

    if accepted:
        assert resolve_host_control_executable(environment, "docker").as_posix() == "/usr/bin/docker"
    else:
        with pytest.raises(EdgeSecurityError, match="超过安全上限"):
            resolve_host_control_executable(environment, "docker")


def test_host_executable_resolver_accepts_root_controlled_hardlink(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """可信 PATH 内 root 独占的可执行硬链接保持既有允许语义。"""

    directory = _posix_metadata(stat.S_IFDIR | 0o755)
    entries = {
        "/": directory,
        "/usr": directory,
        "/usr/bin": directory,
        "/usr/bin/docker": _posix_metadata(stat.S_IFREG | 0o755, nlink=2),
    }
    _install_posix_host_filesystem(monkeypatch, entries=entries, links={})

    assert (
        resolve_host_control_executable(
            host_control_environment((Path("/usr/bin"),)),
            "docker",
        ).as_posix()
        == "/usr/bin/docker"
    )


def test_host_executable_resolver_rejects_commands_outside_global_registry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """共享解析边界不得把任意 root 二进制升级为宿主控制能力。"""

    filesystem_probe = Mock(side_effect=AssertionError("unregistered command touched filesystem"))
    monkeypatch.setattr(runtime, "_POSIX_HOST", True)
    monkeypatch.setattr("scripts.operations.edge_security.runtime.os.lstat", filesystem_probe)

    with pytest.raises(EdgeSecurityError, match="未登记"):
        resolve_host_control_executable(
            host_control_environment((Path("/usr/bin"),)),
            "curl",
        )

    filesystem_probe.assert_not_called()


@pytest.mark.parametrize(
    "metadata",
    (
        _posix_metadata(stat.S_IFDIR | 0o755),
        _posix_metadata(stat.S_IFREG | 0o644),
        _posix_metadata(stat.S_IFREG | 0o755, uid=1000),
        _posix_metadata(stat.S_IFREG | 0o757),
    ),
    ids=("non-regular", "not-executable", "non-root", "world-writable"),
)
def test_host_executable_resolver_rejects_untrusted_final_file(
    monkeypatch: pytest.MonkeyPatch,
    metadata: os.stat_result,
) -> None:
    """最终候选不是 root 独占可执行普通文件时不得回退到裸命令。"""

    directory = _posix_metadata(stat.S_IFDIR | 0o755)
    entries = {
        "/": directory,
        "/usr": directory,
        "/usr/bin": directory,
        "/usr/bin/docker": metadata,
    }
    monkeypatch.setattr(runtime, "_POSIX_HOST", True)
    monkeypatch.setattr(
        "scripts.operations.edge_security.runtime.os.lstat",
        lambda path: entries[path],
    )

    with pytest.raises(EdgeSecurityError, match="可执行普通文件"):
        resolve_host_control_executable(
            host_control_environment((Path("/usr/bin"),)),
            "docker",
        )


def test_json_environment_and_release_pointer_fail_closed_on_file_ambiguity(
    tmp_path: Path,
) -> None:
    """JSON、env 与 release 指针的缺失、过大、重复和多行输入必须拒绝。

    参数:
        tmp_path（Path）表示 pytest 独占输入目录。
    """

    with pytest.raises(EdgeSecurityError, match="不可读取"):
        _read_json(tmp_path / "missing.json", label="测试 JSON")
    oversized_json = tmp_path / "oversized.json"
    oversized_json.write_bytes(b" " * (64 * 1024 + 1))
    with pytest.raises(EdgeSecurityError, match="大小"):
        _read_json(oversized_json, label="测试 JSON")
    for index, content in enumerate(
        (
            b"\xff",
            b"[]",
            b'{"a": 1, "a": 2}',
            b'{"value": NaN}',
        )
    ):
        path = tmp_path / f"invalid-{index}.json"
        path.write_bytes(content)
        with pytest.raises(EdgeSecurityError):
            _read_json(path, label="测试 JSON")

    oversized_env = tmp_path / "oversized.env"
    oversized_env.write_bytes(b"A=" + b"x" * (256 * 1024))
    with pytest.raises(EdgeSecurityError, match="大小"):
        parse_deployment_environment(oversized_env)
    invalid_utf8_env = tmp_path / "invalid-utf8.env"
    invalid_utf8_env.write_bytes(b"A=\xff")
    with pytest.raises(EdgeSecurityError, match="UTF-8"):
        parse_deployment_environment(invalid_utf8_env)

    release = tmp_path / "real-release"
    release.mkdir()
    pointer = tmp_path / "current-release"
    pointer.write_text(str(release), encoding="utf-8")
    assert resolve_release_pointer(pointer) == release
    for value in ("relative/path", f"{release}\n{release}\n", " missing ", f"{release}\x00suffix"):
        pointer.write_text(value, encoding="utf-8")
        with pytest.raises(EdgeSecurityError) as captured:
            resolve_release_pointer(pointer)
        assert captured.value.diagnostic_paths == (pointer.as_posix(),)
        assert value not in str(captured.value)

    missing_release = tmp_path / "missing-release"
    pointer.write_text(str(missing_release), encoding="utf-8")
    with pytest.raises(EdgeSecurityError, match="不存在") as missing_error:
        resolve_release_pointer(pointer)
    assert missing_error.value.diagnostic_paths == (
        pointer.as_posix(),
        missing_release.as_posix(),
    )


def test_stable_file_reader_rejects_links_and_invalid_bounds(tmp_path: Path) -> None:
    """边缘配置共用读取边界必须拒绝符号链接、硬链接、空输入和无效上限。

    参数:
        tmp_path（Path）表示 pytest 独占输入目录。
    """

    source = tmp_path / "source"
    source.write_bytes(b"stable input")
    for invalid_bound in (0, -1, True, 1.5):
        with pytest.raises(EdgeSecurityError, match="正整数"):
            # 负向类型测试：传入布尔值和浮点数上限，验证读取边界拒绝非整数。
            read_stable_bounded_file(source, maximum_bytes=cast(int, invalid_bound), label="测试")

    empty = tmp_path / "empty"
    empty.write_bytes(b"")
    with pytest.raises(EdgeSecurityError, match="不得为空") as empty_error:
        read_stable_bounded_file(
            empty,
            maximum_bytes=8,
            label="测试",
            allow_empty=False,
        )
    assert empty_error.value.diagnostic_paths == (empty.as_posix(),)

    symbolic = tmp_path / "symbolic"
    try:
        symbolic.symlink_to(source)
    except OSError:
        pass
    else:
        with pytest.raises(EdgeSecurityError, match="单链接普通文件"):
            read_stable_bounded_file(symbolic, maximum_bytes=32, label="测试")

    hardlink = tmp_path / "hardlink"
    try:
        hardlink.hardlink_to(source)
    except OSError:
        pass
    else:
        with pytest.raises(EdgeSecurityError, match="单链接普通文件"):
            read_stable_bounded_file(source, maximum_bytes=32, label="测试")
        with pytest.raises(EdgeSecurityError, match="单链接普通文件"):
            read_stable_bounded_file(hardlink, maximum_bytes=32, label="测试")


@pytest.mark.parametrize("replacement_kind", ["regular", pytest.param(
    "fifo", marks=pytest.mark.skipif(os.name == "nt", reason="FIFO 仅用于 POSIX 文件边界"),
)])
def test_stable_file_reader_rejects_descriptor_identity_mismatch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    replacement_kind: str,
) -> None:
    """路径快照与打开描述符身份不一致时，边缘配置共用读取边界必须失败关闭。

    参数:
        tmp_path（Path）表示 pytest 独占输入目录。
        monkeypatch（pytest.MonkeyPatch）表示在打开前交换文件类型或身份。
        replacement_kind（str）表示替换为另一普通文件或 FIFO。
    """

    source = tmp_path / "source"
    replacement = tmp_path / "replacement"
    source.write_bytes(b"original")
    if replacement_kind == "fifo":
        os.mkfifo(replacement)
        with pytest.raises(EdgeSecurityError, match="单链接普通文件"):
            read_stable_bounded_file(replacement, maximum_bytes=32, label="测试")
    else:
        replacement.write_bytes(b"replacement")
    open_file = os.open

    def swap_before_open(path: Path, flags: int) -> int:
        """真实替换已检查的目录项，普通文件及 FIFO 都必须在读取前被拒绝。"""
        replacement.replace(source)
        return open_file(path, flags)

    monkeypatch.setattr("scripts.operations.edge_security.runtime.os.open", swap_before_open)
    with pytest.raises(EdgeSecurityError, match="读取期间发生变化"):
        read_stable_bounded_file(source, maximum_bytes=32, label="测试")


def test_host_command_runner_has_static_non_network_executable_closure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """宿主执行器只允许四个静态本地入口，并区分有限捕获与长期 attach 输出所有权。

    参数:
        monkeypatch（pytest.MonkeyPatch）表示隔离真实进程与调用方环境。
    """

    policy = load_edge_runtime_policy(POLICY_PATH)
    calls: list[tuple[list[str], dict[str, object]]] = []

    def fake_subprocess_run(
        arguments: list[str],
        **kwargs: object,
    ) -> subprocess.CompletedProcess[str]:
        """记录静态可执行文件和清理后的进程选项。

        参数:
            arguments（list[str]）表示已闭合的命令参数。
            kwargs（object）表示 subprocess 文本与环境选项。

        返回:
            subprocess.CompletedProcess[str]: 合成成功结果。
        """

        calls.append((arguments, kwargs))
        return _completed(arguments, stdout="ok")

    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid")
    monkeypatch.setenv("DOCKER_HOST", "tcp://untrusted.invalid:2375")
    monkeypatch.setenv("DOCKER_CONTEXT", "untrusted")
    monkeypatch.setenv("DOCKER_CONFIG", "/tmp/untrusted")
    monkeypatch.setenv("PYTHONPATH", "/tmp/untrusted")
    monkeypatch.setenv("PATH", "/tmp/untrusted")
    monkeypatch.setattr(
        "scripts.operations.edge_security.runtime.subprocess.run",
        fake_subprocess_run,
    )
    trusted_root = Path(Path.cwd().anchor) / "trusted"
    monkeypatch.setattr(
        runtime,
        "resolve_host_control_executable",
        lambda _environment, executable: trusted_root / executable,
    )
    for executable in ("docker", "iptables", "iptables-save", "iptables-restore"):
        assert (
            _run(
                (executable, "--version"),
                control_path=policy.systemd.control_path,
            ).stdout
            == "ok"
        )
    assert (
        _run(
            ("docker", "start", "--attach", "gateway-id"),
            control_path=policy.systemd.control_path,
        ).returncode
        == 0
    )
    assert [Path(call[0][0]).name for call in calls] == [
        "docker",
        "iptables",
        "iptables-save",
        "iptables-restore",
        "docker",
    ]
    for _, options in calls[:-1]:
        assert options.get("env") == {
            "PATH": ":".join(path.as_posix() for path in policy.systemd.control_path),
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "DOCKER_CONTEXT": "default",
        }
        assert options.get("capture_output") is True
        assert options.get("timeout") == runtime._FINITE_HOST_COMMAND_TIMEOUT_SECONDS
    attach_options = calls[-1][1]
    assert attach_options.get("env") == {
        "PATH": ":".join(path.as_posix() for path in policy.systemd.control_path),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "DOCKER_CONTEXT": "default",
    }
    assert attach_options.get("capture_output") is False
    assert attach_options.get("timeout") is None
    with pytest.raises(EdgeSecurityError, match="闭合"):
        _run(
            ("unknown-tool", "--version"),
            control_path=policy.systemd.control_path,
        )
    with pytest.raises(EdgeSecurityError, match="为空"):
        _run((), control_path=policy.systemd.control_path)

    monkeypatch.setattr(
        "scripts.operations.edge_security.runtime.subprocess.run",
        Mock(side_effect=subprocess.TimeoutExpired(("docker", "inspect"), 1)),
    )
    with pytest.raises(EdgeSecurityError, match="宿主控制命令执行超时"):
        _run(("docker", "inspect", "gateway-id"), control_path=policy.systemd.control_path)


@pytest.mark.parametrize("applet", ("iptables", "iptables-save", "iptables-restore"))
def test_host_command_runner_preserves_trusted_multicall_applet(
    monkeypatch: pytest.MonkeyPatch,
    applet: str,
) -> None:
    """共享最终文件的 alternatives 入口必须以原 applet 绝对路径启动。"""

    directory = _posix_metadata(stat.S_IFDIR | 0o755)
    symbolic = _posix_metadata(stat.S_IFLNK | 0o777)
    entries = {
        "/": directory,
        "/usr": directory,
        "/usr/sbin": directory,
        f"/usr/sbin/{applet}": symbolic,
        "/usr/sbin/xtables-nft-multi": _posix_metadata(stat.S_IFREG | 0o755),
    }
    links = {f"/usr/sbin/{applet}": "/usr/sbin/xtables-nft-multi"}
    _install_posix_host_filesystem(monkeypatch, entries=entries, links=links)
    calls: list[list[str]] = []

    def fake_subprocess_run(arguments: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(arguments)
        return _completed(arguments)

    monkeypatch.setattr(subprocess, "run", fake_subprocess_run)

    _run((applet, "--version"), control_path=(Path("/usr/sbin"),))

    assert calls == [[f"/usr/sbin/{applet}", "--version"]]


def test_docker_query_and_inspect_reject_ambiguous_payloads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Docker 查询必须区分运行/全部容器并拒绝非唯一 inspect JSON。

    参数:
        monkeypatch（pytest.MonkeyPatch）表示隔离 Docker CLI 输出。
    """

    policy = load_edge_runtime_policy(POLICY_PATH)
    commands: list[tuple[str, ...]] = []

    def fake_run(
        arguments: list[str] | tuple[str, ...],
        **kwargs: object,
    ) -> subprocess.CompletedProcess[str]:
        """记录 Docker 参数并返回两个合成 ID。

        参数:
            arguments（list[str] | tuple[str, ...]）表示 Docker CLI 参数。
            kwargs（object）表示未使用的执行选项。

        返回:
            subprocess.CompletedProcess[str]: 两行容器 ID。
        """

        commands.append(tuple(arguments))
        return _completed(arguments, stdout="one\n\ntwo\n")

    monkeypatch.setattr(runtime, "_run", fake_run)
    assert _container_ids(
        policy,
        project_name="itsa-test",
        service_name="gateway",
        running_only=True,
    ) == ("one", "two")
    assert "-a" not in commands[-1]
    _container_ids(
        policy,
        project_name="itsa-test",
        service_name="gateway",
        running_only=False,
    )
    assert "-a" in commands[-1]

    for payload in ("not-json", "[]", "[{}, {}]", "[1]"):
        monkeypatch.setattr(
            runtime,
            "_run",
            lambda arguments, value=payload, **kwargs: _completed(
                arguments,
                stdout=value,
            ),
        )
        with pytest.raises(EdgeSecurityError):
            _inspect_container(policy, "container-id")
    assert _mapping({"valid": 1}, label="mapping") == {"valid": 1}
    with pytest.raises(EdgeSecurityError):
        _mapping([], label="mapping")


def test_backend_and_acl_removal_reject_unhealthy_running_and_duplicate_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """backend 非唯一/不健康、运行中 gateway 与重复 ACL 跳转都必须阻断。

    参数:
        tmp_path（Path）表示 pytest 独占 release 目录。
        monkeypatch（pytest.MonkeyPatch）表示隔离 Docker、root 与 iptables。
    """

    policy, config = _load_config(tmp_path)
    monkeypatch.setattr(runtime, "_container_ids", lambda policy, **kwargs: ())
    with pytest.raises(EdgeSecurityError, match="backend"):
        _verify_backend_healthy(policy, config)
    monkeypatch.setattr(runtime, "_container_ids", lambda policy, **kwargs: ("backend-id",))
    monkeypatch.setattr(
        runtime,
        "_inspect_container",
        lambda policy, identifier: {"State": {"Running": True, "Health": {"Status": "starting"}}},
    )
    with pytest.raises(EdgeSecurityError, match="healthy"):
        _verify_backend_healthy(policy, config)

    running = _gateway_inspect(config, policy, running=True)
    monkeypatch.setattr(runtime, "_effective_user_id", lambda: 0)
    monkeypatch.setattr(
        runtime,
        "resolve_gateway_container",
        lambda policy, config: ("gateway-id", running),
    )
    with pytest.raises(EdgeSecurityError, match="仍运行"):
        remove_acl(policy, config)

    stopped = _gateway_inspect(config, policy, running=False)
    monkeypatch.setattr(
        runtime,
        "resolve_gateway_container",
        lambda policy, config: ("gateway-id", stopped),
    )
    monkeypatch.setattr(
        runtime,
        "_run",
        lambda arguments, **kwargs: _completed(arguments),
    )
    monkeypatch.setattr(
        runtime,
        "_iptables_snapshot",
        lambda policy: (
            "-A DOCKER-USER -j LYRAFLOCK_AI_EDGE",
            "-A DOCKER-USER -j LYRAFLOCK_AI_EDGE",
        ),
    )
    with pytest.raises(EdgeSecurityError, match="重复"):
        remove_acl(policy, config)


def test_runtime_cli_dispatches_every_lifecycle_command(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """CLI 验证及七个生命周期动作各自调用唯一实现，返回成功状态与输出。

    参数:
        tmp_path（Path）表示 pytest 独占 release 目录。
        monkeypatch（pytest.MonkeyPatch）表示隔离宿主副作用并记录分派。
        capsys（pytest.CaptureFixture[str]）表示捕获各命令的控制台结果。
    """

    policy, config = _load_config(tmp_path)
    calls: list[str] = []
    monkeypatch.setattr(runtime, "load_edge_runtime_policy", lambda path: policy)
    monkeypatch.setattr(
        runtime,
        "_resolve_runtime_config",
        lambda policy, release_root: config,
    )
    command_names = tuple(runtime.EDGE_RUNTIME_COMMAND_HANDLERS)
    monkeypatch.setattr(
        runtime,
        "EDGE_RUNTIME_COMMAND_HANDLERS",
        MappingProxyType(
            {
                command: (
                    lambda _policy, _config, value=command: calls.append(value)
                )
                for command in command_names
            }
        ),
    )
    for command in command_names:
        assert runtime.main(["--policy", str(POLICY_PATH), command]) == 0
        output = capsys.readouterr()
        assert "[通过]" in output.out
        assert output.err == ""
    assert calls == list(command_names)


@pytest.mark.parametrize("arguments", (
    ("--policy", "/private-edge/policy", "private-edge"),
    ("--policy", "/private-edge/policy", "validate", "--unknown", "private-edge"),
    ("--pol", "/private-edge/policy", "validate"),
))
def test_runtime_cli_rejects_private_arguments_before_host_reads(
    arguments: tuple[str, ...],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """未知命令、未知选项和缩写在读取宿主策略前拒绝，错误不回显原值。"""

    reader = Mock(side_effect=AssertionError("非法参数不得读取宿主策略"))
    monkeypatch.setattr(runtime, "load_edge_runtime_policy", reader)
    with pytest.raises(SystemExit) as rejected:
        runtime.main(arguments)
    assert rejected.value.code == 2
    reader.assert_not_called()
    output = capsys.readouterr()
    assert output.out == ""
    assert "--help" in output.err
    assert "private-edge" not in output.err


@pytest.mark.parametrize(("failure", "reason"), (
    (EdgeSecurityError("拒绝", diagnostic_paths=("/private-edge/path",)), "拒绝"),
    (OSError(13, "denied", "/private-edge/path"), "宿主文件操作失败"),
    (ValueError("private-edge"), "边缘输入校验失败"),
))
def test_runtime_cli_reports_failures_without_secret_values(
    failure: Exception,
    reason: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """失败返回2并保留安全领域原因，普通异常与独立定位字段均不泄露原值。"""

    monkeypatch.setattr(runtime, "load_edge_runtime_policy", Mock(side_effect=failure))
    assert runtime.main(["--policy", "/private-edge/policy", "validate"]) == 2
    output = capsys.readouterr()
    assert output.out == ""
    assert output.err.startswith("[失败]")
    assert reason in output.err
    assert "private-edge" not in output.err
