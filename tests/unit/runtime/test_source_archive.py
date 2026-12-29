"""无 Git 源码包的离线构建身份和完整性回归。"""

import hashlib
import json
import os
import subprocess
from pathlib import Path
from zipfile import ZipFile

import pytest

from scripts.common.install_source_identity import tracked_git_source_identity
from scripts.common.source_archive import ARCHIVE_MANIFEST, SourceArchive, is_source_archive, verify_source_archive
from scripts.release.source_archive import build_archive

pytestmark = pytest.mark.unit


def _prepare(root: Path) -> None:
    """模拟从可信发布包解压出的最小文件集合。"""
    (root / "release").mkdir(parents=True)
    files = {}
    for name in ("pyproject.toml", "uv.lock", "release/current.json", "lyfk"):
        (root / name).write_bytes(name.encode())
        files[name] = hashlib.sha256(name.encode()).hexdigest()
    record = {"schema": "LyraFlockSource/1", "commit": "a" * 40, "commit_time": "2026-01-01T00:00:00+00:00",
              "files": files}
    (root / ARCHIVE_MANIFEST).write_text(json.dumps(record), encoding="utf-8")


@pytest.mark.parametrize("reason", ["changed", "removed", "extra", "hardlink", "shadow", "metadata", "duplicate"])
def test_offline_verification_fails_closed(tmp_path: Path, reason: str) -> None:
    """即便清单可见也要拒绝额外源码、别名和异常元数据。"""
    root = tmp_path.resolve() / "release-source"
    _prepare(root)
    assert is_source_archive(root)
    assert verify_source_archive(root).commit == "a" * 40
    assert tracked_git_source_identity(root)["tracked_worktree_clean"]
    marker = root / ARCHIVE_MANIFEST
    if reason == "changed":
        (root / "lyfk").write_bytes(b"changed")
    elif reason == "removed":
        (root / "uv.lock").unlink()
    elif reason == "extra":
        (root / "extra.py").write_bytes(b"pass")
    elif reason == "hardlink":
        os.link(root / "lyfk", tmp_path / "outside")
    elif reason == "shadow":
        (root / ".git").mkdir()
        assert not is_source_archive(root)
    elif reason == "metadata":
        marker.write_text(marker.read_text().replace("2026-01-01T00:00:00+00:00", "2026-01-01"))
    else:
        marker.write_text('{"schema":"LyraFlockSource/1",' + marker.read_text()[1:])
    with pytest.raises((ValueError, OSError)):
        verify_source_archive(root)


def test_offline_package_is_reproducible_and_preserves_executable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """在独立检出下导出两次，确认不携带本地文件、历史或构建依赖。"""
    root = tmp_path.resolve() / "checkout"
    _prepare(root)
    (root / ARCHIVE_MANIFEST).unlink()

    def git(*args: str) -> None:
        """本地临时仓库不配置任何远端或签名钩子。"""
        subprocess.run(("git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                        "-c", "commit.gpgsign=false", "-c", "core.hooksPath=disabled", "-C", str(root), *args),
                       check=True, capture_output=True,
                       env={**{k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")},
                            "GIT_COMMITTER_DATE": "2026-02-01T05:45:01+05:45"})

    git("init", "--object-format=sha1")
    git("add", ".")
    git("update-index", "--chmod=+x", "lyfk")
    if os.name != "nt":
        (root / "lyfk").chmod(0o755)
    git("commit", "-m", "Initial source")
    first, second = tmp_path / "one.zip", tmp_path / "two.zip"
    assert build_archive(root, first) == build_archive(root, second)
    with ZipFile(first) as archive:
        assert archive.getinfo("lyfk").external_attr >> 16 == 0o100755
        assert not any(path.startswith(".git/") for path in archive.namelist())
        assert json.loads(archive.read(ARCHIVE_MANIFEST))["commit_time"] == "2026-02-01T05:45:01+05:45"
        assert archive.getinfo("lyfk").date_time == (2026, 2, 1, 0, 0, 0)
        archive.extractall(tmp_path / "copy")
    copied = (tmp_path / "copy").resolve()
    assert verify_source_archive(copied).commit == tracked_git_source_identity(root)["commit"]
    (copied / "frontend/node_modules").mkdir(parents=True)
    (copied / "frontend/node_modules/ignored").touch()
    assert verify_source_archive(copied).commit == tracked_git_source_identity(root)["commit"]
    def add_file_while_verifying(path: Path) -> SourceArchive:
        """模拟导出与另一进程创建文件交错的窗口。"""
        (root / "new.py").touch()
        return verify_source_archive(path)

    raced = tmp_path / "changed.zip"
    monkeypatch.setattr("scripts.release.source_archive.verify_source_archive", add_file_while_verifying)
    with pytest.raises(ValueError, match="archive_source_changed"):
        build_archive(root, raced)
    assert not raced.exists()
    with pytest.raises(ValueError, match="archive_source_dirty"):
        build_archive(root, tmp_path / "mixed.zip")
