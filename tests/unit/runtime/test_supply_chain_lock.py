"""统一供应链锁定清单的闭集、格式和真实消费者一致性测试。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from agent_contracts.deployment.container import (
    APPLICATION_POSTGRES_IMAGE,
    APPLICATION_POSTGRES_IMAGE_KEY,
    DeploymentImageSpec,
    DeploymentSourceToolBinding,
    deployment_external_image_bindings_by_key,
    deployment_image_specs_by_role,
    deployment_source_tool_bindings_by_key,
)
from agent_contracts.deployment.supply_chain import (
    locked_tool_archive,
    parse_supply_chain_lock_document,
)
from scripts.common.repository_layout import GITHUB_WORKFLOW_ROOT, REPOSITORY_ROOT
from scripts.release import supply_chain
from scripts.release.supply_chain import (
    SUPPLY_CHAIN_LOCK_PATH,
    find_supply_chain_failures,
    load_supply_chain_lock,
)


def test_runtime_image_lock_can_feed_offline_component_preparation() -> None:
    """实际运行镜像锁必须能进入离线资产规划，不能只通过供应链字符串相等校验。"""
    from scripts.assets.oci_components import component_sources
    from scripts.assets.planning import plan_groups

    groups = plan_groups(REPOSITORY_ROOT, platform="linux/amd64", modules=["backend/components"])
    sources = tuple(source for group in groups for source in component_sources(group, REPOSITORY_ROOT))
    postgres = next(source for source in sources if source.component == APPLICATION_POSTGRES_IMAGE_KEY)
    assert postgres.index_digest is None
    assert postgres.manifest_digest == APPLICATION_POSTGRES_IMAGE.rpartition("@")[2]


def _lock_document() -> dict[str, object]:
    """返回不依赖仓库当前真实版本的完整测试清单。

    返回:
        dict[str, object]: 符合 ``lyraflockSupplyChainLock/v4`` 闭集的合成文档。
    """

    image_bindings = deployment_external_image_bindings_by_key()
    source_tool_bindings = deployment_source_tool_bindings_by_key()
    return {
        "schema": "lyraflockSupplyChainLock/v4",
        "container_images": {
            **{
                key: (f"registry.example/{key}:1.2.3@sha256:" + f"{index + 1:x}" * 64)
                for index, key in enumerate(image_bindings)
            },
            APPLICATION_POSTGRES_IMAGE_KEY: APPLICATION_POSTGRES_IMAGE,
        },
        "source_tools": {key: "2.3.4" for key in source_tool_bindings},
        "native_tools": {},
        "dataset_snapshots": {},
        "signature_databases": {},
        "deployment_tools": {
            "buildx_version": "0.35.0",
            "buildx_linux_amd64_sha256": "e" * 64,
            "buildkit_image": "moby/buildkit:0.30.0@sha256:" + "f" * 64,
        },
        "tool_archives": {
            "oras": {
                "version_source": "literal:1.3.4",
                "platforms": {
                    "linux/amd64": {
                        "filename": "oras.tar.gz",
                        "url": "https://example.invalid/oras.tar.gz",
                        "sha256": "a" * 64,
                        "size": 1234,
                    },
                },
            },
        },
        "github_actions": {
            "synthetic/action-one": "1" * 40,
            "synthetic/action-two/subpath": "3" * 40,
        },
    }


def _write_consumers(root: Path, document: dict[str, object]) -> None:
    """根据合成清单写入最小 Dockerfile 与 workflow 消费者。

    参数:
        root（Path）表示 pytest 独占仓库根。
        document（dict[str, object]）表示完整合成清单。
    """

    actions = document["github_actions"]
    assert isinstance(actions, dict)
    (root / "deploy").mkdir()
    (root / GITHUB_WORKFLOW_ROOT).mkdir(parents=True)
    image_specs = deployment_image_specs_by_role()
    specs_by_dockerfile: dict[str, list[DeploymentImageSpec]] = {}
    for spec in image_specs.values():
        specs_by_dockerfile.setdefault(spec.dockerfile, []).append(spec)
    for dockerfile, grouped_specs in specs_by_dockerfile.items():
        external_bindings = {
            binding.build_argument: binding
            for spec in grouped_specs
            for binding in spec.external_base_images
        }.values()
        source_bindings = {
            binding.build_argument: binding
            for spec in grouped_specs
            for binding in spec.source_tools
        }.values()
        lines = [
            *(f"ARG {binding.build_argument}" for binding in external_bindings),
            *(
                f"FROM ${{{binding.build_argument}}} AS stage-{index}"
                for index, binding in enumerate(external_bindings)
            ),
            *(f"ARG {binding.build_argument}" for binding in source_bindings),
            *(f"RUN build-tool {binding.docker_reference}" for binding in source_bindings),
            *(
                f"FROM scratch AS {spec.build_target}"
                for spec in grouped_specs
            ),
        ]
        (root / dockerfile).write_text(
            "\n".join(lines) + "\n",
            encoding="utf-8",
        )
    action_lines = "\n".join(
        (f'      - {{uses: "{name}@{commit}"}}' if index == 0 else f'      - uses: "{name}@{commit}"')
        for index, (name, commit) in enumerate(actions.items())
    )
    workflow = f"jobs:\n  test:\n    steps:\n{action_lines}\n"
    (root / GITHUB_WORKFLOW_ROOT / "synthetic.yaml").write_text(
        workflow,
        encoding="utf-8",
    )


def test_source_tool_binding_projects_reference_and_version_validation() -> None:
    """合成源码工具绑定必须同时驱动 Docker 引用和三段版本校验。"""

    binding = DeploymentSourceToolBinding(
        build_argument="SYNTHETIC_TOOL_VERSION",
        supply_chain_key="synthetic_tool",
        source_reference_prefix="example.invalid/tool@v",
    )

    assert binding.docker_reference == "example.invalid/tool@v${SYNTHETIC_TOOL_VERSION}"
    assert binding.accepts_version("7.8.9")
    assert not binding.accepts_version("7.8")
    assert not binding.accepts_version("07.8.9")


@pytest.mark.parametrize(
    "mutation",
    (
        lambda document: document.update(schema="unsupported"),
        lambda document: document["container_images"].update(
            {
                next(iter(document["container_images"])): "unpinned:1.2.3",
            }
        ),
        lambda document: document["github_actions"].update({next(iter(document["github_actions"])): "short"}),
        lambda document: document["github_actions"].update(**{"invalid action": "1" * 40}),
        lambda document: document["source_tools"].update(
            {
                next(iter(document["source_tools"])): "latest",
            }
        ),
        lambda document: document["deployment_tools"].update(
            {"buildx_linux_amd64_sha256": "short"}
        ),
        lambda document: document.update(container_images=[]),
        lambda document: document.update(extra=True),
    ),
)
def test_supply_chain_lock_rejects_schema_format_and_key_drift(
    tmp_path: Path,
    mutation: object,
) -> None:
    """清单未知字段、未锁镜像、短 Action 摘要和非版本文本必须失败关闭。

    参数:
        tmp_path（Path）表示 pytest 独占清单目录。
        mutation（object）表示向合成清单注入单一缺陷的可调用对象。
    """

    document = _lock_document()
    assert callable(mutation)
    mutation(document)
    path = tmp_path / "lock.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(ValueError):
        load_supply_chain_lock(path)


@pytest.mark.parametrize(
    ("raw_document", "expected_message"),
    (
        ('{"schema":', "不是合法"),
        ('{"schema":"first","schema":"second"}', "重复键"),
        ('{"schema":NaN}', "非标准 JSON 常量"),
    ),
)
def test_supply_chain_lock_rejects_ambiguous_json_before_schema_validation(
    tmp_path: Path,
    raw_document: str,
    expected_message: str,
) -> None:
    """截断、重复键和非标准常量必须在进入字段校验前失败关闭。

    参数:
        tmp_path（Path）表示 pytest 独占清单目录。
        raw_document（str）表示包含单一 JSON 编码缺陷的清单文本。
        expected_message（str）表示对应失败原因中的稳定语义。
    """

    path = tmp_path / "lock.json"
    path.write_text(raw_document, encoding="utf-8")
    with pytest.raises(ValueError, match=expected_message):
        load_supply_chain_lock(path)


@pytest.mark.parametrize(
    ("field", "value"),
    (
        ("filename", "../oras.tar.gz"),
        ("url", "https://user:secret@example.invalid/oras.tar.gz"),
        ("url", "http://example.invalid/oras.tar.gz"),
        ("url", "https://example.invalid/wrong.tar.gz"),
        ("url", "https://example.invalid/oras.tar.gz?token=secret"),
        ("sha256", "a" * 63),
        ("size", True),
        ("size", 0),
    ),
)
def test_tool_archive_rejects_unbound_origin_or_identity(field: str, value: object) -> None:
    """归档原件身份、平台来源和安全文件名不能由宽松转换接受。

    参数:
        field（str）表示原归档叶中要替换的实际字段。
        value（object）表示违反该字段约束的原始 JSON 值。
    """

    document = _lock_document()
    archives = document["tool_archives"]
    assert isinstance(archives, dict)
    archives["oras"]["platforms"]["linux/amd64"][field] = value
    with pytest.raises(ValueError):
        parse_supply_chain_lock_document(document)


def test_tool_archive_platform_selection_and_single_decoding() -> None:
    """真实 URL 编码只解码一次；未登记的平台不得回退到已登记平台。"""

    document = _lock_document()
    archives = document["tool_archives"]
    assert isinstance(archives, dict)
    leaf = archives["oras"]["platforms"]["linux/amd64"]
    leaf["filename"] = "tool+build.tar.gz"
    leaf["url"] = "https://example.invalid/tool%2Bbuild.tar.gz"
    lock = parse_supply_chain_lock_document(document)
    assert locked_tool_archive(lock, "oras", "linux/amd64").filename == "tool+build.tar.gz"
    archives["oras"]["platforms"]["linux/amd64/musllinux_1_2"] = dict(leaf)
    lock = parse_supply_chain_lock_document(document)
    assert locked_tool_archive(lock, "oras", "linux/amd64/musllinux_1_2").filename == "tool+build.tar.gz"
    del archives["oras"]["platforms"]["linux/amd64/musllinux_1_2"]
    with pytest.raises(ValueError, match="尚无锁定归档"):
        locked_tool_archive(lock, "oras", "windows/amd64")
    leaf["url"] = "https://example.invalid/tool%252Bbuild.tar.gz"
    with pytest.raises(ValueError):
        parse_supply_chain_lock_document(document)
    leaf["url"] = "https://example.invalid/tool%2Fbuild.tar.gz"
    with pytest.raises(ValueError):
        parse_supply_chain_lock_document(document)


@pytest.mark.parametrize("source", ("literal:latest", "../release/current.json#/python", "literal:01.3.4"))
def test_tool_archive_rejects_ambiguous_version_source(source: str) -> None:
    """工具版本不能引用浮动值或越出仓库。

    参数:
        source（str）表示待拒绝的版本来源。
    """

    document = _lock_document()
    archives = document["tool_archives"]
    assert isinstance(archives, dict)
    archives["oras"]["version_source"] = source
    with pytest.raises(ValueError):
        parse_supply_chain_lock_document(document)


def test_supply_chain_consumers_fail_on_each_drift_class(tmp_path: Path) -> None:
    """镜像、frontend、源码工具或 Action 任一消费者漂移都必须给出稳定失败。"""

    document = _lock_document()
    lock_path = tmp_path / "lock.json"
    lock_path.write_text(json.dumps(document), encoding="utf-8")
    lock = load_supply_chain_lock(lock_path)
    _write_consumers(tmp_path, document)
    assert find_supply_chain_failures(lock, root=tmp_path) == ()

    source_spec = next(spec for spec in deployment_image_specs_by_role().values() if spec.source_tools)
    gateway = tmp_path / source_spec.dockerfile
    original_gateway = gateway.read_text(encoding="utf-8")
    source_binding = next(iter(source_spec.source_tools))
    gateway.write_text(
        original_gateway.replace(
            source_binding.docker_reference,
            f"{source_binding.source_reference_prefix}${{OTHER_VERSION}}",
        ),
        encoding="utf-8",
    )
    assert f"{source_spec.role} Dockerfile 源码工具参数与供应链绑定不一致" in find_supply_chain_failures(
        lock,
        root=tmp_path,
    )
    gateway.write_text(original_gateway, encoding="utf-8")
    gateway.write_text(
        original_gateway.replace(
            source_binding.docker_reference,
            f"{source_binding.source_reference_prefix}9.9.9",
        )
        + f"# {source_binding.docker_reference}\n",
        encoding="utf-8",
    )
    assert f"{source_spec.role} Dockerfile 源码工具参数与供应链绑定不一致" in find_supply_chain_failures(
        lock,
        root=tmp_path,
    )
    gateway.write_text(original_gateway, encoding="utf-8")
    gateway.write_text(
        original_gateway.replace(
            f"ARG {source_binding.build_argument}",
            f"ARG {source_binding.build_argument}=stale-default",
        ),
        encoding="utf-8",
    )
    assert f"{source_spec.role} Dockerfile 源码工具参数与供应链绑定不一致" in find_supply_chain_failures(
        lock,
        root=tmp_path,
    )
    gateway.write_text(original_gateway, encoding="utf-8")

    backend = tmp_path / "deploy/backend.Dockerfile"
    original_backend = backend.read_text(encoding="utf-8")
    backend.write_text(
        original_backend.replace("UV_BASE_IMAGE", "OTHER_BASE_IMAGE"),
        encoding="utf-8",
    )
    assert "backend Dockerfile 外部镜像参数与部署镜像目录不一致" in find_supply_chain_failures(
        lock,
        root=tmp_path,
    )
    backend.write_text(original_backend, encoding="utf-8")
    backend.write_text(
        "# syntax=docker/dockerfile:1.7\n" + original_backend,
        encoding="utf-8",
    )
    assert "backend Dockerfile 不得绕过锁定 BuildKit 加载远程 frontend" in find_supply_chain_failures(
        lock,
        root=tmp_path,
    )
    backend.write_text(original_backend, encoding="utf-8")
    backend.write_text(
        original_backend.replace("AS backend-runtime", "AS wrong-runtime"),
        encoding="utf-8",
    )
    assert "backend Dockerfile target 与部署镜像目录不一致" in find_supply_chain_failures(
        lock,
        root=tmp_path,
    )
    backend.write_text(original_backend, encoding="utf-8")

    workflow = tmp_path / GITHUB_WORKFLOW_ROOT / "synthetic.yaml"
    original_workflow = workflow.read_text(encoding="utf-8")
    actions = document["github_actions"]
    assert isinstance(actions, dict)
    first_action, first_commit = next(iter(actions.items()))
    assert isinstance(first_action, str)
    assert isinstance(first_commit, str)
    workflow.write_text(original_workflow.replace(first_commit, "a" * 40, 1), encoding="utf-8")
    assert any(
        f"GitHub Action {first_action}" in failure for failure in find_supply_chain_failures(lock, root=tmp_path)
    )
    workflow.write_text(original_workflow, encoding="utf-8")
    workflow.write_text(
        original_workflow + "\n      - uses: synthetic/unlocked-action@v1\n",
        encoding="utf-8",
    )
    assert any(
        "外部 uses 引用必须固定完整提交" in failure for failure in find_supply_chain_failures(lock, root=tmp_path)
    )
    workflow.write_text(original_workflow, encoding="utf-8")
    additional_workflow = tmp_path / GITHUB_WORKFLOW_ROOT / "additional.yml"
    additional_workflow.write_text(
        f"steps:\n  - uses: {first_action}@{'b' * 40}\n",
        encoding="utf-8",
    )
    assert any(
        f"GitHub Action {first_action}" in failure for failure in find_supply_chain_failures(lock, root=tmp_path)
    )
    additional_workflow.unlink()
    workflow.write_text(
        "\n".join(line for line in original_workflow.splitlines() if f"{first_action}@" not in line),
        encoding="utf-8",
    )
    assert "GitHub Actions 消费者集合与供应链清单不一致" in (find_supply_chain_failures(lock, root=tmp_path))


def test_supply_chain_workflow_parser_rejects_ambiguous_yaml(tmp_path: Path) -> None:
    """重复映射键或多文档 workflow 不得绕过 Action 身份核对。"""

    document = _lock_document()
    lock_path = tmp_path / "lock.json"
    lock_path.write_text(json.dumps(document), encoding="utf-8")
    lock = load_supply_chain_lock(lock_path)
    _write_consumers(tmp_path, document)
    workflow = tmp_path / GITHUB_WORKFLOW_ROOT / "synthetic.yaml"
    actions = document["github_actions"]
    assert isinstance(actions, dict)
    action_name, action_commit = next(iter(actions.items()))
    assert isinstance(action_name, str)
    assert isinstance(action_commit, str)

    workflow.write_text(
        f"steps:\n  - uses: {action_name}@{action_commit}\n    uses: {action_name}@{action_commit}\n",
        encoding="utf-8",
    )
    assert any("YAML 或 uses 结构非法" in failure for failure in find_supply_chain_failures(lock, root=tmp_path))

    workflow.write_text(
        f"steps:\n  - uses: {action_name}@{action_commit}\n---\nsteps: []\n",
        encoding="utf-8",
    )
    assert any("YAML 或 uses 结构非法" in failure for failure in find_supply_chain_failures(lock, root=tmp_path))


@pytest.mark.parametrize(
    "directive",
    (
        "# syntax=malicious.example/frontend:latest",
        "# syntax=docker/dockerfile:1-labs",
        "  # SyNtAx =docker/dockerfile:1",
        "# escape=`",
        "# check=skip=all",
    ),
)
def test_dockerfile_parser_rejects_all_unlocked_parser_directives(
    directive: str,
) -> None:
    """BuildKit frontend、转义与检查 directive 不得藏在被忽略的注释层。"""

    with pytest.raises(ValueError, match="parser directive"):
        supply_chain.parse_dockerfile_instructions(
            f"{directive}\nFROM scratch AS runtime\n"
        )


def test_supply_chain_cli_reports_input_and_consumer_failures(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """CLI 必须区分通过、消费者漂移和清单输入失败。

    参数:
        monkeypatch（pytest.MonkeyPatch）表示隔离清单加载和消费者检查。
        capsys（pytest.CaptureFixture[str]）表示捕获脱敏控制台结论。
    """

    lock = load_supply_chain_lock(REPOSITORY_ROOT / SUPPLY_CHAIN_LOCK_PATH)
    monkeypatch.setattr(supply_chain, "load_supply_chain_lock", lambda path: lock)
    monkeypatch.setattr(supply_chain, "find_supply_chain_failures", lambda value: ())
    assert supply_chain.main(["--check"]) == 0
    monkeypatch.setattr(
        supply_chain,
        "find_supply_chain_failures",
        lambda value: ("drift",),
    )
    assert supply_chain.main(["--check"]) == 1

    def fail_consumer_scan(value: object) -> tuple[str, ...]:
        """模拟消费者指令无法形成受支持语义。"""

        del value
        raise ValueError("invalid consumer")

    monkeypatch.setattr(supply_chain, "find_supply_chain_failures", fail_consumer_scan)
    assert supply_chain.main(["--check"]) == 1

    def fail_load(path: Path) -> object:
        """模拟清单无法解析。

        参数:
            path（Path）表示未被读取的测试路径。

        返回:
            object: 本函数始终在返回前抛出异常。

        异常:
            ValueError: 每次调用均抛出。
        """

        raise ValueError("invalid")

    monkeypatch.setattr(supply_chain, "load_supply_chain_lock", fail_load)
    assert supply_chain.main(["--check"]) == 1
    assert capsys.readouterr().out
