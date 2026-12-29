"""Settings 字段 Schema 的路径、投影、激活、部署和值处理元数据合同。

本模块不定义 Settings、不读取环境或文件。字段构造只登记稳定语义并验证组合闭合，运行期消费者从这些元数据派生行为。
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import PurePosixPath
from typing import Any, Final

from pydantic import Field
from pydantic.fields import FieldInfo

from agent_contracts.deployment.runtime_layout import RuntimeApplicationPathBoundary
from agent_contracts.foundation.enumeration import parse_str_enum

_CONFIG_INPUT_KIND_METADATA_KEY: Final[str] = "runtime_config_input_kind"


_CONFIG_LOCAL_PATH_METADATA_KEY: Final[str] = "runtime_config_local_path"


_CONFIG_GROUP_METADATA_KEY: Final[str] = "runtime_config_group"


_CONFIG_DEPLOYMENT_EXPOSURE_METADATA_KEY: Final[str] = "runtime_config_deployment_exposure"


_CONFIG_DEPLOYMENT_REASON_METADATA_KEY: Final[str] = "runtime_config_deployment_reason"


_CONFIG_DEPLOYMENT_DEFAULT_METADATA_KEY: Final[str] = "runtime_config_deployment_default"


_CONFIG_COMPOSE_MANAGED_VALUE_KIND_METADATA_KEY: Final[str] = "runtime_config_compose_managed_value_kind"


_CONFIG_PROJECTION_REF_METADATA_KEY: Final[str] = "runtime_config_projection_ref"


_CONFIG_PROJECTION_SOURCE_KIND_METADATA_KEY: Final[str] = "runtime_config_projection_source_kind"


_CONFIG_ACTIVATION_ROLE_METADATA_KEY: Final[str] = "runtime_config_activation_role"


_CONFIG_ACTIVATION_REQUIRED_METADATA_KEY: Final[str] = "runtime_config_activation_required"


_CONFIG_VALUE_NORMALIZER_METADATA_KEY: Final[str] = "runtime_config_value_normalizer"


_CONFIG_REFERENCE_KIND_METADATA_KEY: Final[str] = "runtime_config_reference_kind"


_CONFIG_PATH_POLICY_METADATA_KEY: Final[str] = "runtime_config_path_policy"


_CONFIG_APPLICATION_PATH_BOUNDARY_METADATA_KEY: Final[str] = (
    "runtime_config_application_path_boundary"
)
_CONFIG_APPLICATION_PATH_ALLOW_DESCENDANTS_METADATA_KEY: Final[str] = (
    "runtime_config_application_path_allow_descendants"
)


_CONFIG_VALUE_CONTRACT_METADATA_KEY: Final[str] = "runtime_config_value_contract"


_CONFIG_VALUE_UNIT_METADATA_KEY: Final[str] = "runtime_config_value_unit"


_CONFIG_PROJECTION_REF_PATTERN: Final[re.Pattern[str]] = re.compile(r"[a-z][a-z0-9_]*\.[a-z][a-z0-9_]*")
_DEPLOYMENT_DEFAULT_UNSET: Final[object] = object()


class ConfigInputKind(StrEnum):
    """运行配置字段接收值的安全语义。

    枚举值:
        VALUE 表示环境变量直接承载非 Secret 配置值。
        SECRET_VALUE 表示字段保存 Secret 本身；诊断、默认值和文档均不得展示原值。
        SECRET_FILE_REFERENCE 表示环境变量只承载私密文件路径，文件内容由受控边界另行读取。

    边界:
        本枚举描述输入语义而非部署暴露位置。容器是否由操作员、Compose 或运行时管理仍由
        :class:`ConfigDeploymentExposure` 单独声明。
    """

    VALUE = "value"
    SECRET_VALUE = "secret_value"
    SECRET_FILE_REFERENCE = "secret_file_reference"


class ConfigProjectionSourceKind(StrEnum):
    """Settings 字段向窄运行 DTO 投影时的值来源类型。

    枚举值:
        DIRECT 表示直接读取已校验 Settings 字段值。
        CREDENTIAL_FILE 表示 Settings 字段只声明私密文件引用，实际 DTO 值必须由组合根读取文件后注入。
    """

    DIRECT = "direct"
    CREDENTIAL_FILE = "credential_file"


class ConfigProjectionNamespace(StrEnum):
    """Settings 字段投向运行 DTO 的封闭语义命名空间。

    枚举值:
        MODEL_DAILY 表示日常对话模型 provider 配置。

    治理:
        命名空间属于统一配置 Schema，不由投影调用方传入任意字符串。跨边界 DTO 只有先在此登记
        稳定职责，才能建立精确字段闭包；拼写错误或无人消费的临时命名空间在字段声明阶段失败。
    """

    MODEL_DAILY = "model_daily"


class ConfigActivationRole(StrEnum):
    """可选真实集成配置在激活组中的职责。

    枚举值:
        TRIGGER 表示决定整组是否启用的唯一开关或 provider 引用。
        DEPENDENT 表示仅在该组启用时允许非空的实现目标配置。
        BASELINE 表示无论启停都保留且具有非空安全默认值的调用基线，例如 timeout 或 temperature；
            本身不触发集成。
        INERT 表示可在关闭时继续存在、但只由组合根安全消费的惰性引用；当前用于凭证文件挂载。

    治理:
        每个投影字段必须声明同命名空间的一个角色。每个命名空间恰有一个 ``TRIGGER``；``DEPENDENT``
        参与启停残留和必填校验，``BASELINE`` 与 ``INERT`` 只进入字段闭包，不改变启用状态。角色与
        来源、默认值必须一致，防止把空默认的 endpoint 误标为基线后绕过关闭态检查。
    """

    TRIGGER = "trigger"
    DEPENDENT = "dependent"
    BASELINE = "baseline"
    INERT = "inert"


class ConfigDeploymentExposure(StrEnum):
    """Settings 字段在容器部署材料中的受支持暴露方式。

    字段:
        OPERATOR_ENV 表示操作员可在 ``deploy/env.template`` 配置，Compose 必须把同名规范键传给后端。
        COMPOSE_MANAGED 表示值由 Compose 固定值、构建元数据、共享来源或 Secret 挂载产生，不能在
            ``deploy/env.template`` 中形成第二个操作员输入入口。
        RUNTIME_ONLY 表示统一运行配置入口仍接受该键，但当前容器部署使用应用默认值或其他受控入口，
            因而两份部署材料都不得暴露。

    约束:
        非 ``OPERATOR_ENV`` 字段必须在字段旁声明稳定原因；普通操作员配置必须采用
        ``OPERATOR_ENV``，从而同时遗漏模板和 Compose 时也会被全集等式门禁发现。
    """

    OPERATOR_ENV = "operator_env"
    COMPOSE_MANAGED = "compose_managed"
    RUNTIME_ONLY = "runtime_only"


class ConfigDeploymentTarget(StrEnum):
    """需要由配置 Schema 派生环境变量全集的部署材料目标。

    字段:
        ENV_TEMPLATE 表示 ``deploy/env.template`` 中以 ``LYRAFLOCK_AI_*`` 暴露的操作员配置项。
        COMPOSE 表示 ``deploy/docker-compose.yml`` 传入后端服务的 ``LYRAFLOCK_AI_*`` 环境变量。
    """

    ENV_TEMPLATE = "env_template"
    COMPOSE = "compose"


class ConfigComposeManagedValueKind(StrEnum):
    """Compose 为 Settings 字段提供值时采用的稳定职责。

    枚举值:
        BACKEND_BIND_HOST 表示容器后端私网监听地址。
        BACKEND_PORT 表示运行拓扑登记的 backend 容器端口。
        DEPLOY_PLATFORM 表示容器编排平台标签。
        DEPLOY_PROFILE 表示受控生产形态标签。
        BUILD_COMMIT 表示当前构建提交身份。
        BUILD_TIME 表示当前构建时间身份。
        PLUGIN_CONFIGURATION_FILE 表示正式插件配置目录挂载中的固定文件。

    治理:
        该枚举只表达值职责，不保存 Settings 字段名、环境键或具体值。字段在 ``config_field`` 旁登记，
        Compose 消费者从 Settings 元数据发现字段和环境键，再由同一职责解析器生成值。
    """

    BACKEND_BIND_HOST = "backend_bind_host"
    BACKEND_PORT = "backend_port"
    DEPLOY_PLATFORM = "deploy_platform"
    DEPLOY_PROFILE = "deploy_profile"
    BUILD_COMMIT = "build_commit"
    BUILD_TIME = "build_time"
    PLUGIN_CONFIGURATION_FILE = "plugin_configuration_file"


class RuntimeConfigGroup(StrEnum):
    """运行配置字段所属的唯一职责分组。

    枚举值:
        SERVER 表示进程、入口、构建标识和代理边界配置。
        CONVERSATION 表示会话窗口、限流、租约、幂等和生命周期配置。
        STORAGE 表示 PostgreSQL、容量、磁盘水位、维护和备份配置。
        MODEL 表示日常问答模型 provider 的中立选择与调用参数。
        AGENT 表示根任务累计资源和绝对时限，不规定回答步骤。
        AUDIT 表示事务审计与受管验证制品配置。

    治理:
        每个字段在 :func:`config_field` 调用处声明一次分组；诊断和配置文档从字段元数据派生，禁止另建
        字段名清单。枚举顺序同时定义分组展示顺序。
    """

    SERVER = "Server"
    CONVERSATION = "Conversation"
    STORAGE = "Storage"
    MODEL = "Model"
    AGENT = "Agent"
    AUDIT = "Audit"


class ConfigValueNormalizer(StrEnum):
    """运行配置字段在类型解析后的值规范化方式。

    枚举值:
        NONE 表示字段值不经统一分派器改写。
        STRIP_TEXT 表示移除字符串首尾空白，内部结构由后续边界继续解释。
        IMPLEMENTATION_OPTIONS 表示把中立 ``key=value`` 扩展参数解析为按 key 排序的规范文本。

    边界:
        本枚举只描述字段自身的确定性规范化，不负责选择 provider/adapter，也不解释具体实现参数。
        具体实现仍必须在注册项 compiler 内拒绝未知 key。
    """

    NONE = "none"
    STRIP_TEXT = "strip_text"
    IMPLEMENTATION_OPTIONS = "implementation_options"


class ConfigReferenceKind(StrEnum):
    """运行配置字段承载的版本化实现引用类型。

    枚举值:
        NONE 表示字段不是实现注册引用。
        MODEL_PROVIDER 表示字段引用实现 :class:`ModelProviderPort` 的模型 provider。

    安全不变量:
        引用类型与投影命名空间在字段 Schema 中共同声明；统一分派器据此调用对应中立契约校验器，
        禁止通过字段名或具体实现名称选择校验逻辑。
    """

    NONE = "none"
    MODEL_PROVIDER = "model_provider"


class ConfigPathPolicy(StrEnum):
    """运行配置字符串的本地路径语义策略。

    枚举值:
        NONE 表示字段不在本分派器中执行路径文本约束。
        OPTIONAL_LOCAL_FILE 表示允许空值或本地文件引用，拒绝 URL、NUL 与换行控制字符。

    边界:
        路径策略只做不访问文件系统的输入校验。链接、权限、owner、ACL 与打开前后文件身份由私密文件
        读取边界检查。
    """

    NONE = "none"
    OPTIONAL_LOCAL_FILE = "optional_local_file"


@dataclass(frozen=True)
class ConfigDeploymentRule:
    """一个 Settings 字段的容器部署暴露规则。

    字段:
        exposure（ConfigDeploymentExposure）表示字段在哪类部署材料中出现。
        reason（str）表示非默认暴露方式的稳定架构原因；普通操作员配置为空字符串。
    """

    exposure: ConfigDeploymentExposure
    reason: str


@dataclass(frozen=True, slots=True)
class ConfigValuePolicy:
    """一个 Settings 字段的不可变值处理策略。

    字段:
        normalizer（ConfigValueNormalizer）表示类型解析后采用的确定性规范化方式。
        reference_kind（ConfigReferenceKind）表示非空字符串需要通过的中立实现引用契约。
        path_policy（ConfigPathPolicy）表示字段需要执行的本地路径文本约束。

    边界:
        三项策略均来自字段 ``config_field`` 元数据。调用方不得根据 Settings 字段名维护额外清单。
    """

    normalizer: ConfigValueNormalizer
    reference_kind: ConfigReferenceKind
    path_policy: ConfigPathPolicy


@dataclass(frozen=True)
class ConfigActivationBinding:
    """一个可选真实集成字段的激活组关系。

    字段:
        group_ref（ConfigProjectionNamespace）表示从字段投影命名空间派生的封闭集成职责。
        role（ConfigActivationRole）表示字段是唯一触发器、启用依赖、安全基线还是惰性引用。
        required（bool）表示组启用时 ``DEPENDENT`` 字段是否必须为真值；其他角色固定为 ``False``。
    """

    group_ref: ConfigProjectionNamespace
    role: ConfigActivationRole
    required: bool


@dataclass(frozen=True)
class ConfigProjectionBinding:
    """一个 Settings 字段的强类型运行 DTO 投影关系。

    字段:
        namespace（ConfigProjectionNamespace）表示唯一受支持的 DTO 职责命名空间。
        field_ref（str）表示该命名空间内的目标 DTO 字段名。
        source_kind（ConfigProjectionSourceKind）表示直接读取配置值或读取私密凭据文件。
    """

    namespace: ConfigProjectionNamespace
    field_ref: str
    source_kind: ConfigProjectionSourceKind


def _reference_kind_for_projection_namespace(namespace: ConfigProjectionNamespace) -> ConfigReferenceKind:
    """返回一个投影职责允许承载的实现引用类型。

    参数:
        namespace（ConfigProjectionNamespace）表示字段已声明的窄运行 DTO 职责。

    返回:
        ConfigReferenceKind: 返回当前投影职责使用的模型提供方引用类型。

    异常:
        RuntimeError: 封闭命名空间成员缺少实现引用语义时抛出。

    边界:
        本函数只映射稳定职责枚举，不包含 Settings 字段名或任何具体 provider/adapter 名称。
    """

    if namespace is ConfigProjectionNamespace.MODEL_DAILY:
        return ConfigReferenceKind.MODEL_PROVIDER
    raise RuntimeError(f"投影命名空间未声明实现引用语义: {namespace.value}")


def config_field_projection_binding(
    field_info: FieldInfo,
    *,
    field_name: str,
) -> ConfigProjectionBinding | None:
    """从单个 Pydantic 字段读取强类型窄运行 DTO 投影关系。

    参数:
        field_info（FieldInfo）表示调用方已从自身 Schema 取得的单字段描述；本函数不查找 ``Settings``。
        field_name（str）表示错误定位使用的 Schema 字段名，不参与投影关系推导。

    返回:
        ConfigProjectionBinding | None: 字段参与投影时返回封闭命名空间、目标字段与来源类型；普通字段
            返回 ``None``。

    异常:
        RuntimeError: 元数据缺失，或投影命名空间、字段引用、来源类型非法时抛出。

    边界:
        投影关系只来自 ``field_info.json_schema_extra``。调用方负责字段是否属于目标 Schema，本函数既不
        导入配置模型，也不维护字段名清单。
    """

    extra = field_info.json_schema_extra
    required_keys = {
        _CONFIG_PROJECTION_REF_METADATA_KEY,
        _CONFIG_PROJECTION_SOURCE_KIND_METADATA_KEY,
    }
    if not isinstance(extra, Mapping) or not required_keys.issubset(extra):
        raise RuntimeError(f"运行配置字段缺少投影元数据: {field_name}")
    raw_ref = extra.get(_CONFIG_PROJECTION_REF_METADATA_KEY)
    raw_source_kind = extra.get(_CONFIG_PROJECTION_SOURCE_KIND_METADATA_KEY)
    if raw_ref is None:
        if raw_source_kind != ConfigProjectionSourceKind.DIRECT.value:
            raise RuntimeError(f"非投影配置字段不得声明特殊来源: {field_name}")
        return None
    if not isinstance(raw_ref, str) or _CONFIG_PROJECTION_REF_PATTERN.fullmatch(raw_ref) is None:
        raise RuntimeError(f"运行配置字段投影引用非法: {field_name}")
    raw_namespace, _separator, target_field = raw_ref.partition(".")
    try:
        namespace = ConfigProjectionNamespace(raw_namespace)
        source_kind = parse_str_enum(ConfigProjectionSourceKind, raw_source_kind)
    except (TypeError, ValueError) as exc:
        raise RuntimeError(f"运行配置字段投影关系非法: {field_name}") from exc
    return ConfigProjectionBinding(namespace, target_field, source_kind)


def config_field_activation_binding(
    field_info: FieldInfo,
    *,
    field_name: str,
) -> ConfigActivationBinding | None:
    """从单个 Pydantic 字段读取可选集成激活关系。

    参数:
        field_info（FieldInfo）表示与投影元数据同源的单字段描述。
        field_name（str）表示错误定位使用的 Schema 字段名。

    返回:
        ConfigActivationBinding | None: 投影字段返回同命名空间的激活角色；普通字段返回 ``None``。

    异常:
        RuntimeError: 激活元数据缺失，投影与激活半声明，角色、来源、必填性或默认值语义不一致时抛出。

    安全不变量:
        本函数复用同一 ``FieldInfo`` 的投影解析结果，凭证来源、inert 角色和确定性默认值无法由调用方
        通过另一份字段映射覆盖。
    """

    extra = field_info.json_schema_extra
    required_keys = {
        _CONFIG_ACTIVATION_ROLE_METADATA_KEY,
        _CONFIG_ACTIVATION_REQUIRED_METADATA_KEY,
    }
    if not isinstance(extra, Mapping) or not required_keys.issubset(extra):
        raise RuntimeError(f"运行配置字段缺少激活关系元数据: {field_name}")
    raw_role = extra.get(_CONFIG_ACTIVATION_ROLE_METADATA_KEY)
    raw_required = extra.get(_CONFIG_ACTIVATION_REQUIRED_METADATA_KEY)
    projection = config_field_projection_binding(field_info, field_name=field_name)
    if raw_role is None and raw_required is False:
        if projection is not None:
            raise RuntimeError(f"投影配置字段缺少 activation 关系: {field_name}")
        return None
    if projection is None:
        raise RuntimeError(f"非投影配置字段不得声明 activation 关系: {field_name}")
    if not isinstance(raw_required, bool):
        raise RuntimeError(f"运行配置字段激活关系非法: {field_name}")
    try:
        role = parse_str_enum(ConfigActivationRole, raw_role)
    except (TypeError, ValueError) as exc:
        raise RuntimeError(f"运行配置字段激活角色非法: {field_name}") from exc
    if raw_required and role is not ConfigActivationRole.DEPENDENT:
        raise RuntimeError(f"运行配置字段激活必填关系非法: {field_name}")
    if projection.source_kind is ConfigProjectionSourceKind.CREDENTIAL_FILE:
        if role is not ConfigActivationRole.INERT:
            raise RuntimeError(f"凭证文件投影必须声明 inert 激活角色: {field_name}")
    elif role is ConfigActivationRole.INERT:
        raise RuntimeError(f"非 CREDENTIAL_FILE 投影不得声明 inert 激活角色: {field_name}")
    if field_info.is_required():
        raise RuntimeError(f"投影配置字段必须具有确定性默认值: {field_name}")
    if role in {
        ConfigActivationRole.TRIGGER,
        ConfigActivationRole.DEPENDENT,
        ConfigActivationRole.INERT,
    } and bool(field_info.default):
        raise RuntimeError(f"运行配置字段激活角色与默认值不一致: {field_name}")
    if role is ConfigActivationRole.BASELINE and not bool(field_info.default):
        raise RuntimeError(f"运行配置字段激活角色与默认值不一致: {field_name}")
    return ConfigActivationBinding(projection.namespace, role, raw_required)


def config_field_value_policy(
    field_info: FieldInfo,
    *,
    field_name: str,
) -> ConfigValuePolicy:
    """从单个 Pydantic 字段读取并验证值处理策略。

    参数:
        field_info（FieldInfo）表示值策略、输入和投影元数据的同源字段描述。
        field_name（str）表示错误定位使用的 Schema 字段名。

    返回:
        ConfigValuePolicy: 字段声明的规范化、实现引用和本地路径策略。

    异常:
        RuntimeError: 策略元数据缺失或非法，或策略与投影命名空间、来源类型矛盾时抛出。

    安全不变量:
        provider/adapter 引用类型由同一字段的投影命名空间派生，target、options 与 credential 策略不依赖
        字段名匹配，也不需要导入完整配置模型。
    """

    extra = field_info.json_schema_extra
    required_keys = {
        _CONFIG_VALUE_NORMALIZER_METADATA_KEY,
        _CONFIG_REFERENCE_KIND_METADATA_KEY,
        _CONFIG_PATH_POLICY_METADATA_KEY,
    }
    if not isinstance(extra, Mapping) or not required_keys.issubset(extra):
        raise RuntimeError(f"运行配置字段缺少值策略元数据: {field_name}")
    try:
        input_kind = parse_str_enum(ConfigInputKind, extra.get(_CONFIG_INPUT_KIND_METADATA_KEY))
        policy = ConfigValuePolicy(
            normalizer=parse_str_enum(ConfigValueNormalizer, extra.get(_CONFIG_VALUE_NORMALIZER_METADATA_KEY)),
            reference_kind=parse_str_enum(ConfigReferenceKind, extra.get(_CONFIG_REFERENCE_KIND_METADATA_KEY)),
            path_policy=parse_str_enum(ConfigPathPolicy, extra.get(_CONFIG_PATH_POLICY_METADATA_KEY)),
        )
    except (TypeError, ValueError) as exc:
        raise RuntimeError(f"运行配置字段值策略非法: {field_name}") from exc
    projection = config_field_projection_binding(field_info, field_name=field_name)
    if policy.reference_kind is not ConfigReferenceKind.NONE:
        if projection is None:
            raise RuntimeError(f"非投影字段不得声明实现引用类型: {field_name}")
        expected_reference_kind = _reference_kind_for_projection_namespace(projection.namespace)
        if policy.reference_kind is not expected_reference_kind:
            raise RuntimeError(f"投影 reference 类型与命名空间不一致: {field_name}")
    if projection is not None and projection.source_kind is ConfigProjectionSourceKind.CREDENTIAL_FILE:
        if input_kind is not ConfigInputKind.SECRET_FILE_REFERENCE:
            raise RuntimeError(f"credential_file 值策略缺少私密文件输入语义: {field_name}")
        if (
            policy.normalizer is not ConfigValueNormalizer.STRIP_TEXT
            or policy.path_policy is not ConfigPathPolicy.OPTIONAL_LOCAL_FILE
        ):
            raise RuntimeError(f"credential_file 值策略与本地文件边界不一致: {field_name}")
    elif policy.path_policy is not ConfigPathPolicy.NONE:
        raise RuntimeError(f"非 credential_file 字段不得声明本地文件路径策略: {field_name}")
    return policy


def config_field_application_path_boundary(
    field_info: FieldInfo,
    *,
    field_name: str,
) -> RuntimeApplicationPathBoundary | None:
    """读取一个路径字段在应用根内的可配置子树边界。

    参数:
        field_info（FieldInfo）表示调用方从配置 Schema 取得的单字段描述。
        field_name（str）表示错误定位使用的 Schema 字段名。

    返回:
        RuntimeApplicationPathBoundary | None: 字段必须位于应用根内时返回规范边界及是否允许更深
        子目录；普通本地路径返回 ``None``，由组合根将绝对路径或应用根内相对路径冻结为绝对路径。

    异常:
        RuntimeError: 元数据缺失、边界格式非法或非路径字段声明了应用子树时抛出。

    安全不变量:
        子树边界与字段 Schema 同处一个真源；启动器和部署预检不得按字段名另建路径名单。
    """

    extra = field_info.json_schema_extra
    required_keys = {
        _CONFIG_APPLICATION_PATH_BOUNDARY_METADATA_KEY,
        _CONFIG_APPLICATION_PATH_ALLOW_DESCENDANTS_METADATA_KEY,
    }
    if not isinstance(extra, Mapping) or not required_keys.issubset(extra):
        raise RuntimeError(f"运行配置字段缺少应用路径边界元数据: {field_name}")
    raw_boundary = extra.get(_CONFIG_APPLICATION_PATH_BOUNDARY_METADATA_KEY)
    raw_allow_descendants = extra.get(
        _CONFIG_APPLICATION_PATH_ALLOW_DESCENDANTS_METADATA_KEY
    )
    if raw_boundary is None:
        if raw_allow_descendants is not None:
            raise RuntimeError(f"运行配置字段应用路径边界非法: {field_name}")
        return None
    raw_local_path = extra.get(_CONFIG_LOCAL_PATH_METADATA_KEY)
    if (
        raw_local_path is not True
        or not isinstance(raw_boundary, str)
        or type(raw_allow_descendants) is not bool
    ):
        raise RuntimeError(f"运行配置字段应用路径边界非法: {field_name}")
    try:
        boundary = RuntimeApplicationPathBoundary(
            PurePosixPath(raw_boundary),
            raw_allow_descendants,
        )
    except ValueError as exc:
        raise RuntimeError(f"运行配置字段应用路径边界非法: {field_name}") from exc
    if boundary.relative_path.as_posix() != raw_boundary:
        raise RuntimeError(f"运行配置字段应用路径边界非法: {field_name}")
    return boundary


def config_field_is_local_path(field_info: FieldInfo, *, field_name: str) -> bool:
    """返回字段是否需要在组合根冻结为本地绝对路径。

    参数:
        field_info（FieldInfo）表示携带同源运行配置元数据的 Pydantic 字段。
        field_name（str）表示错误定位使用的 Settings 字段名。

    返回:
        bool: 字段声明 ``local_path=True`` 时返回 ``True``。
    """

    extra = field_info.json_schema_extra
    if not isinstance(extra, Mapping) or _CONFIG_LOCAL_PATH_METADATA_KEY not in extra:
        raise RuntimeError(f"运行配置字段缺少本地路径元数据: {field_name}")
    raw_local_path = extra.get(_CONFIG_LOCAL_PATH_METADATA_KEY)
    if type(raw_local_path) is not bool:
        raise RuntimeError(f"运行配置字段本地路径元数据非法: {field_name}")
    return raw_local_path


def config_field(
    group: RuntimeConfigGroup,
    /,
    *,
    input_kind: ConfigInputKind = ConfigInputKind.VALUE,
    deployment_exposure: ConfigDeploymentExposure = ConfigDeploymentExposure.OPERATOR_ENV,
    deployment_reason: str = "",
    deployment_default: object = _DEPLOYMENT_DEFAULT_UNSET,
    compose_managed_value_kind: ConfigComposeManagedValueKind | None = None,
    projection_ref: str | None = None,
    projection_source_kind: ConfigProjectionSourceKind = ConfigProjectionSourceKind.DIRECT,
    activation_role: ConfigActivationRole | None = None,
    activation_required: bool = False,
    value_normalizer: ConfigValueNormalizer = ConfigValueNormalizer.NONE,
    reference_kind: ConfigReferenceKind = ConfigReferenceKind.NONE,
    path_policy: ConfigPathPolicy = ConfigPathPolicy.NONE,
    local_path: bool = False,
    application_path_boundary: RuntimeApplicationPathBoundary | None = None,
    value_contract: str = "",
    value_unit: str = "",
    **field_options: Any,
) -> Any:
    """创建携带业务语义、路径和部署暴露规则的 Pydantic 字段。

    参数:
        group（RuntimeConfigGroup）表示该字段唯一所属的运行职责分组。
        input_kind（ConfigInputKind）表示环境变量承载普通值、Secret 本身或私密文件引用。
        deployment_exposure（ConfigDeploymentExposure）表示字段在容器部署材料中的暴露方式；默认要求
            同时出现在操作员环境模板和 Compose 后端环境。
        deployment_reason（str）表示采用非默认暴露方式的稳定原因；非默认方式不能为空。
        deployment_default（object）表示正式操作员 Profile 使用的可选默认值；未声明时沿用 Settings
            基础默认。只允许 ``OPERATOR_ENV`` 字段在声明确定性基础默认时使用，且类型必须完全相同。
        compose_managed_value_kind（ConfigComposeManagedValueKind | None）表示 Compose 直接生成该字段值时
            使用的稳定职责；由其他部署契约或 Secret 绑定供值时保持为空。
        projection_ref（str | None）表示该 Settings 字段向窄运行 DTO 投影时承担的唯一语义引用；为空
            表示字段不参与跨边界投影。引用必须采用 ``namespace.field`` 形式，供投影器反射发现。
        projection_source_kind（ConfigProjectionSourceKind）表示 DTO 值直接来自 Settings，还是由组合根把
            私密文件引用转换为不暴露内容的凭证对象。
        activation_role（ConfigActivationRole | None）表示字段是组触发器、启用依赖、安全基线或惰性引用。
        activation_required（bool）表示组启用时该依赖字段必须为真值；只允许用于 ``DEPENDENT``。
        value_normalizer（ConfigValueNormalizer）表示类型解析后由统一分派器执行的值规范化方式。
        reference_kind（ConfigReferenceKind）表示非空值需要通过的中立 provider/adapter 引用契约。
        path_policy（ConfigPathPolicy）表示字符串需要执行的本地文件路径文本约束。
        local_path（bool）表示该字段是需要在组合根冻结的本地路径。
        application_path_boundary（RuntimeApplicationPathBoundary | None）表示本地路径字段必须归属的
            应用根内目录及是否允许更深子目录；空值表示仅采用通用本地路径冻结语义。
        value_contract（str）表示无法从类型和 Pydantic 连续边界自动推导的合法值或格式合同；空值表示
            当前字段完全由类型、Literal 或数值/长度边界描述。
        value_unit（str）表示数值字段的业务计量单位；非数值字段保持为空，由文档生成器显示为不适用。
        field_options（Any）表示原样交给 :func:`pydantic.Field` 的默认值、范围和业务说明参数。

    返回:
        Any: Pydantic 字段描述对象；返回 ``Any`` 与 Pydantic ``Field`` 的类型约定一致。

    异常:
        TypeError: 调用方尝试自行提供 ``json_schema_extra``、绕过统一语义元数据时抛出。
        ValueError: 分组、值策略、部署暴露方式、文档合同或投影关系非法，或字段语义与策略组合矛盾时抛出。

    安全不变量:
        职责分组、路径、部署暴露方式和例外原因与字段 Schema 位于同一真源；字段不能同时漏出
        env.template 与 Compose 而仍通过门禁。
        每个投影字段还必须声明 activation 角色和值处理策略，激活分组直接由 projection namespace 派生；
        trigger/dependent 使用关闭态空默认，baseline 使用非空安全默认，credential_file 只允许 inert，
        避免重复命名空间元数据漂移、角色错配或字段名清单遗漏绕开关闭态和输入安全检查。本地路径
        字段还可在同一声明中登记应用子树，使启动器和部署预检执行相同归属合同。
    """

    if "json_schema_extra" in field_options:
        raise TypeError("config_field 统一维护运行配置语义与部署暴露元数据")
    if not isinstance(group, RuntimeConfigGroup):
        raise ValueError("config_field 必须声明有效 RuntimeConfigGroup")
    if not isinstance(input_kind, ConfigInputKind):
        raise ValueError("config_field 必须声明有效 ConfigInputKind")
    if input_kind is ConfigInputKind.SECRET_VALUE and deployment_exposure is not ConfigDeploymentExposure.RUNTIME_ONLY:
        raise ValueError("机密配置字段必须使用 runtime_only 并由受控 _FILE 补充入口提供")
    if input_kind is ConfigInputKind.SECRET_VALUE and (
        "default" in field_options or "default_factory" in field_options
    ):
        raise ValueError("secret_value 配置不得声明代码默认值")
    normalized_reason = deployment_reason.strip()
    if any(ord(character) < 32 or ord(character) == 127 for character in normalized_reason):
        raise ValueError("配置部署例外原因不得包含控制字符")
    if deployment_exposure is not ConfigDeploymentExposure.OPERATOR_ENV and not normalized_reason:
        raise ValueError("非默认配置部署暴露方式必须说明稳定原因")
    if deployment_exposure is ConfigDeploymentExposure.OPERATOR_ENV and normalized_reason:
        raise ValueError("默认操作员配置不得声明无效部署例外原因")
    if deployment_default is not _DEPLOYMENT_DEFAULT_UNSET:
        if deployment_exposure is not ConfigDeploymentExposure.OPERATOR_ENV:
            raise ValueError("deployment_default 只允许用于操作员 Profile 字段")
        if "default_factory" in field_options or "default" not in field_options:
            raise ValueError("deployment_default 必须与确定性 Settings default 同处声明")
        if type(deployment_default) is not type(field_options["default"]):
            raise ValueError("deployment_default 必须与 Settings default 类型完全相同")
    if compose_managed_value_kind is not None and (
        deployment_exposure is not ConfigDeploymentExposure.COMPOSE_MANAGED
        or not isinstance(compose_managed_value_kind, ConfigComposeManagedValueKind)
    ):
        raise ValueError("Compose 管理值职责只允许用于 compose_managed 字段")
    if projection_ref is not None and (
        not isinstance(projection_ref, str) or _CONFIG_PROJECTION_REF_PATTERN.fullmatch(projection_ref) is None
    ):
        raise ValueError("运行配置 projection_ref 必须采用 namespace.field 安全引用")
    projection_namespace: ConfigProjectionNamespace | None = None
    if projection_ref is not None:
        raw_namespace, _separator, _field_ref = projection_ref.partition(".")
        try:
            projection_namespace = ConfigProjectionNamespace(raw_namespace)
        except ValueError as exc:
            raise ValueError("运行配置 projection_ref 使用未登记命名空间") from exc
    if not isinstance(projection_source_kind, ConfigProjectionSourceKind):
        raise ValueError("运行配置 projection_source_kind 非法")
    if projection_ref is None and projection_source_kind is not ConfigProjectionSourceKind.DIRECT:
        raise ValueError("只有参与 DTO 投影的字段才能声明非 direct 来源")
    if projection_ref is None and activation_role is not None:
        raise ValueError("非投影配置字段不得声明 activation 关系")
    if projection_ref is not None and not isinstance(activation_role, ConfigActivationRole):
        raise ValueError("每个投影配置字段必须声明有效 activation 角色")
    if not isinstance(activation_required, bool):
        raise ValueError("运行配置 activation_required 必须是 bool")
    if not isinstance(value_normalizer, ConfigValueNormalizer):
        raise ValueError("运行配置 value_normalizer 非法")
    if not isinstance(reference_kind, ConfigReferenceKind):
        raise ValueError("运行配置 reference_kind 非法")
    if not isinstance(path_policy, ConfigPathPolicy):
        raise ValueError("运行配置 path_policy 非法")
    if not isinstance(local_path, bool):
        raise ValueError("运行配置 local_path 非法")
    if application_path_boundary is not None and (
        not local_path
        or not isinstance(application_path_boundary, RuntimeApplicationPathBoundary)
    ):
        raise ValueError("application_path_boundary 必须是本地路径字段的登记应用边界")
    normalized_value_contract = _normalize_documentation_contract(value_contract, "value_contract")
    normalized_value_unit = _normalize_documentation_contract(value_unit, "value_unit")
    if normalized_value_contract in {"见类型与组合规则", "见字段说明", "见实现"}:
        raise ValueError("运行配置 value_contract 不得使用无法执行的占位说明")
    if activation_required and activation_role is not ConfigActivationRole.DEPENDENT:
        raise ValueError("只有激活组 dependent 字段可以声明 required")
    if projection_source_kind is ConfigProjectionSourceKind.CREDENTIAL_FILE:
        if input_kind is not ConfigInputKind.SECRET_FILE_REFERENCE:
            raise ValueError("credential_file 投影必须声明 secret_file_reference 输入语义")
        if activation_role is not ConfigActivationRole.INERT:
            raise ValueError("credential_file 投影必须声明 inert 激活角色")
    elif activation_role is ConfigActivationRole.INERT:
        raise ValueError("只有 credential_file 投影可以声明 inert 激活角色")
    if reference_kind is not ConfigReferenceKind.NONE:
        if projection_ref is None or projection_namespace is None:
            raise ValueError("实现引用策略只允许用于投影字段")
        expected_reference_kind = _reference_kind_for_projection_namespace(projection_namespace)
        if reference_kind is not expected_reference_kind:
            raise ValueError("投影 reference 类型与命名空间不一致")
    if path_policy is not ConfigPathPolicy.NONE:
        if projection_source_kind is not ConfigProjectionSourceKind.CREDENTIAL_FILE:
            raise ValueError("本地文件路径策略只允许用于 credential_file 投影")
    elif projection_source_kind is ConfigProjectionSourceKind.CREDENTIAL_FILE:
        raise ValueError("credential_file 投影必须声明本地文件路径策略")
    if path_policy is ConfigPathPolicy.OPTIONAL_LOCAL_FILE and value_normalizer is not ConfigValueNormalizer.STRIP_TEXT:
        raise ValueError("optional_local_file 路径必须先执行 strip_text 规范化")
    if input_kind is ConfigInputKind.SECRET_FILE_REFERENCE and not local_path:
        raise ValueError("secret_file_reference 必须声明 local_path")
    if projection_ref is not None:
        if "default_factory" in field_options or "default" not in field_options:
            raise ValueError("投影配置字段必须声明确定性 default")
        if activation_role in {ConfigActivationRole.TRIGGER, ConfigActivationRole.DEPENDENT} and bool(
            field_options["default"]
        ):
            raise ValueError("trigger/dependent 投影字段 default 必须为关闭态空值")
        if activation_role is ConfigActivationRole.BASELINE and not bool(field_options["default"]):
            raise ValueError("baseline 投影字段 default 必须提供非空安全基线")
    schema_metadata: dict[str, Any] = {
        _CONFIG_INPUT_KIND_METADATA_KEY: input_kind.value,
        _CONFIG_LOCAL_PATH_METADATA_KEY: local_path,
        _CONFIG_GROUP_METADATA_KEY: group.value,
        _CONFIG_DEPLOYMENT_EXPOSURE_METADATA_KEY: deployment_exposure.value,
        _CONFIG_DEPLOYMENT_REASON_METADATA_KEY: normalized_reason,
        _CONFIG_COMPOSE_MANAGED_VALUE_KIND_METADATA_KEY: (
            compose_managed_value_kind.value if compose_managed_value_kind is not None else None
        ),
        _CONFIG_PROJECTION_REF_METADATA_KEY: projection_ref,
        _CONFIG_PROJECTION_SOURCE_KIND_METADATA_KEY: projection_source_kind.value,
        _CONFIG_ACTIVATION_ROLE_METADATA_KEY: activation_role.value if activation_role is not None else None,
        _CONFIG_ACTIVATION_REQUIRED_METADATA_KEY: activation_required,
        _CONFIG_VALUE_NORMALIZER_METADATA_KEY: value_normalizer.value,
        _CONFIG_REFERENCE_KIND_METADATA_KEY: reference_kind.value,
        _CONFIG_PATH_POLICY_METADATA_KEY: path_policy.value,
        _CONFIG_APPLICATION_PATH_BOUNDARY_METADATA_KEY: (
            application_path_boundary.relative_path.as_posix()
            if application_path_boundary is not None
            else None
        ),
        _CONFIG_APPLICATION_PATH_ALLOW_DESCENDANTS_METADATA_KEY: (
            application_path_boundary.allow_descendants
            if application_path_boundary is not None
            else None
        ),
        _CONFIG_VALUE_CONTRACT_METADATA_KEY: normalized_value_contract,
        _CONFIG_VALUE_UNIT_METADATA_KEY: normalized_value_unit,
    }
    if deployment_default is not _DEPLOYMENT_DEFAULT_UNSET:
        schema_metadata[_CONFIG_DEPLOYMENT_DEFAULT_METADATA_KEY] = deployment_default
    return Field(
        json_schema_extra=schema_metadata,
        **field_options,
    )


def _normalize_documentation_contract(value: str, label: str) -> str:
    """规范化字段级配置文档合同并拒绝不可稳定渲染的文本。

    参数:
        value（str）表示合法值合同或计量单位说明。
        label（str）表示错误定位使用的元数据名称。

    返回:
        str: 去除首尾空白后的合同文本；空字符串表示该信息可由类型推导或不适用。

    异常:
        ValueError: 值不是字符串、含首尾空白、控制字符或换行时抛出。

    边界:
        文案与字段 Schema 同处一处声明；生成器只消费元数据，不按字段名维护合法值或单位清单。
    """

    if not isinstance(value, str):
        raise ValueError(f"运行配置 {label} 必须是字符串")
    normalized = value.strip()
    if normalized != value or any(ord(character) < 32 or ord(character) == 127 for character in value):
        raise ValueError(f"运行配置 {label} 不得包含首尾空白或控制字符")
    return normalized
