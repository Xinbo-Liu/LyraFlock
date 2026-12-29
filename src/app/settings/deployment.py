"""运行配置环境键、值来源和容器部署暴露合同的唯一派生边界。

本模块从 Settings 字段 Schema 派生键集合与部署规则，不读取进程环境或 Secret 文件。
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from types import MappingProxyType
from typing import Final, Literal

from pydantic import TypeAdapter, ValidationError

from agent_contracts.deployment.configuration import (
    DEPLOYMENT_SECRET_BINDINGS,
    DeploymentSecretBinding,
    runtime_config_environment_name,
)
from agent_contracts.foundation.enumeration import parse_str_enum
from app.settings.diagnostics import config_input_kind
from app.settings.field_metadata import (
    _CONFIG_COMPOSE_MANAGED_VALUE_KIND_METADATA_KEY,
    _CONFIG_DEPLOYMENT_DEFAULT_METADATA_KEY,
    _CONFIG_DEPLOYMENT_EXPOSURE_METADATA_KEY,
    _CONFIG_DEPLOYMENT_REASON_METADATA_KEY,
    ConfigComposeManagedValueKind,
    ConfigDeploymentExposure,
    ConfigDeploymentRule,
    ConfigDeploymentTarget,
    ConfigInputKind,
)
from app.settings.models import Settings

type ConfigValueSource = Literal["default", "environment", "secret_file"]

_DEFAULT_VALUE_SOURCE: Final[ConfigValueSource] = "default"
_ENVIRONMENT_VALUE_SOURCE: Final[ConfigValueSource] = "environment"
_SECRET_FILE_VALUE_SOURCE: Final[ConfigValueSource] = "secret_file"


def config_environment_name(field_name: str) -> str:
    """返回一个 Settings 字段的规范直接环境变量名。

    参数:
        field_name（str）表示已经存在于 :attr:`Settings.model_fields` 的配置字段名。

    返回:
        str: 由统一前缀与字段名机械派生的 ``LYRAFLOCK_AI_*`` 环境变量名。

    异常:
        RuntimeError: 字段不存在时抛出，禁止生成器或部署门禁为未知字段构造看似合法的键名。
    """

    if field_name not in Settings.model_fields:
        raise RuntimeError(f"运行配置环境变量引用未知字段: {field_name}")
    return runtime_config_environment_name(field_name)


def config_value_sources(field_name: str) -> tuple[ConfigValueSource, ...]:
    """派生一个 Settings 字段实际支持的值来源。

    参数:
        field_name（str）表示已经存在于 :attr:`Settings.model_fields` 的配置字段名。

    返回:
        tuple[ConfigValueSource, ...]: 按环境、Secret 文件、默认值顺序排列的非空来源集合。

    异常:
        RuntimeError: 字段不存在，或补充环境入口引用未知字段时抛出。

    安全不变量:
        来源由字段必填性与统一补充环境入口派生，不根据 ``token``、``secret`` 或 ``file`` 等字段名片段
        猜测。``secret_file`` 表示补充入口读取文件内容；``SECRET_FILE_REFERENCE`` 字段本身仍由普通环境
        值承载文件路径。
    """

    if field_name not in Settings.model_fields:
        raise RuntimeError(f"运行配置值来源引用未知字段: {field_name}")
    return runtime_config_value_sources()[field_name]


def _config_value_sources_for_field(
    *,
    include_secret_file: bool,
    include_default: bool,
) -> tuple[ConfigValueSource, ...]:
    """按固定优先级构造一个 Settings 字段的不可变来源闭集。

    参数:
        include_secret_file（bool）表示字段是否允许从受控 ``_FILE`` 间接读取敏感材料。
        include_default（bool）表示字段是否声明了可审计的非敏感默认值。

    返回:
        tuple[ConfigValueSource, ...]: 按环境、Secret 文件、默认值优先级排列的允许来源。
    """

    if include_secret_file and include_default:
        return _ENVIRONMENT_VALUE_SOURCE, _SECRET_FILE_VALUE_SOURCE, _DEFAULT_VALUE_SOURCE
    if include_secret_file:
        return _ENVIRONMENT_VALUE_SOURCE, _SECRET_FILE_VALUE_SOURCE
    if include_default:
        return _ENVIRONMENT_VALUE_SOURCE, _DEFAULT_VALUE_SOURCE
    return (_ENVIRONMENT_VALUE_SOURCE,)


def runtime_config_value_sources() -> Mapping[str, tuple[ConfigValueSource, ...]]:
    """一次派生全部 Settings 字段的有序值来源映射。

    返回:
        Mapping[str, tuple[ConfigValueSource, ...]]: 每个字段都包含直接环境来源，并按补充入口注册和
        Pydantic 必填性追加 ``secret_file``、``default`` 的完整只读映射。

    异常:
        RuntimeError: 补充入口注册、目标字段或 Secret 输入语义不闭合时抛出，禁止返回部分来源表。

    治理:
        文档生成器应一次消费本映射，避免逐字段重复验证补充入口；单字段调用方使用
        :func:`config_value_sources` 读取同一真源。
    """

    supplement_fields = {item.settings_field_name for item in _validated_runtime_environment_supplements()}
    sources_by_field: dict[str, tuple[ConfigValueSource, ...]] = {}
    for field_name, field_info in Settings.model_fields.items():
        sources_by_field[field_name] = _config_value_sources_for_field(
            include_secret_file=field_name in supplement_fields,
            include_default=not field_info.is_required(),
        )
    return MappingProxyType(sources_by_field)


def config_deployment_rule(field_name: str) -> ConfigDeploymentRule:
    """读取 Settings 字段声明的容器部署暴露规则。

    参数:
        field_name（str）表示已经存在于 :attr:`Settings.model_fields` 的配置字段名。

    返回:
        ConfigDeploymentRule: 与字段 Schema 同源的暴露方式和例外原因。

    异常:
        RuntimeError: 字段不存在、元数据缺失、暴露方式非法，或例外原因与暴露方式矛盾时抛出。

    约束:
        不为缺失元数据推断例外。未显式声明部署例外的字段属于操作员配置，其他行为必须在字段声明旁说明原因。
    """

    field = Settings.model_fields.get(field_name)
    if field is None:
        raise RuntimeError(f"配置部署规则引用未知字段: {field_name}")
    extra = field.json_schema_extra
    if not isinstance(extra, Mapping):
        raise RuntimeError(f"运行配置字段缺少部署暴露规则: {field_name}")
    raw_exposure: object = extra.get(_CONFIG_DEPLOYMENT_EXPOSURE_METADATA_KEY)
    if not isinstance(raw_exposure, str):
        raise RuntimeError(f"运行配置字段部署暴露方式非法: {field_name}")
    try:
        exposure = ConfigDeploymentExposure(raw_exposure)
    except (TypeError, ValueError) as exc:
        raise RuntimeError(f"运行配置字段部署暴露方式非法: {field_name}") from exc
    raw_reason = extra.get(_CONFIG_DEPLOYMENT_REASON_METADATA_KEY)
    if not isinstance(raw_reason, str):
        raise RuntimeError(f"运行配置字段部署例外原因非法: {field_name}")
    reason = raw_reason
    if reason != reason.strip():
        raise RuntimeError(f"运行配置字段部署例外原因非法: {field_name}")
    if any(ord(character) < 32 or ord(character) == 127 for character in reason):
        raise RuntimeError(f"运行配置字段部署例外原因非法: {field_name}")
    if exposure is ConfigDeploymentExposure.OPERATOR_ENV and reason:
        raise RuntimeError(f"默认操作员配置包含无效部署例外原因: {field_name}")
    if exposure is not ConfigDeploymentExposure.OPERATOR_ENV and not reason:
        raise RuntimeError(f"非默认配置部署暴露方式缺少原因: {field_name}")
    return ConfigDeploymentRule(exposure=exposure, reason=reason)


def config_compose_managed_value_kind(
    field_name: str,
) -> ConfigComposeManagedValueKind | None:
    """读取 Settings 字段声明的 Compose 管理值职责。

    参数:
        field_name（str）表示已经存在于 :attr:`Settings.model_fields` 的配置字段名。

    返回:
        ConfigComposeManagedValueKind | None: Compose 直接供值时返回稳定职责；由外部部署绑定供值或
        非 Compose 管理字段时返回 ``None``。

    异常:
        RuntimeError: 字段不存在、元数据缺失、职责非法或暴露方式不匹配时抛出。
    """

    field = Settings.model_fields.get(field_name)
    if field is None:
        raise RuntimeError(f"Compose 管理值职责引用未知字段: {field_name}")
    extra = field.json_schema_extra
    if not isinstance(extra, Mapping) or _CONFIG_COMPOSE_MANAGED_VALUE_KIND_METADATA_KEY not in extra:
        raise RuntimeError(f"运行配置字段缺少 Compose 管理值职责元数据: {field_name}")
    raw_kind = extra[_CONFIG_COMPOSE_MANAGED_VALUE_KIND_METADATA_KEY]
    rule = config_deployment_rule(field_name)
    if raw_kind is None:
        return None
    try:
        kind = parse_str_enum(ConfigComposeManagedValueKind, raw_kind)
    except (TypeError, ValueError) as exc:
        raise RuntimeError(f"运行配置字段 Compose 管理值职责非法: {field_name}") from exc
    if rule.exposure is not ConfigDeploymentExposure.COMPOSE_MANAGED:
        raise RuntimeError(f"非 Compose 管理字段声明了管理值职责: {field_name}")
    return kind


def runtime_compose_managed_environment_value_kinds() -> Mapping[str, ConfigComposeManagedValueKind]:
    """从 Settings 元数据派生 Compose 直接供值的环境键职责目录。

    返回:
        Mapping[str, ConfigComposeManagedValueKind]: 规范环境键到唯一管理值职责的只读映射。

    异常:
        RuntimeError: 任一职责被多个字段复用时抛出，避免消费者按列表顺序选择字段。
    """

    result: dict[str, ConfigComposeManagedValueKind] = {}
    used_kinds: set[ConfigComposeManagedValueKind] = set()
    for field_name in Settings.model_fields:
        kind = config_compose_managed_value_kind(field_name)
        if kind is None:
            continue
        if kind in used_kinds:
            raise RuntimeError(f"Compose 管理值职责重复登记: {kind.value}")
        used_kinds.add(kind)
        result[config_environment_name(field_name)] = kind
    return MappingProxyType(result)


def runtime_config_deployment_rules() -> Mapping[str, ConfigDeploymentRule]:
    """返回全部 Settings 字段的只读容器部署暴露规则。

    返回:
        Mapping[str, ConfigDeploymentRule]: 字段名到显式部署规则的只读映射。

    异常:
        RuntimeError: 任一字段缺少有效部署规则时抛出，禁止返回部分映射。
    """

    return MappingProxyType({field_name: config_deployment_rule(field_name) for field_name in Settings.model_fields})


def runtime_environment_names() -> frozenset[str]:
    """返回唯一入口接受的项目环境变量名。

    返回:
        frozenset[str]: 所有规范字段环境变量与受支持的 `_FILE` Secret 引用；调用方可用于生成配置文档
        或执行部署静态检查。

    安全不变量:
        返回集合只包含键名，不包含任何环境值或 Secret 文件路径。
    """

    supplements = _validated_runtime_environment_supplements()
    return frozenset(_field_environment_names().values()) | frozenset(
        supplement.runtime_environment_name for supplement in supplements
    )


def runtime_environment_settings_fields() -> Mapping[str, str]:
    """派生每个规范运行环境键最终写入的 Settings 字段。

    返回:
        Mapping[str, str]: 以规范环境键索引的只读字段映射；包含字段直接环境键和受控 Secret 文件补充键。

    异常:
        RuntimeError: 补充入口合同非法时抛出。

    治理:
        部署层需要把容器环境键继续投影到宿主来源时必须消费本映射，不得根据 ``_FILE`` 后缀或字段名
        重新推断补充入口归属。
    """

    bindings = {environment_name: field_name for field_name, environment_name in _field_environment_names().items()}
    for supplement in _validated_runtime_environment_supplements():
        bindings[supplement.runtime_environment_name] = supplement.settings_field_name
    return MappingProxyType(bindings)


def runtime_deployment_environment_names(target: ConfigDeploymentTarget) -> frozenset[str]:
    """从字段元数据派生指定容器部署材料必须包含的规范环境变量全集。

    参数:
        target（ConfigDeploymentTarget）表示待校验的 env.template 或 Compose 材料。

    返回:
        frozenset[str]: 该材料必须精确包含的 ``LYRAFLOCK_AI_*`` 键名，不含值、路径或 Secret 内容。

    异常:
        RuntimeError: 任一 Settings 字段或补充环境键缺少有效部署规则时抛出。

    约束:
        结果由 Settings 字段旁的部署元数据和唯一补充真源共同派生。调用方必须执行全集等式比较，
        不能再维护人工包含关系或排除清单。
    """

    return frozenset(
        environment_name
        for environment_name, rule in runtime_deployment_environment_rules().items()
        if _deployment_rule_includes_target(rule, target)
    )


def runtime_deployment_environment_defaults() -> Mapping[str, str]:
    """派生操作员部署环境的确定性非敏感默认文本。

    返回:
        Mapping[str, str]: 以规范环境键索引、可直接写入无执行语义 env 文件的只读默认值。

    异常:
        RuntimeError: 操作员字段缺少默认值，或默认类型无法形成稳定环境文本时抛出。

    治理:
        Settings 字段元数据是唯一真源；未声明 ``deployment_default`` 时使用基础运行默认，
        声明时使用同字段的正式操作员 Profile 默认。生成的标准库 JSON 和 ``env.template``
        只保存可校验投影；本函数不读取模板，模板不能反向决定默认值。
    """

    fields_by_environment = runtime_environment_settings_fields()
    result: dict[str, str] = {}
    for environment_name in sorted(runtime_deployment_environment_names(ConfigDeploymentTarget.ENV_TEMPLATE)):
        field_name = fields_by_environment.get(environment_name)
        field = Settings.model_fields.get(field_name or "")
        if field is None or field.is_required():
            raise RuntimeError(f"操作员部署字段缺少确定性默认值: {environment_name}")
        extra = field.json_schema_extra
        if not isinstance(extra, Mapping):
            raise RuntimeError(f"操作员部署字段缺少元数据: {environment_name}")
        deployment_default = extra.get(
            _CONFIG_DEPLOYMENT_DEFAULT_METADATA_KEY,
            field.default,
        )
        if type(deployment_default) is not type(field.default):
            raise RuntimeError(f"操作员部署默认值与 Settings default 类型不一致: {environment_name}")
        if field.annotation is None:
            raise RuntimeError(f"操作员部署字段缺少类型注解: {environment_name}")
        field_contract = field.rebuild_annotation()
        try:
            TypeAdapter(field_contract).validate_python(
                deployment_default,
                strict=True,
            )
        except (TypeError, ValidationError) as exc:
            raise RuntimeError(f"操作员部署默认值不满足 Settings 字段约束: {environment_name}") from exc
        result[environment_name] = _deployment_default_text(
            deployment_default,
            environment_name=environment_name,
        )
    return MappingProxyType(result)


def _deployment_default_text(value: object, *, environment_name: str) -> str:
    """把 Settings 默认值投影为规范 env 文本。

    参数:
        value（object）表示 Pydantic 字段声明旁的确定性默认值。
        environment_name（str）表示失败时使用的规范配置键。

    返回:
        str: 布尔、有限数值、字符串或字符串 tuple 的稳定文本。

    异常:
        RuntimeError: 默认值类型、有限性或控制字符不满足部署投影边界时抛出。
    """

    if isinstance(value, bool):
        rendered = "true" if value else "false"
    elif isinstance(value, int):
        rendered = str(value)
    elif isinstance(value, float) and math.isfinite(value):
        rendered = format(value, "g")
    elif isinstance(value, str):
        rendered = value
    elif isinstance(value, tuple) and all(isinstance(item, str) and "," not in item for item in value):
        rendered = ",".join(value)
    else:
        raise RuntimeError(f"操作员部署字段默认值无法投影: {environment_name}")
    if any(character in rendered for character in "\x00\r\n"):
        raise RuntimeError(f"操作员部署字段默认值包含控制字符: {environment_name}")
    return rendered


def runtime_deployment_environment_rules() -> Mapping[str, ConfigDeploymentRule]:
    """返回应用接受的全部规范环境键及其容器部署暴露规则。

    返回:
        Mapping[str, ConfigDeploymentRule]: 包含 Settings 直接环境键和受支持 ``_FILE`` 补充键的只读映射；
        不包含任何环境值、Secret 路径或 Secret 内容。

    异常:
        RuntimeError: 字段元数据或补充环境规则非法、重复或不完整时抛出，禁止返回部分映射。

    用途:
        部署全集测试、配置参考生成器和其他治理入口必须复用本映射，不能分别维护字段例外或补充键清单。
    """

    field_environment_names = _field_environment_names()
    rules = {
        field_environment_names[field_name]: rule for field_name, rule in runtime_config_deployment_rules().items()
    }
    for supplement in _validated_runtime_environment_supplements():
        rules[supplement.runtime_environment_name] = _secret_file_deployment_rule(supplement)
    return MappingProxyType(rules)


def _deployment_rule_includes_target(rule: ConfigDeploymentRule, target: ConfigDeploymentTarget) -> bool:
    """判断一个部署规则是否要求环境变量出现在指定材料中。

    参数:
        rule（ConfigDeploymentRule）表示字段或补充键的部署暴露规则。
        target（ConfigDeploymentTarget）表示待校验的部署材料。

    返回:
        bool: 目标是 env.template 时仅操作员配置返回 ``True``；目标是 Compose 时，操作员配置和
        Compose 管理配置返回 ``True``。
    """

    if target is ConfigDeploymentTarget.ENV_TEMPLATE:
        return rule.exposure is ConfigDeploymentExposure.OPERATOR_ENV
    if target is ConfigDeploymentTarget.COMPOSE:
        return rule.exposure in {
            ConfigDeploymentExposure.OPERATOR_ENV,
            ConfigDeploymentExposure.COMPOSE_MANAGED,
        }
    raise RuntimeError(f"未知配置部署材料目标: {target!r}")


def _secret_file_deployment_rule(binding: DeploymentSecretBinding) -> ConfigDeploymentRule:
    """把 Secret 绑定投影为 Settings 容器环境暴露规则。

    参数:
        binding（DeploymentSecretBinding）表示中央登记的宿主、容器与 Settings 私密字段关系。

    返回:
        ConfigDeploymentRule: 仅允许 Compose 通过 ``*_FILE`` 注入的管理规则。
    """

    return ConfigDeploymentRule(
        exposure=ConfigDeploymentExposure.COMPOSE_MANAGED,
        reason=(f"{binding.settings_field_name} 只由 Compose Secret 文件挂载注入，" "env.template 仅保存宿主文件路径"),
    )


def _validated_runtime_environment_supplements() -> tuple[DeploymentSecretBinding, ...]:
    """校验并返回非 Settings 环境键的唯一补充真源。

    返回:
        tuple[DeploymentSecretBinding, ...]: 已验证环境键、目标 ``SECRET_VALUE`` 字段、来源与部署规则
        完整闭合的补充入口快照。

    异常:
        RuntimeError: 补充键名重复、与字段规范键冲突、目标字段不存在或规则不完整时抛出。

    安全不变量:
        补充项只能描述键名和来源边界，不能携带 Secret 文件路径或 Secret 内容。
    """

    if any(not isinstance(binding, DeploymentSecretBinding) for binding in DEPLOYMENT_SECRET_BINDINGS):
        raise RuntimeError("部署 Secret 绑定类型非法")
    dimensions = (
        tuple(binding.settings_field_name for binding in DEPLOYMENT_SECRET_BINDINGS),
        tuple(binding.host_environment_name for binding in DEPLOYMENT_SECRET_BINDINGS),
        tuple(binding.runtime_environment_name for binding in DEPLOYMENT_SECRET_BINDINGS),
        tuple(binding.compose_source_name for binding in DEPLOYMENT_SECRET_BINDINGS),
        tuple(binding.target_name for binding in DEPLOYMENT_SECRET_BINDINGS),
        tuple(binding.canonical_file_name for binding in DEPLOYMENT_SECRET_BINDINGS),
    )
    if any(len(values) != len(set(values)) for values in dimensions):
        raise RuntimeError("部署 Secret 绑定标识不得重复")
    for binding in DEPLOYMENT_SECRET_BINDINGS:
        if binding.settings_field_name not in Settings.model_fields:
            raise RuntimeError(f"部署 Secret 绑定目标字段未知: {binding.settings_field_name}")
        expected_kind = (
            "secret_value"
            if config_input_kind(binding.settings_field_name) is ConfigInputKind.SECRET_VALUE
            else "secret_file_reference"
        )
        if binding.settings_input_kind != expected_kind:
            raise RuntimeError(f"部署 Secret 绑定输入语义非法: {binding.settings_field_name}")
        if (
            binding.settings_input_kind == "secret_value"
            and not binding.runtime_environment_name.endswith("_FILE")
        ):
            raise RuntimeError(
                "Secret 文件补充环境变量必须以 _FILE 结尾: "
                f"{binding.runtime_environment_name}"
            )
        runtime_field_name = (
            f"{binding.settings_field_name}_file"
            if binding.settings_input_kind == "secret_value"
            else binding.settings_field_name
        )
        try:
            expected_runtime_name = runtime_config_environment_name(runtime_field_name)
        except ValueError as exc:
            raise RuntimeError("运行配置补充环境变量名非法") from exc
        if binding.runtime_environment_name != expected_runtime_name:
            raise RuntimeError("运行配置补充环境变量名非法")
    supplements = tuple(
        binding for binding in DEPLOYMENT_SECRET_BINDINGS if binding.settings_input_kind == "secret_value"
    )
    field_environment_names = frozenset(_field_environment_names().values())
    supplement_names: set[str] = set()
    supplement_targets: list[str] = []
    for supplement in supplements:
        if not isinstance(supplement, DeploymentSecretBinding):
            raise RuntimeError("运行配置补充规则类型非法")
        name = supplement.runtime_environment_name
        if name in field_environment_names or name in supplement_names:
            raise RuntimeError(f"运行配置补充环境变量名重复: {name}")
        if supplement.settings_field_name not in Settings.model_fields:
            raise RuntimeError(f"运行配置补充环境变量目标字段未知: {name}")
        rule = _secret_file_deployment_rule(supplement)
        if (
            not isinstance(rule, ConfigDeploymentRule)
            or not isinstance(rule.exposure, ConfigDeploymentExposure)
            or rule.exposure is ConfigDeploymentExposure.OPERATOR_ENV
            or not isinstance(rule.reason, str)
            or not rule.reason
            or rule.reason != rule.reason.strip()
            or any(ord(character) < 32 or ord(character) == 127 for character in rule.reason)
        ):
            raise RuntimeError(f"运行配置补充环境变量缺少非默认部署原因: {name}")
        if config_input_kind(supplement.settings_field_name) is not ConfigInputKind.SECRET_VALUE:
            raise RuntimeError(f"Secret 文件补充环境变量目标字段输入语义非法: {name}")
        if not Settings.model_fields[supplement.settings_field_name].is_required():
            raise RuntimeError(f"Secret 值字段不得声明代码默认值: {name}")
        if config_deployment_rule(supplement.settings_field_name).exposure is not ConfigDeploymentExposure.RUNTIME_ONLY:
            raise RuntimeError(f"Secret 文件补充环境变量目标字段不得直接暴露到容器部署: {name}")
        supplement_names.add(name)
        supplement_targets.append(supplement.settings_field_name)
    if len(supplement_targets) != len(set(supplement_targets)):
        raise RuntimeError("机密配置字段不得登记多个 Secret 文件补充入口")
    secret_value_fields = {
        field_name
        for field_name in Settings.model_fields
        if config_input_kind(field_name) is ConfigInputKind.SECRET_VALUE
    }
    if set(supplement_targets) != secret_value_fields:
        raise RuntimeError("Secret 值字段必须与受控 Secret 文件补充入口精确一一对应")
    return supplements


def _field_environment_names() -> dict[str, str]:
    """构造 Settings 字段到规范环境变量名的映射。

    返回:
        dict[str, str]: 字段名到唯一 `LYRAFLOCK_AI_*` 键名的映射。
    """

    return {field_name: config_environment_name(field_name) for field_name in Settings.model_fields}
