"""仓库 Python 包布局、构建投影与源码维护命令。

``pyproject.toml`` 的 ``tool.lyraflock.repository-layout`` 统一声明导入名、物理路径、生命周期和
交付方式。部署、发布、开发安装与验证目标共同消费布局声明、导入根和维护命令。
"""

from __future__ import annotations

import json
import keyword
import os
import re
import tomllib
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Final

from agent_contracts.foundation.configuration import duplicated_text_items as _duplicated_values
from scripts.common.file_identity import is_filesystem_link_or_reparse_point
from scripts.common.repository_layout import REPOSITORY_ROOT as ROOT
from scripts.common.repository_outputs import read_required_repository_text_file

PYPROJECT_CONFIG_PATH: Final[Path] = ROOT / "pyproject.toml"
REPOSITORY_LAYOUT_FIELDS: Final[frozenset[str]] = frozenset(
    {"import_name", "source_path", "lifecycle", "distribution"}
)
PRODUCTION_LIFECYCLE: Final[str] = "production"
MIXED_LIFECYCLE: Final[str] = "mixed"
DEVTOOLS_LIFECYCLE: Final[str] = "devtools"
SUPPORTED_LIFECYCLES: Final[frozenset[str]] = frozenset(
    {PRODUCTION_LIFECYCLE, MIXED_LIFECYCLE, DEVTOOLS_LIFECYCLE}
)
SUPPORTED_DISTRIBUTIONS: Final[frozenset[str]] = frozenset({"wheel", "repository-source", "none"})
ROOT_PRODUCTION_PYTHON_MODULES: Final[tuple[str, ...]] = ("start.py",)
PYTHON_SOURCE_SUFFIXES: Final[frozenset[str]] = frozenset({".py", ".pyi"})
PORTABLE_LAYOUT_SEGMENT_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"[A-Za-z0-9][A-Za-z0-9._-]*"
)
WINDOWS_RESERVED_LAYOUT_BASENAMES: Final[frozenset[str]] = frozenset(
    {"AUX", "CLOCK$", "CON", "NUL", "PRN"}
    | {f"COM{index}" for index in range(1, 10)}
    | {f"LPT{index}" for index in range(1, 10)}
)


@dataclass(frozen=True)
class RepositoryPackage:
    """仓库 Python 包的唯一布局声明。"""

    import_name: str
    source_path: str
    lifecycle: str
    distribution: str


def repository_layout_packages(
    path: Path = PYPROJECT_CONFIG_PATH,
    *,
    repository_root: Path = ROOT,
) -> tuple[RepositoryPackage, ...]:
    """按 TOML 声明顺序返回包布局，并核验源码目录、初始化文件与链接边界。

    配置字段、交付方式、路径或源码实体不符合布局合同时抛出 ValueError。
    """

    packages = repository_layout_declarations(path, repository_root=repository_root)
    _validate_layout_package_sources(packages, repository_root=repository_root)
    return packages


def repository_layout_declarations(
    path: Path = PYPROJECT_CONFIG_PATH,
    *,
    repository_root: Path = ROOT,
) -> tuple[RepositoryPackage, ...]:
    """读取严格闭合的布局声明，不要求声明中的源码目录存在。

    部分构建源码使用相同声明判定 distribution；完整仓库检查由
    ``repository_layout_packages`` 继续核验真实目录、初始化文件与链接边界。
    配置文件自身始终按仓库内单链接普通文件稳定读取。
    """

    source = _read_repository_configuration(path, repository_root=repository_root, label="pyproject.toml")
    return parse_repository_layout_declarations(source)


def parse_repository_layout_declarations(source: str) -> tuple[RepositoryPackage, ...]:
    """解析已稳定读取的 TOML，返回保持声明顺序的包布局。

    校验分类、路径、唯一性及构建投影；非法声明抛出 ValueError。本函数不访问文件系统，
    文件读取边界由调用者负责，供离线制品构建复用。
    """

    _, packages = _parse_repository_layout(source)
    return packages


def _parse_repository_layout(
    source: str,
) -> tuple[Mapping[str, object], tuple[RepositoryPackage, ...]]:
    """解析布局及构建投影，并保留同一 TOML 文档供开发工具校验。"""

    try:
        document = tomllib.loads(source)
    except tomllib.TOMLDecodeError as exc:
        raise ValueError("pyproject.toml 配置无法读取") from exc

    tool = _required_mapping(document.get("tool"), "tool")
    project_tool = _required_mapping(tool.get("lyraflock"), "tool.lyraflock")
    raw_layout = project_tool.get("repository-layout")
    if not isinstance(raw_layout, list) or not raw_layout:
        raise ValueError("tool.lyraflock.repository-layout 必须是非空包声明列表")

    packages: list[RepositoryPackage] = []
    for index, raw_entry in enumerate(raw_layout):
        location = f"tool.lyraflock.repository-layout[{index}]"
        entry = _required_mapping(raw_entry, location)
        fields = frozenset(entry)
        if fields != REPOSITORY_LAYOUT_FIELDS:
            missing = sorted(REPOSITORY_LAYOUT_FIELDS - fields)
            unexpected = sorted(fields - REPOSITORY_LAYOUT_FIELDS)
            raise ValueError(f"{location} 字段不闭合: missing={missing}, unexpected={unexpected}")
        package = RepositoryPackage(
            import_name=_required_text(entry["import_name"], f"{location}.import_name"),
            source_path=_required_text(entry["source_path"], f"{location}.source_path"),
            lifecycle=_required_text(entry["lifecycle"], f"{location}.lifecycle"),
            distribution=_required_text(entry["distribution"], f"{location}.distribution"),
        )
        _validate_layout_package_declaration(package, location=location)
        packages.append(package)

    duplicated_imports = _duplicated_values(package.import_name for package in packages)
    duplicated_paths = _duplicated_values(package.source_path for package in packages)
    duplicated_casefold_imports = _duplicated_values(
        package.import_name.casefold() for package in packages
    )
    duplicated_casefold_paths = _duplicated_values(package.source_path.casefold() for package in packages)
    if duplicated_imports or duplicated_paths or duplicated_casefold_imports or duplicated_casefold_paths:
        raise ValueError(
            "tool.lyraflock.repository-layout 声明不唯一: "
            f"duplicated_imports={list(duplicated_imports)}, "
            f"duplicated_paths={list(duplicated_paths)}, "
            f"casefold_imports={list(duplicated_casefold_imports)}, "
            f"casefold_paths={list(duplicated_casefold_paths)}"
        )
    _validate_layout_package_boundaries(packages)
    _validate_build_backend_layout(
        document,
        packages=packages,
    )
    return document, tuple(packages)


def repository_package_source_path(
    import_name: str,
    packages: Iterable[RepositoryPackage] | None = None,
) -> str:
    """按顶层 import_name 返回唯一的仓库相对 POSIX 源路径。

    未传 packages 时读取并校验项目布局；import 名非法、缺失或重复时抛出 ValueError。
    """

    if "." in import_name or not _is_python_package_ref(import_name):
        raise ValueError("import_name 必须是合法顶层包")
    layout = repository_layout_packages() if packages is None else tuple(packages)
    matches = tuple(package.source_path for package in layout if package.import_name == import_name)
    if len(matches) != 1:
        raise ValueError(f"仓库布局必须且只能登记一个 {import_name} 源路径")
    return matches[0]


def repository_python_import_paths(
    packages: Iterable[RepositoryPackage] | None = None,
    *,
    include_devtools: bool = True,
) -> tuple[str, ...]:
    """由布局条目的物理父目录派生去重、有序的 Python 导入根。

    未传 packages 时读取并校验项目布局。仓库根表示为 ``.``；wheel 根先于 devtools 根，
    repository-source 根最后，同类按规范路径排序。TOML 条目顺序不改变导入遮蔽关系。
    生产维护入口通过 ``include_devtools=False`` 排除开发角色。
    """

    layout = repository_layout_packages() if packages is None else tuple(packages)
    root_priorities: dict[str, int] = {}
    for package in layout:
        if not include_devtools and package.lifecycle == DEVTOOLS_LIFECYCLE:
            continue
        parent = PurePosixPath(package.source_path).parent.as_posix()
        normalized = "." if parent == "." else parent
        priority = _python_import_root_priority(package)
        root_priorities[normalized] = min(root_priorities.get(normalized, priority), priority)
    return tuple(sorted(root_priorities, key=lambda root: (root_priorities[root], root)))


def repository_python_module_command(
    python_executable: Path,
    code_root: Path,
    module: str,
    *arguments: str,
    include_devtools: bool = False,
) -> tuple[str, ...]:
    """按登记源码布局执行维护模块；工作台才加入开发角色的导入根。

    只读取布局声明，不要求未选角色的源码存在。``-I`` 隔离调用者环境，``-B`` 禁止字节码写入；
    根列表、模块名和参数通过 argv 传递，不拼入代码。解释器、源码归属与模块许可由调用方核实。
    """
    packages = repository_layout_declarations(code_root / "pyproject.toml", repository_root=code_root)
    roots = repository_python_import_paths(packages, include_devtools=include_devtools)
    bootstrap = (
        "import json,runpy,sys;sys.path[:0]=json.loads(sys.argv.pop(1));"
        "runpy.run_module(sys.argv.pop(1),run_name='__main__')"
    )
    return (str(python_executable), "-I", "-B", "-c", bootstrap,
            json.dumps([str(code_root / path) for path in roots]), module, *arguments)


def _read_repository_configuration(
    path: Path,
    *,
    repository_root: Path,
    label: str,
) -> str:
    """从仓库内规范绝对路径稳定读取一个无链接、单链接普通配置文件。"""

    lexical_root = Path(os.path.abspath(repository_root))
    lexical_path = Path(os.path.abspath(path))
    try:
        if not path.is_absolute() or path != lexical_path:
            raise ValueError
        relative_path = lexical_path.relative_to(lexical_root)
        return read_required_repository_text_file(lexical_root, relative_path)
    except (OSError, ValueError) as exc:
        raise ValueError(f"{label} 必须是仓库内无链接的现有单链接普通文件") from exc


def _validate_layout_package_sources(
    packages: Iterable[RepositoryPackage],
    *,
    repository_root: Path,
) -> None:
    """核验已解析布局的真实源码目录、初始化文件与链接边界。"""

    for index, package in enumerate(packages):
        location = f"tool.lyraflock.repository-layout[{index}]"
        source_path = PurePosixPath(package.source_path)
        _require_repository_directory(repository_root, source_path, label=f"{location}.source_path")
        initializer = Path(os.path.abspath(repository_root / Path(*source_path.parts) / "__init__.py"))
        try:
            _read_repository_configuration(
                initializer,
                repository_root=repository_root,
                label=f"{location}.source_path/__init__.py",
            )
        except ValueError as exc:
            raise ValueError(
                f"{location}.source_path 必须包含仓库内无链接的单链接普通 __init__.py"
            ) from exc


def _validate_layout_package_declaration(package: RepositoryPackage, *, location: str) -> None:
    """验证包声明的分类和可移植路径，不访问声明的源码实体。"""

    if "." in package.import_name or not _is_python_package_ref(package.import_name):
        raise ValueError(f"{location}.import_name 必须是合法顶层包")
    if package.lifecycle not in SUPPORTED_LIFECYCLES:
        raise ValueError(f"{location}.lifecycle 不支持: {package.lifecycle}")
    if package.distribution not in SUPPORTED_DISTRIBUTIONS:
        raise ValueError(f"{location}.distribution 不支持: {package.distribution}")

    source_path = PurePosixPath(package.source_path)
    if (
        package.source_path != source_path.as_posix()
        or source_path.is_absolute()
        or not source_path.parts
        or "." in source_path.parts
        or ".." in source_path.parts
        or "\\" in package.source_path
        or ":" in source_path.parts[0]
        or any(PORTABLE_LAYOUT_SEGMENT_PATTERN.fullmatch(part) is None for part in source_path.parts)
        or any(part.endswith(".") for part in source_path.parts)
        or any(
            part.split(".", maxsplit=1)[0].upper() in WINDOWS_RESERVED_LAYOUT_BASENAMES
            for part in source_path.parts
        )
    ):
        raise ValueError(
            f"{location}.source_path 必须是仅含可移植安全片段的规范仓库相对 POSIX 路径"
        )
    if source_path.name != package.import_name:
        raise ValueError(f"{location}.source_path 末级必须与 import_name 一致")

    supported_pairs = {
        (PRODUCTION_LIFECYCLE, "wheel"),
        (PRODUCTION_LIFECYCLE, "repository-source"),
        (MIXED_LIFECYCLE, "repository-source"),
        (DEVTOOLS_LIFECYCLE, "none"),
    }
    if (package.lifecycle, package.distribution) not in supported_pairs:
        raise ValueError(
            f"{location} lifecycle/distribution 组合不支持: "
            f"{package.lifecycle}/{package.distribution}"
        )


def _validate_layout_package_boundaries(packages: Sequence[RepositoryPackage]) -> None:
    """拒绝包根嵌套，以及同一导入父根混装不同交付类别。"""

    sources = tuple((package, PurePosixPath(package.source_path)) for package in packages)
    for index, (package, source_path) in enumerate(sources):
        for other_package, other_path in sources[index + 1 :]:
            if (
                source_path != other_path
                and (
                    _portable_path_is_within(source_path, other_path)
                    or _portable_path_is_within(other_path, source_path)
                )
            ):
                raise ValueError(
                    "tool.lyraflock.repository-layout 包源路径不得互为祖先或后代: "
                    f"{package.import_name}={package.source_path}, "
                    f"{other_package.import_name}={other_package.source_path}"
                )

    distributions_by_parent: dict[str, set[str]] = {}
    for package, source_path in sources:
        parent = source_path.parent.as_posix().casefold()
        distributions_by_parent.setdefault(parent, set()).add(package.distribution)
    mixed_parents = {
        parent: sorted(distributions)
        for parent, distributions in distributions_by_parent.items()
        if len(distributions) > 1
    }
    if mixed_parents:
        raise ValueError(
            "tool.lyraflock.repository-layout 同一导入父根不得混装不同 distribution: "
            f"{mixed_parents}"
        )


def _portable_path_is_within(candidate: PurePosixPath, boundary: PurePosixPath) -> bool:
    """按大小写不敏感的可移植文件系统语义判断路径是否等于或位于边界内。"""

    candidate_parts = tuple(part.casefold() for part in candidate.parts)
    boundary_parts = tuple(part.casefold() for part in boundary.parts)
    return (
        len(candidate_parts) >= len(boundary_parts)
        and candidate_parts[: len(boundary_parts)] == boundary_parts
    )


def _validate_build_backend_layout(
    document: Mapping[str, object],
    *,
    packages: Sequence[RepositoryPackage],
) -> None:
    """证明 wheel 包声明与 uv_build 源根、显式模块闭集双向一致。"""

    tool = _required_mapping(document.get("tool"), "tool")
    uv = _required_mapping(tool.get("uv"), "tool.uv")
    backend = _required_mapping(uv.get("build-backend"), "tool.uv.build-backend")
    module_root = _required_text(
        backend.get("module-root"),
        "tool.uv.build-backend.module-root",
    )
    root_path = PurePosixPath(module_root)
    if (
        root_path.is_absolute()
        or not root_path.parts
        or root_path.as_posix() != module_root
        or any(part in {"", ".", ".."} for part in root_path.parts)
        or "\\" in module_root
    ):
        raise ValueError("tool.uv.build-backend.module-root 必须是规范仓库相对目录")
    raw_module_names = backend.get("module-name")
    if not isinstance(raw_module_names, list) or not raw_module_names:
        raise ValueError("tool.uv.build-backend.module-name 必须是非空模块数组")
    module_names = tuple(
        _required_text(value, f"tool.uv.build-backend.module-name[{index}]")
        for index, value in enumerate(raw_module_names)
    )
    if any("." in name or not _is_python_package_ref(name) for name in module_names):
        raise ValueError("tool.uv.build-backend.module-name 必须只含合法顶层包")
    wheel_packages = tuple(package for package in packages if package.distribution == "wheel")
    wheel_names = tuple(package.import_name for package in wheel_packages)
    if module_names != wheel_names:
        raise ValueError("uv_build module-name 与 repository-layout wheel 包闭集或顺序不一致")
    if any(PurePosixPath(package.source_path).parent != root_path for package in wheel_packages):
        raise ValueError("repository-layout wheel 包必须直接位于 uv_build module-root")
    nested_non_wheel = sorted(
        package.import_name
        for package in packages
        if package.distribution != "wheel"
        and _portable_path_is_within(PurePosixPath(package.source_path), root_path)
    )
    if nested_non_wheel:
        raise ValueError(
            "uv_build module-root 内不得放置非 wheel 包: "
            f"{nested_non_wheel}"
        )
    namespace = backend.get("namespace", False)
    if type(namespace) is not bool or namespace:
        raise ValueError("tool.uv.build-backend.namespace 必须保持 false")


def _require_repository_directory(
    repository_root: Path,
    relative_path: PurePosixPath,
    *,
    label: str,
) -> Path:
    """证明布局目录沿仓库内父链均为真实目录且不经链接或重解析点。"""

    try:
        lexical_root = repository_root.absolute()
        if (
            not lexical_root.is_dir()
            or is_filesystem_link_or_reparse_point(lexical_root)
        ):
            raise ValueError
        resolved_root = lexical_root.resolve(strict=True)
        current = lexical_root
        for part in relative_path.parts:
            current /= part
            if not current.is_dir() or is_filesystem_link_or_reparse_point(current):
                raise ValueError
        resolved = current.resolve(strict=True)
        resolved.relative_to(resolved_root)
    except (OSError, ValueError) as exc:
        raise ValueError(f"{label} 必须是仓库内无链接的现有目录") from exc
    return resolved


def _python_import_root_priority(package: RepositoryPackage) -> int:
    """按制品生命周期返回稳定的 Python 导入根优先级。"""

    if package.distribution == "wheel":
        return 0
    if package.lifecycle == DEVTOOLS_LIFECYCLE:
        return 1
    return 2


def _required_mapping(value: object, location: str) -> Mapping[str, object]:
    """要求 TOML 节点为字符串键映射。"""

    if not isinstance(value, dict):
        raise ValueError(f"{location} 必须是 TOML table")
    validated: dict[str, object] = {}
    for key, item in value.items():
        if not isinstance(key, str):
            raise ValueError(f"{location} 必须是 TOML table")
        validated[key] = item
    return validated


def _required_text(value: object, location: str) -> str:
    """要求布局字段为无首尾空白的非空字符串。"""

    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError(f"{location} 必须是无首尾空白的非空字符串")
    return value


def _is_python_package_ref(value: str) -> bool:
    """判断文本是否由可导入且不是关键字的 Python 标识符组成。"""

    return all(part.isidentifier() and not keyword.iskeyword(part) for part in value.split("."))
