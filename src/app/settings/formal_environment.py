"""解析和渲染原生工作台交给 systemd 的环境文件，核对运行账户能读取的凭据引用。"""

from __future__ import annotations

import os
import stat
from pathlib import Path, PurePosixPath

from agent_contracts.deployment.configuration import DEPLOYMENT_SECRET_BINDINGS, runtime_config_environment_name
from agent_contracts.foundation.strict_json import dumps_canonical_json, loads_strict_json
from agent_contracts.runtime.credentials import UPSTREAM_CREDENTIAL_MAX_BYTES
from app.settings.config import (
    runtime_config_input_kinds,
    runtime_environment_names,
    runtime_environment_settings_fields,
)
from app.settings.field_metadata import ConfigInputKind
from host_filesystem.file_identity import read_exact_regular_file_v1, same_file_snapshot_v1
from host_filesystem.path_safety import has_redirect_path_component


def _required_secret_file_names() -> frozenset[str]:
    return frozenset(
        runtime_config_environment_name(field) + "_FILE"
        for field, kind in runtime_config_input_kinds().items()
        if kind is ConfigInputKind.SECRET_VALUE
    )


def parse_formal_environment_text(text: str) -> dict[str, str]:
    """只接受 systemd 与应用加载器解释相同的简单赋值，不执行 shell 展开。"""
    known = runtime_environment_names()
    fields = runtime_environment_settings_fields()
    secret_values = {
        runtime_config_environment_name(field)
        for field, kind in runtime_config_input_kinds().items()
        if kind is ConfigInputKind.SECRET_VALUE
    }
    result: dict[str, str] = {}
    for line in text.splitlines():
        if not line or line.startswith("#"):
            continue
        name, separator, value = line.partition("=")
        value = _environment_value(value)
        if (
            separator != "="
            or name not in known
            or name in secret_values
            or name not in fields
            or name in result
        ):
            raise ValueError("正式运行环境文件包含无效字段、直接凭据或不受支持的赋值语法")
        result[name] = value
    for name, path_value in result.items():
        if (runtime_config_input_kinds()[fields[name]] is ConfigInputKind.SECRET_FILE_REFERENCE
                and path_value and not PurePosixPath(path_value).is_absolute()):
            raise ValueError("正式运行凭据文件必须使用绝对路径")
    required_files = _required_secret_file_names()
    if not required_files <= result.keys():
        raise ValueError("正式运行环境文件缺少必需凭据文件引用")
    for name in required_files:
        if not PurePosixPath(result[name]).is_absolute():
            raise ValueError("正式运行凭据文件必须使用绝对路径")
    return result


def render_formal_environment(values: dict[str, str]) -> bytes:
    """以同一份解析合同回读生成的 systemd 输入，保持 JSON 内部引号与合法空值。"""
    rows = []
    for name, value in sorted(values.items()):
        rendered = "'" + value + "'" if value.startswith(("{", "[")) else value
        rows.append(f"{name}={rendered}")
    text = "\n".join(rows) + "\n"
    if parse_formal_environment_text(text) != values:
        raise ValueError("workbench_generated_environment_mismatch")
    return text.encode("utf-8")


def _environment_value(value: str) -> str:
    """保留单引号包裹的规范 JSON 容器；其余值沿用无展开的简单赋值。

    systemd 的单引号只移除最外层引号，JSON 内部双引号保持原字节。这里不接受
    转义、插值、空白或拼接语法；应用加载器仍负责各 Settings 字段的语义校验。
    """
    quoted_json = len(value) >= 2 and value.startswith("'") and value.endswith("'")
    content = value[1:-1] if quoted_json else value
    forbidden = "\\'$#`" if quoted_json else "\\\"'$#`"
    if any(character.isspace() or character in forbidden or not 33 <= ord(character) <= 126
           for character in content):
        raise ValueError("正式运行环境文件包含无效字段、直接凭据或不受支持的赋值语法")
    if quoted_json:
        try:
            document = loads_strict_json(content)
            if not isinstance(document, dict | list) or dumps_canonical_json(document) != content:
                raise ValueError
        except ValueError:
            raise ValueError("正式运行环境文件的 JSON 赋值必须是规范对象或数组") from None
    return content


def validate_formal_secret_references(
    environment: dict[str, str], *, service_uid: int, service_gid: int,
) -> None:
    """安装前核对必需 Secret 及已配置 provider 文件的读取身份，不借用知识库凭据。"""
    references = dict.fromkeys(_required_secret_file_names(), (False, 65_536))
    references.update({
        binding.runtime_environment_name: (binding.allow_empty, UPSTREAM_CREDENTIAL_MAX_BYTES)
        for binding in DEPLOYMENT_SECRET_BINDINGS
        if binding.content_kind == "provider_credential" and environment.get(binding.runtime_environment_name)
    })
    for name, (allow_empty, max_bytes) in references.items():
        path = Path(environment[name])
        if not path.is_absolute() or has_redirect_path_component(path):
            raise ValueError("正式运行凭据引用包含重定向路径")
        try:
            info = path.lstat()
        except OSError:
            raise ValueError("正式运行凭据文件不存在") from None
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or info.st_uid != service_uid
            or stat.S_IMODE(info.st_mode) not in {0o400, 0o600}
            or not (0 if allow_empty else 1) <= info.st_size <= max_bytes
        ):
            raise ValueError("正式运行凭据文件的属主、权限或类型不符合要求")
        for parent in path.parents:
            try:
                directory = parent.lstat()
            except OSError:
                raise ValueError("正式运行凭据文件的上级目录不可检查") from None
            mode = stat.S_IMODE(directory.st_mode)
            can_traverse = (
                bool(mode & 0o100) if directory.st_uid == service_uid else
                bool(mode & 0o010) if directory.st_gid == service_gid else
                bool(mode & 0o001)
            )
            if not stat.S_ISDIR(directory.st_mode) or mode & 0o022 or not can_traverse:
                raise ValueError("正式运行凭据文件的上级目录不允许服务用户安全读取")


def validate_formal_environment_access(path: Path, *, service_uid: int, service_gid: int) -> None:
    """systemd 读取文件后，服务账户仍须能遍历原路径以核对同一运行配置。"""
    for parent in path.parents:
        try:
            directory = parent.lstat()
        except OSError:
            raise ValueError("workbench_formal_environment_parent_not_accessible") from None
        mode = stat.S_IMODE(directory.st_mode)
        can_traverse = (
            bool(mode & 0o100) if directory.st_uid == service_uid else
            bool(mode & 0o010) if directory.st_gid == service_gid else
            bool(mode & 0o001)
        )
        if not stat.S_ISDIR(directory.st_mode) or not can_traverse:
            raise ValueError("workbench_formal_environment_parent_not_accessible")


def read_formal_environment_file(path: Path) -> dict[str, str]:
    """稳定读取 root 持有、不超过 64 KiB 的私有普通文件，再校验正式环境语法。"""
    if not isinstance(path, Path) or not path.is_absolute() or path != Path(os.path.normpath(path)):
        raise ValueError("正式运行环境文件路径必须为规范绝对路径")
    info = path.lstat()
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or info.st_uid != 0
        or stat.S_IMODE(info.st_mode) != 0o600
        or not 0 < info.st_size <= 65_536
    ):
        raise ValueError("正式运行环境文件所有权、权限或大小不符合要求")
    for parent in path.parents:
        owner = parent.stat(follow_symlinks=False)
        if not stat.S_ISDIR(owner.st_mode) or owner.st_uid != 0 or stat.S_IMODE(owner.st_mode) & 0o022:
            raise ValueError("正式运行环境文件的上级目录权限不符合要求")
    try:
        raw = read_exact_regular_file_v1(path, owner_uid=0, owner_gid=info.st_gid, mode=0o600, maximum_bytes=65_536)
    except OSError:
        raise ValueError("正式运行环境文件在读取期间发生变化") from None
    # 父目录检查前取得的文件身份也必须保持不变。
    if not same_file_snapshot_v1(info, path.lstat()):
        raise ValueError("正式运行环境文件在读取期间发生变化")
    try:
        return parse_formal_environment_text(raw.decode("ascii"))
    except UnicodeDecodeError:
        raise ValueError("正式运行环境文件必须使用 ASCII 编码") from None


__all__ = (
    "parse_formal_environment_text",
    "read_formal_environment_file",
    "render_formal_environment",
    "validate_formal_environment_access",
    "validate_formal_secret_references",
)
