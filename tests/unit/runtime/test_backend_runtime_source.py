"""角色镜像运行源码闭包的安全行为测试。"""

from __future__ import annotations

import hashlib
import json
import os
import stat
from collections.abc import Callable
from pathlib import Path

import pytest

from agent_contracts.deployment.runtime_modules import (
    RUNTIME_MODULE_CONTRACT_VERSION,
    RUNTIME_SCRIPTS_DIRECTORY_MODE,
    RUNTIME_SCRIPTS_FILE_MODE,
    RuntimeModuleContract,
)
from scripts.operations.runtime import backend_runtime_source as runtime_source
from scripts.operations.runtime.backend_runtime_source import (
    BackendRuntimeSourceError,
    load_backend_runtime_source_contract,
    resolve_backend_runtime_source_files,
    stage_backend_runtime_sources,
)


def _repository(root: Path, *, entry_source: str = "import scripts.shared\n") -> Path:
    """创建只含当前 scripts package 与两个依赖的隔离源码根。

    参数:
        root（Path）表示最小 scripts package 与依赖源码写入的隔离仓库根目录。
        entry_source（str）表示隔离仓库入口脚本写入的 Python 源码。

    返回:
        Path: 创建只含当前 scripts package 与两个依赖的隔离源码根。
    """

    repository = root / "repository"
    package = repository / "scripts"
    nested = package / "nested"
    nested.mkdir(parents=True)
    (repository / "pyproject.toml").write_text(
        '''[[tool.lyraflock.repository-layout]]
import_name = "app"
source_path = "src/app"
lifecycle = "production"
distribution = "wheel"
[[tool.lyraflock.repository-layout]]
import_name = "scripts"
source_path = "scripts"
lifecycle = "mixed"
distribution = "repository-source"
[[tool.lyraflock.repository-layout]]
import_name = "deploy"
source_path = "deploy"
lifecycle = "production"
distribution = "repository-source"
[[tool.lyraflock.repository-layout]]
import_name = "local_fixture"
source_path = "tools/local_fixture"
lifecycle = "devtools"
distribution = "none"
[tool.uv.build-backend]
module-root = "src"
module-name = ["app"]
''',
        encoding="utf-8",
    )
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "entry.py").write_text(entry_source, encoding="utf-8")
    (package / "shared.py").write_text("VALUE = 1\n", encoding="utf-8")
    (nested / "__init__.py").write_text("", encoding="utf-8")
    (nested / "helper.py").write_text("VALUE = 2\n", encoding="utf-8")
    return repository


def _contract(repository: Path, payload: object | None = None) -> Path:
    """写入一个入口合同并返回其路径。

    参数:
        repository（Path）表示已经创建好最小源码形状的隔离仓库目录。
        payload（object | None）表示写入入口合同 JSON 的测试值；为空时使用完整合法合同。

    返回:
        Path: 写入一个入口合同并返回其路径。
    """

    contract = repository / "runtime-sources.json"
    value = (
        {
            "version": RUNTIME_MODULE_CONTRACT_VERSION,
            "entry_modules": ["scripts.entry"],
        }
        if payload is None
        else payload
    )
    contract.write_text(json.dumps(value), encoding="utf-8")
    return contract


def test_runtime_source_contract_rejects_partial_or_ambiguous_inputs(tmp_path: Path) -> None:
    """入口合同只接受当前格式、唯一键和非空安全模块闭集。"""

    repository = _repository(tmp_path)
    contract = _contract(repository)
    invalid_payloads: tuple[object, ...] = (
        [],
        {"version": 0, "entry_modules": ["scripts.entry"]},
        {"version": True, "entry_modules": ["scripts.entry"]},
        {"version": RUNTIME_MODULE_CONTRACT_VERSION, "entry_modules": []},
        {
            "version": RUNTIME_MODULE_CONTRACT_VERSION,
            "entry_modules": "scripts.entry",
        },
        {
            "version": RUNTIME_MODULE_CONTRACT_VERSION,
            "entry_modules": ["app.entry"],
        },
        {
            "version": RUNTIME_MODULE_CONTRACT_VERSION,
            "entry_modules": [1],
        },
        {
            "version": RUNTIME_MODULE_CONTRACT_VERSION,
            "entry_modules": ["scripts.entry", "scripts.entry"],
        },
        {
            "version": RUNTIME_MODULE_CONTRACT_VERSION,
            "entry_modules": ["scripts.entry"],
            "unexpected": True,
        },
    )
    for payload in invalid_payloads:
        contract.write_text(json.dumps(payload), encoding="utf-8")
        with pytest.raises(BackendRuntimeSourceError):
            load_backend_runtime_source_contract(contract)

    contract.write_text(
        '{"version":1,"version":1,"entry_modules":["scripts.entry"]}',
        encoding="utf-8",
    )
    with pytest.raises(BackendRuntimeSourceError, match="重复 key"):
        load_backend_runtime_source_contract(contract)

    contract.unlink()
    contract.mkdir()
    with pytest.raises(BackendRuntimeSourceError, match="普通文件"):
        load_backend_runtime_source_contract(contract)


def test_runtime_source_stage_follows_only_static_scripts_import_closure(tmp_path: Path) -> None:
    """绝对、相对和 from-import 依赖进入闭包，非 scripts 包不被重复复制。"""

    repository = _repository(
        tmp_path,
        entry_source=(
            "import json\n"
            "import scripts.shared\n"
            "from scripts.nested import helper\n"
            "from .nested import helper as relative_helper\n"
        ),
    )
    (repository / "scripts/nested/helper.py").write_text("from .. import shared\n", encoding="utf-8")
    contract = _contract(repository)
    output = tmp_path / "staged"

    sources = stage_backend_runtime_sources(repository, contract, output)

    assert sources == (
        Path("scripts/__init__.py"),
        Path("scripts/entry.py"),
        Path("scripts/nested/__init__.py"),
        Path("scripts/nested/helper.py"),
        Path("scripts/shared.py"),
    )
    manifest = json.loads((output / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["version"] == RUNTIME_MODULE_CONTRACT_VERSION
    assert manifest["staging_modules"] == ["scripts.entry"]
    assert manifest["files"] == [
        {
            "path": path.relative_to("scripts").as_posix(),
            "sha256": hashlib.sha256((repository / path).read_bytes()).hexdigest(),
        }
        for path in sources
    ]
    assert all((output / path).read_bytes() == (repository / path).read_bytes() for path in sources)


@pytest.mark.parametrize("import_source", ("import deploy.knowledge_base", "from local_fixture import api"))
def test_runtime_source_rejects_other_repository_distributions(tmp_path: Path, import_source: str) -> None:
    """角色源码不能借非 scripts 导入绕过 repository-source 与开发包的交付边界。"""

    repository = _repository(tmp_path, entry_source=import_source)
    with pytest.raises(BackendRuntimeSourceError, match="越界仓库包"):
        stage_backend_runtime_sources(repository, _contract(repository), tmp_path / "staged")


def test_runtime_source_accepts_wheel_and_external_imports_in_partial_source(tmp_path: Path) -> None:
    """构建源码不依赖开发工具配置或其他包实体，仍按完整布局声明分类导入。"""

    repository = _repository(tmp_path, entry_source="import app.runtime\nfrom httpx import Client\n")
    sources = stage_backend_runtime_sources(repository, _contract(repository), tmp_path / "staged")
    assert sources == (Path("scripts/__init__.py"), Path("scripts/entry.py"))


@pytest.mark.skipif(os.name == "nt", reason="Windows chmod 不提供 POSIX directory mode 语义")
def test_runtime_source_stage_normalizes_directory_modes_after_umask(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """输出根与递归 package 目录不能继承构建进程的收窄 umask。"""

    repository = _repository(tmp_path)
    contract = _contract(repository)
    output = tmp_path / "staged"
    original_mkdir = Path.mkdir

    def mkdir_with_restrictive_umask(
        path: Path,
        mode: int = 0o777,
        parents: bool = False,
        exist_ok: bool = False,
    ) -> None:
        original_mkdir(
            path,
            mode=mode & 0o700,
            parents=parents,
            exist_ok=exist_ok,
        )

    monkeypatch.setattr(Path, "mkdir", mkdir_with_restrictive_umask)
    sources = stage_backend_runtime_sources(repository, contract, output)

    directories = (output, output / "scripts")
    assert all(
        stat.S_IMODE(path.stat().st_mode) == RUNTIME_SCRIPTS_DIRECTORY_MODE
        for path in directories
    )
    assert all(stat.S_IMODE((output / path).stat().st_mode) == RUNTIME_SCRIPTS_FILE_MODE for path in sources)



def test_runtime_source_resolution_traverses_package_initializer_dependencies(tmp_path: Path) -> None:
    """入口每一级会执行的 package 初始化模块必须进入同一静态依赖闭包。"""

    repository = _repository(tmp_path, entry_source="VALUE = 1\n")
    scripts = repository / "scripts"
    beta = scripts / "alpha" / "beta"
    beta.mkdir(parents=True)
    (scripts / "__init__.py").write_text("import scripts.root_dependency\n", encoding="utf-8")
    (scripts / "root_dependency.py").write_text("VALUE = 1\n", encoding="utf-8")
    (scripts / "alpha" / "__init__.py").write_text(
        "import scripts.alpha.alpha_dependency\n",
        encoding="utf-8",
    )
    (scripts / "alpha" / "alpha_dependency.py").write_text("VALUE = 2\n", encoding="utf-8")
    (beta / "__init__.py").write_text(
        "import scripts.alpha.beta.beta_dependency\n",
        encoding="utf-8",
    )
    (beta / "beta_dependency.py").write_text("VALUE = 3\n", encoding="utf-8")
    (beta / "entry.py").write_text("VALUE = 4\n", encoding="utf-8")

    sources = resolve_backend_runtime_source_files(
        repository,
        RuntimeModuleContract(
            version=RUNTIME_MODULE_CONTRACT_VERSION,
            entry_modules=("scripts.alpha.beta.entry",),
        ),
    )

    assert sources == (
        Path("scripts/__init__.py"),
        Path("scripts/alpha/__init__.py"),
        Path("scripts/alpha/alpha_dependency.py"),
        Path("scripts/alpha/beta/__init__.py"),
        Path("scripts/alpha/beta/beta_dependency.py"),
        Path("scripts/alpha/beta/entry.py"),
        Path("scripts/root_dependency.py"),
    )


def test_runtime_source_resolution_rejects_dynamic_import_in_package_initializer(tmp_path: Path) -> None:
    """package 初始化模块不得绕过入口模块使用的动态 import 拒绝流程。"""

    repository = _repository(tmp_path, entry_source="VALUE = 1\n")
    (repository / "scripts" / "__init__.py").write_text(
        'loader = __import__\nloader("scripts.shared")\n',
        encoding="utf-8",
    )

    with pytest.raises(BackendRuntimeSourceError, match="禁止动态 import"):
        resolve_backend_runtime_source_files(
            repository,
            RuntimeModuleContract(
                version=RUNTIME_MODULE_CONTRACT_VERSION,
                entry_modules=("scripts.entry",),
            ),
        )


@pytest.mark.parametrize(
    "entry_source",
    (
        "import scripts.missing\n",
        "from ..app import main\n",
        "from .. import app\n",
        "def broken(:\n",
    ),
    ids=("missing", "relative-escape", "relative-empty-module-escape", "syntax"),
)
def test_runtime_source_resolution_fails_closed_on_unresolvable_imports(
    tmp_path: Path,
    entry_source: str,
) -> None:
    """缺失模块、越过 scripts 根的相对 import 与语法损坏不得形成发布闭包。"""

    repository = _repository(tmp_path, entry_source=entry_source)
    contract = RuntimeModuleContract(
        version=RUNTIME_MODULE_CONTRACT_VERSION,
        entry_modules=("scripts.entry",),
    )
    with pytest.raises(BackendRuntimeSourceError):
        resolve_backend_runtime_source_files(repository, contract)


@pytest.mark.parametrize(
    "entry_source",
    (
        'import importlib as loader\nloader.import_module("scripts.shared")\n',
        'import builtins as runtime\nruntime.__import__("scripts.shared")\n',
        'from importlib import import_module as load\nload("scripts.shared")\n',
        'from importlib import __import__ as load\nload("scripts.shared")\n',
        'from importlib import __dict__ as namespace\nnamespace["import_module"]("scripts.shared")\n',
        'from importlib.resources import files\nfiles("scripts.shared")\n',
        'import runpy\ndef load_later():\n    return runpy.run_module("scripts.shared")\n',
        'from pkgutil import resolve_name\ndef load_later():\n    return resolve_name("scripts.shared")\n',
        'from builtins import eval as evaluate\nevaluate("__import__(\\"scripts.shared\\")")\n',
        '__import__("scripts.shared")\n',
        '__builtins__["__import__"]("scripts.shared")\n',
        'eval("__import__(\\"scripts.shared\\")")\n',
        'import sys\ndef load_later():\n    return sys.modules["builtins"].__import__("scripts.shared")\n',
        'def load_later():\n    return globals()["__builtins__"]["__import__"]("scripts.shared")\n',
        'import sys as runtime\ndef load_later():\n    return '
        'getattr(runtime, "modules")["builtins"].__import__("scripts.shared")\n',
        'import sys as runtime\ndef load_later():\n    return '
        'vars(runtime)["modules"]["builtins"].__import__("scripts.shared")\n',
        'from sys import modules as loaded\ndef load_later():\n    return '
        'loaded["builtins"].__import__("scripts.shared")\n',
        'def load_later():\n    return __loader__.load_module("scripts.shared")\n',
        'def load_later():\n    return locals()["__builtins__"]["__import__"]("scripts.shared")\n',
        'def load_later():\n    return vars().get("__builtins__")["__import__"]("scripts.shared")\n',
    ),
    ids=(
        "importlib-module",
        "builtins-module",
        "importlib-callable",
        "importlib-dunder-callable",
        "importlib-namespace",
        "importlib-submodule-callable",
        "runpy-delayed-call",
        "pkgutil-delayed-call",
        "builtins-reflection",
        "builtin-name",
        "builtins-namespace-name",
        "builtin-eval",
        "sys-modules-delayed",
        "globals-builtins-delayed",
        "getattr-sys-modules",
        "vars-sys-modules",
        "from-sys-modules",
        "module-loader",
        "locals-builtins",
        "vars-builtins-get",
    ),
)
def test_runtime_source_resolution_rejects_dynamic_imports(
    tmp_path: Path,
    entry_source: str,
) -> None:
    """动态 import 不能绕过静态角色闭包并把缺失推迟到容器运行期。"""

    repository = _repository(tmp_path, entry_source=entry_source)
    contract = RuntimeModuleContract(
        version=RUNTIME_MODULE_CONTRACT_VERSION,
        entry_modules=("scripts.entry",),
    )

    with pytest.raises(BackendRuntimeSourceError, match="禁止动态 import"):
        resolve_backend_runtime_source_files(repository, contract)


def test_runtime_source_resolution_rejects_module_file_package_ambiguity(tmp_path: Path) -> None:
    """同一模块同时存在文件和 package 时必须失败，避免镜像内容依赖解释器选择。"""

    repository = _repository(tmp_path, entry_source="import scripts.ambiguous\n")
    scripts = repository / "scripts"
    (scripts / "ambiguous.py").write_text("VALUE = 1\n", encoding="utf-8")
    ambiguous_package = scripts / "ambiguous"
    ambiguous_package.mkdir()
    (ambiguous_package / "__init__.py").write_text("VALUE = 2\n", encoding="utf-8")

    with pytest.raises(BackendRuntimeSourceError, match="不唯一"):
        resolve_backend_runtime_source_files(
            repository,
            RuntimeModuleContract(
                version=RUNTIME_MODULE_CONTRACT_VERSION,
                entry_modules=("scripts.entry",),
            ),
        )


def test_runtime_source_resolution_rejects_repository_root_link_alias(
    tmp_path: Path,
    symlink_path: Callable[[Path, Path], None],
) -> None:
    """仓库根自身或其路径链经过链接时不得伪装成受信源码根。"""

    repository = _repository(tmp_path / "real")
    alias = tmp_path / "repository-alias"
    symlink_path(alias, repository)

    with pytest.raises(BackendRuntimeSourceError, match="仓库根结构非法"):
        resolve_backend_runtime_source_files(
            alias,
            RuntimeModuleContract(
                version=RUNTIME_MODULE_CONTRACT_VERSION,
                entry_modules=("scripts.entry",),
            ),
        )


def test_runtime_source_stage_never_overlays_output_or_reads_external_contract(tmp_path: Path) -> None:
    """发布只能创建全新目录，合同也必须与源码同属已验证仓库。"""

    repository = _repository(tmp_path)
    contract = _contract(repository)
    output = tmp_path / "existing"
    output.mkdir()
    sentinel = output / "sentinel"
    sentinel.write_text("keep", encoding="utf-8")
    with pytest.raises(BackendRuntimeSourceError, match="尚不存在"):
        stage_backend_runtime_sources(repository, contract, output)
    assert sentinel.read_text(encoding="utf-8") == "keep"

    external_contract = tmp_path / "external.json"
    external_contract.write_text(contract.read_text(encoding="utf-8"), encoding="utf-8")
    with pytest.raises(BackendRuntimeSourceError, match="仓库根内"):
        stage_backend_runtime_sources(repository, external_contract, tmp_path / "unused")


def test_runtime_source_stage_preserves_output_created_during_mkdir_race(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """exists 后由竞争者抢先创建的输出目录及其内容不得被失败清理删除。"""

    repository = _repository(tmp_path)
    contract = _contract(repository)
    output = tmp_path / "raced-output"
    sentinel = output / "concurrent-owner.txt"
    original_mkdir = Path.mkdir
    race_injected = False

    def mkdir_after_concurrent_create(
        path: Path,
        mode: int = 0o777,
        parents: bool = False,
        exist_ok: bool = False,
    ) -> None:
        """在最终 mkdir 前创建竞争目录，再执行原调用以触发 FileExistsError。"""

        nonlocal race_injected
        if path == output and not race_injected:
            race_injected = True
            original_mkdir(path, mode=mode, parents=parents, exist_ok=exist_ok)
            sentinel.write_text("keep", encoding="utf-8")
        original_mkdir(path, mode=mode, parents=parents, exist_ok=exist_ok)

    monkeypatch.setattr(Path, "mkdir", mkdir_after_concurrent_create)

    with pytest.raises(BackendRuntimeSourceError, match="无法发布"):
        stage_backend_runtime_sources(repository, contract, output)

    assert sentinel.read_text(encoding="utf-8") == "keep"


def test_runtime_source_stage_preserves_replacement_after_owned_identity_drifts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """本次创建的输出路径被替换后，失败清理不得递归删除替换目录。"""

    repository = _repository(tmp_path)
    contract = _contract(repository)
    output = tmp_path / "replaced-output"
    displaced_output = tmp_path / "displaced-owned-output"
    sentinel = output / "replacement-owner.txt"

    def replace_output_then_fail(*_args: object, **_kwargs: object) -> None:
        """移走本次目录、放入另一目录并模拟首个源码复制失败。"""

        output.rename(displaced_output)
        output.mkdir()
        sentinel.write_text("keep", encoding="utf-8")
        raise OSError("synthetic copy failure")

    monkeypatch.setattr(runtime_source, "_copy_runtime_source", replace_output_then_fail)

    with pytest.raises(BackendRuntimeSourceError, match="无法发布"):
        stage_backend_runtime_sources(repository, contract, output)

    assert sentinel.read_text(encoding="utf-8") == "keep"


@pytest.mark.parametrize("failure", ("copy-error", "source-link"))
def test_runtime_source_stage_removes_owned_output_when_identity_still_matches(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    symlink_path: Callable[[Path, Path], None],
    failure: str,
) -> None:
    """复制错误或源在预检后变为链接时，清除自身输出且不得改变链接目标。"""

    repository = _repository(tmp_path)
    contract = _contract(repository)
    output = tmp_path / "owned-output"
    external = tmp_path / "external.py"
    external.write_bytes(b"EXTERNAL = True\n")
    external.chmod(0o600)
    original_mode = stat.S_IMODE(external.stat().st_mode)
    replacement = tmp_path / "replacement.py"
    if failure == "source-link":
        symlink_path(replacement, external)
    original_copy = runtime_source._copy_runtime_source

    def fail_copy(source: Path, destination: Path) -> str:
        """在最后一次路径预检后注入 I/O 错误或源链接替换。"""

        if failure == "copy-error":
            raise OSError("synthetic copy failure")
        if replacement.is_symlink():
            source.unlink()
            replacement.replace(source)
        return original_copy(source, destination)

    monkeypatch.setattr(runtime_source, "_copy_runtime_source", fail_copy)

    with pytest.raises(BackendRuntimeSourceError, match="无法发布"):
        stage_backend_runtime_sources(repository, contract, output)

    assert not output.exists()
    assert external.read_bytes() == b"EXTERNAL = True\n"
    assert stat.S_IMODE(external.stat().st_mode) == original_mode
