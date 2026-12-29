"""在既有迁移连接和事务锁内发布 PostgreSQL 原生说明，独立于结构身份。

全部 COMMENT 地址来自系统目录；所有者必须属于基线固定 owner 闭集。未知结构先拒绝，再检查
说明覆盖。角色只在字典解释，不修改共享角色注释或权限。
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from importlib.resources import files

from agent_contracts.deployment.storage.descriptions import (
    DATABASE_DESCRIPTION_RESOURCES,
    DESCRIPTION_KINDS,
    POSTGRES_DESCRIPTION_QUERY_RESOURCE,
    DescriptionCatalog,
    DescriptionDifference,
    ObjectDescription,
    ObservedObject,
    compare_descriptions,
    parse_description_catalog,
    postgres_comment_literal,
)
from knowledge_base.adapters.postgres.baseline_resources import load_postgres_baseline_manifest_v2
from knowledge_base.adapters.postgres.migrations import (
    CatalogDifference,
    MigrationResult,
    apply_catalog_schema,
    compare_catalog_snapshot,
    is_bootstrap_catalog,
    locked_catalog_identity_digest,
    locked_catalog_snapshot,
    read_catalog_snapshot,
)
from knowledge_base.adapters.postgres.protocol import PostgresTransactionConnectionPort
from knowledge_base.domain.foundation.collection_identity import CollectionKind, credential_collection_ref


@lru_cache(maxsize=1)
def postgres_descriptions() -> DescriptionCatalog:
    """只在运维调用时读取说明资源；普通业务请求不触发解析或数据库扫描。"""
    resource = DATABASE_DESCRIPTION_RESOURCES["postgres"]
    return parse_description_catalog(files(resource.package).joinpath(resource.filename).read_bytes(), store="postgres")


@dataclass(frozen=True, slots=True)
class PostgresDescriptionObject:
    """保存系统目录已引用转义的 COMMENT 地址及派生对象的所属语义。"""

    observed: ObservedObject
    owner: str
    address: str
    derived_from: tuple[str, str] | None


def read_postgres_description_objects(
    connection: PostgresTransactionConnectionPort,
) -> tuple[PostgresDescriptionObject, ...]:
    """单次目录查询读取当前库的项目对象；函数包含参数类型，关系内对象包含所属关系。"""
    query = files(__package__).joinpath(POSTGRES_DESCRIPTION_QUERY_RESOURCE).read_text(encoding="utf-8")
    with connection.cursor() as cursor:
        cursor.execute(query)
        rows = cursor.fetchall()
    objects: list[PostgresDescriptionObject] = []
    for row in rows:
        if len(row) != 9:
            raise ValueError("PostgreSQL 说明目录列数无效")
        kind = next((value for value in DESCRIPTION_KINDS if value == row[0]), None)
        if kind is None or any(not isinstance(row[index], str) for index in (1, 2, 3, 4)):
            raise ValueError("PostgreSQL 说明目录行无效")
        identity, owner, address, definition = (str(row[index]) for index in (1, 2, 3, 4))
        comment, parent = row[5], row[6]
        if ((comment is not None and not isinstance(comment, str))
                or (parent is not None and not isinstance(parent, str))
                or any(value is not None and not isinstance(value, str) for value in row[7:])):
            raise ValueError("PostgreSQL 说明目录可空文本无效")
        objects.append(PostgresDescriptionObject(
            ObservedObject(kind, identity, definition, comment, parent),
            owner, address,
            None if row[7] is None else (str(row[7]), str(row[8])),
        ))
    return tuple(objects)


def resolve_postgres_descriptions(
    catalog: DescriptionCatalog, objects: tuple[PostgresDescriptionObject, ...],
) -> tuple[ObjectDescription, ...]:
    """非空约束继承字段语义，自动索引继承主键或唯一约束语义，不要求重复人工维护。"""
    descriptions = {item.key: item for item in catalog.objects if item.kind != "role"}
    pending = [item for item in objects if item.derived_from is not None]
    while pending:
        remaining: list[PostgresDescriptionObject] = []
        for item in pending:
            if item.observed.key in descriptions:
                continue
            parent = descriptions.get(item.derived_from) if item.derived_from is not None else None
            if parent is None:
                remaining.append(item)
                continue
            prefix = (
                "非空约束，要求此字段始终有值。"
                if item.observed.kind == "constraint" else "由所属约束自动建立的索引。"
            )
            descriptions[item.observed.key] = ObjectDescription(
                item.observed.kind, item.observed.identity,
                f"{prefix}所属语义：{parent.description}", parent.sources,
            )
        if len(remaining) == len(pending):
            break
        pending = remaining
    return tuple(sorted(descriptions.values(), key=lambda item: item.key))


@dataclass(frozen=True, slots=True)
class PostgresDescriptionResult:
    """分别返回结构、写前差异、写入数量及回读剩余差异。"""

    structure: MigrationResult
    description_digest: str
    difference: DescriptionDifference
    applied_count: int
    remaining_difference: DescriptionDifference

    @property
    def structure_status(self) -> str:
        """结构结果独立于说明写入数量；精确已有库仍可发布说明差异。"""
        return self.structure.status


@dataclass(frozen=True, slots=True)
class PostgresStructureInspection:
    """当前知识库结构及其与基线的差异，不读取原生注释。"""

    status: str
    structure_identity: str
    structure_difference: CatalogDifference


@dataclass(frozen=True, slots=True)
class PostgresDescriptionInspection(PostgresStructureInspection):
    """只读观察结果分别表达结构、说明覆盖与原生注释差异。"""

    descriptions: tuple[ObjectDescription, ...]
    objects: tuple[PostgresDescriptionObject, ...]
    difference: DescriptionDifference


def inspect_postgres_structure(connection: PostgresTransactionConnectionPort) -> PostgresStructureInspection:
    """在调用方的只读事务内核对结构；未知结构只返回事实，不尝试安装。"""
    actual = read_catalog_snapshot(connection)
    expected = locked_catalog_snapshot()
    structure_difference = compare_catalog_snapshot(expected, actual)
    status = "current" if structure_difference.is_empty else (
        "uninitialized" if is_bootstrap_catalog(actual, expected=expected)
        else "structure_drift"
    )
    return PostgresStructureInspection(
        status, "sha256:" + locked_catalog_identity_digest().hex(), structure_difference,
    )


def inspect_postgres_descriptions(connection: PostgresTransactionConnectionPort) -> PostgresDescriptionInspection:
    """结构检查与说明操作共用同一判定，说明比较另外读取原生文字。"""
    structure = inspect_postgres_structure(connection)
    objects = read_postgres_description_objects(connection)
    descriptions = resolve_postgres_descriptions(postgres_descriptions(), objects)
    return PostgresDescriptionInspection(
        structure.status, structure.structure_identity, structure.structure_difference,
        descriptions, objects,
        compare_descriptions(descriptions, tuple(item.observed for item in objects)),
    )


def sync_postgres_descriptions(
    connection: PostgresTransactionConnectionPort, *, apply: bool = False, allow_initial: bool = False,
) -> PostgresDescriptionResult:
    """核对完整结构后展示或原子同步注释；已有精确库同样执行说明比较。

    dry-run 不建库。显式安装调用可允许初建，结构与说明在同一外层事务提交；任何权限、锁、
    覆盖或回读失败都会回滚。调用方仍须负责关闭连接，不在请求或启动路径调用本函数。
    """
    manifest = load_postgres_baseline_manifest_v2()
    catalog = postgres_descriptions()
    if connection.autocommit:
        raise ValueError("说明同步连接必须关闭 autocommit")
    with connection.transaction():
        with connection.cursor() as cursor:
            cursor.execute("SET LOCAL lock_timeout = '10s'")
            cursor.execute("SET LOCAL statement_timeout = '5min'")
        structure = apply_catalog_schema(connection, allow_initial=apply and allow_initial)
        objects = read_postgres_description_objects(connection)
        expected = resolve_postgres_descriptions(catalog, objects)
        difference = compare_descriptions(expected, tuple(item.observed for item in objects))
        if not difference.complete:
            if apply:
                raise ValueError(f"说明覆盖不完整：缺少 {difference.missing}；悬空 {difference.dangling}")
            return PostgresDescriptionResult(structure, catalog.digest, difference, 0, difference)
        if not apply or not difference.changed:
            return PostgresDescriptionResult(structure, catalog.digest, difference, 0, difference)
        by_key = {item.observed.key: item for item in objects}
        owners = {manifest.principals["catalog_owner"], manifest.principals["control_owner"]}
        with connection.cursor() as cursor:
            for description in difference.changed:
                target = by_key[description.key]
                if target.owner not in owners:
                    raise ValueError("说明目标不属于固定项目所有者")
                cursor.execute('SET LOCAL ROLE "' + target.owner.replace('"', '""') + '"')
                cursor.execute(f"COMMENT ON {target.address} IS {postgres_comment_literal(description.description)}")
            cursor.execute("RESET ROLE")
        reread = read_postgres_description_objects(connection)
        after = compare_descriptions(expected, tuple(item.observed for item in reread))
        if not after.complete or after.changed:
            raise RuntimeError("PostgreSQL 说明回读与提交内容不一致")
        return PostgresDescriptionResult(structure, catalog.digest, difference, len(difference.changed), after)


@dataclass(frozen=True, slots=True)
class RegisteredDescriptionCollections:
    """同一控制库快照中的集合归属与活动版本必需的检索集合。"""

    kinds: dict[str, CollectionKind]
    required: frozenset[str]


class CollectionRegistrationNotReady(ValueError):
    """活动版本尚不能绑定到同空间、同版本的已采用构建集合。"""


def registered_description_collections(
    connection: PostgresTransactionConnectionPort,
) -> RegisteredDescriptionCollections:
    """从构建尝试、活动版本及空间登记取得集合归属，不凭名称前缀认领其他项目集合。

    调用方先核当前结构，并在同一事务快照中读取登记；本函数不修改 RLS、角色授权或业务行。
    历史集合可已回收，空空间可尚无凭据集合；活动版本缺少已采用构建登记时不能宣称集合齐备。
    """
    with connection.cursor() as cursor:
        cursor.execute('SET LOCAL ROLE "kb_control_owner"')
        try:
            cursor.execute(
                "SELECT collection_ref FROM kb_control.build_attempt ORDER BY collection_ref"
            )
            retrieval = tuple(str(row[0]) for row in cursor.fetchall())
            cursor.execute(
                "SELECT registry.space_ref,registry.active_knowledge_version_ref,version.accepted_attempt_ref,"
                "version.collection_ref,attempt.collection_ref,version.state,attempt.state "
                "FROM kb_control.space_registry AS registry "
                "LEFT JOIN kb_control.knowledge_version AS version ON "
                "(version.space_ref,version.knowledge_version_ref)="
                "(registry.space_ref,registry.active_knowledge_version_ref) "
                "LEFT JOIN kb_control.build_attempt AS attempt ON "
                "(attempt.space_ref,attempt.knowledge_version_ref,attempt.attempt_ref)="
                "(version.space_ref,version.knowledge_version_ref,version.accepted_attempt_ref) "
                "ORDER BY registry.space_ref"
            )
            spaces = cursor.fetchall()
        finally:
            cursor.execute("RESET ROLE")
    kinds: dict[str, CollectionKind] = dict.fromkeys(retrieval, "retrieval")
    required: set[str] = set()
    for space, active_version, accepted_attempt, version_collection, collection, version_state, attempt_state in spaces:
        kinds[credential_collection_ref(str(space))] = "credentials"
        if active_version is None:
            continue
        if (accepted_attempt is None or not collection or version_collection != collection
                or version_state != "active" or attempt_state != "succeeded" or collection not in kinds):
            raise CollectionRegistrationNotReady(f"活动知识版本 {active_version} 缺少一致的已采用构建集合登记")
        required.add(str(collection))
    return RegisteredDescriptionCollections(kinds, frozenset(required))
