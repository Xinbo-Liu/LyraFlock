"""核验选定原生工具的解包、入口与子进程环境。"""

from __future__ import annotations

import gzip
import io
import json
import os
import shlex
import stat
import sys
import tarfile
import zipfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from scripts.assets import runtime
from scripts.assets.locked_inputs import AssetPreparationError, regular_digest
from scripts.common.stable_file_input import StableFileReader, consume_stable_regular_file
from tests.unit.deployment.artifacts.asset_test_support import _group, _tar, _write


@pytest.mark.parametrize("mutation", ["changed", "extra", "missing_parent"])
def test_native_tree_rechecks_bytes_and_rejects_injected_files(tmp_path: Path, mutation: str) -> None:
    """原生目录不能缓存成功或容纳原包之外的新文件；损坏现场不得被覆盖。"""
    archive = _tar(tmp_path / "tool.tar", [("bin/original", b"tool", tarfile.REGTYPE)])
    group = _group(archive.read_bytes(), "tool.tar", module="toolchain/sample")
    _write(tmp_path, group.relative_root + "/tool.tar", archive.read_bytes())
    tree = runtime.native_tree(group, tmp_path)
    existing = tree / "bin/original"
    before = existing.stat()
    assert runtime.native_tree(group, tmp_path) == tree
    assert existing.stat().st_mtime_ns == before.st_mtime_ns
    if mutation == "missing_parent":
        existing.unlink()
        existing.parent.rmdir()
        with pytest.raises((AssetPreparationError, OSError)):
            runtime.native_tree(group, tmp_path)
        assert not existing.parent.exists()
        return
    changed = existing if mutation == "changed" else tree / "bin/injected"
    changed.write_bytes(b"altered")
    with pytest.raises(AssetPreparationError):
        runtime.native_tree(group, tmp_path)
    assert changed.read_bytes() == b"altered"


def test_native_tree_reuse_hashes_only_the_locked_archive(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """复用仍完整比较每个展开成员，但密码学摘要只对锁定原归档计算一次。"""

    archive = _tar(
        tmp_path / "tool.tar",
        [
            ("bin/tool", b"tool-bytes", tarfile.REGTYPE),
            ("lib/data", b"library-bytes", tarfile.REGTYPE),
        ],
    )
    payload = archive.read_bytes()
    group = _group(payload, "tool.tar", module="toolchain/sample")
    locked = _write(tmp_path, group.relative_root + "/tool.tar", payload)
    tree = runtime.native_tree(group, tmp_path)
    real_digest = regular_digest
    digested_paths: list[Path] = []

    def recording_digest(path: Path, **kwargs: Any) -> str:
        digested_paths.append(path)
        return real_digest(path, **kwargs)

    monkeypatch.setattr("scripts.assets.files._regular_digest", recording_digest)

    assert runtime.native_tree(group, tmp_path) == tree
    assert digested_paths == [locked]
    assert (tree / "bin/tool").read_bytes() == b"tool-bytes"
    assert (tree / "lib/data").read_bytes() == b"library-bytes"


@pytest.mark.parametrize("variant", ["case_distinct", "duplicate", "escape", "link_escape"])
def test_native_archive_names_follow_host_filesystem_and_keep_containment(tmp_path: Path, variant: str) -> None:
    """Linux 原生大小写成员及树内链接可复用；Windows 别名、真实重名和逃逸仍拒绝。"""
    packed = io.BytesIO()
    with tarfile.open(fileobj=packed, mode="w", format=tarfile.USTAR_FORMAT) as archive:
        entries = [("tool/Upper", b"first"), ("tool/upper", b"second")]
        if variant == "duplicate":
            entries[1] = ("tool/Upper", b"replacement")
        elif variant == "escape":
            entries[1] = ("../outside", b"escape")
        elif variant == "link_escape":
            entries = entries[:1]
        for name, payload in entries:
            member = tarfile.TarInfo(name)
            member.size = len(payload)
            member.mode = 0o644
            archive.addfile(member, io.BytesIO(payload))
        link = tarfile.TarInfo("tool/current")
        link.type = tarfile.SYMTYPE
        link.linkname = "../../outside" if variant == "link_escape" else "Upper"
        archive.addfile(link)
    payload = packed.getvalue()
    group = _group(payload, "tool.tar", module="toolchain/sample")
    locked = _write(tmp_path, group.relative_root + "/tool.tar", payload)
    if variant != "case_distinct" or os.name == "nt":
        with pytest.raises(AssetPreparationError, match="native_archive_(path|link)_invalid"):
            runtime.native_tree(group, tmp_path)
        assert not (locked.parent / ".native").exists()
        assert not (tmp_path / "outside").exists()
        return
    tree = runtime.native_tree(group, tmp_path)
    upper, lower, link_path = tree / "tool/Upper", tree / "tool/upper", tree / "tool/current"
    assert upper.read_bytes() == link_path.read_bytes() == b"first"
    assert lower.read_bytes() == b"second"
    assert link_path.is_symlink() and os.readlink(link_path) == "Upper"
    before = [(path.lstat().st_ino, path.lstat().st_mtime_ns) for path in (upper, lower, link_path)]
    assert runtime.native_tree(group, tmp_path) == tree
    assert before == [(path.lstat().st_ino, path.lstat().st_mtime_ns) for path in (upper, lower, link_path)]
    (tree / "tool/UPPER").write_bytes(b"first")
    with pytest.raises(AssetPreparationError, match="native_tree_members_mismatch"):
        runtime.native_tree(group, tmp_path)


@pytest.mark.parametrize("variant", ["internal", "escape", "cycle", "reentry"])
def test_native_archive_link_graph_is_contained_before_publication(tmp_path: Path, variant: str) -> None:
    """全部链接形成后的真实目标必须留在原生树内；首次发布与复用遵守同一边界。"""
    links = {
        "internal": (("a", "tool/b"), ("tool/b", "../tool/data")),
        "escape": (("a", "b/.."), ("b", ".")),
        "cycle": (("a", "b"), ("b", "a")),
        "reentry": (("a", "../tree/tool/data"), ("b", "a")),
    }[variant]
    packed = io.BytesIO()
    with tarfile.open(fileobj=packed, mode="w", format=tarfile.USTAR_FORMAT) as archive:
        member = tarfile.TarInfo("tool/data")
        member.size, member.mode = 4, 0o644
        archive.addfile(member, io.BytesIO(b"data"))
        for name, target in links:
            link = tarfile.TarInfo(name)
            link.type, link.linkname = tarfile.SYMTYPE, target
            archive.addfile(link)
    payload = packed.getvalue()
    group = _group(payload, "tool.tar", module="toolchain/sample")
    locked = _write(tmp_path, group.relative_root + "/tool.tar", payload)
    if variant != "internal" or os.name == "nt":
        with pytest.raises(AssetPreparationError, match="^native_archive_link_invalid$"):
            runtime.native_tree(group, tmp_path)
        assert not (locked.parent / ".native").exists()
        assert locked.read_bytes() == payload
        return
    tree = runtime.native_tree(group, tmp_path)
    assert (tree / "a").read_bytes() == (tree / "tool/b").read_bytes() == b"data"
    assert (tree / "a").resolve().is_relative_to(tree)
    before = [(tree / name).lstat().st_ino for name, _target in links]
    assert runtime.native_tree(group, tmp_path) == tree
    assert before == [(tree / name).lstat().st_ino for name, _target in links]


@pytest.mark.skipif(os.name != "posix", reason="验证 POSIX 原生入口执行位及复用模式漂移")
def test_native_declared_entrypoint_projects_execute_bit_without_changing_other_members(tmp_path: Path) -> None:
    """原包无执行位时仅登记入口获得 755；普通文件保持 644，复用拒绝人为权限漂移。"""
    packed = io.BytesIO()
    with tarfile.open(fileobj=packed, mode="w", format=tarfile.USTAR_FORMAT) as archive:
        for name in ("bin/tool", "bin/library"):
            member = tarfile.TarInfo(name)
            member.mode, member.size = 0o644, 4
            archive.addfile(member, io.BytesIO(b"data"))
    payload = packed.getvalue()
    group = _group(payload, "tool.tar", module="toolchain/sample")
    original = _write(tmp_path, group.relative_root + "/tool.tar", payload)
    spec = {"entrypoints": {group.platform: {"tool": "bin/tool"}}}
    tree, entries = runtime.native_tool(group, tmp_path, spec)
    entry, library = entries["tool"], tree / "bin/library"
    assert entry.stat().st_mode & 0o777 == 0o755
    assert library.stat().st_mode & 0o777 == 0o644
    assert original.read_bytes() == payload
    before = [(path.stat().st_ino, path.stat().st_mtime_ns) for path in (entry, library)]
    assert runtime.native_tool(group, tmp_path, spec) == (tree, entries)
    assert before == [(path.stat().st_ino, path.stat().st_mtime_ns) for path in (entry, library)]
    entry.chmod(0o644)
    with pytest.raises(AssetPreparationError, match="native_entrypoint_not_executable"):
        runtime.executable(tree, "tool", relative_path="bin/tool")
    with pytest.raises(AssetPreparationError, match="native_member_mode_mismatch"):
        runtime.native_tool(group, tmp_path, spec)
    assert entry.stat().st_mode & 0o777 == 0o644


def test_native_archive_replacement_cannot_change_executed_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """摘要核验后的同路径替换只能失败或消费原文件，不能发布未锁定工具字节。"""
    original = _tar(tmp_path / "original.tar", [("bin/tool", b"original", tarfile.REGTYPE)])
    replacement = _tar(tmp_path / "replacement.tar", [("bin/tool", b"injected", tarfile.REGTYPE)])
    group = _group(original.read_bytes(), "tool.tar", module="toolchain/sample")
    locked = _write(tmp_path, group.relative_root + "/tool.tar", original.read_bytes())
    open_archive = tarfile.open

    def swap_and_open(*args: Any, **kwargs: Any) -> tarfile.TarFile:
        os.replace(replacement, locked)
        return open_archive(*args, **kwargs)

    monkeypatch.setattr(tarfile, "open", swap_and_open)
    try:
        tree = runtime.native_tree(group, tmp_path)
    except (OSError, RuntimeError, ValueError):
        assert not (locked.parent / ".native").exists()
    else:
        assert (tree / "bin/tool").read_bytes() == b"original"


def test_native_tool_uses_declared_entrypoint_instead_of_matching_basename(tmp_path: Path) -> None:
    """原包可含 venv 同名模板；只消费当前平台的正式路径，缺件时不能退回模板。"""
    archive = _tar(tmp_path / "python.tar", [
        ("python/Lib/venv/scripts/nt/python.exe", b"venv stub", tarfile.REGTYPE),
        ("python/python.exe", b"interpreter", tarfile.REGTYPE),
    ])
    group = _group(archive.read_bytes(), "python.tar", module="toolchain/python")
    _write(tmp_path, group.relative_root + "/python.tar", archive.read_bytes())
    spec = {"entrypoints": {group.platform: {"python": "python/python.exe"}}}
    tree, entries = runtime.native_tool(group, tmp_path, spec)
    assert entries == {"python": tree / "python/python.exe"}
    assert entries["python"].read_bytes() == b"interpreter"
    spec["entrypoints"][group.platform]["python"] = "missing/python.exe"
    with pytest.raises(AssetPreparationError, match="native_entrypoint_missing:python"):
        runtime.native_tool(group, tmp_path, spec)


@pytest.mark.parametrize("suffix", [".tar.gz", ".zip"])
def test_native_tool_expands_only_locked_archive_stem(tmp_path: Path, suffix: str) -> None:
    """入口版本目录只来自锁定文件名，不能由同名候选或未知模板替代。"""
    archive = _tar(tmp_path / "input.tar", [
        ("node-current/node", b"runtime", tarfile.REGTYPE),
        ("node", b"unrelated", tarfile.REGTYPE),
    ])
    name = "node-current" + suffix
    if suffix == ".zip":
        packed = io.BytesIO()
        with zipfile.ZipFile(packed, "w") as zipped:
            zipped.writestr("node-current/node", b"runtime")
            zipped.writestr("node", b"unrelated")
        payload = packed.getvalue()
    else:
        payload = gzip.compress(archive.read_bytes(), mtime=0)
    group = _group(payload, name, module="toolchain/node")
    _write(tmp_path, group.relative_root + "/" + name, payload)
    spec = {"entrypoints": {group.platform: {"node": "{archive_stem}/node"}}}
    tree, entries = runtime.native_tool(group, tmp_path, spec)
    assert entries["node"] == tree / "node-current/node"
    spec["entrypoints"][group.platform]["node"] = "{unknown}/node"
    with pytest.raises(AssetPreparationError, match="native_entrypoints_invalid"):
        runtime.native_tool(group, tmp_path, spec)


def test_native_raw_binary_keeps_digest_and_declared_plugin_name(tmp_path: Path) -> None:
    """原始 Buildx 二进制按声明名称供原生消费；复用不改写，损坏原件不被覆盖。"""
    payload = b"locked executable bytes"
    group = _group(payload, "buildx-release-platform", module="toolchain/buildx")
    original = _write(tmp_path, group.relative_root + "/buildx-release-platform", payload)
    spec = {
        "native_format": "executable",
        "entrypoints": {group.platform: {"buildx": "docker-buildx"}},
    }
    tree, entries = runtime.native_tool(group, tmp_path, spec)
    target = entries["buildx"]
    before = target.stat()
    assert target.name == "docker-buildx"
    assert target.read_bytes() == original.read_bytes() == payload
    assert runtime.native_tool(group, tmp_path, spec) == (tree, entries)
    assert target.stat().st_mtime_ns == before.st_mtime_ns
    original.write_bytes(b"corrupt")
    with pytest.raises(AssetPreparationError, match="native_archive_hash_mismatch"):
        runtime.native_tool(group, tmp_path, spec)
    assert original.read_bytes() == b"corrupt"
    assert target.read_bytes() == payload


@pytest.mark.skipif(os.name != "posix", reason="执行 POSIX npm 启动入口")
def test_npm_entrypoints_preserve_selected_node_across_reuse_and_relocation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同一 npm 原包可供不同 Node 选择独立执行，复用拒绝入口内容、链接或执行模式漂移。"""
    source = tmp_path / "source tree"
    assets = tmp_path / "asset cache"
    platform = runtime.host_target()
    _write(source, "scripts/assets/catalog.toml", (
        '[modules.node]\nkind="tool"\ntool="node"\nnative_format="executable"\n'
        f'[modules.node.entrypoints."{platform}"]\nnode="bin/node"\n'
        '[modules.npm]\nkind="tool"\ntool="npm"\n'
        f'[modules.npm.entrypoints."{platform}"]\nnpm="package/bin/npm-cli.js"\n'
    ).encode())
    consumer = (
        b'import json, os, sys\nfrom pathlib import Path\n'
        b'Path(sys.argv[1]).write_text(json.dumps({'
        b'"node": os.environ["LYRAFLOCK_TEST_NODE_BINDING"], "arguments": sys.argv[2:]}))\n'
    )
    npm_payload = _tar(tmp_path / "npm.tar", [
        ("package/bin/npm-cli.js", consumer, tarfile.REGTYPE),
    ]).read_bytes()
    npm_group = _group(npm_payload, "npm.tar", module="npm")
    _write(assets, npm_group.relative_root + "/npm.tar", npm_payload)
    nodes = []
    for label in ("first", "second"):
        wrapper = (
            f'#!/bin/sh\nLYRAFLOCK_TEST_NODE_BINDING={label} '
            f'exec {shlex.quote(sys.executable)} -I -S -B "$@"\n'
        ).encode()
        node_group = _group(wrapper, "node", module="node")
        _write(assets, node_group.relative_root + "/node", wrapper)
        nodes.append(node_group)

    def consume(environment: dict[str, str], selected: str) -> None:
        """执行生成的入口，并由子进程回传实际解释器选择与参数。"""
        output = source / "result.json"
        assert runtime.execute(("npm", str(output), "literal argument"), environment, cwd=source) == 0
        assert json.loads(output.read_text()) == {"node": selected, "arguments": ["literal argument"]}

    first = runtime.child_environment(source, assets, (nodes[0], npm_group))
    consume(first, "first")
    first_entry = Path(first["PATH"].split(os.pathsep)[0]) / "npm"
    first_modified = first_entry.stat().st_mtime_ns
    second = runtime.child_environment(source, assets, (nodes[1], npm_group))
    consume(second, "second")
    consume(first, "first")
    assert runtime.child_environment(source, assets, (nodes[0], npm_group))["PATH"] == first["PATH"]
    assert first_entry.stat().st_mtime_ns == first_modified

    relocated = tmp_path / "relocated cache"
    assets.rename(relocated)
    moved = runtime.child_environment(source, relocated, (nodes[1], npm_group))
    consume(moved, "second")
    entry = Path(moved["PATH"].split(os.pathsep)[0]) / "npm"
    entry.chmod(0o644)
    replacement, retained = tmp_path / "replacement shim", tmp_path / "retained shim"
    _write(replacement, entry.name, entry.read_bytes()).chmod(0o755)

    def consume_with_replaced_parent[T](
        path: Path, *, max_bytes: int, allow_empty: bool, consumer: Callable[[StableFileReader], T],
    ) -> T:
        """正文仍来自原句柄；权限读取期间的同名路径指向另一份可执行入口。"""
        if path != entry:
            return consume_stable_regular_file(path, max_bytes=max_bytes, allow_empty=allow_empty, consumer=consumer)

        def read_open_file(reader: StableFileReader) -> T:
            entry.parent.rename(retained)
            replacement.rename(entry.parent)
            try:
                return consumer(reader)
            finally:
                entry.parent.rename(replacement)
                retained.rename(entry.parent)

        return consume_stable_regular_file(
            path, max_bytes=max_bytes, allow_empty=allow_empty, consumer=read_open_file,
        )

    with monkeypatch.context() as scope:
        scope.setattr(runtime, "consume_stable_regular_file", consume_with_replaced_parent)
        with pytest.raises(AssetPreparationError, match="^native_npm_shim_mismatch$"):
            runtime.child_environment(source, relocated, (nodes[1], npm_group))
    assert stat.S_IMODE(entry.stat().st_mode) == 0o644
    entry.chmod(0o755)
    linked_entry = tmp_path / "linked-npm"
    linked_entry.hardlink_to(entry)
    with pytest.raises(AssetPreparationError, match="^asset_file_invalid$"):
        runtime.child_environment(source, relocated, (nodes[1], npm_group))
    linked_entry.unlink()
    entry.write_text("changed entry")
    with pytest.raises(AssetPreparationError, match="^native_npm_shim_mismatch$"):
        runtime.child_environment(source, relocated, (nodes[1], npm_group))


@pytest.mark.skipif(os.name != "nt", reason="执行 Windows 批处理入口的路径边界")
def test_windows_npm_entry_runs_from_nested_asset_cache(tmp_path: Path) -> None:
    """缓存原包可以深度嵌套，批处理入口仍可执行并完整传递含空格参数。"""
    source, assets = tmp_path / "source", tmp_path / "asset cache"
    _write(source, "scripts/assets/catalog.toml", (
        b'[modules.node]\nkind="tool"\ntool="node"\n'
        b'[modules."toolchain/npm"]\nkind="tool"\ntool="npm"\n'
    ))
    node_group = _group(b"selected runtime", "node", module="node")
    npm_group = _group(b"selected npm", "npm", module="toolchain/npm")
    # 同一调用已核的工具映射只替换 JS 执行器，真实消费生成的 .cmd 和 Windows 进程创建边界。
    script = _write(assets, npm_group.relative_root + "/.native/package/bin/npm-cli.py", (
        b'import json,sys\nfrom pathlib import Path\n'
        b'Path(sys.argv[1]).write_text(json.dumps(sys.argv[2:]))\n'
    ))
    selected = {
        (node_group.platform, node_group.module, node_group.input_id): (Path(sys.executable).parent,
            {"node": Path(sys.executable)}),
        (npm_group.platform, npm_group.module, npm_group.input_id): (script.parent.parent.parent,
            {"npm": script}),
    }
    environment = runtime._child_environment_from_verified_groups(
        source, assets, (node_group, npm_group), verified_native_tools=selected,
    )
    output = tmp_path / "arguments.json"
    assert runtime.execute(("npm", str(output), "literal argument"), environment, cwd=source) == 0
    assert json.loads(output.read_text()) == ["literal argument"]


def test_child_environment_still_revalidates_standalone_asset_groups(
    tmp_path: Path,
) -> None:
    """绕过 CLI 的独立环境构造仍必须自行验真，篡改缓存不能取得执行环境。"""

    source = tmp_path / "source"
    assets = tmp_path / "assets"
    group = _group(module="sample")
    _write(source, "scripts/assets/catalog.toml", b'[modules.sample]\nkind="python"\n')
    member = _write(assets, group.relative_root + "/member.dat", b"original")

    environment = runtime.child_environment(source, assets, (group,))
    assert (assets / group.relative_root).as_uri() in environment["UV_FIND_LINKS"]

    member.write_bytes(b"tampered")
    with pytest.raises(AssetPreparationError, match="asset_group_not_ready:sample"):
        runtime.child_environment(source, assets, (group,))
