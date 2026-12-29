"""安装源码布局随声明迁移，非 wheel 导入根不遮蔽选定的正式 wheel。"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from deploy.workbench_host import application_entry
from deploy.workbench_host.install_source_layout import read_workbench_install_source_layout
from scripts.common.repository_layout import REPOSITORY_ROOT
from tests.unit.lyraflock_server.installation_support import installation_for


def _write_layout(root: Path, wheel_root: str) -> Path:
    """只改变真实配置中的 devtools 物理根及其 pytest/mypy 投影。"""
    source = (REPOSITORY_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    path = root / "pyproject.toml"
    path.write_text(
        source.replace('module-root = "src"', f'module-root = "{wheel_root}"').replace(
            'source_path = "src/', f'source_path = "{wheel_root}/'
        ),
        encoding="utf-8",
    )
    return path


@pytest.mark.parametrize("wheel_root", ("internal/src", "internal/development/python/src"))
def test_relocated_layout_projects_the_same_source_checks_and_import_roots(
    tmp_path: Path, wheel_root: str,
) -> None:
    """不同深度的新源根同时用于源码预检和持久导入配置，无需旧 devtools 或 wheel 源码目录。"""
    _write_layout(tmp_path, wheel_root)
    layout = read_workbench_install_source_layout(tmp_path)
    development = tmp_path / wheel_root / "lyraflock_server"
    business = tmp_path / wheel_root / "business_workbench"
    assert layout.package_root("lyraflock_server") == development
    assert layout.package_root("business_workbench") == business
    assert set(layout.source_directories) == {tmp_path / "scripts", tmp_path / "deploy"}
    assert layout.source_files == (tmp_path / "pyproject.toml",)
    assert layout.import_roots == (tmp_path,)
    assert tmp_path / "src" not in layout.import_roots
    assert not (tmp_path / "src").exists() and not (tmp_path / "devtools").exists()


def test_install_layout_keeps_its_verified_snapshot_after_configuration_changes(tmp_path: Path) -> None:
    """后续写入必须消费预检得到的同一布局，不能重新读配置切换到未预检目录。"""
    _write_layout(tmp_path, "internal/src")
    verified = read_workbench_install_source_layout(tmp_path)
    _write_layout(tmp_path, "tools/python")
    current = read_workbench_install_source_layout(tmp_path)
    assert verified.import_roots == current.import_roots == (tmp_path,)
    assert verified.package_root("business_workbench") == tmp_path / "internal/src/business_workbench"
    assert current.package_root("business_workbench") == tmp_path / "tools/python/business_workbench"
    assert verified.source_directories == current.source_directories


def test_new_non_wheel_package_adds_a_trusted_tree_and_preserves_import_priority(tmp_path: Path) -> None:
    """新增声明只更新真源即可进入检查闭包，devtools 根仍按规范路径排序并先于仓库包。"""
    path = _write_layout(tmp_path, "internal/src")
    source = path.read_text(encoding="utf-8")
    source += (
        '\n[[tool.lyraflock.repository-layout]]\nimport_name = "inspection_tools"\n'
        'source_path = "extra/src/inspection_tools"\nlifecycle = "devtools"\ndistribution = "none"\n'
    )
    path.write_text(source, encoding="utf-8")
    layout = read_workbench_install_source_layout(tmp_path)
    assert tmp_path / "extra/src/inspection_tools" in layout.source_directories
    assert layout.import_roots == (tmp_path / "extra/src", tmp_path)


def test_install_layout_rejects_an_invalid_shared_import_boundary(tmp_path: Path) -> None:
    """布局解析器的 wheel 与非 wheel 边界门禁仍适用于安装投影。"""
    path = _write_layout(tmp_path, "src")
    path.write_text(path.read_text(encoding="utf-8").replace('source_path = "scripts"', 'source_path = "src/scripts"'),
                    encoding="utf-8")
    with pytest.raises(ValueError, match="不同 distribution|不得放置非 wheel"):
        read_workbench_install_source_layout(tmp_path)


@pytest.mark.skipif(sys.platform != "linux", reason="受管宿主需要 Linux")
def test_isolated_entry_imports_only_declared_deployment_roots(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """从无关目录执行真实的 -IB 入口，导入受管模块且不加载 wheel 的源码树。"""
    installation = installation_for(tmp_path)
    root = installation.repository_root
    module = root / "deploy/workbench_host"
    module.mkdir(parents=True)
    _write_layout(root, "internal/src")
    for package in (module, module.parent):
        (package / "__init__.py").touch()
    (module / "admin_readiness.py").write_text(
        "import sys\ndef main(*, installation_file):\n"
        "    assert not any(p.endswith('/internal/src') for p in sys.path)\n"
        "    print(installation_file)\n", encoding="utf-8",
    )
    monkeypatch.setattr(application_entry, "application_python", lambda _installation: sys.executable)
    argv = application_entry.application_entry_arguments(installation, "admin_readiness")
    result = subprocess.run(argv[4:], cwd=tmp_path, check=True, capture_output=True, text=True, timeout=10)
    assert result.stdout.strip() == str(installation.installation_path)
