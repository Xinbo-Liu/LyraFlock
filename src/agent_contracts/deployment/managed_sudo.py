"""受管角色的固定 sudo 入口和完整授权投影；业务参数由各 helper 自行裁决。"""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Literal

from agent_contracts.deployment.knowledge_instance import KnowledgeInstanceResourcesV1
from agent_contracts.deployment.runtime_layout import (
    HOST_CONTROL_SECURE_PATH_V1,
    KNOWLEDGE_KBCTL_LAUNCH_PATH,
    KNOWLEDGE_OPERATOR_GROUP_NAME_V1,
    WORKBENCH_DIAGNOSTICS_HELPER_PATH,
    WORKBENCH_IMPORT_PREPARATION_HELPER_PATH,
    WORKBENCH_OPERATION_HELPER_PATH,
    WORKBENCH_PREVIEW_HELPER_PATH,
    workbench_native_service_v1,
)

type ManagedSudoRoleV1 = Literal["knowledge_operator", "workbench"]


@dataclass(frozen=True, slots=True)
class ManagedSudoCommandV1:
    """固定可执行路径及 sudo 参数形态；None 表示 sudo 的省略参数语义。"""

    executable: PurePosixPath
    arguments: str | None
    denied: bool = False

    def render(self) -> str:
        """由安装器发布与观察器消费同一形态，不接收调用方的自由 argv。"""
        return ("!" if self.denied else "") + str(self.executable) + (
            " " + self.arguments if self.arguments is not None else ""
        )


WORKBENCH_SUDO_COMMANDS_V1 = tuple(ManagedSudoCommandV1(path, "*") for path in (
    WORKBENCH_IMPORT_PREPARATION_HELPER_PATH, WORKBENCH_OPERATION_HELPER_PATH,
    WORKBENCH_PREVIEW_HELPER_PATH, WORKBENCH_DIAGNOSTICS_HELPER_PATH,
))


def knowledge_operator_sudo_commands_v1(
    denied_arguments: tuple[str, ...], *, instance_resources: KnowledgeInstanceResourcesV1 | None = None,
) -> tuple[ManagedSudoCommandV1, ...]:
    """KB 命令 Owner 提供精确否定参数，中立部署层仅固定可执行路径与 sudo 规则格式。"""
    if not denied_arguments or any(re.fullmatch(r"[a-z0-9-]+", part) is None for part in denied_arguments):
        raise ValueError("managed_sudo_denial_invalid")
    launcher = (instance_resources.host_path(KNOWLEDGE_KBCTL_LAUNCH_PATH)
                if instance_resources else KNOWLEDGE_KBCTL_LAUNCH_PATH)
    return (ManagedSudoCommandV1(launcher, None),
            ManagedSudoCommandV1(launcher, " ".join(denied_arguments), True))


def render_managed_sudo_rules_v1(
    role: ManagedSudoRoleV1, *, denied_arguments: tuple[str, ...] = (),
    instance_resources: KnowledgeInstanceResourcesV1 | None = None,
) -> str:
    """只为已登记系统角色生成规则，不能选择任意账户或可执行路径。"""
    if role == "knowledge_operator":
        group = instance_resources.operator_group if instance_resources else KNOWLEDGE_OPERATOR_GROUP_NAME_V1
        principal = "%" + group
        commands = knowledge_operator_sudo_commands_v1(denied_arguments, instance_resources=instance_resources)
        return (f"Defaults:{principal} env_reset\n"
                f'Defaults:{principal} secure_path="{HOST_CONTROL_SECURE_PATH_V1}"\n'
                f"{principal} ALL=(root) NOPASSWD: " + ", ".join(command.render() for command in commands) + "\n")
    if role != "workbench" or denied_arguments:
        raise ValueError("managed_sudo_role_invalid")
    principal = workbench_native_service_v1("backend")[1]
    return "".join(f"{principal} ALL=(root) NOPASSWD: {command.render()}\n"
                   for command in WORKBENCH_SUDO_COMMANDS_V1)


@dataclass(frozen=True, slots=True)
class EffectiveSudoEntryV1:
    """保留规则顺序、RunAs 和 tag；不从观察到的授权推导安装角色。"""

    run_as_users: tuple[str, ...]
    run_as_groups: tuple[str, ...]
    options: tuple[str, ...]
    commands: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class EffectiveSudoAuthorizationV1:
    """完整命令授权与相关安全 Defaults 分开规范化，无关管理默认项不参与安装身份。"""

    entries: tuple[EffectiveSudoEntryV1, ...]
    security_defaults: tuple[tuple[str, str], ...]
    bound_defaults: tuple[EffectiveBoundSudoDefaultsV1, ...] = ()


@dataclass(frozen=True, slots=True)
class EffectiveBoundSudoDefaultsV1:
    """保留 RunAs/命令限定与原顺序；不能把只作用于别的入口的默认项套给受管角色。"""

    kind: Literal["run_as", "command"]
    bindings: tuple[str, ...]
    raw_defaults: str


def _security_defaults(text: str) -> tuple[tuple[str, str], ...]:
    """只投影影响固定执行身份和启动协议的 Defaults，已知纯管理项不参与安装依赖。"""
    relevant = {"env_reset", "secure_path", "setenv", "env_keep", "env_check", "env_delete", "env_file",
                "restricted_env_file", "exempt_group", "runas_default", "preserve_groups", "group_plugin",
                "runcwd", "runchroot", "noexec", "intercept", "requiretty", "set_home", "always_set_home"}
    administrative = {"mail_badpass", "mail_always", "mail_no_user", "mail_no_host", "mail_no_perms",
                      "mailto", "mailfrom", "mailsub", "mailerpath", "mailerflags", "use_pty", "logfile",
                      "loglinelen", "log_host", "log_year", "syslog", "syslog_goodpri", "syslog_badpri",
                      "lecture", "lecture_file", "timestamp_timeout", "timestamp_type", "timestampdir",
                      "timestampowner", "passwd_timeout", "passwd_tries", "badpass_message", "insults",
                      "listpw", "verifypw", "authenticate", "rootpw", "runaspw", "targetpw", "umask",
                      "umask_override", "fqdn", "ignore_dot", "editor", "env_editor", "visiblepw",
                      "pwfeedback", "log_input", "log_output", "iolog_dir", "iolog_file", "iolog_flush",
                      "iolog_compress", "ignore_iolog_errors", "ignore_logfile_errors", "ignore_audit_errors"}
    result: dict[str, str] = {}
    for part in _comma_values(text) if text else ():
        match = re.fullmatch(r"(!?)([a-z_]+)(?:(\+?=|-=)(.*))?", part)
        if match is None or match[2] not in relevant | administrative:
            raise ValueError("sudo_authorization_defaults_unknown")
        if match[2] in relevant:
            if match[3] in {"+=", "-="}:
                raise ValueError("sudo_authorization_security_default_unknown")
            result[match[2]] = match[4] if match[3] == "=" else "false" if match[1] else "true"
    return tuple(sorted(result.items()))


def _comma_values(text: str) -> tuple[str, ...]:
    """保留 sudo 的引号与转义含义；未知或未闭合词法失败关闭。"""
    lexer = shlex.shlex(text, posix=True)
    lexer.whitespace = ","
    lexer.whitespace_split = True
    lexer.commenters = ""
    values = tuple(part.strip() for part in lexer)
    if not values or any(not part for part in values):
        raise ValueError("sudo_authorization_invalid")
    return values


def _bound_defaults(line: str) -> EffectiveBoundSudoDefaultsV1:
    """完整读取展开后的成员列表；命令参数不能吞掉后续成员或安全 Defaults。"""
    match = re.fullmatch(r"    Defaults([>!])(.+)", line)
    if match is None:
        raise ValueError("sudo_authorization_bound_default_unknown")
    kind: Literal["run_as", "command"] = "run_as" if match[1] == ">" else "command"
    for boundary in re.finditer(r" +", match[2]):
        prefix, suffix = match[2][:boundary.start()], match[2][boundary.end():]
        try:
            defaults = _comma_values(suffix)
        except ValueError:
            continue
        if not all(re.fullmatch(r"!?[a-z_]+(?:(?:\+?=|-=).*)?", part) for part in defaults):
            continue
        # sudo 的 command 打印用反斜杠转义逗号；不能按 shell 词法删除转义。
        bindings = _command_members(prefix)
        if not bindings or any(not part for part in bindings):
            continue
        if kind == "run_as" and any(re.fullmatch(r"!?[a-z_][a-z0-9_-]*|!?#\d+|!?ALL", part) is None
                                    for part in bindings):
            continue
        if kind == "command" and any(re.fullmatch(r"!?(?:/[^ ]+|ALL)(?: .*)?", part) is None
                                     for part in bindings):
            continue
        return EffectiveBoundSudoDefaultsV1(kind, bindings, suffix)
    raise ValueError("sudo_authorization_bound_default_unknown")


def _command_members(text: str) -> tuple[str, ...]:
    """偶数个反斜杠后逗号仍是成员分隔；奇数个表示 sudo 转义的字面逗号。"""
    members: list[str] = []
    start = 0
    escaped = False
    for index, char in enumerate(text):
        if char == "\\":
            escaped = not escaped
            continue
        if char == "," and not escaped and text[index + 1:index + 2] == " ":
            members.append(text[start:index])
            start = index + 2
        escaped = False
    return (*members, text[start:])


def parse_effective_sudo_authorization_v1(
    text: str, *, account: str,
) -> EffectiveSudoAuthorizationV1:
    """读取 sudoers 的完整 -ll 输出；截断、未知插件格式和结构不作为无授权。"""
    if (not isinstance(text, str) or len(text.encode("utf-8")) > 65536
            or re.fullmatch(r"[a-z_][a-z0-9_-]{0,63}", account) is None
            or any(ord(char) < 32 and char not in "\n\r\t" for char in text)):
        raise ValueError("sudo_authorization_invalid")
    lines = [line for line in text.splitlines() if line.strip()]
    if len(lines) == 1 and re.fullmatch(
        re.escape(f"User {account} is not allowed to run sudo on ") + r"[A-Za-z0-9_.-]+\.", lines[0],
    ):
        return EffectiveSudoAuthorizationV1((), ())
    index = 0
    defaults: list[str] = []
    if lines and re.fullmatch(
        re.escape(f"Matching Defaults entries for {account} on ") + r"[A-Za-z0-9_.-]+:", lines[0],
    ):
        index += 1
        while index < len(lines) and lines[index].startswith("    "):
            defaults.append(lines[index].strip())
            index += 1
    bound: list[EffectiveBoundSudoDefaultsV1] = []
    if index < len(lines) and lines[index] == f"Runas and Command-specific defaults for {account}:":
        index += 1
        while index < len(lines) and lines[index].startswith("    "):
            bound.append(_bound_defaults(lines[index]))
            index += 1
    if index >= len(lines) or re.fullmatch(
        re.escape(f"User {account} may run the following commands on ") + r"[A-Za-z0-9_.-]+:", lines[index],
    ) is None:
        raise ValueError("sudo_authorization_structure_unknown")
    index += 1
    entries: list[EffectiveSudoEntryV1] = []
    while index < len(lines):
        # 部分 sudoers 会附带规则来源。仅接受受管文件名，不由来源推断授权。
        if not re.fullmatch(r"Sudoers entry:(?: /etc/sudoers\.d/lyraflock-[a-z0-9_-]{1,100})?", lines[index]):
            raise ValueError("sudo_authorization_structure_unknown")
        index += 1
        attributes: dict[str, tuple[str, ...]] = {}
        while index < len(lines) and lines[index] != "    Commands:":
            match = re.fullmatch(r"    (RunAsUsers|RunAsGroups|Options): (.+)", lines[index])
            if match is None or match[1] in attributes:
                raise ValueError("sudo_authorization_structure_unknown")
            attributes[match[1]] = _comma_values(match[2])
            index += 1
        if index >= len(lines) or "RunAsUsers" not in attributes:
            raise ValueError("sudo_authorization_structure_unknown")
        index += 1
        commands: list[str] = []
        while index < len(lines) and lines[index].startswith("\t"):
            command = lines[index][1:]
            if not command or command.strip() != command:
                raise ValueError("sudo_authorization_command_unknown")
            commands.append(command)
            index += 1
        if not commands:
            raise ValueError("sudo_authorization_structure_unknown")
        entries.append(EffectiveSudoEntryV1(attributes["RunAsUsers"], attributes.get("RunAsGroups", ()),
                                             attributes.get("Options", ()), tuple(commands)))
    if not entries:
        raise ValueError("sudo_authorization_structure_unknown")
    return EffectiveSudoAuthorizationV1(tuple(entries), _security_defaults(" ".join(defaults)), tuple(bound))


def require_managed_sudo_authorization_v1(
    observed: EffectiveSudoAuthorizationV1, *, expected_commands: tuple[ManagedSudoCommandV1, ...],
) -> tuple[tuple[str, tuple[tuple[str, str], ...]], ...]:
    """角色从安装身份给出；额外授权、覆盖否定、RunAs 或 tag 漂移均关闭能力。"""
    if not expected_commands:
        if observed.entries:
            raise ValueError("managed_sudo_unexpected_authorization")
        return ()
    if any(entry.run_as_users != ("root",) or entry.run_as_groups not in {(), ("root",)}
           or "!authenticate" not in entry.options
           or set(entry.options) - {"!authenticate", "!setenv", "!noexec", "!intercept"}
           for entry in observed.entries):
        raise ValueError("managed_sudo_run_as_or_options_changed")
    # 不同固定入口互不匹配，sudoers 文件名排序不改变授权；同一入口的先允许后否定仍有语义。
    expected_by_executable: dict[PurePosixPath, list[str]] = {}
    executable_by_command: dict[str, PurePosixPath] = {}
    for command in expected_commands:
        rendered = command.render()
        expected_by_executable.setdefault(command.executable, []).append(rendered)
        executable_by_command[rendered] = command.executable
    observed_by_executable: dict[PurePosixPath, list[str]] = {}
    for entry in observed.entries:
        for command_text in entry.commands:
            command_executable = executable_by_command.get(command_text)
            if command_executable is None:
                raise ValueError("managed_sudo_authorization_changed")
            observed_by_executable.setdefault(command_executable, []).append(command_text)
    if observed_by_executable != expected_by_executable:
        raise ValueError("managed_sudo_authorization_changed")
    security: list[tuple[str, tuple[tuple[str, str], ...]]] = []
    for executable in sorted({str(command.executable) for command in expected_commands}):
        defaults = dict(observed.security_defaults)
        for rule in observed.bound_defaults:
            if rule.kind == "command" and any(binding.split(" ", 1)[0].endswith("/") for binding in rule.bindings):
                # sudo 的目录匹配涉及直接成员和文件身份，不能以字符串递归前缀证明默认项适用。
                raise ValueError("sudo_authorization_bound_directory_unproven")
            matched = False
            for binding in rule.bindings:
                value, *arguments = binding.removeprefix("!").split(" ", 1)
                if rule.kind == "command" and re.fullmatch(r"/[A-Za-z0-9_./+-]+|ALL", value) is None:
                    raise ValueError("sudo_authorization_bound_command_unproven")
                if (rule.kind == "command" and value not in {"ALL", executable}
                        and PurePosixPath(value).name == PurePosixPath(executable).name):
                    # sudo 也按 dev/inode 匹配同名路径；字符串不同不足以证明别名不适用。
                    raise ValueError("sudo_authorization_bound_alias_unproven")
                if value == "ALL" or (value in {"root", "#0"} if rule.kind == "run_as" else
                                      value == executable):
                    if arguments:
                        raise ValueError("sudo_authorization_bound_arguments_unproven")
                    matched = not binding.startswith("!")
            if matched:
                values = dict(_security_defaults(rule.raw_defaults))
                if rule.kind == "run_as" and any(
                    key in defaults and defaults[key] != value for key, value in values.items()
                ):
                    # -ll 分组展示丢失通用与 RunAs Defaults 的相对顺序，冲突值不能按展示顺序覆盖。
                    raise ValueError("sudo_authorization_defaults_order_unproven")
                defaults.update(values)
        inactive = {"setenv", "preserve_groups", "noexec", "intercept", "requiretty", "set_home", "always_set_home"}
        if (defaults.get("env_reset") != "true" or defaults.get("secure_path") != HOST_CONTROL_SECURE_PATH_V1
                or any(defaults.get(key) not in {None, "false"} for key in inactive)
                or defaults.get("runas_default") not in {None, "root"}
                or any(key not in {"env_reset", "secure_path", "runas_default"} | inactive for key in defaults)):
            raise ValueError("managed_sudo_security_defaults_changed")
        security.append((executable, (("env_reset", "true"), ("secure_path", HOST_CONTROL_SECURE_PATH_V1))))
    return tuple(security)
