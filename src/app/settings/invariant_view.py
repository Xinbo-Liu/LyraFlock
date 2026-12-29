"""提供当前 Settings 的组合规则查询与实例校验。"""

from __future__ import annotations

from app.settings.invariants import (
    RuntimeConfigInvariantSpec,
    build_runtime_config_invariant_specs,
    validate_runtime_config_schema_invariants,
)
from app.settings.models import Settings


def runtime_config_invariant_specs() -> tuple[RuntimeConfigInvariantSpec, ...]:
    """返回当前 Settings Schema 对应的全部可执行组合不变量。

    返回:
        tuple[RuntimeConfigInvariantSpec, ...]: 引用唯一、字段闭合并保持运行校验顺序的不可变规格。

    异常:
        RuntimeError: 当前 Schema 与不变量注册表、字段闭包或同字段投影元数据不一致时抛出。
    """

    return build_runtime_config_invariant_specs(Settings.model_fields)


def validate_runtime_config_invariants(settings: Settings) -> None:
    """执行当前 Settings Schema 声明的全部配置组合不变量。

    参数:
        settings（Settings）表示字段级解析已完成的不可变 Settings 实例。

    异常:
        ValueError: 配置字段之间的业务取值关系不成立时抛出。
        RuntimeError: Schema、规则注册、字段闭包或投影元数据不完整时抛出。
    """

    validate_runtime_config_schema_invariants(settings, type(settings).model_fields)
