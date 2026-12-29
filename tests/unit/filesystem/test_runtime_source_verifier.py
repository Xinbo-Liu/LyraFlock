"""镜像 runtime 源码与正式 distribution 只读验证器的行为测试。"""

from __future__ import annotations

import base64
import errno
import hashlib
import importlib.metadata
import json
import os
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

from agent_contracts.deployment.runtime_modules import (
    RUNTIME_SCRIPTS_DIRECTORY_MODE,
    RUNTIME_SCRIPTS_FILE_MODE,
)
from app.filesystem import runtime_source_verifier as verifier


def _sha256(value: bytes) -> str:
    """返回 manifest 使用的十六进制 SHA-256。"""

    return hashlib.sha256(value).hexdigest()


def _record_hash(value: bytes, *, algorithm: str = "sha256") -> str:
    """返回 wheel RECORD 使用的 URL-safe 无填充摘要。"""

    digest = hashlib.new(algorithm, value).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def _write_runtime_tree(root: Path) -> tuple[Path, Path]:
    """写入最小 scripts package 及与之严格一致的 v2 manifest。"""

    source_root = root / "scripts"
    source_root.mkdir(parents=True)
    if os.name == "posix":
        source_root.chmod(RUNTIME_SCRIPTS_DIRECTORY_MODE)
    files = {
        "__init__.py": b"",
        "smoke.py": b"VALUE = 'ok'\n",
    }
    for relative, content in files.items():
        destination = source_root / relative
        destination.write_bytes(content)
        if os.name == "posix":
            destination.chmod(RUNTIME_SCRIPTS_FILE_MODE)
    manifest = root / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "version": 2,
                "staging_modules": ["scripts.smoke"],
                "files": [
                    {"path": relative, "sha256": _sha256(content)}
                    for relative, content in sorted(files.items())
                ],
            },
            sort_keys=True,
        ),
        encoding="utf-8",
    )
    return source_root, manifest


def test_runtime_source_manifest_rejects_duplicate_keys_and_noncanonical_paths(
    tmp_path: Path,
) -> None:
    """JSON 重复键和规范化后改变的路径都不能进入文件闭集。"""

    duplicate = tmp_path / "duplicate.json"
    duplicate.write_text(
        '{"version":2,"version":2,"staging_modules":["scripts.smoke"],'
        '"files":[{"path":"smoke.py","sha256":"' + "0" * 64 + '"}]}',
        encoding="utf-8",
    )
    with pytest.raises(verifier.RuntimeSourceVerificationError, match="重复键"):
        verifier.load_runtime_source_manifest(duplicate)

    noncanonical = tmp_path / "noncanonical.json"
    noncanonical.write_text(
        json.dumps(
            {
                "version": 2,
                "staging_modules": ["scripts.smoke"],
                "files": [{"path": "nested//smoke.py", "sha256": "0" * 64}],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(verifier.RuntimeSourceVerificationError, match="路径或摘要非法"):
        verifier.load_runtime_source_manifest(noncanonical)


def test_runtime_source_tree_rejects_extra_file_and_hash_drift(tmp_path: Path) -> None:
    """镜像 scripts 的普通文件闭集与摘要必须逐项匹配 stager manifest。"""

    source_root, manifest = _write_runtime_tree(tmp_path)
    verifier.verify_runtime_source_tree(source_root, manifest)

    injected = source_root / "injected.py"
    injected.write_text("VALUE = 'injected'\n", encoding="utf-8")
    if os.name == "posix":
        injected.chmod(RUNTIME_SCRIPTS_FILE_MODE)
    with pytest.raises(verifier.RuntimeSourceVerificationError, match="文件闭集"):
        verifier.verify_runtime_source_tree(source_root, manifest)
    injected.unlink()

    (source_root / "smoke.py").write_text("VALUE = 'tampered'\n", encoding="utf-8")
    with pytest.raises(verifier.RuntimeSourceVerificationError, match="文件摘要"):
        verifier.verify_runtime_source_tree(source_root, manifest)


def test_runtime_source_tree_rejects_links(
    tmp_path: Path,
    symlink_path: Callable[[Path, Path], None],
) -> None:
    """scripts 根内的符号链接不能借 manifest 摘要指向闭包外文件。"""

    source_root, manifest = _write_runtime_tree(tmp_path)
    target = tmp_path / "outside.py"
    target.write_text("VALUE = 'outside'\n", encoding="utf-8")
    link = source_root / "link.py"
    symlink_path(link, target)
    with pytest.raises(verifier.RuntimeSourceVerificationError, match="不得包含链接"):
        verifier.verify_runtime_source_tree(source_root, manifest)


class _FakeDistribution:
    """把测试目录暴露为 ``importlib.metadata.Distribution`` 的最小替身。"""

    def __init__(
        self,
        site_root: Path,
        files: tuple[importlib.metadata.PackagePath, ...] | None,
        *,
        entry_points: tuple[importlib.metadata.EntryPoint, ...] = (),
    ) -> None:
        self._site_root = site_root
        self.files = files
        self.entry_points = entry_points

    def locate_file(self, path: object) -> Path:
        """按 RECORD 相对路径定位测试文件。"""

        return self._site_root / str(path)


def _package_path(
    relative: str,
    content: bytes,
    *,
    algorithm: str | None = "sha256",
) -> importlib.metadata.PackagePath:
    """构造携带 RECORD hash/size 元数据的 PackagePath。"""

    path = importlib.metadata.PackagePath(relative)
    path.size = len(content)
    path.hash = (
        importlib.metadata.FileHash(f"{algorithm}={_record_hash(content, algorithm=algorithm)}")
        if algorithm is not None
        else None
    )
    return path


def _installed_distribution(
    root: Path,
) -> tuple[_FakeDistribution, dict[str, importlib.metadata.PackagePath]]:
    """写入最小完整 package/dist-info RECORD 投影。"""

    contents = {
        "app/__init__.py": b"",
        "app/runtime.py": b"VALUE = 'ok'\n",
        "demo-1.0.dist-info/METADATA": b"Name: demo\nVersion: 1.0\n",
        "demo-1.0.dist-info/RECORD": b"record\n",
    }
    paths: dict[str, importlib.metadata.PackagePath] = {}
    for relative, content in contents.items():
        destination = root / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(content)
        paths[relative] = _package_path(
            relative,
            content,
            algorithm=None if relative.endswith("/RECORD") else "sha256",
        )
    return _FakeDistribution(root, tuple(paths.values())), paths


def _install_distribution_metadata(
    monkeypatch: pytest.MonkeyPatch,
    distribution: _FakeDistribution,
    *,
    owners: list[str] | None = None,
) -> None:
    """把 anchor import 的 Owner 和 distribution 固定到测试对象。"""

    monkeypatch.setattr(
        importlib.metadata,
        "packages_distributions",
        lambda: {"app": ["demo"] if owners is None else owners},
    )
    monkeypatch.setattr(importlib.metadata, "distribution", lambda _name: distribution)


def test_installed_distribution_accepts_complete_sha256_record(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """完整 RECORD 的包根由安装元数据派生，不依赖手写包数量或名称列表。"""

    distribution, _paths = _installed_distribution(tmp_path)
    _install_distribution_metadata(monkeypatch, distribution)

    assert verifier.verify_installed_project_distribution() == ("app",)


def test_installed_distribution_accepts_declared_console_script_record(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """安装器生成的前导父级脚本条目只能指向当前解释器脚本目录与声明入口。"""

    site_root = tmp_path / ".venv/lib/python3.12/site-packages"
    script_root = tmp_path / ".venv/bin"
    distribution, paths = _installed_distribution(site_root)
    script = b"#!/app/.venv/bin/python\n"
    script_path = script_root / "kbctl"
    script_path.parent.mkdir(parents=True)
    script_path.write_bytes(script)
    relative = "../../../bin/kbctl"
    distribution.files = (*paths.values(), _package_path(relative, script))
    distribution.entry_points = (
        importlib.metadata.EntryPoint(
            name="kbctl",
            value="app.runtime:main",
            group="console_scripts",
        ),
    )
    monkeypatch.setattr(sys, "executable", str(script_root / "python"))
    _install_distribution_metadata(monkeypatch, distribution)

    assert verifier.verify_installed_project_distribution() == ("app",)


@pytest.mark.parametrize("relative", ("../../../bin/other", "../../outside/kbctl"))
def test_installed_distribution_rejects_undeclared_or_outside_console_script(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    relative: str,
) -> None:
    """RECORD 不得借前导父级段登记未声明入口或解释器脚本目录外文件。"""

    site_root = tmp_path / ".venv/lib/python3.12/site-packages"
    script_root = tmp_path / ".venv/bin"
    distribution, paths = _installed_distribution(site_root)
    content = b"#!/app/.venv/bin/python\n"
    destination = site_root / relative
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(content)
    distribution.files = (*paths.values(), _package_path(relative, content))
    distribution.entry_points = (
        importlib.metadata.EntryPoint(
            name="kbctl",
            value="app.runtime:main",
            group="console_scripts",
        ),
    )
    monkeypatch.setattr(sys, "executable", str(script_root / "python"))
    _install_distribution_metadata(monkeypatch, distribution)

    with pytest.raises(verifier.RuntimeSourceVerificationError, match="越界或动态路径"):
        verifier.verify_installed_project_distribution()


@pytest.mark.parametrize(
    ("mutation", "message"),
    (
        ("missing", "缺少 RECORD"),
        ("duplicate", "路径重复"),
        ("escape", "越界或动态路径"),
        ("extra_pyc", "文件闭集"),
        ("tamper", "摘要不一致"),
        ("non_sha256", "摘要算法非法"),
        ("unhashed", "仅允许 RECORD 自身无摘要"),
    ),
)
def test_installed_distribution_rejects_record_drift(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mutation: str,
    message: str,
) -> None:
    """RECORD 缺失、重复、越界、未哈希或文件漂移都失败关闭。"""

    distribution, paths = _installed_distribution(tmp_path)
    if mutation == "missing":
        distribution.files = None
    elif mutation == "duplicate":
        assert distribution.files is not None
        distribution.files = (*distribution.files, paths["app/__init__.py"])
    elif mutation == "escape":
        assert distribution.files is not None
        distribution.files = (*distribution.files, _package_path("../escape.py", b"x"))
    elif mutation == "extra_pyc":
        (tmp_path / "app" / "runtime.pyc").write_bytes(b"injected")
    elif mutation == "tamper":
        (tmp_path / "app" / "runtime.py").write_bytes(b"VALUE = 'tampered'\n")
    elif mutation == "non_sha256":
        path = paths["app/runtime.py"]
        content = b"VALUE = 'ok'\n"
        path.hash = importlib.metadata.FileHash(
            f"sha512={_record_hash(content, algorithm='sha512')}"
        )
    elif mutation == "unhashed":
        paths["app/runtime.py"].hash = None
    _install_distribution_metadata(monkeypatch, distribution)

    with pytest.raises(verifier.RuntimeSourceVerificationError, match=message):
        verifier.verify_installed_project_distribution()


def test_installed_distribution_rejects_multiple_anchor_owners(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """anchor import 同时由多个 distribution 声明时拒绝选择任一候选。"""

    distribution, _paths = _installed_distribution(tmp_path)
    _install_distribution_metadata(monkeypatch, distribution, owners=["demo", "shadow"])
    with pytest.raises(verifier.RuntimeSourceVerificationError, match="唯一 distribution"):
        verifier.verify_installed_project_distribution()


def test_static_verification_never_executes_staging_module(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """构建层验证即使成功也不得执行可写入 rootfs 的 staging 顶层代码。"""

    source_root, manifest = _write_runtime_tree(tmp_path)
    marker = tmp_path / "executed"
    malicious = source_root / "smoke.py"
    content = f"from pathlib import Path\nPath({str(marker)!r}).write_text('bad')\n".encode()
    malicious.write_bytes(content)
    document = json.loads(manifest.read_text(encoding="utf-8"))
    document["files"][1]["sha256"] = _sha256(content)
    manifest.write_text(json.dumps(document, sort_keys=True), encoding="utf-8")
    monkeypatch.setattr(
        verifier,
        "verify_installed_project_distribution",
        lambda: ("app",),
    )

    assert verifier.verify_runtime_image_sources(source_root, manifest) == (
        "app",
        "scripts.smoke",
    )
    assert not marker.exists()


@pytest.mark.skipif(os.name != "posix", reason="容器 POSIX owner/mode 合同")
def test_runtime_container_filesystem_closes_role_modes_and_sibling_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """真实容器验收同时闭合 scripts 元数据、必需文件和 sibling 负面路径。"""

    source_root, manifest = _write_runtime_tree(tmp_path)
    manifest.unlink()
    (tmp_path / ".venv").mkdir()
    required = tmp_path / "start.py"
    required.write_text("raise SystemExit(0)\n", encoding="utf-8")
    required.chmod(RUNTIME_SCRIPTS_FILE_MODE)
    monkeypatch.setattr(
        verifier,
        "verify_installed_project_distribution",
        lambda: ("app",),
    )
    identity = (os.geteuid(), os.getegid())

    assert verifier.verify_runtime_container_filesystem(
        source_root,
        expected_package_roots=("app",),
        staging_modules=("scripts.smoke",),
        excluded_staging_modules=("scripts.forbidden",),
        required_application_files=(required,),
        excluded_application_files=(tmp_path / "deploy" / "runtime-policy.json",),
        expected_uid=identity[0],
        expected_gid=identity[1],
    ) == ("app", "scripts.smoke")

    (source_root / "smoke.py").chmod(0o600)
    with pytest.raises(verifier.RuntimeSourceVerificationError, match="所有权或模式非法"):
        verifier.verify_runtime_container_filesystem(
            source_root,
            expected_package_roots=("app",),
            staging_modules=("scripts.smoke",),
            excluded_staging_modules=("scripts.forbidden",),
            required_application_files=(required,),
            excluded_application_files=(tmp_path / "deploy" / "runtime-policy.json",),
            expected_uid=identity[0],
            expected_gid=identity[1],
        )
    (source_root / "smoke.py").chmod(RUNTIME_SCRIPTS_FILE_MODE)
    forbidden = source_root / "forbidden.py"
    forbidden.write_text("VALUE = 1\n", encoding="utf-8")
    forbidden.chmod(RUNTIME_SCRIPTS_FILE_MODE)
    with pytest.raises(verifier.RuntimeSourceVerificationError, match="sibling 专属"):
        verifier.verify_runtime_container_filesystem(
            source_root,
            expected_package_roots=("app",),
            staging_modules=("scripts.smoke",),
            excluded_staging_modules=("scripts.forbidden",),
            required_application_files=(required,),
            excluded_application_files=(tmp_path / "deploy" / "runtime-policy.json",),
            expected_uid=identity[0],
            expected_gid=identity[1],
        )


@pytest.mark.skipif(os.name != "posix", reason="容器 POSIX owner/mode 合同")
def test_runtime_container_filesystem_closes_application_side_file_surface(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """release 输入派生侧文件之外，不允许 sibling 文件或任意额外应用一级内容。"""

    source_root, manifest = _write_runtime_tree(tmp_path)
    manifest.unlink()
    (tmp_path / ".venv").mkdir()
    policy = tmp_path / "deploy" / "runtime-policy.json"
    policy.parent.mkdir()
    policy.parent.chmod(RUNTIME_SCRIPTS_DIRECTORY_MODE)
    policy.write_text("{}\n", encoding="utf-8")
    policy.chmod(RUNTIME_SCRIPTS_FILE_MODE)
    backend_entry = tmp_path / "start.py"
    monkeypatch.setattr(
        verifier,
        "verify_installed_project_distribution",
        lambda: ("app",),
    )
    identity = (os.geteuid(), os.getegid())

    assert verifier.verify_runtime_container_filesystem(
        source_root,
        expected_package_roots=("app",),
        staging_modules=("scripts.smoke",),
        excluded_staging_modules=(),
        required_application_files=(policy,),
        excluded_application_files=(backend_entry,),
        expected_uid=identity[0],
        expected_gid=identity[1],
    ) == ("app", "scripts.smoke")

    for invalid_directory_mode in (0o644, 0o777):
        policy.parent.chmod(invalid_directory_mode)
        try:
            with pytest.raises(
                verifier.RuntimeSourceVerificationError,
                match="应用目录所有权或模式非法",
            ):
                verifier.verify_runtime_container_filesystem(
                    source_root,
                    expected_package_roots=("app",),
                    staging_modules=("scripts.smoke",),
                    excluded_staging_modules=(),
                    required_application_files=(policy,),
                    excluded_application_files=(backend_entry,),
                    expected_uid=identity[0],
                    expected_gid=identity[1],
                )
        finally:
            policy.parent.chmod(RUNTIME_SCRIPTS_DIRECTORY_MODE)

    backend_entry.write_text("raise SystemExit(0)\n", encoding="utf-8")
    backend_entry.chmod(RUNTIME_SCRIPTS_FILE_MODE)
    with pytest.raises(verifier.RuntimeSourceVerificationError, match="sibling 专属应用"):
        verifier.verify_runtime_container_filesystem(
            source_root,
            expected_package_roots=("app",),
            staging_modules=("scripts.smoke",),
            excluded_staging_modules=(),
            required_application_files=(policy,),
            excluded_application_files=(backend_entry,),
            expected_uid=identity[0],
            expected_gid=identity[1],
        )

    backend_entry.unlink()
    (tmp_path / "unexpected.txt").write_text("drift\n", encoding="utf-8")
    with pytest.raises(verifier.RuntimeSourceVerificationError, match="应用文件闭集"):
        verifier.verify_runtime_container_filesystem(
            source_root,
            expected_package_roots=("app",),
            staging_modules=("scripts.smoke",),
            excluded_staging_modules=(),
            required_application_files=(policy,),
            excluded_application_files=(backend_entry,),
            expected_uid=identity[0],
            expected_gid=identity[1],
        )

    (tmp_path / "unexpected.txt").unlink()
    (tmp_path / "unexpected-directory").mkdir()
    (tmp_path / "unexpected-directory").chmod(RUNTIME_SCRIPTS_DIRECTORY_MODE)
    with pytest.raises(verifier.RuntimeSourceVerificationError, match="应用文件闭集"):
        verifier.verify_runtime_container_filesystem(
            source_root,
            expected_package_roots=("app",),
            staging_modules=("scripts.smoke",),
            excluded_staging_modules=(),
            required_application_files=(policy,),
            excluded_application_files=(backend_entry,),
            expected_uid=identity[0],
            expected_gid=identity[1],
        )


@pytest.mark.skipif(os.name != "posix", reason="容器 /proc 挂载合同")
def test_read_only_runtime_root_requires_ro_mount_and_erofs_write_rejection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """只读验收不能把普通权限拒绝误报为 rootfs 只读。"""

    original_read_text = Path.read_text

    def read_mountinfo(
        path: Path,
        encoding: str | None = None,
        errors: str | None = None,
    ) -> str:
        """只替换当前进程 mountinfo，其他文件读取保持真实。"""

        if path == Path("/proc/self/mountinfo"):
            return "1 0 0:1 / / ro,relatime - overlay overlay ro\n"
        return original_read_text(path, encoding=encoding, errors=errors)

    def reject_write(
        _path: object,
        _flags: int,
        _mode: int = RUNTIME_SCRIPTS_FILE_MODE,
    ) -> int:
        """模拟内核因只读挂载拒绝创建探针文件。"""

        raise OSError(errno.EROFS, "read-only file system")

    monkeypatch.setattr(Path, "read_text", read_mountinfo)
    monkeypatch.setattr(os, "open", reject_write)
    verifier.verify_read_only_runtime_root(tmp_path)

    def reject_by_permissions(
        _path: object,
        _flags: int,
        _mode: int = RUNTIME_SCRIPTS_FILE_MODE,
    ) -> int:
        """模拟可写根上仅由 DAC 产生的拒绝。"""

        raise OSError(errno.EACCES, "permission denied")

    monkeypatch.setattr(os, "open", reject_by_permissions)
    with pytest.raises(verifier.RuntimeSourceVerificationError, match="并非只读文件系统"):
        verifier.verify_read_only_runtime_root(tmp_path)
