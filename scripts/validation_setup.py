"""从发布清单、包布局与离线资产声明读取本地验证的启动配置。"""

import json
import tomllib
from dataclasses import asdict
from pathlib import Path

from scripts.assets.locked_inputs import project_dependency_selection, read_bytes, read_catalog
from scripts.common.python_layout import repository_layout_packages, repository_python_import_paths
from scripts.common.release_identity import load_release_for_current_python
from scripts.common.repository_layout import REPOSITORY_ROOT


def validation_setup(root: Path) -> dict[str, object]:
    """核对当前解释器，返回工具链版本、有序导入根、依赖用途和前端工作目录。"""
    versions = load_release_for_current_python(root).toolchain_versions
    packages = repository_layout_packages(root / "pyproject.toml", repository_root=root)
    modules = read_catalog(root)["modules"]
    project = tomllib.loads(read_bytes(root / "pyproject.toml").decode("utf-8"))
    extras, _ = project_dependency_selection(modules["knowledge-base/import-build"], project)
    _, groups = project_dependency_selection(modules["backend/development"], project)
    return {
        "toolchain": asdict(versions),
        "pythonpath": repository_python_import_paths(packages),
        "extras": tuple(extras),
        "groups": groups,
        "frontends": {name: str((root / modules[name]["lock"]).parent)
                      for name in ("frontend/workbench",)},
    }


if __name__ == "__main__":
    print(json.dumps(validation_setup(REPOSITORY_ROOT)))
