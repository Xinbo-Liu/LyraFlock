"""稳定依赖、验证范围与安全出站边界测试。"""

from __future__ import annotations

import tomllib
from collections.abc import Callable
from pathlib import Path

import pytest
from grimp import ImportGraph
from importlinter.adapters.user_options import IniFileUserOptionReader
from importlinter.configuration import configure
from importlinter.contracts.forbidden import ForbiddenContract

from scripts.common import python_layout
from scripts.common.file_identity import is_filesystem_link_or_reparse_point
from scripts.common.python_layout import (
    DEVTOOLS_LIFECYCLE,
    MIXED_LIFECYCLE,
    ROOT_PRODUCTION_PYTHON_MODULES,
    RepositoryPackage,
    repository_layout_packages,
    repository_package_source_path,
    repository_python_import_paths,
)
from scripts.common.repository_files import git_candidate_files
from scripts.common.validation_targets import (
    COVERAGE_LIFECYCLES,
    SUPPLEMENTAL_MYPY_TARGETS,
    coverage_collection_targets,
    coverage_source_files,
    discover_top_level_python_sources,
    mypy_validation_targets,
    network_boundary_source_roots,
    validate_python_source_classification,
)
from scripts.governance.check_network_client_boundary import (
    find_network_client_boundary_failures,
)

ROOT = Path(__file__).resolve().parents[3]


@pytest.mark.parametrize(
    ("importer", "allowed"),
    (
        ("app.composition", True),
        ("app.composition.future_factory", True),
        ("app.composition.nested.future_factory", True),
        ("app.compositionally.future_factory", False),
        ("app.application.future_service", False),
        ("app.infrastructure.future_adapter", False),
        ("agent_contracts.future_contract", False),
        ("model_gateway.future_adapter", False),
    ),
)
def test_knowledge_dependency_follows_composition_boundary(importer: str, allowed: bool) -> None:
    """组合根增删文件不需另加白名单，其他职责不能借此直接导入知识库实现。"""
    initialize_linter: Callable[[], None] = configure
    initialize_linter()
    options = IniFileUserOptionReader().read_options(str(ROOT / ".importlinter"))
    assert options is not None
    contract_options = next(
        item for item in options.contracts_options if item["id"] == "generic_packages_do_not_depend_on_knowledge_base"
    )
    contract = ForbiddenContract(
        name=contract_options["name"],
        session_options=options.session_options,
        contract_options=contract_options,
    )
    graph = ImportGraph()
    for module in (*contract_options["source_modules"], "knowledge_base", importer):
        parts = module.split(".")
        for count in range(1, len(parts) + 1):
            graph.add_module(".".join(parts[:count]))
    graph.add_import(importer=importer, imported="knowledge_base.future_adapter")
    assert contract.check(graph, verbose=False).kept is allowed


def _write_repository_layout(
    repository_root: Path,
    entries: tuple[tuple[str, str, str, str], ...],
) -> Path:
    """为布局闭集测试写入最小 TOML 真源并创建对应源目录。"""

    wheel_entries = tuple(entry for entry in entries if entry[3] == "wheel")
    assert wheel_entries
    module_root = Path(wheel_entries[0][1]).parent.as_posix()
    blocks: list[str] = [
        "[tool.uv.build-backend]",
        f'module-root = "{module_root}"',
        "module-name = [",
        *(f'  "{entry[0]}",' for entry in wheel_entries),
        "]",
        "",
    ]
    for import_name, source_path, lifecycle, distribution in entries:
        package_root = repository_root / source_path
        package_root.mkdir(parents=True, exist_ok=True)
        (package_root / "__init__.py").write_text("", encoding="utf-8")
        blocks.extend(
            (
                "[[tool.lyraflock.repository-layout]]",
                f'import_name = "{import_name}"',
                f'source_path = "{source_path}"',
                f'lifecycle = "{lifecycle}"',
                f'distribution = "{distribution}"',
                "",
            )
        )
    import_roots = list(
        repository_python_import_paths(
            RepositoryPackage(import_name, source_path, lifecycle, distribution)
            for import_name, source_path, lifecycle, distribution in entries
        )
    )
    rendered_import_roots = ", ".join(f'"{root}"' for root in import_roots)
    blocks.extend(
        (
            "[tool.mypy]",
            f"mypy_path = [{rendered_import_roots}]",
            "",
            "[tool.pytest.ini_options]",
            f"pythonpath = [{rendered_import_roots}]",
            "",
        )
    )
    path = repository_root / "pyproject.toml"
    path.write_text("\n".join(blocks), encoding="utf-8")
    return path


def test_import_paths_and_package_locations_derive_from_layout_entries() -> None:
    """调用方不得再次写死 src、devtools/src 或仓库根的物理前缀。"""

    packages = (
        RepositoryPackage("alpha", "src/alpha", "production", "wheel"),
        RepositoryPackage("demo", "devtools/src/demo", "devtools", "none"),
        RepositoryPackage("operations", "operations", "mixed", "repository-source"),
    )

    assert repository_python_import_paths(packages) == ("src", "devtools/src", ".")
    assert repository_python_import_paths(reversed(packages)) == ("src", "devtools/src", ".")
    assert repository_package_source_path("demo", packages) == "devtools/src/demo"
    with pytest.raises(ValueError, match="必须且只能登记"):
        repository_package_source_path("missing", packages)


def test_repository_layout_rejects_nonportable_source_path_segments(tmp_path: Path) -> None:
    """布局输出可能进入 shell/CI 通道，路径片段不得携带控制符或赋值语法。"""

    pyproject_path = _write_repository_layout(
        tmp_path,
        (("app", "unsafe=source/app", "production", "wheel"),),
    )

    with pytest.raises(ValueError, match="可移植安全片段"):
        repository_layout_packages(pyproject_path, repository_root=tmp_path)


@pytest.mark.parametrize(
    "source_path",
    ("src/trailing./app", "src/NUL/app", "src/COM1.txt/app"),
)
def test_repository_layout_rejects_windows_ambiguous_source_segments(source_path: str) -> None:
    """布局路径必须在 Linux 与 Windows 上保持同一物理身份。"""

    package = RepositoryPackage("app", source_path, "production", "wheel")

    with pytest.raises(ValueError, match="可移植安全片段"):
        python_layout._validate_layout_package_declaration(package, location="synthetic")


def test_repository_layout_rejects_casefold_identity_collisions(tmp_path: Path) -> None:
    """大小写不同的导入名或路径在 Windows 上不能表示两个包。"""

    pyproject_path = _write_repository_layout(
        tmp_path,
        (
            ("App", "src/App", "production", "wheel"),
            ("app", "other/app", "production", "wheel"),
        ),
    )

    with pytest.raises(ValueError, match="casefold_imports"):
        repository_layout_packages(pyproject_path, repository_root=tmp_path)


def test_repository_layout_rejects_nested_package_roots(tmp_path: Path) -> None:
    """顶级导入包不得嵌入另一包目录，否则外层 wheel 会静默携带开发包。"""

    pyproject_path = _write_repository_layout(
        tmp_path,
        (
            ("app", "src/app", "production", "wheel"),
            ("demo", "src/app/demo", "devtools", "none"),
        ),
    )

    with pytest.raises(ValueError, match="不得互为祖先或后代"):
        repository_layout_packages(pyproject_path, repository_root=tmp_path)


def test_repository_layout_rejects_mixed_distributions_under_one_import_root(tmp_path: Path) -> None:
    """同一导入父根不能混放 wheel 与非制品包，避免 uv_build 扩大正式制品面。"""

    pyproject_path = _write_repository_layout(
        tmp_path,
        (
            ("app", "src/app", "production", "wheel"),
            ("demo", "src/demo", "devtools", "none"),
        ),
    )

    with pytest.raises(ValueError, match="不得混装不同 distribution"):
        repository_layout_packages(pyproject_path, repository_root=tmp_path)


def test_repository_layout_rejects_non_wheel_tree_inside_build_module_root(tmp_path: Path) -> None:
    """开发或仓库源码不能嵌入 uv_build 根的更深目录，即使显式模块列表暂未打包它。"""

    pyproject_path = _write_repository_layout(
        tmp_path,
        (
            ("app", "src/app", "production", "wheel"),
            ("demo", "src/devtools/demo", "devtools", "none"),
        ),
    )

    with pytest.raises(ValueError, match="module-root 内不得放置非 wheel 包"):
        repository_layout_packages(pyproject_path, repository_root=tmp_path)


def test_repository_layout_accepts_nonstandard_roots_and_separates_build_and_tool_checks(
    tmp_path: Path,
) -> None:
    """物理路径由布局表声明，构建与开发工具投影在各自入口校验。"""

    pyproject_path = _write_repository_layout(
        tmp_path,
        (
            ("app", "python/app", "production", "wheel"),
            ("demo", "developer/demo", "devtools", "none"),
            ("operations", "repository/operations", "mixed", "repository-source"),
        ),
    )
    packages = repository_layout_packages(pyproject_path, repository_root=tmp_path)
    assert repository_python_import_paths(packages) == ("python", "developer", "repository")

    original = pyproject_path.read_text(encoding="utf-8")
    pyproject_path.write_text(original.replace('module-root = "python"', 'module-root = "src"'), encoding="utf-8")
    (tmp_path / "src").mkdir()
    with pytest.raises(ValueError, match="必须直接位于"):
        repository_layout_packages(pyproject_path, repository_root=tmp_path)

    pyproject_path.write_text(original.replace('  "app",', '  "missing",'), encoding="utf-8")
    with pytest.raises(ValueError, match="闭集或顺序"):
        repository_layout_packages(pyproject_path, repository_root=tmp_path)

    import_linter_path = tmp_path / ".importlinter"
    import_linter_path.write_text(
        "[importlinter]\nroot_packages =\n" + "".join(f"    {package.import_name}\n" for package in packages),
        encoding="utf-8",
    )
    pyproject_path.write_text(original.replace('mypy_path = ["python"', 'mypy_path = ["src"'), encoding="utf-8")
    assert repository_layout_packages(pyproject_path, repository_root=tmp_path) == packages
    with pytest.raises(ValueError, match="mypy_path 必须与"):
        mypy_validation_targets(import_linter_path, repository_root=tmp_path, pyproject_path=pyproject_path)

    pyproject_path.write_text(
        original.replace('pythonpath = ["python"', 'pythonpath = ["src"'),
        encoding="utf-8",
    )
    assert repository_layout_packages(pyproject_path, repository_root=tmp_path) == packages
    with pytest.raises(ValueError, match="pythonpath 必须与"):
        mypy_validation_targets(import_linter_path, repository_root=tmp_path, pyproject_path=pyproject_path)


def test_repository_layout_rejects_linked_source_parent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """布局词法位于仓库内也不得经 symlink、junction 或其他 reparse point。"""

    pyproject_path = _write_repository_layout(
        tmp_path,
        (("app", "python/app", "production", "wheel"),),
    )
    linked_parent = tmp_path / "python"
    original_probe = is_filesystem_link_or_reparse_point
    monkeypatch.setattr(
        "scripts.common.python_layout.is_filesystem_link_or_reparse_point",
        lambda path: path == linked_parent or original_probe(path),
    )

    with pytest.raises(ValueError, match="仓库内无链接"):
        repository_layout_packages(pyproject_path, repository_root=tmp_path)


def test_repository_layout_requires_real_package_initializer(tmp_path: Path) -> None:
    """canonical 顶级身份必须是普通包，不能因 initializer 缺失退化为 namespace。"""

    pyproject_path = _write_repository_layout(
        tmp_path,
        (("app", "src/app", "production", "wheel"),),
    )
    (tmp_path / "src/app/__init__.py").unlink()

    with pytest.raises(ValueError, match="__init__.py"):
        repository_layout_packages(pyproject_path, repository_root=tmp_path)


def test_repository_layout_rejects_linked_package_initializer(
    tmp_path: Path,
    symlink_path: Callable[[Path, Path], None],
) -> None:
    """initializer 不能通过符号链接把 canonical package 身份委托给另一文件。"""

    pyproject_path = _write_repository_layout(
        tmp_path,
        (("app", "src/app", "production", "wheel"),),
    )
    initializer = tmp_path / "src/app/__init__.py"
    real_initializer = tmp_path / "src/app/package_init.py"
    initializer.replace(real_initializer)
    symlink_path(initializer, Path(real_initializer.name))

    with pytest.raises(ValueError, match="__init__.py"):
        repository_layout_packages(pyproject_path, repository_root=tmp_path)


def test_layout_truth_files_must_be_inside_repository(tmp_path: Path) -> None:
    """注入配置路径也必须锚定可信仓库，不能从外部文件读取另一套布局或 import roots。"""

    repository_root = tmp_path / "repository"
    external_root = tmp_path / "external"
    repository_root.mkdir()
    external_root.mkdir()
    repository_pyproject = _write_repository_layout(
        repository_root,
        (("app", "src/app", "production", "wheel"),),
    )
    external_pyproject = _write_repository_layout(
        external_root,
        (("app", "src/app", "production", "wheel"),),
    )
    external_import_linter = external_root / ".importlinter"
    external_import_linter.write_text("[importlinter]\nroot_packages =\n    app\n", encoding="utf-8")

    with pytest.raises(ValueError, match="pyproject.toml 必须是仓库内无链接"):
        repository_layout_packages(external_pyproject, repository_root=repository_root)
    with pytest.raises(ValueError, match=".importlinter 必须是仓库内无链接"):
        mypy_validation_targets(
            external_import_linter,
            repository_root=repository_root,
            pyproject_path=repository_pyproject,
        )


def test_layout_truth_files_reject_symbolic_links(
    tmp_path: Path,
    symlink_path: Callable[[Path, Path], None],
) -> None:
    """pyproject 与 import-linter 真源自身不能是符号链接或 reparse point。"""

    repository_root = tmp_path / "repository"
    repository_root.mkdir()
    pyproject_path = _write_repository_layout(
        repository_root,
        (("app", "src/app", "production", "wheel"),),
    )
    real_pyproject = repository_root / "pyproject.real.toml"
    pyproject_path.replace(real_pyproject)
    symlink_path(pyproject_path, Path(real_pyproject.name))
    with pytest.raises(ValueError, match="pyproject.toml 必须是仓库内无链接"):
        repository_layout_packages(pyproject_path, repository_root=repository_root)

    pyproject_path.unlink()
    real_pyproject.replace(pyproject_path)
    real_import_linter = repository_root / "importlinter.real.ini"
    real_import_linter.write_text("[importlinter]\nroot_packages =\n    app\n", encoding="utf-8")
    linked_import_linter = repository_root / ".importlinter"
    symlink_path(linked_import_linter, Path(real_import_linter.name))
    with pytest.raises(ValueError, match=".importlinter 必须是仓库内无链接"):
        mypy_validation_targets(
            linked_import_linter,
            repository_root=repository_root,
            pyproject_path=pyproject_path,
        )


def test_mypy_and_coverage_targets_follow_repository_layout() -> None:
    """同一工作树中，mypy 检查全部包和测试，覆盖率采集生产与混合包以及根启动模块。"""
    candidates = git_candidate_files(ROOT)
    packages = repository_layout_packages()
    targets = mypy_validation_targets(candidate_files=candidates)
    assert targets == (*(package.source_path for package in packages), *SUPPLEMENTAL_MYPY_TARGETS)
    assert len(targets) == len(set(targets))
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["tool"]["mypy"]["platform"] == "linux"

    collection = coverage_collection_targets(candidate_files=candidates)
    assert collection == (
        *(str(ROOT / package.source_path) for package in packages if package.lifecycle in COVERAGE_LIFECYCLES),
        *(Path(module).stem for module in ROOT_PRODUCTION_PYTHON_MODULES),
    )
    assert next(package.lifecycle for package in packages if package.import_name == "scripts") == MIXED_LIFECYCLE
    assert str(ROOT / "tests") not in collection
    assert all(str(ROOT / package.source_path) not in collection for package in packages
               if package.lifecycle == DEVTOOLS_LIFECYCLE)


def test_repository_layout_rejects_unknown_lifecycle(tmp_path: Path) -> None:
    """未知生命周期不得被负向条件静默纳入产品验证范围。"""

    pyproject_path = _write_repository_layout(
        tmp_path,
        (("app", "src/app", "experimental", "wheel"),),
    )

    with pytest.raises(ValueError, match="lifecycle 不支持"):
        repository_layout_packages(pyproject_path, repository_root=tmp_path)


def test_coverage_file_closure_discovers_new_runtime_files_without_manual_lists(tmp_path: Path) -> None:
    """运行根新增 Python 文件必须自动进入覆盖率报告闭集。

    参数:
        tmp_path（Path）表示包含合成 import-linter 和源码候选的仓库根。
    """

    _write_repository_layout(
        tmp_path,
        (
            ("app", "src/app", "production", "wheel"),
            ("safe_upstream", "src/safe_upstream", "production", "wheel"),
        ),
    )
    (tmp_path / ".importlinter").write_text(
        "[importlinter]\nroot_packages =\n    app\n    safe_upstream\n",
        encoding="utf-8",
    )
    (tmp_path / "start.py").write_text("", encoding="utf-8")

    files = coverage_source_files(
        repository_root=tmp_path,
        candidate_files=(
            Path("src/app/__init__.py"),
            Path("src/app/new_runtime.py"),
            Path("src/safe_upstream/client.py"),
            Path("start.py"),
            Path("tests/test_ignored.py"),
        ),
    )

    assert files == (
        "src/app/__init__.py",
        "src/app/new_runtime.py",
        "src/safe_upstream/client.py",
        "start.py",
    )


def test_import_linter_root_reader_rejects_missing_duplicate_and_invalid_packages(tmp_path: Path) -> None:
    """运行根配置缺失、重复或指向未知包时必须失败关闭。"""

    missing_option = tmp_path / "missing-option.ini"
    duplicate = tmp_path / "duplicate.ini"
    invalid = tmp_path / "invalid.ini"
    keyword_name = tmp_path / "keyword.ini"
    mismatched = tmp_path / "mismatched.ini"
    pyproject_path = _write_repository_layout(
        tmp_path,
        (
            ("app", "src/app", "production", "wheel"),
            ("scripts", "scripts", "mixed", "repository-source"),
        ),
    )
    missing_option.write_text("[importlinter]\n", encoding="utf-8")
    duplicate.write_text("[importlinter]\nroot_packages =\n    app\n    app\n", encoding="utf-8")
    invalid.write_text("[importlinter]\nroot_packages =\n    app-api\n", encoding="utf-8")
    keyword_name.write_text("[importlinter]\nroot_packages =\n    class\n", encoding="utf-8")
    mismatched.write_text("[importlinter]\nroot_packages =\n    app\n", encoding="utf-8")

    for path, reason in ((missing_option, "缺少 root_packages"), (duplicate, "不得重复"),
                         (invalid, "必须是合法顶层包"), (keyword_name, "必须是合法顶层包")):
        with pytest.raises(ValueError, match=reason):
            mypy_validation_targets(
                path,
                repository_root=tmp_path,
                pyproject_path=pyproject_path,
            )
    with pytest.raises(ValueError, match="unlinted_packages"):
        mypy_validation_targets(
            mismatched,
            repository_root=tmp_path,
            pyproject_path=pyproject_path,
        )


def test_python_source_classification_is_reverse_discovered_and_closed(tmp_path: Path) -> None:
    """新增顶层 Python 包或根模块不得因未登记而逃出验证范围。"""

    packages_path = _write_repository_layout(
        tmp_path,
        (("app", "src/app", "production", "wheel"),),
    )
    (tmp_path / "tests").mkdir()
    (tmp_path / "src" / "app" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "tests" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "start.py").write_text("", encoding="utf-8")
    candidates = [Path("src/app/__init__.py"), Path("tests/__init__.py"), Path("start.py")]

    assert discover_top_level_python_sources(
        tmp_path,
        source_roots=("src/app", "tests"),
        candidate_files=candidates,
    ) == (
        ("src/app", "tests"),
        ("start.py",),
    )
    validate_python_source_classification(
        repository_root=tmp_path,
        pyproject_path=packages_path,
        candidate_files=candidates,
    )
    with pytest.raises(ValueError, match="未闭合"):
        validate_python_source_classification(
            repository_root=tmp_path,
            pyproject_path=packages_path,
            candidate_files=(*candidates, Path("src/unregistered/__init__.py")),
        )


def test_network_boundary_roots_reject_unclassified_python_package(
    tmp_path: Path,
) -> None:
    """安全出站门禁必须自行证明扫描根闭合，不能依赖先运行 mypy 目标门禁。"""

    pyproject_path = _write_repository_layout(
        tmp_path,
        (("app", "src/app", "production", "wheel"),),
    )
    (tmp_path / ".importlinter").write_text(
        "[importlinter]\nroot_packages =\n    app\n",
        encoding="utf-8",
    )
    for directory in (tmp_path / "tests", tmp_path / "src" / "unregistered"):
        directory.mkdir()
        (directory / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "src" / "app" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "start.py").write_text("", encoding="utf-8")
    candidates = (
        Path("src/app/__init__.py"),
        Path("tests/__init__.py"),
        Path("src/unregistered/__init__.py"),
        Path("start.py"),
    )

    with pytest.raises(ValueError, match="unclassified_roots=.*src/unregistered"):
        network_boundary_source_roots(
            repository_root=tmp_path,
            pyproject_path=pyproject_path,
            candidate_files=candidates,
        )


@pytest.mark.parametrize(
    ("source", "expected"),
    (
        ("import httpx\nhttpx.get('endpoint.invalid')\n", "禁止直接导入网络模块"),
        ("import httpx2\n", "禁止直接导入网络模块"),
        ("from httpx2 import AsyncClient as Client\nfactory = Client\nfactory()\n", "原始网络能力"),
        ("from httpx2 import AsyncHTTPTransport\nAsyncHTTPTransport()\n", "原始网络能力"),
        ("from mcp import Client\nClient('https://endpoint.invalid/mcp')\n", "原始网络能力"),
        ("from mcp.client.streamable_http import streamable_http_client\n", "原始网络能力"),
        (
            "import importlib\nclient = importlib.import_module('httpx')\n",
            "禁止使用动态导入",
        ),
        (
            "import runpy\nclient = runpy.run_module('requests')\n",
            "禁止使用动态导入",
        ),
        (
            "import runpy\nclient = runpy.run_path('network_client.py')\n",
            "禁止使用 exec/eval",
        ),
        (
            "import asyncio\nname = 'open_' + 'connection'\ngetattr(asyncio, name)()\n",
            "动态选择未分类能力",
        ),
        (
            "name = '__' + 'import__'\ngetattr(__builtins__, name)('socket')\n",
            "动态选择未分类能力",
        ),
        (
            "import asyncio\nname = 'open_' + 'connection'\nvars(asyncio)[name]()\n",
            "动态选择未分类能力",
        ),
        (
            "import subprocess\nsubprocess.run(['curl', 'endpoint.invalid'])\n",
            "执行网络命令",
        ),
        (
            "import subprocess\nruntime_url = input()\n"
            "command = ['git', 'clone', runtime_url]\nsubprocess.run(command)\n",
            "进程命令无法静态分类",
        ),
        (
            "import subprocess\nruntime_code = input()\nsubprocess.run(['python', '-c', runtime_code])\n",
            "执行网络命令",
        ),
        (
            "import subprocess\nruntime_code = input()\nsubprocess.run(['node', '-e', runtime_code])\n",
            "执行网络命令",
        ),
        (
            "import subprocess\ntool = 'python'\nruntime_code = input()\n"
            "command = [tool, '-c', runtime_code]\nsubprocess.run(command)\n",
            "进程命令无法静态分类",
        ),
        (
            "import subprocess\ndef Path(value): return 'git'\nsubprocess.run([Path('git'), 'status'])\n",
            "进程命令无法静态分类",
        ),
        (
            "import subprocess\ndef which(value): return 'git'\nsubprocess.run([which('git'), 'status'])\n",
            "进程命令无法静态分类",
        ),
        (
            "import subprocess\nimport sys\nclass Fake:\n    executable = 'git'\nsys = Fake()\n"
            "subprocess.run([sys.executable, 'status'])\n",
            "进程命令无法静态分类",
        ),
        (
            "import os\nimport subprocess\nsubprocess.run([os.environ['CLIENT'], 'endpoint.invalid'])\n",
            "进程命令无法静态分类",
        ),
        (
            "import os\nimport subprocess\n"
            "if os.environ.get('SAFE'):\n"
            "    command = ['git', 'status']\n"
            "else:\n"
            "    command = [os.environ['CLIENT'], 'endpoint.invalid']\n"
            "subprocess.run(command)\n",
            "进程命令无法静态分类",
        ),
        (
            "import subprocess\n" "command = ['git', 'status']\n" "def run(command):\n" "    subprocess.run(command)\n",
            "进程命令无法静态分类",
        ),
        (
            "import os\nimport subprocess\n"
            "command = ['git', 'status']\n"
            "def mutate():\n"
            "    global command\n"
            "    command = [os.environ['CLIENT'], 'endpoint.invalid']\n"
            "subprocess.run(command)\n",
            "进程命令无法静态分类",
        ),
        (
            "import os\nimport subprocess\n"
            "command = [os.environ['CLIENT'], 'endpoint.invalid']\n"
            "class Outer:\n"
            "    command = ['git', 'status']\n"
            "    class Inner:\n"
            "        subprocess.run(command)\n",
            "进程命令无法静态分类",
        ),
        ("import http.server\n", "禁止直接导入网络模块"),
        ("import socketserver\n", "禁止直接导入网络模块"),
        ("import socket\nsocket.create_connection(('example.invalid', 443))\n", "原始网络能力"),
    ),
)
def test_network_boundary_rejects_direct_dynamic_and_process_bypasses(
    tmp_path: Path,
    source: str,
    expected: str,
) -> None:
    """直接客户端、动态导入、原始 socket 与网络进程旁路均失败关闭。"""

    app = tmp_path / "app"
    app.mkdir()
    candidate = app / "probe.py"
    candidate.write_text(source, encoding="utf-8")

    failures = find_network_client_boundary_failures(
        tmp_path,
        candidate_files=(Path("app/probe.py"),),
        source_roots=("app",),
    )

    assert any(expected in failure for failure in failures), failures


def test_network_boundary_accepts_local_git_history_reads(tmp_path: Path) -> None:
    """冻结治理可读取本地提交图和对象，仍不开放任何远程 Git 子命令。"""

    app = tmp_path / "app"
    app.mkdir()
    candidate = app / "history.py"
    candidate.write_text(
        "import subprocess\n"
        "subprocess.run(['git', '-C', 'repository', 'rev-list', '--full-history', 'HEAD'])\n"
        "subprocess.run(['git', '-C', 'repository', 'cat-file', '-p', 'HEAD'])\n",
        encoding="utf-8",
    )

    failures = find_network_client_boundary_failures(
        tmp_path,
        candidate_files=(Path("app/history.py"),),
        source_roots=("app",),
    )

    assert failures == []


def test_network_boundary_accepts_current_python_process_identity(tmp_path: Path) -> None:
    """当前解释器作为 argv 可执行文件时必须能被静态分类为非网络进程。"""

    app = tmp_path / "app"
    app.mkdir()
    candidate = app / "probe.py"
    candidate.write_text(
        "import subprocess\nimport sys\nsubprocess.run([sys.executable, '-m', 'compileall'])\n",
        encoding="utf-8",
    )

    failures = find_network_client_boundary_failures(
        tmp_path,
        candidate_files=(Path("app/probe.py"),),
        source_roots=("app",),
    )

    assert failures == []


def test_network_boundary_accepts_exact_host_executable_resolver_result(tmp_path: Path) -> None:
    """精确宿主解析器返回的路径保留逻辑命令分类且允许绝对路径执行。"""

    app = tmp_path / "app"
    app.mkdir()
    candidate = app / "probe.py"
    candidate.write_text(
        "import subprocess\n"
        "from scripts.operations.edge_security.runtime import resolve_host_control_executable\n"
        "def inspect_host(environment):\n"
        "    executable = resolve_host_control_executable(environment, 'docker')\n"
        "    subprocess.run([executable.as_posix(), 'ps'])\n",
        encoding="utf-8",
    )

    failures = find_network_client_boundary_failures(
        tmp_path,
        candidate_files=(Path("app/probe.py"),),
        source_roots=("app", "scripts"),
    )

    assert failures == []


@pytest.mark.parametrize(
    "source",
    (
        (
            "import subprocess\n"
            "def resolve_host_control_executable(environment, executable): return executable\n"
            "path = resolve_host_control_executable({}, 'docker')\n"
            "subprocess.run([path.as_posix(), 'ps'])\n"
        ),
        (
            "import subprocess\n"
            "from scripts.operations.edge_security.runtime import resolve_host_control_executable\n"
            "def inspect_host(resolve_host_control_executable):\n"
            "    path = resolve_host_control_executable({}, 'docker')\n"
            "    subprocess.run([path.as_posix(), 'ps'])\n"
        ),
        (
            "import subprocess\n"
            "from scripts.operations.edge_security.runtime import resolve_host_control_executable\n"
            "def inspect_host(environment, executable):\n"
            "    path = resolve_host_control_executable(environment, executable)\n"
            "    subprocess.run([path.as_posix(), 'ps'])\n"
        ),
    ),
)
def test_network_boundary_rejects_unproved_host_executable_resolver_result(
    tmp_path: Path,
    source: str,
) -> None:
    """同名伪造、局部遮蔽和动态 executable 均不得获得受信路径分类。"""

    app = tmp_path / "app"
    app.mkdir()
    candidate = app / "probe.py"
    candidate.write_text(source, encoding="utf-8")

    failures = find_network_client_boundary_failures(
        tmp_path,
        candidate_files=(Path("app/probe.py"),),
        source_roots=("app",),
    )

    assert any("进程命令无法静态分类" in failure for failure in failures), failures


def test_network_boundary_rejects_unproved_host_path_even_inside_bounded_module(tmp_path: Path) -> None:
    """进程边界不得因模块、函数和参数同名就把任意绝对路径升级为受信命令。"""

    deploy = tmp_path / "deploy"
    app = tmp_path / "app"
    deploy.mkdir()
    app.mkdir()
    source = (
        "import subprocess\n"
        "def run_bounded_process(resolved_executable):\n"
        "    command = [resolved_executable.as_posix(), 'ps']\n"
        "    subprocess.Popen(command)\n"
    )
    (deploy / "bounded_subprocess.py").write_text(source, encoding="utf-8")
    (app / "probe.py").write_text(source, encoding="utf-8")

    bounded_failures = find_network_client_boundary_failures(
        tmp_path,
        candidate_files=(Path("deploy/bounded_subprocess.py"),),
        source_roots=("deploy",),
    )
    unregistered_failures = find_network_client_boundary_failures(
        tmp_path,
        candidate_files=(Path("app/probe.py"),),
        source_roots=("app",),
    )

    assert any("进程命令无法静态分类" in failure for failure in bounded_failures)
    assert any("进程命令无法静态分类" in failure for failure in unregistered_failures)


def test_network_boundary_isolates_process_aliases_between_functions(
    tmp_path: Path,
) -> None:
    """兄弟函数中的同名动态局部变量不能污染已闭合的安全命令作用域。"""

    app = tmp_path / "app"
    app.mkdir()
    candidate = app / "probe.py"
    candidate.write_text(
        "import os\nimport subprocess\n"
        "def unrelated():\n"
        "    command = [os.environ['CLIENT'], 'endpoint.invalid']\n"
        "    return command\n"
        "def inspect_repository():\n"
        "    command = ['git', 'status']\n"
        "    subprocess.run(command)\n",
        encoding="utf-8",
    )

    failures = find_network_client_boundary_failures(
        tmp_path,
        candidate_files=(Path("app/probe.py"),),
        source_roots=("app",),
    )

    assert failures == []


def test_system_package_execution_permission_does_not_extend_to_neighbor_or_importer(tmp_path: Path) -> None:
    """系统包安装仅授权原声明的一处 sink，相邻动态命令与外部借用均须拒绝。"""
    source = Path(__file__).resolve().parents[3] / "deploy/install_system_packages.py"
    relative = Path("deploy/install_system_packages.py")
    target = tmp_path / relative
    target.parent.mkdir()
    target.write_bytes(source.read_bytes())
    assert find_network_client_boundary_failures(
        tmp_path, candidate_files=(relative,), source_roots=("deploy",),
    ) == []
    with target.open("a", encoding="utf-8") as output:
        output.write("\ndef unrelated(arguments):\n    subprocess.run(arguments)\n")
    failures = find_network_client_boundary_failures(
        tmp_path, candidate_files=(relative,), source_roots=("deploy",),
    )
    assert any("进程命令无法静态分类" in failure for failure in failures)
    consumer = tmp_path / "app/probe.py"
    consumer.parent.mkdir()
    consumer.write_text("from deploy.install_system_packages import _run\n", encoding="utf-8")
    failures = find_network_client_boundary_failures(
        tmp_path, candidate_files=(relative, Path("app/probe.py")), source_roots=("deploy", "app"),
    )
    assert any("app/probe.py" in failure for failure in failures)


def test_concrete_network_capability_requires_registered_consumer(
    tmp_path: Path,
) -> None:
    """工作台服务与其他生产包一样受网络能力注册边界约束。"""

    safe = tmp_path / "src" / "safe_upstream"
    consumer = tmp_path / "src" / "lyraflock_server"
    safe.mkdir(parents=True)
    consumer.mkdir(parents=True)
    (safe / "__init__.py").write_text(
        "from safe_upstream.client import request_json\n__all__ = ('request_json',)\n",
        encoding="utf-8",
    )
    (safe / "client.py").write_text(
        "import httpx\n__all__ = ('request_json',)\ndef request_json(): return httpx.get\n",
        encoding="utf-8",
    )
    (consumer / "consumer.py").write_text(
        "from safe_upstream.client import request_json\n"
        "from safe_upstream.sdk_http import create_sdk_http_client\n",
        encoding="utf-8",
    )
    (safe / "sdk_http.py").write_text(
        "__all__ = ['Address', 'LimitedStream', 'SdkHttpPolicy', 'create_sdk_http_client']\n"
        "type Address = int\nclass LimitedStream: pass\nclass SdkHttpPolicy: pass\n"
        "def create_sdk_http_client(): pass\n",
        encoding="utf-8",
    )
    (consumer / "policy.py").write_text(
        "from safe_upstream.sdk_http import Address, LimitedStream, SdkHttpPolicy\n",
        encoding="utf-8",
    )
    candidates = (
        Path("src/safe_upstream/__init__.py"),
        Path("src/safe_upstream/client.py"),
        Path("src/safe_upstream/sdk_http.py"),
        Path("src/lyraflock_server/consumer.py"),
        Path("src/lyraflock_server/policy.py"),
    )

    failures = find_network_client_boundary_failures(
        tmp_path,
        candidate_files=candidates,
        source_roots=("src/safe_upstream", "src/lyraflock_server"),
    )

    assert not any("src/safe_upstream/client.py" in failure and "禁止直接导入" in failure for failure in failures)
    assert any("src/lyraflock_server/consumer.py" in failure for failure in failures)
    assert any("具体网络能力" in failure for failure in failures)
    assert any("safe_upstream.sdk_http 只能由固定边界消费者使用" in failure for failure in failures)
    assert not any("src/lyraflock_server/policy.py" in failure for failure in failures)


def test_network_boundary_classifies_contract_validators_as_non_network_and_rejects_unknown_dependency(
    tmp_path: Path,
) -> None:
    """离线契约、协议会话与 HTTP 数据对象明确归类，未知第三方包仍必须失败关闭。

    参数:
        tmp_path（Path）表示包含两个隔离生产候选模块的临时仓库根。
    """

    app = tmp_path / "app"
    app.mkdir()
    (app / "known.py").write_text(
        (
            "import errno\n"
            "import html\n"
            "import html.parser\n"
            "import jsonschema\n"
            "import markdown_it\n"
            "import markdown_it.token\n"
            "import mcp_types as types\n"
            "from httpx2 import AsyncByteStream, SyncByteStream, Request, Response\n"
            "from httpx2 import HTTPError, RequestError, ConnectError, ReadError, ReadTimeout\n"
            "from mcp.client.session import ClientSession\n"
            "from mcp.shared.exceptions import MCPError\n"
            "request_type = Request\nrequest = request_type('GET', 'https://endpoint.invalid')\n"
            "response = Response(200)\nerror = ReadError('bounded stream')\n"
            "capabilities = types.ClientCapabilities()\n"
            "import msvcrt\n"
            "import openapi_spec_validator\n"
            "import posixpath\n"
            "import queue\n"
            "import referencing\n"
            "import tarfile\n"
            "import xml.etree.ElementTree\n"
            "import yaml\n"
        ),
        encoding="utf-8",
    )
    (app / "unknown.py").write_text("import mystery_dependency\n", encoding="utf-8")

    known_failures = find_network_client_boundary_failures(
        tmp_path,
        candidate_files=(Path("app/known.py"),),
        source_roots=("app",),
    )
    unknown_failures = find_network_client_boundary_failures(
        tmp_path,
        candidate_files=(Path("app/unknown.py"),),
        source_roots=("app",),
    )

    assert known_failures == []
    assert any("未分类第三方依赖" in failure for failure in unknown_failures)


@pytest.mark.parametrize(
    ("module", "body", "allowed"),
    (
        ("windows_acl", "def _query_windows_acl():\n    from win32api import GetCurrentThread, CloseHandle\n", True),
        ("windows_acl", "def _query_windows_acl():\n    from pywintypes import error as NativeError\n", True),
        ("windows_acl", "def _parse_native_acl_rule():\n    from win32security import ConvertSidToStringSid\n", True),
        ("neighbor", "def _query_windows_acl():\n    from win32api import GetCurrentThread\n", False),
        ("windows_acl", "def unrelated():\n    from win32api import GetCurrentThread\n", False),
        ("windows_acl", "from win32api import GetCurrentThread\n", False),
        ("windows_acl", "def _query_windows_acl():\n    import win32api\n", False),
        ("windows_acl", "def _query_windows_acl():\n    from win32api import GetCurrentThread, WinExec\n", False),
        ("windows_acl", "def _query_windows_acl():\n    from win32security import SetNamedSecurityInfo\n", False),
        ("windows_acl", "def _parse_native_acl_rule():\n    from win32security import OpenProcessToken\n", False),
        ("windows_acl", "def _query_windows_acl():\n    def nested():\n"
                        "        from win32api import CloseHandle\n", False),
    ),
    ids=("current-token", "native-error", "ace-sid", "other-module", "other-function", "module-scope",
         "whole-module", "process-execution", "acl-mutation", "wrong-acl-role", "nested-function"),
)
def test_windows_acl_native_symbols_remain_scoped(
    tmp_path: Path, module: str, body: str, allowed: bool,
) -> None:
    """只读 ACL 原语只授予登记函数；其他原生能力、嵌套作用域和相邻模块仍拒绝。"""
    relative = Path("app/filesystem") / f"{module}.py"
    target = tmp_path / relative
    target.parent.mkdir(parents=True)
    target.write_text(body, encoding="utf-8")
    failures = find_network_client_boundary_failures(
        tmp_path, candidate_files=(relative,), source_roots=("app",),
    )
    assert (failures == []) is allowed
    if not allowed:
        assert any("未分类第三方依赖" in failure for failure in failures)


def test_embedding_client_factory_is_the_only_consumer_of_tei(tmp_path: Path) -> None:
    """三个装配入口只导入嵌入工厂，查询业务及装配层均不能直接调用 TEI。"""
    base = Path("src/knowledge_base")
    factory = "from knowledge_base.adapters.embedding_client import create_embedding_client_v1\n"
    client = "from knowledge_base.adapters.tei.client import FixedTeiEmbeddingClientV1\n"
    files = {
        "adapters/tei/client.py": "__all__ = ('FixedTeiEmbeddingClientV1',)\nclass FixedTeiEmbeddingClientV1: pass\n",
        "adapters/embedding_client.py": client + "__all__ = ('create_embedding_client_v1',)\n"
                                        "def create_embedding_client_v1(): return FixedTeiEmbeddingClientV1()\n",
        "adapters/build_runtime.py": factory,
        "composition.py": client + factory,
        "application/query/core.py": factory,
    }
    for name, body in files.items():
        path = tmp_path / base / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text(body, encoding="utf-8")
    failures = find_network_client_boundary_failures(
        tmp_path, candidate_files=tuple(base / name for name in files), source_roots=("src/knowledge_base",)
    )
    denied = [item for item in failures if "只能由固定边界消费者使用" in item]
    assert len(denied) == 2
    assert any("composition.py:1" in item and "tei.client" in item for item in denied)
    assert any("application/query/core.py:1" in item and "adapters.embedding_client" in item for item in denied)
