"""从同一仓库布局快照派生工作台安装的源码检查面与非 wheel 导入根。"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from scripts.common.python_layout import (
    RepositoryPackage,
    repository_layout_declarations,
    repository_package_source_path,
    repository_python_import_paths,
)


@dataclass(frozen=True)
class WorkbenchInstallSourceLayout:
    """保存稳定读入的声明，使预检、服务和 helper 使用同一源码布局。"""

    repository_root: Path
    packages: tuple[RepositoryPackage, ...]

    def package_root(self, import_name: str) -> Path:
        """按 canonical import 定位本次声明中的唯一源码包。"""
        return self.repository_root / repository_package_source_path(import_name, self.packages)

    @property
    def source_directories(self) -> tuple[Path, ...]:
        """检查声明中每个非 wheel 包的完整源码树。"""
        return tuple(
            self.repository_root / package.source_path
            for package in self.packages if package.distribution != "wheel"
        )

    @property
    def source_files(self) -> tuple[Path, ...]:
        """源码树之外单独核对布局配置。"""
        return (self.repository_root / "pyproject.toml",)

    def import_prelude(self) -> str:
        """为隔离解释器和受管脚本显式指定同一组非 wheel 模块目录。"""
        paths = [str(p) for p in self.import_roots]
        return f"import sys\nfrom pathlib import Path\nsys.path[:0] = {paths!r}\n"

    @property
    def import_roots(self) -> tuple[Path, ...]:
        """仅供宿主管理命令显式定位发行目录中的部署工具。"""
        packages = tuple(package for package in self.packages if package.distribution != "wheel")
        return tuple(self.repository_root / path for path in repository_python_import_paths(packages))


def read_workbench_install_source_layout(repository_root: Path) -> WorkbenchInstallSourceLayout:
    """稳定读取并校验布局声明；实体属主、权限与服务可读性由安装预检核对。"""
    packages = repository_layout_declarations(
        repository_root / "pyproject.toml", repository_root=repository_root,
    )
    layout = WorkbenchInstallSourceLayout(repository_root, packages)
    for name, distribution in (
        ("lyraflock_server", "wheel"), ("business_workbench", "wheel"),
        ("scripts", "repository-source"), ("deploy", "repository-source"),
    ):
        layout.package_root(name)
        if not any(item.import_name == name and item.distribution == distribution for item in packages):
            raise ValueError("workbench_install_source_distribution_invalid")
    return layout
