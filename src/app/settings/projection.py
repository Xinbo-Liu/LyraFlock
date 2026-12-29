"""Settings Schema 到外部运行 DTO 的语义投影视图。

本模块只把 ``Settings.model_fields`` 中的字段名解析为投影、激活和值处理 DTO；单字段元数据校验由
``field_metadata`` 叶层实现，配置模型内部的组合不变量由 ``invariants`` 叶层实现。本模块不读取字段值、
环境、文件或部署材料，也不承载配置运行校验。
"""

from __future__ import annotations

from pydantic.fields import FieldInfo

from agent_contracts.deployment.runtime_layout import RuntimeApplicationPathBoundary
from app.settings.field_metadata import (
    ConfigActivationBinding,
    ConfigProjectionBinding,
    ConfigValuePolicy,
    config_field_activation_binding,
    config_field_application_path_boundary,
    config_field_projection_binding,
    config_field_value_policy,
)
from app.settings.models import Settings


def _settings_field(field_name: str, *, relation_name: str) -> FieldInfo:
    """按字段名取得 Settings Schema 描述，未知字段抛出 RuntimeError。

    relation_name 由本模块调用点提供，只用于错误中的关系名称；具体关系由元数据叶层解析。
    """

    field_info = Settings.model_fields.get(field_name)
    if field_info is None:
        raise RuntimeError(f"运行配置{relation_name}引用未知字段: {field_name}")
    return field_info


def config_projection_binding(field_name: str) -> ConfigProjectionBinding | None:
    """读取 Settings 字段声明的强类型窄运行 DTO 投影关系。

    field_name 对应 Settings.model_fields。参与投影时返回命名空间、目标字段与来源类型，
    普通字段返回 None。字段不存在、元数据缺失或投影声明非法时抛出 RuntimeError。
    """

    return config_field_projection_binding(
        _settings_field(field_name, relation_name="投影"),
        field_name=field_name,
    )


def config_activation_binding(field_name: str) -> ConfigActivationBinding | None:
    """读取 Settings 字段声明的可选集成激活关系。

    field_name 对应 Settings.model_fields。投影字段返回同命名空间的激活关系，普通字段返回 None。
    字段不存在、投影与激活关系不完整、角色与来源不兼容或默认值不符时抛出 RuntimeError。
    """

    return config_field_activation_binding(
        _settings_field(field_name, relation_name="激活关系"),
        field_name=field_name,
    )


def config_application_path_boundary(
    field_name: str,
) -> RuntimeApplicationPathBoundary | None:
    """读取 Settings 路径字段声明的应用子树边界。

    field_name 对应 Settings.model_fields。受限路径返回规范相对边界及子目录模式，普通路径返回 None。
    字段不存在、元数据缺失或边界与本地路径语义不符时抛出 RuntimeError。
    """

    return config_field_application_path_boundary(
        _settings_field(field_name, relation_name="应用路径边界"),
        field_name=field_name,
    )


def config_value_policy(field_name: str) -> ConfigValuePolicy:
    """读取并验证 Settings 字段同源声明的值处理策略。

    field_name 对应 Settings.model_fields，返回规范化、实现引用和本地路径策略。字段不存在、
    元数据缺失或非法、策略与投影或输入来源矛盾时抛出 RuntimeError。provider/adapter 引用类型
    从同字段的投影命名空间派生，调用方不得按字段名覆盖策略。
    """

    return config_field_value_policy(
        _settings_field(field_name, relation_name="值策略"),
        field_name=field_name,
    )
