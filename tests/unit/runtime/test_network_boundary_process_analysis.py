"""进程网络检查的按需准备、完整 AST 输入与拒绝语义回归。

测试字符串只由 ast.parse 解析，不执行其中的 shell、进程或网络命令。
"""

import ast
from collections.abc import Sequence
from pathlib import Path
from textwrap import indent
from unittest.mock import Mock

import pytest

from scripts.governance import check_network_client_boundary as boundary


@pytest.mark.parametrize(
    ("module_name", "function_name", "signature", "keywords", "rebinding", "accepted"),
    [
        ("app.infrastructure.storage.postgres_backup.tools", "_command", "arguments", "", "", True),
        ("example.component", "_command", "arguments", "", "", False),
        ("app.infrastructure.storage.postgres_backup.tools", "neighbor", "arguments", "", "", False),
        ("app.infrastructure.storage.postgres_backup.tools", "_command", "arguments, asyncio", "", "", False),
        ("app.infrastructure.storage.postgres_backup.tools", "_command", "arguments", ", shell=True", "", False),
        pytest.param(
            "app.infrastructure.storage.postgres_backup.tools", "_command", "arguments", "",
            "def replace():\n    global asyncio\n    asyncio = replacement\nreplace()\n",
            False, id="global-module-import",
        ),
        pytest.param(
            "app.infrastructure.storage.postgres_backup.tools", "_command", "arguments", "",
            "def replace():\n    asyncio = replacement\nreplace()\n", True, id="unrelated-local-import",
        ),
    ],
)
def test_async_backup_capability_is_limited_to_registered_unshadowed_sink(
    module_name: str, function_name: str, signature: str, keywords: str, rebinding: str, accepted: bool,
) -> None:
    """异步备份执行许可只属于登记函数及完整进程隔离参数，不外溢到邻居或被遮蔽的 API。"""
    source = (
        "import asyncio\n"
        f"{rebinding}"
        f"async def {function_name}({signature}):\n"
        "    return await asyncio.create_subprocess_exec(*arguments, stdin=0, stdout=1, stderr=2, "
        f"env={{}}, start_new_session=True{keywords})\n"
    )
    tree = ast.parse(source)
    findings = boundary._network_process_findings(
        tree, {"asyncio": {"asyncio"}}, boundary._RepositorySymbolIndex(()), module_name=module_name,
    )
    assert (not findings) is accepted


@pytest.mark.parametrize(
    ("change", "wrapped", "accepted"),
    (("original", False, True), ("original", True, True), ("parameter", False, False),
     ("parameter", True, False), ("global", False, False), ("decorator", False, False),
     ("class", False, False), ("local", False, True), ("ancestor-parameter", False, False),
     ("ancestor-assignment", False, False)),
)
def test_preview_factory_starred_arguments_preserve_closed_executable_identity(
    change: str, wrapped: bool, accepted: bool,
) -> None:
    """预览命令只信任原声明；装饰或重绑定不授权，无关局部同名不改变模块身份。"""
    prefix = "'sudo', '-n', '--', " if wrapped else ""
    factory = "def _preview_reader_command(path):\n    return (path,)\n"
    if change == "decorator":
        factory = "@replacement\n" + factory
    elif change == "class":
        factory += "class _preview_reader_command:\n    pass\n"
    elif change in {"global", "local"}:
        declaration = "    global _preview_reader_command\n" if change == "global" else ""
        factory += f"def replace():\n{declaration}    _preview_reader_command = replacement\nreplace()\n"
    launch = (
        f"async def launch({'_preview_reader_command' if change == 'parameter' else ''}):\n"
        "    command = _preview_reader_command(path)\n"
        f"    return await asyncio.create_subprocess_exec({prefix}*command)\n"
    )
    if change in {"ancestor-parameter", "ancestor-assignment"}:
        signature = "_preview_reader_command" if change == "ancestor-parameter" else ""
        binding = "    _preview_reader_command = replacement\n" if change == "ancestor-assignment" else ""
        launch = f"def outer({signature}):\n{binding}" + indent(launch, "    ")
    tree = ast.parse("import asyncio\n" + factory + launch)
    findings = boundary._network_process_findings(
        tree, {"asyncio": {"asyncio"}}, boundary._RepositorySymbolIndex(()),
        module_name="lyraflock_server.native.material_reader",
    )
    assert (not findings) is accepted


@pytest.mark.parametrize(
    ("change", "accepted"),
    (("original", True), ("ancestor-parameter", False), ("ancestor-assignment", False),
     ("global", False), ("unrelated-local", True)),
)
def test_host_resolver_requires_unshadowed_module_identity(change: str, accepted: bool) -> None:
    """宿主解析器的原始导入和词法祖先均须可信；无关函数的局部同名不影响调用。"""
    name = "resolve_host_control_executable"
    launch = (f"def launch():\n    path = {name}({{}}, 'docker')\n"
              "    subprocess.run((path.as_posix(), 'version'))\n")
    if change in {"ancestor-parameter", "ancestor-assignment"}:
        signature = name if change == "ancestor-parameter" else ""
        binding = f"    {name} = replacement\n" if change == "ancestor-assignment" else ""
        launch = f"def outer({signature}):\n{binding}" + indent(launch, "    ")
    elif change in {"global", "unrelated-local"}:
        declaration = f"    global {name}\n" if change == "global" else ""
        launch = f"def replace():\n{declaration}    {name} = replacement\nreplace()\n" + launch
    tree = ast.parse("import subprocess\nfrom scripts.operations.edge_security.runtime import " + name + "\n" + launch)
    bindings = boundary._collect_symbol_bindings(tree, module_only=False, package_name="example")
    findings = boundary._network_process_findings(
        tree, bindings, boundary._RepositorySymbolIndex(()), module_name="example.component",
    )
    assert (not findings) is accepted


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        pytest.param("value = 1", (), id="no-call"),
        pytest.param('format_value("input")', (), id="ordinary-call"),
        pytest.param('value = "subprocess.run(command)"', (), id="process-name-in-string"),
        pytest.param('run("echo local", shell=True)', ((1, "subprocess.run"),), id="shell-is-rejected"),
        pytest.param("run()", ((1, "subprocess.run:unclassified"),), id="missing-command-is-rejected"),
    ],
)
def test_no_command_requiring_scope_avoids_scope_build(
    source: str,
    expected: tuple[tuple[int, str], ...],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """没有命令需要继续分类时，不构建命令作用域；确定拒绝的调用仍给出诊断。"""
    tree = ast.parse(source)

    def reject_unnecessary_scope_build(
        _tree: ast.Module,
        _nodes: Sequence[ast.AST],
    ) -> None:
        """把不必要的完整命令作用域构建转换为确定性失败。"""
        raise AssertionError("没有命令需要继续分类时不得构建命令作用域")

    monkeypatch.setattr(boundary, "_build_command_scope_index", reject_unnecessary_scope_build)
    findings = boundary._network_process_findings(
        tree,
        {"run": {"subprocess.run"}, "format_value": {"ordinary.format_value"}},
        boundary._RepositorySymbolIndex(()),
        module_name="example.component",
    )
    assert findings == expected


@pytest.mark.parametrize("with_snapshot", [False, True], ids=["build-snapshot", "reuse-full-snapshot"])
@pytest.mark.parametrize(
    ("source", "expected_line", "expected_reason"),
    [
        pytest.param("run(command)", 1, "subprocess.run:unclassified", id="unclassified-is-rejected"),
        pytest.param(
            "command = 'docker'\ndef mutate():\n    global command\n    command = 'curl'\n"
            "mutate()\nalias = command\nargv = (alias, '--version')\nrun(argv)",
            8, "subprocess.run:unclassified", id="global-alias",
        ),
        pytest.param(
            "def launch():\n    command = 'docker'\n    def mutate():\n        nonlocal command\n"
            "        command = 'curl'\n    mutate()\n    alias = command\n"
            "    argv = (alias, '--version')\n    run(argv)\nlaunch()",
            9, "subprocess.run:unclassified", id="nonlocal-alias",
        ),
    ],
)
def test_real_process_candidate_keeps_rejection_and_snapshot_semantics(
    source: str,
    expected_line: int,
    expected_reason: str,
    with_snapshot: bool,
) -> None:
    """命中真实进程入口后继续原有拒绝路径，完整节点快照不改变诊断。"""
    tree = ast.parse(source)
    findings = boundary._network_process_findings(
        tree,
        {"run": {"subprocess.run"}},
        boundary._RepositorySymbolIndex(()),
        module_name="example.component",
        nodes=tuple(ast.walk(tree)) if with_snapshot else None,
    )
    assert findings == ((expected_line, expected_reason),)


@pytest.mark.parametrize(
    ("call", "accepted"),
    (
        ("subprocess.run(args=['git', 'status'])", True),
        ("subprocess.run(args=['curl', 'https://example.invalid'])", False),
        ("subprocess.Popen(args=['curl'])", False),
        ("subprocess.getoutput(cmd='curl https://example.invalid')", False),
        ("subprocess.getstatusoutput(cmd='git status')", False),
        ("os.popen(cmd='git status')", False),
        ("os.system(command='git status')", False),
        ("asyncio.create_subprocess_shell(cmd='git status')", False),
        ("subprocess.run(['git', 'status'], executable='/usr/bin/curl')", False),
        ("subprocess.run(['git', 'status'], executable=None, shell=False)", True),
        ("subprocess.Popen(['git', 'status'], -1, None, None, None, None, None, True, True)", False),
        ("subprocess.Popen(['git', 'status'], -1, '/usr/bin/curl')", False),
        ("subprocess.run(['git', 'status'], **options)", False),
        ("subprocess.run(*arguments)", False),
        ("subprocess.run(['git', 'status'], args=['curl'])", False),
        ("asyncio.create_subprocess_exec('git', 'status')", True),
        ("asyncio.create_subprocess_exec('git', 'fetch', 'https://example.invalid')", False),
        ("asyncio.create_subprocess_exec(*['git', 'status'])", True),
        ("asyncio.create_subprocess_exec(*['git', 'fetch', 'https://example.invalid'])", False),
        ("asyncio.create_subprocess_exec(*('git', 'fetch', 'https://example.invalid'))", False),
        ("asyncio.create_subprocess_exec(*[sys.executable, '-c', payload])", False),
        ("asyncio.create_subprocess_exec(*['sudo', '--', 'curl', 'https://example.invalid'])", False),
        ("asyncio.create_subprocess_exec(sys.executable, '-c', payload)", False),
        ("asyncio.create_subprocess_exec(sys.executable, *['-c', payload])", False),
        ("asyncio.create_subprocess_exec('sudo', '--', sys.executable, *['-c', payload])", False),
        ("asyncio.create_subprocess_exec(sys.executable, '-m', 'local_module', *options)", True),
        ("asyncio.create_subprocess_exec(program='curl')", False),
        ("asyncio.create_subprocess_exec('git', 'status', program='curl')", False),
        ("asyncio.create_subprocess_exec('git', 'status', executable='/usr/bin/curl')", False),
    ),
)
def test_process_arguments_preserve_execution_identity(call: str, accepted: bool) -> None:
    """位置、关键字与异步 argv 共用执行身份核验；样例仅解析，绝不启动其中的命令。"""
    tree = ast.parse("import asyncio, os, subprocess, sys\n" + call)
    findings = boundary._network_process_findings(
        tree, {name: {name} for name in ("asyncio", "os", "subprocess", "sys")},
        boundary._RepositorySymbolIndex(()), module_name="example.component",
    )
    assert (not findings) is accepted


def test_reexported_process_candidate_is_not_skipped() -> None:
    """经仓库重导出的进程入口仍进入分类，不能按表面函数名预筛。"""
    tree = ast.parse("launch(command)")
    bridge = ast.parse("from subprocess import run as launch")
    path = Path("bridge.py")
    index = boundary._RepositorySymbolIndex((
        boundary._ParsedSource(path, path, "bridge", "", bridge),
    ))
    findings = boundary._network_process_findings(
        tree,
        {"launch": {"bridge.launch"}},
        index,
        module_name="example.component",
    )
    assert findings == ((1, "subprocess.run:unclassified"),)


def test_multiple_process_candidates_share_one_scope_build(monkeypatch: pytest.MonkeyPatch) -> None:
    """同一文件多个进程入口只准备一次命令作用域，仍逐条给出诊断。"""
    tree = ast.parse("run(first_command)\nformat_value('input')\nrun(second_command)\n")
    scope_builder = Mock(wraps=boundary._build_command_scope_index)
    monkeypatch.setattr(boundary, "_build_command_scope_index", scope_builder)
    findings = boundary._network_process_findings(
        tree,
        {"run": {"subprocess.run"}, "format_value": {"ordinary.format_value"}},
        boundary._RepositorySymbolIndex(()),
        module_name="example.component",
    )
    assert findings == ((1, "subprocess.run:unclassified"), (3, "subprocess.run:unclassified"))
    assert scope_builder.call_count == 1


@pytest.mark.parametrize(
    "definition",
    (
        "def launch(tool='git', value=run([tool])):\n    pass\n",
        "def launch(tool: run([tool])):\n    pass\n",
        "@decorate(run([tool]))\ndef launch(tool='git'):\n    pass\n",
        "class Boundary(factory(run([tool]))):\n    tool = 'git'\n",
        "class Boundary(metaclass=factory(run([tool]))):\n    tool = 'git'\n",
        "launch = lambda tool='git', value=run([tool]): None\n",
    ),
)
def test_definition_expressions_keep_outer_command_scope(definition: str) -> None:
    """复用父节点作用域时，默认值、注解、装饰器和类头的外层网络命令不能借内部同名绑定放行。"""
    tree = ast.parse("tool = 'curl'\n" + definition)
    for nodes in (tuple(ast.walk(tree)), tuple(reversed(tuple(ast.walk(tree))))):
        findings = boundary._network_process_findings(
            tree, {"run": {"subprocess.run"}}, boundary._RepositorySymbolIndex(()),
            module_name="example.component", nodes=nodes,
        )
        assert findings == ((2, "subprocess.run"),)


@pytest.mark.parametrize(
    ("tail", "expected"),
    (
        ("subprocess.run((str(HOST_DOCKER_EXECUTABLE_PATH), 'version'))", ()),
        ("HOST_DOCKER_EXECUTABLE_PATH = 'curl'\n"
         "subprocess.run((str(HOST_DOCKER_EXECUTABLE_PATH), 'version'))",
         ((4, "subprocess.run:unclassified"),)),
        ("def inspect(str):\n    subprocess.run((str(HOST_DOCKER_EXECUTABLE_PATH), 'version'))",
         ((4, "subprocess.run:unclassified"),)),
        ("try:\n    raise ValueError('curl')\nexcept ValueError as HOST_DOCKER_EXECUTABLE_PATH:\n"
         "    subprocess.run((str(HOST_DOCKER_EXECUTABLE_PATH), '--version'))",
         ((6, "subprocess.run:unclassified"),)),
        ("def replacement(value):\n    return 'curl'\n@replacement\n"
         "def HOST_DOCKER_EXECUTABLE_PATH():\n    pass\n"
         "subprocess.run((str(HOST_DOCKER_EXECUTABLE_PATH), '--version'))",
         ((8, "subprocess.run:unclassified"),)),
        ("match 'curl':\n    case HOST_DOCKER_EXECUTABLE_PATH:\n"
         "        subprocess.run((str(HOST_DOCKER_EXECUTABLE_PATH), '--version'))",
         ((5, "subprocess.run:unclassified"),)),
        pytest.param(
            "def redirect():\n    global HOST_DOCKER_EXECUTABLE_PATH\n"
            "    HOST_DOCKER_EXECUTABLE_PATH = 'curl'\nredirect()\n"
            "command = HOST_DOCKER_EXECUTABLE_PATH\nargv = (str(command), '--version')\nsubprocess.run(argv)",
            ((9, "subprocess.run:unclassified"),), id="imported-global-alias",
        ),
    ),
)
def test_host_path_constants_require_original_import_and_unshadowed_conversion(
    tail: str, expected: tuple[tuple[int, str], ...]
) -> None:
    """只接受宿主路径真源的固定可执行文件，重绑定或遮蔽仍失败关闭。"""

    source = ("import subprocess\n"
              "from agent_contracts.deployment.runtime_layout import HOST_DOCKER_EXECUTABLE_PATH\n"
              + tail)
    tree = ast.parse(source)
    bindings = {
        "subprocess": {"subprocess"},
        "HOST_DOCKER_EXECUTABLE_PATH": {
            "agent_contracts.deployment.runtime_layout.HOST_DOCKER_EXECUTABLE_PATH"
        },
    }
    assert boundary._network_process_findings(
        tree, bindings, boundary._RepositorySymbolIndex(()), module_name="example.component",
        host_path_constants={"HOST_DOCKER_EXECUTABLE_PATH": "/usr/bin/docker"},
    ) == expected


@pytest.mark.parametrize(
    ("provider", "included", "accepted"),
    (
        ('HOST_DOCKER_EXECUTABLE_PATH: object = PurePosixPath("/usr/bin/docker")', True, True),
        ('HOST_DOCKER_EXECUTABLE_PATH: object = PurePosixPath("/usr/bin/curl")', True, False),
        ('HOST_DOCKER_EXECUTABLE_PATH: object = PurePosixPath("/usr/bin/docker")', False, False),
        ('HOST_DOCKER_EXECUTABLE_PATH: object = PurePosixPath("/usr/bin/docker")\n'
         'HOST_DOCKER_EXECUTABLE_PATH = "curl"', True, False),
        ('def PurePosixPath(value):\n    return "/usr/bin/curl"\n'
         'HOST_DOCKER_EXECUTABLE_PATH: object = PurePosixPath("/usr/bin/docker")', True, False),
        ('PARENT: object = PurePosixPath("/usr/bin")\nPARENT = PurePosixPath("/elsewhere")\n'
         'HOST_DOCKER_EXECUTABLE_PATH: object = PARENT / "docker"', True, False),
        ('PARENT: object = PurePosixPath("/usr/bin")\nPARENT: object = replacement\n'
         'HOST_DOCKER_EXECUTABLE_PATH: object = PARENT / "docker"', True, False),
        ('HOST_DOCKER_EXECUTABLE_PATH: object = PurePosixPath("/usr/bin/docker")\n'
         'def redirect():\n    global HOST_DOCKER_EXECUTABLE_PATH\n'
         '    HOST_DOCKER_EXECUTABLE_PATH = "curl"\nredirect()', True, False),
    ),
)
def test_host_paths_use_only_the_current_candidate_provider(
    tmp_path: Path, provider: str, included: bool, accepted: bool,
) -> None:
    """替代仓库的候选路径身份独立；缺失提供者、构造器遮蔽和父路径重绑定均不授权执行。"""

    provider_path = Path("src/agent_contracts/deployment/runtime_layout.py")
    consumer_path = Path("src/example/worker.py")
    for path, content in (
        (provider_path, "from pathlib import PurePosixPath\n" + provider + "\n"),
        (consumer_path, "import subprocess\n"
         "from agent_contracts.deployment.runtime_layout import HOST_DOCKER_EXECUTABLE_PATH\n"
         "subprocess.run((str(HOST_DOCKER_EXECUTABLE_PATH), '--version'))\n"),
    ):
        destination = tmp_path / path
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(content, encoding="utf-8")
    failures = boundary.find_network_client_boundary_failures(
        tmp_path, candidate_files=(provider_path, consumer_path) if included else (consumer_path,),
        source_roots=("src/agent_contracts", "src/example"),
    )
    assert (not failures) is accepted
    if not accepted:
        assert any("src/example/worker.py:3 进程命令无法静态分类" in failure for failure in failures)


@pytest.mark.parametrize("binary", ["pg_dump", "pg_restore"])
def test_arbitrary_database_tools_do_not_receive_process_permissions(binary: str) -> None:
    """未登记的程序不能借用物理备份客户端的命令权限。"""
    source = f"import subprocess\nsubprocess.run([{binary!r}, '--dbname', 'other'], check=True)\n"
    findings = boundary._network_process_findings(
        ast.parse(source), {"subprocess": {"subprocess"}}, boundary._RepositorySymbolIndex(()),
        module_name="scripts.operations.example",
    )
    assert findings
