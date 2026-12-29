"""Settings 环境加载、Secret 文件、元数据投影、诊断脱敏与 Uvicorn 启动边界测试。"""

from __future__ import annotations

import io
import json
import operator
import os
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path, PurePosixPath, PureWindowsPath

import pytest

import start
from agent_contracts.deployment.runtime_layout import OPERATION_LOCK_RUNTIME_TARGET
from agent_contracts.release_identity import (
    APPLICATION_VERSION,
)
from agent_contracts.runtime_topology import load_frozen_runtime_topology
from app.composition.paths import _runtime_path_identity, freeze_runtime_local_paths
from app.filesystem.runtime_volume_locks import OperationLockMode
from app.settings.config import (
    ConfigActivationRole,
    ConfigDeploymentExposure,
    ConfigInputKind,
    ConfigPathPolicy,
    ConfigProjectionNamespace,
    ConfigProjectionSourceKind,
    ConfigReferenceKind,
    ConfigValueNormalizer,
    RuntimeConfigGroup,
    RuntimeConfigurationError,
    RuntimeSettingsSnapshot,
    Settings,
    config_activation_binding,
    config_deployment_rule,
    config_field,
    config_group,
    config_input_kind,
    config_projection_binding,
    config_value_policy,
    config_value_sources,
    runtime_config_deployment_rules,
    runtime_config_group_fields,
    runtime_config_local_paths,
    runtime_deployment_environment_rules,
    runtime_environment_names,
)
from app.settings.config import (
    load_runtime_settings_snapshot as _load_runtime_settings_snapshot,
)
from start import (
    RuntimeConfig,
    describe_runtime_config,
    main,
)
from start import (
    load_runtime_config as _load_runtime_config,
)
from tests.settings_test_support import (
    build_test_runtime_environment,
    build_test_settings,
)

_FROZEN_RUNTIME_TOPOLOGY = load_frozen_runtime_topology()

pytestmark = pytest.mark.usefixtures("prevalidated_windows_private_acl")

_TEST_MODEL_PROVIDER_REF = "test_model_provider_v1"

def _invoke_untrusted(
    function: Callable[..., object],
    /,
    *args: object,
) -> object:
    """从动态调用边界提交故意非法的测试输入。

    参数:
        function（Callable[..., object]）表示接受故意非法参数的真实函数边界。
        args（object）表示原样转交真实边界的位置参数，允许负测保留非法形态。

    返回:
        object: 从动态调用边界提交故意非法的测试输入。
    """

    return function(*args)

def _valid_env(**overrides: str) -> dict[str, str]:
    """构造包含必填后端 token 的完整测试环境。

    参数:
        overrides（str）表示要覆盖或新增的规范环境变量。

    返回:
        dict[str, str]: 可直接传给唯一配置入口的隔离环境映射。
    """

    return build_test_runtime_environment(**overrides)

def load_runtime_settings_snapshot(
    environment: Mapping[str, str],
    *,
    application_root: Path,
) -> RuntimeSettingsSnapshot[Settings]:
    """通过生产入口加载显式补齐测试 Secret 的配置快照。

    参数:
        environment（Mapping[str, str]）表示显式注入配置加载器的环境变量映射。
        application_root（Path）表示加载配置时作为相对路径锚点的应用根目录。

    返回:
        RuntimeSettingsSnapshot: 通过生产入口加载显式补齐测试 Secret 的配置快照。
    """

    return _load_runtime_settings_snapshot(
        environment,
        application_root=application_root,
    )

def load_runtime_config(
    environment: Mapping[str, str] | None = None,
    *,
    application_root: Path | None = None,
) -> RuntimeConfig:
    """通过生产启动入口加载显式补齐测试 Secret 的运行配置。

    参数:
        environment（Mapping[str, str] | None）表示显式注入配置加载器的环境变量映射。
        application_root（Path | None）表示加载配置时作为相对路径锚点的应用根目录。

    返回:
        RuntimeConfig: 通过生产启动入口加载显式补齐测试 Secret 的运行配置。
    """

    return _load_runtime_config(
        environment or {},
        application_root=application_root,
    )

def test_runtime_config_group_fields_are_structurally_immutable() -> None:
    """配置诊断与文档共享的分组真源不得被调用方原地篡改。"""

    groups = runtime_config_group_fields()

    with pytest.raises(TypeError):
        _invoke_untrusted(operator.setitem, groups, "Injected", ("port",))
    assert "Injected" not in runtime_config_group_fields()

def test_runtime_config_groups_are_derived_from_field_metadata_and_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """字段职责只在 config_field 声明一次；元数据缺失不得回退到字段名或第二份清单。"""

    assert config_group("bind_host") is RuntimeConfigGroup.SERVER
    assert config_group("wb_identity_postgres_secret_file") is RuntimeConfigGroup.STORAGE
    assert config_group("conversation_max_messages") is RuntimeConfigGroup.CONVERSATION
    assert config_group("conversation_postgres_secret_file") is RuntimeConfigGroup.STORAGE
    assert config_group("model_gateway_provider_ref") is RuntimeConfigGroup.MODEL
    assert config_group("task_timeout_seconds") is RuntimeConfigGroup.AGENT
    assert config_group("plugin_configuration_file") is RuntimeConfigGroup.SERVER

    field = Settings.model_fields["port"]
    monkeypatch.setattr(field, "json_schema_extra", {})
    with pytest.raises(RuntimeError, match="缺少职责分组"):
        config_group("port")

def test_defaults_and_server_overrides_share_single_settings_model() -> None:
    """启动器必须只从统一 Settings 读取 Server 字段。"""

    config = load_runtime_config(
        _valid_env(
            LYRAFLOCK_AI_BIND_HOST="0.0.0.0",
            LYRAFLOCK_AI_PORT="8123",
            LYRAFLOCK_AI_DEPLOY_PLATFORM="docker_compose",
            LYRAFLOCK_AI_DEPLOY_PROFILE="preprod",
            LYRAFLOCK_AI_LOG_LEVEL="warning",
        )
    )

    assert isinstance(config.settings, Settings)
    assert config.settings.bind_host == "0.0.0.0"
    assert config.settings.port == 8123
    assert config.settings.log_level == "warning"
    assert config.settings.reload is False
    assert config.settings.app_version == APPLICATION_VERSION

def test_application_version_cannot_be_overridden_away_from_release_identity() -> None:
    """环境配置不得伪造健康响应、OpenAPI 与制品清单中的应用版本。"""

    with pytest.raises(RuntimeConfigurationError, match="app_version 必须与当前制品发布身份一致"):
        load_runtime_config(
            _valid_env(
                LYRAFLOCK_AI_APP_VERSION=f"{APPLICATION_VERSION}-drift",
            )
        )

def test_default_application_root_is_stable_when_process_working_directory_changes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """启动模块位置是默认应用根；外部 supervisor 改变 CWD 不得改写文件归属边界。"""

    monkeypatch.chdir(tmp_path)

    config = load_runtime_config(_valid_env())

    start_file = start.__file__
    assert start_file is not None
    assert config.application_root == Path(start_file).resolve().parent

def test_unknown_environment_name_diagnostic_is_bounded_and_cannot_inject_logs() -> None:
    """未知键诊断应保留可定位名称，同时隐藏控制字符名称并限制输出数量。"""

    malicious_name = "LYRAFLOCK_AI_BAD\nsecret-name"
    unknown_names = [f"LYRAFLOCK_AI_UNKNOWN_{index:02d}" for index in range(12)]
    environment = _valid_env(**{name: "configured" for name in unknown_names})
    environment[malicious_name] = "configured"

    with pytest.raises(ValueError, match="未知 LYRAFLOCK_AI_") as captured:
        load_runtime_config(environment)

    message = str(captured.value)
    assert unknown_names[0] in message
    assert malicious_name not in message
    assert "secret-name" not in message
    assert "unknown_config_name_" in message
    assert "另有 5 项未展开" in message
    assert "\n" not in message

def test_runtime_environment_name_contract_exposes_only_supported_file_reference() -> None:
    """环境键合同必须完整列出规范文件引用，且不得接受 provider 直接 Secret。"""

    names = runtime_environment_names()
    file_names = {name for name in names if name.endswith("_FILE")}

    assert "LYRAFLOCK_AI_STORAGE_BACKUP_KEY_FILE" in names
    assert file_names == {
        "LYRAFLOCK_AI_CONVERSATION_POSTGRES_SECRET_FILE",
        "LYRAFLOCK_AI_WB_IDENTITY_POSTGRES_SECRET_FILE",
        "LYRAFLOCK_AI_WB_OCR_POSTGRES_SECRET_FILE",
        "LYRAFLOCK_AI_WB_UPLOAD_POSTGRES_SECRET_FILE",
        "LYRAFLOCK_AI_MODEL_GATEWAY_CREDENTIAL_FILE",
        "LYRAFLOCK_AI_PLUGIN_CONFIGURATION_FILE",
        "LYRAFLOCK_AI_STORAGE_BACKUP_KEY_FILE",
    }

def test_runtime_path_freeze_is_metadata_complete_and_cwd_independent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """全部 PATH 元数据字段应一次冻结，切换 CWD 不得改变结果或遗漏新增路径字段。"""

    application_root = tmp_path / "application"
    application_root.mkdir()
    external_credential = tmp_path / "external" / "model.secret"
    settings = build_test_settings(
        model_gateway_credential_file=str(external_credential),
    )
    first_cwd = tmp_path / "path-cwd-first"
    second_cwd = tmp_path / "path-cwd-second"
    first_cwd.mkdir()
    second_cwd.mkdir()

    monkeypatch.chdir(first_cwd)
    first = freeze_runtime_local_paths(settings, application_root=application_root)
    monkeypatch.chdir(second_cwd)
    second = freeze_runtime_local_paths(settings, application_root=application_root)

    assert first == second
    path_fields = set(runtime_config_local_paths())
    assert path_fields
    for field_name in path_fields:
        frozen_value = getattr(first, field_name)
        assert isinstance(frozen_value, str)
        assert not frozen_value or Path(frozen_value).is_absolute()
    assert Path(first.conversation_postgres_secret_file).is_relative_to(application_root)
    assert Path(first.model_gateway_credential_file) == external_credential

def test_runtime_path_freeze_rejects_relative_root_and_escape(tmp_path: Path) -> None:
    """组合根不得用相对根或越界相对路径构造看似绝对的运行路径。"""

    settings = build_test_settings()
    with pytest.raises(ValueError, match="application_root.*绝对"):
        freeze_runtime_local_paths(settings, application_root=Path("relative-root"))
    escaping = settings.model_copy(update={"conversation_postgres_secret_file": "../outside.json"})
    with pytest.raises(ValueError, match="不得逃逸"):
        freeze_runtime_local_paths(escaping, application_root=tmp_path)

@pytest.mark.parametrize("identity_path_kind", ("dot_segment", "absolute_alias"))
def test_runtime_path_freeze_rejects_postgres_secret_alias_collision(tmp_path: Path, identity_path_kind: str) -> None:
    """路径冻结后的认证与会话职责 Secret即使原始文本不同也不得指向同一文件。

    参数:
        tmp_path（Path）表示显式应用工作根。
        identity_path_kind（str）表示点号路径或相对/绝对路径别名场景。
    """

    conversation_path = ".local_state/shared.json"
    identity_path = (
        ".local_state/./shared.json"
        if identity_path_kind == "dot_segment"
        else str((tmp_path / conversation_path).resolve())
    )
    settings = build_test_settings(
        conversation_postgres_secret_file=conversation_path,
        wb_identity_postgres_secret_file=identity_path,
    )

    with pytest.raises(ValueError, match="各数据库角色必须分别绑定独立的 Secret"):
        freeze_runtime_local_paths(settings, application_root=tmp_path)

def test_runtime_path_identity_respects_windows_and_posix_case_semantics() -> None:
    """路径身份应折叠 Windows 大小写别名，同时保留 POSIX 大小写不同的独立文件。"""

    windows_upper = PureWindowsPath("C:/application/.local_state/Shared.json")
    windows_lower = PureWindowsPath("c:/application/.local_state/shared.json")
    posix_upper = PurePosixPath("/application/.local_state/Shared.json")
    posix_lower = PurePosixPath("/application/.local_state/shared.json")

    assert _runtime_path_identity(windows_upper) == _runtime_path_identity(windows_lower)
    assert _runtime_path_identity(posix_upper) != _runtime_path_identity(posix_lower)

@pytest.mark.platform_windows
@pytest.mark.skipif(os.name != "nt", reason="仅 Windows 宿主具有大小写不敏感的本地路径语义")
def test_runtime_path_freeze_rejects_windows_case_alias_collision(tmp_path: Path) -> None:
    """冻结边界必须拒绝仅文件名大小写不同的 Windows 双职责 Secret 路径。"""

    settings = build_test_settings().model_copy(
        update={
            "conversation_postgres_secret_file": ".local_state/Shared.json",
            "wb_identity_postgres_secret_file": ".local_state/shared.json",
        }
    )

    with pytest.raises(ValueError, match="各数据库角色必须分别绑定独立的 Secret"):
        freeze_runtime_local_paths(settings, application_root=tmp_path)

@pytest.mark.parametrize(
    ("name", "value"),
    (
        ("LYRAFLOCK_AI_STORAGE_WARNING_RATIO", "nan"),
        ("LYRAFLOCK_AI_STORAGE_BLOCK_RATIO", "inf"),
        ("LYRAFLOCK_AI_MODEL_GATEWAY_TIMEOUT_SECONDS", "-inf"),
        ("LYRAFLOCK_AI_MODEL_GATEWAY_TEMPERATURE", "nan"),
    ),
)
def test_non_finite_floating_configuration_is_rejected(name: str, value: str) -> None:
    """所有配置浮点数必须拒绝 NaN 和无穷值。

    参数:
        name（str）表示当前浮点环境变量名。
        value（str）表示非有限数值文本。
    """

    with pytest.raises(ValueError):
        load_runtime_config(_valid_env(**{name: value}))

@pytest.mark.parametrize(
    "overrides",
    (
        {
            "LYRAFLOCK_AI_DEPLOY_PROFILE": "preprod",
            "LYRAFLOCK_AI_RELOAD": "true",
        },
        {
            "LYRAFLOCK_AI_STORAGE_WARNING_RATIO": "0.96",
            "LYRAFLOCK_AI_STORAGE_BLOCK_RATIO": "0.95",
        },
        {
            "LYRAFLOCK_AI_MODEL_GATEWAY_ENABLED": "true",
        },
    ),
)
def test_mutually_inconsistent_configuration_is_rejected(overrides: dict[str, str]) -> None:
    """Scope、reload 和容量水位互斥关系必须在启动前失败。

    参数:
        overrides（dict[str, str]）表示当前冲突配置组合。
    """

    with pytest.raises(ValueError):
        load_runtime_config(_valid_env(**overrides))

def test_show_config_is_grouped_and_only_redacts_secret_values(tmp_path: Path) -> None:
    """配置诊断隐藏四个 Secret，并原样展示路径、目标、引用、集合和 options。"""

    secret_file = tmp_path / "provider-credential"
    secret_file.write_text("sensitive-test-value", encoding="utf-8")
    secret_file.chmod(0o600)
    config = load_runtime_config(
        {
            "LYRAFLOCK_AI_MODEL_GATEWAY_CREDENTIAL_FILE": str(secret_file),
            "LYRAFLOCK_AI_BIND_HOST": "192.0.2.10",
            "LYRAFLOCK_AI_MODEL_GATEWAY_PROVIDER_REF": _TEST_MODEL_PROVIDER_REF,
            "LYRAFLOCK_AI_MODEL_GATEWAY_PROVIDER_OPTIONS": "region=private-region-name",
            "LYRAFLOCK_AI_CONVERSATION_POSTGRES_SECRET_FILE": "D:/sensitive/state.json",
            "LYRAFLOCK_AI_TASK_TIMEOUT_SECONDS": "123",
            "LYRAFLOCK_AI_TASK_MODEL_CALL_LIMIT": "7",
            "LYRAFLOCK_AI_TASK_TOOL_CALL_LIMIT": "11",
            "LYRAFLOCK_AI_TASK_DELEGATION_LIMIT": "3",
            "LYRAFLOCK_AI_TASK_DELEGATION_DEPTH": "1",
            "LYRAFLOCK_AI_TASK_ACTIVE_CHILDREN": "1",
            "LYRAFLOCK_AI_TASK_INPUT_LIMIT_BYTES": "4096",
        }
    )

    summary = describe_runtime_config(config)
    serialized = json.dumps(summary, ensure_ascii=False)

    assert list(summary) == [
        "Server",
        "Conversation",
        "Storage",
        "Model",
        "Agent",
        "Audit",
    ]
    assert summary["Agent"] == {
        "task_timeout_seconds": {"source": "environment", "value": 123},
        "task_model_call_limit": {"source": "environment", "value": 7},
        "task_tool_call_limit": {"source": "environment", "value": 11},
        "task_delegation_limit": {"source": "environment", "value": 3},
        "task_delegation_depth": {"source": "environment", "value": 1},
        "task_active_children": {"source": "environment", "value": 1},
        "task_input_limit_bytes": {"source": "environment", "value": 4096},
    }
    assert summary["Server"]["bind_host"]["value"] == "192.0.2.10"
    assert summary["Model"]["model_gateway_provider_ref"]["value"] == _TEST_MODEL_PROVIDER_REF
    assert summary["Model"]["model_gateway_provider_options"]["value"] == "region=private-region-name"
    assert summary["Storage"]["conversation_postgres_secret_file"]["value"] == "D:/sensitive/state.json"
    assert "sensitive-test-value" not in serialized

def test_every_runtime_field_declares_deployment_exposure_with_local_exception_reason() -> None:
    """部署暴露规则必须精确覆盖 Settings，且非默认例外均在字段旁说明原因。"""

    rules = runtime_config_deployment_rules()

    assert set(rules) == set(Settings.model_fields)
    assert rules["environment"].exposure is ConfigDeploymentExposure.OPERATOR_ENV
    assert rules["environment"].reason == ""
    assert rules["bind_host"].exposure is ConfigDeploymentExposure.COMPOSE_MANAGED
    assert rules["bind_host"].reason
    assert rules["app_version"].exposure is ConfigDeploymentExposure.RUNTIME_ONLY
    assert rules["app_version"].reason

def test_runtime_deployment_environment_rules_cover_direct_and_file_keys_immutably() -> None:
    """部署规则公开视图必须覆盖全部规范键，并保留 Bearer 文件补充规则。"""

    rules = runtime_deployment_environment_rules()

    assert set(rules) == runtime_environment_names()
    assert rules["LYRAFLOCK_AI_WB_IDENTITY_POSTGRES_SECRET_FILE"].exposure is ConfigDeploymentExposure.COMPOSE_MANAGED
    with pytest.raises(TypeError):
        _invoke_untrusted(operator.setitem, rules, "LYRAFLOCK_AI_INJECTED", object())

def test_missing_config_deployment_metadata_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    """部署元数据丢失时必须阻断清单派生，不能把字段静默排除。

    参数:
        monkeypatch（pytest.MonkeyPatch）表示用于暂时移除字段元数据并在测试后恢复的工具。
    """

    field = Settings.model_fields["port"]
    monkeypatch.setattr(field, "json_schema_extra", None)

    with pytest.raises(RuntimeError, match="缺少部署暴露规则"):
        config_deployment_rule("port")

def test_config_field_rejects_caller_owned_schema_metadata() -> None:
    """配置字段 helper 必须独占展示元数据，防止调用方覆盖安全分类。"""

    with pytest.raises(TypeError, match="统一维护"):
        config_field(
            RuntimeConfigGroup.SERVER,
            json_schema_extra={"unsafe": True},
        )

def test_config_projection_metadata_is_explicit_and_rejects_unsafe_refs() -> None:
    """窄 DTO 投影关系必须与字段 Schema 同源，且不能接受模糊或路径形态引用。"""

    binding = config_projection_binding("model_gateway_provider_options")
    assert binding is not None
    assert binding.namespace is ConfigProjectionNamespace.MODEL_DAILY
    assert binding.field_ref == "provider_options"
    assert binding.source_kind is ConfigProjectionSourceKind.DIRECT
    assert config_projection_binding("port") is None
    with pytest.raises(ValueError, match="namespace.field"):
        config_field(
            RuntimeConfigGroup.SERVER,
            projection_ref="../unsafe",
        )
    with pytest.raises(ValueError, match="未登记命名空间"):
        config_field(
            RuntimeConfigGroup.SERVER,
            projection_ref="unowned.value",
        )

def test_optional_integration_activation_and_projection_sources_share_field_metadata() -> None:
    """每个投影字段必须进入同命名空间 activation 闭包，凭据与基线使用明确非触发角色。"""

    daily_trigger = config_activation_binding("model_gateway_provider_ref")
    daily_endpoint = config_activation_binding("model_gateway_provider_options")
    daily_credential = config_activation_binding("model_gateway_credential_file")
    daily_timeout = config_activation_binding("model_gateway_timeout_seconds")

    assert config_input_kind("storage_backup_key_file") is ConfigInputKind.SECRET_FILE_REFERENCE
    assert config_input_kind("model_gateway_credential_file") is ConfigInputKind.SECRET_FILE_REFERENCE
    assert config_input_kind("port") is ConfigInputKind.VALUE
    assert config_value_sources("model_gateway_credential_file") == ("environment", "default")
    assert config_value_sources("port") == ("environment", "default")
    assert daily_trigger is not None
    assert daily_trigger.group_ref is ConfigProjectionNamespace.MODEL_DAILY
    assert daily_trigger.role is ConfigActivationRole.TRIGGER
    assert daily_endpoint is not None
    assert daily_endpoint.group_ref is ConfigProjectionNamespace.MODEL_DAILY
    assert daily_endpoint.role is ConfigActivationRole.DEPENDENT
    assert daily_credential is not None
    assert daily_credential.role is ConfigActivationRole.INERT
    assert daily_timeout is not None
    assert daily_timeout.role is ConfigActivationRole.BASELINE
    assert config_activation_binding("plugin_configuration_file") is None
    assert config_activation_binding("port") is None

    model_credential = config_projection_binding("model_gateway_credential_file")
    model_endpoint = config_projection_binding("model_gateway_provider_options")
    assert model_credential is not None
    assert model_credential.source_kind is ConfigProjectionSourceKind.CREDENTIAL_FILE
    assert model_endpoint is not None
    assert model_endpoint.source_kind is ConfigProjectionSourceKind.DIRECT

    trigger_count = {namespace: 0 for namespace in ConfigProjectionNamespace}
    for field_name in Settings.model_fields:
        projection = config_projection_binding(field_name)
        activation = config_activation_binding(field_name)
        assert (projection is None) == (activation is None)
        if projection is None or activation is None:
            continue
        assert activation.group_ref is projection.namespace
        if activation.role is ConfigActivationRole.TRIGGER:
            trigger_count[projection.namespace] += 1
    assert trigger_count == {namespace: 1 for namespace in ConfigProjectionNamespace}

def test_optional_integration_value_policies_are_derived_from_field_metadata() -> None:
    """目标、参数、引用和凭证路径必须从字段 Schema 得到完整策略，不依赖平行字段名清单。"""

    daily_ref = config_value_policy("model_gateway_provider_ref")
    plugin_file = config_value_policy("plugin_configuration_file")
    options = config_value_policy("model_gateway_provider_options")
    credential = config_value_policy("model_gateway_credential_file")
    ordinary = config_value_policy("port")

    assert daily_ref.normalizer is ConfigValueNormalizer.STRIP_TEXT
    assert daily_ref.reference_kind is ConfigReferenceKind.MODEL_PROVIDER
    assert plugin_file.normalizer is ConfigValueNormalizer.STRIP_TEXT
    assert plugin_file.reference_kind is ConfigReferenceKind.NONE
    assert options.normalizer is ConfigValueNormalizer.IMPLEMENTATION_OPTIONS
    assert credential.normalizer is ConfigValueNormalizer.STRIP_TEXT
    assert credential.path_policy is ConfigPathPolicy.OPTIONAL_LOCAL_FILE
    assert ordinary.normalizer is ConfigValueNormalizer.NONE
    assert ordinary.reference_kind is ConfigReferenceKind.NONE
    assert ordinary.path_policy is ConfigPathPolicy.NONE
    assert all(config_value_policy(field_name) for field_name in Settings.model_fields)

def test_single_value_policy_dispatcher_preserves_normalization_and_security_errors() -> None:
    """统一分派器应保持既有规范文本，并继续拒绝歧义引用、URL 凭证路径和非法扩展参数。"""

    settings = build_test_settings(
        model_gateway_provider_ref=" unit_model_provider_v1 ",
        model_gateway_provider_options="region=west;deployment=blue",
        model_gateway_credential_file="  secrets/model-provider.token  ",
    )

    assert settings.model_gateway_provider_ref == "unit_model_provider_v1"
    assert settings.model_gateway_provider_options == "deployment=blue;region=west"
    assert settings.model_gateway_credential_file == "secrets/model-provider.token"
    with pytest.raises(ValueError, match="不得包含空白"):
        build_test_settings(
            model_gateway_provider_ref="unit model provider v1",
        )
    with pytest.raises(ValueError, match="必须是本地文件路径"):
        build_test_settings(
            model_gateway_credential_file="https://secret.invalid/token",
        )
    with pytest.raises(ValueError, match="重复"):
        build_test_settings(
            model_gateway_provider_ref="unit_model_provider_v1",
            model_gateway_provider_options="region=west;region=east",
        )

def test_value_policy_metadata_deletion_and_semantic_drift_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """策略键缺失必须阻断读取，合法策略值则以字段元数据为唯一事实源。

    参数:
        monkeypatch（pytest.MonkeyPatch）表示临时替换字段 Schema 元数据并在测试后恢复。
    """

    field = Settings.model_fields["model_gateway_provider_options"]
    raw_metadata = field.json_schema_extra
    assert isinstance(raw_metadata, dict)
    missing_metadata = dict(raw_metadata)
    del missing_metadata["runtime_config_value_normalizer"]
    monkeypatch.setattr(field, "json_schema_extra", missing_metadata)
    with pytest.raises(RuntimeError, match="缺少值策略元数据"):
        config_value_policy("model_gateway_provider_options")

    drifted_metadata = dict(raw_metadata)
    drifted_metadata["runtime_config_value_normalizer"] = ConfigValueNormalizer.NONE.value
    monkeypatch.setattr(field, "json_schema_extra", drifted_metadata)
    assert config_value_policy("model_gateway_provider_options").normalizer is ConfigValueNormalizer.NONE


def test_config_field_rejects_incomplete_or_mismatched_value_policy() -> None:
    """字段构造期校验 reference、credential_file 与 options 的完整值策略。"""

    ordinary_field = config_field(RuntimeConfigGroup.MODEL, default="")
    assert ordinary_field.default == ""
    projection_field = config_field(
        RuntimeConfigGroup.MODEL,
        projection_ref="model_daily.provider_ref",
        activation_role=ConfigActivationRole.TRIGGER,
        default="",
    )
    assert projection_field.default == ""
    with pytest.raises(ValueError, match="实现引用策略只允许用于投影字段"):
        config_field(
            RuntimeConfigGroup.MODEL,
            reference_kind=ConfigReferenceKind.MODEL_PROVIDER,
            default="",
        )
    with pytest.raises(ValueError, match="必须声明本地文件路径策略"):
        config_field(
            RuntimeConfigGroup.MODEL,
            input_kind=ConfigInputKind.SECRET_FILE_REFERENCE,
            projection_ref="model_daily.credential",
            projection_source_kind=ConfigProjectionSourceKind.CREDENTIAL_FILE,
            activation_role=ConfigActivationRole.INERT,
            value_normalizer=ConfigValueNormalizer.STRIP_TEXT,
            default="",
        )

def test_baseline_and_inert_projection_values_do_not_activate_optional_integrations() -> None:
    """安全基线和凭证文件引用可在关闭态保留，但实现目标依赖仍必须为空。"""

    settings = build_test_settings(
        model_gateway_credential_file="secrets/daily-provider.token",
        model_gateway_timeout_seconds=12.5,
        model_gateway_temperature=0.25,
    )

    assert settings.model_gateway_provider_ref == ""
    assert settings.model_gateway_credential_file == "secrets/daily-provider.token"
    assert settings.model_gateway_timeout_seconds == 12.5
    assert settings.model_gateway_temperature == 0.25

    with pytest.raises(ValueError, match="model_daily 未启用时不得残留依赖配置"):
        build_test_settings(
            model_gateway_provider_options="endpoint_url=http://model.invalid",
        )

def test_config_field_rejects_partial_or_unsafe_projection_activation_metadata() -> None:
    """字段 helper 必须在 Schema 建立完整关系，不能接受半声明或错误必填角色。"""

    with pytest.raises(ValueError, match="参与 DTO 投影"):
        config_field(
            RuntimeConfigGroup.MODEL,
            projection_source_kind=ConfigProjectionSourceKind.CREDENTIAL_FILE,
        )
    with pytest.raises(ValueError, match="必须声明有效 activation 角色"):
        config_field(
            RuntimeConfigGroup.MODEL,
            projection_ref="model_daily.timeout_seconds",
            default=30.0,
        )
    with pytest.raises(ValueError, match="非投影配置字段不得声明 activation"):
        config_field(
            RuntimeConfigGroup.MODEL,
            activation_role=ConfigActivationRole.BASELINE,
            default=30.0,
        )
    with pytest.raises(ValueError, match="dependent"):
        config_field(
            RuntimeConfigGroup.MODEL,
            projection_ref="model_daily.provider_ref",
            activation_role=ConfigActivationRole.TRIGGER,
            activation_required=True,
            default="",
        )
    with pytest.raises(ValueError, match="credential_file.*inert"):
        config_field(
            RuntimeConfigGroup.MODEL,
            input_kind=ConfigInputKind.SECRET_FILE_REFERENCE,
            projection_ref="model_daily.credential",
            projection_source_kind=ConfigProjectionSourceKind.CREDENTIAL_FILE,
            activation_role=ConfigActivationRole.DEPENDENT,
            default="",
        )
    with pytest.raises(ValueError, match="只有 credential_file"):
        config_field(
            RuntimeConfigGroup.MODEL,
            projection_ref="model_daily.timeout_seconds",
            activation_role=ConfigActivationRole.INERT,
            default=30.0,
        )
    with pytest.raises(ValueError, match="default 必须为关闭态空值"):
        config_field(
            RuntimeConfigGroup.MODEL,
            projection_ref="model_daily.timeout_seconds",
            activation_role=ConfigActivationRole.DEPENDENT,
            default=30.0,
        )
    with pytest.raises(ValueError, match="非空安全基线"):
        config_field(
            RuntimeConfigGroup.MODEL,
            projection_ref="model_daily.provider_options",
            activation_role=ConfigActivationRole.BASELINE,
            default="",
        )

def test_activation_closure_rejects_single_field_metadata_deletion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """任一投影字段删除一个 activation 元数据键时，Settings 真源校验必须立即失败。"""

    field = Settings.model_fields["model_gateway_timeout_seconds"]
    raw_metadata = field.json_schema_extra
    assert isinstance(raw_metadata, dict)
    metadata = dict(raw_metadata)
    del metadata["runtime_config_activation_role"]
    monkeypatch.setattr(field, "json_schema_extra", metadata)

    with pytest.raises(RuntimeError, match="缺少激活关系元数据"):
        build_test_settings()

def test_activation_closure_rejects_whole_namespace_metadata_removal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """唯一投影域被整组清空时，不变量不得以空输入闭包继续加载。"""

    daily_fields = tuple(
        field_name
        for field_name in Settings.model_fields
        if (binding := config_projection_binding(field_name)) is not None
        and binding.namespace is ConfigProjectionNamespace.MODEL_DAILY
    )
    assert daily_fields
    for field_name in daily_fields:
        field = Settings.model_fields[field_name]
        raw_metadata = field.json_schema_extra
        assert isinstance(raw_metadata, dict)
        metadata = dict(raw_metadata)
        metadata.update(
            {
                "runtime_config_projection_ref": None,
                "runtime_config_projection_source_kind": ConfigProjectionSourceKind.DIRECT.value,
                "runtime_config_activation_role": None,
                "runtime_config_activation_required": False,
            }
        )
        monkeypatch.setattr(field, "json_schema_extra", metadata)

    with pytest.raises(RuntimeError, match="optional_integration_activation"):
        build_test_settings()

@pytest.mark.parametrize(
    ("field_name", "replacement_role"),
    (
        ("model_gateway_provider_ref", ConfigActivationRole.DEPENDENT),
        ("model_gateway_provider_options", ConfigActivationRole.TRIGGER),
    ),
)
def test_activation_closure_rejects_missing_or_duplicate_trigger(
    monkeypatch: pytest.MonkeyPatch,
    field_name: str,
    replacement_role: ConfigActivationRole,
) -> None:
    """任一命名空间缺少唯一 trigger 或出现第二个 trigger 时都必须在 Settings 层失败。"""

    field = Settings.model_fields[field_name]
    raw_metadata = field.json_schema_extra
    assert isinstance(raw_metadata, dict)
    metadata = dict(raw_metadata)
    metadata["runtime_config_activation_role"] = replacement_role.value
    monkeypatch.setattr(field, "json_schema_extra", metadata)

    with pytest.raises(RuntimeError, match="激活组必须声明唯一触发器: model_daily"):
        build_test_settings()

def test_activation_closure_rejects_role_and_default_metadata_drift(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """基线与依赖角色错配时必须失败；分组只从投影命名空间派生，不保存重复元数据。"""

    endpoint_field = Settings.model_fields["model_gateway_provider_options"]
    timeout_field = Settings.model_fields["model_gateway_timeout_seconds"]
    timeout_raw_metadata = timeout_field.json_schema_extra
    assert isinstance(timeout_raw_metadata, dict)
    timeout_metadata = dict(timeout_raw_metadata)
    timeout_metadata["runtime_config_activation_role"] = ConfigActivationRole.DEPENDENT.value
    monkeypatch.setattr(timeout_field, "json_schema_extra", timeout_metadata)
    with pytest.raises(RuntimeError, match="角色与默认值不一致"):
        build_test_settings()

    monkeypatch.undo()
    endpoint_raw_metadata = endpoint_field.json_schema_extra
    assert isinstance(endpoint_raw_metadata, dict)
    endpoint_metadata = dict(endpoint_raw_metadata)
    endpoint_metadata["runtime_config_activation_role"] = ConfigActivationRole.BASELINE.value
    monkeypatch.setattr(endpoint_field, "json_schema_extra", endpoint_metadata)
    with pytest.raises(RuntimeError, match="角色与默认值不一致"):
        build_test_settings()

def test_config_field_rejects_unexplained_or_spurious_deployment_exception() -> None:
    """字段 helper 必须拒绝无理由例外和默认规则上的无效理由。"""

    with pytest.raises(ValueError, match="必须说明稳定原因"):
        config_field(
            RuntimeConfigGroup.SERVER,
            deployment_exposure=ConfigDeploymentExposure.RUNTIME_ONLY,
        )
    with pytest.raises(ValueError, match="不得声明无效"):
        config_field(
            RuntimeConfigGroup.SERVER,
            deployment_reason="没有实际例外",
        )

def test_config_field_rejects_confidential_operator_environment() -> None:
    """机密字段不得因 helper 默认值自动进入 env.template 与 Compose。"""

    with pytest.raises(ValueError, match="机密配置字段必须使用 runtime_only"):
        config_field(
            RuntimeConfigGroup.SERVER,
            input_kind=ConfigInputKind.SECRET_VALUE,
            default="",
        )

def test_main_show_config_does_not_start_server(monkeypatch: pytest.MonkeyPatch) -> None:
    """只读查看配置时不得启动应用、执行锁或连接数据库。"""
    from lyraflock_server.oci import web
    monkeypatch.setattr(web, "main", lambda: pytest.fail("unexpected server start"))
    output = io.StringIO()
    assert main(["--show-config"], env={}, output=output) == 0
    assert json.loads(output.getvalue())["Server"]["port"]["value"] == 8000


@pytest.mark.parametrize("env", [
    {"LYRAFLOCK_AI_PORT": "bad"}, {"LYRAFLOCK_AI_UNRECOGNIZED": "do-not-display"},
    {"LYRAFLOCK_AI_MODEL_GATEWAY_CREDENTIAL_FILE": "https://do-not-display"},
])
def test_main_rejects_invalid_configuration_without_echo(env: dict[str, str]) -> None:
    """禁止在命令行回显无效输入。"""
    error = io.StringIO()
    assert main(["--show-config"], env=env, error_output=error) == 2
    assert "do-not-display" not in error.getvalue()


@pytest.mark.parametrize("reject", [True, False])
def test_main_holds_operation_lock_through_server_lifetime(monkeypatch: pytest.MonkeyPatch, reject: bool) -> None:
    """从正式入口到服务退出均须持有同一运行锁，申请失败不启动监听。"""
    from lyraflock_server.oci import web
    events: list[str] = []

    @contextmanager
    def lock(path: Path, *, mode: OperationLockMode) -> Iterator[None]:
        assert path.as_posix() == OPERATION_LOCK_RUNTIME_TARGET.as_posix()
        assert mode is OperationLockMode.SHARED_RUNTIME
        events.append("lock")
        if reject:
            raise OSError("unavailable")
        try:
            yield
        finally:
            events.append("release")

    def serve(*args: object, **kwargs: object) -> None:
        assert kwargs["host"] == "0.0.0.0" and kwargs["port"] == 8000
        events.append("serve")

    monkeypatch.setattr(web, "hold_bound_operation_lock", lock)
    monkeypatch.setattr(web, "serve_application", serve)
    def ports(*, knowledge: bool) -> object:
        assert not knowledge
        return object()

    monkeypatch.setattr(web, "oci_workbench_ports", ports)
    from types import SimpleNamespace

    from app.composition.workbench.oci_configuration import OciWorkbenchConfiguration

    monkeypatch.setattr(OciWorkbenchConfiguration, "load", lambda: SimpleNamespace(knowledge_network=None))
    assert main([]) == int(reject)
    assert events == (["lock"] if reject else ["lock", "serve", "release"])
