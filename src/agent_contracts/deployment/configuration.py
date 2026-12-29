"""登记部署 Profile 输入、Secret、TLS 与公开边缘身份的不可变契约。

本模块只负责解析、校验和投影部署配置，不描述容器执行形态或 release 身份，也不读取环境、文件或
应用 Settings。部署控制面与 Settings 元数据共同消费这里的单一输入目录。
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Final, Literal, get_args
from urllib.parse import urlsplit

from agent_contracts.deployment.runtime_layout import (
    CONTROL_GID,
    CONTROL_UID,
    LOCAL_CONTROL_PATH,
    RUNTIME_GID,
    RUNTIME_UID,
)
from agent_contracts.foundation.strict_json import loads_strict_json

DeploymentInputExposure = Literal["profile", "derived", "profile_only"]


DeploymentEdgeExposureField = Literal[
    "source_cidr",
    "bindings",
]


DeploymentInputRole = Literal[
    "profile_schema",
    "deployment_root",
    "command_name",
    "network_cidr",
    "instance_root",
    "secret_root",
    "edge_tls_root",
    "knowledge_installation",
    "plugin_configuration_file",
    "protected_instances_file",
    "public_bindings",
    "edge_source_cidrs",
]


DeploymentDerivedValueKind = Literal[
    "build_commit",
    "build_time",
    "build_recipe_digest",
    "image_tag",
    "compose_project",
    "application_state",
    "storage_generation",
    "deployment_instance_id",
    "backend_ipv4",
    "gateway_ipv4",
    "network_cidr",
    "plugin_configuration_root",
]


DeploymentValueKind = Literal[
    "opaque",
    "absolute_path",
    "absolute_file_path",
    "ipv4",
    "port",
    "ipv4_networks",
    "build_source",
    "public_bindings",
]


SecretSettingsInputKind = Literal["secret_value", "secret_file_reference"]


DeploymentSecretContentKind = Literal[
    "backup_key",
    "provider_credential",
    "postgres_profile",
]


DeploymentTlsRole = Literal["certificate", "private_key"]


DeploymentValueParser = Callable[[str], str]


DeploymentValueValidator = Callable[[str], None]


DEPLOYMENT_PROFILE_SCHEMA: Final[str] = "lyraflockDeploymentProfile/v4"
DEPLOYMENT_DEFAULT_COMMAND_NAME: Final[str] = "lyfk"


def parse_deployment_command_name(value: str) -> str:
    """命令名称只允许单个可执行文件名，不接受路径或选项前缀。"""

    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", value) is None:
        raise ValueError("部署命令名必须是安全的单个可执行文件名")
    return value


def parse_deployment_network_cidr(value: str) -> str:
    """正式实例网络必须是规范的 RFC 1918 IPv4 /24 子网。"""

    network = ipaddress.IPv4Network(value, strict=True)
    if network.prefixlen != 24 or not any(
        network.subnet_of(ipaddress.IPv4Network(block)) for block in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
    ):
        raise ValueError("部署网络必须是私有 IPv4 /24 子网")
    return str(network)


RUNTIME_CONFIGURATION_DEPLOYMENT_SCHEMA: Final[str] = "lyraflockRuntimeConfigurationDeployment/v3"


DEPLOYMENT_SAFE_REFERENCE_PATTERN_TEXT: Final[str] = r"[a-z0-9][a-z0-9._-]{0,127}"


RUNTIME_CONFIG_ENVIRONMENT_PREFIX: Final[str] = "LYRAFLOCK_AI_"


_RUNTIME_CONFIG_FIELD_NAME_PATTERN: Final[re.Pattern[str]] = re.compile(r"[a-z][a-z0-9]*(?:_[a-z0-9]+)*")


_RUNTIME_CONFIG_INTEGER_TEXT_PATTERN: Final[re.Pattern[str]] = re.compile(r"[+-]?[0-9](?:_?[0-9])*(?:\.0+)?")


_RUNTIME_CONFIG_BOOLEAN_TEXT_VALUES: Final[dict[str, bool]] = {
    "0": False,
    "1": True,
    "f": False,
    "false": False,
    "n": False,
    "no": False,
    "off": False,
    "on": True,
    "t": True,
    "true": True,
    "y": True,
    "yes": True,
}


def runtime_config_environment_name(field_name: str) -> str:
    """从规范 snake_case 字段名机械派生唯一运行配置环境键。

    参数:
        field_name（str）表示不依赖应用 ``Settings`` 的配置字段身份。

    返回:
        str: 带统一 ``LYRAFLOCK_AI_`` 前缀、总长不超过 128 的大写环境键。

    异常:
        ValueError: 字段名不是规范 snake_case、为空或派生键超过统一长度上限时抛出。

    边界:
        本函数只验证名称形态；应用侧仍须先证明字段确实存在于 ``Settings``，部署控制面可用它
        读取不导入应用配置模型的活动 resolved env。
    """

    if not isinstance(field_name, str) or _RUNTIME_CONFIG_FIELD_NAME_PATTERN.fullmatch(field_name) is None:
        raise ValueError("运行配置字段名必须是规范 snake_case")
    environment_name = f"{RUNTIME_CONFIG_ENVIRONMENT_PREFIX}{field_name.upper()}"
    if len(environment_name) > 128:
        raise ValueError("运行配置环境键不得超过 128 字符")
    return environment_name


def parse_runtime_configuration_deployment(
    document: object,
) -> tuple[dict[str, str], dict[str, dict[str, object]]]:
    """解析随版部署默认值和现场清单的字段披露形态。

    不读取 Settings、环境或文件。字段声明最多 1024 项，Literal 最多 128 个有界标量。
    未知格式抛出 ``runtime_configuration_deployment_unsupported``，损坏合同抛出
    ``runtime_configuration_deployment_invalid``；错误不包含输入内容。
    """
    invalid = "runtime_configuration_deployment_invalid"
    if not isinstance(document, dict) or not isinstance(document.get("schema"), str):
        raise ValueError(invalid)
    if document["schema"] != RUNTIME_CONFIGURATION_DEPLOYMENT_SCHEMA:
        raise ValueError("runtime_configuration_deployment_unsupported")
    defaults = document.get("operator_environment_defaults")
    if (
        set(document) != {"schema", "operator_environment_defaults", "deployment_export_fields"}
        or not isinstance(defaults, dict)
        or not defaults
        or not all(
            isinstance(name, str)
            and re.fullmatch(r"[A-Z][A-Z0-9_]{0,127}", name) is not None
            and isinstance(value, str)
            and not any(character in value for character in "\x00\r\n")
            for name, value in defaults.items()
        )
    ):
        raise ValueError(invalid)
    fields = document.get("deployment_export_fields")
    if not isinstance(fields, dict) or not 1 <= len(fields) <= 1024:
        raise ValueError(invalid)
    parsed: dict[str, dict[str, object]] = {}
    for environment_name, field in fields.items():
        if not isinstance(field, dict):
            raise ValueError(invalid)
        field_name = field.get("field_name")
        group = field.get("group")
        input_kind, local_path, value_kind = (field.get(key) for key in ("input_kind", "local_path", "value_kind"))
        keys = {"field_name", "group", "input_kind", "local_path", "value_kind"}
        if value_kind == "literal":
            keys.add("allowed_values")
        if (
            set(field) != keys
            or not isinstance(field_name, str)
            or _RUNTIME_CONFIG_FIELD_NAME_PATTERN.fullmatch(field_name) is None
            or len(field_name) + len(RUNTIME_CONFIG_ENVIRONMENT_PREFIX) > 128
            or environment_name != runtime_config_environment_name(field_name)
            or not isinstance(group, str)
            or re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,63}", group) is None
            or input_kind not in ("value", "secret_value", "secret_file_reference")
            or type(local_path) is not bool
            or value_kind not in ("omitted", "path_reference", "boolean", "integer", "number", "literal")
            or (input_kind == "secret_value" and value_kind != "omitted")
            or (input_kind == "secret_file_reference" and not local_path)
            or (value_kind == "path_reference" and not local_path)
            or (local_path and value_kind not in ("omitted", "path_reference"))
        ):
            raise ValueError(invalid)
        if value_kind == "literal":
            choices = field["allowed_values"]
            if (
                not isinstance(choices, list)
                or not 1 <= len(choices) <= 128
                or any(type(value) not in {str, int, bool} for value in choices)
                or any(
                    isinstance(value, str) and (len(value) > 256 or any(ord(c) < 32 or ord(c) == 127 for c in value))
                    for value in choices
                )
            ):
                raise ValueError(invalid)
        parsed[environment_name] = dict(field)
    return dict(defaults), parsed


def parse_runtime_config_boolean_text(value: str) -> bool:
    """按 Settings 环境字符串合同解析布尔值。

    参数:
        value（str）表示 env 文件保留的原始字段文本；布尔文本不接受首尾空白。

    返回:
        bool: Pydantic Settings 对字符串布尔输入接受的真或假。

    异常:
        ValueError: 输入不是 Settings 接受的 ASCII 布尔文本时抛出。

    治理:
        Settings 的前置 validator 与不导入应用层的部署证据投影共同调用本函数，避免活动 env 被
        另一个、更窄的布尔语法解释。
    """

    if not isinstance(value, str):
        raise ValueError("运行配置布尔值必须是字符串")
    try:
        return _RUNTIME_CONFIG_BOOLEAN_TEXT_VALUES[value.lower()]
    except KeyError as exc:
        raise ValueError("运行配置布尔文本非法") from exc


def parse_runtime_config_integer_text(value: str) -> int:
    """按 Settings 环境字符串合同解析十进制整数。

    参数:
        value（str）表示 env 文件保留的原始字段文本。

    返回:
        int: 去除外层空白、符号、前导零与合法数字分隔符后的整数。

    异常:
        ValueError: 输入不是 Settings 接受的十进制整数字符串时抛出。

    边界:
        允许 Pydantic 整数字符串已有的首尾空白、符号、前导零、数字间单下划线和全零小数部分；
        调用字段的原有 ``ge``/``le`` 约束仍负责业务范围。
    """

    if not isinstance(value, str):
        raise ValueError("运行配置整数值必须是字符串")
    normalized = value.strip()
    if _RUNTIME_CONFIG_INTEGER_TEXT_PATTERN.fullmatch(normalized) is None:
        raise ValueError("运行配置整数文本非法")
    integer_part = normalized.partition(".")[0].replace("_", "")
    return int(integer_part, 10)


def _identity_parser(value: str) -> str:
    """保留无需规范化的部署输入文本。

    参数:
        value（str）表示已经由上层确认边界、只需原样投影的输入。

    返回:
        str: 与输入完全相同的文本，供统一解析接口继续校验。
    """

    return value


def _strip_parser(value: str) -> str:
    """移除部署输入两端的空白字符。

    参数:
        value（str）表示尚未规范化的操作者输入。

    返回:
        str: 去除两端空白后的文本，内部字符保持不变。
    """

    return value.strip()


def _absolute_path_parser(value: str) -> str:
    """把部署路径限定为非根规范绝对路径。

    参数:
        value（str）表示 Profile 或派生配置中的路径文本。

    返回:
        str: 与操作系统规范形式完全一致的绝对路径。

    异常:
        ValueError: 路径不是绝对路径、包含可消解片段或直接指向文件系统根时抛出。
    """

    candidate = Path(value)
    if (
        not candidate.is_absolute()
        or str(candidate) != os.path.normpath(str(candidate))
        or candidate.parent == candidate
    ):
        raise ValueError("必须是非根规范绝对路径")
    return str(candidate)


def _ipv4_networks_parser(value: str) -> str:
    """规范化一个非空 IPv4 网络闭集。

    参数:
        value（str）表示以空白分隔的严格 IPv4 CIDR 文本。

    返回:
        str: 保持输入顺序并以单个空格连接的规范 CIDR 集合。

    异常:
        ValueError: 集合为空、CIDR 非法或包含主机位时抛出。
    """

    tokens = tuple(value.split())
    if not tokens:
        raise ValueError("网络闭集不能为空")
    return " ".join(str(ipaddress.IPv4Network(token, strict=True)) for token in tokens)


def _edge_sources_parser(value: str) -> str:
    """共同来源白名单只登记唯一 IPv4 单主机，不接受网段扩权。"""
    canonical = _ipv4_networks_parser(value)
    sources = canonical.split(" ")
    if len(sources) != len(set(sources)) or any(ipaddress.IPv4Network(source).prefixlen != 32 for source in sources):
        raise ValueError("访问来源必须为不重复的 IPv4 /32 地址")
    return canonical


def _public_bindings_parser(value: str) -> str:
    """校验 Profile 监听对结构；正式宿主地址和来源关系再由边缘合同裁决。"""
    entries = loads_strict_json(value)
    if not isinstance(entries, list) or not entries:
        raise ValueError("公共监听必须是非空 JSON 数组")
    seen = set()
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) != {"bind_ipv4", "port"}:
            raise ValueError("公共监听只接受 bind_ipv4 和 port")
        address, port = entry["bind_ipv4"], entry["port"]
        if (not isinstance(address, str) or str(ipaddress.IPv4Address(address)) != address
                or type(port) is not int or not 1 <= port <= 65535 or (address, port) in seen):
            raise ValueError("公共监听必须是唯一 IPv4 和合法端口对")
        seen.add((address, port))
    return json.dumps(entries, separators=(",", ":"))


def _build_source_parser(value: str) -> str:
    """校验并规范化可选的单一构建仓库 URL。

    参数:
        value（str）表示可为空的单一 HTTP(S) URL。

    返回:
        str: 空输入返回空串；其他输入返回去除两端空白后的 URL。

    异常:
        ValueError: 输入包含空格、控制字符或不安全的 URL 组件时抛出。
    """

    normalized = value.strip()
    if not normalized:
        return ""
    if any(ord(character) < 32 or ord(character) == 127 for character in normalized):
        raise ValueError("构建源包含非法控制字符")
    if " " in normalized:
        raise ValueError("构建源必须是单一 URL")
    parsed = urlsplit(normalized)
    try:
        parsed_port = parsed.port
    except ValueError as exc:
        raise ValueError("构建源端口非法") from exc
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.netloc.endswith(":")
        or (parsed_port is not None and not 1 <= parsed_port <= 65_535)
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("构建源必须是无凭据、query 和 fragment 的 HTTP(S) URL")
    return normalized


def _required_validator(value: str) -> None:
    """拒绝必须配置但解析后为空的值。

    参数:
        value（str）表示已经完成类型规范化的部署输入。

    异常:
        ValueError: 规范化结果为空时抛出。
    """

    if not value:
        raise ValueError("值不能为空")


def _optional_validator(_value: str) -> None:
    """接受允许缺省的规范化部署输入。

    参数:
        _value（str）表示可为空且无需额外语义校验的输入。
    """

    return


@dataclass(frozen=True)
class DeploymentInputSpec:
    """一个不属于 Settings 字段的部署控制输入。

    属性:
        name: 稳定配置键名。
        exposure: ``profile`` 表示由操作者维护且进入 resolved env；``profile_only`` 表示只供控制器
            派生其他值；``derived`` 表示禁止出现在 Profile，只能由 plan 生成。
        required: Profile 或 resolved env 中是否必须得到非空值。
        role: 控制器需要按职责引用该字段时使用的唯一稳定角色。
        edge_exposure_field: 独立边缘入口应把错误投影到的正式暴露语义字段。
    """

    name: str
    exposure: DeploymentInputExposure
    required: bool
    value_kind: DeploymentValueKind = "opaque"
    role: DeploymentInputRole | None = None
    backend_environment_name: str | None = None
    derived_value_kind: DeploymentDerivedValueKind | None = None
    parser: DeploymentValueParser = _identity_parser
    validator: DeploymentValueValidator = _optional_validator
    edge_exposure_field: DeploymentEdgeExposureField | None = None

    def parse(self, value: str) -> str:
        """解析、规范化并校验一个不受信任的输入值。

        参数:
            value（str）表示当前规格对应的 Profile 或派生输入文本。

        返回:
            str: 同时通过当前解析器和校验器的规范文本。

        异常:
            ValueError: 输入不满足当前字段的类型或业务约束时抛出。
        """

        parsed = self.parser(value)
        self.validator(parsed)
        return parsed


@dataclass(frozen=True)
class DeploymentSecretBinding:
    """一个 Settings 私密输入从宿主文件到 Compose Secret 的完整绑定。

    属性:
        settings_field_name: 唯一 Settings 目标字段。
        settings_input_kind: 字段接收 Secret 值还是 Secret 文件引用。
        host_environment_name: resolved env 中保存宿主路径的键。
        runtime_environment_name: backend 容器中的规范 ``*_FILE`` 环境键。
        compose_source_name: Compose 顶层 Secret 资源名。
        target_name: backend 中央 Secret 挂载根下的目标文件名。
        canonical_file_name: 对应 Secret 根下的规范文件名；实例存储秘密使用实例控制目录中的独立根。
        allow_empty: 未启用可选上游时是否允许空占位文件。
        postgres_profile_role: PG 安装器生成的运行角色键；其他 Secret 不声明该字段。
        instance_owned: 是否由实例存储初始化交付，禁止从跨实例共享 Secret 根继承。
    """

    settings_field_name: str
    settings_input_kind: SecretSettingsInputKind
    content_kind: DeploymentSecretContentKind
    host_environment_name: str
    runtime_environment_name: str
    compose_source_name: str
    target_name: str
    canonical_file_name: str
    allow_empty: bool
    postgres_profile_role: str | None = None
    instance_owned: bool = False
    owner_uid: int = RUNTIME_UID
    owner_gid: int = RUNTIME_GID
    mode: int = 0o400
    max_bytes: int = 16 * 1024
    parent_owner_uid: int = CONTROL_UID
    parent_owner_gid: int = RUNTIME_GID
    parent_mode: int = 0o710

    def __post_init__(self) -> None:
        """校验宿主文件身份、权限和应用读取上限的基础不变量。"""

        if (
            type(self.allow_empty) is not bool
            or type(self.instance_owned) is not bool
            or (self.content_kind in {"postgres_profile", "backup_key"}) != self.instance_owned
            or (self.content_kind == "postgres_profile") != (self.postgres_profile_role is not None)
            or (self.postgres_profile_role is not None and (
                not isinstance(self.postgres_profile_role, str) or not self.postgres_profile_role.isidentifier()
            ))
            or any(
                type(identifier) is not int or identifier < 0
                for identifier in (
                    self.owner_uid,
                    self.owner_gid,
                    self.parent_owner_uid,
                    self.parent_owner_gid,
                )
            )
            or type(self.mode) is not int
            or not 0 <= self.mode <= 0o777
            or type(self.parent_mode) is not int
            or not 0 <= self.parent_mode <= 0o777
            or type(self.max_bytes) is not int
            or not 1 <= self.max_bytes <= 64 * 1024
        ):
            raise ValueError("部署 Secret 宿主文件身份契约非法")

    def host_path(self, *, instance_root: Path, shared_root: Path | None = None) -> Path:
        """按声明的归属解析文件位置；实例初始化与部署投影共用，不读取文件。"""
        if self.instance_owned:
            return instance_root / LOCAL_CONTROL_PATH / "postgres-secrets" / self.canonical_file_name
        if shared_root is None:
            raise ValueError("共享 Secret 缺少显式根目录")
        return shared_root / self.canonical_file_name


@dataclass(frozen=True)
class DeploymentTlsBinding:
    """一个边缘 TLS 文件从宿主环境到容器目标的完整绑定。"""

    role: DeploymentTlsRole
    policy_host_environment_field: str
    policy_container_path_field: str
    policy_host_mode_field: str
    policy_max_bytes_field: str
    policy_gateway_owner_field: str
    host_environment_name: str
    container_path: str
    canonical_file_name: str
    host_owner_uid: int
    host_owner_gid: int
    host_mode: int
    requires_gateway_user_owner: bool = False
    max_bytes: int = 64 * 1024

    def __post_init__(self) -> None:
        """校验 TLS owner、权限、大小和 gateway 运行身份引用。"""

        if (
            self.host_owner_uid < 0
            or self.host_owner_gid < 0
            or not 0 <= self.host_mode <= 0o777
            or self.max_bytes <= 0
            or (
                self.requires_gateway_user_owner
                and (
                    self.host_owner_uid,
                    self.host_owner_gid,
                )
                != (RUNTIME_UID, RUNTIME_GID)
            )
        ):
            raise ValueError("部署 TLS 宿主文件身份契约非法")


@dataclass(frozen=True)
class DeploymentEdgePublicIdentityBinding:
    """正式 TLS 公共身份文档在生产宿主上的完整文件合同。"""

    canonical_file_name: str
    owner_uid: int
    owner_gid: int
    mode: int
    max_bytes: int

    def __post_init__(self) -> None:
        """校验公共身份文件名、所有者、权限和读取上限。"""

        if (
            not self.canonical_file_name
            or PurePosixPath(self.canonical_file_name).name != self.canonical_file_name
            or self.owner_uid < 0
            or self.owner_gid < 0
            or not 0 <= self.mode <= 0o777
            or self.max_bytes <= 0
        ):
            raise ValueError("部署 TLS 公共身份文件合同非法")


def _plugin_configuration_path_parser(value: str) -> str:
    """插件期望配置固定使用独立目录中的 plugins.json，目录整体挂载以支持原子轮换。"""
    result = _absolute_path_parser(value)
    if Path(result).name != "plugins.json":
        raise ValueError("插件期望配置文件名必须为 plugins.json")
    return result


DEPLOYMENT_INPUT_SPECS: Final[tuple[DeploymentInputSpec, ...]] = (
    DeploymentInputSpec(
        "DEPLOYMENT_PROFILE_SCHEMA",
        "profile_only",
        True,
        role="profile_schema",
        parser=_strip_parser,
        validator=_required_validator,
    ),
    DeploymentInputSpec(
        "DEPLOYMENT_ROOT",
        "profile_only",
        True,
        role="deployment_root",
        value_kind="absolute_path",
        parser=_absolute_path_parser,
        validator=_required_validator,
    ),
    DeploymentInputSpec(
        "DEPLOY_COMMAND_NAME",
        "profile_only",
        True,
        role="command_name",
        parser=parse_deployment_command_name,
        validator=_required_validator,
    ),
    DeploymentInputSpec(
        "DEPLOY_NETWORK_CIDR",
        "profile_only",
        True,
        role="network_cidr",
        parser=parse_deployment_network_cidr,
        validator=_required_validator,
    ),
    DeploymentInputSpec(
        "AI_INSTANCE_ROOT",
        "profile",
        True,
        role="instance_root",
        value_kind="absolute_path",
        parser=_absolute_path_parser,
        validator=_required_validator,
    ),
    DeploymentInputSpec(
        "DEPLOY_SECRET_ROOT",
        "profile_only",
        True,
        role="secret_root",
        value_kind="absolute_path",
        parser=_absolute_path_parser,
        validator=_required_validator,
    ),
    DeploymentInputSpec(
        "DEPLOY_EDGE_TLS_ROOT",
        "profile_only",
        True,
        role="edge_tls_root",
        value_kind="absolute_path",
        parser=_absolute_path_parser,
        validator=_required_validator,
    ),
    DeploymentInputSpec(
        "DEPLOY_KNOWLEDGE_INSTALLATION",
        "profile_only",
        True,
        role="knowledge_installation",
        value_kind="absolute_file_path",
        parser=_absolute_path_parser,
        validator=_required_validator,
    ),
    DeploymentInputSpec(
        "DEPLOY_PROTECTED_INSTANCES_FILE",
        "profile_only",
        True,
        role="protected_instances_file",
        value_kind="absolute_file_path",
        parser=_absolute_path_parser,
        validator=_required_validator,
    ),
    DeploymentInputSpec(
        "PLUGIN_CONFIGURATION_HOST_FILE",
        "profile",
        True,
        role="plugin_configuration_file",
        value_kind="absolute_file_path",
        parser=_plugin_configuration_path_parser,
        validator=_required_validator,
    ),
    DeploymentInputSpec(
        "PLUGIN_CONFIGURATION_HOST_ROOT",
        "derived",
        True,
        derived_value_kind="plugin_configuration_root",
    ),
    DeploymentInputSpec(
        "APP_PUBLIC_BINDINGS",
        "profile",
        True,
        role="public_bindings",
        value_kind="public_bindings",
        edge_exposure_field="bindings",
        parser=_public_bindings_parser,
        validator=_required_validator,
    ),
    DeploymentInputSpec(
        "EDGE_ALLOWED_SOURCE_CIDRS",
        "profile",
        True,
        role="edge_source_cidrs",
        value_kind="ipv4_networks",
        edge_exposure_field="source_cidr",
        parser=_edge_sources_parser,
        validator=_required_validator,
    ),
    DeploymentInputSpec(
        "OFFLINE_ASSET_ROOT",
        "profile_only",
        False,
        value_kind="absolute_path",
        parser=lambda value: _absolute_path_parser(value) if value else "",
    ),
    DeploymentInputSpec(
        "GO_MODULE_PROXY_URL",
        "profile",
        False,
        value_kind="build_source",
        parser=_build_source_parser,
    ),
    DeploymentInputSpec(
        "APP_BUILD_COMMIT",
        "derived",
        True,
        derived_value_kind="build_commit",
    ),
    DeploymentInputSpec(
        "APP_BUILD_TIME",
        "derived",
        True,
        derived_value_kind="build_time",
    ),
    DeploymentInputSpec(
        "APP_BUILD_RECIPE_DIGEST",
        "derived",
        True,
        derived_value_kind="build_recipe_digest",
    ),
    DeploymentInputSpec(
        "APP_IMAGE_TAG",
        "derived",
        True,
        derived_value_kind="image_tag",
    ),
    DeploymentInputSpec(
        "APP_COMPOSE_PROJECT_NAME",
        "derived",
        True,
        derived_value_kind="compose_project",
    ),
    DeploymentInputSpec("DEPLOYMENT_INSTANCE_ID", "derived", True, derived_value_kind="deployment_instance_id"),
    DeploymentInputSpec("APP_BACKEND_IPV4_ADDRESS", "derived", True, derived_value_kind="backend_ipv4"),
    DeploymentInputSpec("APP_GATEWAY_IPV4_ADDRESS", "derived", True, derived_value_kind="gateway_ipv4"),
    DeploymentInputSpec("APP_NETWORK_CIDR", "derived", True, derived_value_kind="network_cidr"),
    DeploymentInputSpec(
        "AI_APPLICATION_STATE_HOST_DIR",
        "derived",
        True,
        derived_value_kind="application_state",
    ),
    DeploymentInputSpec(
        "LYRAFLOCK_AI_STORAGE_GENERATION",
        "derived",
        True,
        backend_environment_name="LYRAFLOCK_AI_STORAGE_GENERATION",
        derived_value_kind="storage_generation",
    ),
)


DEPLOYMENT_SECRET_BINDINGS: Final[tuple[DeploymentSecretBinding, ...]] = (
    DeploymentSecretBinding(
        settings_field_name="conversation_postgres_secret_file",
        settings_input_kind="secret_file_reference",
        content_kind="postgres_profile",
        host_environment_name="APP_CORE_POSTGRES_HOST_FILE",
        runtime_environment_name="LYRAFLOCK_AI_CONVERSATION_POSTGRES_SECRET_FILE",
        compose_source_name="app_core_postgres",
        target_name="app_core_postgres",
        canonical_file_name="app_core_postgres",
        allow_empty=False,
        postgres_profile_role="app_core",
        instance_owned=True,
    ),
    DeploymentSecretBinding(
        settings_field_name="wb_identity_postgres_secret_file",
        settings_input_kind="secret_file_reference",
        content_kind="postgres_profile",
        host_environment_name="WB_IDENTITY_POSTGRES_HOST_FILE",
        runtime_environment_name="LYRAFLOCK_AI_WB_IDENTITY_POSTGRES_SECRET_FILE",
        compose_source_name="wb_identity_postgres",
        target_name="wb_identity_postgres",
        canonical_file_name="wb_identity_postgres",
        allow_empty=False,
        postgres_profile_role="wb_identity",
        instance_owned=True,
    ),
    DeploymentSecretBinding(
        settings_field_name="wb_upload_postgres_secret_file",
        settings_input_kind="secret_file_reference",
        content_kind="postgres_profile",
        host_environment_name="WB_UPLOAD_POSTGRES_HOST_FILE",
        runtime_environment_name="LYRAFLOCK_AI_WB_UPLOAD_POSTGRES_SECRET_FILE",
        compose_source_name="wb_upload_postgres",
        target_name="wb_upload_postgres",
        canonical_file_name="wb_upload_postgres",
        allow_empty=False,
        postgres_profile_role="wb_upload",
        instance_owned=True,
    ),
    DeploymentSecretBinding(
        settings_field_name="wb_ocr_postgres_secret_file",
        settings_input_kind="secret_file_reference",
        content_kind="postgres_profile",
        host_environment_name="WB_OCR_POSTGRES_HOST_FILE",
        runtime_environment_name="LYRAFLOCK_AI_WB_OCR_POSTGRES_SECRET_FILE",
        compose_source_name="wb_ocr_postgres",
        target_name="wb_ocr_postgres",
        canonical_file_name="wb_ocr_postgres",
        allow_empty=False,
        postgres_profile_role="wb_ocr",
        instance_owned=True,
    ),
    DeploymentSecretBinding(
        settings_field_name="storage_backup_key_file",
        settings_input_kind="secret_file_reference",
        content_kind="backup_key",
        host_environment_name="STORAGE_BACKUP_KEY_HOST_FILE",
        runtime_environment_name="LYRAFLOCK_AI_STORAGE_BACKUP_KEY_FILE",
        compose_source_name="storage_backup_key",
        target_name="storage_backup_key",
        canonical_file_name="storage_backup.key",
        allow_empty=False,
        instance_owned=True,
    ),
    DeploymentSecretBinding(
        settings_field_name="model_gateway_credential_file",
        settings_input_kind="secret_file_reference",
        content_kind="provider_credential",
        host_environment_name="MODEL_GATEWAY_CREDENTIAL_HOST_FILE",
        runtime_environment_name="LYRAFLOCK_AI_MODEL_GATEWAY_CREDENTIAL_FILE",
        compose_source_name="model_gateway_credential",
        target_name="model_gateway_credential",
        canonical_file_name="model_gateway_credential",
        allow_empty=True,
    ),
)


DEPLOYMENT_TLS_BINDINGS: Final[tuple[DeploymentTlsBinding, ...]] = (
    DeploymentTlsBinding(
        role="certificate",
        policy_host_environment_field="certificate_host_environment",
        policy_container_path_field="certificate_container_path",
        policy_host_mode_field="certificate_host_mode",
        policy_max_bytes_field="certificate_max_bytes",
        policy_gateway_owner_field="certificate_requires_gateway_user_owner",
        host_environment_name="EDGE_TLS_SERVER_CERT_HOST_FILE",
        container_path="/run/lyraflock-ai-edge-tls/server.crt",
        canonical_file_name="server.crt",
        host_owner_uid=CONTROL_UID,
        host_owner_gid=CONTROL_GID,
        host_mode=0o444,
    ),
    DeploymentTlsBinding(
        role="private_key",
        policy_host_environment_field="private_key_host_environment",
        policy_container_path_field="private_key_container_path",
        policy_host_mode_field="private_key_host_mode",
        policy_max_bytes_field="private_key_max_bytes",
        policy_gateway_owner_field="private_key_requires_gateway_user_owner",
        host_environment_name="EDGE_TLS_SERVER_KEY_HOST_FILE",
        container_path="/run/lyraflock-ai-edge-tls/server.key",
        canonical_file_name="server.key",
        host_owner_uid=RUNTIME_UID,
        host_owner_gid=RUNTIME_GID,
        host_mode=0o400,
        requires_gateway_user_owner=True,
    ),
)


DEPLOYMENT_EDGE_PUBLIC_IDENTITY_BINDING: Final[DeploymentEdgePublicIdentityBinding] = (
    DeploymentEdgePublicIdentityBinding(
        canonical_file_name="server.identity.json",
        owner_uid=CONTROL_UID,
        owner_gid=CONTROL_GID,
        mode=0o400,
        max_bytes=1024,
    )
)


def deployment_input_specs_by_name() -> dict[str, DeploymentInputSpec]:
    """返回经重复键检查的部署输入快照。

    返回:
        dict[str, DeploymentInputSpec]: 以稳定环境键索引的完整输入规格副本。
    """

    result: dict[str, DeploymentInputSpec] = {}
    derived_kinds: set[str] = set()
    roles: set[str] = set()
    edge_exposure_fields: set[DeploymentEdgeExposureField] = set()
    for spec in DEPLOYMENT_INPUT_SPECS:
        if spec.name in result:
            raise RuntimeError(f"部署输入重复登记: {spec.name}")
        if (spec.exposure == "derived") != (spec.derived_value_kind is not None):
            raise RuntimeError(f"部署输入派生语义未闭合: {spec.name}")
        if spec.derived_value_kind is not None:
            if spec.derived_value_kind in derived_kinds:
                raise RuntimeError(f"部署输入派生语义重复登记: {spec.name}")
            derived_kinds.add(spec.derived_value_kind)
        if spec.role is not None:
            if spec.role in roles:
                raise RuntimeError(f"部署输入职责重复登记: {spec.role}")
            roles.add(spec.role)
        if spec.edge_exposure_field is not None:
            if spec.exposure != "profile" or spec.role is None or spec.edge_exposure_field in edge_exposure_fields:
                raise RuntimeError(f"正式边缘输入投影非法或重复: {spec.name}")
            edge_exposure_fields.add(spec.edge_exposure_field)
        result[spec.name] = spec
    if edge_exposure_fields != set(get_args(DeploymentEdgeExposureField)):
        raise RuntimeError("正式边缘输入投影没有覆盖语义字段闭集")
    return result


def deployment_input_specs_by_role() -> dict[DeploymentInputRole, DeploymentInputSpec]:
    """返回部署控制职责到环境键规格的唯一映射。

    返回:
        dict[DeploymentInputRole, DeploymentInputSpec]: 每种已登记控制职责对应的唯一输入规格。
    """

    by_name = deployment_input_specs_by_name()
    return {spec.role: spec for spec in by_name.values() if spec.role is not None}


def deployment_edge_exposure_specs() -> dict[DeploymentEdgeExposureField, DeploymentInputSpec]:
    """返回正式边缘语义字段到部署输入规格的唯一投影。

    返回:
        dict[DeploymentEdgeExposureField, DeploymentInputSpec]: 已通过完整性和唯一性校验的字段规格。
    """

    by_name = deployment_input_specs_by_name()
    return {spec.edge_exposure_field: spec for spec in by_name.values() if spec.edge_exposure_field is not None}


def deployment_secret_bindings_by_field() -> dict[str, DeploymentSecretBinding]:
    """返回经全部稳定标识闭合检查的 Secret 字段绑定快照。

    返回:
        dict[str, DeploymentSecretBinding]: 以 Settings 字段名索引的 Secret 绑定副本。
    """

    result: dict[str, DeploymentSecretBinding] = {}
    dimensions: tuple[tuple[str, ...], ...] = (
        tuple(item.host_environment_name for item in DEPLOYMENT_SECRET_BINDINGS),
        tuple(item.runtime_environment_name for item in DEPLOYMENT_SECRET_BINDINGS),
        tuple(item.compose_source_name for item in DEPLOYMENT_SECRET_BINDINGS),
        tuple(item.target_name for item in DEPLOYMENT_SECRET_BINDINGS),
        tuple(item.canonical_file_name for item in DEPLOYMENT_SECRET_BINDINGS),
    )
    if any(len(values) != len(set(values)) for values in dimensions):
        raise RuntimeError("部署 Secret 绑定的环境键、Compose 名称、目标或文件名发生复用")
    for binding in DEPLOYMENT_SECRET_BINDINGS:
        if binding.settings_field_name in result:
            raise RuntimeError(f"Settings 私密字段重复登记: {binding.settings_field_name}")
        if (
            (
                binding.content_kind == "backup_key"
                and (binding.settings_input_kind != "secret_file_reference" or binding.allow_empty)
            )
            or (
                binding.content_kind == "provider_credential"
                and (binding.settings_input_kind != "secret_file_reference" or not binding.allow_empty)
            )
            or (
                binding.content_kind == "postgres_profile"
                and (binding.settings_input_kind != "secret_file_reference" or binding.allow_empty)
            )
        ):
            raise RuntimeError(f"部署 Secret 内容语义与输入/空值策略不一致: " f"{binding.settings_field_name}")
        result[binding.settings_field_name] = binding
    return result


def deployment_input_specs_by_derived_value_kind() -> (
    dict[
        DeploymentDerivedValueKind,
        DeploymentInputSpec,
    ]
):
    """返回 plan 派生语义到环境键规格的唯一映射。

    返回:
        dict[DeploymentDerivedValueKind, DeploymentInputSpec]: 每种派生职责对应的唯一输入规格。
    """

    by_name = deployment_input_specs_by_name()
    return {spec.derived_value_kind: spec for spec in by_name.values() if spec.derived_value_kind is not None}


def deployment_tls_bindings_by_role() -> (
    dict[
        DeploymentTlsRole,
        DeploymentTlsBinding,
    ]
):
    """返回经环境键、目标和文件名闭合检查的 TLS 绑定目录。

    返回:
        dict[DeploymentTlsRole, DeploymentTlsBinding]: 以证书职责索引的 TLS 绑定副本。
    """

    result: dict[DeploymentTlsRole, DeploymentTlsBinding] = {}
    environments: set[str] = set()
    targets: set[str] = set()
    file_names: set[str] = set()
    for binding in DEPLOYMENT_TLS_BINDINGS:
        if (
            binding.role in result
            or binding.host_environment_name in environments
            or binding.container_path in targets
            or binding.canonical_file_name in file_names
            or not binding.container_path.startswith("/")
            or binding.container_path.rsplit("/", 1)[-1] != binding.canonical_file_name
            or binding.host_mode < 0
            or binding.host_mode > 0o777
            or binding.max_bytes <= 0
            or type(binding.requires_gateway_user_owner) is not bool
        ):
            raise RuntimeError("部署 TLS 角色、环境键、容器目标或规范文件名未闭合")
        result[binding.role] = binding
        environments.add(binding.host_environment_name)
        targets.add(binding.container_path)
        file_names.add(binding.canonical_file_name)
    return result


__all__ = [
    "DeploymentInputExposure",
    "DeploymentEdgeExposureField",
    "DeploymentInputRole",
    "DeploymentDerivedValueKind",
    "DeploymentValueKind",
    "SecretSettingsInputKind",
    "DeploymentSecretContentKind",
    "DeploymentTlsRole",
    "DeploymentValueParser",
    "DeploymentValueValidator",
    "DEPLOYMENT_PROFILE_SCHEMA",
    "RUNTIME_CONFIGURATION_DEPLOYMENT_SCHEMA",
    "DEPLOYMENT_SAFE_REFERENCE_PATTERN_TEXT",
    "RUNTIME_CONFIG_ENVIRONMENT_PREFIX",
    "runtime_config_environment_name",
    "parse_runtime_configuration_deployment",
    "parse_runtime_config_boolean_text",
    "parse_runtime_config_integer_text",
    "DeploymentInputSpec",
    "DeploymentSecretBinding",
    "DeploymentTlsBinding",
    "DeploymentEdgePublicIdentityBinding",
    "DEPLOYMENT_INPUT_SPECS",
    "DEPLOYMENT_SECRET_BINDINGS",
    "DEPLOYMENT_TLS_BINDINGS",
    "DEPLOYMENT_EDGE_PUBLIC_IDENTITY_BINDING",
    "deployment_input_specs_by_name",
    "deployment_input_specs_by_role",
    "deployment_edge_exposure_specs",
    "deployment_secret_bindings_by_field",
    "deployment_input_specs_by_derived_value_kind",
    "deployment_tls_bindings_by_role",
]
