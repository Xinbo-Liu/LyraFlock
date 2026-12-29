"""运行配置参考生成器的闭包、格式与漂移语义测试。"""

from __future__ import annotations

import json
from pathlib import Path
from types import MappingProxyType

import pytest
from pydantic_core import PydanticUndefined

from agent_contracts.deployment.configuration import (
    DEPLOYMENT_INPUT_SPECS,
    DEPLOYMENT_SECRET_BINDINGS,
    DEPLOYMENT_TLS_BINDINGS,
    DeploymentInputSpec,
    DeploymentSecretBinding,
)
from app.settings.config import (
    ConfigActivationBinding,
    ConfigInputKind,
    ConfigProjectionBinding,
    ConfigProjectionNamespace,
    ConfigValueSource,
    RuntimeConfigValueDocumentation,
    Settings,
    config_activation_binding,
    config_environment_name,
    config_input_kind,
    config_projection_binding,
    config_value_documentation,
    runtime_config_invariant_specs,
    runtime_config_value_sources,
    runtime_deployment_environment_defaults,
)
from scripts.docs import sync_configuration_reference as generator
from scripts.release import (
    sync_runtime_configuration_deployment as deployment_projection,
)


def test_render_configuration_reference_covers_every_schema_field_and_projection() -> None:
    """公开文档必须完整呈现配置 Schema、激活角色和全部投影命名空间。"""

    rendered = generator.render_configuration_reference()

    assert rendered.startswith(generator._MARKER + "\n")
    for field_name in Settings.model_fields:
        assert config_environment_name(field_name) in rendered
    for namespace in ConfigProjectionNamespace:
        assert f"`{namespace.value}`" in rendered
    for invariant in runtime_config_invariant_specs():
        assert f"`{invariant.invariant_ref}`" in rendered
    assert "字段只承载私密文件路径" in rendered
    assert "| `env.template` + Compose" in rendered
    assert "Compose 受管注入" in rendered
    assert "容器不暴露" in rendered
    assert "见类型与组合规则" not in rendered
    assert "| 单位 " in rendered
    assert "Basic Auth" not in rendered
    assert "固定服务主体" not in rendered
    assert "storage_generation_operations.md" in rendered
    assert rendered.endswith("\n")

    # 来源章节只能汇总 ConfigInputKind，不得复制网关、provider 或备份组件规则。
    source_section = rendered.split("## 来源与优先级", maxsplit=1)[1].split(
        "## Settings 可执行组合不变量",
        maxsplit=1,
    )[0]

    assert "普通值" in source_section
    assert "Secret 值" not in source_section
    assert "私密文件路径" in source_section
    assert "环境 / `_FILE`" not in source_section
    assert "Caddy Basic Auth" not in source_section
    assert "provider/adapter 注册项" not in source_section
    assert "STORAGE_BACKUP_KEY_HOST_FILE" not in source_section


def test_runtime_configuration_deployment_projection_is_settings_derived(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """宿主 JSON 投影必须消费 Settings 暴露闭集且可由合成真源传播。"""

    rendered = json.loads(deployment_projection.render_runtime_configuration_deployment())
    assert rendered["schema"] == (deployment_projection.RUNTIME_CONFIGURATION_DEPLOYMENT_SCHEMA)
    assert rendered["operator_environment_defaults"] == dict(runtime_deployment_environment_defaults())
    assert "LYRAFLOCK_AI_RECOGNITION_LOCAL_AUDIT_ENABLED" not in rendered["operator_environment_defaults"]
    fields = rendered["deployment_export_fields"]
    assert set(fields) == {config_environment_name(name) for name in Settings.model_fields}
    for name in Settings.model_fields:
        if config_input_kind(name) is ConfigInputKind.SECRET_VALUE:
            assert fields[config_environment_name(name)]["value_kind"] == "omitted"
    assert fields[config_environment_name("model_gateway_provider_options")]["value_kind"] == "omitted"
    assert fields[config_environment_name("model_gateway_credential_file")]["value_kind"] == "path_reference"
    assert fields[config_environment_name("port")]["value_kind"] == "integer"
    assert fields[config_environment_name("reload")]["value_kind"] == "boolean"
    assert fields[config_environment_name("model_gateway_temperature")]["value_kind"] == "number"
    assert fields[config_environment_name("log_level")]["allowed_values"] == ["critical", "error", "warning", "info"]

    monkeypatch.setattr(
        deployment_projection,
        "runtime_deployment_environment_defaults",
        lambda: MappingProxyType({"LYRAFLOCK_AI_SYNTHETIC_SETTING": "synthetic-default"}),
    )
    synthetic = json.loads(deployment_projection.render_runtime_configuration_deployment())
    assert synthetic["operator_environment_defaults"] == {"LYRAFLOCK_AI_SYNTHETIC_SETTING": "synthetic-default"}


def test_deployment_profile_and_file_bindings_are_rendered_from_contracts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """部署输入和文件绑定只修改合成真源即可传播到配置参考。"""

    synthetic_input = DeploymentInputSpec(
        name="SYNTHETIC_PROFILE_INPUT",
        exposure="profile",
        required=False,
    )
    synthetic_secret = DeploymentSecretBinding(
        settings_field_name="synthetic_secret_field",
        settings_input_kind="secret_file_reference",
        content_kind="provider_credential",
        host_environment_name="SYNTHETIC_SECRET_HOST_FILE",
        runtime_environment_name="SYNTHETIC_SECRET_FILE",
        compose_source_name="synthetic_secret",
        target_name="synthetic_secret",
        canonical_file_name="synthetic_secret",
        allow_empty=True,
    )
    monkeypatch.setattr(
        generator,
        "DEPLOYMENT_INPUT_SPECS",
        (*DEPLOYMENT_INPUT_SPECS, synthetic_input),
    )
    monkeypatch.setattr(
        generator,
        "DEPLOYMENT_SECRET_BINDINGS",
        (*DEPLOYMENT_SECRET_BINDINGS, synthetic_secret),
    )

    rendered = generator.render_configuration_reference()

    assert "SYNTHETIC_PROFILE_INPUT" in rendered
    assert "SYNTHETIC_SECRET_HOST_FILE" in rendered
    for binding in DEPLOYMENT_TLS_BINDINGS:
        assert binding.host_environment_name in rendered


def test_input_kind_source_rows_require_complete_once_derived_source_mapping() -> None:
    """来源摘要必须消费一次性完整映射，缺少任一字段时失败而不是逐字段重新猜测。"""

    sources = dict(runtime_config_value_sources())
    rows = generator._input_kind_source_rows(MappingProxyType(sources))

    assert len(rows) == len({config_input_kind(field) for field in Settings.model_fields})
    del sources["port"]
    with pytest.raises(RuntimeError, match="来源映射与 Settings 不一致: missing=1, unknown=0"):
        generator._input_kind_source_rows(MappingProxyType(sources))

    sources = dict(runtime_config_value_sources())
    environment_only: tuple[ConfigValueSource, ...] = ("environment",)
    sources["unknown"] = environment_only
    with pytest.raises(RuntimeError, match="来源映射与 Settings 不一致: missing=0, unknown=1"):
        generator._input_kind_source_rows(MappingProxyType(sources))


def test_render_configuration_reference_fails_for_projection_without_activation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """投影字段缺少不可推导的 activation 角色时不得生成看似完整的文档。"""

    original = config_activation_binding

    def activation_binding(field_name: str) -> ConfigActivationBinding | None:
        """只删除一个投影字段的 activation 绑定。"""

        if field_name == "model_gateway_provider_ref":
            return None
        return original(field_name)

    monkeypatch.setitem(vars(generator), "config_activation_binding", activation_binding)

    with pytest.raises(RuntimeError, match="model_gateway_provider_ref"):
        generator.render_configuration_reference()


def test_render_configuration_reference_fails_when_namespace_has_no_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """枚举声明的投影命名空间没有任何字段时必须失败关闭。"""

    original = config_projection_binding

    def projection_binding(field_name: str) -> ConfigProjectionBinding | None:
        """模拟整组日常模型投影元数据被删除。"""

        binding = original(field_name)
        if binding is not None and binding.namespace is ConfigProjectionNamespace.MODEL_DAILY:
            return None
        return binding

    monkeypatch.setitem(vars(generator), "config_projection_binding", projection_binding)

    with pytest.raises(RuntimeError, match="model_daily"):
        generator.render_configuration_reference()


def test_generated_table_formatter_preserves_text_and_escaped_cells() -> None:
    """表格对齐不得拆开转义竖线、吞掉非表格行或改变末尾换行。"""

    source = "说明\n| A | Longer |\n|---|:---:|\n| x\\|y | z |\n| 中文 | e\N{COMBINING ACUTE ACCENT} |\n尾部\n"
    rendered = generator._format_generated_tables(source)

    assert rendered.startswith("说明\n| A    | Longer |\n")
    assert "| x\\|y | z      |" in rendered
    assert "| 中文 | e\N{COMBINING ACUTE ACCENT}      |" in rendered
    assert rendered.endswith("尾部\n")
    assert generator._format_generated_tables("单行") == "单行"
    assert generator._format_generated_tables("| A | B |\n| --- |\n原文") == "| A | B |\n| --- |\n原文"


@pytest.mark.parametrize(
    ("line", "expected"),
    (
        ("| left | right |", ["left", "right"]),
        ("left\\|kept|right", ["left\\|kept", "right"]),
        ("| only |", ["only"]),
    ),
)
def test_split_generated_table_row_handles_supported_syntax(line: str, expected: list[str]) -> None:
    """生成器表格解析只把未转义竖线视为列分隔符。"""

    assert generator._split_generated_table_row(line) == expected


@pytest.mark.parametrize(
    ("cells", "expected"),
    ((["---", ":----:"], True), (["---"], False), (["--", "---"], False), (["text", "---"], False)),
)
def test_generated_separator_requires_multiple_valid_columns(cells: list[str], expected: bool) -> None:
    """分隔行必须至少两列且每列满足 Markdown 连字号语法。"""

    assert generator._is_generated_separator(cells) is expected


def test_generated_value_formatters_cover_safe_display_variants() -> None:
    """默认值、类型、约束和 Markdown 转义必须保持脱敏且稳定。"""

    assert generator._format_annotation(str) == "str"
    assert generator._format_default("must-not-render", input_kind=ConfigInputKind.SECRET_VALUE) == "必填 Secret"
    assert generator._format_default(PydanticUndefined, input_kind=ConfigInputKind.VALUE) == "必填"
    assert generator._format_default((), input_kind=ConfigInputKind.VALUE) == "`空集合`"
    assert generator._format_default(("a", "b"), input_kind=ConfigInputKind.VALUE) == "`a, b`"
    assert generator._format_default("", input_kind=ConfigInputKind.VALUE) == "`空`"
    assert generator._format_default("value", input_kind=ConfigInputKind.VALUE) == "`value`"
    assert generator._format_default(3, input_kind=ConfigInputKind.VALUE) == "`3`"
    assert (
        generator._input_source_label(ConfigInputKind.SECRET_VALUE, ("environment", "secret_file"))
        == "Secret（环境 / `_FILE`，冲突失败）"
    )
    assert (
        generator._input_source_label(ConfigInputKind.SECRET_FILE_REFERENCE, ("environment", "default"))
        == "私密文件路径（环境 / 默认）"
    )
    assert generator._format_constraints("port", Settings.model_fields["port"]) == "≥ 1；≤ 65535"
    assert generator._format_constraints("reload", Settings.model_fields["reload"]).startswith("布尔输入：")
    assert generator._format_unit("port", Settings.model_fields["port"]) == "TCP 端口号"
    assert generator._escape_cell("a|b\nc") == "a\\|b c"


def test_configuration_reference_fails_closed_for_missing_value_contract_or_unit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """自定义格式和数值单位缺失时必须失败，禁止退回泛化占位说明。"""

    original = config_value_documentation

    def missing_value_contract(field_name: str) -> RuntimeConfigValueDocumentation:
        """仅删除 Bearer 字段无法从类型自动推导的合法值合同。"""

        documentation = original(field_name)
        if field_name == "bind_host":
            return RuntimeConfigValueDocumentation(value_contract="", value_unit=documentation.value_unit)
        return documentation

    monkeypatch.setitem(vars(generator), "config_value_documentation", missing_value_contract)
    with pytest.raises(RuntimeError, match="bind_host"):
        generator.render_configuration_reference()

    def missing_numeric_unit(field_name: str) -> RuntimeConfigValueDocumentation:
        """仅删除端口字段的计量单位。"""

        documentation = original(field_name)
        if field_name == "port":
            return RuntimeConfigValueDocumentation(value_contract=documentation.value_contract, value_unit="")
        return documentation

    monkeypatch.setitem(vars(generator), "config_value_documentation", missing_numeric_unit)
    with pytest.raises(RuntimeError, match="port"):
        generator.render_configuration_reference()


def test_configuration_reference_main_write_and_check_modes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """写入、缺失、漂移和一致四种 CLI 终态必须使用稳定返回码。"""

    target = tmp_path / "configuration_reference.md"
    monkeypatch.setattr(generator, "_ROOT", tmp_path)
    monkeypatch.setattr(generator, "_TARGET", target)
    expected = """# 合成配置参考

此文本用于核对 CLI 的写入、读取和漂移。
"""
    monkeypatch.setattr(generator, "render_configuration_reference", lambda: expected)

    assert generator.main(("--check",)) == 1
    assert generator.main(("--write",)) == 0
    assert target.read_text(encoding="utf-8") == expected
    assert generator.main(("--check",)) == 0
    target.write_text("drift\n", encoding="utf-8")
    assert generator.main(("--check",)) == 1


def test_configuration_reference_main_rejects_target_outside_root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """注入目标逃逸仓库根时读写模式都必须失败且不得创建文件。"""

    repository_root = tmp_path / "repository"
    repository_root.mkdir()
    outside_target = tmp_path / "outside.md"
    monkeypatch.setattr(generator, "_ROOT", repository_root)
    monkeypatch.setattr(generator, "_TARGET", outside_target)

    assert generator.main(("--check",)) == 1
    assert generator.main(("--write",)) == 1
    assert not outside_target.exists()


def test_configuration_reference_main_requires_exactly_one_mode() -> None:
    """CLI 未选择模式或同时选择两个模式时必须由 argparse 拒绝。"""

    with pytest.raises(SystemExit):
        generator.main(())
    with pytest.raises(SystemExit):
        generator.main(("--write", "--check"))
