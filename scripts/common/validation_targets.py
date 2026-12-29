"""从仓库布局与 Git 候选派生类型、覆盖率和网络检查目标。

布局解析及维护命令由 ``scripts.common.python_layout`` 提供；本模块核验开发工具导入路径、
依赖图根和源码分类。``candidate_files`` 使用仓库相对路径，未传入时读取 Git 候选集合。
"""

from __future__ import annotations

import argparse
import configparser
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path
from typing import Final

from agent_contracts.foundation.configuration import duplicated_text_items as _duplicated_values
from scripts.common import python_layout
from scripts.common.repository_files import git_candidate_files
from scripts.common.repository_layout import REPOSITORY_ROOT as ROOT

COVERAGE_LIFECYCLES: Final[frozenset[str]] = frozenset(
    {python_layout.PRODUCTION_LIFECYCLE, python_layout.MIXED_LIFECYCLE}
)
TEST_PYTHON_SOURCE_ROOTS: Final[tuple[str, ...]] = ("tests",)
SUPPLEMENTAL_MYPY_TARGETS: Final[tuple[str, ...]] = (
    *TEST_PYTHON_SOURCE_ROOTS,
    *python_layout.ROOT_PRODUCTION_PYTHON_MODULES,
)


def discover_top_level_python_sources(
    repository_root: Path = ROOT,
    *,
    source_roots: Iterable[str],
    candidate_files: Iterable[Path] | None = None,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """从可交付 Python 文件发现源根和根级模块，分别返回排序后的路径。

    candidate_files 缺省时读取 Git 候选集合。已登记包按 source_roots 的精确物理根识别；
    未登记兄弟包归入相同导入父目录下的独立源根，供调用方拒绝遗漏分类。仓库一级包保持一级源根。
    """

    candidates = git_candidate_files(repository_root) if candidate_files is None else candidate_files
    roots = tuple(Path(root) for root in source_roots)
    owner = _source_root_lookup(roots)
    import_parents = {root.parts[:-1] for root in roots if len(root.parts) > 1}
    discovered_source_roots: set[str] = set()
    root_modules: set[str] = set()
    for candidate in candidates:
        if candidate.suffix.lower() not in python_layout.PYTHON_SOURCE_SUFFIXES:
            continue
        _validate_candidate_path(candidate, label="Python 源码")
        if len(candidate.parts) == 1:
            root_modules.add(candidate.as_posix())
        else:
            discovered_source_roots.add(owner(candidate) or _unregistered_source_root(candidate.parts, import_parents))
    return tuple(sorted(discovered_source_roots)), tuple(sorted(root_modules))


def validate_python_source_classification(
    packages: Iterable[python_layout.RepositoryPackage] | None = None,
    *,
    repository_root: Path = ROOT,
    pyproject_path: Path | None = None,
    candidate_files: Iterable[Path] | None = None,
) -> None:
    """核验全部可交付 Python 源码均属于布局包、测试或根启动入口。

    packages 缺省时读取指定项目配置；candidate_files 缺省时读取 Git 候选集合。
    源根重复分类、候选出现未登记项，或声明的源根及根模块没有对应 Python 候选时抛出 ValueError。
    """

    layout = (
        tuple(packages)
        if packages is not None
        else python_layout.repository_layout_packages(
            pyproject_path or repository_root / "pyproject.toml",
            repository_root=repository_root,
        )
    )
    category_items = (*(package.source_path for package in layout), *TEST_PYTHON_SOURCE_ROOTS)
    duplicated_categories = _duplicated_values(category_items)
    if duplicated_categories:
        raise ValueError("Python 源根不得跨治理类别重复: " + ", ".join(duplicated_categories))

    discovered_roots, discovered_root_modules = discover_top_level_python_sources(
        repository_root,
        source_roots=category_items,
        candidate_files=candidate_files,
    )
    declared_roots = set(category_items)
    unclassified_roots = sorted(set(discovered_roots) - declared_roots)
    stale_roots = sorted(declared_roots - set(discovered_roots))
    unclassified_modules = sorted(set(discovered_root_modules) - set(python_layout.ROOT_PRODUCTION_PYTHON_MODULES))
    stale_modules = sorted(set(python_layout.ROOT_PRODUCTION_PYTHON_MODULES) - set(discovered_root_modules))
    if unclassified_roots or stale_roots or unclassified_modules or stale_modules:
        raise ValueError(
            "Python 源码分类未闭合: "
            f"unclassified_roots={unclassified_roots}, stale_roots={stale_roots}, "
            f"unclassified_root_modules={unclassified_modules}, stale_root_modules={stale_modules}"
        )


def mypy_validation_targets(
    path: Path | None = None,
    *,
    repository_root: Path = ROOT,
    pyproject_path: Path | None = None,
    candidate_files: Iterable[Path] | None = None,
) -> tuple[str, ...]:
    """生成所有生命周期包、测试与启动入口的 mypy 物理目标。

    先核验布局、工具导入路径、依赖图根和全部源码分类；结果保持布局声明顺序。
    """

    packages = _validated_repository_layout(
        repository_root=repository_root,
        pyproject_path=pyproject_path,
        import_linter_path=path,
        candidate_files=candidate_files,
    )
    return (*(package.source_path for package in packages), *SUPPLEMENTAL_MYPY_TARGETS)


def coverage_source_roots(
    *,
    repository_root: Path = ROOT,
    pyproject_path: Path | None = None,
    import_linter_path: Path | None = None,
    candidate_files: Iterable[Path] | None = None,
) -> tuple[str, ...]:
    """返回 production、mixed 包的物理源根及根级生产模块。

    返回前核验布局、工具导入路径、依赖图根与源码分类，不把开发工具包纳入产品覆盖率。
    """

    packages = _validated_repository_layout(
        repository_root=repository_root,
        pyproject_path=pyproject_path,
        import_linter_path=import_linter_path,
        candidate_files=candidate_files,
    )
    return (
        *(package.source_path for package in packages if package.lifecycle in COVERAGE_LIFECYCLES),
        *python_layout.ROOT_PRODUCTION_PYTHON_MODULES,
    )


def coverage_collection_targets(
    *,
    repository_root: Path = ROOT,
    pyproject_path: Path | None = None,
    import_linter_path: Path | None = None,
    candidate_files: Iterable[Path] | None = None,
) -> tuple[str, ...]:
    """生成 pytest-cov 采集目标：生产包使用绝对物理目录，根模块使用 import 名。

    返回前完成布局与源码分类校验。物理目录将采集范围限定为本次检出，防止隔离安装测试的
    同名临时包混入覆盖率；根级 start 模块仍保持入口采集语义。
    """

    roots = coverage_source_roots(
        repository_root=repository_root,
        pyproject_path=pyproject_path,
        import_linter_path=import_linter_path,
        candidate_files=candidate_files,
    )
    return tuple(
        _coverage_import_target(root) if root in python_layout.ROOT_PRODUCTION_PYTHON_MODULES
        else str((repository_root / root).resolve())
        for root in roots
    )


def coverage_source_files(
    *,
    repository_root: Path = ROOT,
    pyproject_path: Path | None = None,
    import_linter_path: Path | None = None,
    candidate_files: Iterable[Path] | None = None,
) -> tuple[str, ...]:
    """生成 coverage.py 报告必须包含的生产 Python 文件集合，按路径去重、排序。

    candidate_files 缺省时读取 Git 候选集合，并以相同集合核验源码分类。
    任一覆盖率源根没有可交付的 .py 文件时抛出 ValueError。
    """

    candidates = git_candidate_files(repository_root) if candidate_files is None else list(candidate_files)
    roots = coverage_source_roots(
        repository_root=repository_root,
        pyproject_path=pyproject_path,
        import_linter_path=import_linter_path,
        candidate_files=candidates,
    )
    owner = _source_root_lookup(map(Path, roots))
    empty_roots = dict.fromkeys(roots)
    files: set[str] = set()
    for candidate in candidates:
        _validate_candidate_path(candidate, label="覆盖率源码")
        if candidate.suffix.lower() != ".py":
            continue
        root = owner(candidate)
        if root is not None:
            empty_roots.pop(root, None)
            files.add(candidate.as_posix())
    if empty_roots:
        raise ValueError(f"覆盖率源根没有可交付 Python 文件: {', '.join(empty_roots)}")
    return tuple(sorted(files))


def network_boundary_source_roots(
    path: Path | None = None,
    *,
    repository_root: Path = ROOT,
    pyproject_path: Path | None = None,
    candidate_files: Iterable[Path] | None = None,
) -> tuple[str, ...]:
    """返回网络出站检查覆盖的全生命周期包物理根与根级生产模块。

    包括正式包、mixed 脚本和开发工具；返回前核验布局、导入路径、依赖图根及源码分类。
    """

    packages = _validated_repository_layout(
        repository_root=repository_root,
        pyproject_path=pyproject_path,
        import_linter_path=path,
        candidate_files=candidate_files,
    )
    return (*(package.source_path for package in packages), *python_layout.ROOT_PRODUCTION_PYTHON_MODULES)


def _validated_repository_layout(
    *,
    repository_root: Path,
    pyproject_path: Path | None,
    import_linter_path: Path | None,
    candidate_files: Iterable[Path] | None,
) -> tuple[python_layout.RepositoryPackage, ...]:
    """从所选仓库读取布局和依赖图，核对工具导入路径、包目录及候选源码的归属。"""

    source = python_layout._read_repository_configuration(
        pyproject_path or repository_root / "pyproject.toml",
        repository_root=repository_root,
        label="pyproject.toml",
    )
    document, packages = python_layout._parse_repository_layout(source)
    _validate_python_tool_import_paths(document, packages=packages)
    python_layout._validate_layout_package_sources(packages, repository_root=repository_root)
    roots = _read_import_linter_roots(
        import_linter_path or repository_root / ".importlinter",
        repository_root=repository_root,
    )
    _validate_import_linter_layout(roots, packages)
    validate_python_source_classification(packages, repository_root=repository_root, candidate_files=candidate_files)
    return packages


def _read_import_linter_roots(
    path: Path,
    *,
    repository_root: Path = ROOT,
) -> tuple[str, ...]:
    """严格读取 ``.importlinter`` 顶层 canonical root 列表。"""

    parser = configparser.ConfigParser()
    try:
        parser.read_string(
            python_layout._read_repository_configuration(
                path,
                repository_root=repository_root,
                label=".importlinter",
            ),
            source=str(path),
        )
    except (configparser.Error, OSError, UnicodeError) as exc:
        raise ValueError(".importlinter 配置无法读取") from exc
    if not parser.has_option("importlinter", "root_packages"):
        raise ValueError(".importlinter 缺少 root_packages")
    roots = tuple(
        line.strip()
        for line in parser.get("importlinter", "root_packages").splitlines()
        if line.strip()
    )
    if not roots:
        raise ValueError(".importlinter root_packages 不能为空")
    duplicated_roots = _duplicated_values(roots)
    if duplicated_roots:
        raise ValueError(f".importlinter root_packages 不得重复: {', '.join(duplicated_roots)}")
    invalid_roots = tuple(root for root in roots if "." in root or not python_layout._is_python_package_ref(root))
    if invalid_roots:
        raise ValueError(f".importlinter root_packages 必须是合法顶层包: {', '.join(invalid_roots)}")
    return roots


def _validate_import_linter_layout(
    roots: Iterable[str],
    packages: Iterable[python_layout.RepositoryPackage],
) -> None:
    """校验 import-linter 根与布局表包集严格相等。"""

    root_set = set(roots)
    layout_set = {package.import_name for package in packages}
    unregistered_roots = sorted(root_set - layout_set)
    unlinted_packages = sorted(layout_set - root_set)
    if unregistered_roots or unlinted_packages:
        raise ValueError(
            ".importlinter 与 tool.lyraflock.repository-layout 包集不一致: "
            f"unregistered_roots={unregistered_roots}, unlinted_packages={unlinted_packages}"
        )


def _validate_python_tool_import_paths(
    document: Mapping[str, object],
    *,
    packages: Sequence[python_layout.RepositoryPackage],
) -> None:
    """证明 pytest 与 mypy 的静态 bootstrap 路径只是布局表的精确投影。"""

    tool = python_layout._required_mapping(document.get("tool"), "tool")
    mypy = python_layout._required_mapping(tool.get("mypy"), "tool.mypy")
    pytest_table = python_layout._required_mapping(tool.get("pytest"), "tool.pytest")
    pytest_options = python_layout._required_mapping(
        pytest_table.get("ini_options"),
        "tool.pytest.ini_options",
    )
    expected = python_layout.repository_python_import_paths(packages)
    for value, location in (
        (mypy.get("mypy_path"), "tool.mypy.mypy_path"),
        (pytest_options.get("pythonpath"), "tool.pytest.ini_options.pythonpath"),
    ):
        if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
            raise ValueError(f"{location} 必须是字符串数组")
        if tuple(value) != expected:
            raise ValueError(f"{location} 必须与 repository-layout 导入根精确同序")


def _source_root_lookup(roots: Iterable[Path]) -> Callable[[Path], str | None]:
    """按布局登记目录和独立模块，供同一批候选按路径查找最窄归属。"""
    directories: dict[tuple[str, ...], str] = {}
    modules: dict[Path, str] = {}
    for root in roots:
        if root.suffix == ".py":
            modules[root] = root.as_posix()
        else:
            directories[root.parts] = root.as_posix()

    def owner(candidate: Path) -> str | None:
        if modules and (module := modules.get(candidate)) is not None:
            return module
        parts = candidate.parts
        for length in range(len(parts), 0, -1):
            if (directory := directories.get(parts[:length])) is not None:
                return directory
        return directories.get(())

    return owner


def _unregistered_source_root(parts: tuple[str, ...], import_parents: set[tuple[str, ...]]) -> str:
    """将未登记候选归到最近导入父目录下的兄弟包，或其仓库一级目录。"""
    for length in range(len(parts) - 1, 0, -1):
        if parts[:length] in import_parents:
            return "/".join(parts[:length + 1])
    return parts[0]


def _validate_candidate_path(candidate: Path, *, label: str) -> None:
    """拒绝绝对、越界或非规范的 Git 候选路径。"""

    if candidate.is_absolute() or not candidate.parts or ".." in candidate.parts or "." in candidate.parts:
        raise ValueError(f"{label}候选路径不安全: {candidate}")


def _coverage_import_target(source_root: str) -> str:
    """把根级 Python 路径转换为 pytest-cov 模块引用。"""

    normalized = source_root.replace("\\", "/")
    if normalized.endswith(".py"):
        normalized = normalized[:-3]
    return normalized.replace("/", ".")


def parse_args() -> argparse.Namespace:
    """解析互斥且必选的目标模式：mypy、覆盖率或导入根。"""

    parser = argparse.ArgumentParser(description="输出本地验证目标")
    target_group = parser.add_mutually_exclusive_group(required=True)
    target_group.add_argument("--mypy", action="store_true", help="逐行输出 mypy 检查目标")
    target_group.add_argument("--coverage", action="store_true", help="逐行输出 pytest-cov 采集目标")
    target_group.add_argument("--pythonpath", action="store_true", help="逐行输出当前进程 Python 导入根")
    return parser.parse_args()


def main() -> int:
    """逐行输出验证目标，成功返回 0；布局或分类矛盾写入 stderr 并返回 1。"""

    args = parse_args()
    try:
        if args.mypy:
            targets = mypy_validation_targets()
        elif args.coverage:
            targets = coverage_collection_targets()
        else:
            targets = python_layout.repository_python_import_paths()
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    for target in targets:
        print(target)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
