"""仓库根与本地运行产物路径的单一治理契约。

``REPOSITORY_ROOT`` 是已进入受支持 Python import 路径的仓库工具定位源码根的唯一真源；版本化发布面
路径在此集中登记，部署输入路径从发布输入合同派生。只有尚不能导入仓库模块的进程启动器可以先定位
自身所属根，并且只能修改当前子进程搜索路径；其后的 Python 模块必须消费本常量。本地运行产物
清单保存数据库、审计、备份或 Secret 的完整仓库相对路径；开发产物清单补充 IDE、
Import Linter 和 Recognition 验证目录。这些路径只属于本地工作区，不属于可交付源码。根级 Git ignore
清单额外登记根构建产物；所有条目都必须以仓库根锚定，任何同 basename 的嵌套路径都不是排除项。
Python import root、生命周期和交付方式由 ``pyproject.toml`` 的 ``tool.lyraflock.repository-layout`` 声明；
验证目标消费该布局真源，``.gitignore`` 与 Docker context 契约消费本模块的本地产物路径闭集。
"""

from pathlib import Path
from typing import Final

from agent_contracts.deployment.release import deployment_release_input_specs_by_digest_key
from agent_contracts.deployment.runtime_layout import (
    LOCAL_TOOL_ARTIFACT_PATH,
    RUNTIME_ROOT_SPECS,
)

REPOSITORY_ROOT: Final[Path] = Path(__file__).resolve().parents[2]
GITHUB_WORKFLOW_ROOT: Final[Path] = Path(".github/workflows")
_DEPLOYMENT_RELEASE_INPUTS: Final = deployment_release_input_specs_by_digest_key()
PUBLIC_SURFACE_POLICY_RELATIVE_PATH: Final[Path] = Path(
    _DEPLOYMENT_RELEASE_INPUTS["public_surface_policy_digest"].relative_path
)
PUBLIC_SURFACE_POLICY_PATH: Final[Path] = REPOSITORY_ROOT / PUBLIC_SURFACE_POLICY_RELATIVE_PATH
EDGE_RUNTIME_POLICY_PATH: Final[Path] = (
    REPOSITORY_ROOT / _DEPLOYMENT_RELEASE_INPUTS["runtime_policy_digest"].relative_path
)
RUNTIME_TOPOLOGY_PATH: Final[Path] = (
    REPOSITORY_ROOT / _DEPLOYMENT_RELEASE_INPUTS["runtime_topology_digest"].relative_path
)

_LOCAL_BOOTSTRAP_UV_PATH: Final[str] = ".bootstrap_uv"
_LOCAL_BOOTSTRAP_UV_STAGING_PATH: Final[str] = ".bootstrap_uv.partial"
_LOCAL_RUNTIME_PYTHON_PATH: Final[str] = ".runtime_python"
_LOCAL_VALIDATION_ARTIFACT_PATH: Final[str] = ".artifacts"
_LOCAL_DEVELOPMENT_ARTIFACT_PATHS: Final[frozenset[str]] = frozenset(
    {
        ".idea",
        ".import_linter_cache",
        LOCAL_TOOL_ARTIFACT_PATH,
    }
)
_LOCAL_RUNTIME_ARTIFACT_PATHS: Final[frozenset[str]] = frozenset(
    {
        ".ci-secrets",
        _LOCAL_VALIDATION_ARTIFACT_PATH,
        _LOCAL_BOOTSTRAP_UV_PATH,
        _LOCAL_BOOTSTRAP_UV_STAGING_PATH,
        _LOCAL_RUNTIME_PYTHON_PATH,
        *(spec.relative_path.as_posix() for spec in RUNTIME_ROOT_SPECS),
        "deploy/.secrets",
    }
)
_ROOT_LOCAL_ARTIFACT_DIRECTORY_PATHS: Final[frozenset[str]] = frozenset(
    {
        *_LOCAL_DEVELOPMENT_ARTIFACT_PATHS,
        *_LOCAL_RUNTIME_ARTIFACT_PATHS,
        "build",
        "dist",
    }
)


def required_gitignore_directory_entries() -> tuple[str, ...]:
    """生成本地运行与开发产物必须出现的 ``.gitignore`` 目录规则。

    返回:
        tuple[str, ...]: 使用 POSIX 分隔符、以仓库根斜杠开头并以目录斜杠结尾的稳定规则集合。

    安全不变量:
        本地运行产物只能排除登记的仓库根路径；禁止生成未锚定规则，否则嵌套的同名生产目录会被
        Git 候选视图静默吞掉。
    """

    return tuple(f"/{path}/" for path in sorted(_ROOT_LOCAL_ARTIFACT_DIRECTORY_PATHS))


def required_docker_context_ignore_entries() -> tuple[str, ...]:
    """生成所有 Docker 构建上下文必须排除的本地运行与开发目录规则。

    返回:
        tuple[str, ...]: 使用 POSIX 分隔符且按稳定字典序排列的 Docker ignore 目录规则。

    安全不变量:
        备份、状态、审计及 Secret 目录不得发送给 Docker daemon 或进入 BuildKit 缓存。根
        ``.dockerignore`` 与 Dockerfile 专属 ignore 必须共同覆盖本函数返回的完整集合；本地运行
        目录变化时只修改本模块的私有本地产物闭集，契约测试会阻止任何构建入口漏配。
    """

    return tuple(sorted(_ROOT_LOCAL_ARTIFACT_DIRECTORY_PATHS))
