"""从稳定普通文件描述符有界读取 UTF-8 JSON；语法与数值规则由中立严格解析器拥有。

本模块负责文件身份、链接、大小及跨平台读取边界，不承担业务 Schema 校验。
"""

from __future__ import annotations

import os
import stat
from pathlib import Path

from agent_contracts.foundation import strict_json
from host_filesystem.file_identity import same_single_link_regular_file_v1


def load_strict_json_file(path: object, *, max_bytes: object) -> object:
    """从稳定文件描述符有界读取一个无符号链接的 UTF-8 JSON 普通文件并严格解析。

    参数:
        path（object）表示调用方提供的未信任路径值；只接受经过显式类型确认的 ``Path``。
        max_bytes（object）表示未信任读取上限；只接受非布尔正 ``int``，单位为字节。

    返回:
        object: 通过 UTF-8、大小、唯一 key 和标准 JSON 校验的值。

    异常:
        strict_json.StrictJsonError: 路径不是单链接普通文件、打开或读取期间身份变化、文件不可读、超过上限、不是
            严格 UTF-8 或 JSON 非法时抛出；异常不回显路径或文件内容。

    副作用:
        只读取文件，不创建目录、不修改权限或时间戳、不访问网络。
    """

    if not isinstance(path, Path):
        raise strict_json.StrictJsonError("严格 JSON 文件路径类型非法")
    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes <= 0:
        raise strict_json.StrictJsonError("严格 JSON 文件大小上限非法")
    raw = _read_stable_regular_bytes(path, max_bytes=max_bytes)
    try:
        text = raw.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise strict_json.StrictJsonError("严格 JSON 文件必须使用 UTF-8") from exc
    return strict_json.loads_strict_json(text)


def _read_stable_regular_bytes(path: Path, *, max_bytes: int) -> bytes:
    """通过同一文件描述符读取并复核单链接普通文件身份。

    参数:
        path（Path）表示已经完成类型确认的文件路径。
        max_bytes（int）表示已经完成正整数确认的读取上限。

    返回:
        bytes: 从通过打开前、打开后和读取后身份复核的同一文件描述符取得的完整有界字节。

    异常:
        strict_json.StrictJsonError: 路径不是单链接普通文件、文件不可读、超限或未读完，或文件/路径身份变化时抛出。

    平台边界:
        POSIX 使用 ``O_NOFOLLOW`` 阻断最终路径换链，使用 ``O_NONBLOCK`` 避免替换后的 FIFO
        在类型核验前阻塞。Windows 以打开前路径、打开后描述符和读取后路径的设备号/文件索引比较
        为权威，不比较精度不稳定的 ``st_ctime_ns``。
    """

    # 第一阶段只冻结 pathname 当前指向的单链接普通文件快照；后续读取不再信任 pathname 本身。
    before = _initial_regular_file_stat(path)
    flags = (
        os.O_RDONLY
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    try:
        descriptor = os.open(path, flags)
    except OSError as exc:
        raise strict_json.StrictJsonError("严格 JSON 文件不存在或不可读") from exc
    try:
        # 第二阶段以已打开 fd 为真源，先拒绝 lstat 与 open 之间发生的替换，再执行有界读取。
        opened = os.fstat(descriptor)
        path_opened = _path_stat_during_read(path)
        if (
            not same_single_link_regular_file_v1(before, opened)
            or not same_single_link_regular_file_v1(opened, path_opened)
        ):
            raise strict_json.StrictJsonError("严格 JSON 文件在读取期间发生变化")
        with os.fdopen(descriptor, "rb", closefd=True) as stream:
            descriptor = -1
            raw = stream.read(max_bytes + 1)
            opened_after = os.fstat(stream.fileno())
    except strict_json.StrictJsonError:
        raise
    except OSError as exc:
        raise strict_json.StrictJsonError("严格 JSON 文件读取失败") from exc
    finally:
        if descriptor >= 0:
            os.close(descriptor)

    if len(raw) > max_bytes:
        raise strict_json.StrictJsonError("严格 JSON 文件超过大小上限")
    # 第三阶段同时复核 fd 内容快照与 pathname 身份，避免读取期修改或读取后路径换档被静默接受。
    path_after = _path_stat_during_read(path)
    if (
        len(raw) != opened.st_size
        or not same_single_link_regular_file_v1(opened, opened_after)
        or not same_single_link_regular_file_v1(opened_after, path_after)
    ):
        raise strict_json.StrictJsonError("严格 JSON 文件在读取期间发生变化")
    return raw


def _initial_regular_file_stat(path: Path) -> os.stat_result:
    """读取打开前的单链接普通文件元数据快照。

    参数:
        path（Path）表示待检查的严格 JSON 文件路径。

    返回:
        os.stat_result: 不跟随最终符号链接取得的单链接普通文件快照。

    异常:
        strict_json.StrictJsonError: 路径不存在、不可检查、不是普通文件或存在多个硬链接时抛出。
    """

    try:
        metadata = path.stat(follow_symlinks=False)
    except OSError as exc:
        raise strict_json.StrictJsonError("严格 JSON 文件不存在或不可读") from exc
    if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
        raise strict_json.StrictJsonError("严格 JSON 来源必须是单链接普通文件")
    return metadata


def _path_stat_during_read(path: Path) -> os.stat_result:
    """在描述符存活阶段取得不跟随链接的 pathname 身份快照。

    参数:
        path（Path）表示打开前已经确认过的严格 JSON 路径。

    返回:
        os.stat_result: 当前 pathname 的不跟随链接元数据，交由描述符身份比较决定是否仍可信。

    异常:
        strict_json.StrictJsonError: pathname 在打开或读取后消失、不可检查时抛出。
    """

    try:
        return path.stat(follow_symlinks=False)
    except OSError as exc:
        raise strict_json.StrictJsonError("严格 JSON 文件在读取期间发生变化") from exc
