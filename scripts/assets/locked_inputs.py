"""解释现有发布锁的选中输入；标准库导入不要求项目环境或第三方解析器。"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tomllib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Final, Self, TypeGuard

from scripts.common.stable_file_input import StableFileInputError, StableFileReader, consume_stable_regular_file

CANDIDATE_LOCK_PATH: Final = "docs/knowledge_base/contract/candidate-lock.json"


class AssetPreparationError(RuntimeError):
    """输入身份、资产形态或当前模块的平台能力不允许继续准备。"""


@dataclass(frozen=True, slots=True)
class KnowledgeCandidate:
    """同次读取并核对发行版本的知识库候选、候选原字节与摘要清单原字节。"""

    document: dict[str, Any]
    raw: bytes
    manifest: bytes

    @classmethod
    def read(
        cls, source_root: Path, candidate_lock: Path | None, version_manifest: Path | None,
        *, reader: Callable[[Path], bytes] | None = None,
    ) -> Self:
        """未单独指定摘要清单时，读取所选候选同目录的 SHA256SUMS.txt。"""
        path = candidate_lock or source_root / CANDIDATE_LOCK_PATH
        manifest = read_bytes(version_manifest or path.with_name("SHA256SUMS.txt"), reader=reader)
        entries = (line.split() for line in manifest.decode("utf-8").splitlines())
        matches = [entry[0] for entry in entries if len(entry) == 2 and entry[1] == path.name]
        raw = read_bytes(path, reader=reader)
        if matches != [hashlib.sha256(raw).hexdigest()]:
            raise AssetPreparationError("candidate_lock_digest_mismatch")
        document = json.loads(raw)
        if not isinstance(document, dict):
            raise AssetPreparationError("candidate_lock_invalid")
        release = read_json(source_root / "release/current.json", reader=reader)
        if document["document_version"] != release["module_versions"]["knowledge_base_contract"]:
            raise AssetPreparationError("candidate_version_mismatch")
        return cls(document, raw, manifest)


def default_asset_root() -> Path:
    """只计算统一平台持久根；不创建目录或检查任何构建资产。

    返回:
        Path: Windows 实际 LOCALAPPDATA 下的资产目录或 Linux 固定持久根。
    """
    if os.name == "nt":
        root = os.environ.get("LOCALAPPDATA")
        if not root:
            raise AssetPreparationError("local_app_data_unavailable")
        return (Path(root) / "lyraflock/offline-assets").resolve()
    return Path("/var/lib/lyraflock-offline-assets")


def safe_relative_path(value: object) -> TypeGuard[str]:
    """判断锁内路径是否为无控制字符、点段和反斜杠的规范相对路径。

    参数:
        value 表示原锁或模块声明提供的相对路径。
    返回:
        TypeGuard[str]: 有实际名称的规范 POSIX 相对路径为真。
    """
    if not isinstance(value, str):
        return False
    path = PurePosixPath(value)
    return (
        bool(path.parts)
        and not path.is_absolute()
        and path.as_posix() == value
        and all(part not in {"", ".", ".."} for part in path.parts)
        and not any(ord(char) < 32 or char in "\\:" or ord(char) == 127 for char in value)
    )


def canonical_digest(value: object) -> str:
    """对选中锁片段形成稳定 JSON 摘要，不纳入未选中的锁内容。

    参数:
        value（object）表示可由 JSON 编码的原锁片段。
    返回:
        str: 排序紧凑 UTF-8 JSON 字节的 SHA-256 十六进制摘要。
    """
    raw = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
    return hashlib.sha256(raw).hexdigest()


def _consume_asset_file[ResultT](
    path: Path, maximum_bytes: int, consumer: Callable[[StableFileReader], ResultT],
) -> ResultT:
    """保留缺件错误，按稳定普通文件的同一身份和字节上限完成消费。"""
    path.lstat()
    try:
        return consume_stable_regular_file(path, max_bytes=maximum_bytes, allow_empty=True, consumer=consumer)
    except StableFileInputError as error:
        raise AssetPreparationError("asset_file_invalid") from error


def regular_digest(
    path: Path,
    *,
    maximum_bytes: int,
    captured: list[bytes] | None = None,
    hash_algorithm: str = "sha256",
    expected_bytes: int | None = None,
) -> str:
    """复用统一稳定文件消费者计算摘要，并可保留同次有界读取的原字节。

    参数:
        path（Path）表示待核验的普通文件。
        maximum_bytes（int）表示本次完整消费的字节上限。
        captured（list[bytes] | None）表示可选的原字节接收容器；为空时只保留摘要。
        hash_algorithm（str）表示原锁要求的摘要算法。
        expected_bytes（int | None）表示需要在同次读取中核对的原声明精确大小。
    返回:
        str: 稳定消费至 EOF 后形成的十六进制摘要。
    """

    def consume(reader: StableFileReader) -> str:
        digest = hashlib.new(hash_algorithm)
        total = 0
        while block := reader.read(1024 * 1024):
            total += len(block)
            digest.update(block)
            if captured is not None:
                captured.append(block)
        if expected_bytes is not None and total != expected_bytes:
            raise AssetPreparationError("size_mismatch")
        return digest.hexdigest()

    return _consume_asset_file(path, maximum_bytes, consume)


def read_bytes(
    path: Path, *, max_bytes: int = 16 * 1024**2, reader: Callable[[Path], bytes] | None = None,
) -> bytes:
    """读取稳定有界原件，拒绝校验后重新打开路径。

    参数:
        path（Path）表示待读取的普通文件。
        max_bytes（int）表示允许保留到内存的最大原件字节数。
        reader 表示调用方提供的固定字节读取器；为空时稳定读取文件，两条路径均受 max_bytes 约束。
    返回:
        bytes: 同一次稳定完整消费取得的原始字节。
    """
    if reader is not None:
        payload = reader(path)
        if not isinstance(payload, bytes) or len(payload) > max_bytes:
            raise AssetPreparationError("asset_input_size_invalid")
        return payload
    return _consume_asset_file(path, max_bytes, StableFileReader.read_all)


def read_json(path: Path, *, reader: Callable[[Path], bytes] | None = None) -> dict[str, Any]:
    """读取 JSON 对象并拒绝重复字段，不容许后值覆盖前值。

    参数:
        path（Path）表示 JSON 原件的实际位置。
    返回:
        dict[str, Any]: 稳定读取后解码且无重复字段的 JSON 根对象。
    """

    return decode_json(read_bytes(path, reader=reader))


def decode_json(payload: bytes) -> dict[str, Any]:
    """解释已经稳定取得的 JSON 字节，拒绝重复字段和非对象根。

    参数:
        payload（bytes）表示当前调用实际核验或读取的原件字节。
    返回:
        dict[str, Any]: 无重复字段的 JSON 根对象。
    """

    def pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in items:
            if key in result:
                raise AssetPreparationError("asset_lock_duplicate_key")
            result[key] = value
        return result

    value = json.loads(payload, object_pairs_hook=pairs)
    if not isinstance(value, dict):
        raise AssetPreparationError("asset_lock_invalid")
    return value


def read_toml(path: Path, *, reader: Callable[[Path], bytes] | None = None) -> dict[str, Any]:
    """从固定输入字节解析项目、依赖锁或模块目录的 TOML 声明。"""
    return tomllib.loads(read_bytes(path, reader=reader).decode("utf-8"))


def read_catalog(source_root: Path, *, reader: Callable[[Path], bytes] | None = None) -> dict[str, Any]:
    """读取模块选择声明；声明不保存依赖版本或下载摘要。

    参数:
        source_root（Path）表示包含唯一 catalog.toml 的仓库根。
    返回:
        dict[str, Any]: 当前平台和模块用途的 TOML 声明对象。
    """
    return read_toml(source_root / "scripts/assets/catalog.toml", reader=reader)


def python_dependency_selection(source_root: Path, module: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """从唯一用途声明取 extras 与开发组，并核对它们确实存在于 pyproject。

    参数:
        source_root（Path）表示模块声明及 pyproject 所在仓库。
        module（str）表示已登记的 Python 模块用途。
    返回:
        tuple[tuple[str, ...], tuple[str, ...]]: 依次为选中的 extras 和依赖组名称。
    """
    spec = read_catalog(source_root)["modules"][module]
    project = read_toml(source_root / "pyproject.toml")
    extras, groups = project_dependency_selection(spec, project)
    return tuple(extras), groups


def project_dependency_selection(
    spec: Mapping[str, Any], project: Mapping[str, Any],
) -> tuple[dict[str, list[str]], tuple[str, ...]]:
    """按 uv 的规范名称返回选中 extra 的依赖声明和开发组名，保留用途的选择顺序。"""
    declared = project["project"].get("optional-dependencies", {})
    optional = {normalized_package_name(name): requirements for name, requirements in declared.items()}
    extras = tuple(normalized_package_name(name) for name in spec.get("extras", ()))
    groups = tuple(normalized_package_name(name) for name in spec.get("dependency_groups", ()))
    if len(optional) != len(declared) or not set(extras).issubset(optional) or (
        groups and not set(groups).issubset(map(normalized_package_name, project.get("dependency-groups", {})))
    ):
        raise AssetPreparationError("dependency_selection_invalid")
    return {name: optional[name] for name in extras}, groups


def python_target_platform(catalog: Mapping[str, Any], module: str, platform: str) -> str:
    """从同一模块声明选择实际用途的 Python ABI，不在构建器复制目标常量。

    参数:
        catalog（Mapping[str, Any]）表示调用方从原工作树或确定提交取得的模块声明。
        module（str）表示已登记的 Python 用途。
        platform（str）表示该用途的消费平台。
    返回:
        str: 原平台声明中属于该用途的 uv 目标字符串。
    """
    try:
        spec = catalog["modules"][module]
        if (
            spec["kind"] not in {"python", "build-backend"}
            or platform not in spec.get("platforms", catalog["platforms"])
        ):
            raise AssetPreparationError("platform_mismatch")
        purpose = spec.get("python_purpose", "host")
        if not isinstance(purpose, str) or re.fullmatch(r"[a-z][a-z0-9_]*", purpose) is None:
            raise AssetPreparationError("python_purpose_invalid")
        field = "python_platform" if purpose == "host" else f"{purpose}_python_platform"
        value = catalog["platforms"][platform][field]
    except (KeyError, TypeError) as error:
        raise AssetPreparationError("python_target_invalid") from error
    if not isinstance(value, str) or re.fullmatch(r"[a-zA-Z0-9_-]+", value) is None:
        raise AssetPreparationError("python_target_invalid")
    return value


def normalized_package_name(value: str) -> str:
    """按 Python 发行包、extra 和依赖组共用的规则转换为小写并合并分隔符。"""
    return re.sub(r"[-_.]+", "-", value).lower()


def require_sha256(value: object) -> str:
    """解释锁内 sha256 算法前缀，返回小写十六进制内容摘要。

    参数:
        value（object）表示原锁尚未核验的摘要字段。
    返回:
        str: 去掉唯一 sha256 前缀后的 64 位十六进制摘要。
    """
    if not isinstance(value, str) or re.fullmatch(r"sha256:[0-9a-f]{64}", value) is None:
        raise AssetPreparationError("asset_lock_invalid")
    return value[7:]
