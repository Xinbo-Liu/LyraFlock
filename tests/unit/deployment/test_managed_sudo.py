"""完整 sudo 授权必须对应受管入口，保留否定顺序且区分相关和无关 Defaults。"""

from __future__ import annotations

from dataclasses import replace

import pytest

from agent_contracts.deployment.managed_sudo import (
    WORKBENCH_SUDO_COMMANDS_V1,
    knowledge_operator_sudo_commands_v1,
    parse_effective_sudo_authorization_v1,
    require_managed_sudo_authorization_v1,
)
from agent_contracts.deployment.runtime_layout import HOST_CONTROL_SECURE_PATH_V1
from knowledge_base.domain.governance.control import InternalDueTaskSetV1

_ACCOUNT = "lyraflock_workbench"
_KB = knowledge_operator_sudo_commands_v1(InternalDueTaskSetV1.QDRANT_CONTROL.arguments)


def _authorization(*, dual_role: bool = True, bound: str = "", extra_defaults: str = "") -> str:
    """合成长列表遵循 sudoers 1.9.9 输出；不包含现场账户或安装凭据。"""
    defaults = "env_reset, secure_path=" + HOST_CONTROL_SECURE_PATH_V1 + extra_defaults
    head = f"Matching Defaults entries for {_ACCOUNT} on test-host:\n    {defaults}\n\n"
    if bound:
        head += f"Runas and Command-specific defaults for {_ACCOUNT}:\n{bound}\n\n"
    head += f"User {_ACCOUNT} may run the following commands on test-host:\n\n"
    head += "Sudoers entry:\n    RunAsUsers: root\n    Options: !authenticate\n    Commands:\n"
    head += "".join("\t" + command.render() + "\n" for command in _KB)
    if dual_role:
        for command in WORKBENCH_SUDO_COMMANDS_V1:
            head += ("\nSudoers entry:\n    RunAsUsers: root\n    Options: !authenticate\n    Commands:\n\t"
                     + command.render() + "\n")
    return head


@pytest.mark.parametrize("dual_role", (True, False))
def test_complete_authorization_accepts_only_installed_roles(dual_role: bool) -> None:
    """工作台两种角色合法；KB 独立安装不虚构工作台角色。"""
    observed = parse_effective_sudo_authorization_v1(_authorization(dual_role=dual_role), account=_ACCOUNT)
    require_managed_sudo_authorization_v1(
        observed, expected_commands=_KB + (WORKBENCH_SUDO_COMMANDS_V1 if dual_role else ()),
    )


def test_independent_helpers_may_precede_the_knowledge_launcher() -> None:
    """实例 sudoers 改名会改变文件排序；无共同命令匹配的角色条目仍表达同一权限。"""
    observed = parse_effective_sudo_authorization_v1(_authorization(), account=_ACCOUNT)
    reordered = replace(observed, entries=observed.entries[1:] + observed.entries[:1])
    expected = _KB + WORKBENCH_SUDO_COMMANDS_V1
    assert require_managed_sudo_authorization_v1(reordered, expected_commands=expected) == (
        require_managed_sudo_authorization_v1(observed, expected_commands=expected)
    )


def test_launcher_denial_must_follow_the_general_allowance() -> None:
    """同一入口的否定规则先于允许规则会重新开放禁止参数，不能按无序集合接纳。"""
    observed = parse_effective_sudo_authorization_v1(_authorization(dual_role=False), account=_ACCOUNT)
    reversed_entry = replace(observed.entries[0], commands=tuple(reversed(observed.entries[0].commands)))
    with pytest.raises(ValueError, match="authorization_changed"):
        require_managed_sudo_authorization_v1(replace(observed, entries=(reversed_entry,)), expected_commands=_KB)


@pytest.mark.parametrize("extra", ("/usr/bin/docker run *", "/bin/sh", _KB[0].render()))
def test_extra_authorization_and_late_denial_override_are_rejected(extra: str) -> None:
    """完整授权检查能发现未被少数示例查询覆盖的命令及后续覆盖否定。"""
    text = (_authorization() + "\nSudoers entry:\n    RunAsUsers: root\n    Options: !authenticate\n    Commands:\n\t"
            + extra)
    observed = parse_effective_sudo_authorization_v1(text, account=_ACCOUNT)
    with pytest.raises(ValueError, match="authorization_changed"):
        require_managed_sudo_authorization_v1(observed, expected_commands=_KB + WORKBENCH_SUDO_COMMANDS_V1)


@pytest.mark.parametrize("change", ("    RunAsUsers: daemon", "    Options: authenticate", "    Options: setenv"))
def test_changed_run_as_and_tags_are_rejected(change: str) -> None:
    """显式执行身份和 tag 都参与完整权限裁决。"""
    original = "    RunAsUsers: root" if "RunAsUsers" in change else "    Options: !authenticate"
    observed = parse_effective_sudo_authorization_v1(_authorization().replace(original, change, 1), account=_ACCOUNT)
    with pytest.raises(ValueError):
        require_managed_sudo_authorization_v1(observed, expected_commands=_KB + WORKBENCH_SUDO_COMMANDS_V1)


@pytest.mark.parametrize("suffix", (", noexec", ", intercept", ", setenv", ", secure_path=/usr/local/bin"))
def test_security_defaults_affecting_helper_execution_are_rejected(suffix: str) -> None:
    """Defaults 的继承不能被命令自身的 NOPASSWD tag 掩盖。"""
    observed = parse_effective_sudo_authorization_v1(_authorization(extra_defaults=suffix), account=_ACCOUNT)
    with pytest.raises(ValueError, match="security_defaults_changed"):
        require_managed_sudo_authorization_v1(observed, expected_commands=_KB + WORKBENCH_SUDO_COMMANDS_V1)


def test_unrelated_admin_defaults_do_not_change_managed_security_identity() -> None:
    """visudo 专属约束、邮件设置和显式不保留组均不改变固定 helper 的有效安全事实。"""
    expected = _KB + WORKBENCH_SUDO_COMMANDS_V1
    plain = parse_effective_sudo_authorization_v1(_authorization(), account=_ACCOUNT)
    changed = parse_effective_sudo_authorization_v1(
        _authorization(
            bound='    Defaults!/usr/bin/visudo -f /etc/sudoers env_keep+="EDITOR VISUAL"',
            extra_defaults=", mail_badpass, !preserve_groups",
        ),
        account=_ACCOUNT,
    )
    assert require_managed_sudo_authorization_v1(plain, expected_commands=expected) == (
        require_managed_sudo_authorization_v1(changed, expected_commands=expected)
    )


def test_command_alias_expansion_cannot_hide_later_managed_member() -> None:
    """带参数的首成员不能使后续 helper 的安全默认项被当作无关说明跳过。"""
    observed = parse_effective_sudo_authorization_v1(
        _authorization(bound="    Defaults!/usr/bin/visudo -f /etc/sudoers, " + str(_KB[0].executable) + " setenv"),
        account=_ACCOUNT,
    )
    with pytest.raises(ValueError, match="security_defaults_changed"):
        require_managed_sudo_authorization_v1(observed, expected_commands=_KB + WORKBENCH_SUDO_COMMANDS_V1)


def test_literal_backslash_argument_does_not_escape_actual_next_member_separator() -> None:
    """sudo 将字面反斜杠打印为两个转义字符，不能吞掉逗号后相关 helper 的 Defaults。"""
    observed = parse_effective_sudo_authorization_v1(
        _authorization(bound="    Defaults!/usr/bin/visudo " + "\\" * 2 + ", " + str(_KB[0].executable) + " setenv"),
        account=_ACCOUNT,
    )
    with pytest.raises(ValueError, match="security_defaults_changed"):
        require_managed_sudo_authorization_v1(observed, expected_commands=_KB + WORKBENCH_SUDO_COMMANDS_V1)


def test_bound_root_and_helper_security_defaults_are_applied() -> None:
    """按绑定范围应用 Defaults；已声明 helper 的更宽参数域不能仅拿一次示例调用证明安全。"""
    for bound in ("    Defaults>root noexec", "    Defaults!" + str(_KB[0].executable) + " !env_reset"):
        observed = parse_effective_sudo_authorization_v1(_authorization(bound=bound), account=_ACCOUNT)
        with pytest.raises(ValueError, match="security_defaults_changed"):
            require_managed_sudo_authorization_v1(observed, expected_commands=_KB + WORKBENCH_SUDO_COMMANDS_V1)


def test_directory_defaults_cannot_restore_unsafe_environment_by_recursive_prefix() -> None:
    """sudo 目录规则不递归；深层 helper 的安全默认项不能由上层目录文本自证。"""
    observed = parse_effective_sudo_authorization_v1(
        _authorization(bound="    Defaults!/usr/local/ env_reset", extra_defaults=", !env_reset"), account=_ACCOUNT,
    )
    with pytest.raises(ValueError, match="bound_directory_unproven"):
        require_managed_sudo_authorization_v1(observed, expected_commands=_KB + WORKBENCH_SUDO_COMMANDS_V1)


def test_run_as_defaults_cannot_restore_an_unknown_cross_group_order() -> None:
    """长列表分组丢失通用与 RunAs 的相对顺序，不能以显示较晚的值证明环境安全。"""
    observed = parse_effective_sudo_authorization_v1(
        _authorization(bound="    Defaults>root env_reset", extra_defaults=", !env_reset"), account=_ACCOUNT,
    )
    with pytest.raises(ValueError, match="defaults_order_unproven"):
        require_managed_sudo_authorization_v1(observed, expected_commands=_KB + WORKBENCH_SUDO_COMMANDS_V1)


def test_same_name_command_alias_defaults_cannot_be_ignored() -> None:
    """同名路径可能经链接指向同一可执行文件，字符串不等不能证明该 Defaults 与 helper 无关。"""
    observed = parse_effective_sudo_authorization_v1(
        _authorization(bound="    Defaults!/opt/legacy/kbctl-launch !env_reset"), account=_ACCOUNT,
    )
    with pytest.raises(ValueError, match="bound_alias_unproven"):
        require_managed_sudo_authorization_v1(observed, expected_commands=_KB + WORKBENCH_SUDO_COMMANDS_V1)


@pytest.mark.parametrize("text", ("", "User lyraflock_workbench may run", "Sudoers entry:\n", "policy plugin: custom",
                                "\x00", pytest.param("x" * 65537, id="output-over-budget")))
def test_unknown_or_truncated_output_cannot_prove_absence_of_authorization(text: str) -> None:
    """查询未知、截断或错误格式不能伪造成维护账号无 sudo 能力。"""
    with pytest.raises(ValueError):
        parse_effective_sudo_authorization_v1(text, account=_ACCOUNT)


def test_maintenance_has_no_authorization() -> None:
    """明确否定查询对应空授权；工作台的合法入口不能借给维护身份。"""
    observed = parse_effective_sudo_authorization_v1(
        "User lyraflock_kb_maintenance is not allowed to run sudo on test-host.\n", account="lyraflock_kb_maintenance",
    )
    assert require_managed_sudo_authorization_v1(observed, expected_commands=()) == ()
    with pytest.raises(ValueError):
        require_managed_sudo_authorization_v1(
            parse_effective_sudo_authorization_v1(_authorization(), account=_ACCOUNT), expected_commands=(),
        )


def test_policy_source_never_substitutes_for_effective_authorization() -> None:
    """实际输出携带受管规则来源时，仍须逐项核对命令和否定顺序。"""
    source = "Sudoers entry: /etc/sudoers.d/lyraflock-example-workbench"
    text = _authorization().replace("Sudoers entry:", source)
    observed = parse_effective_sudo_authorization_v1(text, account=_ACCOUNT)
    assert observed == parse_effective_sudo_authorization_v1(_authorization(), account=_ACCOUNT)
    with pytest.raises(ValueError):
        parse_effective_sudo_authorization_v1(text.replace(source, source + "/../../unknown"), account=_ACCOUNT)
    with pytest.raises(ValueError):
        require_managed_sudo_authorization_v1(
            parse_effective_sudo_authorization_v1(text + "\tALL\n", account=_ACCOUNT),
            expected_commands=_KB + WORKBENCH_SUDO_COMMANDS_V1,
        )
