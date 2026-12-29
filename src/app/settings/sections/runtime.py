"""声明 Uvicorn 监听、发布身份、部署标签、日志级别和进程级资源预算等基础运行字段。"""

from __future__ import annotations

from ipaddress import ip_address
from typing import Literal

from pydantic import BaseModel, ConfigDict, ValidationInfo, field_validator

from agent_contracts.release_identity import APPLICATION_VERSION
from agent_contracts.runtime_topology import load_frozen_runtime_topology
from agent_runtime.configuration import RuntimeConfiguration
from app.schemas.common import validate_safe_reference_text
from app.schemas.health import HEALTH_PUBLIC_METADATA_MAX_LENGTH
from app.settings.field_metadata import (
    ConfigComposeManagedValueKind,
    ConfigDeploymentExposure,
    ConfigValueNormalizer,
    RuntimeConfigGroup,
    config_field,
)
from app.settings.sections._shared import (
    _RUNTIME_LABEL_VALUE_CONTRACT,
)

_FROZEN_RUNTIME_TOPOLOGY = load_frozen_runtime_topology()


_RUNTIME_DEFAULTS = RuntimeConfiguration()


class HttpProcessSettings(BaseModel):
    """仅声明 HTTP 监听、日志和制品身份，独立进程不访问应用存储或账号目录。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    bind_host: str = config_field(
        RuntimeConfigGroup.SERVER,
        deployment_exposure=ConfigDeploymentExposure.COMPOSE_MANAGED,
        deployment_reason="容器后端固定监听 Compose 私网接口，宿主操作员不得改成另一监听边界",
        compose_managed_value_kind=ConfigComposeManagedValueKind.BACKEND_BIND_HOST,
        default="localhost",
        value_contract="非空主机名或不带方括号/端口的 IP 字面量；不得含空白、scheme 或路径",
        description="Uvicorn 监听主机；部署可显式配置非 loopback 地址",
    )

    port: int = config_field(
        RuntimeConfigGroup.SERVER,
        deployment_exposure=ConfigDeploymentExposure.COMPOSE_MANAGED,
        deployment_reason="容器后端端口由 Compose 网络和健康检查共同固定，宿主只配置网关公开端口",
        compose_managed_value_kind=ConfigComposeManagedValueKind.BACKEND_PORT,
        default=_FROZEN_RUNTIME_TOPOLOGY.backend.internal_http_port,
        ge=1,
        le=65_535,
        value_unit="TCP 端口号",
        description="Uvicorn HTTP 监听端口",
    )

    deploy_platform: str = config_field(
        RuntimeConfigGroup.SERVER,
        deployment_exposure=ConfigDeploymentExposure.COMPOSE_MANAGED,
        deployment_reason="部署平台标签由 Compose 组合根固定，不能由实例环境模板伪造",
        compose_managed_value_kind=ConfigComposeManagedValueKind.DEPLOY_PLATFORM,
        default="local",
        value_contract=_RUNTIME_LABEL_VALUE_CONTRACT,
        description="部署平台脱敏标签",
    )

    deploy_profile: str = config_field(
        RuntimeConfigGroup.SERVER,
        deployment_exposure=ConfigDeploymentExposure.COMPOSE_MANAGED,
        deployment_reason="部署配置标签只接受 Compose 组合根指定的值",
        compose_managed_value_kind=ConfigComposeManagedValueKind.DEPLOY_PROFILE,
        default="local",
        value_contract=_RUNTIME_LABEL_VALUE_CONTRACT,
        description="部署配置脱敏标签",
    )

    log_level: Literal["critical", "error", "warning", "info"] = config_field(
        RuntimeConfigGroup.SERVER,
        deployment_exposure=ConfigDeploymentExposure.RUNTIME_ONLY,
        deployment_reason="当前容器部署固定使用应用默认日志级别，未开放实例级动态覆盖入口",
        default="info",
        description="应用日志级别",
    )

    app_name: str = config_field(
        RuntimeConfigGroup.SERVER,
        deployment_exposure=ConfigDeploymentExposure.RUNTIME_ONLY,
        deployment_reason="应用名称随制品发布，当前容器实例不提供重命名入口",
        default="通用智能助手",
        value_contract="Unicode 字符串；当前 Settings 不附加长度或字符集限制",
        description="应用展示名称",
    )

    app_version: str = config_field(
        RuntimeConfigGroup.SERVER,
        deployment_exposure=ConfigDeploymentExposure.RUNTIME_ONLY,
        deployment_reason="应用版本随制品发布，不能由实例环境模板覆盖为不真实版本",
        default=APPLICATION_VERSION,
        value_contract="必须精确等于 release/current.json 派生的当前制品版本；任何覆盖漂移均启动失败",
        description="应用版本",
    )

    service_code: str = config_field(
        RuntimeConfigGroup.SERVER,
        deployment_exposure=ConfigDeploymentExposure.RUNTIME_ONLY,
        deployment_reason="服务标识随制品发布，当前容器实例不提供别名入口",
        default="lyraflock",
        min_length=1,
        max_length=HEALTH_PUBLIC_METADATA_MAX_LENGTH,
        value_contract="必须通过公开健康字段的 SafeRef 安全校验",
        description="脱敏服务标识",
    )

    environment: str = config_field(
        RuntimeConfigGroup.SERVER,
        default="local",
        value_contract=_RUNTIME_LABEL_VALUE_CONTRACT,
        description="运行环境标签",
    )

    build_commit: str = config_field(
        RuntimeConfigGroup.SERVER,
        deployment_exposure=ConfigDeploymentExposure.COMPOSE_MANAGED,
        deployment_reason="构建提交号只从 Compose 构建参数镜像，避免实例配置伪造制品来源",
        compose_managed_value_kind=ConfigComposeManagedValueKind.BUILD_COMMIT,
        default="local",
        value_contract="空值规范化为 local；否则完整值必须通过公开健康字段的 SafeRef 安全校验",
        description="构建提交号",
    )

    build_time: str = config_field(
        RuntimeConfigGroup.SERVER,
        deployment_exposure=ConfigDeploymentExposure.COMPOSE_MANAGED,
        deployment_reason="构建时间只从 Compose 构建参数镜像，避免实例配置伪造制品来源",
        compose_managed_value_kind=ConfigComposeManagedValueKind.BUILD_TIME,
        default="",
        max_length=HEALTH_PUBLIC_METADATA_MAX_LENGTH,
        value_contract="空，或去除首尾空白后不含 URL scheme 与路径分隔符的构建时间文本",
        description="构建时间",
    )

    @field_validator("bind_host")
    @classmethod
    def _validate_bind_host(cls, value: str) -> str:
        """校验 Uvicorn 监听主机不携带 URL、路径或端口。

        参数:
            value（str）表示 `LYRAFLOCK_AI_BIND_HOST` 提供的主机名或 IP 字面量。

        返回:
            str: 去除首尾空白后的主机名或规范 IP 文本。

        异常:
            ValueError: 值为空、包含 URL/path/空白、拼接端口或伪装成非法 IP 字面量时抛出。
        """

        normalized = value.strip()
        if not normalized or any(char.isspace() for char in normalized):
            raise ValueError("bind_host 必须是非空主机名或 IP 字面量")
        if "://" in normalized or "/" in normalized or "\\" in normalized:
            raise ValueError("bind_host 不得包含 scheme 或路径")
        if ":" in normalized and not normalized.startswith("["):
            try:
                return ip_address(normalized).compressed
            except ValueError as exc:
                raise ValueError("bind_host 不得拼接端口") from exc
        if normalized.startswith("[") or normalized.endswith("]"):
            raise ValueError("bind_host 的 IPv6 字面量不得包含方括号")
        if len(normalized.split(".")) == 4 and all(part.isdigit() for part in normalized.split(".")):
            try:
                return ip_address(normalized).compressed
            except ValueError as exc:
                raise ValueError("bind_host IP 字面量非法") from exc
        return normalized.lower()

    @field_validator("service_code", "build_time", mode="before")
    @classmethod
    def _strip_public_health_metadata(cls, value: object) -> object:
        """在声明长度边界前规范化会直接投影到健康响应的文本。

        参数:
            value（object）表示服务标识或构建时间的原始配置值。

        返回:
            object: 字符串去除首尾空白；其他类型原样交给 Pydantic 拒绝。
        """

        return value.strip() if isinstance(value, str) else value

    @field_validator("deploy_platform", "deploy_profile", "environment")
    @classmethod
    def _validate_runtime_labels(cls, value: str, info: ValidationInfo) -> str:
        """校验只用于日志与运行摘要的脱敏标签。

        参数:
            value（str）表示部署平台、profile 或环境标签。
            info（ValidationInfo）表示 Pydantic 字段上下文，用于生成稳定错误定位。

        返回:
            str: 去除首尾空白后的短标签。

        异常:
            ValueError: 标签为空、过长或包含 URL、路径、空白时抛出。
        """

        normalized = value.strip()
        if (
            not normalized
            or len(normalized) > 128
            or any(char.isspace() for char in normalized)
            or "://" in normalized
            or "/" in normalized
            or "\\" in normalized
        ):
            raise ValueError(f"{info.field_name} 必须是长度不超过 128 的脱敏短标签")
        return normalized

    @field_validator("service_code")
    @classmethod
    def _validate_service_code(cls, value: str) -> str:
        """按公开健康响应的服务引用合同校验构建期服务标识。

        参数:
            value（str）表示随制品发布的服务标识。

        返回:
            str: 可直接写入 ``HealthData.service`` 的安全引用。

        异常:
            ValueError: 值超过 80 字符或包含环境位置、路径、连接串或凭据形态时抛出。
        """

        return validate_safe_reference_text(value, "service_code")

    @field_validator("app_version")
    @classmethod
    def _validate_application_version(cls, value: str) -> str:
        """要求运行期公开版本与制品发布身份精确一致。

        参数:
            value（str）表示默认值或 ``LYRAFLOCK_AI_APP_VERSION`` 提交的候选版本。

        返回:
            str: 与 ``release/current.json`` 派生常量一致的当前制品版本。

        异常:
            ValueError: 环境或调用方试图把运行期健康信息、OpenAPI 标题改写为其他版本时抛出。

        治理:
            字段保留在统一 Settings 中供公开响应消费，但版本身份只能来自生成模块；环境入口即使存在
            也只能提交相同值，不能形成第二个版本真源。
        """

        if value != APPLICATION_VERSION:
            raise ValueError("app_version 必须与当前制品发布身份一致")
        return value

    @field_validator("build_commit")
    @classmethod
    def _validate_build_commit(cls, value: str) -> str:
        """校验构建提交号可安全投影为公开短引用。

        参数:
            value（str）表示环境变量 `LYRAFLOCK_AI_BUILD_COMMIT` 提供的提交号。

        返回:
            str: 去除首尾空白后的提交号；空值回退为 `local`。
        """

        normalized = value.strip() or "local"
        return validate_safe_reference_text(normalized, "build_commit")

    @field_validator("build_time")
    @classmethod
    def _validate_build_time(cls, value: str) -> str:
        """校验构建时间可直接投影到公开健康响应。

        参数:
            value（str）表示环境变量 `LYRAFLOCK_AI_BUILD_TIME` 提供的构建时间文本。

        返回:
            str: 去除首尾空白后的构建时间；空值表示未注入。
        """

        if "://" in value or "/" in value or "\\" in value:
            raise ValueError("build_time 不得包含 URL 或路径")
        return value


class RuntimeSettingsSection(HttpProcessSettings):
    """在 HTTP 进程配置上增加任务、插件、日历与应用运行约束。"""

    task_timeout_seconds: int = config_field(
        RuntimeConfigGroup.AGENT, default=_RUNTIME_DEFAULTS.timeout_seconds, ge=1,
        value_unit="秒", description="每个新执行轮的绝对时限，包含排队；重启和自动恢复沿用该轮受理值",
    )
    task_model_call_limit: int = config_field(
        RuntimeConfigGroup.AGENT, default=_RUNTIME_DEFAULTS.limits.model_calls, ge=1,
        value_unit="次", description="每轮根任务及全部子任务共享的模型调用额度",
    )
    task_tool_call_limit: int = config_field(
        RuntimeConfigGroup.AGENT, default=_RUNTIME_DEFAULTS.limits.tool_calls, ge=1,
        value_unit="次", description="每轮根任务及全部子任务共享的工具派发额度，恢复时重新派发也计数",
    )
    task_delegation_limit: int = config_field(
        RuntimeConfigGroup.AGENT, default=_RUNTIME_DEFAULTS.limits.delegations, ge=0,
        value_unit="个", description="每轮根任务可创建的只读子任务总额度",
    )
    task_delegation_depth: int = config_field(
        RuntimeConfigGroup.AGENT, default=_RUNTIME_DEFAULTS.limits.delegation_depth, ge=0, le=2,
        value_unit="层", description="允许的委派深度，最多两层",
    )
    task_active_children: int = config_field(
        RuntimeConfigGroup.AGENT, default=_RUNTIME_DEFAULTS.limits.active_children, ge=1, le=2,
        value_unit="个", description="同一根任务最多同时执行两个只读子任务；模型调用另受共享资源容量约束",
    )
    task_input_limit_bytes: int = config_field(
        RuntimeConfigGroup.AGENT, default=_RUNTIME_DEFAULTS.limits.input_bytes, ge=1,
        value_unit="UTF-8 字节", description="完整模型请求的输入容量，包含工具定义和私有续接",
    )

    reload: bool = config_field(
        RuntimeConfigGroup.SERVER,
        deployment_exposure=ConfigDeploymentExposure.RUNTIME_ONLY,
        deployment_reason="容器部署禁止内置热重载，进程更新只能通过受控容器重启完成",
        default=False,
        description="内置 Uvicorn 热重载固定禁用；源码变更通过外部进程重启并重新冻结配置",
    )

    plugin_configuration_file: str = config_field(
        RuntimeConfigGroup.SERVER,
        deployment_exposure=ConfigDeploymentExposure.COMPOSE_MANAGED,
        deployment_reason="正式容器只读挂载插件配置目录，宿主路径由实例 Profile 独立登记",
        compose_managed_value_kind=ConfigComposeManagedValueKind.PLUGIN_CONFIGURATION_FILE,
        local_path=True,
        value_normalizer=ConfigValueNormalizer.STRIP_TEXT,
        default="",
        value_contract=(
            "空表示未配置插件部署声明；非空为受管插件 JSON 文件路径，"
            "相对路径按显式应用根解析且不能越界，秘密只保存引用"
        ),
        description="插件服务绑定及凭证引用；启用状态和可编辑参数由实例持久化策略持有",
    )

    @field_validator("plugin_configuration_file")
    @classmethod
    def _validate_plugin_configuration_file(cls, value: str) -> str:
        """插件配置只接受本地文件，具体文件身份在受控加载时复核。"""
        if "://" in value or any(character in value for character in "\x00\r\n"):
            raise ValueError("plugin_configuration_file 必须是本地文件路径")
        return value
