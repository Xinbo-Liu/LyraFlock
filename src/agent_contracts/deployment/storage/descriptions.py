"""存储对象说明治理的纯数据合同；不发现存储、不建立连接，也不解释业务结构。

结构所有者将随版本交付的说明字节交给解析器。对象身份必须包含消歧所需的所属关系或函数参数，
结构事实仍由各存储适配器取得；本模块只负责说明闭集、检索和内容摘要。
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Final, Literal, get_args

from agent_contracts.deployment.postgres_roles import ApplicationPostgresDomain
from agent_contracts.foundation.strict_json import loads_strict_json

DATABASE_DESCRIPTIONS_SCHEMA = "databaseDescriptions/v1"


@dataclass(frozen=True, slots=True)
class DescriptionResource:
    """存储说明的包内归属及展示名称；查询、字典和制品选材共用此登记。"""

    package: str
    filename: str
    title: str
    application_domain: ApplicationPostgresDomain | None = None


DATABASE_DESCRIPTION_RESOURCES: Final[Mapping[str, DescriptionResource]] = MappingProxyType({
    "postgres": DescriptionResource(
        "knowledge_base.adapters.postgres", "descriptions.json", "PostgreSQL 知识目录与控制",
    ),
    "conversation": DescriptionResource(
        "app.infrastructure.conversation_store", "descriptions.json", "PostgreSQL 会话与任务", "app_core",
    ),
    "application_operations": DescriptionResource(
        "app.infrastructure.postgres", "descriptions.json", "PostgreSQL 应用运维", "app_ops",
    ),
    "workbench_accounts": DescriptionResource(
        "business_workbench", "workbench_accounts_descriptions.json", "PostgreSQL 工作台账户", "wb_identity",
    ),
    "workbench_uploads": DescriptionResource(
        "business_workbench", "workbench_uploads_descriptions.json", "PostgreSQL 上传暂存", "wb_upload",
    ),
    "workbench_ocr": DescriptionResource(
        "business_workbench", "workbench_ocr_descriptions.json", "PostgreSQL 图片 OCR", "wb_ocr",
    ),
    "qdrant": DescriptionResource("knowledge_base.adapters.qdrant", "descriptions.json", "Qdrant 检索与凭据控制"),
})
POSTGRES_DESCRIPTION_QUERY_RESOURCE: Final[str] = "description_catalog.sql"

DescriptionKind = Literal[
    "database", "role", "schema", "table", "column", "view", "function", "sequence", "index",
    "constraint", "trigger", "policy", "collection", "vector", "payload", "connection_function",
]
DESCRIPTION_KINDS: tuple[DescriptionKind, ...] = get_args(DescriptionKind)


@dataclass(frozen=True, slots=True)
class ObjectDescription:
    """一个完整对象身份对应的一份人工语义；sources 指向定义和实际读写实现。"""

    kind: DescriptionKind
    identity: str
    description: str
    sources: tuple[str, ...]

    @property
    def key(self) -> tuple[str, str]:
        """类型也参与定位，避免表名、索引名和函数名之间发生覆盖。"""
        return self.kind, self.identity

    def to_document(self) -> dict[str, object]:
        """输出独立 JSON 容器，避免查询或生成器修改共享索引。"""
        return {
            "kind": self.kind, "identity": self.identity,
            "description": self.description, "sources": list(self.sources),
        }


@dataclass(frozen=True, slots=True)
class DescriptionCatalog:
    """单一存储职责的不可变说明集合；摘要只绑定语义，不充当数据库结构版本。"""

    store: str
    objects: tuple[ObjectDescription, ...]
    digest: str

    def select(self, *, identity: str = "", kind: str = "", query: str = "") -> tuple[ObjectDescription, ...]:
        """按完整身份、对象类型及中文或英文关键词组合筛选。"""
        needle = query.casefold()
        return tuple(
            item for item in self.objects
            if (not identity or item.identity == identity)
            and (not kind or item.kind == kind)
            and (not needle or needle in (item.identity + "\n" + item.description).casefold())
        )


def _text(value: object) -> str:
    """说明与身份不得为空或包含 NUL；中文标点、换行和引号保留原意。"""
    if not isinstance(value, str) or not value.strip() or "\0" in value:
        raise ValueError("对象说明文本为空或含 NUL")
    return value


def description_digest(objects: tuple[ObjectDescription, ...]) -> str:
    """绑定实际交付的对象语义，使用与完整资源相同的规范顺序和编码。"""
    canonical = json.dumps(
        [item.to_document() for item in sorted(objects, key=lambda item: item.key)],
        ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(canonical).hexdigest()


def postgres_comment_literal(value: str | None) -> str:
    """为原生 COMMENT 编码文本，保留中文、引号和反斜杠，拒绝 PostgreSQL 不接受的 NUL。"""
    if value is None:
        return "NULL"
    if "\0" in value:
        raise ValueError("PostgreSQL 注释不能含 NUL")
    return "E'" + value.replace("\\", "\\\\").replace("'", "''") + "'"


def parse_description_catalog(payload: bytes, *, store: str) -> DescriptionCatalog:
    """读取所有者提供的 UTF-8 说明，拒绝重复身份、未知字段及不安全的源码引用。

    不把“含有汉字”当作语义质量证明，也不从机器名称生成补缺文字。缺失语义留给覆盖检查明确报告。
    """
    document = loads_strict_json(payload.decode("utf-8"))
    if (
        not isinstance(document, dict)
        or set(document) != {"schema", "store", "objects"}
        or document["schema"] != DATABASE_DESCRIPTIONS_SCHEMA
        or document["store"] != store
        or not isinstance(document["objects"], list)
    ):
        raise ValueError("对象说明资源合同或所属存储不匹配")
    objects: list[ObjectDescription] = []
    keys: set[tuple[str, str]] = set()
    for row in document["objects"]:
        if not isinstance(row, dict) or set(row) != {"kind", "identity", "description", "sources"}:
            raise ValueError("对象说明条目字段不完整")
        kind = next((item for item in DESCRIPTION_KINDS if item == row["kind"]), None)
        if kind is None:
            raise ValueError("对象说明类型不受支持")
        sources = row["sources"]
        if not isinstance(sources, list) or not sources:
            raise ValueError("对象说明缺少实现来源")
        references = tuple(_text(source) for source in sources)
        if len(set(references)) != len(references) or any(
            source.startswith(("/", "\\"))
            or "\\" in source or ":" in source or ".." in source.split("#", 1)[0].split("/")
            for source in references
        ):
            raise ValueError("对象说明实现来源不是唯一的仓库相对引用")
        item = ObjectDescription(kind, _text(row["identity"]), _text(row["description"]), references)
        if item.key in keys:
            raise ValueError(f"对象说明身份重复：{item.kind} {item.identity}")
        keys.add(item.key)
        objects.append(item)
    ordered = tuple(sorted(objects, key=lambda item: item.key))
    return DescriptionCatalog(store, ordered, description_digest(ordered))


@dataclass(frozen=True, slots=True)
class ObservedObject:
    """适配器读取的单个结构对象；definition 是现场事实，comment 是独立元数据。"""

    kind: DescriptionKind
    identity: str
    definition: str
    comment: str | None
    parent: str | None = None

    @property
    def key(self) -> tuple[str, str]:
        """与说明合同使用同一种完整定位方式。"""
        return self.kind, self.identity


@dataclass(frozen=True, slots=True)
class DescriptionDifference:
    """分别报告未说明对象、悬空说明及已覆盖对象的元数据差异。"""

    missing: tuple[tuple[str, str], ...]
    dangling: tuple[tuple[str, str], ...]
    changed: tuple[ObjectDescription, ...]

    def to_document(self) -> dict[str, object]:
        """回执只列完整身份与变更数量，不重复交付全部说明正文。"""
        return {
            "missing": list(self.missing), "dangling": list(self.dangling),
            "changed": [item.key for item in self.changed], "changed_count": len(self.changed),
        }

    @property
    def complete(self) -> bool:
        """仅覆盖闭集完全一致时可发布；文字差异是同步任务，不是结构漂移。"""
        return not self.missing and not self.dangling


def compare_descriptions(
    descriptions: tuple[ObjectDescription, ...], observed: tuple[ObservedObject, ...],
) -> DescriptionDifference:
    """比较同一作用域的说明和目录；角色、连接函数等非持久说明由适配器单独选择。"""
    expected = {item.key: item for item in descriptions}
    actual = {item.key: item for item in observed}
    if len(expected) != len(descriptions) or len(actual) != len(observed):
        raise ValueError("说明或实际目录存在重复对象身份")
    changed_keys = (
        key for key, item in expected.items()
        if (observed_item := actual.get(key)) is not None and item.description != observed_item.comment
    )
    return DescriptionDifference(
        missing=tuple(sorted(actual.keys() - expected.keys())),
        dangling=tuple(sorted(expected.keys() - actual.keys())),
        changed=tuple(expected[key] for key in sorted(changed_keys)),
    )
