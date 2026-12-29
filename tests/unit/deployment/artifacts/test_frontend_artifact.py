"""验证 Vite 清单与实际静态文件闭包使用同一规范身份。"""

from __future__ import annotations

import hashlib
import json
import os
import stat
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest

from scripts.common.frontend_artifact import FrontendArtifactError, read_frontend_artifact


def _canonical(value: object) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False,
    ).encode("utf-8")


def _write_artifact(root: Path, *, site_directory: bool) -> tuple[str, dict[str, bytes]]:
    """生成真实输入目录；文件名覆盖 JS UTF-16 与 Python 码点排序相反的情况。"""
    source_commit = "a" * 40
    files = {
        "index.html": b"<!doctype html><script src=\"/assets/app.js\"></script>",
        "assets/app.js": b"console.log('candidate');",
        "assets/\ue000.js": b"BMP code point sorts first",
        "assets/\U00010000.js": b"supplementary code point sorts second",
    }
    files_root = root / "site" if site_directory else root
    (files_root / "assets").mkdir(parents=True)
    for name, raw in files.items():
        path = files_root.joinpath(*name.split("/"))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
    rows = [
        {"path": name, "size": len(raw), "sha256": "sha256:" + hashlib.sha256(raw).hexdigest()}
        for name, raw in sorted(files.items())
    ]
    body: dict[str, object] = {
        "schema_version": 1,
        "project": "business-workbench",
        "source_commit": source_commit,
        "source_dirty": False,
        "files": rows,
    }
    record = {
        **body,
        "artifact_digest": "sha256:" + hashlib.sha256(_canonical(body)).hexdigest(),
    }
    root.mkdir(parents=True, exist_ok=True)
    (root / "frontend-build-manifest.json").write_bytes(_canonical(record))
    return source_commit, files


def test_frontend_artifact_reads_vite_root_assets_and_ignores_its_verified_manifest(tmp_path: Path) -> None:
    """Vite 的根 assets 目录合法，根 manifest 单独验证后不混入浏览器文件闭包。"""
    source_commit, files = _write_artifact(tmp_path / "dist", site_directory=False)

    artifact = read_frontend_artifact(tmp_path / "dist", expected_source_commit=source_commit)

    assert dict(artifact.files) == files
    assert artifact.artifact_digest.startswith("sha256:")


def test_frontend_artifact_reads_published_site_subdirectory(tmp_path: Path) -> None:
    """安装布局将同一清单放在 artifact 根，浏览器文件位于唯一 site 子目录。"""
    root = tmp_path / "published"
    source_commit, files = _write_artifact(root, site_directory=True)

    artifact = read_frontend_artifact(root, expected_source_commit=source_commit, files_subdirectory="site")

    assert dict(artifact.files) == files


def test_frontend_artifact_rejects_unlisted_browser_file(tmp_path: Path) -> None:
    """候选目录存在清单以外的 HTML/asset 文件时，不能发布部分闭包。"""
    source_commit, _files = _write_artifact(tmp_path / "dist", site_directory=False)
    (tmp_path / "dist/assets/unlisted.js").write_bytes(b"not in the manifest")

    with pytest.raises(FrontendArtifactError, match="candidate_frontend_inventory_mismatch"):
        read_frontend_artifact(tmp_path / "dist", expected_source_commit=source_commit)


@pytest.mark.parametrize("location", ("root", "site", "assets"))
def test_frontend_artifact_rejects_reparse_directory_before_traversal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, location: str,
) -> None:
    """模拟 Windows 目录重解析属性，真实目录扫描不得进入该节点。"""
    root = tmp_path / "dist"
    source_commit, _files = _write_artifact(root, site_directory=location == "site")
    redirected = root if location == "root" else root / location
    original_lstat, original_iterdir = Path.lstat, Path.iterdir
    traversed: list[Path] = []

    def lstat(path: Path) -> os.stat_result:
        metadata = original_lstat(path)
        if path != redirected:
            return metadata
        # Linux 上仅模拟 Windows 的附加属性；目录与文件内容仍使用真实临时文件。
        attributes = {name: getattr(metadata, name) for name in dir(metadata) if name.startswith("st_")}
        attributes["st_file_attributes"] = stat.FILE_ATTRIBUTE_REPARSE_POINT
        return cast(os.stat_result, SimpleNamespace(**attributes))

    def iterdir(path: Path) -> Iterator[Path]:
        traversed.append(path)
        if path == redirected:
            raise AssertionError("不得扫描目录重解析目标")
        return original_iterdir(path)

    monkeypatch.setattr(Path, "lstat", lstat)
    monkeypatch.setattr(Path, "iterdir", iterdir)
    code = "candidate_frontend_member_invalid" if location == "assets" else "candidate_frontend_artifact_invalid"
    with pytest.raises(FrontendArtifactError, match=code):
        read_frontend_artifact(root, expected_source_commit=source_commit,
                               files_subdirectory="site" if location == "site" else None)
    assert redirected not in traversed
