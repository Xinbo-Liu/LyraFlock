"""运行配置唯一入口的高风险失败关闭分支测试。"""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from app.settings.config import RuntimeConfigurationError, Settings, load_runtime_settings
from tests.settings_test_support import (
    build_test_runtime_environment,
    build_test_settings,
    build_test_settings_payload,
)

ROOT = Path(__file__).resolve().parents[3]


@pytest.mark.parametrize(
    ("field_name", "value"),
    (
        ("bind_host", ""),
        ("bind_host", "local host"),
        ("bind_host", "http://127.0.0.1"),
        ("bind_host", "127.0.0.1:8080"),
        ("bind_host", "[::1]"),
        ("bind_host", "999.0.0.1"),
        ("deploy_platform", "bad label"),
        ("service_code", "s" * 81),
        ("service_code", "backend.local"),
        ("service_code", "127.0.0.1"),
        ("build_commit", "bad commit"),
        ("build_commit", "backend.local"),
        ("build_commit", "127.0.0.1"),
        ("build_time", "build/path"),
        ("build_time", "t" * 81),
        ("conversation_postgres_secret_file", ""),
        ("conversation_postgres_secret_file", "file://state.json"),
        ("storage_generation", ".hidden-generation"),
        ("storage_generation", "存储代次"),
        ("storage_backup_key_file", "secret://key"),
        ("model_gateway_credential_file", "unsupported://credential-reference"),
        ("plugin_configuration_file", "configuration\npath"),
    ),
)
def test_settings_reject_ambiguous_runtime_labels_and_paths(field_name: str, value: object) -> None:
    """主机、标签、身份和本地路径不得接受歧义或越界文本。"""

    with pytest.raises(ValidationError):
        Settings.model_validate(build_test_settings_payload(**{field_name: value}))


def test_settings_normalizes_valid_hosts_labels_and_local_paths() -> None:
    """合法 IPv4、IPv6、主机名、标签和路径应保留明确的规范结果。"""

    assert build_test_settings(bind_host="::1").bind_host == "::1"
    assert build_test_settings(bind_host="LOCALHOST").bind_host == "localhost"
    assert build_test_settings(bind_host="127.0.0.1").bind_host == "127.0.0.1"
    settings = build_test_settings(
        build_commit="commit_123",
        build_time="2026-07-10T00:00:00Z",
        conversation_postgres_secret_file=" state.json ",
        storage_backup_key_file=" secrets/key ",
        model_gateway_credential_file=" secrets/model-credential ",
        plugin_configuration_file=" config/plugins.json ",
    )
    assert settings.conversation_postgres_secret_file == "state.json"
    assert settings.model_gateway_credential_file == "secrets/model-credential"
    assert settings.plugin_configuration_file == "config/plugins.json"


@pytest.mark.parametrize(
    ("field_name", "value"),
    (
        ("storage_warning_ratio", float("nan")),
        ("storage_block_ratio", float("inf")),
        ("model_gateway_timeout_seconds", float("nan")),
    ),
)
def test_settings_reject_non_finite_numbers(field_name: str, value: float) -> None:
    """容量比例与上游超时不得通过 NaN 或无穷绕过范围比较。"""

    with pytest.raises(ValidationError):
        Settings.model_validate(build_test_settings_payload(**{field_name: value}))


@pytest.mark.parametrize(
    "overrides",
    (
        {"conversation_list_default_limit": 101, "conversation_list_max_limit": 100},
        {"conversation_detail_default_message_limit": 101, "conversation_detail_max_message_limit": 100},
        {"message_account_rate_limit_per_minute": 10, "message_conversation_rate_limit_per_minute": 20},
        {"message_conversation_concurrency_limit": 2},
        {"message_lease_heartbeat_seconds": 60, "message_concurrency_lease_seconds": 120},
        {"message_idempotency_in_progress_ttl_seconds": 120, "message_concurrency_lease_seconds": 120},
        {"message_execution_deadline_seconds": 120, "message_concurrency_lease_seconds": 120},
        {"message_idempotency_retention_seconds": 604_799},
        {"message_idempotency_retention_seconds": 604_801},
        {"conversation_deleted_retention_seconds": 604_799},
        {"conversation_deleted_retention_seconds": 604_801},
        {"storage_disk_warning_free_bytes": 1, "storage_disk_block_free_bytes": 1},
        {"storage_disk_warning_free_ratio": 0.05, "storage_disk_block_free_ratio": 0.05},
    ),
)
def test_runtime_limit_cross_field_invariants_fail_closed(overrides: dict[str, object]) -> None:
    """分页、消息、认证、磁盘、审计与真实识别组合冲突必须在启动前拒绝。"""

    with pytest.raises(ValidationError):
        Settings.model_validate(build_test_settings_payload(**overrides))


@pytest.mark.parametrize(
    ("field_name", "wire_maximum"),
    (
        ("conversation_list_max_limit", 100),
        ("conversation_detail_max_message_limit", 200),
    ),
)
def test_settings_cannot_raise_conversation_windows_above_wire_contract(
    field_name: str,
    wire_maximum: int,
) -> None:
    """会话窗口配置可取公开边界值，但不得把运行时上限抬过冻结 wire 合同。"""

    assert getattr(build_test_settings(**{field_name: wire_maximum}), field_name) == wire_maximum
    with pytest.raises(ValidationError):
        Settings.model_validate(build_test_settings_payload(**{field_name: wire_maximum + 1}))


@pytest.mark.parametrize("window_seconds", (59, 61))
def test_settings_keeps_per_minute_message_quota_on_sixty_second_window(window_seconds: int) -> None:
    """每分钟消息配额只接受 60 秒窗口，避免名称、实际速率与 Retry-After 合同分裂。"""

    assert build_test_settings(message_rate_window_seconds=60).message_rate_window_seconds == 60
    with pytest.raises(ValidationError):
        Settings.model_validate(build_test_settings_payload(message_rate_window_seconds=window_seconds))


def test_settings_rejects_undeclared_runtime_field() -> None:
    """Settings 必须拒绝 Schema 未声明字段，不能把未知输入静默留在运行快照。"""

    with pytest.raises(ValidationError, match="unexpected_runtime_field"):
        Settings.model_validate(build_test_settings_payload(unexpected_runtime_field=True))


def test_independent_settings_only_reference_separate_database_files() -> None:
    """加载默认配置不要求用户录入秘密值。"""
    settings = load_runtime_settings({}, application_root=ROOT)
    assert len({settings.conversation_postgres_secret_file, settings.wb_identity_postgres_secret_file,
                settings.wb_upload_postgres_secret_file, settings.wb_ocr_postgres_secret_file}) == 4


def test_unique_loader_wraps_validation_without_echoing_secret() -> None:
    """字段错误应转换为脱敏 RuntimeConfigurationError 且不回显 token。"""

    redacted_candidate = "boundary-secret-token-should-never-be-echoed"
    with pytest.raises(RuntimeConfigurationError) as captured:
        load_runtime_settings(
            build_test_runtime_environment(
                LYRAFLOCK_AI_MODEL_GATEWAY_CREDENTIAL_FILE=redacted_candidate,
                LYRAFLOCK_AI_PORT="not-a-number",
            ),
            application_root=ROOT,
        )
    assert redacted_candidate not in str(captured.value)


def test_settings_load_never_opens_the_provider_credential(tmp_path: Path) -> None:
    """普通配置解析只冻结路径，在授权的运行装配阶段读取凭证。"""
    source = tmp_path / "model-key"
    settings = load_runtime_settings({"LYRAFLOCK_AI_MODEL_GATEWAY_CREDENTIAL_FILE": str(source)}, application_root=ROOT)
    assert settings.model_gateway_credential_file == str(source)
    assert not source.exists()
