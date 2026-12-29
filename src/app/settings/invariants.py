"""根据调用方传入的 Pydantic 字段 Schema 构造并执行 Settings 无关的跨字段组合不变量。

本模块只接收字段级解析完成的配置值快照和调用方显式传入的 Pydantic 字段 Schema。它不导入 ``Settings``、
配置 facade、投影器、环境 loader 或文件边界；字段参与关系由不可变规格与同字段元数据共同派生。
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from typing import Final

from pydantic.fields import FieldInfo

from app.schemas.common import validate_safe_reference_text
from app.settings.field_metadata import (
    ConfigActivationBinding,
    ConfigActivationRole,
    ConfigProjectionNamespace,
    config_field_activation_binding,
    config_field_projection_binding,
)

RuntimeConfigValues = Mapping[str, object]
RuntimeConfigSchema = Mapping[str, FieldInfo]
RuntimeConfigInvariantValidator = Callable[[RuntimeConfigValues, RuntimeConfigSchema], None]


@dataclass(frozen=True, slots=True)
class RuntimeConfigInvariantSpec:
    """配置运行校验与配置参考共同消费的一条可执行不变量。

    字段:
        invariant_ref（str）表示稳定安全引用。
        title（str）表示配置参考中的简短规则域名称。
        description（str）表示不复制具体取值的当前约束说明。
        field_names（tuple[str, ...]）表示参与该不变量的 Schema 字段闭集。
        validator（RuntimeConfigInvariantValidator）表示执行同一规则的纯校验函数。

    边界:
        规格只描述配置模型内部关系。可选集成字段闭包由调用方传入的 Schema 元数据动态形成，不维护
        provider、adapter 或具体实现字段名清单。
    """

    invariant_ref: str
    title: str
    description: str
    field_names: tuple[str, ...]
    validator: RuntimeConfigInvariantValidator = field(repr=False, compare=False)


def _runtime_config_schema_snapshot(schema_fields: object) -> dict[str, FieldInfo]:
    """校验并冻结一次组合不变量使用的字段 Schema。

    参数:
        schema_fields（object）表示调用方显式提供但尚未确认类型的 Schema 值；本函数只接受符合
            ``RuntimeConfigSchema`` 形状的非空映射。

    返回:
        dict[str, FieldInfo]: 保持调用方字段顺序、且与后续映射变更隔离的字段快照。

    异常:
        RuntimeError: 映射为空，字段名不是非空字符串，或映射值不是 ``FieldInfo`` 时抛出。

    并发不变量:
        字段发现、规则闭包校验和值提取共用同一快照，调用方不能在校验中途改变字段集合。
    """

    if not isinstance(schema_fields, Mapping) or not schema_fields:
        raise RuntimeError("运行配置不变量需要非空字段 Schema")
    schema_snapshot: dict[str, FieldInfo] = {}
    for field_name, field_info in schema_fields.items():
        if not isinstance(field_name, str) or not field_name or not isinstance(field_info, FieldInfo):
            raise RuntimeError("运行配置不变量字段 Schema 非法")
        schema_snapshot[field_name] = field_info
    return schema_snapshot


def _required_value(values: RuntimeConfigValues, field_name: str) -> object:
    """读取组合校验所需字段并区分缺失与合法空值。

    参数:
        values（RuntimeConfigValues）表示从显式 Schema 完整投影的配置值。
        field_name（str）表示不变量规格或同字段元数据引用的字段名。

    返回:
        object: 保持 Pydantic 解析后类型和值语义的字段值。

    异常:
        RuntimeError: 配置值映射没有提供 Schema 已声明字段时抛出。
    """

    if field_name not in values:
        raise RuntimeError(f"运行配置组合校验缺少字段值: {field_name}")
    return values[field_name]


def _required_int(values: RuntimeConfigValues, field_name: str) -> int:
    """读取非布尔整数配置值。

    参数:
        values（RuntimeConfigValues）表示完整配置值投影。
        field_name（str）表示当前整数关系使用的字段名。

    返回:
        int: Pydantic 已解析且不属于 bool 的整数值。

    异常:
        RuntimeError: 字段缺失或绕过模型后不是整数时抛出。
    """

    value = _required_value(values, field_name)
    if isinstance(value, bool) or not isinstance(value, int):
        raise RuntimeError(f"运行配置组合校验字段类型非法: {field_name}")
    return value


def _required_float(values: RuntimeConfigValues, field_name: str) -> float:
    """读取浮点配置值并拒绝布尔或其他隐式数值类型。

    参数:
        values（RuntimeConfigValues）表示完整配置值投影。
        field_name（str）表示当前比例关系使用的字段名。

    返回:
        float: Pydantic 已解析的浮点值。

    异常:
        RuntimeError: 字段缺失或绕过模型后不是 float 时抛出。
    """

    value = _required_value(values, field_name)
    if not isinstance(value, float):
        raise RuntimeError(f"运行配置组合校验字段类型非法: {field_name}")
    return value


def _validate_pagination_invariant(
    values: RuntimeConfigValues,
    _schema_fields: RuntimeConfigSchema,
) -> None:
    """校验三个分页默认窗口均不超过对应最大窗口。

    参数:
        values（RuntimeConfigValues）表示字段级解析完成的配置值。
        _schema_fields（RuntimeConfigSchema）表示完整字段 Schema；本条固定关系无需读取元数据。

    异常:
        ValueError: 任一默认窗口超过同领域最大窗口时抛出。
    """

    if _required_int(values, "conversation_list_default_limit") > _required_int(values, "conversation_list_max_limit"):
        raise ValueError("conversation_list_default_limit 不得超过 conversation_list_max_limit")
    if _required_int(values, "conversation_detail_default_message_limit") > _required_int(
        values, "conversation_detail_max_message_limit"
    ):
        raise ValueError("conversation_detail_default_message_limit 不得超过 conversation_detail_max_message_limit")


def _validate_message_rate_invariant(
    values: RuntimeConfigValues,
    _schema_fields: RuntimeConfigSchema,
) -> None:
    """校验客户端、会话频率与单会话并发关系。

    参数:
        values（RuntimeConfigValues）表示字段级解析完成的配置值。
        _schema_fields（RuntimeConfigSchema）表示完整字段 Schema；本条固定关系无需读取元数据。

    异常:
        ValueError: 频率偏序或单会话串行不变量不成立时抛出。
    """

    if _required_int(values, "message_account_rate_limit_per_minute") < _required_int(
        values, "message_conversation_rate_limit_per_minute"
    ):
        raise ValueError("message_account_rate_limit_per_minute 不得小于 message_conversation_rate_limit_per_minute")
    if _required_int(values, "message_conversation_concurrency_limit") != 1:
        raise ValueError("message_conversation_concurrency_limit 必须等于 1")


def _validate_message_lease_invariant(
    values: RuntimeConfigValues,
    _schema_fields: RuntimeConfigSchema,
) -> None:
    """校验心跳、租约、幂等失效时间与执行截止时间的偏序。

    参数:
        values（RuntimeConfigValues）表示字段级解析完成的配置值。
        _schema_fields（RuntimeConfigSchema）表示完整字段 Schema；本条固定关系无需读取元数据。

    异常:
        ValueError: 任一时间偏序不成立时抛出。
    """

    heartbeat = _required_int(values, "message_lease_heartbeat_seconds")
    lease = _required_int(values, "message_concurrency_lease_seconds")
    if heartbeat * 2 >= lease:
        raise ValueError("message_lease_heartbeat_seconds 必须小于租约时长的一半")
    if _required_int(values, "message_idempotency_in_progress_ttl_seconds") <= lease:
        raise ValueError("幂等处理中失效时间必须大于请求租约时长")
    if _required_int(values, "message_execution_deadline_seconds") >= lease:
        raise ValueError("消息执行截止时间必须小于请求租约时长")


def _validate_storage_capacity_invariant(
    values: RuntimeConfigValues,
    _schema_fields: RuntimeConfigSchema,
) -> None:
    """校验逻辑容量与宿主磁盘软硬水位顺序。

    参数:
        values（RuntimeConfigValues）表示字段级解析完成的配置值。
        _schema_fields（RuntimeConfigSchema）表示完整字段 Schema；本条固定关系无需读取元数据。

    异常:
        ValueError: 逻辑比例、剩余字节或剩余比例的软硬线顺序颠倒时抛出。
    """

    if _required_float(values, "storage_warning_ratio") >= _required_float(values, "storage_block_ratio"):
        raise ValueError("storage_warning_ratio 必须小于 storage_block_ratio")
    if _required_int(values, "storage_disk_warning_free_bytes") <= _required_int(
        values, "storage_disk_block_free_bytes"
    ):
        raise ValueError("磁盘告警剩余字节数必须大于阻写剩余字节数")
    if _required_float(values, "storage_disk_warning_free_ratio") <= _required_float(
        values, "storage_disk_block_free_ratio"
    ):
        raise ValueError("磁盘告警剩余比例必须大于阻写剩余比例")


def _validate_reload_invariant(
    values: RuntimeConfigValues,
    _schema_fields: RuntimeConfigSchema,
) -> None:
    """保持单进程单配置快照，拒绝内置热重载。

    参数:
        values（RuntimeConfigValues）表示字段级解析完成的配置值。
        _schema_fields（RuntimeConfigSchema）表示完整字段 Schema；本条固定关系无需读取元数据。

    异常:
        ValueError: 请求启用会破坏冻结配置与资源生命周期的内置 reload 时抛出。
    """

    reload_enabled = _required_value(values, "reload")
    if not isinstance(reload_enabled, bool):
        raise RuntimeError("运行配置组合校验字段类型非法: reload")
    if reload_enabled:
        raise ValueError("内置 reload 会破坏单一配置快照；源码变更必须由外部进程重新启动服务")


def _validate_optional_integration_activation(
    values: RuntimeConfigValues,
    schema_fields: RuntimeConfigSchema,
) -> None:
    """按单字段元数据统一校验可选真实集成的启用与残留关系。

    参数:
        values（RuntimeConfigValues）表示由同一 Schema 完整提取的配置值。
        schema_fields（RuntimeConfigSchema）表示字段投影和 activation 的唯一发现来源。

    异常:
        RuntimeError: 投影与 activation 字段全集不一致、命名空间缺组、触发器数量或元数据非法时抛出。
        ValueError: 组未启用却残留依赖配置，或组启用后缺少必需依赖字段时抛出。

    治理:
        新投影字段自动进入同命名空间闭包；本函数不维护 provider、adapter 或字段名 tuple。
    """

    projected_fields: dict[ConfigProjectionNamespace, list[str]] = {
        namespace: [] for namespace in ConfigProjectionNamespace
    }
    grouped_fields: dict[ConfigProjectionNamespace, list[tuple[str, ConfigActivationBinding]]] = {
        namespace: [] for namespace in ConfigProjectionNamespace
    }
    for field_name, field_info in schema_fields.items():
        projection = config_field_projection_binding(field_info, field_name=field_name)
        activation = config_field_activation_binding(field_info, field_name=field_name)
        if projection is None:
            continue
        if activation is None:
            raise RuntimeError(f"运行配置投影字段缺少 activation 关系: {field_name}")
        activation_binding = activation
        projected_fields[projection.namespace].append(field_name)
        grouped_fields[activation_binding.group_ref].append((field_name, activation_binding))
    for group_ref in ConfigProjectionNamespace:
        fields_in_group = grouped_fields[group_ref]
        projected_names = tuple(projected_fields[group_ref])
        activation_names = tuple(field_name for field_name, _binding in fields_in_group)
        if not projected_names or set(projected_names) != set(activation_names):
            raise RuntimeError(f"运行配置投影与 activation 字段闭包不一致: {group_ref.value}")
        trigger_fields = tuple(
            field_name for field_name, binding in fields_in_group if binding.role is ConfigActivationRole.TRIGGER
        )
        if len(trigger_fields) != 1:
            raise RuntimeError(f"运行配置激活组必须声明唯一触发器: {group_ref.value}")
        active = bool(_required_value(values, trigger_fields[0]))
        dependent_fields = tuple(
            (field_name, binding)
            for field_name, binding in fields_in_group
            if binding.role is ConfigActivationRole.DEPENDENT
        )
        if not active and any(bool(_required_value(values, field_name)) for field_name, _binding in dependent_fields):
            raise ValueError(f"{group_ref.value} 未启用时不得残留依赖配置")
        missing_required = tuple(
            field_name
            for field_name, binding in dependent_fields
            if active and binding.required and not bool(_required_value(values, field_name))
        )
        if missing_required:
            raise ValueError(f"{group_ref.value} 启用时缺少必需配置")


_RUNTIME_CONFIG_INVARIANT_SPECS: Final[tuple[RuntimeConfigInvariantSpec, ...]] = (
    RuntimeConfigInvariantSpec(
        "pagination_windows",
        "分页窗口",
        "列表、详情消息与事件的默认窗口均不得超过各自最大窗口。",
        (
            "conversation_list_default_limit",
            "conversation_list_max_limit",
            "conversation_detail_default_message_limit",
            "conversation_detail_max_message_limit",
        ),
        _validate_pagination_invariant,
    ),
    RuntimeConfigInvariantSpec(
        "message_rate_and_concurrency",
        "消息频率与并发",
        "单账号分钟限额不得小于单会话分钟限额；单会话并发固定为 1。",
        (
            "message_account_rate_limit_per_minute",
            "message_conversation_rate_limit_per_minute",
            "message_conversation_concurrency_limit",
        ),
        _validate_message_rate_invariant,
    ),
    RuntimeConfigInvariantSpec(
        "message_lease_order",
        "消息租约",
        "心跳必须小于租约一半；in-progress TTL 必须大于租约；请求截止必须小于租约。",
        (
            "message_lease_heartbeat_seconds",
            "message_concurrency_lease_seconds",
            "message_idempotency_in_progress_ttl_seconds",
            "message_execution_deadline_seconds",
        ),
        _validate_message_lease_invariant,
    ),
    RuntimeConfigInvariantSpec(
        "storage_capacity_watermarks",
        "存储水位",
        "逻辑 warning 必须低于 block；磁盘剩余字节与比例的 warning 必须比 block 更宽松。",
        (
            "storage_warning_ratio",
            "storage_block_ratio",
            "storage_disk_warning_free_bytes",
            "storage_disk_block_free_bytes",
            "storage_disk_warning_free_ratio",
            "storage_disk_block_free_ratio",
        ),
        _validate_storage_capacity_invariant,
    ),
    RuntimeConfigInvariantSpec(
        "single_snapshot_reload",
        "热重载",
        "reload 固定为 false；源码变更通过外部进程重启并重新冻结配置。",
        ("reload",),
        _validate_reload_invariant,
    ),
    RuntimeConfigInvariantSpec(
        "optional_integration_activation",
        "可选集成启停",
        "每个投影命名空间恰有一个 trigger；关闭时不得残留 dependent，启用时 required dependent 必须非空。",
        (),
        _validate_optional_integration_activation,
    ),

)


def build_runtime_config_invariant_specs(
    schema_fields: object,
) -> tuple[RuntimeConfigInvariantSpec, ...]:
    """以显式 Schema 构造配置校验和生成文档共同消费的不变量规格。

    参数:
        schema_fields（object）表示调用方配置模型传入的未信任 Schema 值；校验后必须完整符合
            ``RuntimeConfigSchema``。

    返回:
        tuple[RuntimeConfigInvariantSpec, ...]: 引用唯一、字段闭合且保持校验顺序的当前规格。

    异常:
        RuntimeError: Schema、引用、标题、说明、字段集合或校验器不满足闭合要求时抛出。

    真源:
        ``optional_integration_activation`` 的字段集合从每个 ``FieldInfo`` 的投影元数据实时派生，投影
        字段无需同步名单；其他规格的字段集合同时承担规则说明和闭包校验。
    """

    schema_snapshot = _runtime_config_schema_snapshot(schema_fields)
    return _build_runtime_config_invariant_specs_from_snapshot(schema_snapshot)


def _build_runtime_config_invariant_specs_from_snapshot(
    schema_snapshot: dict[str, FieldInfo],
) -> tuple[RuntimeConfigInvariantSpec, ...]:
    """从已验证字段快照形成并校验最终不变量规格。

    参数:
        schema_snapshot（dict[str, FieldInfo]）表示由 :func:`_runtime_config_schema_snapshot` 冻结的非空映射。

    返回:
        tuple[RuntimeConfigInvariantSpec, ...]: 动态投影字段闭包已经写入相应规格的有序结果。

    异常:
        RuntimeError: 注册表、引用、说明、字段闭包或校验器不满足稳定约束时抛出。

    前置条件:
        本函数只接受本模块已经验证的快照，避免运行校验为同一配置重复扫描可变 Schema。
    """

    templates = _RUNTIME_CONFIG_INVARIANT_SPECS
    if not isinstance(templates, tuple) or not templates:
        raise RuntimeError("运行配置不变量注册表必须是非空 tuple")
    if any(not isinstance(spec, RuntimeConfigInvariantSpec) for spec in templates):
        raise RuntimeError("运行配置不变量注册项类型非法")
    projected_field_names = tuple(
        field_name
        for field_name, field_info in schema_snapshot.items()
        if config_field_projection_binding(field_info, field_name=field_name) is not None
    )
    specs = tuple(
        replace(spec, field_names=projected_field_names)
        if spec.invariant_ref == "optional_integration_activation"
        else spec
        for spec in templates
    )
    refs = tuple(spec.invariant_ref for spec in specs)
    if any(not isinstance(ref, str) for ref in refs):
        raise RuntimeError("运行配置不变量引用必须安全且唯一")
    try:
        normalized_refs = tuple(validate_safe_reference_text(ref, "invariant_ref") for ref in refs)
    except ValueError as exc:
        raise RuntimeError("运行配置不变量引用必须安全且唯一") from exc
    if len(refs) != len(set(refs)) or normalized_refs != refs:
        raise RuntimeError("运行配置不变量引用必须安全且唯一")
    settings_fields = set(schema_snapshot)
    validator_ids: set[int] = set()
    for spec in specs:
        if (
            not isinstance(spec.title, str)
            or not isinstance(spec.description, str)
            or not spec.title
            or spec.title != spec.title.strip()
            or not spec.description
            or spec.description != spec.description.strip()
            or any(ord(character) < 32 or ord(character) == 127 for character in spec.title + spec.description)
            or not isinstance(spec.field_names, tuple)
            or not spec.field_names
            or any(not isinstance(field_name, str) for field_name in spec.field_names)
        ):
            raise RuntimeError(f"运行配置不变量说明不完整: {spec.invariant_ref}")
        if len(spec.field_names) != len(set(spec.field_names)) or not set(spec.field_names).issubset(settings_fields):
            raise RuntimeError(f"运行配置不变量字段闭包非法: {spec.invariant_ref}")
        if not callable(spec.validator):
            raise RuntimeError(f"运行配置不变量缺少可执行校验器: {spec.invariant_ref}")
        validator_identity = id(spec.validator)
        if validator_identity in validator_ids:
            raise RuntimeError(f"运行配置不变量校验器不得重复注册: {spec.invariant_ref}")
        validator_ids.add(validator_identity)
    return specs


def validate_runtime_config_schema_invariants(
    settings: object,
    schema_fields: object,
) -> None:
    """按稳定顺序执行显式 Schema 对应的全部配置组合不变量。

    参数:
        settings（object）表示字段级解析已经完成的配置模型实例；无需属于特定 ``Settings`` 类型。
        schema_fields（object）表示尚未确认类型的 Schema 值；校验后作为该实例必须完整实现的
            ``RuntimeConfigSchema`` 字段映射。

    异常:
        ValueError: 任一业务取值关系不成立时由对应规格抛出。
        RuntimeError: 配置模型实例缺少 Schema 字段、不变量注册不闭合或 activation 元数据损坏时抛出。

    边界:
        配置值按 ``schema_fields`` 动态提取，不读取实例所属模块、不导入 facade，也不维护第二份全字段名单。
    """

    schema_snapshot = _runtime_config_schema_snapshot(schema_fields)
    values: dict[str, object] = {}
    for field_name in schema_snapshot:
        try:
            values[field_name] = getattr(settings, field_name)
        except AttributeError as exc:
            raise RuntimeError(f"运行配置实例缺少 Schema 字段: {field_name}") from exc
    for spec in _build_runtime_config_invariant_specs_from_snapshot(schema_snapshot):
        spec.validator(values, schema_snapshot)
