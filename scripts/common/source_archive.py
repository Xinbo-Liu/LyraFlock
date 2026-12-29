"""离线源码包身份。包外的发行摘要是信任起点，包内清单用于发现解压后的增删和漂移。"""

from __future__ import annotations

import json
import os
import re
import stat
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from pathlib import Path

from scripts.common.file_identity import is_filesystem_link_or_reparse_point
from scripts.common.stable_file_input import StableFileReader, consume_stable_regular_file

ARCHIVE_MANIFEST = "release/source-manifest.json"
_OUTPUTS = frozenset({
    ".venv", ".uv-cache", "frontend/node_modules", "frontend/dist", "frontend/coverage",
    ".pytest_cache", ".ruff_cache", ".mypy_cache", ".import_linter_cache", "build", "dist", ".tool_artifacts",
})


@dataclass(frozen=True, slots=True)
class SourceArchive:
    """单次校验后的提交、提交时间和逐文件身份。"""

    commit: str
    commit_time: str
    files: tuple[tuple[str, str], ...]
    manifest_digest: str

    def names(self) -> str:
        """以无歧义的零字节分隔文件名，供部署与发行工具共享。"""
        return "".join(name + "\0" for name, _ in self.files)


def is_source_archive(root: Path) -> bool:
    """只在无 Git 元数据而且有发行清单时走离线校验，禁止脏检出降级。"""
    return os.path.lexists(root / ARCHIVE_MANIFEST) and not os.path.lexists(root / ".git")


def _unique(items: list[tuple[str, object]]) -> dict[str, object]:
    """拒绝同名字段覆盖。"""
    value = dict(items)
    if len(items) != len(value):
        raise ValueError("archive_duplicate_field")
    return value


def _inventory(root: Path, require: Callable[[Path], None] | None) -> list[str]:
    """仅排除运行和构建输出，源码树内拒绝链接、设备和额外文件。"""
    found = []
    pending = [root]
    seen: set[str] = set()
    while pending:
        current = pending.pop()
        for entry in current.iterdir():
            name = entry.relative_to(root).as_posix()
            info = entry.lstat()
            if (is_filesystem_link_or_reparse_point(entry, metadata=info)
                    or name.casefold() in seen or "\\" in name or ":" in name
                    or any(ord(c) < 32 for c in name)):
                raise ValueError("archive_entry_invalid")
            seen.add(name.casefold())
            if stat.S_ISDIR(info.st_mode):
                if name in _OUTPUTS or entry.name == "__pycache__":
                    continue
                pending.append(entry)
            elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                if name != ARCHIVE_MANIFEST:
                    found.append(name)
            else:
                raise ValueError("archive_file_invalid")
            if require is not None:
                require(entry)
    return sorted(found)


def _read(path: Path) -> bytes:
    """仅从有界、稳定的普通文件读取。"""
    return consume_stable_regular_file(path, max_bytes=16 * 1024 * 1024, allow_empty=True,
                                       consumer=StableFileReader.read_all)


def verify_source_archive(root: Path, *, require: Callable[[Path], None] | None = None) -> SourceArchive:
    """校验外部摘要已确认的源码包，拒绝缺件、多件、改写或校验过程中发生的切换。"""
    if not root.is_absolute() or root.resolve(strict=True) != root or not is_source_archive(root):
        raise ValueError("archive_root_invalid")
    marker = root / ARCHIVE_MANIFEST
    raw = _read(marker)
    document = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
    if (not isinstance(document, dict) or set(document) != {"schema", "commit", "commit_time", "files"}
            or document["schema"] != "LyraFlockSource/1" or not isinstance(document["commit"], str)
            or not re.fullmatch("[a-f0-9]{40}", document["commit"])
            or not isinstance(document["commit_time"], str) or not isinstance(document["files"], dict)):
        raise ValueError("archive_manifest_invalid")
    stamp = datetime.fromisoformat(document["commit_time"])
    if stamp.tzinfo is None or stamp.isoformat(timespec="seconds") != document["commit_time"]:
        raise ValueError("archive_commit_time_invalid")
    names = _inventory(root, require)
    if sorted(document["files"]) != names or not {"pyproject.toml", "uv.lock", "release/current.json"} <= set(names):
        raise ValueError("archive_inventory_mismatch")
    for name in names:
        if sha256(_read(root / name)).hexdigest() != document["files"][name]:
            raise ValueError("archive_digest_mismatch: " + name)
    if _read(marker) != raw or _inventory(root, None) != names or not is_source_archive(root):
        raise ValueError("archive_changed")
    return SourceArchive(document["commit"], document["commit_time"],
                         tuple((name, document["files"][name]) for name in names), sha256(raw).hexdigest())


def main() -> None:
    """让前端构建前后使用同一离线校验入口。"""
    from scripts.common.repository_layout import REPOSITORY_ROOT

    verified = verify_source_archive(REPOSITORY_ROOT)
    print(json.dumps({"sourceCommit": verified.commit, "sourceStatus": verified.manifest_digest, "sourceDirty": False}))


if __name__ == "__main__":
    main()
