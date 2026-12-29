"""按固定优先级读取环境和 Secret 文件，拒绝来源冲突与未知键，并返回冻结 Settings 及来源快照。

本模块负责来源冲突、未知键、私密文件读取、Pydantic 错误归一和来源快照；字段语义只由 Settings 定义。
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping, MutableMapping, Sequence
from dataclasses import dataclass
from os import environ as process_environment
from pathlib import Path
from types import MappingProxyType

from pydantic import ValidationError

from agent_contracts.deployment.configuration import (
    RUNTIME_CONFIG_ENVIRONMENT_PREFIX,
    DeploymentSecretBinding,
)
from app.filesystem.local_paths import resolve_application_local_path
from app.filesystem.private_files import read_private_text
from app.settings.deployment import (
    ConfigValueSource,
    _field_environment_names,
    _validated_runtime_environment_supplements,
    config_environment_name,
)
from app.settings.diagnostics import config_input_kind
from app.settings.field_metadata import ConfigInputKind
from app.settings.models import Settings
from app.settings.sections.runtime import HttpProcessSettings
from host_filesystem.path_safety import normalize_absolute_path

_MAX_UNKNOWN_CONFIG_NAMES_IN_ERROR = 8
_SAFE_ENVIRONMENT_NAME_PATTERN = re.compile(r"[A-Z][A-Z0-9_]{0,127}")


def _active_environment(environ: Mapping[str, str] | None) -> Mapping[str, str]:
    """选择本次配置加载唯一使用的环境映射。

    参数:
        environ（Mapping[str, str] | None）表示调用方冻结的环境快照；为 None 时读取当前进程环境。

    返回:
        Mapping[str, str]: 显式快照本身，或未提供快照时的进程环境只读入口。

    副作用:
        仅在 ``environ`` 为 None 时暴露当前进程环境映射；本函数不修改任何环境变量。
    """

    if environ is not None:
        return environ
    return process_environment


@dataclass(frozen=True, slots=True)
class RuntimeConfigurationIssue:
    """一项不含输入值的结构化运行配置问题。

    字段:
        field_ref（str | None）表示 Settings 字段引用；模型级组合错误为 ``None``。
        message（str）表示 Pydantic 生成的稳定校验原因，不含输入值或错误文档 URL。
    """

    field_ref: str | None
    message: str


class RuntimeConfigurationError(ValueError):
    """运行配置失败的结构化脱敏异常。

    职责:
        向启动器提供字段定位和稳定校验原因，同时移除 Pydantic 原始输入值、Secret 内容与文档 URL。

    边界:
        只用于配置入口；业务错误、上游错误和 HTTP 响应体不使用本异常。
    """

    def __init__(self, issues: tuple[RuntimeConfigurationIssue, ...]) -> None:
        """保存非空问题集合并生成稳定的人类可读摘要。

        参数:
            issues（tuple[RuntimeConfigurationIssue, ...]）表示按 Pydantic 返回顺序排列的结构化问题。

        异常:
            ValueError: 问题集合为空、含错误类型或消息为空时抛出。
        """

        if not issues or any(not isinstance(issue, RuntimeConfigurationIssue) or not issue.message for issue in issues):
            raise ValueError("RuntimeConfigurationError 必须接收非空结构化问题")
        self.issues = issues
        summaries = tuple(f"{issue.field_ref or 'settings'}: {issue.message}" for issue in issues)
        super().__init__("运行配置校验失败: " + "; ".join(summaries))


@dataclass(frozen=True)
class RuntimeSettingsSnapshot[S: HttpProcessSettings]:
    """一次运行配置解析结果。

    字段:
        settings（Settings）表示已经完成字段、组合关系和 Secret 互斥校验的不可变语义快照。
        sources（Mapping[str, ConfigValueSource]）表示每个字段的有效来源类别。
        source_references（Mapping[str, str]）表示通过 ``secret_file`` 提供值时已经解析的文件引用；
            不保存文件内容。

    安全不变量:
        两个映射均只读；文件引用属于可排障位置事实，Secret 内容只存在于 ``settings`` 的受保护字段。
    """

    settings: S
    sources: Mapping[str, ConfigValueSource]
    source_references: Mapping[str, str]


def load_runtime_settings(
    environ: Mapping[str, str] | None = None,
    *,
    application_root: Path,
) -> Settings:
    """从唯一入口读取运行配置。

    参数:
        environ（Mapping[str, str] | None）表示待读取的环境变量映射；为 None 时使用当前进程环境。
        application_root（Path）表示解析相对 ``_FILE`` 引用的显式绝对应用工作根。

    返回:
        Settings: 已完成组合校验的应用运行配置。

    异常:
        RuntimeConfigurationError: Secret 文件未通过私密读取边界，或字段/组合规则非法时抛出。
        ValueError: 出现未知项目配置键、Secret 来源冲突或缺少必填 Secret 来源时抛出。

    安全不变量:
        本函数不读取 JSON、`.env` 或本地覆盖文件；调用方只能通过显式环境变量或受支持的 `_FILE`
        Secret 引用提供值。
    """

    return load_runtime_settings_snapshot(environ, application_root=application_root).settings


def load_runtime_settings_snapshot(
    environ: Mapping[str, str] | None = None,
    *,
    application_root: Path,
) -> RuntimeSettingsSnapshot[Settings]:
    """读取带脱敏来源元数据的唯一运行配置快照。

    参数:
        environ（Mapping[str, str] | None）表示环境变量映射；为 `None` 时只读取当前进程环境一次。
        application_root（Path）表示解析相对 Secret 文件引用的显式绝对应用工作根。

    返回:
        RuntimeSettingsSnapshot: 配置模型、来源类别与文件引用，供启动器和配置诊断复用。

    异常:
        RuntimeConfigurationError: Secret 文件未通过私密读取边界，或任一配置未通过 Pydantic/组合校验时
            抛出；问题只携带 Settings 字段引用和稳定原因。
        ValueError: `LYRAFLOCK_AI_*` 下出现未知键、直接 Secret 与 `_FILE` 并存或缺少必填 Secret 来源时
            抛出。

    副作用:
        仅对本次实际配置的已登记 ``secret_file`` 补充入口，通过统一私密文件边界各读取一次；不创建目录
        或写入文件。
    """

    return _load_profile(Settings, environ, application_root)






def _load_profile[S: HttpProcessSettings](
    model: type[S], environ: Mapping[str, str] | None, application_root: Path,
) -> RuntimeSettingsSnapshot[S]:
    frozen_application_root = normalize_absolute_path(application_root, field_name="application_root")
    active_environ = _active_environment(environ)
    field_env_names = {k: v for k, v in _field_environment_names().items() if k in model.model_fields}
    supplements = tuple(item for item in _validated_runtime_environment_supplements()
                        if item.settings_field_name in model.model_fields)
    allowed_names = frozenset(field_env_names.values()) | frozenset(
        supplement.runtime_environment_name for supplement in supplements
    )
    unknown_names = sorted(
        name
        for name in active_environ
        if name.startswith(RUNTIME_CONFIG_ENVIRONMENT_PREFIX) and name not in allowed_names
    )
    if unknown_names:
        raise ValueError(_summarize_unknown_environment_names(unknown_names))

    overrides: dict[str, object] = {}
    sources: dict[str, ConfigValueSource] = {field_name: "default" for field_name in model.model_fields}
    source_references: dict[str, str] = {}
    for field_name, env_name in field_env_names.items():
        if env_name in active_environ:
            overrides[field_name] = active_environ[env_name]
            sources[field_name] = "environment"
    _apply_runtime_environment_supplements(
        active_environ=active_environ,
        field_environment_names=field_env_names,
        overrides=overrides,
        sources=sources,
        source_references=source_references,
        application_root=frozen_application_root,
        supplements=supplements,
    )
    _validate_required_secret_inputs(
        model=model,
        overrides=overrides,
        field_environment_names=field_env_names,
        supplements=supplements,
    )
    try:
        settings = model.model_validate(overrides)
    except ValidationError as exc:
        raise RuntimeConfigurationError(_validation_issues(exc)) from exc
    return RuntimeSettingsSnapshot(settings, MappingProxyType(sources), MappingProxyType(source_references))


def _validate_required_secret_inputs(
    *,
    model: type[HttpProcessSettings] = Settings,
    overrides: Mapping[str, object],
    field_environment_names: Mapping[str, str],
    supplements: tuple[DeploymentSecretBinding, ...],
) -> None:
    """从字段必填性与补充入口派生缺失 Secret 的脱敏诊断。

    参数:
        overrides（Mapping[str, object]）表示已合并直接环境值与补充文件内容的字段覆盖映射。
        field_environment_names（Mapping[str, str]）表示 Settings 字段到规范直接环境键的完整映射。
        supplements（tuple[DeploymentSecretBinding, ...]）表示本次入口已完成闭合校验的补充规则快照。

    返回:
        None: 所有必填 ``secret_value`` 字段都已有直接值或补充文件值时不产生结果。

    异常:
        ValueError: 任一必填 Secret 没有有效来源时抛出；消息只列规范键名，不包含值或文件路径。
        RuntimeError: 字段元数据、环境键映射或补充入口注册不闭合时抛出。

    安全不变量:
        必填 ``SECRET_VALUE`` 字段通过字段元数据及已登记的唯一补充入口统一检查缺失来源。
    """

    supplements_by_field: dict[str, list[str]] = {}
    for supplement in supplements:
        supplements_by_field.setdefault(
            supplement.settings_field_name,
            [],
        ).append(supplement.runtime_environment_name)
    missing_source_labels: list[str] = []
    for field_name, field_info in model.model_fields.items():
        if (
            config_input_kind(field_name) is not ConfigInputKind.SECRET_VALUE
            or not field_info.is_required()
            or field_name in overrides
        ):
            continue
        if field_name not in field_environment_names:
            raise RuntimeError(f"运行配置字段环境变量映射不一致: {field_name}")
        direct_name = field_environment_names[field_name]
        if direct_name != config_environment_name(field_name):
            raise RuntimeError(f"运行配置字段环境变量映射不一致: {field_name}")
        source_names = (direct_name, *supplements_by_field.get(field_name, ()))
        missing_source_labels.append(" 或 ".join(source_names))
    if missing_source_labels:
        raise ValueError("缺少必填 Secret 配置: " + "；".join(missing_source_labels))


def _apply_runtime_environment_supplements(
    *,
    active_environ: Mapping[str, str],
    field_environment_names: Mapping[str, str],
    overrides: MutableMapping[str, object],
    sources: MutableMapping[str, ConfigValueSource],
    source_references: MutableMapping[str, str],
    application_root: Path,
    supplements: tuple[DeploymentSecretBinding, ...],
) -> None:
    """消费补充环境键并把值写入目标 Settings 字段。

    参数:
        active_environ（Mapping[str, str]）表示本次唯一配置读取冻结的环境变量映射。
        field_environment_names（Mapping[str, str]）表示 Settings 字段到直接规范环境键的映射。
        overrides（MutableMapping[str, object]）表示即将交给 Pydantic 的字段覆盖映射；函数原地写入
            补充键解析结果。
        sources（MutableMapping[str, ConfigValueSource]）表示字段来源映射；函数原地标记 Secret 文件来源。
        source_references（MutableMapping[str, str]）表示字段到已解析文件引用的映射；函数原地登记路径。
        application_root（Path）表示唯一配置入口冻结的绝对应用工作根。
        supplements（tuple[DeploymentSecretBinding, ...]）表示本次入口已完成闭合校验的补充规则快照。

    异常:
        RuntimeConfigurationError: Secret 文件无法安全读取时抛出，并以目标 Settings 字段作为结构化定位。
        ValueError: 同一字段的直接环境键与补充 Secret 文件键同时出现时抛出。
        RuntimeError: 补充规则声明了当前入口不支持的值来源时抛出。

    副作用:
        对已配置的 ``secret_file`` 补充键通过统一私密文件边界读取一次；不创建目录、不写文件；只保存
        已解析文件引用，不保存文件内容。

    安全不变量:
        统一配置入口接受的每个补充键都必须在这里被消费，不能出现“通过未知键校验但值被静默忽略”的旁路。
    """

    for supplement in supplements:
        raw_value = active_environ.get(supplement.runtime_environment_name)
        if raw_value is None:
            continue
        direct_environment_name = field_environment_names[supplement.settings_field_name]
        if direct_environment_name in active_environ:
            raise ValueError(f"{direct_environment_name} 或 " f"{supplement.runtime_environment_name} 只能二选一提供")
        try:
            secret_path = resolve_application_local_path(
                raw_value,
                application_root=application_root,
                field_name=supplement.runtime_environment_name,
            )
            overrides[supplement.settings_field_name] = read_private_text(
                secret_path,
                purpose=supplement.runtime_environment_name,
                allow_empty=supplement.allow_empty,
                max_bytes=supplement.max_bytes,
            )
        except ValueError as exc:
            raise RuntimeConfigurationError(
                (
                    RuntimeConfigurationIssue(
                        field_ref=supplement.settings_field_name,
                        message="Secret 文件未通过私密文件校验",
                    ),
                )
            ) from exc
        sources[supplement.settings_field_name] = "secret_file"
        source_references[supplement.settings_field_name] = str(secret_path)


def _summarize_unknown_environment_names(unknown_names: Sequence[str]) -> str:
    """生成有界且防日志注入的未知配置键摘要。

    参数:
        unknown_names（Sequence[str]）表示已确认不属于规范 Settings 字段或受支持 ``_FILE`` 引用的键名。

    返回:
        str: 最多列出八个安全 ASCII 键名；过长、含控制字符或非规范字符的名称替换为 SHA-256 脱敏引用，
        其余项只报告数量。

    安全不变量:
        环境值永不进入摘要；攻击者控制的键名不能通过换行或超大清单污染启动日志。
    """

    display_names: list[str] = []
    for name in sorted(set(unknown_names))[:_MAX_UNKNOWN_CONFIG_NAMES_IN_ERROR]:
        if _SAFE_ENVIRONMENT_NAME_PATTERN.fullmatch(name):
            display_names.append(name)
            continue
        digest = hashlib.sha256(name.encode("utf-8", errors="surrogatepass")).hexdigest()[:12]
        display_names.append(f"unknown_config_name_{digest}")
    omitted_count = len(set(unknown_names)) - len(display_names)
    suffix = f"；另有 {omitted_count} 项未展开" if omitted_count else ""
    return f"存在未知 LYRAFLOCK_AI_* 配置: {', '.join(display_names)}{suffix}"


def _validation_issues(error: ValidationError) -> tuple[RuntimeConfigurationIssue, ...]:
    """把 Pydantic 错误转换为不含原始输入的结构化问题。

    参数:
        error（ValidationError）表示 Settings 字段或组合关系校验失败。

    返回:
        tuple[RuntimeConfigurationIssue, ...]: 只含当前 Settings 字段引用与稳定消息的问题序列；模型级
            组合错误不伪造字段定位。

    安全不变量:
        使用 ``include_input=False`` 和 ``include_url=False``，不得回退到 ``str(error)``。
    """

    issues: list[RuntimeConfigurationIssue] = []
    for item in error.errors(include_input=False, include_url=False):
        location_parts = item.get("loc", ())
        field_ref = (
            str(location_parts[0])
            if len(location_parts) == 1 and str(location_parts[0]) in Settings.model_fields
            else None
        )
        message = str(item.get("msg", "配置值非法"))
        issues.append(RuntimeConfigurationIssue(field_ref=field_ref, message=message))
    if not issues:
        issues.append(RuntimeConfigurationIssue(field_ref=None, message="配置值非法"))
    return tuple(issues)
