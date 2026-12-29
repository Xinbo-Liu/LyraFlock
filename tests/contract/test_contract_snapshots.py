"""公开 OpenAPI/JSON Schema、工具快照和外部 wire 引用的生成闭包与漂移测试。"""

import json
import os
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

import scripts.common.repository_outputs as repository_outputs
from app.schemas.tasks import ToolResultPage, ToolResultRead
from scripts.common.file_identity import is_filesystem_link_or_reparse_point
from scripts.common.repository_layout import required_gitignore_directory_entries
from scripts.contracts import export_contracts
from scripts.contracts.export_contracts import (
    PUBLIC_SCHEMA_GROUPS,
    ROOT,
    build_contracts,
    validate_public_schema_groups,
)
from tests.json_test_support import json_object


@pytest.fixture(scope="module")
def generated_contracts() -> dict[Path, str]:
    """缓存当前模块内反复使用的契约生成结果。

    返回:
        dict[Path, str]: 以仓库相对路径为键、文件内容为值的契约快照集合。
    """

    return build_contracts()


@pytest.fixture(scope="module")
def openapi_document() -> dict[str, Any]:
    """使用随工作台发布的同源 API 快照。"""
    path = ROOT / "src" / "business_workbench" / "openapi.json"
    return json_object(json.loads(path.read_text(encoding="utf-8")), path.name)


@pytest.mark.parametrize("value", (float("nan"), float("inf"), float("-inf")))
def test_stable_json_rejects_non_finite_numbers(value: float) -> None:
    """派生契约不得输出 JSON 标准之外的 NaN 或 Infinity。"""

    with pytest.raises(ValueError, match="compliant"):
        export_contracts.stable_json({"value": value})


def test_application_schema_directory_excludes_tool_specific_snapshots(
    generated_contracts: dict[Path, str],
) -> None:
    """公共 Schema 按应用模型归属登记，不能混入工具域快照或误拒通用结果读取合同。

    参数:
        generated_contracts（dict[Path, str]）表示当前代码生成的契约快照集合。
    """

    public_root = Path("contracts/schemas")
    tool_root = Path("contracts/tools")
    public_models = {
        group.directory / filename: model for group in PUBLIC_SCHEMA_GROUPS for filename, model in group.schemas.items()
    }
    tool_filenames = {
        path.name for path in generated_contracts
        if path.is_relative_to(tool_root) and path.name.endswith(".schema.json")
    }
    assert tool_filenames
    assert all(model.__module__.startswith("app.") for model in public_models.values())
    for model in (ToolResultRead, ToolResultPage):
        path = public_root / "tasks" / export_contracts.public_schema_filename(model)
        assert public_models[path] is model
        assert path in generated_contracts

    generated_paths = {path for path in generated_contracts if path.is_relative_to(public_root)}
    existing_paths = {path.relative_to(ROOT) for path in (ROOT / public_root).rglob("*.schema.json")}
    misplaced = sorted(
        path.as_posix() for path in generated_paths | existing_paths
        if path.name in tool_filenames
        or (path.name.startswith(("tool_", "recognition_")) and path not in public_models)
    )

    assert misplaced == []


def test_public_schema_group_validator_rejects_invalid_bindings() -> None:
    """公共 Schema 分组校验必须拒绝重复目录、重复模型、空组和非法目录名。"""

    first_group = PUBLIC_SCHEMA_GROUPS[0]
    second_group = PUBLIC_SCHEMA_GROUPS[1]
    duplicate_group = replace(second_group, group_key=first_group.group_key)
    duplicate_model = replace(second_group, models=(first_group.models[0],))
    empty_group = replace(first_group, models=())
    nested_group = replace(first_group, group_key="nested/bad")

    with pytest.raises(ValueError, match="分组目录重复"):
        validate_public_schema_groups((first_group, duplicate_group))
    with pytest.raises(ValueError, match="同时归属"):
        validate_public_schema_groups((first_group, duplicate_model))
    with pytest.raises(ValueError, match="不得为空"):
        validate_public_schema_groups((empty_group,))
    with pytest.raises(ValueError, match="目录名非法"):
        validate_public_schema_groups((nested_group,))


def test_public_schema_snapshots_separate_domain_directories(generated_contracts: dict[Path, str]) -> None:
    """每个应用模型均有自己的领域目录。"""
    generated_paths = {path.as_posix() for path in generated_contracts}
    schema_paths = sorted(path for path in generated_paths if path.startswith("contracts/schemas/"))
    domain_schema_paths = sorted(path for path in schema_paths if len(Path(path).parts) == 4)
    wire_schema_paths = sorted(path for path in schema_paths if len(Path(path).parts) == 3)
    registered_schema_paths = {
        (group.directory / filename).as_posix() for group in PUBLIC_SCHEMA_GROUPS for filename in group.schemas
    }
    expected_schema_paths = sorted(registered_schema_paths)
    expected_group_dirs = {group.directory.as_posix() for group in PUBLIC_SCHEMA_GROUPS}
    assert domain_schema_paths == expected_schema_paths
    assert not wire_schema_paths
    assert {str(Path(path).parent.as_posix()) for path in domain_schema_paths} == expected_group_dirs
    assert "contracts/schemas/tasks/task_answer_stream_event.schema.json" in generated_paths
    assert "contracts/schemas/tasks/task_answer_stream_error.schema.json" in generated_paths


def test_all_workbench_openapi_references_are_local_and_resolve(openapi_document: dict[str, Any]) -> None:
    """所有引用在同一份文档中解析，不允许外部远程引用。"""
    stack: list[Any] = [openapi_document]
    count = 0
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            if "$ref" in node:
                ref = node["$ref"]
                assert ref.startswith("#/components/schemas/")
                assert ref.removeprefix("#/components/schemas/") in openapi_document["components"]["schemas"]
                count += 1
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)
    assert count > 0


def test_generated_contract_directory_is_an_exact_all_file_closed_set(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """契约根除唯一手写 README 外，任意层级和格式都必须属于生成集合。

    参数:
        tmp_path（Path）表示 pytest 提供的临时仓库根目录，用于构造隔离的契约快照文件。
        monkeypatch（pytest.MonkeyPatch）表示 pytest 提供的运行时替换工具，用于把导出脚本根目录指向临时目录。
    """

    schemas_root = tmp_path / "contracts" / "schemas"
    runtime_dir = schemas_root / "runtime"
    runtime_dir.mkdir(parents=True)
    root_extra = schemas_root / "unexpected_root.schema.json"
    nested_extra = runtime_dir / "unexpected_nested.schema.json"
    current = runtime_dir / "sse_event_envelope.schema.json"
    for path in (root_extra, nested_extra, current):
        path.write_text("{}", encoding="utf-8")
    rogue_yaml = tmp_path / "contracts" / "openapi" / "rogue.yaml"
    rogue_yaml.parent.mkdir(parents=True)
    rogue_yaml.write_text("openapi: broken\n", encoding="utf-8")
    readme = tmp_path / "contracts" / "README.md"
    readme.write_text("# 契约\n", encoding="utf-8")
    monkeypatch.setattr(export_contracts, "ROOT", tmp_path)
    root_extra_ref = Path("contracts") / "schemas" / "unexpected_root.schema.json"
    nested_extra_ref = Path("contracts") / "schemas" / "runtime" / "unexpected_nested.schema.json"
    rogue_yaml_ref = Path("contracts/openapi/rogue.yaml")
    current_ref = Path("contracts") / "schemas" / "runtime" / "sse_event_envelope.schema.json"

    failures = export_contracts.find_unexpected_generated_files({current_ref})
    normalized_failures = [failure.replace("\\", "/") for failure in failures]

    assert f"{root_extra_ref.as_posix()} 不属于当前生成契约集合" in normalized_failures
    assert f"{nested_extra_ref.as_posix()} 不属于当前生成契约集合" in normalized_failures
    assert f"{rogue_yaml_ref.as_posix()} 不属于当前生成契约集合" in normalized_failures
    assert f"{current_ref.as_posix()} 不属于当前生成契约集合" not in normalized_failures
    expected_current = '{"current":true}\n'
    export_contracts.write_contracts({current_ref: expected_current})
    assert not root_extra.exists()
    assert not nested_extra.exists()
    assert not rogue_yaml.exists()
    assert current.read_text(encoding="utf-8") == expected_current
    assert readme.exists()


def test_contract_closed_set_publish_restores_whole_tree_when_stale_removal_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """后续 stale 删除失败时，exporter 必须恢复全部新旧契约和先前删除项。"""

    contract_root = tmp_path / "contracts"
    runtime_dir = contract_root / "schemas" / "runtime"
    openapi_dir = contract_root / "openapi"
    runtime_dir.mkdir(parents=True)
    openapi_dir.mkdir()
    readme = contract_root / "README.md"
    runtime = runtime_dir / "runtime.schema.json"
    openapi = openapi_dir / "openapi.json"
    first_stale = contract_root / "stale-a.json"
    second_stale = contract_root / "stale-b.json"
    readme.write_text("# 契约\n", encoding="utf-8")
    runtime.write_text("runtime-old\n", encoding="utf-8")
    openapi.write_text("openapi-old\n", encoding="utf-8")
    first_stale.write_text("stale-a-old\n", encoding="utf-8")
    second_stale.write_text("stale-b-old\n", encoding="utf-8")
    before = {
        path.relative_to(tmp_path): path.read_bytes()
        for path in tmp_path.rglob("*")
        if path.is_file()
    }
    original_unlink = repository_outputs._RepositoryMutationParent.unlink_entry
    removal_attempts: list[Path] = []

    def fail_second_stale_removal(
        mutation_parent: repository_outputs._RepositoryMutationParent,
        name: str,
    ) -> None:
        """允许首个 stale 删除提交，并阻断第二个删除以驱动整树回滚。"""

        path = mutation_parent.parent_path / name
        if path in {first_stale, second_stale}:
            removal_attempts.append(path)
        if path == second_stale:
            raise OSError("synthetic contract stale removal failure")
        original_unlink(mutation_parent, name)

    monkeypatch.setattr(export_contracts, "ROOT", tmp_path)
    monkeypatch.setattr(
        repository_outputs._RepositoryMutationParent,
        "unlink_entry",
        fail_second_stale_removal,
    )

    with pytest.raises(OSError, match="contract stale removal"):
        export_contracts.write_contracts(
            {
                Path("contracts/openapi/openapi.json"): "openapi-new\n",
                Path("contracts/schemas/runtime/runtime.schema.json"): "runtime-new\n",
            }
        )

    after = {
        path.relative_to(tmp_path): path.read_bytes()
        for path in tmp_path.rglob("*")
        if path.is_file()
    }
    assert removal_attempts == [first_stale, second_stale]
    assert after == before
    assert list(contract_root.rglob("*.generated-*.tmp")) == []
    assert list(contract_root.rglob("*.generated-*.rollback")) == []


def test_contract_cleanup_rejects_linklike_directory_before_recursion_or_delete(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """契约目录出现 junction/reparse 候选时不得进入其子树或先删其他文件。"""

    contract_root = tmp_path / "contracts"
    linklike_directory = contract_root / "redirected"
    linklike_directory.mkdir(parents=True)
    nested_file = linklike_directory / "outside-owned.json"
    nested_file.write_text("{}", encoding="utf-8")
    unexpected_file = contract_root / "unexpected.json"
    unexpected_file.write_text("{}", encoding="utf-8")
    (contract_root / "README.md").write_text("# 契约\n", encoding="utf-8")
    monkeypatch.setattr(export_contracts, "ROOT", tmp_path)
    original_detector = is_filesystem_link_or_reparse_point
    original_scandir = os.scandir
    scanned_directories: list[Path] = []

    def detect_linklike_directory(path: Path) -> bool:
        """只把指定子目录模拟为 junction/reparse point。"""

        return path == linklike_directory or original_detector(path)

    def record_scandir(path: Path) -> Any:
        """记录契约扫描实际进入的目录。"""

        scanned_directories.append(Path(path))
        return original_scandir(path)

    monkeypatch.setattr(
        export_contracts,
        "is_filesystem_link_or_reparse_point",
        detect_linklike_directory,
    )
    monkeypatch.setattr(os, "scandir", record_scandir)

    failures = export_contracts.find_unexpected_generated_files(set())

    assert any("契约根不得包含链接" in failure for failure in failures)
    assert linklike_directory not in scanned_directories
    with pytest.raises(ValueError, match="契约根不得包含链接"):
        export_contracts.remove_unexpected_generated_files(set())
    assert unexpected_file.exists()
    assert nested_file.exists()


def test_tool_catalog_only_exports_general_tools(
    generated_contracts: dict[Path, str],
) -> None:
    """自然日期只接收时区与动作，启动工具目录不携带行业操作。"""
    catalog_path = Path("contracts/tools/model_catalog.json")
    catalog = json_object(json.loads(generated_contracts[catalog_path]), catalog_path.as_posix())
    tools = {item["tool_ref"]: item for item in catalog["tools"]}
    assert set(tools) == {
        "agent.delegate", "agent.read", "agent.read_context", "agent.wait", "attachment.read",
        "calculator.compute", "calendar.query", "knowledge.catalog", "knowledge.read", "knowledge.search",
        "task.ask_user", "task.list_tools", "task.observe", "task.prepare_answer", "task.prepare_document",
    }
    parameters = tools["calendar.query"]["parameters"]
    assert set(parameters["properties"]) == {"action", "timezone"}
    assert parameters["properties"]["action"]["enum"] == ["today"]


def test_conversation_message_public_schema_uses_display_model_and_finish_reason_only() -> None:
    """消息响应公共 Schema 只暴露回答、公开结束原因和前端展示模型。"""

    schema = json.loads(
        (ROOT / "contracts" / "schemas" / "conversation" / "conversation_message_data.schema.json").read_text(
            encoding="utf-8"
        )
    )
    properties = set(schema["properties"])
    forbidden_fields = {
        "tool_results",
        "tool_calls",
        "task_refs",
        "model_invocation_refs",
        "audit_ref",
    }

    assert properties == {"conversation_id", "message_id", "answer", "finish_reason", "display"}
    assert set(schema["required"]) == {"conversation_id", "message_id", "finish_reason"}
    assert schema["properties"]["answer"]["anyOf"][0]["maxLength"] == 64000
    assert "length_limit" in schema["$defs"]["MessageFinishReason"]["enum"]
    assert forbidden_fields.isdisjoint(properties)
    assert "ConversationMessageDisplay" in schema["$defs"]
    assert "ToolResult" not in schema["$defs"]


def test_openapi_message_response_excludes_backend_tool_fields(openapi_document: dict[str, Any]) -> None:
    """OpenAPI 消息响应不得暴露后端工具治理字段。

    参数:
        openapi_document（dict[str, Any]）表示当前代码生成的 OpenAPI 文档。
    """

    message_schema = json.dumps(
        openapi_document["components"]["schemas"]["ConversationMessageData"],
        ensure_ascii=False,
        sort_keys=True,
    )
    for forbidden in (
        '"tool_results"',
        '"tool_calls"',
        '"task_refs"',
        '"model_invocation_refs"',
        '"audit_ref"',
    ):
        assert forbidden not in message_schema


def test_conversation_delete_schema_requires_deleted_at() -> None:
    """会话删除契约必须把服务端删除时间声明为必填字段。"""

    schema = json.loads(
        (ROOT / "contracts" / "schemas" / "conversation" / "conversation_delete_data.schema.json").read_text(
            encoding="utf-8"
        )
    )

    assert set(schema["required"]) == {"conversation_id", "deleted", "deleted_at"}


def test_conversation_summary_preview_contract_requires_readable_summary(
    openapi_document: dict[str, Any],
) -> None:
    """会话历史摘要契约必须声明可读摘要语义。

    参数:
        openapi_document（dict[str, Any]）表示当前代码生成的 OpenAPI 文档。
    """

    summary_schema = json.loads(
        (ROOT / "contracts" / "schemas" / "conversation" / "conversation_summary_data.schema.json").read_text(
            encoding="utf-8"
        )
    )
    list_schema = json.loads(
        (ROOT / "contracts" / "schemas" / "conversation" / "conversation_list_data.schema.json").read_text(
            encoding="utf-8"
        )
    )
    assert summary_schema["properties"]["last_message_preview"]["maxLength"] == 80
    assert list_schema["$defs"]["ConversationSummaryData"]["properties"]["last_message_preview"]["maxLength"] == 80
    assert (
        openapi_document["components"]["schemas"]["ConversationSummaryData"]["properties"]["last_message_preview"][
            "maxLength"
        ]
        == 80
    )


def test_root_artifact_directories_share_one_anchored_gitignore_contract() -> None:
    """根运行与构建产物必须使用同一组仓库根锚定 Git ignore 规则。"""

    gitignore_lines = {
        line.strip()
        for line in (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    }

    required_entries = set(required_gitignore_directory_entries())
    assert required_entries.issubset(gitignore_lines)
    assert all(entry.startswith("/") and entry.endswith("/") for entry in required_entries)
    unanchored_entries = {entry.removeprefix("/") for entry in required_entries}
    assert unanchored_entries.isdisjoint(gitignore_lines)
