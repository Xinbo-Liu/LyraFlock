"""从干净提交制作带离线文件清单的本地 ZIP，输出包的独立摘要。"""

import argparse
import hashlib
import json
import os
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from scripts.common.install_source_identity import git_source_environment, tracked_git_source_identity
from scripts.common.repository_layout import REPOSITORY_ROOT
from scripts.common.source_archive import ARCHIVE_MANIFEST, verify_source_archive


def _clean_checkout(root: Path) -> bool:
    """核对暂存区、已跟踪文件和未忽略的新文件。"""
    return not subprocess.run(
        ("git", "-C", str(root), "status", "--porcelain=v1", "--untracked-files=all"),
        env=git_source_environment(root, os.environ), stdin=subprocess.DEVNULL, capture_output=True, check=True,
    ).stdout


def _add(archive: ZipFile, path: str, content: bytes, executable: bool, stamp: datetime) -> None:
    """采用固定时间与 Unix 权限，保证相同输入的归档可重现。"""
    item = ZipInfo(path, stamp.timetuple()[:6])
    item.create_system = 3
    item.external_attr = (0o100755 if executable else 0o100644) << 16
    archive.writestr(item, content, compress_type=ZIP_DEFLATED, compresslevel=9)


def build_archive(root: Path, output: Path) -> str:
    """只打包提交中的普通文件，逐个读取 Git 二进制对象，最后在独立空目录复核。"""
    if output.resolve().is_relative_to(root.resolve()) or output.exists() or output.is_symlink():
        raise ValueError("archive_output_requires_new_external_path")
    identity = tracked_git_source_identity(root)
    if not identity["tracked_worktree_clean"] or not _clean_checkout(root):
        raise ValueError("archive_source_dirty")
    commit = str(identity["commit"])
    environment = git_source_environment(root, os.environ)
    timestamp = subprocess.run(
        ("git", "-C", str(root), "rev-list", "--no-walk", "--no-commit-header", "--format=%cI", commit, "--"),
        env=environment, stdin=subprocess.DEVNULL, capture_output=True, check=True,
    ).stdout.decode("ascii").strip()
    instant = datetime.fromisoformat(timestamp).astimezone(UTC)
    tree = subprocess.run(
        ("git", "-C", str(root), "ls-tree", "-rz", "--full-tree", commit),
        env=environment, stdin=subprocess.DEVNULL, capture_output=True, check=True,
    ).stdout
    entries = []
    for item in tree.rstrip(b"\0").split(b"\0"):
        header, raw = item.split(b"\t", 1)
        mode, kind, ref = header.split()
        name = raw.decode("utf-8")
        if (kind != b"blob" or mode not in (b"100644", b"100755")
                or name == ARCHIVE_MANIFEST or name.startswith("/") or "\\" in name or ":" in name
                or any(part in ("", ".", "..", ".git") for part in name.split("/"))):
            raise ValueError("archive_unsupported_tree")
        entries.append((name, mode == b"100755", ref))
    objects = subprocess.run(
        ("git", "-C", str(root), "cat-file", "--batch"),
        env=environment, input=b"".join(ref + b"\n" for _, _, ref in entries), capture_output=True, check=True,
    ).stdout
    digests: dict[str, str] = {}
    with TemporaryDirectory(prefix="lyraflock-export-", dir=output.parent) as temporary:
        stage = Path(temporary)
        candidate = stage / "package.zip"
        with ZipFile(candidate, "x") as archive:
            cursor = 0
            for name, executable, ref in entries:
                end = objects.index(b"\n", cursor)
                oid, kind, length = objects[cursor:end].split()
                cursor = end + 1
                content = objects[cursor:cursor + int(length)]
                cursor += int(length) + 1
                if oid != ref or kind != b"blob" or len(content) != int(length) or objects[cursor - 1:cursor] != b"\n":
                    raise ValueError("archive_object_invalid")
                digests[name] = hashlib.sha256(content).hexdigest()
                _add(archive, name, content, executable, instant)
            if cursor != len(objects):
                raise ValueError("archive_unexpected_content")
            record = {"schema": "LyraFlockSource/1", "commit": commit, "commit_time": timestamp, "files": digests}
            payload = json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
            _add(archive, ARCHIVE_MANIFEST, payload.encode("utf-8"), False, instant)
        with ZipFile(candidate) as package:
            package.extractall(stage / "source")
        if (verify_source_archive((stage / "source").resolve()).commit != commit
                or tracked_git_source_identity(root) != identity or not _clean_checkout(root)):
            raise ValueError("archive_source_changed")
        with candidate.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        os.link(candidate, output)
    return digest


def main() -> None:
    """仅创建本地文件，输出可单独保存的摘要。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    options = parser.parse_args()
    print(build_archive(REPOSITORY_ROOT, options.output), options.output.name)


if __name__ == "__main__":
    main()
