"""测试仓库根定位与临时仓库文件物化入口。"""

from __future__ import annotations

from pathlib import Path

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]


def write_repository_file(root: Path, relative_path: str, content: str) -> Path:
    """在临时仓库写入 UTF-8 文件，并返回对应的仓库相对路径。

    参数:
        root（Path）表示 pytest 提供的隔离仓库根。
        relative_path（str）表示待物化文件的仓库相对路径。
        content（str）表示写入文件的完整 UTF-8 文本。

    返回:
        Path: 与 ``relative_path`` 等价且供断言使用的相对路径对象。
    """

    path = Path(relative_path)
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8", newline="")
    return path
