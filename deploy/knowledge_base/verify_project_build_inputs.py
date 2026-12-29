"""核对项目服务与 Docling 镜像共用的项目 wheel，以及项目服务完整依赖清单。"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path, PurePosixPath
from typing import Final

_DEPENDENCY_ROOT: Final[Path] = Path("/build-input/project-dependency-wheelhouse")
_DEPENDENCY_INVENTORY: Final[Path] = Path("/build-input/project-dependency-wheel-inventory.json")
_DEPENDENCY_REQUIREMENTS: Final[Path] = Path("/build-input/project-locked-requirements.txt")
_PROJECT_ROOT: Final[Path] = Path("/build-input/project-runtime-wheel")
_PROJECT_INVENTORY: Final[Path] = Path("/build-input/project-runtime-wheel-inventory.json")
_DIGEST: Final[re.Pattern[str]] = re.compile(r"[0-9a-f]{64}")
_PROJECT_DISTRIBUTION_PREFIX: Final[str] = "lyraflock-"


class ProjectBuildInputError(RuntimeError):
    """离线 wheel 实体与唯一清单不一致。"""


def main() -> int:
    """分别核验并离线安装锁定依赖层或项目 wheel，二者不要求对方输入仍在镜像中。

    返回:
        int: 所选层安装成功时返回零；输入不一致或模式未登记时抛出失败。
    """

    if sys.argv == [sys.argv[0], "dependencies-only"]:
        _verify_inventory(
            _DEPENDENCY_ROOT,
            _DEPENDENCY_INVENTORY,
            project_expected=False,
        )
        _verify_requirements_file(_DEPENDENCY_REQUIREMENTS)
        subprocess.run(
            [
                sys.executable,
                "-B",
                "-m",
                "pip",
                "install",
                "--disable-pip-version-check",
                "--no-compile",
                "--no-index",
                "--require-hashes",
                "--only-binary=:all:",
                "--find-links",
                os.fspath(_DEPENDENCY_ROOT),
                "-r",
                os.fspath(_DEPENDENCY_REQUIREMENTS),
            ],
            check=True,
            stdin=subprocess.DEVNULL,
        )
        return 0
    if sys.argv != [sys.argv[0], "runtime-only"]:
        raise ProjectBuildInputError("project_build_mode_invalid")
    project = _verify_inventory(
        _PROJECT_ROOT,
        _PROJECT_INVENTORY,
        project_expected=True,
    )
    subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "pip",
            "install",
            "--disable-pip-version-check",
            "--no-compile",
            "--no-index",
            "--no-deps",
            *map(os.fspath, project),
        ],
        check=True,
        stdin=subprocess.DEVNULL,
    )
    return 0


def _verify_requirements_file(path: Path) -> None:
    value = path.stat(follow_symlinks=False)
    if not stat.S_ISREG(value.st_mode) or value.st_nlink != 1 or not 0 < value.st_size <= 4 * 1024 * 1024:
        raise ProjectBuildInputError("project_locked_requirements_invalid")
    raw = path.read_bytes()
    if len(raw) != value.st_size or not raw.endswith(b"\n") or b"\r" in raw or b"\0" in raw:
        raise ProjectBuildInputError("project_locked_requirements_invalid")


def _verify_inventory(
    root: Path,
    inventory: Path,
    *,
    project_expected: bool,
) -> tuple[Path, ...]:
    rows = _load_inventory(inventory)
    expected: dict[str, str] = {}
    for row in rows:
        filename = row.get("filename")
        digest = row.get("sha256")
        if (
            not isinstance(filename, str)
            or not _safe_filename(filename)
            or not isinstance(digest, str)
            or _DIGEST.fullmatch(digest) is None
            or filename in expected
        ):
            raise ProjectBuildInputError("project_wheel_inventory_invalid")
        expected[filename] = digest
    observed: dict[str, Path] = {}
    for path in root.iterdir():
        value = path.stat(follow_symlinks=False)
        if not stat.S_ISREG(value.st_mode) or value.st_nlink != 1:
            raise ProjectBuildInputError("project_wheel_identity_invalid")
        observed[path.name] = path
    project_names = {
        name for name in observed if name.startswith(_PROJECT_DISTRIBUTION_PREFIX)
    }
    if (
        set(observed) != set(expected)
        or (project_expected and (len(observed) != 1 or len(project_names) != 1))
        or (not project_expected and project_names)
    ):
        raise ProjectBuildInputError("project_wheel_tree_mismatch")
    for name, path in observed.items():
        if _sha256(path) != expected[name]:
            raise ProjectBuildInputError("project_wheel_digest_mismatch")
    return tuple(observed[name] for name in sorted(observed))


def _load_inventory(path: Path) -> tuple[Mapping[str, object], ...]:
    try:
        value = json.loads(path.read_bytes())
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise ProjectBuildInputError("project_wheel_inventory_invalid") from error
    if (
        not isinstance(value, dict)
        or set(value) != {"schema_version", "wheel_count", "wheels"}
        or value.get("schema_version") != 1
        or type(value.get("wheel_count")) is not int
        or not isinstance(value.get("wheels"), list)
        or value["wheel_count"] != len(value["wheels"])
        or not value["wheels"]
    ):
        raise ProjectBuildInputError("project_wheel_inventory_invalid")
    rows: list[Mapping[str, object]] = []
    for row in value["wheels"]:
        if not isinstance(row, dict) or set(row) != {"filename", "sha256"}:
            raise ProjectBuildInputError("project_wheel_inventory_invalid")
        rows.append({"filename": row["filename"], "sha256": row["sha256"]})
    return tuple(rows)


def _safe_filename(value: str) -> bool:
    parts = PurePosixPath(value).parts
    return len(parts) == 1 and value.endswith(".whl") and parts[0] not in {"", ".", ".."}


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1_048_576):
            digest.update(chunk)
    return digest.hexdigest()


if __name__ == "__main__":
    raise SystemExit(main())
