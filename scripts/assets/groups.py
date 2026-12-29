"""离线资产的文件、锁引用、资产组和发布清单，以及不可变输入身份的计算。"""

from __future__ import annotations

import ntpath
import re
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import PureWindowsPath
from typing import Literal, Self

from scripts.assets.locked_inputs import AssetPreparationError, canonical_digest, safe_relative_path

MAX_ASSET_FILE_BYTES = 8 * 1024**3
_WINDOWS_INVALID_CHARACTERS = frozenset('<>"|?*')


@dataclass(frozen=True, slots=True)
class AssetFile:
    """既有锁选定的文件路径、内容摘要、大小上限与执行位。"""

    relative_path: str
    digest: str
    url: str | None = None
    maximum_bytes: int = MAX_ASSET_FILE_BYTES
    hash_algorithm: Literal["sha256", "sha512"] = "sha256"
    executable: bool = False

    def __post_init__(self) -> None:
        """拒绝逃逸路径、非法摘要和无法有界读取的输入。"""
        if (
            not safe_relative_path(self.relative_path)
            or self.hash_algorithm not in {"sha256", "sha512"}
            or not isinstance(self.digest, str)
            or re.fullmatch(rf"[0-9a-f]{{{64 if self.hash_algorithm == 'sha256' else 128}}}", self.digest) is None
            or type(self.maximum_bytes) is not int
            or not 0 < self.maximum_bytes <= MAX_ASSET_FILE_BYTES
            or type(self.executable) is not bool
        ):
            raise AssetPreparationError("asset_lock_invalid")


def validate_file_paths(files: Sequence[AssetFile], *, windows: bool) -> None:
    """各成员须能以原名落盘，文件之间不能重名或占用彼此的目录。"""
    if windows:
        parts = {part for item in files for part in item.relative_path.split("/")}
        if any(
            part.endswith((" ", "."))
            or not _WINDOWS_INVALID_CHARACTERS.isdisjoint(part)
            or PureWindowsPath(part).is_reserved()
            for part in parts
        ):
            raise AssetPreparationError("asset_path_invalid")
    if len(files) < 2:
        return
    names = {ntpath.normcase(item.relative_path) if windows else item.relative_path for item in files}
    if len(names) != len(files):
        raise AssetPreparationError("asset_path_duplicate")
    separator = "\\" if windows else "/"
    for name in names:
        while separator in name:
            name = name.rpartition(separator)[0]
            if name in names:
                raise AssetPreparationError("asset_path_duplicate")


@dataclass(frozen=True, slots=True)
class AssetReference:
    """记录实际选中的原锁片段，不把整锁变化当成所有模块输入变化。"""

    source_lock: str
    selector: str
    digest: str

    @classmethod
    def from_value(cls, path: str, selector: str, value: object) -> Self:
        """记录选中锁片段的来源、选择条件与规范内容摘要。"""
        return cls(path, selector, canonical_digest(value))


@dataclass(frozen=True, slots=True)
class AssetGroup:
    """一个用途明确且内容不可变的资产组；文件路径仅相对该组。"""

    platform: str
    module: str
    input_id: str
    files: tuple[AssetFile, ...]
    references: tuple[AssetReference, ...]

    def __post_init__(self) -> None:
        """组内的每个文件在所支持的平台上都须占有独立路径。"""
        validate_file_paths(
            self.files, windows=self.platform.startswith("windows/") or self.platform == "shared/noarch",
        )

    @property
    def relative_root(self) -> str:
        """返回平台、模块和输入摘要唯一决定的消费目录。

        返回:
            str: 相对于资产根的规范组目录，包含完整输入摘要。
        """
        return f"{self.platform}/{self.module}/{self.input_id}"

    @classmethod
    def from_inputs(
        cls, platform: str, module: str, files: Sequence[AssetFile], refs: Sequence[AssetReference],
    ) -> Self:
        """按路径和锁来源整理成员，为同一组内容计算稳定的输入身份。"""
        ordered = tuple(sorted(files, key=lambda item: item.relative_path))
        references = tuple(sorted(refs, key=lambda item: (item.source_lock, item.selector)))
        # URL 标识下载位置，同一原件切换镜像时保留内容身份。
        identity = {
            "platform": platform,
            "module": module,
            "files": [
                {key: value for key, value in asdict(item).items() if key != "url" and (key != "executable" or value)}
                for item in ordered
            ],
            "references": [asdict(item) for item in references],
        }
        return cls(platform, module, canonical_digest(identity), ordered, references)


@dataclass(frozen=True, slots=True)
class AssetManifest:
    """已核验的本地资产组、清单原文及其摘要，供发布方固定所用输入。"""

    group: AssetGroup
    manifest_digest: str
    manifest: bytes
