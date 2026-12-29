"""按显式应用根解析本地路径并拒绝相对越界和非法路径协议对象，全程不访问文件系统。

本模块不读取环境、当前工作目录或文件系统。调用方显式提供绝对 ``application_root``；相对配置
只能在该根内展开，任何通过 ``..`` 逃逸的路径均被拒绝。应用配置在装配时冻结为绝对路径，供基础设施直接使用。
"""

from __future__ import annotations

import ntpath
from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath

from agent_contracts.deployment.runtime_layout import (
    RuntimeApplicationPathBoundary,
    resolve_runtime_application_posix_path,
)
from host_filesystem.path_safety import local_path_text as _local_path_text
from host_filesystem.path_safety import normalize_absolute_path as _normalize_absolute_path


def resolve_application_local_path(
    path: str | Path,
    *,
    application_root: Path,
    field_name: str,
) -> Path:
    """把绝对路径或应用根内相对路径冻结为绝对词法路径。

    参数:
        path（str | Path）表示 Settings 或 ``_FILE`` 环境键提供的本地路径。
        application_root（Path）表示启动器显式冻结的绝对应用工作根。
        field_name（str）表示固定且非敏感的字段名称，仅用于脱敏错误定位。

    返回:
        Path: 绝对输入经词法规范化后的路径，或相对输入在 ``application_root`` 下展开后的绝对路径。

    异常:
        ValueError: 应用根不是绝对路径，输入为空/含控制字符，或相对路径通过点段逃逸应用根时抛出。

    安全不变量:
        显式绝对路径可用于根外受管挂载；只有相对路径必须归属于应用根，避免
        操作员无意用 ``../`` 把相对配置解释到另一目录。
    """

    root = _normalize_absolute_path(application_root, field_name="application_root")
    raw_path = _local_path_text(path, field_name=field_name)
    if not raw_path or any(character in raw_path for character in "\x00\r\n"):
        raise ValueError(f"{field_name} 必须是非空本地路径")
    candidate = Path(raw_path)
    if candidate.is_absolute():
        return _normalize_absolute_path(candidate, field_name=field_name)
    if candidate.anchor:
        raise ValueError(f"{field_name} 相对路径不得携带独立锚点")
    normalized = _normalize_absolute_path(root / candidate, field_name=field_name)
    try:
        normalized.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"{field_name} 相对路径不得逃逸 application_root") from exc
    return normalized


def resolve_application_subtree_path(
    path: str | Path,
    *,
    application_root: Path,
    application_boundary: RuntimeApplicationPathBoundary,
    field_name: str,
) -> Path:
    """把配置路径冻结到应用根内登记子树，绝对路径也不得越界。

    参数:
        path（str | Path）表示 Settings 提供的绝对或相对本地路径。
        application_root（Path）表示启动器显式冻结的绝对应用工作根。
        application_boundary（RuntimeApplicationPathBoundary）表示字段 Schema 登记的目录与子目录模式。
        field_name（str）表示固定且非敏感的配置字段名。

    返回:
        Path: 已冻结且词法上满足登记固定根或可配置子树模式的绝对路径。

    异常:
        ValueError: 子树非法，或候选路径无效、逃逸应用根或不属于登记子树时抛出。

    安全不变量:
        相对和绝对配置使用同一子树归属规则，避免绝对路径绕过启动期目录授权。
    """

    if not isinstance(application_boundary, RuntimeApplicationPathBoundary):
        raise ValueError("application_boundary 必须是登记应用路径边界")
    root = _normalize_absolute_path(application_root, field_name="application_root")
    candidate = resolve_application_local_path(
        path,
        application_root=root,
        field_name=field_name,
    )
    validate_application_subtree_path(
        candidate,
        application_root=root,
        application_boundary=application_boundary,
        field_name=field_name,
    )
    return candidate


def validate_application_subtree_path(
    path: str | PurePath,
    *,
    application_root: PurePath,
    application_boundary: RuntimeApplicationPathBoundary,
    field_name: str,
) -> None:
    """按调用方路径风格验证候选是否归属登记应用子树。

    参数:
        path（str | PurePath）表示绝对或相对候选路径。
        application_root（PurePath）表示当前宿主或容器路径风格下的绝对应用根。
        application_boundary（RuntimeApplicationPathBoundary）表示字段 Schema 登记的目录与子目录模式。
        field_name（str）表示固定且非敏感的配置字段名。

    异常:
        ValueError: 路径风格混用、应用根或子树非法，或候选规范化后越过登记边界时抛出。

    边界:
        本函数只做纯词法判断；正式应用使用宿主 ``Path``，部署预检使用容器
        ``PurePosixPath``，二者共享同一归属算法且均不访问文件系统。
    """

    if (
        not isinstance(application_root, PurePath)
        or not application_root.is_absolute()
        or not isinstance(application_boundary, RuntimeApplicationPathBoundary)
    ):
        raise ValueError("应用路径边界必须使用规范绝对根和相对子树")
    raw_path = _local_path_text(path, field_name=field_name)
    if isinstance(application_root, PurePosixPath):
        posix_candidate = resolve_runtime_application_posix_path(
            raw_path,
            application_root=application_root,
            boundary=application_boundary,
        )
        if posix_candidate is None:
            if application_boundary.allow_descendants:
                raise ValueError(f"{field_name} 必须位于登记应用子树内")
            raise ValueError(f"{field_name} 必须精确等于登记应用目录")
        return
    if isinstance(application_root, PureWindowsPath):
        path_type: type[PurePath] = PureWindowsPath
        normalize_text = ntpath.normpath
    else:
        raise ValueError("应用路径边界只支持 POSIX 或 Windows 路径风格")
    if not raw_path or any(character in raw_path for character in "\x00\r\n"):
        raise ValueError(f"{field_name} 必须是非空本地路径")
    root = path_type(normalize_text(str(application_root)))
    raw_candidate = path_type(raw_path)
    if raw_candidate.is_absolute():
        candidate = path_type(normalize_text(str(raw_candidate)))
    else:
        if raw_candidate.anchor:
            raise ValueError(f"{field_name} 相对路径不得携带独立锚点")
        candidate = path_type(normalize_text(str(root / raw_candidate)))
    boundary = path_type(
        normalize_text(
            str(root / path_type(*application_boundary.relative_path.parts))
        )
    )
    if not application_boundary.allow_descendants and candidate != boundary:
        raise ValueError(f"{field_name} 必须精确等于登记应用目录")
    if application_boundary.allow_descendants:
        try:
            candidate.relative_to(boundary)
        except ValueError as exc:
            raise ValueError(f"{field_name} 必须位于登记应用子树内") from exc
