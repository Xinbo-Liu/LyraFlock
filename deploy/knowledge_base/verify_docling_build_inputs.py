"""构建期离线核对候选锁登记的 Docling wheel 与模型文件清单。"""

from __future__ import annotations

import hashlib
import json
import os
import py_compile
import re
import stat
import subprocess
import sys
import sysconfig
from collections.abc import Mapping
from pathlib import Path, PurePosixPath
from typing import Final

_WHEEL_ROOT: Final[Path] = Path("/build-input/wheelhouse")
_WHEEL_INVENTORY: Final[Path] = Path("/build-input/wheel-inventory.json")
_MODEL_ROOT: Final[Path] = Path("/opt/lyraflock-kb/models/docling")
_MODEL_INVENTORY: Final[Path] = Path("/build-input/model-inventory.json")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_WHEEL_FIELDS: Final[frozenset[str]] = frozenset({"filename", "sha256"})
_MODEL_FIELDS: Final[frozenset[str]] = frozenset({"relative_path", "sha256"})


class BuildInputError(RuntimeError):
    """离线制品清单或实际文件不能证明与候选锁登记一致。"""


def main() -> int:
    """核对离线 wheel/模型清单并安装锁定的 Docling 运行依赖。

    返回:
        int: 全部制品身份核对并安装成功时返回零；失败直接抛出并阻止镜像构建。
    """

    wheel_rows = _load_inventory(
        _WHEEL_INVENTORY,
        collection_field="wheels",
        count_field="wheel_count",
        row_fields=_WHEEL_FIELDS,
    )
    model_rows = _load_inventory(
        _MODEL_INVENTORY,
        collection_field="files",
        count_field="file_count",
        row_fields=_MODEL_FIELDS,
    )
    wheels = _verify_tree(_WHEEL_ROOT, wheel_rows, path_field="filename", require_wheel=True)
    _verify_tree(_MODEL_ROOT, model_rows, path_field="relative_path", require_wheel=False)
    # 精确版本与摘要由候选锁投影的清单拥有；此处只核验解析器职责和 CPU 运行变体。
    for package in ("docling_slim", "torch", "torchvision"):
        selected = [path.name for path in wheels if path.name.startswith(package + "-")]
        if len(selected) != 1 or package != "docling_slim" and not selected[0].split("-")[1].endswith("+cpu"):
            raise BuildInputError("docling_required_wheel_missing")
    subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "pip",
            "install",
            "--no-compile",
            "--no-index",
            "--no-deps",
            *map(os.fspath, wheels),
        ],
        check=True,
        stdin=subprocess.DEVNULL,
    )
    _precompile_converter_dependencies()
    return 0


def _precompile_converter_dependencies() -> None:
    """离线安装后预编译转换器实际加载的第三方源码，每份原件仍在独立进程中解析。"""
    import docling.document_converter  # noqa: F401  安装锁定 wheel 后才加载转换器及其依赖。
    packages = Path(sysconfig.get_path("purelib")).resolve()
    sources: set[Path] = set()
    for module in tuple(sys.modules.values()):
        filename = getattr(module, "__file__", None)
        if isinstance(filename, str) and filename.endswith(".py"):
            source = Path(filename).resolve()
            if source.is_relative_to(packages):
                sources.add(source)
    for source in sorted(sources):
        py_compile.compile(str(source), doraise=True, invalidation_mode=py_compile.PycInvalidationMode.CHECKED_HASH)


def _load_inventory(
    path: Path,
    *,
    collection_field: str,
    count_field: str,
    row_fields: frozenset[str],
) -> tuple[Mapping[str, object], ...]:
    try:
        raw = path.read_bytes()
        decoded = json.loads(raw)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise BuildInputError("docling_inventory_invalid") from error
    if not isinstance(decoded, dict) or set(decoded) != {"schema_version", count_field, collection_field}:
        raise BuildInputError("docling_inventory_fields_invalid")
    if decoded["schema_version"] != 1 or type(decoded[count_field]) is not int:
        raise BuildInputError("docling_inventory_header_invalid")
    rows = decoded[collection_field]
    if not isinstance(rows, list) or decoded[count_field] != len(rows) or not rows:
        raise BuildInputError("docling_inventory_count_invalid")
    result: list[Mapping[str, object]] = []
    for row in rows:
        if not isinstance(row, dict) or set(row) != row_fields:
            raise BuildInputError("docling_inventory_row_invalid")
        result.append({field: row[field] for field in row_fields})
    return tuple(result)


def _verify_tree(
    root: Path,
    rows: tuple[Mapping[str, object], ...],
    *,
    path_field: str,
    require_wheel: bool,
) -> tuple[Path, ...]:
    expected: dict[str, Mapping[str, object]] = {}
    for row in rows:
        relative = row[path_field]
        digest = row["sha256"]
        if not isinstance(relative, str) or not _safe_relative_path(relative):
            raise BuildInputError("docling_inventory_path_invalid")
        if require_wheel and ("/" in relative or not relative.endswith(".whl")):
            raise BuildInputError("docling_wheel_filename_invalid")
        if not isinstance(digest, str) or _DIGEST.fullmatch(digest) is None:
            raise BuildInputError("docling_inventory_digest_invalid")
        if relative in expected:
            raise BuildInputError("docling_inventory_path_duplicate")
        expected[relative] = row
    observed: dict[str, Path] = {}
    for path in root.rglob("*"):
        identity = path.stat(follow_symlinks=False)
        if stat.S_ISDIR(identity.st_mode):
            continue
        if not stat.S_ISREG(identity.st_mode) or identity.st_nlink != 1:
            raise BuildInputError("docling_build_input_identity_invalid")
        relative = path.relative_to(root).as_posix()
        observed[relative] = path
    if set(observed) != set(expected):
        raise BuildInputError("docling_build_input_tree_mismatch")
    for relative, path in observed.items():
        row = expected[relative]
        if _sha256(path) != row["sha256"]:
            raise BuildInputError("docling_build_input_digest_mismatch")
    return tuple(observed[name] for name in sorted(observed))


def _safe_relative_path(value: str) -> bool:
    parts = PurePosixPath(value).parts
    return bool(parts) and not value.startswith("/") and all(part not in {"", ".", ".."} for part in parts)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1_048_576):
            digest.update(chunk)
    return digest.hexdigest()


if __name__ == "__main__":
    raise SystemExit(main())
