"""严格解析发布身份清单，并提供跨治理消费者共享的不可变身份模型。

本模块只依赖发布合同、安全仓库读取，不依赖发布同步器、文档生成器或部署
编排。需要读取 ``release/current.json`` 的上层入口必须依赖这里，避免反向依赖写入型同步器。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from agent_contracts.deployment.python_runtime import (
    RELEASE_IDENTITY_PATH,
    RELEASE_IDENTITY_SCHEMA,
    parse_python_runtime_version,
)
from agent_contracts.foundation.strict_json import loads_strict_json
from agent_contracts.foundation.versions import APPLICATION_VERSION_PATTERN, EXACT_VERSION_PATTERN
from scripts.common.repository_files import (
    ValidatedCandidateBatch,
    validated_candidate_batch,
)

_EXPECTED_KEYS: Final[frozenset[str]] = frozenset(
    {
        "schema",
        "release_version",
        "module_versions",
        "toolchain_versions",
    }
)
_MODULE_VERSION_KEYS: Final[frozenset[str]] = frozenset(
    {
        "identity_schema",
        "upload_schema",
        "ocr_schema",
        "conversation_schema",
        "knowledge_base_contract",
        "tool_catalog",
    }
)
_TOOLCHAIN_VERSION_KEYS: Final[frozenset[str]] = frozenset({"python", "go", "node", "npm", "uv", "compose"})
_PYTHON_VERSION_PATTERN: Final[re.Pattern[str]] = EXACT_VERSION_PATTERN
DOCUMENT_CONTRACT_VERSION_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"v(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)"
)
_VERSIONED_IMPLEMENTATION_REF_PATTERN: Final[re.Pattern[str]] = re.compile(r"[a-z][a-z0-9_]*_v[1-9][0-9]*")


@dataclass(frozen=True, slots=True)
class ModuleVersions:
    """跨模块或持久恢复边界共享的项目自有版本。

    字段:
        identity_schema（int）表示wb_identity PostgreSQL 当前结构版本。
        upload_schema（int）表示wb_upload PostgreSQL 当前结构版本。
        ocr_schema（int）表示wb_ocr PostgreSQL 当前结构版本。
        conversation_schema（int）表示app_core PostgreSQL 当前结构版本。
        knowledge_base_contract（str）表示当前实现必须符合的知识库冻结合同版本。
        tool_catalog（str）表示运行时使用的工具目录版本。
    """

    identity_schema: int
    upload_schema: int
    ocr_schema: int
    conversation_schema: int
    knowledge_base_contract: str
    tool_catalog: str


@dataclass(frozen=True, slots=True)
class ToolchainVersions:
    """本地与 CI 必须共享的开发工具链版本。

    字段:
        python（str）表示 Python 精确三段版本。
        go（str）表示构建 Caddy 使用的 Go 三段版本。
        node（str）表示 Node.js 三段版本。
        npm（str）表示 npm 三段版本。
        uv（str）表示 uv 三段版本。
        compose（str）表示 Docker Compose 三段版本。
    """

    python: str
    go: str
    node: str
    npm: str
    uv: str
    compose: str


@dataclass(frozen=True, slots=True)
class ReleaseIdentity:
    """当前发布、项目模块与工具链共享的不可变身份。

    字段:
        release_version（str）表示不带 ``v`` 前缀的三段应用版本及可选 Beta 序号。
        module_versions（ModuleVersions）表示跨模块和持久恢复边界的项目自有版本。
        toolchain_versions（ToolchainVersions）表示本地与 CI 共享的工具链版本。
    """

    release_version: str
    module_versions: ModuleVersions
    toolchain_versions: ToolchainVersions

@dataclass(frozen=True, slots=True)
class ReleaseIdentitySnapshot:
    """绑定一次发布身份解析结果与其精确输入字节。

    字段:
        identity（ReleaseIdentity）表示由本快照字节严格解析的发布身份。
        payload（bytes）表示 ``release/current.json`` 的精确原始内容。

    实例只能由 :func:`snapshot_release_identity` 构造；私有批次持续保存初始文件和仓库根身份，
    供生成器在派生计算、提交前和写后复核同一份输入。
    """

    identity: ReleaseIdentity
    payload: bytes
    _relative_path: Path
    _candidate_batch: ValidatedCandidateBatch

    def require_unchanged(self) -> None:
        """确认发布身份文件仍是快照建立时的同一安全文件和精确字节。

        异常:
            ValueError: 仓库根、父链、文件身份、内容状态或精确字节发生变化。
            OSError: 复核文件系统身份或读取内容失败时原样传播。
        """

        self._candidate_batch.require_unchanged((self._relative_path,))
        if self._candidate_batch.read_bytes(self._relative_path) != self.payload:
            raise ValueError("发布身份清单在派生期间发生字节变化")
        self._candidate_batch.require_unchanged((self._relative_path,))


def require_document_contract_version(
    value: object,
    *,
    field_name: str = "文档合同版本",
) -> str:
    """读取一个禁止数字前导零的规范 ``vX.Y.Z`` 文档合同版本。

    参数:
        value（object）表示尚未信任的版本值。
        field_name（str）表示可信调用方提供的错误字段名。

    返回:
        str: 已证明符合规范三段形式的原字符串。

    异常:
        ValueError: 值不是字符串或不符合规范 ``vX.Y.Z`` 形式。
    """

    if not isinstance(value, str) or DOCUMENT_CONTRACT_VERSION_PATTERN.fullmatch(value) is None:
        raise ValueError(f"{field_name} 必须是带 v 前缀且禁止数字前导零的规范三段版本")
    return value


def snapshot_release_identity(
    path: Path,
    *,
    repository_root: Path | None = None,
) -> ReleaseIdentitySnapshot:
    """稳定读取发布身份，并绑定解析结果、精确字节与后续复核入口。

    参数:
        path（Path）表示必须存在的 UTF-8 JSON 清单路径。
        repository_root（Path | None）表示用于验证完整父链的可信仓库根；为空时只把清单所在
            真实目录作为读取根，供隔离解析场景使用。

    返回:
        ReleaseIdentitySnapshot: 已通过安全读取和严格解析的发布身份快照。

    异常:
        ValueError: 路径、UTF-8、JSON 或发布身份字段不符合合同，或读取期间输入发生变化。
        OSError: 文件不存在或不可读取时原样传播。
    """

    if repository_root is None:
        read_root = path.parent
        relative_path = Path(path.name)
    else:
        read_root = repository_root
        relative_path = path.relative_to(repository_root)
    candidate_batch = validated_candidate_batch(read_root, (relative_path,))
    if candidate_batch.paths != (relative_path,):
        raise FileNotFoundError(path)
    payload = candidate_batch.read_bytes(relative_path)
    identity = parse_release_identity_payload(path, payload)
    snapshot = ReleaseIdentitySnapshot(
        identity=identity,
        payload=payload,
        _relative_path=relative_path,
        _candidate_batch=candidate_batch,
    )
    snapshot.require_unchanged()
    return snapshot


def load_release_identity(
    path: Path,
    *,
    repository_root: Path | None = None,
) -> ReleaseIdentity:
    """严格读取当前发布身份清单。

    参数:
        path（Path）表示必须存在的 UTF-8 JSON 清单路径。
        repository_root（Path | None）表示用于验证完整父链的可信仓库根；为空时只把清单所在
            真实目录作为读取根，供隔离解析场景使用。

    返回:
        ReleaseIdentity: 已通过字段集合和格式校验的发布身份。

    异常:
        ValueError: JSON 根结构、键集合、Schema 或版本字段不符合合同。
        OSError: 文件不存在或不可读取时原样传播。
    """

    return snapshot_release_identity(
        path,
        repository_root=repository_root,
    ).identity


def load_release_for_current_python(repository_root: Path) -> ReleaseIdentity:
    """读取一次完整发布清单，核对当前 Python 与同一清单声明的精确版本。"""
    identity = load_release_identity(repository_root / RELEASE_IDENTITY_PATH, repository_root=repository_root)
    parse_python_runtime_version(identity.toolchain_versions.python).require_current()
    return identity


def parse_release_identity_payload(path: Path, payload: bytes | str) -> ReleaseIdentity:
    """从调用方已经冻结的内容严格解析发布身份。

    参数:
        path（Path）表示内容所属清单路径，仅用于稳定标识本次解析对象。
        payload（bytes | str）表示冻结的原始 UTF-8 字节或已经严格解码的文本。

    返回:
        ReleaseIdentity: 已通过 UTF-8、JSON、字段集合和字段格式校验的发布身份。

    异常:
        TypeError: ``payload`` 不是 bytes 或 str。
        ValueError: payload 不能表示规范 UTF-8 JSON、超出解析器容量，或发布身份字段不符合合同。
    """

    manifest_label = path.as_posix()
    try:
        if isinstance(payload, bytes):
            manifest_text = payload.decode("utf-8")
        elif isinstance(payload, str):
            payload.encode("utf-8")
            manifest_text = payload
        else:
            raise TypeError(f"发布身份 payload 必须是 bytes 或 str: {manifest_label}")
    except UnicodeError as exc:
        raise ValueError(f"发布身份清单不是合法 UTF-8 JSON: {manifest_label}") from exc
    document = loads_strict_json(manifest_text)
    if not isinstance(document, dict) or not all(isinstance(key, str) for key in document):
        raise ValueError("发布身份清单根节点必须是字符串键 object")
    if set(document) != _EXPECTED_KEYS:
        raise ValueError("发布身份清单键集合不符合当前 Schema")
    if document.get("schema") != RELEASE_IDENTITY_SCHEMA:
        raise ValueError("发布身份清单 Schema 不受支持")
    release_version = document.get("release_version")
    if not isinstance(release_version, str) or APPLICATION_VERSION_PATTERN.fullmatch(release_version) is None:
        raise ValueError("release_version 必须是规范三段版本，可带 b 和正整数作为 Beta 序号")

    module_document = _require_closed_object(
        document.get("module_versions"),
        _MODULE_VERSION_KEYS,
        "module_versions",
    )
    identity_schema = _require_positive_version(
        module_document.get("identity_schema"), "module_versions.identity_schema"
    )
    upload_schema = _require_positive_version(module_document.get("upload_schema"), "module_versions.upload_schema")
    ocr_schema = _require_positive_version(module_document.get("ocr_schema"), "module_versions.ocr_schema")
    conversation_schema = _require_positive_version(
        module_document.get("conversation_schema"),
        "module_versions.conversation_schema",
    )
    knowledge_base_contract = require_document_contract_version(
        module_document.get("knowledge_base_contract"),
        field_name="module_versions.knowledge_base_contract",
    )
    tool_catalog = module_document.get("tool_catalog")
    if not isinstance(tool_catalog, str) or _VERSIONED_IMPLEMENTATION_REF_PATTERN.fullmatch(tool_catalog) is None:
        raise ValueError("module_versions.tool_catalog 必须是以 _v<正整数> 结尾的小写版本引用")
    module_versions = ModuleVersions(
        identity_schema=identity_schema,
        upload_schema=upload_schema,
        ocr_schema=ocr_schema,
        conversation_schema=conversation_schema,
        knowledge_base_contract=knowledge_base_contract,
        tool_catalog=tool_catalog,
    )

    toolchain_document = _require_closed_object(
        document.get("toolchain_versions"),
        _TOOLCHAIN_VERSION_KEYS,
        "toolchain_versions",
    )
    python_version = toolchain_document.get("python")
    if not isinstance(python_version, str) or _PYTHON_VERSION_PATTERN.fullmatch(python_version) is None:
        raise ValueError("toolchain_versions.python 必须是规范三段版本")
    toolchain_values: dict[str, str] = {"python": python_version}
    for name in ("go", "node", "npm", "uv", "compose"):
        value = toolchain_document.get(name)
        if not isinstance(value, str) or EXACT_VERSION_PATTERN.fullmatch(value) is None:
            raise ValueError(f"toolchain_versions.{name} 必须是规范三段版本")
        toolchain_values[name] = value
    toolchain_versions = ToolchainVersions(
        python=toolchain_values["python"],
        go=toolchain_values["go"],
        node=toolchain_values["node"],
        npm=toolchain_values["npm"],
        uv=toolchain_values["uv"],
        compose=toolchain_values["compose"],
    )
    return ReleaseIdentity(
        release_version,
        module_versions,
        toolchain_versions,
    )


def _require_closed_object(
    value: object,
    expected_keys: frozenset[str],
    field_name: str,
) -> dict[str, object]:
    """读取具有精确字符串键集合的嵌套清单 object。

    参数:
        value（object）表示尚未信任的 JSON 字段值。
        expected_keys（frozenset[str]）表示允许且必须完整出现的键集合。
        field_name（str）表示错误消息使用的字段路径。

    返回:
        dict[str, object]: 已验证根形状和字段集合的原始映射。

    异常:
        ValueError: 值不是字符串键 object 或字段集合不一致时抛出。
    """

    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value) or set(value) != expected_keys:
        raise ValueError(f"{field_name} 必须是键集合精确匹配的 object")
    return value


def _require_positive_version(value: object, field_name: str) -> int:
    """读取一个正整数模块版本并拒绝 bool。

    参数:
        value（object）表示尚未信任的 JSON 字段值。
        field_name（str）表示错误消息使用的字段路径。

    返回:
        int: 一到 2147483647 之间的版本号。

    异常:
        ValueError: 值不是受支持范围内的正整数时抛出。
    """

    if not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= 2_147_483_647:
        raise ValueError(f"{field_name} 必须是 1 到 2147483647 的整数")
    return value
