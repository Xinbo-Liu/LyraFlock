"""从 Settings 字段元数据派生职责分组、本地路径、输入语义和合法值说明，不读取配置值。

全部索引从字段 Schema 派生；本模块不读取配置值、环境或 Secret，也不维护字段名清单。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache
from types import MappingProxyType

from agent_contracts.foundation.enumeration import parse_str_enum
from app.settings.field_metadata import (
    _CONFIG_GROUP_METADATA_KEY,
    _CONFIG_INPUT_KIND_METADATA_KEY,
    _CONFIG_VALUE_CONTRACT_METADATA_KEY,
    _CONFIG_VALUE_UNIT_METADATA_KEY,
    ConfigInputKind,
    RuntimeConfigGroup,
    config_field_is_local_path,
)
from app.settings.models import Settings


@dataclass(frozen=True, slots=True)
class RuntimeConfigFieldSpec:
    """一个配置字段在人工语义分组中的稳定索引项。

    字段:
        field_name（str）表示 :class:`Settings` 中的真实字段名；环境变量名、类型、默认值、范围、说明与
            输入语义始终从 Pydantic 字段真源派生，本对象不复制这些属性。
    """

    field_name: str


@dataclass(frozen=True, slots=True)
class RuntimeConfigGroupSpec:
    """运行配置的不可变语义分组。

    字段:
        group_name（str）表示 ``--show-config`` 与配置参考使用的稳定英文分组名。
        fields（tuple[RuntimeConfigFieldSpec, ...]）表示属于该分组且保持展示顺序的字段索引。

    边界:
        ``Settings`` 是扁平不可变语义快照；分组只用于职责导航和派生文档，不能伪装成运行期
        嵌套运行模型。
    """

    group_name: str
    fields: tuple[RuntimeConfigFieldSpec, ...]


@dataclass(frozen=True, slots=True)
class RuntimeConfigValueDocumentation:
    """保存一个配置字段同源声明的合法值补充合同与计量单位。

    字段:
        value_contract（str）表示类型、Literal 和 Pydantic 连续边界之外仍需向操作员说明的格式规则；
            空字符串表示没有额外规则。
        value_unit（str）表示数值字段的业务计量单位；空字符串表示非数值字段不适用。

    边界:
        本对象不保存字段名、默认值或组合不变量。生成器仍须从 Pydantic 字段和
        :func:`runtime_config_invariant_specs` 分别派生这些信息。
    """

    value_contract: str
    value_unit: str


def config_group(field_name: str) -> RuntimeConfigGroup:
    """读取 Settings 字段同源声明的职责分组。

    参数:
        field_name（str）表示已经存在于 :attr:`Settings.model_fields` 的配置字段名。

    返回:
        RuntimeConfigGroup: 字段声明处选择的唯一职责分组。

    异常:
        RuntimeError: 字段不存在、未通过 :func:`config_field` 声明分组或分组值非法时抛出。
    """

    field = Settings.model_fields.get(field_name)
    if field is None:
        raise RuntimeError(f"运行配置分组引用未知字段: {field_name}")
    extra = field.json_schema_extra
    if not isinstance(extra, Mapping):
        raise RuntimeError(f"运行配置字段缺少职责分组: {field_name}")
    if _CONFIG_GROUP_METADATA_KEY not in extra:
        raise RuntimeError(f"运行配置字段缺少职责分组: {field_name}")
    raw_group = extra.get(_CONFIG_GROUP_METADATA_KEY)
    try:
        return parse_str_enum(RuntimeConfigGroup, raw_group)
    except (TypeError, ValueError) as exc:
        raise RuntimeError(f"运行配置字段职责分组非法: {field_name}") from exc


@lru_cache(maxsize=1)
def runtime_config_group_specs() -> tuple[RuntimeConfigGroupSpec, ...]:
    """从字段声明元数据派生完整、顺序稳定的配置分组。

    返回:
        tuple[RuntimeConfigGroupSpec, ...]: 按 :class:`RuntimeConfigGroup` 顺序排列、字段按 Settings 声明
        顺序排列的不可变分组规格。

    异常:
        RuntimeError: 任一字段的分组元数据缺失或非法，或任一分组为空时抛出。
    """

    fields_by_group: dict[RuntimeConfigGroup, list[RuntimeConfigFieldSpec]] = {
        group: [] for group in RuntimeConfigGroup
    }
    for field_name in Settings.model_fields:
        fields_by_group[config_group(field_name)].append(RuntimeConfigFieldSpec(field_name))
    empty_groups = tuple(group.value for group, fields in fields_by_group.items() if not fields)
    if empty_groups:
        raise RuntimeError(f"运行配置职责分组不能为空: {', '.join(empty_groups)}")
    return tuple(
        RuntimeConfigGroupSpec(group_name=group.value, fields=tuple(fields_by_group[group]))
        for group in RuntimeConfigGroup
    )


def runtime_config_group_fields() -> Mapping[str, tuple[str, ...]]:
    """把唯一分组规格投影为诊断与文档生成使用的只读字段映射。

    返回:
        Mapping[str, tuple[str, ...]]: 分组名到 Settings 字段名元组的只读映射。
    """

    return MappingProxyType(
        {group.group_name: tuple(field.field_name for field in group.fields) for group in runtime_config_group_specs()}
    )


def config_is_local_path(field_name: str) -> bool:
    """读取字段是否需要在组合根冻结为本地绝对路径。

    参数:
        field_name（str）表示需要读取同源本地路径元数据的 Settings 字段名。

    返回:
        bool: 字段由组合根冻结为本地绝对路径时返回 ``True``。
    """

    field = Settings.model_fields.get(field_name)
    if field is None:
        raise RuntimeError(f"运行配置路径引用未知字段: {field_name}")
    return config_field_is_local_path(field, field_name=field_name)


def runtime_config_local_paths() -> tuple[str, ...]:
    """返回顺序稳定的全部本地路径字段。

    返回:
        tuple[str, ...]: 按 Settings 声明顺序排列的全部本地路径字段名。
    """

    return tuple(field_name for field_name in Settings.model_fields if config_is_local_path(field_name))


def config_input_kind(field_name: str) -> ConfigInputKind:
    """读取 Settings 字段声明的输入安全语义。

    参数:
        field_name（str）表示已经存在于 :attr:`Settings.model_fields` 的配置字段名。

    返回:
        ConfigInputKind: 与字段 Schema 同源的普通值、Secret 或私密文件引用分类。

    异常:
        RuntimeError: 字段不存在、元数据缺失或输入语义无法识别时抛出。

    安全不变量:
        调用方不得根据字段名中的 ``token``、``secret``、``key`` 或 ``file`` 猜测输入语义。
    """

    field = Settings.model_fields.get(field_name)
    if field is None:
        raise RuntimeError(f"运行配置输入语义引用未知字段: {field_name}")
    extra = field.json_schema_extra
    if not isinstance(extra, Mapping):
        raise RuntimeError(f"运行配置字段缺少输入语义: {field_name}")
    raw_input_kind = extra.get(_CONFIG_INPUT_KIND_METADATA_KEY)
    try:
        return parse_str_enum(ConfigInputKind, raw_input_kind)
    except (TypeError, ValueError) as exc:
        raise RuntimeError(f"运行配置字段输入语义非法: {field_name}") from exc


def runtime_config_input_kinds() -> Mapping[str, ConfigInputKind]:
    """返回全部运行配置字段的只读输入安全语义映射。

    返回:
        Mapping[str, ConfigInputKind]: 字段名到显式输入语义的完整只读映射。

    异常:
        RuntimeError: 任一字段缺少有效输入语义时抛出；不得返回部分映射。
    """

    return MappingProxyType({field_name: config_input_kind(field_name) for field_name in Settings.model_fields})


def config_value_documentation(field_name: str) -> RuntimeConfigValueDocumentation:
    """读取 Settings 字段同源声明的合法值补充合同与计量单位。

    参数:
        field_name（str）表示已经存在于 :attr:`Settings.model_fields` 的配置字段名。

    返回:
        RuntimeConfigValueDocumentation: 与字段 Schema 同源且已校验形态的文档元数据。

    异常:
        RuntimeError: 字段未知、元数据缺失、不是字符串或包含首尾空白/控制字符时抛出。

    治理:
        缺失元数据不能回退为泛化占位说明；文档生成器据此对无法从类型自动派生的字段失败关闭。
    """

    field = Settings.model_fields.get(field_name)
    if field is None:
        raise RuntimeError(f"运行配置文档合同引用未知字段: {field_name}")
    extra = field.json_schema_extra
    if not isinstance(extra, Mapping):
        raise RuntimeError(f"运行配置字段缺少文档合同: {field_name}")
    values: list[str] = []
    for metadata_key in (_CONFIG_VALUE_CONTRACT_METADATA_KEY, _CONFIG_VALUE_UNIT_METADATA_KEY):
        raw_value = extra.get(metadata_key)
        if not isinstance(raw_value, str):
            raise RuntimeError(f"运行配置字段文档合同非法: {field_name}")
        metadata_value = raw_value
        if metadata_value != metadata_value.strip() or any(
            ord(character) < 32 or ord(character) == 127 for character in metadata_value
        ):
            raise RuntimeError(f"运行配置字段文档合同非法: {field_name}")
        values.append(metadata_value)
    return RuntimeConfigValueDocumentation(value_contract=values[0], value_unit=values[1])
