"""统一工具链版本派生、标准元数据同步和动态消费者测试。"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml
from packaging.utils import parse_wheel_filename

from agent_contracts.deployment.container import (
    APPLICATION_POSTGRES_IMAGE,
    APPLICATION_POSTGRES_IMAGE_KEY,
    deployment_external_image_bindings_by_key,
    deployment_image_specs_by_role,
    deployment_source_tool_bindings_by_key,
)
from agent_contracts.release_identity import (
    CONVERSATION_SCHEMA_VERSION,
    IDENTITY_SCHEMA_VERSION,
)
from scripts.assets.locked_inputs import AssetPreparationError, python_target_platform, read_catalog
from scripts.assets.planning import _wheel_tag_rank, plan_groups, selected_module_matrix
from scripts.common.generated_documents import (
    PYTHON_VERSION_PATH,
    TOOLCHAIN_OUTPUT_PATHS,
)
from scripts.common.release_identity import (
    ModuleVersions,
    ReleaseIdentity,
    ToolchainVersions,
)
from scripts.common.repository_layout import REPOSITORY_ROOT
from scripts.release.supply_chain import (
    SUPPLY_CHAIN_LOCK_PATH,
    dockerfile_run_tokens,
    parse_dockerfile_instructions,
)
from scripts.release.toolchain_identity import (
    build_toolchain_outputs,
    render_project_toolchains,
    render_toolchain_versions_json,
)
from scripts.release.toolchain_identity import (
    validate_gateway_container_toolchain as _validate_gateway_container_toolchain,
)
from scripts.release.toolchain_identity import (
    validate_python_container_toolchain as _validate_python_container_toolchain,
)

_SYNTHETIC_IDENTITY_SCHEMA_VERSION = IDENTITY_SCHEMA_VERSION + 1
_SYNTHETIC_CONVERSATION_SCHEMA_VERSION = CONVERSATION_SCHEMA_VERSION + 1


def validate_python_container_toolchain(
    text: str,
    identity: ReleaseIdentity,
    container_images: dict[str, str],
) -> None:
    """以合成 Dockerfile 对应的真实项目布局调用严格 Python 配方校验器。"""

    _validate_python_container_toolchain(
        text,
        identity,
        container_images,
        project_source_root="src",
        project_readme_path="PACKAGE.md",
        dockerignore_text=(REPOSITORY_ROOT / deployment_image_specs_by_role()["backend"].dockerignore).read_text(
            encoding="utf-8"
        ),
        repository_root=REPOSITORY_ROOT,
    )


def validate_gateway_container_toolchain(
    text: str,
    identity: ReleaseIdentity,
    container_images: dict[str, str],
) -> None:
    """以真实 sidecar ignore 调用严格 Gateway 配方校验器。"""

    _validate_gateway_container_toolchain(
        text,
        identity,
        container_images,
        dockerignore_text=(REPOSITORY_ROOT / deployment_image_specs_by_role()["gateway"].dockerignore).read_text(
            encoding="utf-8"
        ),
        repository_root=REPOSITORY_ROOT,
    )


def _container_images() -> dict[str, str]:
    """构造与合成工具链身份一致的供应链镜像闭集。

    返回:
        dict[str, str]: 覆盖中央外部镜像绑定的摘要锁定测试映射。
    """

    versions = _identity().toolchain_versions
    result: dict[str, str] = {APPLICATION_POSTGRES_IMAGE_KEY: APPLICATION_POSTGRES_IMAGE}
    for index, (key, binding) in enumerate(deployment_external_image_bindings_by_key().items()):
        version = (
            getattr(versions, binding.toolchain_version_field)
            if binding.toolchain_version_field is not None
            else "4.5.6"
        )
        result[key] = f"registry.example/{key}:{version}-alpine@sha256:" + f"{index + 10:x}" * 64
    return result


def _backend_dockerfile() -> str:
    """读取唯一正式 Python Dockerfile，供安全反例执行单点变异。"""

    return (REPOSITORY_ROOT / "deploy/backend.Dockerfile").read_text(encoding="utf-8")


def _gateway_dockerfile() -> str:
    """读取唯一正式 gateway Dockerfile，供安全反例执行单点变异。"""

    return (REPOSITORY_ROOT / "deploy/gateway.Dockerfile").read_text(encoding="utf-8")


def _identity() -> ReleaseIdentity:
    """构造与仓库版本无关的完整发布身份。

    返回:
        ReleaseIdentity: 覆盖项目模块和工具链字段的测试身份。
    """

    return ReleaseIdentity(
        release_version="2.3.4",
        module_versions=ModuleVersions(
            identity_schema=_SYNTHETIC_IDENTITY_SCHEMA_VERSION,
            upload_schema=1,
            ocr_schema=2,
            conversation_schema=_SYNTHETIC_CONVERSATION_SCHEMA_VERSION,
            knowledge_base_contract="v0.0.2",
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


def test_project_toolchains_are_derived_without_changing_unrelated_settings() -> None:
    """Python 版本升级只更新受管字段，其他工具设置保持原样。"""

    source = """[build-system]
requires = ["uv_build==9.9.9"]
build-backend = "uv_build"

[project]
name = "demo"
version = "0.0.1"
readme = "PACKAGE.md"
requires-python = ">=3.11,<3.12"

[tool.uv.build-backend]
module-root = "src"

[tool.ruff]
target-version = "py311"
line-length = 99

[tool.mypy]
python_version = "3.11"
strict = true

[tool.example]
python_version = "9.9"
"""

    rendered = render_project_toolchains(source, _identity())

    assert 'version = "2.3.4"' in rendered
    assert 'requires = ["uv_build==1.2.3"]' in rendered
    assert 'build-backend = "uv_build"' in rendered
    assert 'requires-python = "==3.13.4"' in rendered
    assert 'target-version = "py313"' in rendered
    assert 'python_version = "3.13"' in rendered
    assert "line-length = 99" in rendered
    assert '[tool.example]\npython_version = "9.9"' in rendered


@pytest.mark.parametrize("version_present", (False, True))
def test_frontend_toolchains_update_only_root_package_metadata(version_present: bool) -> None:
    """Node/npm 约束只同步包根，不改依赖版本或嵌套依赖引擎。"""

    identity = _identity()
    package = {
        "name": "lyraflock-workbench",
        "version": "old",
        "packageManager": "npm@1.0.0",
        "engines": {"node": "1.0.0", "npm": "1.0.0"},
        "dependencies": {"react": "19.2.1"},
    }
    lock_packages: dict[str, dict[str, object]] = {
        "": {
            "name": "lyraflock-workbench",
            "version": "old",
            "engines": {"node": "1.0.0", "npm": "1.0.0"},
            "dependencies": {"react": "19.2.1"},
        },
        "node_modules/example": {
            "version": "7.8.9",
            "engines": {"node": ">=18"},
        },
    }
    lock: dict[str, object] = {
        "name": "lyraflock-workbench",
        "version": "old",
        "packages": lock_packages,
    }

    from scripts.release.toolchain_identity import render_node_toolchains

    if not version_present:
        package.pop("version")
        lock.pop("version")
        lock_packages[""].pop("version")
    rendered_package = json.loads(render_node_toolchains(json.dumps(package), identity, lock_file=False))
    rendered_lock = json.loads(render_node_toolchains(json.dumps(lock), identity, lock_file=True))
    for original, rendered in ((package, rendered_package), (lock, rendered_lock)):
        assert rendered["name"] == original["name"]
        assert ("version" in rendered) is version_present
        assert rendered.get("version") == original.get("version")
    assert rendered_lock["packages"][""].get("version") == lock_packages[""].get("version")

    assert rendered_package["packageManager"] == "npm@12.3.4"
    assert rendered_package["engines"] == {"node": "26.1.2", "npm": "12.3.4"}
    assert rendered_package["dependencies"] == {"react": "19.2.1"}
    assert rendered_lock["packages"][""]["engines"] == {
        "node": "26.1.2",
        "npm": "12.3.4",
    }
    assert rendered_lock["packages"][""]["dependencies"] == {"react": "19.2.1"}
    assert rendered_lock["packages"]["node_modules/example"] == {
        "version": "7.8.9",
        "engines": {"node": ">=18"},
    }


def test_toolchain_output_set_covers_all_static_derived_copies(tmp_path: Path) -> None:
    """同步器必须覆盖 Python/npm 标准元数据和 Python 版本文件。"""

    (tmp_path / "deploy").mkdir()
    (tmp_path / "pyproject.toml").write_text(
        """[build-system]
requires = ["uv_build==9.9.9"]
build-backend = "uv_build"

[project]
name = "demo"
version = "0.0.1"
readme = "PACKAGE.md"
requires-python = ">=3.11,<3.12"

[project.optional-dependencies]
knowledge-base-import-build = []

[tool.uv.build-backend]
module-root = "src"

[tool.ruff]
target-version = "py311"

[tool.mypy]
python_version = "3.11"
""",
        encoding="utf-8",
    )
    (tmp_path / "release").mkdir()
    supply_chain_path = tmp_path / SUPPLY_CHAIN_LOCK_PATH
    supply_chain_path.parent.mkdir(parents=True, exist_ok=True)
    supply_chain_path.write_text(
        json.dumps(
            {
                "schema": "lyraflockSupplyChainLock/v4",
                "container_images": _container_images(),
                "source_tools": {key: "2.3.4" for key in deployment_source_tool_bindings_by_key()},
                "deployment_tools": {
                    "buildx_version": "0.35.0",
                    "buildx_linux_amd64_sha256": "e" * 64,
                    "buildkit_image": "moby/buildkit:v0.30.0@sha256:" + "f" * 64,
                },
                "native_tools": {},
                "dataset_snapshots": {},
                "signature_databases": {},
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
                    "actions/checkout": "1" * 40,
                    "actions/setup-node": "2" * 40,
                    "actions/setup-python": "3" * 40,
                },
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "deploy/backend.Dockerfile").write_text(
        _backend_dockerfile(),
        encoding="utf-8",
    )
    (tmp_path / "deploy/gateway.Dockerfile").write_text(
        _gateway_dockerfile(),
        encoding="utf-8",
    )
    for role in ("backend", "gateway"):
        spec = deployment_image_specs_by_role()[role]
        (tmp_path / spec.dockerignore).write_text(
            (REPOSITORY_ROOT / spec.dockerignore).read_text(encoding="utf-8"),
            encoding="utf-8",
        )
    for directory in ("src", "scripts"):
        (tmp_path / directory).mkdir(exist_ok=True)
    (tmp_path / "scripts/assets").mkdir()
    shutil.copyfile(REPOSITORY_ROOT / "scripts/assets/catalog.toml", tmp_path / "scripts/assets/catalog.toml")
    (tmp_path / "deploy/gateway").mkdir()
    for relative in (
        "PACKAGE.md",
        "LICENSE",
        "uv.lock",
        "start.py",
        "deploy/backend-runtime-modules.json",
        "deploy/install_system_packages.py",
        "deploy/system-packages.lock.json",
        "deploy/operations-runtime-modules.json",
        "deploy/runtime-policy.json",
        "deploy/Caddyfile",
        "deploy/gateway-entrypoint.sh",
        "deploy/gateway/go.mod",
        "deploy/gateway/go.sum",
    ):
        (tmp_path / relative).write_text("fixture\n", encoding="utf-8")

    frontend_root = tmp_path / "frontend"
    frontend_root.mkdir(parents=True)
    for name, value in (
        ("package.json", {"name": "lyraflock-workbench"}),
        ("package-lock.json", {"name": "lyraflock-workbench", "packages": {"": {"name": "lyraflock-workbench"}}}),
    ):
        (frontend_root / name).write_text(json.dumps(value), encoding="utf-8")
    outputs = build_toolchain_outputs(_identity(), tmp_path)

    assert frozenset(outputs) == TOOLCHAIN_OUTPUT_PATHS
    assert outputs[PYTHON_VERSION_PATH] == "3.13.4\n"


def test_python_container_uses_locked_toolchains_and_isolated_role_targets() -> None:
    """供应链版本、公共 runtime base 与 sibling 角色是需要保留的稳定不变量。"""

    valid = _backend_dockerfile()
    images = _container_images()
    validate_python_container_toolchain(valid, _identity(), images)
    reordered = valid.replace(
        "uv export --locked --no-dev --no-default-groups",
        "uv export --no-default-groups --locked --no-dev",
        1,
    )
    assert reordered != valid
    validate_python_container_toolchain(reordered, _identity(), images)
    bindings = deployment_external_image_bindings_by_key()
    python_key = next(key for key, binding in bindings.items() if binding.toolchain_version_field == "python")
    uv_key = next(key for key, binding in bindings.items() if binding.toolchain_version_field == "uv")

    invalid = dict(images)
    invalid[python_key] = invalid[python_key].replace(
        ":3.13.4-",
        ":3.13.5-",
    )
    with pytest.raises(ValueError, match="工具链版本不一致"):
        validate_python_container_toolchain(valid, _identity(), invalid)

    wrong_uv = dict(images)
    wrong_uv[uv_key] = wrong_uv[uv_key].replace(
        ":1.2.3-",
        ":1.2.4-",
    )
    with pytest.raises(ValueError, match="工具链版本不一致"):
        validate_python_container_toolchain(valid, _identity(), wrong_uv)

    unpinned = dict(images)
    unpinned[uv_key] = unpinned[uv_key].split("@", 1)[0]
    with pytest.raises(ValueError, match="工具链版本不一致"):
        validate_python_container_toolchain(valid, _identity(), unpinned)

    split_runtime = valid.replace(
        "FROM patched-python AS runtime-base",
        "FROM scratch AS runtime-base",
    )
    with pytest.raises(ValueError):
        validate_python_container_toolchain(
            split_runtime,
            _identity(),
            images,
        )

    image_specs = deployment_image_specs_by_role()
    backend_target = image_specs["backend"].build_target
    operations_target = image_specs["operations"].build_target
    inherited_role_layer = valid.replace(
        f"FROM runtime-base AS {operations_target}",
        f"FROM {backend_target} AS {operations_target}",
    )
    with pytest.raises(ValueError):
        validate_python_container_toolchain(
            inherited_role_layer,
            _identity(),
            images,
        )


@pytest.mark.parametrize(("old", "new"), (
    ("source=system,target=/system-input", "source=system,target=/system-input,rw"),
    ("--profile alpine", "--profile debian"),
    ("FROM patched-python AS runtime-base", "FROM python-base AS runtime-base"),
    ("/system-input --profile alpine", "/system-input --profile alpine --online"),
))
def test_system_package_stage_rejects_input_and_runtime_bypass(old: str, new: str) -> None:
    """系统包只读输入、发行版及所有角色共同升级路径不可被配方绕过。"""
    original = _backend_dockerfile()
    mutated = original.replace(old, new, 1)
    assert mutated != original
    with pytest.raises(ValueError):
        validate_python_container_toolchain(mutated, _identity(), _container_images())


@pytest.mark.parametrize("role", ("backend", "gateway"))
def test_container_toolchain_rejects_unregistered_dockerignore_exception(
    role: str,
) -> None:
    """default-deny sidecar 不能加入 Dockerfile 未消费的正向例外。"""

    spec = deployment_image_specs_by_role()[role]
    dockerignore = (REPOSITORY_ROOT / spec.dockerignore).read_text(encoding="utf-8")
    mutated = dockerignore + "\n!unregistered-secret/\n"
    if role == "backend":
        with pytest.raises(ValueError, match="sidecar ignore"):
            _validate_python_container_toolchain(
                _backend_dockerfile(),
                _identity(),
                _container_images(),
                project_source_root="src",
                project_readme_path="PACKAGE.md",
                dockerignore_text=mutated,
                repository_root=REPOSITORY_ROOT,
            )
    else:
        with pytest.raises(ValueError, match="sidecar ignore"):
            _validate_gateway_container_toolchain(
                _gateway_dockerfile(),
                _identity(),
                _container_images(),
                dockerignore_text=mutated,
                repository_root=REPOSITORY_ROOT,
            )


def test_python_builder_rejects_free_run_before_stager() -> None:
    """Python builder 除无 source 覆盖的锁定依赖/项目安装和 stager 外不接受自由 RUN。"""

    valid = _backend_dockerfile()
    mutated = valid.replace(
        "RUN --network=none uv export",
        "RUN --network=none touch /app/.venv/lib/site-packages/sitecustomize.py && uv export",
        1,
    )
    assert mutated != valid
    with pytest.raises(ValueError):
        validate_python_container_toolchain(mutated, _identity(), _container_images())


@pytest.mark.parametrize(
    ("needle", "replacement"),
    (
        ("checked-hash /app/.venv/lib", "unchecked-hash /app/.venv/lib"),
        ("checked-hash /usr/local/lib", "checked-hash /app"),
        ("checked-hash /usr/local/lib", "checked-hash /usr/local/lib && touch /tmp/injected"),
    ),
    ids=("unchecked-dependencies", "project-bytecode", "additional-command"),
)
def test_python_bytecode_compilation_preserves_runtime_source_boundary(
    needle: str,
    replacement: str,
) -> None:
    """构建预编译不得绕过源码哈希校验、覆盖项目闭集或附加任意命令。"""

    valid = _backend_dockerfile()
    mutated = valid.replace(needle, replacement, 1)
    assert mutated != valid
    with pytest.raises(ValueError):
        validate_python_container_toolchain(mutated, _identity(), _container_images())


@pytest.mark.parametrize(
    ("needle", "replacement"),
    (
        (
            "ENV UV_LINK_MODE=copy",
            "ENV UV_LINK_MODE=copy\nENV UV_NO_SYNC=1",
        ),
        (
            "COPY src ./src",
            "COPY src ./src\n" "COPY start.py /app/.venv/lib/python3.12/site-packages/sitecustomize.py",
        ),
        (
            "COPY --from=uv-binary /uv /uvx /bin/",
            "COPY --from=uv-binary /uv /uvx /bin/\n"
            "COPY --from=uv-binary /uv /app/.venv/lib/python3.12/site-packages/sitecustomize.py",
        ),
        (
            "COPY --from=backend-dependencies / /build-input/",
            "COPY --from=unregistered-dependencies / /build-input/",
        ),
        (
            "COPY --from=backend-dependencies / /build-input/",
            "COPY --from=backend-dependencies / /app/.venv/",
        ),
        (
            "COPY --from=backend-dependencies / /build-input/",
            "COPY --from=backend-dependencies / /build-input/\n" "COPY --from=backend-dependencies / /build-input/",
        ),
        (
            "FROM patched-python AS runtime-base",
            "FROM patched-python AS runtime-base\nCOPY --from=backend-dependencies / /build-input/",
        ),
        (
            "FROM patched-python AS builder",
            "FROM python-base AS backend-dependencies\nFROM patched-python AS builder",
        ),
    ),
    ids=(
        "build-env",
        "context-sitecustomize",
        "internal-sitecustomize",
        "unknown-context",
        "context-destination",
        "duplicate-context",
        "runtime-context",
        "shadow-context",
    ),
)
def test_python_builder_rejects_build_environment_and_copy_injection(
    needle: str,
    replacement: str,
) -> None:
    """构建 ENV 与 COPY 的 source/destination/from 必须服从中央最小闭包。"""

    valid = _backend_dockerfile()
    mutated = valid.replace(needle, replacement, 1)
    assert mutated != valid
    with pytest.raises(ValueError):
        validate_python_container_toolchain(mutated, _identity(), _container_images())


@pytest.mark.parametrize(
    ("needle", "replacement"),
    (
        (
            "--no-emit-project",
            "--all-packages",
        ),
        (
            "--extra=knowledge-base-import-build",
            "",
        ),
        (
            "--extra=knowledge-base-import-build",
            "--extra=knowledge-base-import-build --extra=knowledge-base-import-build",
        ),
        (
            "--no-deps --no-sources",
            "--no-deps --no-sources --editable",
        ),
        (
            "uv export --locked",
            "uv export --frozen",
        ),
        (
            "--no-default-groups --no-sources",
            "--no-default-groups",
        ),
        (
            "--no-deps --no-sources",
            "--no-deps",
        ),
        (
            "--require-hashes",
            "--strict",
        ),
        (
            "--only-binary :all:",
            "--only-binary requests",
        ),
        (
            "uv venv --offline --no-python-downloads",
            "uv venv --offline --python 3.12",
        ),
        (
            "--find-links /build-input/wheels",
            "--find-links https://packages.example/wheels",
        ),
        (
            "--no-default-groups",
            "--no-default-groups --no-default-groups",
        ),
        (
            "--no-index --no-deps",
            "--no-deps",
        ),
    ),
    ids=(
        "dependency-only",
        "query-tokenizer-required",
        "query-dependencies-exact",
        "non-editable-project",
        "locked-dependencies",
        "ignore-sources-dependencies",
        "ignore-sources-project",
        "hashes-required",
        "binary-only",
        "no-python-download",
        "original-wheel-root",
        "duplicate-option",
        "no-project-index",
    ),
)
def test_python_builder_requires_managed_dependency_and_project_install_phases(
    needle: str,
    replacement: str,
) -> None:
    """离线原 hash 依赖与无 source 覆盖的非 editable 安装不能被选项替换绕开。"""

    valid = _backend_dockerfile()
    mutated = valid.replace(needle, replacement, 1)
    assert mutated != valid
    with pytest.raises(ValueError, match="受管离线"):
        validate_python_container_toolchain(mutated, _identity(), _container_images())


@pytest.mark.parametrize(
    "command", ("uv export", "uv pip install", "python -m scripts.operations", "python -m app.filesystem")
)
def test_python_build_runs_require_explicit_network_none(command: str) -> None:
    """依赖、项目、源码裁剪和末端验证各自的实际 RUN 均不可失去断网边界。

    参数:
        command（str）表示本节点将移除断网声明的现有阶段命令前缀。
    """
    valid = _backend_dockerfile()
    mutated = valid.replace(f"RUN --network=none {command}", f"RUN {command}", 1)
    assert mutated != valid
    with pytest.raises(ValueError, match="--network=none"):
        validate_python_container_toolchain(mutated, _identity(), _container_images())


@pytest.mark.parametrize(
    ("needle", "replacement"),
    (
        (
            "FROM ${PYTHON_BASE_IMAGE} AS python-base",
            "FROM ${PYTHON_BASE_IMAGE} AS python-base\nRUN touch /usr/local/bin/python",
        ),
        (
            "FROM ${UV_BASE_IMAGE} AS uv-binary",
            "FROM ${UV_BASE_IMAGE} AS uv-binary\nCOPY uv /uv",
        ),
        (
            "FROM ${PYTHON_BASE_IMAGE} AS python-base",
            "FROM '${PYTHON_BASE_IMAGE}' AS python-base",
        ),
    ),
    ids=(
        "python-relay-run",
        "uv-relay-copy",
        "from-single-quote",
    ),
)
def test_python_stage_graph_and_variable_expansion_semantics_are_exact(
    needle: str,
    replacement: str,
) -> None:
    """外部 relay、FROM option 与被转义变量不能进入受信构建 DAG。"""

    valid = _backend_dockerfile()
    mutated = valid.replace(needle, replacement, 1)
    assert mutated != valid
    with pytest.raises(ValueError):
        validate_python_container_toolchain(mutated, _identity(), _container_images())


def test_python_stage_graph_rejects_base_swap_and_dead_stage() -> None:
    """外部镜像职责不能互换，登记 target 的完整 DAG 之外不能藏死 stage。"""

    valid = _backend_dockerfile()
    swapped = (
        valid.replace("${PYTHON_BASE_IMAGE}", "${BASE_PLACEHOLDER}", 1)
        .replace("${UV_BASE_IMAGE}", "${PYTHON_BASE_IMAGE}", 1)
        .replace("${BASE_PLACEHOLDER}", "${UV_BASE_IMAGE}", 1)
    )
    dead_stage = f"{valid}\nFROM scratch AS unused-dead-stage\n"
    for mutated in (swapped, dead_stage):
        with pytest.raises(ValueError):
            validate_python_container_toolchain(
                mutated,
                _identity(),
                _container_images(),
            )


def test_external_image_argument_order_is_not_a_recipe_contract() -> None:
    """互不依赖的全局镜像 ARG 可重排，实际 FROM DAG 仍保持精确绑定。"""

    valid = _backend_dockerfile()
    reordered = valid.replace(
        "ARG PYTHON_BASE_IMAGE\nARG UV_BASE_IMAGE",
        "ARG UV_BASE_IMAGE\nARG PYTHON_BASE_IMAGE",
        1,
    )
    assert reordered != valid
    validate_python_container_toolchain(reordered, _identity(), _container_images())


def test_independent_role_stage_order_is_not_a_recipe_contract() -> None:
    """同一 runtime-base 的 sibling 角色可重排，依赖 DAG 与目标闭包保持不变。"""

    valid = _backend_dockerfile()
    backend_marker = "FROM runtime-base AS backend-runtime"
    operations_marker = "FROM runtime-base AS operations-runtime"
    prefix, backend_and_operations = valid.split(backend_marker, 1)
    backend_body, operations_body = backend_and_operations.split(operations_marker, 1)
    reordered = f"{prefix}{operations_marker}{operations_body.rstrip()}\n\n" f"{backend_marker}{backend_body}"
    validate_python_container_toolchain(reordered, _identity(), _container_images())


def test_final_targets_keep_central_user_and_entry_ownership() -> None:
    """静态配方只闭合有效 USER 与 image/Compose 的入口所有权。"""

    backend = _backend_dockerfile()
    wrong_user = backend.replace("USER 10001:10001", "USER 0:0", 1)
    missing_offline_command = backend.replace(
        'CMD ["-m", "scripts.operations.runtime.config_preflight", "--help"]\n',
        "",
        1,
    )
    for mutated in (wrong_user, missing_offline_command):
        assert mutated != backend
        with pytest.raises(ValueError):
            validate_python_container_toolchain(
                mutated,
                _identity(),
                _container_images(),
            )

    gateway = _gateway_dockerfile()
    with pytest.raises(ValueError, match="Compose 角色"):
        validate_gateway_container_toolchain(
            f'{gateway}\nENTRYPOINT ["sh"]\n',
            _identity(),
            _container_images(),
        )


def test_runtime_stager_rejects_crossed_contract_and_output_projection() -> None:
    """合同与输出根必须保持角色一一对应，不能因集合比较而接受交叉投影。"""

    valid = _backend_dockerfile()
    mutated = valid.replace(
        "--output /app/backend-runtime-source",
        "--output /app/operations-runtime-source",
        1,
    )
    assert mutated != valid
    with pytest.raises(ValueError, match="逐角色|输出根"):
        validate_python_container_toolchain(mutated, _identity(), _container_images())


@pytest.mark.parametrize(
    "suffix",
    (
        "#tampered && cp -R /app/scripts /app/backend-runtime-source",
        " # trailing-comment",
    ),
    ids=("word-hash-tail", "whitespace-comment"),
)
def test_runtime_stager_rejects_hash_comment_bypasses(suffix: str) -> None:
    """受管 RUN 保留 ``#`` 全 token，不能让 Docker shell 执行校验器忽略的尾命令。"""

    valid = _backend_dockerfile()
    stager_start = valid.index("RUN --network=none python -m scripts.operations.runtime.backend_runtime_source")
    stager_end = valid.index("\n\nFROM patched-python AS runtime-base", stager_start)
    stager_block = valid[stager_start:stager_end]
    if suffix.startswith("#"):
        mutated_block = stager_block.replace(
            "/app/backend-runtime-source",
            f"/app/backend-runtime-source{suffix}",
            1,
        )
    else:
        mutated_block = f"{stager_block}{suffix}"
    with pytest.raises(ValueError):
        validate_python_container_toolchain(
            valid.replace(stager_block, mutated_block),
            _identity(),
            _container_images(),
        )


def test_backend_verifier_consumes_its_own_stager_manifest() -> None:
    """角色 verifier 必须消费由同一角色 stager COPY 得到的 manifest。"""

    valid = _backend_dockerfile()
    verifier = next(
        line
        for line in valid.splitlines()
        if line.startswith("RUN --network=none python -m app.filesystem.runtime_source_verifier")
    )
    replacement = verifier.replace(
        "/tmp/backend-runtime-source-manifest.json",
        "/tmp/operations-runtime-source-manifest.json",
    )
    assert replacement != verifier
    with pytest.raises(ValueError):
        validate_python_container_toolchain(
            valid.replace(verifier, replacement, 1),
            _identity(),
            _container_images(),
        )


def test_runtime_verifier_rejects_commands_after_manifest_cleanup() -> None:
    """构建期 verifier 后不得追加可篡改已验角色源码的第三段命令。"""

    valid = _backend_dockerfile()
    needle = "&& rm -f /tmp/backend-runtime-source-manifest.json"
    mutated = valid.replace(
        needle,
        needle + " && printf tampered > /app/scripts/__init__.py",
        1,
    )
    assert mutated != valid
    with pytest.raises(ValueError, match="verifier"):
        validate_python_container_toolchain(mutated, _identity(), _container_images())


def test_python_runtime_closes_nested_chmod_copy_parent_mode() -> None:
    """嵌套文件必须用 symbolic mode，不能把八进制叶 mode 投影给缺失父目录。"""

    valid = _backend_dockerfile()
    mutated = valid.replace(
        "--chmod=u=rw,go=r deploy/runtime-policy.json",
        "--chmod=0644 deploy/runtime-policy.json",
        1,
    )
    assert mutated != valid
    with pytest.raises(ValueError, match="COPY"):
        validate_python_container_toolchain(mutated, _identity(), _container_images())
    assert "--chmod=0644 start.py /app/start.py" in valid


def test_python_final_target_rejects_reused_source_copy_and_extra_environment() -> None:
    """已授权 context source 不能换目标注入，离线 ENV 也不能扩张。"""

    valid = _backend_dockerfile()
    mutations = (
        valid.replace(
            "COPY --chown=10001:10001 --chmod=0644 start.py /app/start.py",
            "COPY --chown=10001:10001 --chmod=0644 start.py /app/start.py\n"
            "COPY --chown=10001:10001 start.py /app/scripts/__init__.py",
            1,
        ),
        valid.replace(
            'ENV PYTHONUNBUFFERED=1\nENV PATH="/app/.venv/bin:/usr/local/sbin',
            "ENV PYTHONUNBUFFERED=1\nENV UV_NO_SYNC=1\n" 'ENV PATH="/app/.venv/bin:/usr/local/sbin',
            1,
        ),
    )
    for mutated in mutations:
        assert mutated != valid
        with pytest.raises(ValueError):
            validate_python_container_toolchain(
                mutated,
                _identity(),
                _container_images(),
            )


def test_gateway_go_image_uses_manifest_toolchain_without_rewriting_supply_chain_pin() -> None:
    """Go 构建镜像保留发行标签和 digest，但三段版本必须服从发布清单。"""

    valid = _gateway_dockerfile()
    images = _container_images()
    validate_gateway_container_toolchain(valid, _identity(), images)

    context_mount_bypass = valid + "RUN --mount=type=bind,target=/source true\n"
    with pytest.raises(ValueError):
        validate_gateway_container_toolchain(context_mount_bypass, _identity(), images)

    add_bypass = valid + "ADD https://downloads.example/tool /usr/local/bin/tool\n"
    with pytest.raises(ValueError, match="不得使用 ADD"):
        validate_gateway_container_toolchain(add_bypass, _identity(), images)

    go_key = next(
        key
        for key, binding in deployment_external_image_bindings_by_key().items()
        if binding.toolchain_version_field == "go"
    )

    wrong_go = dict(images)
    wrong_go[go_key] = wrong_go[go_key].replace(
        ":1.24.3-",
        ":1.24.4-",
    )
    with pytest.raises(ValueError, match="工具链版本不一致"):
        validate_gateway_container_toolchain(
            valid,
            _identity(),
            wrong_go,
        )
    unpinned = dict(images)
    unpinned[go_key] = unpinned[go_key].split("@", 1)[0]
    with pytest.raises(ValueError, match="工具链版本不一致"):
        validate_gateway_container_toolchain(
            valid,
            _identity(),
            unpinned,
        )


def test_shell_control_lexer_allows_punctuation_inside_an_ordinary_argument() -> None:
    """普通引号参数中的标点不属于受管 AND-IF，不应触发控制符误报。"""

    instruction = parse_dockerfile_instructions("FROM scratch AS sample\nRUN printf '%s' 'ordinary;a&&b|c'\n")[-1]

    assert dockerfile_run_tokens(instruction) == (
        "printf",
        "%s",
        "ordinary;a&&b|c",
    )


def test_repeated_run_checks_reuse_lexing_without_reusing_quoted_operator_semantics() -> None:
    """多层 RUN 检查只分词一次；相同 token 的引用/转义控制符仍按原文拒绝。"""
    command = "printf '%s' lexical_reuse_marker && true # retained"
    with patch("scripts.release.supply_chain.shlex.split", wraps=shlex.split) as lexer:
        instruction = parse_dockerfile_instructions(f"FROM scratch AS lexical_reuse\nRUN {command}\n")[-1]
        expected = ("printf", "%s", "lexical_reuse_marker", "&&", "true", "#", "retained")
        assert dockerfile_run_tokens(instruction) == expected
        assert dockerfile_run_tokens(instruction) == expected
        assert sum(call.args[0] == command for call in lexer.call_args_list) == 1
        for operator in ('"&&"', r"\&\&"):
            quoted = parse_dockerfile_instructions(
                f"FROM scratch AS lexical_reuse\nRUN {command.replace('&&', operator)}\n",
            )[-1]
            assert quoted.tokens == expected
            with pytest.raises(ValueError, match="未引用、未转义"):
                dockerfile_run_tokens(quoted)
        assert dockerfile_run_tokens(instruction) == expected


@pytest.mark.parametrize(
    ("needle", "replacement"),
    (
        (
            "FROM ${GO_BUILDER_IMAGE} AS caddy-build",
            "FROM ${GO_BUILDER_IMAGE} AS caddy-build\nCOPY deploy/Caddyfile /go/bin/caddy",
        ),
        (
            "\n\nFROM ${GATEWAY_RUNTIME_IMAGE} AS gateway-runtime",
            "\nRUN printf replaced > /go/bin/caddy\n\n" "FROM ${GATEWAY_RUNTIME_IMAGE} AS gateway-runtime",
        ),
        (
            "--mount=type=bind,from=source-dependencies,target=/source-input",
            "--mount=type=bind,from=source-dependencies,target=/source-input,rw",
        ),
        (
            "go build -mod=readonly -o /go/bin/caddy .",
            "go install -mod=readonly github.com/caddyserver/caddy/v2/cmd/caddy",
        ),
    ),
    ids=(
        "builder-copy",
        "post-build-overwrite",
        "writable-source-cache",
        "main-module-loses-runtime-version",
    ),
)
def test_gateway_build_stage_accepts_only_the_locked_source_tool_run(
    needle: str,
    replacement: str,
) -> None:
    """Caddy 构建只接受锁定来源，并保留运行时可识别的依赖版本。"""

    valid = _gateway_dockerfile()
    mutated = valid.replace(needle, replacement, 1)
    assert mutated != valid
    with pytest.raises(ValueError):
        validate_gateway_container_toolchain(mutated, _identity(), _container_images())


@pytest.mark.parametrize(
    ("needle", "replacement"),
    (
        (
            "ENV GOTOOLCHAIN=local",
            "ENV GOTOOLCHAIN=local\nENV GONOSUMDB=*",
        ),
        (
            "ENV GOTOOLCHAIN=local",
            "ENV GOTOOLCHAIN=local\nENV GOPRIVATE=*",
        ),
        (
            "COPY --chown=10001:10001 --chmod=u=rw,go=r deploy/Caddyfile /etc/caddy/Caddyfile",
            "COPY --chown=10001:10001 --chmod=u=rw,go=r deploy/Caddyfile /etc/caddy/Caddyfile\n"
            "COPY deploy/Caddyfile /usr/local/bin/gateway-entrypoint.sh",
        ),
    ),
    ids=("go-checksum-bypass", "private-module-bypass", "runtime-copy-injection"),
)
def test_gateway_rejects_build_trust_and_runtime_copy_expansion(
    needle: str,
    replacement: str,
) -> None:
    """Gateway 构建信任环境与 final 文件面必须保持精确闭包。"""

    valid = _gateway_dockerfile()
    mutated = valid.replace(needle, replacement, 1)
    assert mutated != valid
    with pytest.raises(ValueError):
        validate_gateway_container_toolchain(mutated, _identity(), _container_images())


@pytest.mark.parametrize(
    ("symbolic_mode", "octal_mode"),
    (
        ("u=rw,go=r deploy/Caddyfile", "0644 deploy/Caddyfile"),
        ("u=rwx,go=rx deploy/gateway-entrypoint.sh", "0755 deploy/gateway-entrypoint.sh"),
    ),
    ids=("configuration-parent", "entrypoint-parent"),
)
def test_gateway_nested_context_files_require_symbolic_mode(
    symbolic_mode: str,
    octal_mode: str,
) -> None:
    """Gateway 缺失父目录必须由 frontend 以目录 mode 建立，而非继承叶文件 mode。"""

    valid = _gateway_dockerfile()
    mutated = valid.replace(f"--chmod={symbolic_mode}", f"--chmod={octal_mode}", 1)
    assert mutated != valid
    with pytest.raises(ValueError, match="COPY"):
        validate_gateway_container_toolchain(mutated, _identity(), _container_images())


def test_gateway_stage_graph_rejects_external_base_swap_and_dead_stage() -> None:
    """Go builder/runtime ARG 不能互换，完整 DAG 之外不允许未消费 stage。"""

    valid = _gateway_dockerfile()
    swapped = (
        valid.replace("${GO_BUILDER_IMAGE}", "${BASE_PLACEHOLDER}", 1)
        .replace("${GATEWAY_RUNTIME_IMAGE}", "${GO_BUILDER_IMAGE}", 1)
        .replace("${BASE_PLACEHOLDER}", "${GATEWAY_RUNTIME_IMAGE}", 1)
    )
    for mutated in (swapped, f"{valid}\nFROM scratch AS unused-dead-stage\n"):
        with pytest.raises(ValueError):
            validate_gateway_container_toolchain(
                mutated,
                _identity(),
                _container_images(),
            )


def test_frontend_schema_compiler_is_directly_locked() -> None:
    """工作台接口生成器版本由前端清单和锁文件共同确定。"""
    package = json.loads((REPOSITORY_ROOT / "frontend/package.json").read_text(encoding="utf-8"))
    lock = json.loads((REPOSITORY_ROOT / "frontend/package-lock.json").read_text(encoding="utf-8"))
    dependency = "openapi-typescript"
    version = package["devDependencies"][dependency]
    assert version == lock["packages"][""]["devDependencies"][dependency]
    assert version == lock["packages"][f"node_modules/{dependency}"]["version"]


def test_ci_asset_preparation_selects_catalog_and_admission_stays_offline() -> None:
    """缓存精确命中时跳过补件，两项作业都用选定模块执行离线验证。"""
    workflow = yaml.safe_load((REPOSITORY_ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    jobs = workflow["jobs"]
    catalog = read_catalog(REPOSITORY_ROOT)["modules"]
    assert jobs["admission-reports"]["needs"] == "validate"

    for name in ("validate", "runtime-image-candidate"):
        job = jobs[name]
        steps = job["steps"]
        modules = json.loads(job["env"]["ASSET_MODULES"])
        assert modules and len(modules) == len(set(modules)) and set(modules) <= catalog.keys()
        identity, = (step for step in steps if step.get("id") == "validation_asset_cache_identity")
        restore, = (step for step in steps if step.get("uses", "").startswith("actions/cache/restore@"))
        save, = (step for step in steps if step.get("uses", "").startswith("actions/cache/save@"))
        prepare, = (step for step in steps if "--allow-download" in step.get("run", ""))
        execute, = (step for step in steps if "'exec' @assetArguments" in step.get("run", "")
                    or "scripts.assets exec" in step.get("run", ""))

        assert "'prepare' @assetArguments" in prepare["run"]
        assert prepare["if"] == save["if"] == f"steps.{restore['id']}.outputs.cache-hit != 'true'"
        assert "if" not in execute and "--allow-download" not in execute["run"]
        key = "${{ steps." + identity["id"] + ".outputs.key }}"
        assert restore["with"]["key"] == save["with"]["key"] == key
        assert restore["with"]["path"] == save["with"]["path"] == "${{ runner.temp }}/lyraflock-offline-assets"
        prefix = restore["with"]["restore-keys"]
        assert prefix and f"key={prefix}" in identity["run"]
        positions = [steps.index(step) for step in (identity, restore, prepare, save, execute)]
        assert positions == sorted(positions)

        binding, = (step for step in steps if "ASSET_BOOTSTRAP_PYTHON=" in step.get("run", ""))
        assert steps.index(binding) < steps.index(identity)
        if name == "validate":
            assert 'bootstrap_python="/usr/bin/python3"' in binding["run"]
            assert "ASSET_BOOTSTRAP_PYTHON=$bootstrap_python" in binding["run"]
        else:
            setup, = (step for step in steps if step.get("uses", "").startswith("actions/setup-python@"))
            assert steps.index(setup) < steps.index(binding)
            assert "ASSET_BOOTSTRAP_PYTHON=${{ steps." + setup["id"] + ".outputs.python-path }}" in binding["run"]
        for step in (identity, prepare):
            assert "$env:ASSET_BOOTSTRAP_PYTHON -I -S -B" in step["run"]
            assert "scripts.assets" in step["run"]


@pytest.mark.parametrize("job_name", ("validate", "runtime-image-candidate"))
def test_ci_asset_bootstrap_cache_identity_uses_only_stdlib_import_path(job_name: str) -> None:
    """各验证作业在隔离且禁用 site 的解释器中仍能计算所选真实模块缓存身份。"""

    workflow = yaml.safe_load((REPOSITORY_ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    modules = json.loads(workflow["jobs"][job_name]["env"]["ASSET_MODULES"])
    module_arguments = tuple(
        argument
        for module in modules
        for argument in ("--module", module)
    )
    bootstrap = (
        "import runpy,sys;"
        "root=sys.argv.pop(1);"
        "sys.path.insert(0,root);"
        'runpy.run_module("scripts.assets",run_name="__main__")'
    )
    completed = subprocess.run(
        (
            sys.executable,
            "-I",
            "-S",
            "-B",
            "-c",
            bootstrap,
            str(REPOSITORY_ROOT),
            "cache-key",
            # 被核验的作业运行于 Linux；Windows 本地测试不能替换作业目标平台。
            "--platform",
            "linux/amd64",
            *module_arguments,
        ),
        cwd=REPOSITORY_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=10,
    )

    assert completed.returncode == 0, completed.stderr
    result = json.loads(completed.stdout)
    assert result["schema"] == "lyraflockAssetCacheIdentity/v1"
    assert re.fullmatch(r"[0-9a-f]{64}", result["cache_key"]) is not None

def test_dynamic_toolchain_exports_use_validated_dataclass_fields() -> None:
    """JSON 导出完整保留已验证的工具链字段及版本。"""

    identity = _identity()
    expected = {
        "python": "3.13.4",
        "go": "1.24.3",
        "node": "26.1.2",
        "npm": "12.3.4",
        "uv": "1.2.3",
        "compose": "6.7.8",
    }

    assert json.loads(render_toolchain_versions_json(identity)) == expected


@pytest.mark.parametrize(
    "evidence_root", ["relative-evidence", str(REPOSITORY_ROOT)], ids=("relative", "repository-root"),
)
def test_local_validation_rejects_unsafe_evidence_root_before_tool_execution(
    evidence_root: str,
) -> None:
    """仓库内或非绝对证据路径必须在工具链与测试启动前失败关闭。"""

    completed = subprocess.run(
        [
            "pwsh",
            "-NoProfile",
            "-File",
            str(REPOSITORY_ROOT / "scripts/validate_local.ps1"),
            "-EvidenceRoot",
            evidence_root,
        ],
        cwd=REPOSITORY_ROOT,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=10,
    )

    assert completed.returncode != 0
    output = completed.stdout + completed.stderr
    assert "EvidenceRoot" in output
    assert "[执行]" not in output


@pytest.mark.parametrize(
    ("shadow_kind", "shadow_command"),
    (
        ("function", "function python { 'fake-python' }"),
        ("alias", "Set-Alias -Name python -Value Get-Location"),
    ),
)
def test_local_validation_python_admission_ignores_shell_function_and_alias_shadows(
    tmp_path: Path,
    shadow_kind: str,
    shadow_command: str,
) -> None:
    """Python 准入忽略函数和别名，只接受 PATH 中的应用程序。"""

    pwsh = shutil.which("pwsh")
    assert pwsh is not None
    evidence_root = tmp_path / "validation-evidence"
    child_environment = os.environ.copy()
    child_environment["PATH"] = ""
    validation_script = str(REPOSITORY_ROOT / "scripts/validate_local.ps1").replace("'", "''")
    evidence_argument = str(evidence_root).replace("'", "''")
    invocation_script = tmp_path / f"invoke-validation-{shadow_kind}.ps1"
    invocation_script.write_text(
        f"{shadow_command}\n& '{validation_script}' -EvidenceRoot '{evidence_argument}'\n",
        encoding="utf-8",
    )

    completed = subprocess.run(
        [
            pwsh,
            "-NoProfile",
            "-File",
            str(invocation_script),
        ],
        cwd=REPOSITORY_ROOT,
        env=child_environment,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=10,
    )

    assert completed.returncode != 0
    assert evidence_root.is_dir()
    assert not any(evidence_root.iterdir())
    assert "[证据]" in completed.stdout
    assert "本地准出需要资产执行环境中的 Python 标准库入口" in completed.stderr


def test_local_validation_creates_a_safe_explicit_evidence_root_before_tool_execution(
    tmp_path: Path,
) -> None:
    """合法的仓库外新目录先完成创建，且工具链不可用时不将其改写到仓库。"""

    pwsh = shutil.which("pwsh")
    assert pwsh is not None
    evidence_name = "validation-evidence"
    if os.name == "nt":
        # 在原创建行为用例中跨过 Win32 普通路径上限，不靠缩短临时路径掩盖失败。
        evidence_name += "x" * max(0, 260 - len(str(tmp_path)) - len(evidence_name))
    evidence_root = tmp_path / evidence_name
    child_environment = os.environ.copy()
    child_environment["PATH"] = ""

    completed = subprocess.run(
        [
            pwsh,
            "-NoProfile",
            "-File",
            str(REPOSITORY_ROOT / "scripts/validate_local.ps1"),
            "-EvidenceRoot",
            str(evidence_root),
        ],
        cwd=REPOSITORY_ROOT,
        env=child_environment,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=10,
    )

    assert completed.returncode != 0
    assert evidence_root.is_dir()
    assert not any(evidence_root.iterdir())
    assert "[证据]" in completed.stdout
    assert "本地准出需要资产执行环境中的 Python 标准库入口" in completed.stderr


def test_local_validation_python_admission_does_not_autoload_modules(
    tmp_path: Path,
) -> None:
    """Python 准入不导入仅导出同名 PowerShell 函数的模块。"""

    pwsh = shutil.which("pwsh")
    assert pwsh is not None
    evidence_root = tmp_path / "validation-evidence"
    module_root = tmp_path / "powershell-modules"
    module_directory = module_root / "python"
    module_directory.mkdir(parents=True)
    marker = tmp_path / "python-module-imported.txt"
    (module_directory / "python.psm1").write_text(
        "\n".join(
            (
                "[System.IO.File]::AppendAllText($env:PYTEST_PYTHON_MODULE_MARKER, 'imported')",
                "function python { 'fake-python' }",
                "Export-ModuleMember -Function python",
                "",
            )
        ),
        encoding="utf-8",
    )
    child_environment = os.environ.copy()
    child_environment["PATH"] = ""
    child_environment["PSModulePath"] = str(module_root)
    child_environment["PYTEST_PYTHON_MODULE_MARKER"] = str(marker)

    completed = subprocess.run(
        [
            pwsh,
            "-NoProfile",
            "-File",
            str(REPOSITORY_ROOT / "scripts/validate_local.ps1"),
            "-EvidenceRoot",
            str(evidence_root),
        ],
        cwd=REPOSITORY_ROOT,
        env=child_environment,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=10,
    )

    assert completed.returncode != 0
    assert evidence_root.is_dir()
    assert not any(evidence_root.iterdir())
    assert "[证据]" in completed.stdout
    assert "本地准出需要资产执行环境中的 Python 标准库入口" in completed.stderr
    assert not marker.exists()


@pytest.mark.parametrize(
    ("platform", "mutation", "reason"),
    (
        ("linux/amd64", None, None),
        ("windows/amd64", None, None),
        ("linux/amd64", "requires", "build_backend_requirement_mismatch"),
        ("linux/amd64", "wheel_version", "build_backend_wheel_mismatch"),
        ("linux/amd64", "wheel_platform", "platform_mismatch"),
    ),
)
def test_build_backend_assets_bind_original_requirement_and_target(
    tmp_path: Path,
    platform: str,
    mutation: str | None,
    reason: str | None,
) -> None:
    """构建后端读取原 build-system；缺失对应版本或跨平台 wheel 不能借通用工具组通过。

    参数:
        tmp_path（Path）表示只含四份原锁的小型测试仓库。
        platform（str）表示实际选择的安装平台。
        mutation（str | None）表示真实声明或 wheel 身份故障。
        reason（str | None）表示预期拒绝类别，空值代表合法选择。
    """
    for relative in (
        "pyproject.toml",
        "release/current.json",
        "release/supply-chain.lock.json",
        "scripts/assets/catalog.toml",
    ):
        target = tmp_path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((REPOSITORY_ROOT / relative).read_bytes())
    project_path = tmp_path / "pyproject.toml"
    lock_path = tmp_path / "release/supply-chain.lock.json"
    release = json.loads((tmp_path / "release/current.json").read_text(encoding="utf-8"))
    version = release["toolchain_versions"]["uv"]
    lock = json.loads(lock_path.read_text(encoding="utf-8"))
    archives = lock["tool_archives"]["uv-build"]["platforms"]
    if mutation == "requires":
        project_path.write_text(
            project_path.read_text(encoding="utf-8").replace(f"uv_build=={version}", "uv_build==0.0.0"),
            encoding="utf-8",
        )
    elif mutation == "wheel_version":
        archives[platform]["filename"] = archives[platform]["filename"].replace(version, "0.0.0")
    elif mutation == "wheel_platform":
        archives[platform] = archives["windows/amd64"]
    lock_path.write_text(json.dumps(lock), encoding="utf-8")
    catalog = read_catalog(tmp_path)
    if reason is not None:
        with pytest.raises(AssetPreparationError, match=reason):
            plan_groups(tmp_path, platform=platform, modules=["toolchain/uv-build"], catalog=catalog)
        return
    group, = plan_groups(tmp_path, platform=platform, modules=["toolchain/uv-build"], catalog=catalog)
    assert len(group.files) == 1 and group.files[0].digest == archives[platform]["sha256"]
    assert any(item.source_lock == "pyproject.toml" and item.selector == "build-system" for item in group.references)
    planned = {group.module: group}
    for module, declaration in catalog["modules"].items():
        if declaration["kind"] == "python" and platform in declaration.get("platforms", catalog["platforms"]):
            backends = [
                selected
                for selected in selected_module_matrix(tmp_path, [module], [platform], catalog=catalog)[platform]
                if catalog["modules"][selected]["kind"] == "build-backend"
            ]
            name, = backends
            if name not in planned:
                planned[name], = plan_groups(tmp_path, platform=platform, modules=[name], catalog=catalog)
            backend = planned[name]
            target_platform = python_target_platform(catalog, module, platform)
            compatible = _wheel_tag_rank(release["toolchain_versions"]["python"], platform, target_platform)
            assert any(tag in compatible for tag in parse_wheel_filename(backend.files[0].relative_path)[3])
