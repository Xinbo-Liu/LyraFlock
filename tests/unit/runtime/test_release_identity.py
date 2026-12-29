"""发布身份解析、派生同步与运行合同一致性测试。"""

from __future__ import annotations

import hashlib
import json
import shutil
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

import agent_contracts.release_identity as release_identity_module
import scripts.common.repository_outputs as repository_outputs_module
import scripts.release.sync_identity as sync_identity_module
from agent_contracts.deployment.python_runtime import RELEASE_IDENTITY_SCHEMA
from agent_contracts.deployment.storage.schema import (
    STORAGE_DATABASE_SPECS,
    storage_database_specs_by_role,
)
from agent_contracts.release_identity import (
    APPLICATION_RELEASE_IDENTITY_DIGEST,
    APPLICATION_RELEASE_IDENTITY_REF,
    APPLICATION_VERSION,
    CONVERSATION_SCHEMA_VERSION,
    IDENTITY_SCHEMA_VERSION,
    KNOWLEDGE_BASE_CONTRACT_VERSION,
    TOOL_CATALOG_VERSION,
)
from app.infrastructure.app_schema import POSTGRES_SCHEMA_VERSION
from scripts.common.file_identity import is_filesystem_link_or_reparse_point
from scripts.common.generated_documents import RELEASE_MANIFEST_PATH
from scripts.common.release_identity import (
    ModuleVersions,
    ReleaseIdentity,
    ToolchainVersions,
    load_release_identity,
    parse_release_identity_payload,
    require_document_contract_version,
    snapshot_release_identity,
)
from scripts.common.repository_files import snapshot_repository_inputs
from scripts.common.repository_layout import REPOSITORY_ROOT
from scripts.release.toolchain_identity import (
    render_project_metadata,
)

_SYNTHETIC_CURRENT_VERSION = "1.2.3"
_SYNTHETIC_PREVIOUS_VERSION = "1.2.2"
_SYNTHETIC_KNOWLEDGE_BASE_VERSION = "v0.0.2"
_SYNTHETIC_IDENTITY_SCHEMA_VERSION = IDENTITY_SCHEMA_VERSION + 1
_SYNTHETIC_CONVERSATION_SCHEMA_VERSION = CONVERSATION_SCHEMA_VERSION + 1


def _identity(version: str = _SYNTHETIC_CURRENT_VERSION) -> ReleaseIdentity:
    """构造包含全部独立模块与工具链版本的测试发布身份。

    参数:
        version（str）表示合成发布身份及其清单采用的版本号。

    返回:
        ReleaseIdentity: 构造包含全部独立模块与工具链版本的测试发布身份。
    """

    return ReleaseIdentity(
        release_version=version,
        module_versions=ModuleVersions(
            identity_schema=_SYNTHETIC_IDENTITY_SCHEMA_VERSION,
            upload_schema=1,
            ocr_schema=2,
            conversation_schema=_SYNTHETIC_CONVERSATION_SCHEMA_VERSION,
            knowledge_base_contract=_SYNTHETIC_KNOWLEDGE_BASE_VERSION,
            tool_catalog="toolcat_test_v2",
        ),
        toolchain_versions=ToolchainVersions(
            python="3.13.4",
            go="1.24.3",
            node="26.1.2",
            npm="12.3.4",
            uv="1.2.3",
            compose="6.7.8",
        ),
    )


def _manifest(version: str = _SYNTHETIC_CURRENT_VERSION) -> dict[str, object]:
    """构造与当前发布身份键闭集一致的测试 JSON 对象。

    参数:
        version（str）表示合成发布身份及其清单采用的版本号。

    返回:
        dict[str, object]: 当前发布身份键闭集的测试 JSON 对象。
    """

    return {
        "schema": RELEASE_IDENTITY_SCHEMA,
        "release_version": version,
        "module_versions": {
            "identity_schema": _SYNTHETIC_IDENTITY_SCHEMA_VERSION,
            "upload_schema": 1,
            "ocr_schema": 2,
            "conversation_schema": _SYNTHETIC_CONVERSATION_SCHEMA_VERSION,
            "knowledge_base_contract": _SYNTHETIC_KNOWLEDGE_BASE_VERSION,
            "tool_catalog": "toolcat_test_v2",
        },
        "toolchain_versions": {
            "python": "3.13.4",
            "go": "1.24.3",
            "node": "26.1.2",
            "npm": "12.3.4",
            "uv": "1.2.3",
            "compose": "6.7.8",
        },
    }


def _write_text(root: Path, relative_path: str, content: str) -> Path:
    """在测试隔离根写入一个 UTF-8 候选文件。

    参数:
        root（Path）表示 pytest 提供的隔离目录。
        relative_path（str）表示使用 POSIX 分隔符的仓库相对路径。
        content（str）表示完整文本内容。

    返回:
        Path: 已创建的文件绝对路径。
    """

    target = root / relative_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return target


@pytest.mark.parametrize("as_bytes", (False, True))
def test_parse_release_identity_payload_accepts_frozen_content(as_bytes: bool) -> None:
    """冻结快照提供的文本或原始 UTF-8 字节均不需要二次读盘。"""

    text = json.dumps(_manifest(), ensure_ascii=False)
    payload: bytes | str = text.encode("utf-8") if as_bytes else text

    assert parse_release_identity_payload(Path("release/current.json"), payload) == _identity()


@pytest.mark.parametrize(("payload", "message"), [
    pytest.param(b"\xff", "UTF-8 JSON: release/current.json", id="invalid_utf8"),
    pytest.param("[" * 10000 + "0" + "]" * 10000, None, id="deep_nesting"),
])
def test_parse_release_identity_payload_rejects_invalid_content(payload: bytes | str, message: str | None) -> None:
    """损坏编码和超过解析器容量的内容按同一输入错误边界拒绝，不形成发布身份。"""

    with pytest.raises(ValueError, match=message):
        parse_release_identity_payload(Path("release/current.json"), payload)


@pytest.mark.parametrize("value", ("v0.0.0", "v1.2.3", "v10.20.30"))
def test_document_contract_version_primitive_accepts_canonical_versions(value: str) -> None:
    """共享文档合同版本原语必须接受无前导零的规范三段版本。"""

    assert require_document_contract_version(value) == value


@pytest.mark.parametrize("value", ("0.0.3", "v00.0.3", "v0.00.3", "v0.0.03", "v1.2"))
def test_document_contract_version_primitive_rejects_noncanonical_versions(value: str) -> None:
    """共享文档合同版本原语必须拒绝缺少前缀、前导零和非三段形式。"""

    with pytest.raises(ValueError, match="禁止数字前导零"):
        require_document_contract_version(value)


def test_release_identity_rejects_duplicate_keys_before_value_overwrite(tmp_path: Path) -> None:
    """发布真源任意层级的重复键都不能由 JSON 解码器静默取后值。"""

    manifest = json.dumps(_manifest())
    duplicate_top_level = manifest.replace(
        '"release_version": "1.2.3"',
        '"release_version": "1.2.3", "release_version": "9.9.9"',
    )
    path = tmp_path / "current.json"
    path.write_text(duplicate_top_level, encoding="utf-8")

    with pytest.raises(ValueError, match="重复"):
        load_release_identity(path)

    duplicate_nested = manifest.replace(
        f'"identity_schema": {_SYNTHETIC_IDENTITY_SCHEMA_VERSION}',
        (
            f'"identity_schema": {_SYNTHETIC_IDENTITY_SCHEMA_VERSION}, '
            f'"identity_schema": {_SYNTHETIC_IDENTITY_SCHEMA_VERSION + 1}'
        ),
    )
    path.write_text(duplicate_nested, encoding="utf-8")

    with pytest.raises(ValueError, match="重复"):
        load_release_identity(path)


def test_release_identity_duplicate_key_diagnostic_never_echoes_untrusted_key() -> None:
    """重复 JSON 键可携带换行与凭证文本，共享解析器诊断不得回显它们。"""

    secret = "Author" + "ization: Bearer release-secret\ninjected-log-line"
    encoded_key = json.dumps(secret)
    payload = f"{{{encoded_key}: 1, {encoded_key}: 2}}"

    with pytest.raises(ValueError) as captured:
        parse_release_identity_payload(Path("release/current.json"), payload)

    diagnostic = str(captured.value)
    assert "重复" in diagnostic
    assert "Authorization" not in diagnostic
    assert "release-secret" not in diagnostic
    assert "\n" not in diagnostic


@pytest.mark.parametrize(
    ("document", "message"),
    [
        (
            _manifest("1.2"),
            "release_version",
        ),
        (
            {**_manifest(), "schema": "lyraflockReleaseIdentity/v7"},
            "Schema",
        ),
        (
            {
                **_manifest(),
                "unexpected": True,
            },
            "键集合",
        ),
        (
            {
                **_manifest(),
                "module_versions": {
                    "identity_schema": True,
                    "upload_schema": 1,
                    "ocr_schema": 2,
                    "conversation_schema": _SYNTHETIC_CONVERSATION_SCHEMA_VERSION,
                    "knowledge_base_contract": _SYNTHETIC_KNOWLEDGE_BASE_VERSION,
                    "tool_catalog": "toolcat_test_v2",
                },
            },
            "identity_schema",
        ),
        (
            {
                **_manifest(),
                "module_versions": {
                    "identity_schema": _SYNTHETIC_IDENTITY_SCHEMA_VERSION,
                    "upload_schema": 1,
                    "ocr_schema": 2,
                    "conversation_schema": _SYNTHETIC_CONVERSATION_SCHEMA_VERSION,
                    "knowledge_base_contract": _SYNTHETIC_KNOWLEDGE_BASE_VERSION.removeprefix("v"),
                    "tool_catalog": "toolcat_test_v2",
                },
            },
            "knowledge_base_contract",
        ),
        (
            {
                **_manifest(),
                "module_versions": {
                    "identity_schema": _SYNTHETIC_IDENTITY_SCHEMA_VERSION,
                    "upload_schema": 1,
                    "ocr_schema": 2,
                    "conversation_schema": _SYNTHETIC_CONVERSATION_SCHEMA_VERSION,
                    "frontend_package": _SYNTHETIC_CURRENT_VERSION,
                    "knowledge_base_contract": _SYNTHETIC_KNOWLEDGE_BASE_VERSION,
                    "tool_catalog": "toolcat_test_v2",
                },
            },
            "module_versions",
        ),
        (
            {
                **_manifest(),
                "implementation_refs": {
                    "task_step_prompt": "prompt_without_version",
                },
            },
            "发布身份清单键集合",
        ),
        (
            {
                **_manifest(),
                "implementation_refs": {
                    "model_provider": "model_provider_test_v2",
                },
            },
            "发布身份清单键集合",
        ),
        (
            {
                **_manifest(),
                "toolchain_versions": {
                    "python": "3.13",
                    "go": "1.24.3",
                    "node": "26.1.2",
                    "npm": "12.3.4",
                    "uv": "1.2.3",
                    "compose": "6.7.8",
                },
            },
            "toolchain_versions.python",
        ),
    ],
)
def test_release_identity_manifest_rejects_schema_and_key_drift(
    tmp_path: Path,
    document: dict[str, object],
    message: str,
) -> None:
    """清单键、Schema、版本和目标族任一漂移都必须失败关闭。

    参数:
        tmp_path（Path）表示 pytest 隔离目录。
        document（dict[str, object]）表示待验证的非法清单。
        message（str）表示异常中必须出现的稳定原因片段。
    """

    manifest = _write_text(tmp_path, "current.json", json.dumps(document))

    with pytest.raises(ValueError, match=message):
        load_release_identity(manifest)


@pytest.mark.parametrize("content", ["{", "[]"])
def test_release_identity_manifest_rejects_invalid_json_root(tmp_path: Path, content: str) -> None:
    """非法 JSON 和非 object 根都不能进入发布身份派生链。

    参数:
        tmp_path（Path）表示 pytest 隔离目录。
        content（str）表示非法 JSON 或非 object JSON 文本。
    """

    manifest = _write_text(tmp_path, "current.json", content)

    with pytest.raises(ValueError):
        load_release_identity(manifest)


def test_prerelease_identity_propagates_to_all_installed_domains() -> None:
    """预发布版本沿用安装产物的版本格式，所有数据库域都绑定同一清单。"""
    version = "2.3.4b5"
    identity = parse_release_identity_payload(Path("release/current.json"), json.dumps(_manifest(version)))
    source = sync_identity_module.render_release_python(identity)
    assert f"APPLICATION_VERSION: Final[str] = {version!r}" in source
    for spec in STORAGE_DATABASE_SPECS:
        expected = getattr(identity.module_versions, spec.release_field_name)
        assert f"{spec.schema_constant_name}: Final[int] = {expected}" in source


def test_release_identity_projection_uses_canonical_version_body() -> None:
    """Python 发布身份按 JSON string body 机械生成。"""

    identity = _identity()
    python_source = sync_identity_module.render_release_python(identity)
    expected_digest = hashlib.sha256(
        json.dumps(identity.release_version, separators=(",", ":")).encode("utf-8")
    ).hexdigest()

    assert "APPLICATION_RELEASE_IDENTITY_REF: Final[str] = 'application.release'" in python_source
    assert f"APPLICATION_RELEASE_IDENTITY_DIGEST: Final[str] = '{expected_digest}'" in python_source


def test_selected_knowledge_base_input_requires_matching_fixed_contract(tmp_path: Path) -> None:
    """同步发布身份派生物前必须确认固定合同版本与摘要一致。"""

    source = REPOSITORY_ROOT / "docs/knowledge_base"
    target = tmp_path / "docs/knowledge_base"
    shutil.copytree(source, target)
    readme = Path("docs/knowledge_base/contract/README.md")
    document_version = json.loads((target / "contract/candidate-lock.json").read_text(encoding="utf-8"))[
        "document_version"
    ]
    identity_seed = _identity()
    identity = replace(
        identity_seed,
        module_versions=replace(
            identity_seed.module_versions,
            knowledge_base_contract=document_version,
        ),
    )

    snapshot = sync_identity_module._validate_selected_knowledge_base_input(tmp_path, identity)
    snapshot.require_unchanged()

    (tmp_path / readme).write_text("# changed\n", encoding="utf-8")
    with pytest.raises(ValueError, match="变化"):
        snapshot.require_unchanged()
    with pytest.raises(ValueError, match="未通过发布身份验证"):
        sync_identity_module._validate_selected_knowledge_base_input(tmp_path, identity)


def test_toolchain_input_snapshot_allows_only_initial_or_bound_output_bytes(
    tmp_path: Path,
) -> None:
    """写后复核只可接受工具链元数据原字节或本次构造结果，第三种内容必须拒绝。"""

    readonly_path = Path("release/supply-chain.lock.json")
    first_path = Path("pyproject.toml")
    second_path = Path("frontend/package.json")
    for relative_path, payload in (
        (readonly_path, b"readonly\n"),
        (first_path, b"first-old\n"),
        (second_path, b"second-old\n"),
    ):
        target = tmp_path / relative_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)
    readonly = snapshot_repository_inputs(
        tmp_path,
        (readonly_path,),
    )
    synchronized = snapshot_repository_inputs(
        tmp_path,
        (first_path, second_path),
    )
    snapshot = sync_identity_module._ToolchainReleaseInputSnapshot(
        repository_root=tmp_path,
        readonly_inputs=readonly,
        synchronized_inputs=synchronized,
    ).bind_outputs(
        {
            first_path: "first-new\n",
            second_path: "second-new\n",
        }
    )

    snapshot.require_unchanged()
    (tmp_path / first_path).write_bytes(b"first-new\n")
    snapshot.require_unchanged()
    repository_outputs_module.write_repository_text_files(
        tmp_path,
        (
            (first_path, "first-new\n"),
            (second_path, "second-new\n"),
        ),
        input_guard=snapshot.require_unchanged,
    )
    assert (tmp_path / first_path).read_bytes() == b"first-new\n"
    assert (tmp_path / second_path).read_bytes() == b"second-new\n"

    (tmp_path / second_path).write_bytes(b"unexpected\n")
    with pytest.raises(ValueError, match="非本次发布内容"):
        snapshot.require_unchanged()


def test_project_metadata_renderer_changes_only_project_version() -> None:
    """包元数据同步不得误改工具配置或其他节中的同名字段。"""

    original_version = ".".join(("0", "0", "1"))
    unrelated_version = ".".join(("9", "9", "9"))
    replacement_version = ".".join(("2", "3", "4"))
    source = (
        f'[project]\nname = "demo"\nversion = "{original_version}"\n\n'
        f'[tool.example]\nversion = "{unrelated_version}"\n'
    )

    rendered = render_project_metadata(source, _identity(replacement_version))

    assert f'version = "{replacement_version}"' in rendered
    assert f'[tool.example]\nversion = "{unrelated_version}"' in rendered


def test_project_metadata_renderer_rejects_missing_or_duplicate_version() -> None:
    """项目版本字段缺失或重复时不得猜测更新目标。"""

    identity = _identity()

    with pytest.raises(ValueError, match="只能声明一个"):
        render_project_metadata('[project]\nname = "demo"\n', identity)
    with pytest.raises(ValueError, match="只能声明一个"):
        render_project_metadata(
            '[project]\nversion = "first"\nversion = "second"\n',
            identity,
        )


def test_project_metadata_renderer_preserves_windows_newline() -> None:
    """同步 Windows 风格 TOML 时必须保留版本行的换行风格。"""

    source = '[project]\r\nname = "demo"\r\nversion = "old"\r\n'

    rendered = render_project_metadata(
        source,
        _identity(),
    )

    assert f'version = "{_SYNTHETIC_CURRENT_VERSION}"\r\n' in rendered


def test_storage_database_catalog_change_propagates_to_all_release_projections(monkeypatch: pytest.MonkeyPatch) -> None:
    """schema 名称单一真源必须同步 Python 发布投影，不再派生文件名。"""
    original = storage_database_specs_by_role()["identity"]
    changed = replace(original, schema_namespace="synthetic_identity")
    monkeypatch.setattr(sync_identity_module, "STORAGE_DATABASE_SPECS", tuple(
        changed if spec.role == original.role else spec for spec in STORAGE_DATABASE_SPECS
    ))
    projection = sync_identity_module.render_release_python(_identity())
    assert f"{changed.namespace_constant_name}: Final[str] = 'synthetic_identity'" in projection
    assert "DATABASE_FILENAME" not in projection


def test_runtime_release_identity_matches_selected_contract() -> None:
    """应用身份、运行时导出与当前契约选择共享同一版本、目标族和数据库合同。"""

    identity = load_release_identity(RELEASE_MANIFEST_PATH)
    assert identity.release_version == APPLICATION_VERSION
    assert APPLICATION_RELEASE_IDENTITY_REF == "application.release"
    assert (
        hashlib.sha256(json.dumps(APPLICATION_VERSION, separators=(",", ":")).encode("utf-8")).hexdigest()
        == APPLICATION_RELEASE_IDENTITY_DIGEST
    )
    assert identity.module_versions.knowledge_base_contract == KNOWLEDGE_BASE_CONTRACT_VERSION
    assert POSTGRES_SCHEMA_VERSION == CONVERSATION_SCHEMA_VERSION
    for spec in STORAGE_DATABASE_SPECS:
        assert getattr(release_identity_module, spec.namespace_constant_name) == spec.schema_namespace
        assert getattr(release_identity_module, spec.schema_constant_name) >= 1
    assert TOOL_CATALOG_VERSION


def test_release_sync_cli_covers_write_check_drift_and_input_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """同步 CLI 必须区分写入、无漂移、内容漂移和输入错误。

    参数:
        monkeypatch（pytest.MonkeyPatch）表示隔离全局仓库根和输出构造器的补丁器。
        tmp_path（Path）表示写入派生产物的隔离根。
    """

    output_path = Path("generated/value.txt")
    (tmp_path / output_path).parent.mkdir()
    monkeypatch.setattr(sync_identity_module, "REPOSITORY_ROOT", tmp_path)
    monkeypatch.setattr(
        sync_identity_module,
        "RELEASE_IDENTITY_OUTPUT_PATHS",
        frozenset({output_path}),
    )
    stable_snapshot = SimpleNamespace(require_unchanged=lambda: None)
    monkeypatch.setattr(
        sync_identity_module,
        "_build_release_outputs_with_snapshot",
        lambda: ({output_path: "expected\n"}, stable_snapshot),
    )

    assert sync_identity_module.main(["--write"]) == 0
    assert (tmp_path / output_path).read_text(encoding="utf-8") == "expected\n"
    assert sync_identity_module.main(["--check"]) == 0
    (tmp_path / output_path).write_text("drift\n", encoding="utf-8")
    assert sync_identity_module.main(["--check"]) == 1
    (tmp_path / output_path).unlink()
    assert sync_identity_module.main(["--check"]) == 1

    def _invalid_outputs() -> tuple[dict[Path, str], object]:
        """模拟发布身份输入无效。

        返回:
            tuple[dict[Path, str], object]: 本函数始终在返回前抛出异常。

        异常:
            ValueError: 每次调用均抛出，覆盖 CLI 输入失败语义。
        """

        raise ValueError("invalid identity")

    monkeypatch.setattr(
        sync_identity_module,
        "_build_release_outputs_with_snapshot",
        _invalid_outputs,
    )
    assert sync_identity_module.main(["--check"]) == 1


def test_release_sync_rolls_back_all_outputs_when_release_source_changes_after_write(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """发布真源在写后变化时，同批派生产物不得留下混合身份。"""

    manifest = _write_text(
        tmp_path,
        RELEASE_MANIFEST_PATH.as_posix(),
        json.dumps(_manifest(), ensure_ascii=False),
    )
    source_snapshot = snapshot_release_identity(
        manifest,
        repository_root=tmp_path,
    )
    first_path = Path("generated/first.txt")
    second_path = Path("generated/second.txt")
    first = _write_text(tmp_path, first_path.as_posix(), "first-old\n")
    second = _write_text(tmp_path, second_path.as_posix(), "second-old\n")
    outputs = {
        first_path: "first-new\n",
        second_path: "second-new\n",
    }
    guard_calls = 0

    def mutate_source_before_postwrite_review() -> None:
        """在事务第三次真源复核前模拟外部改写发布身份。"""

        nonlocal guard_calls
        guard_calls += 1
        if guard_calls == 3:
            manifest.write_text(
                json.dumps(_manifest("1.2.4"), ensure_ascii=False),
                encoding="utf-8",
            )
        source_snapshot.require_unchanged()

    monkeypatch.setattr(sync_identity_module, "REPOSITORY_ROOT", tmp_path)
    monkeypatch.setattr(
        sync_identity_module,
        "RELEASE_IDENTITY_OUTPUT_PATHS",
        frozenset(outputs),
    )
    monkeypatch.setattr(
        sync_identity_module,
        "_build_release_outputs_with_snapshot",
        lambda: (
            outputs,
            SimpleNamespace(require_unchanged=mutate_source_before_postwrite_review),
        ),
    )

    assert sync_identity_module.main(["--write"]) == 1
    assert guard_calls == 3
    assert first.read_text(encoding="utf-8") == "first-old\n"
    assert second.read_text(encoding="utf-8") == "second-old\n"


def test_release_sync_cli_rejects_linked_output_for_write_and_check(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """发布同步的写入与检查模式都不能跟随目标链接或 reparse point。"""

    output_path = Path("generated/value.txt")
    target = tmp_path / output_path
    target.parent.mkdir()
    target.write_text("original\n", encoding="utf-8")
    monkeypatch.setattr(sync_identity_module, "REPOSITORY_ROOT", tmp_path)
    monkeypatch.setattr(
        sync_identity_module,
        "RELEASE_IDENTITY_OUTPUT_PATHS",
        frozenset({output_path}),
    )
    monkeypatch.setattr(
        sync_identity_module,
        "_build_release_outputs_with_snapshot",
        lambda: (
            {output_path: "expected\n"},
            SimpleNamespace(require_unchanged=lambda: None),
        ),
    )
    original_detector = is_filesystem_link_or_reparse_point

    def detect_output_link(path: Path) -> bool:
        """只把发布输出目标模拟成链接。"""

        return path == target or original_detector(path)

    monkeypatch.setattr(
        repository_outputs_module,
        "is_filesystem_link_or_reparse_point",
        detect_output_link,
    )

    assert sync_identity_module.main(["--write"]) == 1
    assert sync_identity_module.main(["--check"]) == 1
    assert target.read_text(encoding="utf-8") == "original\n"


def test_release_sync_preflights_all_outputs_before_first_publish(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """后一个输出不安全时，前一个安全输出也不能形成部分发布。"""

    first_path = Path("generated/first.txt")
    second_path = Path("generated/second.txt")
    first_target = tmp_path / first_path
    second_target = tmp_path / second_path
    first_target.parent.mkdir()
    first_target.write_text("first-original\n", encoding="utf-8")
    second_target.write_text("second-original\n", encoding="utf-8")
    outputs = {
        first_path: "first-replacement\n",
        second_path: "second-replacement\n",
    }
    monkeypatch.setattr(sync_identity_module, "REPOSITORY_ROOT", tmp_path)
    monkeypatch.setattr(
        sync_identity_module,
        "RELEASE_IDENTITY_OUTPUT_PATHS",
        frozenset(outputs),
    )
    monkeypatch.setattr(
        sync_identity_module,
        "_build_release_outputs_with_snapshot",
        lambda: (
            outputs,
            SimpleNamespace(require_unchanged=lambda: None),
        ),
    )
    original_detector = is_filesystem_link_or_reparse_point

    def detect_second_output_link(path: Path) -> bool:
        """只把批次中的第二个发布目标模拟成链接。"""

        return path == second_target or original_detector(path)

    monkeypatch.setattr(
        repository_outputs_module,
        "is_filesystem_link_or_reparse_point",
        detect_second_output_link,
    )

    assert sync_identity_module.main(["--write"]) == 1
    assert first_target.read_text(encoding="utf-8") == "first-original\n"
    assert second_target.read_text(encoding="utf-8") == "second-original\n"
