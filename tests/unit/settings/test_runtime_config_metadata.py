"""运行配置职责、输入语义与本地路径真源测试。"""

from __future__ import annotations

import pytest

from app.settings.config import (
    ConfigInputKind,
    RuntimeConfigGroup,
    Settings,
    config_field,
    config_group,
    config_input_kind,
    config_is_local_path,
    runtime_config_group_specs,
    runtime_config_input_kinds,
    runtime_config_local_paths,
)


def test_runtime_config_groups_cover_each_field_exactly_once() -> None:
    """职责分组从字段元数据派生并精确覆盖 Settings。"""

    specs = runtime_config_group_specs()
    grouped = tuple(field.field_name for spec in specs for field in spec.fields)

    assert tuple(spec.group_name for spec in specs) == tuple(group.value for group in RuntimeConfigGroup)
    assert set(grouped) == set(Settings.model_fields)
    assert len(grouped) == len(set(grouped))
    assert all(config_group(field_name) in RuntimeConfigGroup for field_name in grouped)


def test_runtime_config_local_paths_are_discovered_from_semantic_metadata() -> None:
    """路径覆盖 PostgreSQL 秘密文件及公开本地路径。"""

    local_paths = runtime_config_local_paths()
    file_references = tuple(
        field_name
        for field_name in local_paths
        if config_input_kind(field_name) is ConfigInputKind.SECRET_FILE_REFERENCE
    )

    assert set(local_paths) == {
        *file_references,
        "model_resource_lock_directory",
        "plugin_configuration_file",
    }
    assert config_input_kind("model_resource_lock_directory") is ConfigInputKind.VALUE
    assert all(config_is_local_path(field_name) for field_name in local_paths)
    assert config_is_local_path("plugin_configuration_file") is True


def test_no_raw_secret_value_in_runtime_settings() -> None:
    """外部输入仅绑定凭证文件，禁止直接接收敏感值。"""
    input_kinds = runtime_config_input_kinds()
    secret_fields = {
        field_name for field_name, input_kind in input_kinds.items() if input_kind is ConfigInputKind.SECRET_VALUE
    }

    assert not secret_fields
    file_reference_fields = {
        field_name
        for field_name, input_kind in input_kinds.items()
        if input_kind is ConfigInputKind.SECRET_FILE_REFERENCE
    }
    assert file_reference_fields == {
        field_name for field_name in runtime_config_local_paths()
        if field_name not in {"model_resource_lock_directory", "plugin_configuration_file"}
    }


def test_config_field_rejects_invalid_group_and_local_path_flag() -> None:
    """字段 helper 拒绝伪分组和非布尔路径标记。"""

    with pytest.raises(ValueError, match="RuntimeConfigGroup"):
        # 负向类型测试：绕过分组枚举静态约束，确认运行时拒绝字符串伪分组。
        config_field("Server")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="local_path"):
        # 负向类型测试：绕过 bool 静态约束，确认运行时拒绝整数路径标记。
        config_field(RuntimeConfigGroup.SERVER, local_path=1)  # type: ignore[arg-type]


def test_config_metadata_accessors_reject_unknown_fields() -> None:
    """派生入口遇到未知字段时失败关闭。"""

    with pytest.raises(RuntimeError, match="未知字段"):
        config_group("unknown_runtime_field")
    with pytest.raises(RuntimeError, match="未知字段"):
        config_input_kind("unknown_runtime_field")
    with pytest.raises(RuntimeError, match="未知字段"):
        config_is_local_path("unknown_runtime_field")
