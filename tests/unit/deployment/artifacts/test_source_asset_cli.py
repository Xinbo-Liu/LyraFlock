"""源码资产命令的用途选择、缓存身份、离线准备与指定程序执行。"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from collections.abc import Mapping
from contextlib import ExitStack
from pathlib import Path
from typing import Any

import pytest

from scripts.assets import __main__ as cli
from scripts.assets import distribution, package_inputs, planning, runtime
from scripts.assets.files import status_group
from scripts.assets.groups import AssetFile, AssetGroup, AssetReference
from scripts.assets.locked_inputs import AssetPreparationError
from scripts.common.repository_layout import REPOSITORY_ROOT
from tests.unit.deployment.artifacts.asset_test_support import _group, _write


@pytest.mark.parametrize("manual", ("scripts/README.md", "deploy/OPERATIONS.md"))
def test_documented_asset_selections_resolve_in_current_catalog(manual: str) -> None:
    """两份操作指南中可直接复制的资产用途都应能在当前平台目录中解析。"""

    content = (REPOSITORY_ROOT / manual).read_text(encoding="utf-8")
    selected = sorted(set(re.findall(r"--module[ =]([a-z0-9.:/_-]+)", content)))
    assert selected
    matrix = planning.selected_module_matrix(REPOSITORY_ROOT, selected, ("windows/amd64", "linux/amd64"))
    assert all("frontend/workbench" in resolved for resolved in matrix.values())


@pytest.mark.parametrize("location", ("target", "external"))
def test_preparation_observe_reuses_only_current_target_materialization(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    location: str,
) -> None:
    """同次目标 materialize 已验真的文件不再二次摘要；外部来源不能替代目标 status。"""

    source, assets = tmp_path / "source", tmp_path / "assets"
    assets.mkdir()
    platform = runtime.host_target()
    module = "backend/gateway-build"
    _write(
        source,
        "scripts/assets/catalog.toml",
        (
            f'[platforms."{platform}"]\n'
            f'[modules."{module}"]\n'
            'kind="go-cache"\n'
            'tool="caddy"\n'
        ).encode(),
    )
    reference = AssetReference(
        "sample.lock", module, hashlib.sha256(b"lock selection").hexdigest(),
    )
    group = AssetGroup.from_inputs(platform, module, (), (reference,))
    payload = b"verified"
    member = AssetFile(
        "powershell/pwsh",
        hashlib.sha256(payload).hexdigest(),
        maximum_bytes=len(payload),
    )
    expanded = AssetGroup(
        group.platform,
        group.module,
        group.input_id,
        (member,),
        group.references,
    )
    target_root = assets / group.relative_root
    external_root = tmp_path / "external-group"
    materialize_root = target_root if location == "target" else external_root
    _write(materialize_root, member.relative_path, payload)

    arguments = [
        "status",
        "--source-root",
        str(source),
        "--asset-root",
        str(assets),
        "--module",
        module,
    ]
    if location == "external":
        arguments.extend(["--source-group", f"{module}={external_root}"])
    args = cli._parser().parse_args(arguments)
    materialize_calls: list[Path] = []

    def materialize(
        selected: AssetGroup,
        source_root: Path,
        source_group_root: Path,
        **_kwargs: Any,
    ) -> AssetGroup:
        assert selected == group
        assert source_root == source
        materialize_calls.append(source_group_root)
        return expanded

    real_status_group = status_group
    status_calls: list[str] = []

    def observe_status(selected: AssetGroup, **kwargs: Any) -> Any:
        status_calls.append(selected.module)
        return real_status_group(selected, **kwargs)

    monkeypatch.setattr(cli, "materialize_group", materialize)
    monkeypatch.setattr(cli, "status_group", observe_status)
    with ExitStack() as stack:
        observed_group, results = cli.Preparation(args, stack).observe(group)

    assert observed_group == expanded
    assert materialize_calls == [materialize_root]
    if location == "target":
        assert status_calls == []
        assert [(item.relative_path, item.status) for item in results] == [
            (f"{group.relative_root}/{member.relative_path}", "ready"),
        ]
    else:
        assert status_calls == [module]
        assert [(item.relative_path, item.status) for item in results] == [
            (f"{group.relative_root}/{member.relative_path}", "missing"),
        ]


def test_cli_exec_reuses_same_process_native_tool_verification(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CLI exec 的原生工具只验原包一次；独立环境构造仍自行重新验真。"""

    source, assets = tmp_path / "source", tmp_path / "assets"
    assets.mkdir()
    platform = runtime.host_target()
    module = "toolchain/sample"
    _write(
        source,
        "scripts/assets/catalog.toml",
        (
            f'[platforms."{platform}"]\n'
            f'[modules."{module}"]\n'
            'kind="tool"\n'
            'tool="python"\n'
            f'[modules."{module}".entrypoints."{platform}"]\n'
            'python="bin/sample"\n'
        ).encode(),
    )
    group = _group(module=module)
    _write(assets, f"{group.relative_root}/{group.files[0].relative_path}", b"original")
    tree = assets / group.relative_root / ".native"
    entry = _write(tree, "bin/sample", b"verified entry")
    if os.name == "posix":
        entry.chmod(0o755)
    spec = {
        "kind": "tool",
        "tool": "python",
        "entrypoints": {platform: {"python": "bin/sample"}},
    }
    args = cli._parser().parse_args(
        [
            "exec",
            "--source-root",
            str(source),
            "--asset-root",
            str(assets),
            "--module",
            module,
            "--",
            "sample",
        ]
    )
    cli_calls: list[str] = []

    def verified_tool(
        selected: AssetGroup,
        asset_root: Path,
        selected_spec: Mapping[str, object],
    ) -> tuple[Path, dict[str, Path]]:
        assert selected == group
        assert asset_root == assets
        assert selected_spec == spec
        cli_calls.append(selected.module)
        return tree, {"python": entry}

    monkeypatch.setattr(cli, "native_tool", verified_tool)
    monkeypatch.setenv("UV_PYTHON", "stale-python")
    monkeypatch.setattr(
        cli,
        "status_group",
        lambda *_args, **_kwargs: pytest.fail("exec native tool must not be hashed before native_tool"),
    )

    with ExitStack() as stack:
        preparation = cli.Preparation(args, stack)
        observed_group, results = preparation.observe_for_execution(group, spec)

        assert observed_group == group
        assert cli_calls == [module]
        assert [(item.relative_path, item.status) for item in results] == [
            (f"{group.relative_root}/{group.files[0].relative_path}", "ready"),
        ]

        monkeypatch.setattr(
            runtime,
            "native_tool",
            lambda *_args, **_kwargs: pytest.fail("same-process binding must be reused"),
        )
        environment = runtime._child_environment_from_verified_groups(  # noqa: SLF001
            source,
            assets,
            (group,),
            verified_native_tools=preparation.runtime_tool_bindings,
        )
        assert str(entry.parent) in environment["PATH"].split(os.pathsep)
        assert environment["UV_PYTHON"] == str(entry)

    standalone_calls: list[str] = []

    def standalone_tool(
        selected: AssetGroup,
        asset_root: Path,
        selected_spec: Mapping[str, object],
    ) -> tuple[Path, dict[str, Path]]:
        assert selected == group and asset_root == assets and selected_spec["tool"] == "python"
        standalone_calls.append(selected.module)
        return tree, {"python": entry}

    monkeypatch.setattr(runtime, "native_tool", standalone_tool)
    standalone_environment = runtime.child_environment(source, assets, (group,))
    assert standalone_calls == [module]
    assert str(entry.parent) in standalone_environment["PATH"].split(os.pathsep)
    assert standalone_environment["UV_PYTHON"] == str(entry)


@pytest.mark.parametrize("platforms,modules,expected", [
    pytest.param(
        ["linux/amd64", "windows/amd64"], ["host", "container"],
        {"linux/amd64": ("base", "host", "container"), "windows/amd64": ("base", "host")}, id="bare-matrix",
    ),
    pytest.param(
        ["linux/amd64"], ["host", "container"],
        {"linux/amd64": ("base", "host", "container")}, id="bare-linux",
    ),
    pytest.param(["windows/amd64"], ["host", "container"], "platform_mismatch:container", id="bare-unsupported"),
    pytest.param(
        ["linux/amd64", "windows/amd64"], ["windows/amd64:host", "linux/amd64:container"],
        {"linux/amd64": ("container",), "windows/amd64": ("base", "host")}, id="scoped-sparse-matrix",
    ),
    pytest.param(
        ["linux/amd64", "windows/amd64"], ["windows/amd64:host"],
        {"windows/amd64": ("base", "host")}, id="scoped-only-one-platform",
    ),
    pytest.param(
        ["linux/amd64", "windows/amd64", "linux/amd64"], ["host", "windows/amd64:host", "windows/amd64:host"],
        {"linux/amd64": ("base", "host"), "windows/amd64": ("base", "host")}, id="mixed-deduplication",
    ),
    pytest.param(
        ["linux/arm64"], ["linux/arm64:host"], {"linux/arm64": ("base", "host")}, id="catalog-platform",
    ),
    pytest.param(["windows/amd64"], ["other/target:host"], "asset_selection_invalid", id="unknown-platform"),
    pytest.param(["windows/amd64"], ["linux/amd64:host"], "asset_selection_invalid", id="unselected-platform"),
    pytest.param(
        ["windows/amd64", "linux/amd64"], ["windows/amd64:container"],
        "platform_mismatch:container", id="scoped-unsupported",
    ),
    pytest.param(["windows/amd64"], ["windows/amd64:absent"], "asset_module_invalid", id="unknown-module"),
    pytest.param(["windows/amd64"], ["windows/amd64:"], "asset_module_invalid", id="empty-module"),
    pytest.param(["windows/amd64"], [":host"], "asset_selection_invalid", id="empty-platform"),
    pytest.param(["windows/amd64"], ["windows/amd64::host"], "asset_module_invalid", id="extra-separator"),
    pytest.param(["windows/amd64"], ["invalid"], "platform_mismatch", id="dependency-platform"),
])
def test_publication_matrix_uses_only_declared_platform_module_combinations(
    tmp_path: Path, platforms: list[str], modules: list[str], expected: dict[str, tuple[str, ...]] | str,
) -> None:
    """限定选择只改变用途矩阵；原依赖与无前缀身份保持，不支持或畸形选择明确失败。"""
    _write(tmp_path, "scripts/assets/catalog.toml", b'''
[platforms."linux/amd64"]
[platforms."windows/amd64"]
[platforms."linux/arm64"]
[modules.base]
kind="tool"
[modules.host]
kind="tool"
requires=["base"]
[modules.container]
kind="components"
platforms=["linux/amd64"]
[modules.unselected]
kind="python"
requires=["absent"]
[modules.invalid]
kind="tool"
requires=["container"]
''')
    if isinstance(expected, str):
        with pytest.raises(AssetPreparationError, match=expected):
            planning.selected_module_matrix(tmp_path, modules, platforms)
        return
    result = planning.selected_module_matrix(tmp_path, modules, platforms)
    assert result == expected


def test_validation_asset_cache_identity_tracks_only_selected_lock_inputs(tmp_path: Path) -> None:
    """选中声明与锁变化更新缓存身份，未选中用途、平台和锁不影响当前身份。"""

    catalog = _write(
        tmp_path,
        "scripts/assets/catalog.toml",
        b"""
[platforms."linux/amd64"]
[modules."frontend/a"]
kind="npm"
lock="frontend/a/package-lock.json"
[modules."frontend/b"]
kind="npm"
lock="frontend/b/package-lock.json"
""",
    )
    selected_lock = _write(tmp_path, "frontend/a/package-lock.json", b'{"lockfileVersion":3,"a":1}\n')
    unselected_lock = _write(tmp_path, "frontend/b/package-lock.json", b'{"lockfileVersion":3,"b":1}\n')

    first = planning.validation_asset_cache_identity(
        tmp_path,
        ["frontend/a"],
        ["linux/amd64"],
    )
    unselected_lock.write_bytes(b'{"lockfileVersion":3,"b":2}\n')
    assert planning.validation_asset_cache_identity(
        tmp_path,
        ["frontend/a"],
        ["linux/amd64"],
    ) == first

    catalog.write_bytes(
        catalog.read_bytes().replace(b'[modules."frontend/b"]\nkind="npm"',
                                     b'[modules."frontend/b"]\nkind="future-kind"')
        + b'\n[platforms."windows/amd64"]\nnpm_os="win32"\n'
    )
    assert planning.validation_asset_cache_identity(tmp_path, ["frontend/a"], ["linux/amd64"]) == first

    catalog.write_bytes(catalog.read_bytes().replace(
        b'[modules."frontend/a"]', b'[modules."frontend/a"]\nplatforms=["linux/amd64"]',
    ))
    selected_declaration = planning.validation_asset_cache_identity(tmp_path, ["frontend/a"], ["linux/amd64"])
    assert selected_declaration != first

    catalog.write_bytes(catalog.read_bytes().replace(
        b'[platforms."linux/amd64"]', b'[platforms."linux/amd64"]\nnpm_cpu="arm64"',
    ))
    selected_platform = planning.validation_asset_cache_identity(tmp_path, ["frontend/a"], ["linux/amd64"])
    assert selected_platform != selected_declaration

    selected_lock.write_bytes(b'{"lockfileVersion":3,"a":2}\n')
    assert planning.validation_asset_cache_identity(
        tmp_path,
        ["frontend/a"],
        ["linux/amd64"],
    ) != selected_platform


@pytest.mark.parametrize(
    ("module", "changed_path", "replacement"),
    (
        ("tool", ("tool_archives", "sample", "platforms", "linux/amd64", "sha256"), "d" * 64),
        ("buildx", ("deployment_tools", "buildx_version"), "2.0"),
        ("buildx", ("deployment_tools", "buildx_linux_amd64_sha256"), "d" * 64),
        ("components", ("container_images", "backend_python"), "python:3.12@sha256:" + "d" * 64),
        ("components", ("container_images", "gateway_runtime"), "alpine:3.24@sha256:" + "d" * 64),
        ("components", ("deployment_tools", "buildkit_image"), "moby/buildkit:v2.0@sha256:" + "d" * 64),
    ),
)
def test_validation_asset_cache_identity_ignores_unrelated_supply_sections(
    tmp_path: Path, module: str, changed_path: tuple[str, ...], replacement: str,
) -> None:
    """缓存身份跟踪选中工具与镜像的原锁字段，无关 Actions 或其他用途的变更不制造 miss。"""

    _write(
        tmp_path,
        "scripts/assets/catalog.toml",
        b"""
[platforms."linux/amd64"]
[modules.tool]
kind="tool"
tool="sample"
[modules.buildx]
kind="buildx"
[modules.components]
kind="supply-components"
""",
    )
    supply_path = _write(
        tmp_path,
        "release/supply-chain.lock.json",
        json.dumps({
            "github_actions": {"actions/checkout": "a" * 40},
            "container_images": {
                "backend_python": "python:3.12@sha256:" + "b" * 64,
                "gateway_runtime": "alpine:3.24@sha256:" + "b" * 64,
            },
            "deployment_tools": {
                "buildx_version": "1.0",
                "buildx_linux_amd64_sha256": "b" * 64,
                "buildkit_image": "moby/buildkit:v1.0@sha256:" + "b" * 64,
            },
            "tool_archives": {
                "sample": {
                    "version_source": "literal:1.0",
                    "platforms": {
                        "linux/amd64": {
                            "filename": "sample.tar.gz",
                            "url": "https://example.invalid/sample.tar.gz",
                            "sha256": "b" * 64,
                            "size": 1,
                        },
                    },
                },
            },
        }).encode(),
    )

    first = planning.validation_asset_cache_identity(tmp_path, [module], ["linux/amd64"])
    document = json.loads(supply_path.read_text(encoding="utf-8"))
    if module == "tool":
        platforms = document["tool_archives"]["sample"]["platforms"]
        platforms["windows/amd64"] = {**platforms["linux/amd64"], "sha256": "d" * 64}
        platforms["linux/amd64"]["url"] = "https://mirror.example/sample.tar.gz"
    document["github_actions"]["actions/cache"] = "c" * 40
    if module != "components":
        document["container_images"]["backend_python"] = "python:3.12@sha256:" + "c" * 64
    if module != "buildx":
        document["deployment_tools"]["buildx_version"] = "3.0"
    supply_path.write_text(json.dumps(document), encoding="utf-8")
    assert planning.validation_asset_cache_identity(tmp_path, [module], ["linux/amd64"]) == first

    selected = document
    for key in changed_path[:-1]:
        selected = selected[key]
    selected[changed_path[-1]] = replacement
    supply_path.write_text(json.dumps(document), encoding="utf-8")
    assert planning.validation_asset_cache_identity(tmp_path, [module], ["linux/amd64"]) != first


def test_validation_asset_cache_identity_rejects_unknown_module_kind(tmp_path: Path) -> None:
    """新增资产 kind 未定义缓存输入时必须失败关闭，禁止静默沿用旧缓存。"""

    _write(
        tmp_path,
        "scripts/assets/catalog.toml",
        b"""
[platforms."linux/amd64"]
[modules.future]
kind="future-kind"
""",
    )

    with pytest.raises(AssetPreparationError, match="asset_cache_identity_unsupported:future-kind"):
        planning.validation_asset_cache_identity(tmp_path, ["future"], ["linux/amd64"])


def test_cli_cache_key_is_read_only_and_does_not_require_asset_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """cache-key 只读取锁输入，不创建正式资产根或触发准备副作用。"""

    source = tmp_path / "source"
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    _write(
        source,
        "scripts/assets/catalog.toml",
        b"""
[platforms."linux/amd64"]
[modules."frontend/a"]
kind="npm"
lock="frontend/a/package-lock.json"
""",
    )
    _write(source, "frontend/a/package-lock.json", b'{"lockfileVersion":3}\n')

    assert cli.main([
        "cache-key",
        "--source-root",
        str(source),
        "--platform",
        "linux/amd64",
        "--module",
        "frontend/a",
    ]) == 0

    result = json.loads(capsys.readouterr().out)
    assert result["schema"] == "lyraflockAssetCacheIdentity/v1"
    assert len(result["cache_key"]) == 64
    assert list(tmp_path.iterdir()) == [source]


def test_cli_failure_reports_only_stable_active_group_identity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """资产组操作失败时保留稳定原因和组身份，不把本机路径、URL 或凭据带入机器输出。"""
    source = tmp_path / "source"
    assets = tmp_path / "assets"
    group = _group(module="sample")
    _write(source, "scripts/assets/catalog.toml", (
        f'[platforms."{group.platform}"]\n[modules.sample]\nkind="python"\n'
    ).encode())
    monkeypatch.setattr(cli, "plan_groups", lambda *args, **kwargs: (group,))

    def fail_prepare(*_args: Any, **_kwargs: Any) -> Any:
        raise package_inputs.DistributionError("registry_operation_failed")

    monkeypatch.setattr(cli.Preparation, "prepare", fail_prepare)
    monkeypatch.setenv("LYRAFLOCK_ASSET_TOKEN", "synthetic-private-value")

    assert cli.main([
        "prepare",
        "--source-root",
        str(source),
        "--asset-root",
        str(assets),
        "--module",
        "sample",
    ]) == 1

    failure = json.loads(capsys.readouterr().out)
    assert failure == {
        "status": "failed",
        "reason": "registry_operation_failed",
        "group": {
            "platform": group.platform,
            "module": group.module,
            "input_id": group.input_id,
        },
    }
    encoded = json.dumps(failure, ensure_ascii=False)
    assert str(source) not in encoded
    assert str(assets) not in encoded
    assert "synthetic-private-value" not in encoded


@pytest.mark.parametrize("modules", [("sample",), ("sample", "extra")], ids=("single-root", "multiple-roots"))
@pytest.mark.parametrize("kind", ("python", "npm"))
def test_cli_new_root_prepares_and_executes_exact_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, modules: tuple[str, ...], kind: str,
) -> None:
    """真实子进程只取得当前选择的缓存；多根、路径编码和父进程旧选择不改变身份或退出码。"""
    source = tmp_path / "source"
    assets = tmp_path / "new assets,encoded"
    inputs = tmp_path / "inputs"
    groups = tuple(_group(module=module) for module in modules)
    catalog = f'[platforms."{groups[0].platform}"]\n' + "".join(
        f'[modules.{module}]\nkind="{kind}"\nlock="{module}/package-lock.json"\n' for module in modules
    )
    _write(source, "scripts/assets/catalog.toml", catalog.encode())
    _write(inputs, "member.dat", b"original")
    monkeypatch.setattr(cli, "plan_groups", lambda *args, **kwargs: groups)
    monkeypatch.setenv("LYRAFLOCK_ASSET_TOKEN", "synthetic-private-value")
    projected_variables = ("UV_FIND_LINKS", "PIP_FIND_LINKS", "LYRAFLOCK_ASSET_NPM_CACHES", "UV_PYTHON")
    for name in projected_variables:
        monkeypatch.setenv(name, "stale-selection")
    for name in tuple(os.environ):
        if name.lower().startswith("npm_config_"):
            monkeypatch.delenv(name)
    for name, value in {
        "NPM_CONFIG_CACHE": "stale-selection",
        "NPM_CONFIG_OFFLINE": "false",
        "NPM_CONFIG_FETCH_RETRIES": "4",
        "npm_config_cache": "stale-lowercase-cache",
        "NpM_CoNfIg_CaChE": "stale-mixedcase-cache",
        "npm_config_offline": "false",
        "NPM_CONFIG_FETCH-RETRIES": "7",
        "NPM_CONFIG_REGISTRY": "https://registry.example.invalid/",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("ASSET_PARENT_MARKER", "preserved")
    parent_environment = dict(os.environ)
    common = ["--source-root", str(source), "--asset-root", str(assets)]
    for module in modules:
        common.extend(["--module", module])
    assert not assets.exists()
    sources = [arg for module in modules for arg in ("--source-group", module + "=" + str(inputs))]
    assert cli.main(["prepare", *common, *sources]) == 0
    for group in groups:
        assert (assets / group.relative_root / "member.dat").read_bytes() == b"original"

    real_status_group = status_group
    status_calls: list[str] = []

    def recording_status_group(group: AssetGroup, **kwargs: Any) -> Any:
        """记录 exec 对每个明确资产组的完整 status 核验次数，并委托原实现。"""

        status_calls.append(group.module)
        return real_status_group(group, **kwargs)

    monkeypatch.setitem(vars(cli), "status_group", recording_status_group)
    wheelhouse_uris = [(assets / group.relative_root).as_uri() for group in groups]
    output = source / "child.json"
    program = (
        "import json,os,pathlib,sys; "
        "pathlib.Path('child.json').write_text(json.dumps({'cwd':os.getcwd(),"
        "'offline':os.environ.get('UV_OFFLINE'),'links':os.environ.get('UV_FIND_LINKS'),"
        "'pip_links':os.environ.get('PIP_FIND_LINKS'),"
        "'npm_caches':os.environ.get('LYRAFLOCK_ASSET_NPM_CACHES'),"
        "'npm_config':{key:value for key,value in os.environ.items() if key.lower().startswith('npm_config_')},"
        "'parent_marker':os.environ.get('ASSET_PARENT_MARKER'),"
        "'python':os.environ.get('UV_PYTHON'),"
        "'credential_present':'LYRAFLOCK_ASSET_TOKEN' in os.environ,'args':sys.argv[1:]})); sys.exit(7)"
    )
    assert cli.main(["exec", *common, "--", sys.executable, "-B", "-c", program, "literal argument"]) == 7
    assert status_calls == list(modules)
    result = json.loads(output.read_text())
    npm_caches = {str(source / group.module): str(assets / group.relative_root / "npm-cache") for group in groups}
    npm_config = {
        "NPM_CONFIG_OFFLINE": "true", "NPM_CONFIG_FETCH_RETRIES": "0",
        "NPM_CONFIG_REGISTRY": "https://registry.example.invalid/",
    }
    if kind == "npm" and len(modules) == 1:
        npm_config["NPM_CONFIG_CACHE"] = next(iter(npm_caches.values()))
    assert result == {
        "cwd": str(source), "offline": "true", "links": ",".join(wheelhouse_uris) if kind == "python" else None,
        "pip_links": " ".join(wheelhouse_uris) if kind == "python" else None,
        "npm_caches": json.dumps(npm_caches, ensure_ascii=False) if kind == "npm" else None,
        "npm_config": npm_config,
        "parent_marker": "preserved",
        "python": None,
        "credential_present": False, "args": ["literal argument"],
    }
    assert dict(os.environ) == parent_environment


@pytest.mark.parametrize("isolation", ("-I", "-E"))
@pytest.mark.parametrize("selection", ("absolute", "path-lookup"))
def test_asset_python_execution_forbids_bytecode_before_isolated_startup(
    tmp_path: Path, isolation: str, selection: str,
) -> None:
    """资产绑定的解释器在忽略环境时仍禁写启动缓存及业务模块字节码。"""
    module_root, cache = tmp_path / "modules", tmp_path / "bytecode"
    module_root.mkdir()
    (module_root / "probe.py").write_text("value = 73\n", encoding="utf-8")
    python = Path(sys.executable)
    environment = {
        **os.environ, "UV_PYTHON": str(python.resolve()), "PYTHONDONTWRITEBYTECODE": "",
        "PATH": str(python.parent) + os.pathsep + os.environ["PATH"],
    }
    selected = str(python) if selection == "absolute" else python.name
    assert runtime.execute(
        (selected, isolation, "-X", "pycache_prefix=" + str(cache), "-c",
         "import sys; sys.path.insert(0, sys.argv[1]); import probe; "
         "assert probe.value == 73 and sys.flags.dont_write_bytecode", str(module_root)),
        environment, cwd=tmp_path,
    ) == 0
    assert not cache.exists() and not (module_root / "__pycache__").exists()


@pytest.mark.parametrize(("fault", "reason"), (
    ("unchanged", None), ("content", "native_member_hash_mismatch"),
    ("extra", "native_tree_members_mismatch"), ("removed", "execution_native_tree_removed"),
))
def test_asset_exec_rechecks_native_tree_and_preserves_changed_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    fault: str, reason: str | None,
) -> None:
    """真实子进程结束后必须复核缓存，内容、闭包和目录缺失不得由重解包隐藏。"""
    source, assets = tmp_path / "source", tmp_path / "assets"
    group = _group(b"original tool", "tool.bin", module="sample")
    _write(source, "scripts/assets/catalog.toml", (
        f'[platforms."{group.platform}"]\n'
        '[modules.sample]\nkind="tool"\ntool="sample"\nnative_format="executable"\n'
        f'[modules.sample.entrypoints."{runtime.host_target()}"]\nsample="entry.bin"\n'
    ).encode())
    _write(assets, group.relative_root + "/tool.bin", b"original tool")
    monkeypatch.setattr(cli, "plan_groups", lambda *_args, **_kwargs: (group,))
    tree = assets / group.relative_root / ".native"
    program = (
        "import sys; from pathlib import Path; p=Path(sys.argv[1]); mode=sys.argv[2]; "
        "(p/'entry.bin').write_bytes(b'changed') if mode=='content' else "
        "(p/'extra.pyc').write_bytes(b'unregistered') if mode=='extra' else "
        "p.rename(p.with_name('.retained')) if mode=='removed' else None; sys.exit(7)"
    )
    result = cli.main([
        "exec", "--source-root", str(source), "--asset-root", str(assets), "--module", "sample",
        "--", sys.executable, "-B", "-c", program, str(tree), fault,
    ])
    assert result == (7 if reason is None else 1)
    if reason is not None:
        assert json.loads(capsys.readouterr().out)["reason"] == reason
    if fault == "content":
        assert (tree / "entry.bin").read_bytes() == b"changed"
    elif fault == "extra":
        assert (tree / "extra.pyc").read_bytes() == b"unregistered"
    elif fault == "removed":
        assert not tree.exists() and (tree.with_name(".retained") / "entry.bin").is_file()
    assert (assets / group.relative_root / "tool.bin").read_bytes() == b"original tool"


@pytest.mark.parametrize("failure,online,expected_calls", [
    ("oci_source_missing", True, 1), ("oci_source_missing", False, 0),
    ("hash_mismatch", True, 0), ("oci_source_permission_denied", True, 0),
    ("oci_source_transport_failed", True, 0),
])
def test_cli_component_only_true_missing_can_fetch_published_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str, online: bool, expected_calls: int,
) -> None:
    """原件缺失才允许显式已发布来源；损坏、无权限和传输失败不能被第二次联网覆盖。"""
    source, assets = tmp_path / "source", tmp_path / "assets"
    group = _group()
    _write(source, "scripts/assets/catalog.toml", (
        f'[platforms."{group.platform}"]\n[modules.sample]\nkind="components"\n'
    ).encode())
    monkeypatch.setattr(cli, "plan_groups", lambda *args, **kwargs: (group,))
    calls: list[str] = []

    def unavailable(*args: Any, **kwargs: Any) -> Any:
        raise AssetPreparationError(failure)

    def network(self: Any) -> Any:
        calls.append("network")
        return {}, object()

    def pull(
        client: Any, reference: str, selected: AssetGroup, root: Path, **kwargs: Any,
    ) -> AssetGroup:
        _write(root, selected.relative_root + "/member.dat", b"original")
        return selected

    monkeypatch.setattr(cli, "prepare_component_group", unavailable)
    monkeypatch.setattr(cli.Preparation, "network", network)
    monkeypatch.setattr(cli, "select_artifact", lambda *args: "fixed")
    monkeypatch.setattr(distribution, "pull_group", pull)
    arguments = ["prepare", "--source-root", str(source), "--asset-root", str(assets), "--module", "sample"]
    if online:
        arguments.append("--online")
    assert cli.main(arguments) == (0 if expected_calls else 1)
    assert len(calls) == expected_calls
    assert (assets / group.relative_root / "member.dat").exists() == bool(expected_calls)
