"""集中声明发布清单及其生成器完整或部分拥有的仓库相对路径。

这里保存路径、展示标题、生成区标记和所有权闭集，不导入具体生成器、文件发现或应用模块。生成器校验
实际输出与对应闭集完全相等；职责导航依据相同声明识别完整生成物。完整生成文件由所属生成器维护，
部分生成文件只有明确声明的字段或标记区由生成器改写。
"""

from __future__ import annotations

from pathlib import Path
from types import MappingProxyType
from typing import Final

from agent_contracts.deployment.python_runtime import RELEASE_IDENTITY_PATH
from agent_contracts.deployment.release import deployment_release_input_specs_by_digest_key
from agent_contracts.deployment.storage.descriptions import DATABASE_DESCRIPTION_RESOURCES

_DEPLOYMENT_RELEASE_INPUTS = deployment_release_input_specs_by_digest_key()
RELEASE_MANIFEST_PATH: Final[Path] = RELEASE_IDENTITY_PATH
RELEASE_IDENTITY_PYTHON_PATH: Final[Path] = Path("src/agent_contracts/release_identity.py")
EMBEDDING_PROFILE_PATH: Final[Path] = Path("src/knowledge_base/adapters/embedding-profile.json")
CONFIGURATION_REFERENCE_PATH: Final[Path] = Path("docs/governance/configuration_reference.md")
OPERATOR_CLI_COMMAND_REFERENCE_PATH: Final[Path] = Path("docs/governance/operator_cli/command-reference.md")
DATABASE_DESCRIPTION_INDEX_PATH: Final[Path] = Path("docs/database_descriptions/README.md")
DATABASE_DESCRIPTION_REFERENCE_PATHS: Final[frozenset[Path]] = frozenset(
    DATABASE_DESCRIPTION_INDEX_PATH.parent / (store + ".md")
    for store in DATABASE_DESCRIPTION_RESOURCES
)
DATABASE_DESCRIPTION_REFERENCE_MARKER: Final[str] = (
    "<!-- GENERATED: scripts.docs.sync_database_descriptions; DO NOT EDIT -->"
)
RUNTIME_CONFIGURATION_DEPLOYMENT_PATH: Final[Path] = Path(
    _DEPLOYMENT_RELEASE_INPUTS["runtime_configuration_deployment_digest"].relative_path
)
BUSINESS_WORKBENCH_OPENAPI_PATH: Final[Path] = Path("src/business_workbench/openapi.json")
BUSINESS_WORKBENCH_SCHEMA_TYPES_PATH: Final[Path] = Path(
    "frontend/src/api/schema.generated.ts"
)
BUSINESS_WORKBENCH_RUNTIME_CONTRACT_PATH: Final[Path] = Path(
    "frontend/src/api/contract.generated.ts"
)
GENERATED_CONTRACT_ROOT: Final[Path] = Path("contracts")

PYPROJECT_PATH: Final[Path] = Path("pyproject.toml")
BUSINESS_WORKBENCH_PACKAGE_PATH: Final[Path] = Path("frontend/package.json")
BUSINESS_WORKBENCH_PACKAGE_LOCK_PATH: Final[Path] = Path("frontend/package-lock.json")
PYTHON_VERSION_PATH: Final[Path] = Path(".python-version")

RELEASE_IDENTITY_MARKER: Final[str] = "由发布身份同步器生成，禁止手工修改"
CONFIGURATION_REFERENCE_MARKER: Final[str] = (
    "<!-- GENERATED: scripts.docs.sync_configuration_reference; DO NOT EDIT -->"
)
OPERATOR_CLI_COMMAND_REFERENCE_MARKER: Final[str] = (
    "<!-- GENERATED: scripts.docs.sync_operator_cli_reference; DO NOT EDIT -->"
)

TOOLCHAIN_FULLY_GENERATED_PATHS: Final[frozenset[Path]] = frozenset(
    {
        PYTHON_VERSION_PATH,
    }
)
TOOLCHAIN_PARTIALLY_GENERATED_PATHS: Final[frozenset[Path]] = frozenset(
    {
        PYPROJECT_PATH,
        BUSINESS_WORKBENCH_PACKAGE_PATH,
        BUSINESS_WORKBENCH_PACKAGE_LOCK_PATH,
    }
)
TOOLCHAIN_OUTPUT_PATHS: Final[frozenset[Path]] = TOOLCHAIN_FULLY_GENERATED_PATHS | TOOLCHAIN_PARTIALLY_GENERATED_PATHS

RELEASE_IDENTITY_FULLY_GENERATED_PATHS: Final[frozenset[Path]] = frozenset(
    {
        RELEASE_IDENTITY_PYTHON_PATH,
        *TOOLCHAIN_FULLY_GENERATED_PATHS,
    }
)
RELEASE_IDENTITY_PARTIALLY_GENERATED_PATHS: Final[frozenset[Path]] = frozenset(
    {
        *TOOLCHAIN_PARTIALLY_GENERATED_PATHS,
    }
)
RELEASE_IDENTITY_OUTPUT_PATHS: Final[frozenset[Path]] = (
    RELEASE_IDENTITY_FULLY_GENERATED_PATHS | RELEASE_IDENTITY_PARTIALLY_GENERATED_PATHS
)

FULLY_GENERATED_ARTIFACT_PATHS: Final[frozenset[Path]] = frozenset(
    {
        CONFIGURATION_REFERENCE_PATH,
        EMBEDDING_PROFILE_PATH,
        OPERATOR_CLI_COMMAND_REFERENCE_PATH,
        RUNTIME_CONFIGURATION_DEPLOYMENT_PATH,
        BUSINESS_WORKBENCH_OPENAPI_PATH,
        BUSINESS_WORKBENCH_SCHEMA_TYPES_PATH,
        BUSINESS_WORKBENCH_RUNTIME_CONTRACT_PATH,
        *DATABASE_DESCRIPTION_REFERENCE_PATHS,
        *RELEASE_IDENTITY_FULLY_GENERATED_PATHS,
    }
)
PARTIALLY_GENERATED_ARTIFACT_PATHS: Final[frozenset[Path]] = frozenset(
    {
        *RELEASE_IDENTITY_PARTIALLY_GENERATED_PATHS,
    }
)
GENERATED_DOCUMENT_PATHS: Final[frozenset[Path]] = frozenset(
    path for path in FULLY_GENERATED_ARTIFACT_PATHS if path.suffix.casefold() == ".md"
)
UV_LOCK_PATH: Final[Path] = Path("uv.lock")
DEPENDENCY_LOCK_PATHS: Final[frozenset[Path]] = frozenset(
    {
        BUSINESS_WORKBENCH_PACKAGE_LOCK_PATH,
        UV_LOCK_PATH,
        Path("deploy/gateway/go.mod"),
        Path("deploy/gateway/go.sum"),
    }
)
GENERATED_OWNERSHIP_MARKERS: Final[MappingProxyType[Path, str]] = MappingProxyType(
    {
        RELEASE_IDENTITY_PYTHON_PATH: RELEASE_IDENTITY_MARKER,
        CONFIGURATION_REFERENCE_PATH: CONFIGURATION_REFERENCE_MARKER,
        OPERATOR_CLI_COMMAND_REFERENCE_PATH: OPERATOR_CLI_COMMAND_REFERENCE_MARKER,
        **dict.fromkeys(DATABASE_DESCRIPTION_REFERENCE_PATHS, DATABASE_DESCRIPTION_REFERENCE_MARKER),
    }
)


def _is_safe_repository_relative_path(path: Path) -> bool:
    """判断生成物声明是否是安全的仓库相对路径。

    参数:
        path（Path）表示等待用作生成物身份键的路径。

    返回:
        bool: 路径非绝对、至少含一个分量且不含空分量或点段时为真。
    """

    return not path.is_absolute() and bool(path.parts) and all(part not in {"", ".", ".."} for part in path.parts)


def is_fully_generated_artifact_path(path: Path) -> bool:
    """判断路径是否由生成器完整拥有。

    参数:
        path（Path）表示仓库相对路径。

    返回:
        bool: 精确登记的完整输出或 ``contracts/`` 下的 JSON 契约返回真；手写说明与部分生成文件
        返回假。绝对路径、空路径和带点段的路径不会获得生成物身份。
    """

    if not _is_safe_repository_relative_path(path):
        return False
    return path in FULLY_GENERATED_ARTIFACT_PATHS or (
        path.suffix.casefold() == ".json" and path.is_relative_to(GENERATED_CONTRACT_ROOT)
    )


if (
    any(
        not _is_safe_repository_relative_path(path)
        for path in (
            FULLY_GENERATED_ARTIFACT_PATHS
            | PARTIALLY_GENERATED_ARTIFACT_PATHS
            | DEPENDENCY_LOCK_PATHS
            | {RELEASE_MANIFEST_PATH, GENERATED_CONTRACT_ROOT}
        )
    )
    or FULLY_GENERATED_ARTIFACT_PATHS & PARTIALLY_GENERATED_ARTIFACT_PATHS
    or RELEASE_IDENTITY_FULLY_GENERATED_PATHS & RELEASE_IDENTITY_PARTIALLY_GENERATED_PATHS
    or not frozenset(GENERATED_OWNERSHIP_MARKERS).issubset(FULLY_GENERATED_ARTIFACT_PATHS)
):
    raise RuntimeError("生成物完整、部分与所有权标记闭集互相矛盾")
