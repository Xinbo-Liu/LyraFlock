"""提供本地绝对路径规范化、目录边界与重定向组件检查。"""

from __future__ import annotations

import os
import stat
from os import stat_result
from pathlib import Path


def local_path_text(path: object, *, field_name: str) -> str:
    """返回原文本或 ``os.fspath`` 取得的文本路径。

    只接受字符串或返回字符串的 ``os.PathLike``，其余输入抛出 ``ValueError``。
    ``field_name`` 是错误中使用的非秘密配置字段名；路径原文不进入错误说明。
    """

    if isinstance(path, str):
        return path
    if not isinstance(path, os.PathLike):
        raise ValueError(f"{field_name} 必须是本地路径")
    try:
        raw_path = os.fspath(path)
    except TypeError as exc:
        raise ValueError(f"{field_name} 必须是本地路径") from exc
    if not isinstance(raw_path, str):
        raise ValueError(f"{field_name} 必须是文本本地路径")
    return raw_path


def normalize_absolute_path(path: str | Path, *, field_name: str) -> Path:
    """保留绝对路径锚点并消除 ``.``、``..`` 点段，不读取 CWD 或文件系统。

    不解析符号链接。字段名非法，或路径为空、含 NUL/CR/LF、不是绝对路径时抛出
    ``ValueError``；错误只使用固定非敏感的 ``field_name``，不回显路径。
    """

    if not field_name or field_name != field_name.strip() or any(character in field_name for character in "\r\n"):
        raise ValueError("本地路径字段名称非法")
    raw_path = local_path_text(path, field_name=field_name)
    if not raw_path or any(character in raw_path for character in "\x00\r\n"):
        raise ValueError(f"{field_name} 必须是非空本地路径")
    candidate = Path(raw_path)
    if not candidate.is_absolute():
        raise ValueError(f"{field_name} 必须是显式绝对路径")
    return Path(os.path.normpath(raw_path))


def secure_directory_inside_root(directory: Path, allowed_root: Path, *, error_message: str) -> Path:
    """逐级创建或复用目录，返回仍在 ``allowed_root`` 内的解析后绝对路径。

    根不能是卷根；目标须同时满足词法和解析后的根边界。越界、链接、重解析点及非目录
    以 ``ValueError(error_message)`` 拒绝；路径格式或解析失败沿用对应检查的错误。
    创建后复核元数据；返回值不持有目录句柄，后续操作的目录信任由调用方保持。
    """

    normalized_root = normalize_absolute_path(
        allowed_root,
        field_name="allowed_root",
    )
    if normalized_root == Path(normalized_root.anchor):
        raise ValueError(error_message)
    return _safe_directory_inside_root(
        directory,
        normalized_root,
        error_message,
    )


def has_redirect_path_component(path: Path) -> bool:
    """检查绝对路径的现有组件；链接、Windows 重解析点或元数据读取失败返回真。

    缺失尾部不构成重定向；相对路径等格式错误由绝对路径规范化器拒绝。
    """

    absolute_path = normalize_absolute_path(path, field_name="redirect_candidate_path")
    current = Path(absolute_path.anchor)
    for part in absolute_path.parts[1:]:
        current = current / part
        try:
            metadata = current.lstat()
        except FileNotFoundError:
            return False
        except OSError:
            return True
        if _is_redirect_metadata(metadata):
            return True
    return False


def _safe_directory_inside_root(directory: Path, root: Path, error_message: str) -> Path:
    """逐级创建并解析位于根目录内的目录。"""

    lexical_root = normalize_absolute_path(root, field_name="allowed_root")
    lexical_directory = normalize_absolute_path(directory, field_name="directory")
    try:
        lexical_directory.relative_to(lexical_root)
    except ValueError as exc:
        raise ValueError(error_message) from exc
    _ensure_directory_path_without_redirects(lexical_root, error_message)
    _ensure_directory_path_without_redirects(lexical_directory, error_message)
    resolved_root = lexical_root.resolve()
    resolved_directory = lexical_directory.resolve()
    try:
        resolved_directory.relative_to(resolved_root)
    except ValueError as exc:
        raise ValueError(error_message) from exc
    if not resolved_directory.is_dir():
        raise ValueError(error_message)
    return resolved_directory


def _ensure_directory_path_without_redirects(directory: Path, error_message: str) -> None:
    """逐级创建目录并拒绝已有链接组件。"""

    current = Path(directory.anchor)
    for part in directory.parts[1:]:
        current = current / part
        try:
            if is_redirect_path_component(current):
                raise ValueError(error_message)
            if current.exists():
                if not current.is_dir():
                    raise ValueError(error_message)
                continue
            try:
                current.mkdir()
            except FileExistsError:
                pass
            except OSError as exc:
                raise ValueError(error_message) from exc
            if is_redirect_path_component(current) or not current.is_dir():
                raise ValueError(error_message)
        except OSError as exc:
            raise ValueError(error_message) from exc


def is_redirect_path_component(path: Path) -> bool:
    """以 lstat 判断单个组件是否为链接或 Windows 重解析点；不存在时返回假。

    其余 ``OSError`` 交由调用边界处理，不把读取失败解释成安全组件。
    """

    try:
        metadata = path.lstat()
    except FileNotFoundError:
        return False
    return _is_redirect_metadata(metadata)


def _is_redirect_metadata(metadata: stat_result) -> bool:
    """解释本次不跟随链接取得的元数据，不缓存路径或检查结论。"""

    if stat.S_ISLNK(metadata.st_mode):
        return True
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    file_attributes = getattr(metadata, "st_file_attributes", 0)
    return bool(reparse_flag and file_attributes & reparse_flag)
