"""供应链锁定清单的类型、字段闭集与字面格式契约。

本模块不读取仓库或环境。发布校验器、身份同步器和部署控制器各自负责安全读取文件，并把解码后的
JSON object 交给同一个解析入口，避免不同执行入口维护彼此漂移的镜像、源码工具和 Action 规则。
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Final
from urllib.parse import unquote, urlsplit

from agent_contracts.deployment.clamav import CLAMAV_SIGNATURE_MEMBER_NAMES_V1
from agent_contracts.deployment.container import (
    APPLICATION_POSTGRES_IMAGE,
    APPLICATION_POSTGRES_IMAGE_KEY,
    DEPLOYMENT_RUNTIME_EXTERNAL_IMAGE_KEYS,
    deployment_external_image_bindings_by_key,
    deployment_source_tool_bindings_by_key,
)

SUPPLY_CHAIN_LOCK_SCHEMA: Final[str] = "lyraflockSupplyChainLock/v4"
_ROOT_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "schema",
        "container_images",
        "source_tools",
        "deployment_tools",
        "github_actions",
        "tool_archives",
        "native_tools",
        "dataset_snapshots",
        "signature_databases",
    }
)
_LOCKED_IMAGE_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"(?P<repository>(?:[A-Za-z0-9.-]+:[0-9]+/)?[A-Za-z0-9][A-Za-z0-9._/-]*):"
    r"(?P<tag>[A-Za-z0-9][A-Za-z0-9._-]*)"
    r"@sha256:(?P<digest>[0-9a-f]{64})"
)
_TOOLCHAIN_VERSION_PREFIX_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"(?P<version>(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*))(?:$|[._-])"
)
_SHA256_DIGEST_PATTERN: Final[re.Pattern[str]] = re.compile(r"[0-9a-f]{64}")
_GITHUB_ACTION_NAME_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*"
)
_ACTION_COMMIT_PATTERN: Final[re.Pattern[str]] = re.compile(r"[0-9a-f]{40}")
_PINNED_GITHUB_ACTION_PATTERN: Final[re.Pattern[str]] = re.compile(
    rf"(?P<name>{_GITHUB_ACTION_NAME_PATTERN.pattern})@" rf"(?P<commit>{_ACTION_COMMIT_PATTERN.pattern})"
)
_TOOL_NAME_PATTERN: Final[re.Pattern[str]] = re.compile(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*")
_ARCHIVE_FILENAME_PATTERN: Final[re.Pattern[str]] = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]*")
_VERSION_SOURCE_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"literal:(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)"
    r"|(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+\.json#(?:/[^\s/#]+)+"
)
# 部分工具按上游的主版本与次版本发布，归档仍以固定 HTTPS 地址和 SHA-256 锁定。
_ARCHIVE_SHORT_VERSION: Final[re.Pattern[str]] = re.compile(r"literal:(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)")
_ARCHIVE_PLATFORMS: Final[frozenset[str]] = frozenset({"linux/amd64", "windows/amd64"})


@dataclass(frozen=True, slots=True)
class ToolArchiveLock:
    """保存一份锁定工具归档的文件名、官方来源、原字节摘要与大小。"""

    filename: str
    url: str
    sha256: str
    size: int


@dataclass(frozen=True, slots=True)
class ToolArchiveGroup:
    """将工具的唯一版本来源与各受支持平台归档绑定。"""

    version_source: str
    platforms: Mapping[str, ToolArchiveLock]


@dataclass(frozen=True, slots=True)
class NativeToolGroup:
    """绑定原工具版本字段与各平台原生资产快照，不复制文件或依赖版本清单。"""

    version_source: str
    platforms: Mapping[str, str]


@dataclass(frozen=True, slots=True)
class SignatureDatabaseFile:
    """固定原始 CVD 字节及其头内版本、构建日期，不保存新鲜或扫描通过结论。"""

    archive: ToolArchiveLock
    version: int
    build_epoch: int


@dataclass(frozen=True, slots=True)
class SupplyChainLock:
    """保存已通过 Schema、闭集和格式校验的供应链锁定值。

    属性:
        container_images（Mapping[str, str]）表示外部容器镜像的完整 tag 与 digest。
        source_tools（Mapping[str, str]）表示从源构建进发布镜像的工具版本。
        github_actions（Mapping[str, str]）表示 workflow Action 到完整提交摘要的映射。
        deployment_tools（Mapping[str, str]）表示宿主 Buildx 版本及平台二进制摘要与专用 BuildKit 镜像身份。
        tool_archives（Mapping[str, ToolArchiveGroup]）表示延迟选择的开发工具及分发工具归档。
        native_tools（Mapping[str, NativeToolGroup]）表示带原生文件清单的可复用工具快照。
        dataset_snapshots（Mapping[str, str]）表示保留原许可及准备状态的资料快照摘要。
        signature_databases（Mapping[str, Mapping[str, SignatureDatabaseFile]]）表示显式发布的原始特征库成员。
    """

    container_images: Mapping[str, str]
    source_tools: Mapping[str, str]
    github_actions: Mapping[str, str]
    deployment_tools: Mapping[str, str]
    tool_archives: Mapping[str, ToolArchiveGroup]
    native_tools: Mapping[str, NativeToolGroup]
    dataset_snapshots: Mapping[str, str]
    signature_databases: Mapping[str, Mapping[str, SignatureDatabaseFile]]


def parse_signature_database(value: object) -> Mapping[str, SignatureDatabaseFile]:
    """解释选中 ClamAV 三份原件声明；日期是来源元数据，不作为运行库龄门槛。

    参数:
        value（object）表示既有供应链锁中一个数据库的文件映射。
    返回:
        Mapping[str, SignatureDatabaseFile]: 只含规范文件身份、版本和 Unix 构建秒数的不可变映射。
    """
    if not isinstance(value, dict) or tuple(sorted(value)) != CLAMAV_SIGNATURE_MEMBER_NAMES_V1:
        raise ValueError("ClamAV 特征库必须声明完整固定三份 CVD 原件")
    result: dict[str, SignatureDatabaseFile] = {}
    for name, row in value.items():
        if not isinstance(name, str) or re.fullmatch(r"[a-z][a-z0-9_-]*\.cvd", name) is None:
            raise ValueError("特征库成员必须是无路径的规范 CVD 文件名")
        if not isinstance(row, dict) or set(row) != {"url", "sha256", "size", "version", "build_epoch"}:
            raise ValueError("特征库成员必须绑定原字节、版本和构建日期")
        url, digest = row["url"], row["sha256"]
        if not isinstance(url, str) or any(char.isspace() for char in url):
            raise ValueError("特征库来源必须是规范 HTTPS URL")
        parsed = urlsplit(url)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
            or (parsed.port or 443) != 443
            or unquote(parsed.path.rsplit("/", 1)[-1], errors="strict") != name
        ):
            raise ValueError("特征库来源必须是无凭据且对应原文件名的 HTTPS URL")
        if not isinstance(digest, str) or _SHA256_DIGEST_PATTERN.fullmatch(digest) is None:
            raise ValueError("特征库原件必须锁定完整小写 SHA-256")
        if any(type(row[key]) is not int or row[key] <= 0 for key in ("size", "version", "build_epoch")):
            raise ValueError("特征库字节数、版本和构建秒数必须为正整数")
        result[name] = SignatureDatabaseFile(
            ToolArchiveLock(name, url, digest, row["size"]), row["version"], row["build_epoch"]
        )
    return MappingProxyType(result)


def _signature_databases(value: object) -> Mapping[str, Mapping[str, SignatureDatabaseFile]]:
    """核对数据库名称；各成员格式由同一选中投影解析器负责。"""
    if not isinstance(value, dict) or any(
        not isinstance(name, str) or _TOOL_NAME_PATTERN.fullmatch(name) is None for name in value
    ):
        raise ValueError("signature_databases 必须是规范数据库名称映射")
    return MappingProxyType({name: parse_signature_database(members) for name, members in value.items()})


def _dataset_snapshots(value: object) -> Mapping[str, str]:
    """只接受资料快照身份；不将资产分发登记视为业务采纳或评测资格。"""
    if not isinstance(value, dict):
        raise ValueError("dataset_snapshots 必须是资料快照映射")
    result: dict[str, str] = {}
    for name, snapshot in value.items():
        if not isinstance(name, str) or _TOOL_NAME_PATTERN.fullmatch(name) is None:
            raise ValueError("资料快照名称必须是规范小写标识")
        if not isinstance(snapshot, dict) or set(snapshot) != {"manifest_sha256"}:
            raise ValueError("资料快照只绑定外部清单摘要")
        digest = snapshot["manifest_sha256"]
        if not isinstance(digest, str) or _SHA256_DIGEST_PATTERN.fullmatch(digest) is None:
            raise ValueError("资料快照必须锁定完整小写 SHA-256")
        result[name] = digest
    return MappingProxyType(result)


def _native_tools(value: object) -> Mapping[str, NativeToolGroup]:
    """只校验原生工具声明形状，实际成员身份由离线物化器根据快照复算。"""
    if not isinstance(value, dict):
        raise ValueError("native_tools 必须是工具映射")
    result: dict[str, NativeToolGroup] = {}
    for name, group in value.items():
        if not isinstance(name, str) or _TOOL_NAME_PATTERN.fullmatch(name) is None:
            raise ValueError("原生工具名称必须是规范小写标识")
        if not isinstance(group, dict) or set(group) != {"version_source", "platforms"}:
            raise ValueError("原生工具必须绑定原 SDK 版本字段及平台快照")
        source = group["version_source"]
        if (
            not isinstance(source, str)
            or source.startswith("literal:")
            or _VERSION_SOURCE_PATTERN.fullmatch(source) is None
            or any(part in {".", ".."} for part in source.split("#", 1)[0].split("/"))
        ):
            raise ValueError("原生工具版本必须引用仓内原 JSON 字段")
        platforms = group["platforms"]
        if not isinstance(platforms, dict) or not platforms or not set(platforms) <= _ARCHIVE_PLATFORMS:
            raise ValueError("原生工具必须声明受支持的平台")
        snapshots: dict[str, str] = {}
        for platform, snapshot in platforms.items():
            if not isinstance(snapshot, dict) or set(snapshot) != {"manifest_sha256"}:
                raise ValueError("原生工具平台只能绑定快照摘要")
            digest = snapshot["manifest_sha256"]
            if not isinstance(digest, str) or _SHA256_DIGEST_PATTERN.fullmatch(digest) is None:
                raise ValueError("原生工具快照必须锁定完整小写 SHA-256")
            snapshots[platform] = digest
        result[name] = NativeToolGroup(source, MappingProxyType(snapshots))
    return MappingProxyType(result)


def _tool_archives(value: object) -> Mapping[str, ToolArchiveGroup]:
    """校验工具归档闭集，不读取版本引用文件或下载原件。

    参数:
        value（object）表示尚未信任的工具归档根对象。

    返回:
        Mapping[str, ToolArchiveGroup]: 平台与叶对象均不可改写的完整工具集合。

    异常:
        ValueError: 字段、平台、版本来源或归档字节身份不符合约束时抛出。
    """

    if not isinstance(value, dict) or not value:
        raise ValueError("tool_archives 必须是非空工具映射")
    groups: dict[str, ToolArchiveGroup] = {}
    for name, group in value.items():
        if not isinstance(name, str) or _TOOL_NAME_PATTERN.fullmatch(name) is None:
            raise ValueError("工具名称必须是规范小写标识")
        if not isinstance(group, dict) or set(group) != {"version_source", "platforms"}:
            raise ValueError("工具必须只声明唯一版本来源和平台集合")
        source = group["version_source"]
        if (
            not isinstance(source, str)
            or (_VERSION_SOURCE_PATTERN.fullmatch(source) is None
                and _ARCHIVE_SHORT_VERSION.fullmatch(source) is None)
            or any(part in {".", ".."} for part in source.split("#", 1)[0].split("/"))
        ):
            raise ValueError("归档版本必须来自明确的两段或三段版本，或仓内 JSON 字段")
        raw_platforms = group["platforms"]
        if (
            not isinstance(raw_platforms, dict)
            or not raw_platforms
            or any(
                not isinstance(target, str)
                or "/".join(target.split("/")[:2]) not in _ARCHIVE_PLATFORMS
                or len(target.split("/")) > 3
                or (len(target.split("/")) == 3 and re.fullmatch(r"[a-z][a-z0-9_]*", target.split("/")[2]) is None)
                for target in raw_platforms
            )
        ):
            raise ValueError("工具归档仅支持明确登记的 Linux 或 Windows amd64 平台")
        platforms: dict[str, ToolArchiveLock] = {}
        for platform, archive in raw_platforms.items():
            if not isinstance(archive, dict) or set(archive) != {"filename", "url", "sha256", "size"}:
                raise ValueError("工具归档必须完整绑定文件名、URL、SHA-256 和大小")
            filename, url, digest, size = (archive[key] for key in ("filename", "url", "sha256", "size"))
            if not isinstance(filename, str) or _ARCHIVE_FILENAME_PATTERN.fullmatch(filename) is None:
                raise ValueError("工具归档文件名不得携带路径")
            if not isinstance(url, str) or any(character.isspace() for character in url):
                raise ValueError("工具归档来源必须是固定 HTTPS URL")
            parsed = urlsplit(url)
            if (
                parsed.scheme != "https"
                or not parsed.hostname
                or parsed.username is not None
                or parsed.password is not None
                or parsed.fragment
                or parsed.query
                or unquote(parsed.path.rsplit("/", 1)[-1], errors="strict") != filename
            ):
                raise ValueError("工具归档来源必须是无凭据、无查询参数且对应同名文件的 HTTPS URL")
            if not isinstance(digest, str) or _SHA256_DIGEST_PATTERN.fullmatch(digest) is None:
                raise ValueError("工具归档必须锁定完整小写 SHA-256")
            if type(size) is not int or size <= 0:
                raise ValueError("工具归档大小必须是正整数字节数")
            platforms[platform] = ToolArchiveLock(filename, url, digest, size)
        groups[name] = ToolArchiveGroup(source, MappingProxyType(platforms))
    return MappingProxyType(groups)


def locked_tool_archive(lock: SupplyChainLock, tool: str, platform: str) -> ToolArchiveLock:
    """选择已锁定的一份工具归档，不以其他平台或版本兜底。

    参数:
        lock（SupplyChainLock）表示已经通过统一供应链解析的清单。
        tool（str）表示调用方所需的工具标识。
        platform（str）表示本次目标平台；不会读取宿主平台替代它。

    返回:
        ToolArchiveLock: 对应同一版本来源的精确平台归档。

    异常:
        ValueError: 工具或平台尚未锁定时抛出。
    """

    try:
        return lock.tool_archives[tool].platforms[platform]
    except KeyError as exc:
        raise ValueError("所选工具或平台尚无锁定归档") from exc


def _closed_string_mapping(
    value: object,
    expected_keys: frozenset[str] | None,
    field_name: str,
) -> Mapping[str, str]:
    """解析键和值均为字符串且键集合精确闭合的清单字段。

    参数:
        value（object）表示尚未信任的 JSON 字段。
        expected_keys（frozenset[str] | None）表示必须完整出现的键集合；为空时由该字段自身定义非空闭集。
        field_name（str）表示错误定位使用的字段名。

    返回:
        Mapping[str, str]: 不允许调用方改写的字符串映射。

    异常:
        ValueError: 字段类型或键集合不符合契约时抛出。
    """

    if (
        not isinstance(value, dict)
        or not all(isinstance(key, str) and isinstance(item, str) for key, item in value.items())
        or (expected_keys is None and not value)
        or (expected_keys is not None and set(value) != expected_keys)
    ):
        raise ValueError(f"{field_name} 必须是键和值均为字符串的精确闭合集合")
    return MappingProxyType({key: item for key, item in value.items() if isinstance(item, str)})


def parse_supply_chain_lock_document(document: object) -> SupplyChainLock:
    """把未信任 JSON object 解析为供应链锁定契约。

    参数:
        document（object）表示已由调用方按其文件安全边界解码的 JSON 根值。

    返回:
        SupplyChainLock: 只读的镜像、源码工具和 GitHub Action 锁定映射。

    异常:
        ValueError: Schema、字段闭集或任一锁定值的格式不合规时抛出。
    """

    if not isinstance(document, dict) or set(document) != _ROOT_FIELDS:
        raise ValueError("供应链清单根键集合不符合 lyraflockSupplyChainLock/v4")
    if document.get("schema") != SUPPLY_CHAIN_LOCK_SCHEMA:
        raise ValueError("供应链清单 Schema 不受支持")
    image_keys = frozenset(deployment_external_image_bindings_by_key()) | DEPLOYMENT_RUNTIME_EXTERNAL_IMAGE_KEYS
    source_tool_bindings = deployment_source_tool_bindings_by_key()
    images = _closed_string_mapping(
        document.get("container_images"),
        image_keys,
        "container_images",
    )
    source_tools = _closed_string_mapping(
        document.get("source_tools"),
        frozenset(source_tool_bindings),
        "source_tools",
    )
    actions = _closed_string_mapping(
        document.get("github_actions"),
        None,
        "github_actions",
    )
    deployment_tools = _closed_string_mapping(
        document.get("deployment_tools"),
        frozenset(
            {
                "buildx_version",
                "buildx_linux_amd64_sha256",
                "buildkit_image",
            }
        ),
        "deployment_tools",
    )
    if any(
        _LOCKED_IMAGE_PATTERN.fullmatch(value) is None
        for key, value in images.items()
        if key not in DEPLOYMENT_RUNTIME_EXTERNAL_IMAGE_KEYS
    ):
        raise ValueError("container_images 必须使用完整 tag 与 sha256 digest")
    if images[APPLICATION_POSTGRES_IMAGE_KEY] != APPLICATION_POSTGRES_IMAGE:
        raise ValueError("应用 PostgreSQL 制品必须匹配已验收的独立运行镜像")
    if any(not source_tool_bindings[key].accepts_version(value) for key, value in source_tools.items()):
        raise ValueError("source_tools 必须使用规范三段版本")
    if any(
        _GITHUB_ACTION_NAME_PATTERN.fullmatch(key) is None or _ACTION_COMMIT_PATTERN.fullmatch(value) is None
        for key, value in actions.items()
    ):
        raise ValueError("github_actions 必须使用规范 Action 名称并锁定完整小写提交摘要")
    if _TOOLCHAIN_VERSION_PREFIX_PATTERN.fullmatch(deployment_tools["buildx_version"]) is None:
        raise ValueError("Buildx 必须使用规范三段版本")
    if _SHA256_DIGEST_PATTERN.fullmatch(deployment_tools["buildx_linux_amd64_sha256"]) is None:
        raise ValueError("Buildx linux-amd64 必须锁定小写 SHA-256")
    if _LOCKED_IMAGE_PATTERN.fullmatch(deployment_tools["buildkit_image"]) is None:
        raise ValueError("BuildKit 镜像必须使用完整 tag 与 sha256 digest")
    return SupplyChainLock(
        images,
        source_tools,
        actions,
        deployment_tools,
        _tool_archives(document["tool_archives"]),
        _native_tools(document["native_tools"]),
        _dataset_snapshots(document["dataset_snapshots"]),
        _signature_databases(document["signature_databases"]),
    )


def locked_container_image_toolchain_version(reference: str) -> str | None:
    """提取锁定镜像 tag 开头的规范三段工具链版本。

    参数:
        reference（str）表示已经或尚未经过完整清单解析的镜像引用。

    返回:
        str | None: 引用完整锁定且 tag 以规范三段版本开头时返回版本，否则返回空值。
    """

    image_match = _LOCKED_IMAGE_PATTERN.fullmatch(reference)
    if image_match is None:
        return None
    version_match = _TOOLCHAIN_VERSION_PREFIX_PATTERN.match(image_match.group("tag"))
    return version_match.group("version") if version_match is not None else None


def parse_pinned_github_action_reference(
    reference: str,
) -> tuple[str, str] | None:
    """解析完整提交固定的 GitHub Action 或可复用 workflow 引用。

    参数:
        reference（str）表示 workflow ``uses`` 字段中的未信任引用。

    返回:
        tuple[str, str] | None: 引用符合 ``owner/repository[/path]@commit`` 时返回名称和完整
        小写提交；本地、Docker、浮动版本或非法引用返回空值。
    """

    match = _PINNED_GITHUB_ACTION_PATTERN.fullmatch(reference)
    if match is None:
        return None
    return match.group("name"), match.group("commit")


__all__ = [
    "SUPPLY_CHAIN_LOCK_SCHEMA",
    "SupplyChainLock",
    "NativeToolGroup",
    "SignatureDatabaseFile",
    "ToolArchiveGroup",
    "ToolArchiveLock",
    "locked_container_image_toolchain_version",
    "locked_tool_archive",
    "parse_pinned_github_action_reference",
    "parse_supply_chain_lock_document",
    "parse_signature_database",
]
