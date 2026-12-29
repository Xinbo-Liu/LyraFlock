"""验证网络客户端治理器的符号、别名和静态命令求值边界。"""

from __future__ import annotations

import ast
from collections.abc import Iterator, Mapping
from dataclasses import replace
from pathlib import Path

import pytest

from scripts.common.repository_files import validated_candidate_batch
from scripts.common.repository_layout import REPOSITORY_ROOT
from scripts.governance import check_network_client_boundary as boundary


def _expression(source: str) -> ast.expr:
    """解析单个测试表达式。

    参数:
        source（str）表示只包含一个 Python 表达式的源码。

    返回:
        ast.expr: 表达式语法树根。
    """

    return ast.parse(source, mode="eval").body


def _import_statement(source: str) -> ast.Import | ast.ImportFrom:
    """解析单个 import 测试语句。

    参数:
        source（str）表示只包含一条 import 的源码。

    返回:
        ast.Import | ast.ImportFrom: 已确认类型的 import 语法树节点。
    """

    statement = ast.parse(source).body[0]
    assert isinstance(statement, ast.Import | ast.ImportFrom)
    return statement


@pytest.mark.parametrize(
    ("source", "expected"),
    (
        ("'one'", "one"),
        ("'one' + 'two'", "onetwo"),
        ("'one' + runtime", None),
        ("f'plain'", "plain"),
        ("f'{runtime}'", None),
        ("1", None),
    ),
)
def test_constant_string_rejects_dynamic_fragments(
    source: str,
    expected: str | None,
) -> None:
    """字符串求值只折叠常量、常量加法和无插值 f-string。"""

    assert boundary._constant_string(_expression(source)) == expected


def test_import_bindings_resolve_absolute_relative_alias_and_star() -> None:
    """import 绑定解析绝对/相对/别名并拒绝越过包顶层和 star。"""

    assert boundary._import_bindings(
        _import_statement("import package.module"),
        package_name="current.package",
    ) == {"package": {"package"}}
    assert boundary._import_bindings(
        _import_statement("import other.module as alias"),
        package_name="current.package",
    ) == {"alias": {"other.module"}}

    assert boundary._import_bindings(
        _import_statement("from .transport import Client as LocalClient"),
        package_name="current.package",
    ) == {"LocalClient": {"current.package.transport.Client"}}
    assert (
        boundary._import_bindings(
            _import_statement("from .transport import *"),
            package_name="current.package",
        )
        == {}
    )
    assert boundary._import_bindings(
        _import_statement("from ..transport import Client"),
        package_name="current.package",
    ) == {"Client": {"current.transport.Client"}}
    for package_name, source in (
        ("", "from .transport import Client"),
        ("current", "from ..transport import Client"),
        ("current.package", "from ...transport import Client"),
        ("current", "from ....transport import Client"),
    ):
        assert boundary._import_bindings(_import_statement(source), package_name=package_name) == {}, (
            package_name,
            source,
        )
    empty_absolute = ast.ImportFrom(
        module=None,
        names=[ast.alias(name="Client")],
        level=0,
    )
    assert (
        boundary._import_bindings(
            empty_absolute,
            package_name="current",
        )
        == {}
    )


@pytest.mark.parametrize(
    ("source", "expected"),
    (
        ("client", {"transport.client"}),
        ("client.send", {"transport.client.send"}),
        ("__import__", {"__import__"}),
        ("__builtins__", {"builtins"}),
        (
            "getattr(client, 'send')",
            {"transport.client.send"},
        ),
        ("getattr(client, dynamic)", set()),
        ("getattr(unknown, 'exec')", {"exec"}),
        (
            "client.__dict__['send']",
            {"transport.client.send"},
        ),
        (
            "vars(client)['send']",
            {"transport.client.send"},
        ),
        ("unknown['import_module']", {"importlib.import_module"}),
        ("runtime()", set()),
        ("42", set()),
    ),
)
def test_expression_path_resolution_closes_dynamic_escape_forms(
    source: str,
    expected: set[str],
) -> None:
    """符号解析覆盖名称、属性、getattr、字典和 vars 访问。"""

    assert (
        boundary._resolve_expression_paths(
            _expression(source),
            {"client": {"transport.client"}},
        )
        == expected
    )


def test_network_boundary_validates_the_original_inputs_before_returning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """未参与 Python 解析的候选发生变化时，整批扫描结果仍须作废。"""
    source, note = Path("app/probe.py"), Path("app/note.txt")
    (tmp_path / source.parent).mkdir()
    (tmp_path / source).write_text("value = 1\n", encoding="utf-8")
    (tmp_path / note).write_bytes(b"original")
    candidates = (source, note)
    batch = validated_candidate_batch(tmp_path, candidates)
    monkeypatch.setattr(boundary, "validated_candidate_batch", lambda *_: batch)
    (tmp_path / note).write_bytes(b"changed after capture")

    with pytest.raises(ValueError, match=r"app/note\.txt"):
        boundary.find_network_client_boundary_failures(tmp_path, candidate_files=candidates, source_roots=("app",))


def test_canonical_module_paths_derive_from_injected_source_roots() -> None:
    """网络门禁不得内置正式或开发源码目录前缀。"""

    roots = (Path("python/alpha"), Path("tooling/packages/demo"), Path("operations"))

    assert boundary._canonical_repository_source_path(
        Path("python/alpha/client.py"), roots
    ) == Path("alpha/client.py")
    assert boundary._canonical_repository_source_path(
        Path("tooling/packages/demo/__init__.py"), roots
    ) == Path("demo/__init__.py")
    assert boundary._source_root_import_name("tooling/packages/demo") == "demo"


def test_symbol_binding_fixed_point_propagates_only_simple_names() -> None:
    """符号绑定通过固定点传播多级简单别名，忽略属性目标和空值。"""

    tree = ast.parse(
        """
import importlib as loader
second = first
first = loader.import_module
holder.value = second
typed: object
def local():
    nested = second
"""
    )
    module_bindings = boundary._collect_symbol_bindings(
        tree,
        module_only=True,
        package_name="package.module",
    )
    assert module_bindings == {
        "loader": {"importlib"},
        "first": {"importlib.import_module"},
        "second": {"importlib.import_module"},
    }

    all_bindings = boundary._collect_symbol_bindings(
        tree,
        module_only=False,
        package_name="package.module",
    )
    assert all_bindings == {**module_bindings, "nested": {"importlib.import_module"}}


@pytest.mark.parametrize("source", (
    "import package as root\nroot = root.child",
    "import package as root\nalias = root.child\nroot = alias",
    "alias = getattr(alias, 'exec')",
    "import package as root\nalias = vars(root)['child']\nroot = alias",
))
def test_symbol_binding_rejects_reachable_path_growth_cycles(source: str) -> None:
    """已绑定名称反复追加属性会无限增长，不能因静态分析而挂起准出。"""

    with pytest.raises(ValueError, match=r"^\d+: 符号别名路径循环增长"):
        boundary._collect_symbol_bindings(ast.parse(source), module_only=True, package_name="package.module")


@pytest.mark.parametrize(("source", "expected"), (
    ("import package as root\nalias = root\nroot = alias", {"root": {"package"}, "alias": {"package"}}),
    ("alias = root.child\nroot = alias", {}),
    ("import asyncio as root\nroot = root.get_event_loop()", {"root": {"asyncio", "asyncio.loop"}}),
))
def test_symbol_binding_keeps_finite_cycles(source: str, expected: dict[str, set[str]]) -> None:
    """等值别名、未绑定的环和有限工厂映射保持原固定点语义。"""

    assert boundary._collect_symbol_bindings(
        ast.parse(source), module_only=True, package_name="package.module",
    ) == expected


@pytest.mark.parametrize(
    ("source", "expected"),
    (
        ("'curl'", "curl"),
        ("Path('curl')", None),
        ("shutil.which('curl')", None),
        ("Path('one', 'two')", None),
        ("Path(value)", None),
        ("unknown('curl')", None),
        ("['curl', 'argument']", "curl"),
        ("['sh', '-c', 'curl example.invalid']", "sh -c curl example.invalid"),
        ("['sh', dynamic]", None),
        ("[]", None),
        ("runtime", None),
    ),
)
def test_static_command_text_distinguishes_argv_from_shell_text(
    source: str,
    expected: str | None,
) -> None:
    """静态命令只分类普通 argv 首项，shell argv 必须全部静态。"""

    assert boundary._static_command_text(_expression(source)) == expected


def test_static_command_aliases_and_candidates_close_combinations() -> None:
    """命令别名固定点传播，并限制 shell 组合爆炸。"""

    tree = ast.parse(
        """
tool = "curl"
alias = tool
shell = "sh"
flag = "-c"
command = "curl example.invalid"
typed: str
holder.value = command
"""
    )
    scope_index = boundary._build_command_scope_index(tree)
    aliases = boundary._static_command_aliases_by_scope(scope_index)[tree]
    assert aliases["alias"] == frozenset({"curl"})
    assert boundary._static_command_candidates(
        _expression("alias"),
        aliases,
    ) == frozenset({"curl"})
    assert boundary._static_command_candidates(
        _expression("[shell, flag, command]"),
        aliases,
    ) == frozenset({"sh -c curl example.invalid"})
    assert boundary._static_command_candidates(
        _expression("['curl', dynamic]"),
        aliases,
    ) == frozenset({"curl"})
    assert (
        boundary._static_command_candidates(
            _expression("[shell, dynamic]"),
            aliases,
        )
        == frozenset()
    )
    assert (
        boundary._static_command_candidates(
            _expression("runtime()"),
            aliases,
        )
        == frozenset()
    )

    many = {
        "shell": frozenset({"sh"}),
        "first": frozenset(f"one-{index}" for index in range(9)),
        "second": frozenset(f"two-{index}" for index in range(9)),
    }
    assert (
        boundary._static_command_candidates(
            _expression("[shell, first, second]"),
            many,
        )
        == frozenset()
    )


@pytest.mark.parametrize(
    ("argv", "accepted"),
    (
        ('["sudo", "-n", "--", "/usr/local/libexec/lyraflock-workbench/read-preview", "scope"]', True),
        ('["sudo", "-n", "--", "curl", "https://example.invalid"]', False),
        ('["sudo", "-n", "--", command]', False),
        ('["sudo", "-n", "curl", "https://example.invalid"]', False),
        ('["setpriv", "--", "curl", "https://example.invalid"]', False),
    ),
)
def test_direct_process_wrapper_requires_classified_nested_command(argv: str, accepted: bool) -> None:
    """直接 sudo/setpriv 不能只凭 wrapper 身份隐藏未登记的第二层可执行文件。"""

    findings = _execution_findings(
        f"import subprocess\nsubprocess.run({argv})\n",
        "ordinary.runtime",
    )
    assert (findings == ()) is accepted


def test_static_command_aliases_resolve_deferred_host_command_expression() -> None:
    """argv 先出现于分支、受信路径后赋值时仍应以固定点收敛，参数名不能构成信任依据。"""

    tree = ast.parse(
        """
import sys
from scripts.operations.edge_security.runtime import resolve_host_control_executable

def launch(selector, environment, arguments):
    if selector == "python":
        command = [sys.executable, *arguments]
    else:
        if selector == "git":
            resolved = resolve_host_control_executable(environment, "git")
        else:
            resolved = resolve_host_control_executable(environment, "docker")
        command = [resolved.as_posix(), *arguments]
    return command
"""
    )
    scope_index = boundary._build_command_scope_index(tree)
    aliases_by_scope = boundary._static_command_aliases_by_scope(
        scope_index,
        allow_current_python=True,
        trusted_host_resolver_names=frozenset({"resolve_host_control_executable"}),
    )
    launch_scope = next(
        scope
        for scope in scope_index.members
        if isinstance(scope, ast.FunctionDef) and scope.name == "launch"
    )

    assert aliases_by_scope[launch_scope]["command"] == frozenset(
        {"current-python-runtime", "git", "docker"}
    )


def test_static_command_aliases_accept_only_unshadowed_registered_command_factory() -> None:
    """封闭命令 factory 只把本模块未遮蔽调用结果的 argv 分类为固定可执行文件。"""

    tree = ast.parse(
        """
def _docker_command_v1(binary, arguments):
    return object()

def launch():
    command = _docker_command_v1('/usr/bin/docker', ('inspect',))
    return command.argv

def shadowed(_docker_command_v1):
    command = _docker_command_v1('/tmp/arbitrary', ('endpoint.invalid',))
    return command.argv
"""
    )
    scope_index = boundary._build_command_scope_index(tree)
    aliases_by_scope = boundary._static_command_aliases_by_scope(
        scope_index,
        trusted_process_factory_executables={"_docker_command_v1": "docker"},
    )
    scopes = {
        scope.name: scope
        for scope in scope_index.members
        if isinstance(scope, ast.FunctionDef) and scope.name in {"launch", "shadowed"}
    }

    assert aliases_by_scope[scopes["launch"]]["command"] == frozenset({"docker"})
    assert boundary._static_command_candidates(
        _expression("command.argv"),
        aliases_by_scope[scopes["launch"]],
    ) == frozenset({"docker"})
    assert aliases_by_scope[scopes["shadowed"]]["command"] == frozenset(
        {boundary._UNCLASSIFIED_COMMAND}
    )


def test_registered_command_factory_requires_one_unrebound_top_level_definition() -> None:
    """登记名若缺失、嵌套或在模块级被重绑，不得获得命令身份。"""

    clean = ast.parse("def _docker_command_v1():\n    return object()\n")
    rebound = ast.parse(
        "def _docker_command_v1():\n    return object()\n_docker_command_v1 = external\n"
    )
    module_name = "runtime_control.docker"

    assert boundary._trusted_process_factories_for_module(
        clean,
        boundary._build_command_scope_index(clean),
        module_name,
    ) == {"_docker_command_v1": "docker"}
    assert boundary._trusted_process_factories_for_module(
        rebound,
        boundary._build_command_scope_index(rebound),
        module_name,
    ) == {}


@pytest.mark.parametrize(
    ("source", "expected"),
    (
        ("__all__ = ['public', 'second']", frozenset({"public", "second"})),
        ("pass", None),
        ("__all__ = dynamic", None),
        ("__all__ = ['public', '_private']", None),
        ("__all__ = ['public', 'public']", None),
        ("__all__ = ['public']\n__all__ = ['second']", None),
    ),
)
def test_literal_all_exports_requires_one_unique_public_literal_set(
    source: str,
    expected: frozenset[str] | None,
) -> None:
    """`__all__` 只接受唯一、静态、无重复且公开的字符串集合。"""

    assert boundary._literal_all_exports(ast.parse(source)) == expected


def _execution_findings(source: str, module_name: str) -> tuple[tuple[int, str], ...]:
    """用同一符号快照检查小型源片段的动态代码与子进程边界。

    参数:
        source（str）表示不实际执行的测试源码。
        module_name（str）表示本例声明的仓库模块身份。
    返回:
        tuple[tuple[int, str], ...]: 两类执行检查的真实发现。
    """
    tree = ast.parse(source)
    bindings = boundary._collect_symbol_bindings(tree, module_only=False, package_name=module_name.rpartition(".")[0])
    index = boundary._RepositorySymbolIndex([])
    return (
        *boundary._dynamic_execution_findings(tree, bindings, index, module_name=module_name),
        *boundary._network_process_findings(tree, bindings, index, module_name=module_name),
    )


@pytest.mark.parametrize(("relative_path", "module"), (
    ("scripts/assets/planning.py", "scripts.assets.planning"),
    ("scripts/assets/distribution.py", "scripts.assets.distribution"),
    ("scripts/assets/runtime.py", "scripts.assets.runtime"),
    ("scripts/operations/workbench/recovery.py", "scripts.operations.workbench.recovery"),
    ("scripts/operations/workbench/services.py", "scripts.operations.workbench.services"),
    ("scripts/release/workbench_package.py", "scripts.release.workbench_package"),
    ("deploy/workbench_host/install_linux.py", "deploy.workbench_host.install_linux"),
    ("src/knowledge_base/adapters/execution/storage_capacity.py", "knowledge_base.adapters.execution.storage_capacity"),
    (
        "deploy/workbench_host/native_maintenance.py",
        "deploy.workbench_host.native_maintenance",
    ),
    (
        "src/knowledge_base/adapters/governance/native_application_control.py",
        "knowledge_base.adapters.governance.native_application_control",
    ),
))
def test_actual_execution_sources_have_classified_scoped_sinks(relative_path: str, module: str) -> None:
    """锁定加载、资产执行与原生服务控制分别使用已分类的具体进程能力。

    参数:
        relative_path（str）表示本例实际源文件的仓库相对路径。
        module（str）表示该源码对应的规范模块名。
    """
    path = Path(__file__).resolve().parents[3] / relative_path
    assert _execution_findings(path.read_text(encoding="utf-8"), module) == ()


@pytest.mark.parametrize(
    ("prefix", "declaration", "suffix", "module", "accepted"),
    (
        ("", "def execute(command):\n    return subprocess.run(command)\n", "", "scripts.assets.runtime", True),
        ("", "def execute(command):\n    return subprocess.run(command)\n", "", "ordinary.runtime", False),
        ("", "def beside(command):\n    return subprocess.run(command)\n", "", "scripts.assets.runtime", False),
        (
            "",
            "def execute(command, subprocess):\n    return subprocess.run(command)\n",
            "",
            "scripts.assets.runtime",
            False,
        ),
        (
            "",
            "@decorate\ndef execute(command):\n    return subprocess.run(command)\n",
            "",
            "scripts.assets.runtime",
            False,
        ),
        (
            "",
            "if flag:\n    def execute(command):\n        return subprocess.run(command)\n",
            "",
            "scripts.assets.runtime",
            False,
        ),
        (
            "",
            "def execute(command):\n    return subprocess.run(command)\n",
            "execute = other\n",
            "scripts.assets.runtime",
            False,
        ),
        (
            "subprocess = other\n",
            "def execute(command):\n    return subprocess.run(command)\n",
            "",
            "scripts.assets.runtime",
            False,
        ),
        (
            "subprocess.run = other\n",
            "def execute(command):\n    return subprocess.run(command)\n",
            "", "scripts.assets.runtime", False,
        ),
        (
            "Alias = subprocess\nAlias.run = other\n",
            "def execute(command):\n    return subprocess.run(command)\n",
            "", "scripts.assets.runtime", False,
        ),
        (
            "",
            "def execute(command):\n    return subprocess.run(command)\n",
            "def execute(command):\n    return command\n",
            "scripts.assets.runtime",
            False,
        ),
        (
            "",
            "def execute(command):\n    subprocess.run(command)\n    return subprocess.run(command)\n",
            "",
            "scripts.assets.runtime",
            False,
        ),
        (
            "",
            "class Oras:\n    def raw(self, command):\n        return subprocess.run(command)\n",
            "",
            "scripts.assets.distribution",
            True,
        ),
        (
            "",
            "class Oras:\n    def raw(self, command):\n        return subprocess.run(command)\n",
            "Oras.raw = other\n",
            "scripts.assets.distribution",
            False,
        ),
        (
            "",
            "class Oras:\n    def raw(self, command):\n        return subprocess.run(command)\n",
            "Alias = Oras\nAlias.raw = other\n",
            "scripts.assets.distribution", False,
        ),
    ),
)
def test_scoped_process_capability_requires_original_declaration(
    prefix: str,
    declaration: str,
    suffix: str,
    module: str,
    accepted: bool,
) -> None:
    """授权不扩散到错误模块、邻居、装饰/条件声明、重绑、参数影子或额外执行点。

    参数:
        prefix（str）表示声明前的模块语句。
        declaration（str）表示待检查的函数或类声明。
        suffix（str）表示声明后的追加语句。
        module（str）表示源码的实际模块身份。
        accepted（bool）表示该声明是否有资格获得登记能力。
    """
    findings = _execution_findings("import subprocess\n" + prefix + declaration + suffix, module)
    assert (findings == ()) is accepted


@pytest.mark.parametrize(
    "call",
    (
        "subprocess.run(command, shell=True)",
        "subprocess.run(command, **options)",
        "subprocess.run(command, -1, None, None, None, None, None, True, True)",
        "subprocess.run(*command)",
        "subprocess.run(['sh', '-c', command])",
        "subprocess.Popen(command)",
    ),
)
def test_scoped_user_execution_does_not_authorize_shell_or_another_sink(call: str) -> None:
    """登记单用户执行点仍拒绝 shell、动态关键字与另一个进程 API。

    参数:
        call（str）表示替换原执行点的越界调用表达式。
    """
    assert _execution_findings(
        f"import subprocess\ndef execute(command):\n    return {call}\n", "scripts.assets.runtime"
    )


@pytest.mark.parametrize(
    ("change", "accepted"),
    (
        ("none", True),
        ("host", False),
        ("action", False),
        ("stdin", False),
        ("neighbor", False),
    ),
)
def test_credential_process_capability_is_exact_github_read(change: str, accepted: bool) -> None:
    """凭据能力仅覆盖两条固定读取，不能换主机、动作、Git 输入或调用归属。

    参数:
        change（str）表示本例对原凭据读取的语义变更。
        accepted（bool）表示变更后是否仍满足固定读取边界。
    """
    source = """import subprocess
def credential():
    subprocess.run(["gh", "auth", "token", "--hostname", "github.com"], capture_output=True)
    subprocess.run(["git", "credential", "fill"], input="protocol=https\\nhost=github.com\\n\\n")
"""
    if change == "host":
        source = source.replace('"github.com"', '"other.invalid"')
    elif change == "action":
        source = source.replace('"token"', '"login"')
    elif change == "stdin":
        source = source.replace("host=github.com", "host=other.invalid")
    elif change == "neighbor":
        source = source.replace("def credential", "def beside")
    assert (_execution_findings(source, "scripts.assets.distribution") == ()) is accepted


@pytest.mark.parametrize(
    ("change", "accepted"),
    (
        ("none", True),
        ("module", False),
        ("neighbor", False),
        ("shadow", False),
        ("duplicate", False),
        ("class-rebound", False),
        ("method-rebound", False),
        ("method-alias-rebound", False),
        ("extra", False),
        ("import", False),
        ("plain-exec", False),
        ("compile-shadow", False),
    ),
)
def test_locked_wheel_capability_does_not_open_dynamic_execution(change: str, accepted: bool) -> None:
    """单个原加载方法的能力不授权同类其他代码、动态导入或被替换的声明。

    参数:
        change（str）表示对原加载方法或调用的变更。
        accepted（bool）表示变更后是否保留登记的加载职责。
    """
    source = """class _PackagingLoader:
    def exec_module(self, module):
        exec(compile(self.archive.read(entry), module.__file__, "exec"), module.__dict__)
"""
    module_name = "scripts.assets.planning"
    if change == "module":
        module_name = "other.planning"
    elif change == "neighbor":
        source = source.replace("def exec_module", "def beside")
    elif change == "shadow":
        source = source.replace("self, module", "self, module, exec")
    elif change == "duplicate":
        source += "class _PackagingLoader:\n    pass\n"
    elif change == "class-rebound":
        source += "_PackagingLoader = other\n"
    elif change == "method-rebound":
        source += "_PackagingLoader.exec_module = other\n"
    elif change == "method-alias-rebound":
        source += "Alias = _PackagingLoader\nAlias.exec_module = other\n"
    elif change == "extra":
        source += "        exec(payload)\n"
    elif change == "import":
        source += "        __import__(module_name)\n"
    elif change == "plain-exec":
        source = source.replace('compile(self.archive.read(entry), module.__file__, "exec")', "payload")
    elif change == "compile-shadow":
        source = source.replace("self, module", "self, module, compile")
    assert (_execution_findings(source, module_name) == ()) is accepted


def test_execution_entry_permissions_are_projected_once_per_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """普通 AST 名称不会重复枚举全局执行入口权限表，文件级权限投影只建立一次。"""

    class CountingEntries(Mapping[str, frozenset[str]]):
        def __init__(self, values: Mapping[str, frozenset[str]]) -> None:
            self._values = dict(values)
            self.iterations = 0

        def __getitem__(self, key: str) -> frozenset[str]:
            return self._values[key]

        def __iter__(self) -> Iterator[str]:
            self.iterations += 1
            return iter(self._values)

        def __len__(self) -> int:
            return len(self._values)

    entries = CountingEntries(boundary._EXECUTION_ENTRY_IMPORTERS)
    monkeypatch.setattr(boundary, "_EXECUTION_ENTRY_IMPORTERS", entries)
    tree = ast.parse("def compute(value):\n    return str(value) + str(value)\n")
    parsed = boundary._ParsedSource(
        Path("app/example.py"),
        Path("app/example.py"),
        "app.example",
        "app",
        tree,
    )

    assert boundary._execution_entry_findings(parsed, {}, boundary._RepositorySymbolIndex(())) == ()
    assert entries.iterations == 1


def test_execution_entry_matching_preserves_each_line_and_current_consumer() -> None:
    """重复别名仍逐行报告，切换消费方或同路径源码后重新执行当前入口限制。"""

    text = "from scripts.assets.runtime import execute as launch\nlaunch()\nlaunch()\n"
    tree = ast.parse(text)
    parsed = boundary._ParsedSource(
        Path("app/example.py"), Path("app/example.py"), "app.example", "app", tree,
    )
    bindings = boundary._collect_symbol_bindings(tree, module_only=False, package_name=parsed.package_name)
    index = boundary._RepositorySymbolIndex(())
    expected = tuple((line, "scripts.assets.runtime.execute") for line in (1, 2, 3))
    assert boundary._execution_entry_findings(parsed, bindings, index) == expected
    allowed = replace(parsed, relative_path=Path("scripts/assets/__main__.py"),
                      canonical_path=Path("scripts/assets/__main__.py"), module_name="scripts.assets.__main__",
                      package_name="scripts.assets")
    assert boundary._execution_entry_findings(allowed, bindings, index) == ()
    assert boundary._execution_entry_findings(parsed, bindings, index) == expected
    changed_tree = ast.parse(text.replace("execute as launch", "native_tool as launch"))
    changed = replace(parsed, tree=changed_tree)
    changed_bindings = boundary._collect_symbol_bindings(
        changed_tree, module_only=False, package_name=changed.package_name,
    )
    assert boundary._execution_entry_findings(changed, changed_bindings, index) == ()


@pytest.mark.parametrize(
    ("source", "consumer", "accepted"),
    (
        ("from scripts.assets.runtime import execute as launch", "scripts/assets/__main__.py", True),
        ("from scripts.assets.runtime import execute as launch", "app/main.py", False),
        ("from scripts.assets import runtime\nlaunch = runtime.execute", "app/main.py", False),
        ("from scripts.assets.planning import enable_planner_dependencies", "scripts/assets/__main__.py", True),
        (
            "from scripts.assets.planning import enable_planner_dependencies",
            "scripts/assets/dependency_inputs.py", True,
        ),
        ("from scripts.assets.planning import enable_planner_dependencies", "app/main.py", False),
        ("from scripts.assets.planning import _PackagingLoader", "scripts/assets/__main__.py", False),
        ("from scripts.assets.runtime import native_tool", "app/main.py", True),
        ("from relay import launch", "app/main.py", False),
        ("import relay\nrelay.launch(command)", "app/main.py", False),
        (
            "from knowledge_base.adapters.governance.native_application_control import native_request_v1 as control",
            "knowledge_base/adapters/governance/application_maintenance_context.py", True,
        ),
        (
            "from knowledge_base.adapters.governance.native_application_control import native_request_v1 as control",
            "knowledge_base/adapters/execution/linux_task_engine.py", True,
        ),
        (
            "from knowledge_base.adapters.governance.native_application_control import native_request_v1 as control",
            "app/main.py", False,
        ),
        (
            "from knowledge_base.adapters.governance.access_change_repository import _run_restic as run_restic",
            "knowledge_base/adapters/governance/access_change_repository.py", True,
        ),
        (
            "from knowledge_base.adapters.governance.access_change_repository import _run_restic as run_restic",
            "app/main.py", False,
        ),
        (
            "from knowledge_base.adapters.governance.access_change_repository import "
            "publish_or_observe_access_change_v1 as publish",
            "knowledge_base/workers/access_change_publish_once.py", True,
        ),
        (
            "from knowledge_base.adapters.governance.access_change_repository import "
            "publish_or_observe_access_change_v1 as publish",
            "app/main.py", False,
        ),
        (
            "from knowledge_base.adapters.governance.access_change_repository import "
            "observe_access_change_record_v1 as observe",
            "knowledge_base/workers/access_change_publish_once.py", True,
        ),
        (
            "from knowledge_base.adapters.governance.access_change_repository import "
            "observe_access_change_record_v1 as observe",
            "app/main.py", False,
        ),
    ),
)
def test_execution_entry_capability_has_only_its_explicit_consumer(
    source: str, consumer: str, accepted: bool
) -> None:
    """执行能力的别名和模块属性消费仍绑定 CLI，普通无执行能力工具不受模块豁免。

    参数:
        source（str）表示消费方的源码片段。
        consumer（str）表示消费方的规范仓库路径。
        accepted（bool）表示该消费关系是否获得显式授权。
    """
    tree = ast.parse(source)
    module_name = consumer.removesuffix(".py").replace("/", ".")
    parsed = boundary._ParsedSource(
        Path(consumer),
        Path(consumer),
        module_name,
        module_name.rpartition(".")[0],
        tree,
    )
    bindings = boundary._collect_symbol_bindings(tree, module_only=False, package_name=parsed.package_name)
    relay_tree = ast.parse("from scripts.assets.runtime import execute as launch")
    relay = boundary._ParsedSource(
        Path("relay.py"), Path("relay.py"), "relay", "", relay_tree,
    )
    assert (
        boundary._execution_entry_findings(parsed, bindings, boundary._RepositorySymbolIndex([relay])) == ()
    ) is accepted


@pytest.mark.parametrize(("consumer", "statement", "accepted"), (
    (
        "knowledge_base/composition.py",
        "from knowledge_base.adapters.qdrant.query import FixedQdrantKnowledgeQueryV1", True,
    ),
    ("knowledge_base/composition.py", "from .adapters.qdrant.query import FixedQdrantKnowledgeQueryV1", True),
    ("knowledge_base/adapters/qdrant/other.py", "from .query import FixedQdrantKnowledgeQueryV1", False),
    ("knowledge_base/adapters/qdrant/other.py", "from . import query", False),
    (
        "knowledge_base/composition.py",
        "from knowledge_base.adapters.qdrant.client import FixedQdrantBuildClientV1", False,
    ),
))
def test_qdrant_query_capability_binds_relative_and_absolute_imports_to_composition(
    consumer: str, statement: str, accepted: bool,
) -> None:
    """只读查询的消费者规则覆盖相对写法，且不授予同一消费者写客户端能力。

    参数:
        consumer（str）表示消费方的规范仓库路径。
        statement（str）表示绝对、相对或模块对象导入语句。
        accepted（bool）表示该导入关系是否获得授权。
    """
    producer_path = Path("knowledge_base/adapters/qdrant/query.py")
    producer_tree = ast.parse(
        '__all__ = ["FixedQdrantKnowledgeQueryV1"]\n'
        'class _Query: pass\n'
        'FixedQdrantKnowledgeQueryV1 = _Query'
    )
    producer = boundary._ParsedSource(
        producer_path, producer_path, "knowledge_base.adapters.qdrant.query", "knowledge_base.adapters.qdrant",
        producer_tree,
    )
    tree = ast.parse(statement)
    module_name = consumer.removesuffix(".py").replace("/", ".")
    caller = boundary._ParsedSource(
        Path(consumer), Path(consumer), module_name, module_name.rpartition(".")[0], tree,
    )
    sources = (producer, caller)
    failures = boundary._concrete_network_capability_contract_failures(
        sources, boundary._RepositorySymbolIndex(sources),
    )
    assert not any(failure.startswith(producer_path.as_posix() + ":") for failure in failures)
    assert (not any(failure.startswith(consumer + ":") for failure in failures)) is accepted


@pytest.mark.parametrize(("consumer", "statement", "accepted"), (
    ("safe_upstream/client.py", "from ._transmission import TransmissionEvidence", True),
    ("safe_upstream/client.py", "from ._transmission import _is_pre_send_connect_failure", False),
    ("safe_upstream/client.py", "from . import _transmission", False),
    ("safe_upstream/other.py", "from ._transmission import TransmissionEvidence", False),
    ("app/service.py", "from safe_upstream._transmission import TransmissionEvidence", False),
))
def test_transmission_evidence_is_only_available_to_the_safe_request_client(
    consumer: str, statement: str, accepted: bool,
) -> None:
    """发送阶段证据只交给安全请求客户端，不能泄漏底层连接异常识别或模块对象。"""
    producer_path = Path("safe_upstream/_transmission.py")
    producer_tree = ast.parse('__all__ = ["TransmissionEvidence"]\nclass TransmissionEvidence: pass')
    producer = boundary._ParsedSource(
        producer_path, producer_path, "safe_upstream._transmission", "safe_upstream",
        producer_tree,
    )
    tree = ast.parse("__all__ = []\n" + statement)
    module_name = consumer.removesuffix(".py").replace("/", ".")
    caller = boundary._ParsedSource(
        Path(consumer), Path(consumer), module_name, module_name.rpartition(".")[0], tree,
    )
    sources = (producer, caller)
    failures = boundary._concrete_network_capability_contract_failures(
        sources, boundary._RepositorySymbolIndex(sources),
    )
    assert (not any(failure.startswith(consumer + ":") for failure in failures)) is accepted


@pytest.mark.parametrize(("statement", "scope", "module", "accepted"), (
    ("from cv2 import __version__", "_self_test", "knowledge_base.workers.document_parser_once", True),
    ("from cv2 import VideoCapture", "_self_test", "knowledge_base.workers.document_parser_once", False),
    ("import cv2", "_self_test", "knowledge_base.workers.document_parser_once", False),
    ("from cv2 import __version__", "beside", "knowledge_base.workers.document_parser_once", False),
    ("from cv2 import __version__", "_self_test", "other.worker", False),
    ("from PIL import JpegImagePlugin", "", "knowledge_base.workers.attachment_image", True),
    ("from PIL import ImageFilter", "", "knowledge_base.workers.attachment_image", False),
    ("from PIL import Image", "beside", "knowledge_base.workers.attachment_image", False),
))
def test_worker_imports_match_the_registered_scope_and_symbol(
    statement: str, scope: str, module: str, accepted: bool,
) -> None:
    """工作进程只能在登记位置导入所需的版本符号或图片编解码器。"""
    tree = ast.parse(f"def {scope}():\n    {statement}\n" if scope else statement)
    path = Path(*module.split(".")).with_suffix(".py")
    source = boundary._ParsedSource(path, path, module, module.rpartition(".")[0], tree)
    assert (boundary._unapproved_third_party_imports(source, frozenset()) == ()) is accepted


def test_ocr_decoder_import_and_math_stay_in_their_registered_scopes() -> None:
    """真实适配只授权固定相对目标；动态目标、相邻函数和整包数学导入仍拒绝。"""
    worker = Path("deploy/ocr/worker.py")
    helper = Path("deploy/ocr/unlimited_decode.py")
    assert boundary.find_network_client_boundary_failures(
        candidate_files=(worker, helper), source_roots=("deploy",),
    ) == []
    source = (REPOSITORY_ROOT / worker).read_text(encoding="utf-8")
    for changed in (
        source.replace('".modeling_deepseekv2"', "requested_module"),
        source.replace("def _load_decoder_module(", "def beside("),
    ):
        assert any(reason == "dynamic-import" for _, reason in _execution_findings(changed, "deploy.ocr.worker"))
    tree = ast.parse("def _block_summaries():\n    import torch\n")
    source_snapshot = boundary._ParsedSource(helper, helper, "deploy.ocr.unlimited_decode", "deploy.ocr", tree)
    assert boundary._unapproved_third_party_imports(source_snapshot, frozenset())


@pytest.mark.parametrize(("kind", "change", "accepted"), (
    ("restic", "none", True), ("restic", "executable", False), ("restic", "neighbor", False),
    ("restic", "shell", False), ("restic", "rebound", False), ("restic", "position", False),
    ("followup", "none", False), ("followup", "action", False), ("followup", "executable", False),
    ("followup", "neighbor", False), ("followup", "shell", False), ("followup", "rebound", False),
    ("followup", "path-shadow", False),
))
def test_fixed_repository_and_followup_sinks_do_not_authorize_other_commands(
    kind: str, change: str, accepted: bool,
) -> None:
    """原固定 sink 保留原始完整命令身份，不扩到其它工具、动作、影子或 shell。

    参数:
        kind（str）表示仓库工具或固定后续调度入口。
        change（str）表示对原声明与 argv 的单点变更。
        accepted（bool）表示变更后的能力是否仍被精确登记。
    """
    if kind == "restic":
        module = "knowledge_base.adapters.governance.access_change_repository"
        name = "_run_restic"
        source = """import subprocess
def _run_restic(binding, arguments):
    return subprocess.Popen(("/opt/lyraflock-kb/runtime-tools/restic", "--repo", binding.access_change_repository,
        "--password-file", password, "--cache-dir", "/tmp/restic-cache", "-o", ssh, *arguments))
"""
    else:
        module = "knowledge_base.adapters.execution.linux_launcher"
        name = "start_processing_followup_v1"
        source = """import subprocess
from pathlib import Path
_LAUNCHER_PATH = Path("/usr/local/libexec/lyraflock-kb/kbctl-launch")
def start_processing_followup_v1():
    return subprocess.Popen((str(_LAUNCHER_PATH), "internal", "access-change-publish-due"))
"""
    if change == "executable":
        source = source.replace("/opt/lyraflock-kb/runtime-tools/restic", "/tmp/other").replace(
            "/usr/local/libexec/lyraflock-kb/kbctl-launch", "/tmp/other",
        )
    elif change == "neighbor":
        source = source.replace(f"def {name}", "def beside")
    elif change == "shell":
        source = source.rstrip()[:-1] + ", shell=True)\n"
    elif change == "position":
        source = source.rstrip()[:-1] + ", -1)\n"
    elif change == "rebound":
        source += "Alias = subprocess\nAlias.Popen = replacement\n"
    elif change == "path-shadow":
        source += "Path = other\n"
    elif change == "action":
        source = source.replace("access-change-publish-due", "delete-everything")
    assert (_execution_findings(source, module) == ()) is accepted


@pytest.mark.parametrize(("consumer", "symbol", "accepted"), (
    ("read_scope", "open_postgres_async_transaction_connection", True),
    ("read_scope", "postgres_async_connection_idle_v1", True),
    ("query", "open_postgres_async_transaction_connection", False),
    ("analysis", "open_postgres_async_transaction_connection", False),
    ("evaluation_query", "open_postgres_async_transaction_connection", True),
    ("build_finalization", "open_postgres_async_transaction_connection", True),
    ("processing", "open_postgres_async_transaction_connection", True),
    ("publication", "open_postgres_async_transaction_connection", True),
    ("processing", "open_postgres_transaction_connection", False),
    ("publication", "open_postgres_transaction_connection", False),
    ("processing", "open_postgres_maintenance_connection_v1", False),
    ("publication", "open_postgres_maintenance_connection_v1", False),
    ("deletion", "open_postgres_maintenance_connection_v1", True),
    ("query", "open_postgres_maintenance_connection_v1", False),
    ("read_scope", "open_postgres_maintenance_connection_v1", False),
    ("query", "postgres_async_connection_idle_v1", False),
    ("evaluation_query", "open_postgres_transaction_connection", False),
    ("build_finalization", "open_postgres_maintenance_connection_v1", False),
    ("beside", "open_postgres_async_transaction_connection", False),
))
def test_postgres_role_consumers_only_receive_their_registered_operations(
    consumer: str, symbol: str, accepted: bool,
) -> None:
    """连接资源归属 scope；只读目录不能绕过它，scope 和收尾入口不能取得删除维护能力。

    参数:
        consumer（str）表示连接操作的实际适配器消费者。
        symbol（str）表示请求导入的公开连接能力。
        accepted（bool）表示该消费者是否具有此项操作职责。
    """
    producer_path = Path("knowledge_base/adapters/postgres/connection.py")
    exports = ["open_postgres_async_transaction_connection", "open_postgres_maintenance_connection_v1",
               "open_postgres_transaction_connection", "postgres_async_connection_idle_v1"]
    producer_tree = ast.parse(f"__all__ = {exports!r}\n" + "\n".join(f"def {name}(): pass" for name in exports))
    producer = boundary._ParsedSource(
        producer_path, producer_path, "knowledge_base.adapters.postgres.connection", "knowledge_base.adapters.postgres",
        producer_tree,
    )
    path = Path(f"knowledge_base/adapters/postgres/{consumer}.py")
    tree = ast.parse(f"from .connection import {symbol}")
    caller = boundary._ParsedSource(
        path, path, f"knowledge_base.adapters.postgres.{consumer}", "knowledge_base.adapters.postgres",
        tree,
    )
    sources = (producer, caller)
    failures = boundary._concrete_network_capability_contract_failures(
        sources, boundary._RepositorySymbolIndex(sources),
    )
    assert (not any(item.startswith(path.as_posix() + ":") for item in failures)) is accepted


@pytest.mark.parametrize(("producer_module", "symbol", "accepted"), (
    ("knowledge_base.adapters.execution.root_tmpfs", "require_root_tmpfs_directory_v1", True),
    ("knowledge_base.adapters.execution.linux_launcher", "start_task_followup_v1", False),
    ("knowledge_base.adapters.execution.linux_launcher", "start_processing_followup_v1", False),
))
def test_evaluation_host_imports_tmpfs_leaf_without_launcher_operations(
    producer_module: str,
    symbol: str,
    accepted: bool,
) -> None:
    """评测宿主可以复用独立 tmpfs 检查叶子，但不能取得 launcher 执行入口。

    参数:
        producer_module（str）表示待导入能力的当前模块归属。
        symbol（str）表示待导入能力的公开符号。
        accepted（bool）表示该符号是否属于评测宿主的观察职责。
    """
    producer_path = Path(*producer_module.split(".")).with_suffix(".py")
    producer_tree = ast.parse(f"__all__ = [{symbol!r}]\ndef {symbol}(): pass")
    producer = boundary._ParsedSource(
        producer_path, producer_path, producer_module, producer_module.rpartition(".")[0],
        producer_tree,
    )
    caller_path = Path("knowledge_base/adapters/evaluation/execution_host.py")
    relative_module = ".." + producer_module.removeprefix("knowledge_base.adapters.")
    tree = ast.parse(f"from {relative_module} import {symbol}")
    caller = boundary._ParsedSource(
        caller_path, caller_path,
        "knowledge_base.adapters.evaluation.execution_host", "knowledge_base.adapters.evaluation",
        tree,
    )
    sources = (producer, caller)
    failures = boundary._concrete_network_capability_contract_failures(
        sources,
        boundary._RepositorySymbolIndex(sources),
    )
    assert (not any(item.startswith(caller_path.as_posix() + ":") for item in failures)) is accepted


@pytest.mark.parametrize(("module_name", "forbidden"), (
    ("", False),
    ("http", False),
    ("http.client", True),
    ("http.client.HTTPSConnection", True),
    ("httpcore2", True),
    ("httpcore2.AsyncConnectionPool", True),
    ("httpcore2_extra", False),
    ("http.client_extra", False),
    ("socket.socket", True),
    ("socketserver_extra", False),
    ("xsocket.socket", False),
    ("HTTP.client", False),
    ("urllib.parse", False),
    ("urllib.request.urlopen", True),
    ("urllib.request_compat", False),
    ("urllib.request。urlopen", False),
))
def test_forbidden_module_matching_keeps_exact_case_and_dotted_boundaries(
    module_name: str, forbidden: bool,
) -> None:
    """禁止模块仅按完整名称和带点子模块边界匹配，不误收相似名称或改变大小写规则。"""
    assert boundary._module_is_forbidden(module_name) is forbidden
