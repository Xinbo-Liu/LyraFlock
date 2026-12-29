"""从 Settings 语义元数据发现全部本地路径，在应用装配与实例管理入口按显式根冻结为绝对路径。

标有 ``local_path`` 的配置统一投影为绝对路径文本；字段声明应用目录边界时，绝对与相对输入统一执行
固定根或子树校验。原 Settings 仍可供非凭据完整配置诊断
使用；基础设施只接收冻结后的 Settings，避免不同生命周期阶段按各自 CWD 重复解释同一配置。
"""

from __future__ import annotations

import ntpath
import posixpath
from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath

from app.filesystem.local_paths import (
    resolve_application_local_path,
    resolve_application_subtree_path,
    validate_application_subtree_path,
)
from app.settings.config import Settings, config_application_path_boundary, runtime_config_local_paths
from host_filesystem.path_safety import normalize_absolute_path


def _runtime_path_identity(path: PurePath) -> tuple[str, str]:
    """按路径对象声明的宿主风格生成纯词法身份键。

    参数:
        path（PurePath）表示已经完成绝对化和应用边界校验的本地路径。

    返回:
        tuple[str, str]: 路径风格与该风格下规范化文本组成的词法身份。

    异常:
        TypeError: 调用方传入未知路径风格时抛出。

    Windows 路径使用 ``ntpath.normcase`` 兑现盘符与路径段大小写不敏感语义；POSIX 路径只消除点段，
    保留大小写差异。该身份键只用于比较已经冻结的本地路径，不访问文件系统或解析符号链接。
    """

    if isinstance(path, PureWindowsPath):
        return ("windows", ntpath.normcase(ntpath.normpath(str(path))))
    if isinstance(path, PurePosixPath):
        return ("posix", posixpath.normpath(str(path)))
    raise TypeError("运行路径身份只支持 POSIX 或 Windows 路径风格")


def freeze_runtime_local_paths[S: Settings](settings: S, *, application_root: Path) -> S:
    """把 Settings 中声明为路径的字段全部冻结为绝对路径文本。

    参数:
        settings（Settings）表示唯一配置入口完成结构和组合校验后的不可变设置。
        application_root（Path）表示启动器、实例管理入口或测试宿主显式提供的绝对应用工作根。

    返回:
        Settings: 与输入共享非路径值、且所有非空 ``PATH`` 字段均为绝对路径的新冻结设置；可选空凭证
        路径继续保持空字符串，表示未配置。

    异常:
        TypeError: ``settings`` 不是 Settings 快照时抛出。
        ValueError: 应用根非法、路径字段类型漂移、相对路径逃逸应用根，或受限字段越过登记子树时抛出。
            路径规范化后破坏 Settings 跨字段不变量时同样抛出。

    安全不变量:
        路径字段全集及可选应用目录边界由 Settings 元数据派生；任意 PATH 配置均自动进入本投影，不维护
        第二份字段名单。函数只执行词法解析，不访问文件系统或暴露绝对路径。
    """

    if not isinstance(settings, Settings):
        raise TypeError("本地路径冻结必须接收 Settings 快照")
    root = normalize_absolute_path(application_root, field_name="application_root")
    updates: dict[str, str] = {}
    frozen_paths: dict[str, Path] = {}
    for field_name in runtime_config_local_paths():
        if field_name not in type(settings).model_fields:
            continue
        raw_value = getattr(settings, field_name)
        if not isinstance(raw_value, str):
            raise ValueError(f"{field_name} 路径配置类型非法")
        if not raw_value:
            updates[field_name] = ""
            continue
        application_boundary = config_application_path_boundary(field_name)
        if application_boundary is None:
            frozen_path = resolve_application_local_path(
                raw_value,
                application_root=root,
                field_name=field_name,
            )
        else:
            frozen_path = resolve_application_subtree_path(
                raw_value,
                application_root=root,
                application_boundary=application_boundary,
                field_name=field_name,
            )
        frozen_paths[field_name] = frozen_path
        updates[field_name] = str(frozen_path)
    # Windows 下仅大小写不同的职责 Secret 路径仍指向同一词法文件；在保留操作员路径文本的同时，先按宿主
    # 路径风格兑现隔离不变量。POSIX 身份键保留大小写，不把平台外推为统一的小写规则。
    role_paths = [
        _runtime_path_identity(path)
        for field, path in frozen_paths.items()
        if field.endswith("_postgres_secret_file")
    ]
    if len(set(role_paths)) != len(role_paths):
        raise ValueError("各数据库角色必须分别绑定独立的 Secret 文件")

    frozen_values = settings.model_dump(mode="python")
    frozen_values.update(updates)
    return type(settings).model_validate(frozen_values)


def validate_runtime_application_path_boundaries(
    settings: Settings,
    *,
    application_root: PurePath,
) -> None:
    """验证全部声明固定根或应用子树的配置路径，不改写 Settings。

    参数:
        settings（Settings）表示唯一配置入口完成校验的运行设置。
        application_root（PurePath）表示当前宿主或容器路径风格下的绝对应用根。

    异常:
        TypeError: ``settings`` 不是 Settings 快照时抛出。
        ValueError: 边界字段类型非法，或候选路径不符合字段登记的固定根/应用子树时抛出。

    安全不变量:
        字段全集及目录模式均来自 Settings Schema 元数据。部署预检可用容器 POSIX 根复用该合同，
        无需复制字段名或目录字面值。
    """

    if not isinstance(settings, Settings):
        raise TypeError("应用路径边界校验必须接收 Settings 快照")
    for field_name in runtime_config_local_paths():
        application_boundary = config_application_path_boundary(field_name)
        if application_boundary is None:
            continue
        raw_value = getattr(settings, field_name)
        if not isinstance(raw_value, str) or not raw_value:
            raise ValueError(f"{field_name} 应用子树路径类型非法")
        validate_application_subtree_path(
            raw_value,
            application_root=application_root,
            application_boundary=application_boundary,
            field_name=field_name,
        )
