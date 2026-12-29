"""正式 Settings 到无认证应用运行计划的等价投影测试。"""

from dataclasses import replace
from pathlib import Path

import pytest

from app.composition.plan import ApplicationRuntimePlan, RuntimeUpstreamSettings
from app.composition.settings_plan import project_application_runtime_plan
from app.settings.config import Settings
from tests.negative_boundary_test_support import construct_untrusted
from tests.settings_test_support import build_test_settings


def test_formal_runtime_plan_projects_business_runtime_without_authentication_fields(tmp_path: Path) -> None:
    """运行计划应保留会话和存储选项，排除完整的 Settings 实例。"""

    settings = build_test_settings(
        conversation_postgres_secret_file=str(tmp_path / "state" / "core-profile.json"),
        storage_backup_key_file=str(tmp_path / "backup.key"),
        conversation_list_default_limit=40,
        conversation_list_max_limit=41,
        message_global_concurrency_limit=7,
        message_execution_deadline_seconds=29.0,
    )
    plan = project_application_runtime_plan(settings, runtime_root=tmp_path.resolve())

    assert isinstance(plan, ApplicationRuntimePlan)
    assert plan.storage.conversation_postgres_secret_file == settings.conversation_postgres_secret_file
    assert plan.storage.governance_policy.conversation_max_messages == settings.conversation_max_messages
    assert plan.conversation.limits.conversation_list_max_limit == 41
    assert plan.request_governance.message_global_concurrency_limit == 7
    assert plan.message_execution.deadline_seconds == 29.0
    assert not any(isinstance(value, Settings) for value in _slot_values(plan))


def test_runtime_plan_rejects_invalid_storage_generation_and_tool_snapshot(tmp_path: Path) -> None:
    """中立计划必须在组合边界拒绝非法代次和伪造工具快照。"""

    settings = build_test_settings(
        conversation_postgres_secret_file=str(tmp_path / "state" / "core-profile.json"),
        storage_backup_key_file=str(tmp_path / "backup.key"),
    )
    plan = project_application_runtime_plan(settings, runtime_root=tmp_path.resolve())

    with pytest.raises(ValueError, match="storage_generation"):
        replace(plan.storage, storage_generation="unsafe generation")
    with pytest.raises(TypeError, match="authorization_catalog"):
        construct_untrusted(replace, plan, authorization_catalog=object())


def test_runtime_plan_canonicalizes_paths(tmp_path: Path) -> None:
    """运行计划保存规范绝对路径和网段，避免消费者再次解释同一输入。"""

    settings = build_test_settings(
        conversation_postgres_secret_file=str(tmp_path / "state" / "nested" / ".." / "core-profile.json"),
        storage_backup_key_file=str(tmp_path / "keys" / "nested" / ".." / "backup.key"),
    )
    plan = project_application_runtime_plan(settings, runtime_root=tmp_path / "nested" / "..")
    from app.infrastructure.model_deployment import ModelDeploymentBinding
    upstreams = RuntimeUpstreamSettings(
        models=(
            ModelDeploymentBinding(
                plan.upstreams.models[0].settings, str(tmp_path / "secrets" / "nested" / ".." / "daily.txt")
            ),
        ),
    )

    assert plan.runtime_root == tmp_path
    assert Path(plan.storage.conversation_postgres_secret_file) == tmp_path / "state" / "core-profile.json"
    assert Path(plan.storage.backup_key_file) == tmp_path / "keys" / "backup.key"
    assert Path(upstreams.models[0].credential_file) == tmp_path / "secrets" / "daily.txt"


def _slot_values(value: object) -> tuple[object, ...]:
    """读取 dataclass slots 当前层值，确认运行计划没有藏入 Settings 引用。"""

    slots = getattr(type(value), "__slots__", ())
    return tuple(getattr(value, slot) for slot in slots if isinstance(slot, str))
