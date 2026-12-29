"""应用 PostgreSQL 说明的目录读取与原生发布；安装和显式同步共用同一事务核心。"""

from __future__ import annotations

from dataclasses import dataclass
from functools import cache
from importlib.resources import files

from agent_contracts.deployment.storage.descriptions import (
    DATABASE_DESCRIPTION_RESOURCES,
    DescriptionCatalog,
    DescriptionDifference,
    ObjectDescription,
    ObservedObject,
    compare_descriptions,
    parse_description_catalog,
    postgres_comment_literal,
)
from app.infrastructure.postgres import PostgresDatabase, PostgresTransaction
from app.infrastructure.postgres.catalog import SCHEMA_REGISTRATIONS, catalog_fingerprint
from app.infrastructure.postgres.contracts import PostgresDomain, PostgresProfile

_DESCRIPTION_QUERY = """
WITH scope AS (
    SELECT oid,nspname,nspowner FROM pg_catalog.pg_namespace WHERE nspname=%s
), relations AS (
    SELECT c.*,n.nspname FROM pg_catalog.pg_class c JOIN scope n ON n.oid=c.relnamespace
), objects AS (
    SELECT 'schema' AS kind,n.nspname::text AS identity,'命名空间'::text AS definition,
           pg_catalog.obj_description(n.oid,'pg_namespace') AS comment,NULL::text AS parent,
           pg_catalog.pg_get_userbyid(n.nspowner) AS owner,
           pg_catalog.format('SCHEMA %%I',n.nspname) AS address,
           NULL::text AS derived_kind,NULL::text AS derived_identity
    FROM scope n
    UNION ALL
    SELECT CASE WHEN c.relkind IN ('v','m') THEN 'view' ELSE 'table' END,c.relname,
           CASE WHEN c.relkind IN ('v','m') THEN pg_catalog.pg_get_viewdef(c.oid,false)
                ELSE json_build_object('schema',c.nspname,'relation_kind',c.relkind)::text END,
           pg_catalog.obj_description(c.oid,'pg_class'),NULL,
           pg_catalog.pg_get_userbyid(c.relowner),
           CASE c.relkind WHEN 'v' THEN 'VIEW ' WHEN 'm' THEN 'MATERIALIZED VIEW ' ELSE 'TABLE ' END
                || pg_catalog.format('%%I.%%I',c.nspname,c.relname),NULL,NULL
    FROM relations c WHERE c.relkind IN ('r','p','v','m')
    UNION ALL
    SELECT 'column',c.relname || '.' || a.attname,
           json_build_object('datatype',pg_catalog.format_type(a.atttypid,a.atttypmod),
                             'attnotnull',a.attnotnull,
                             'default_expression',pg_catalog.pg_get_expr(d.adbin,d.adrelid,false))::text,
           pg_catalog.col_description(c.oid,a.attnum),c.relname,
           pg_catalog.pg_get_userbyid(c.relowner),
           pg_catalog.format('COLUMN %%I.%%I.%%I',c.nspname,c.relname,a.attname),NULL,NULL
    FROM relations c JOIN pg_catalog.pg_attribute a ON a.attrelid=c.oid
    LEFT JOIN pg_catalog.pg_attrdef d ON d.adrelid=c.oid AND d.adnum=a.attnum
    WHERE c.relkind IN ('r','p','v','m') AND a.attnum>0 AND NOT a.attisdropped
    UNION ALL
    SELECT 'sequence',c.relname,
           json_build_object('datatype',pg_catalog.format_type(s.seqtypid,NULL),
                             'seqstart',s.seqstart,'seqincrement',s.seqincrement,
                             'seqmax',s.seqmax,'seqmin',s.seqmin,'seqcache',s.seqcache,
                             'seqcycle',s.seqcycle)::text,
           pg_catalog.obj_description(c.oid,'pg_class'),t.relname,
           pg_catalog.pg_get_userbyid(c.relowner),
           pg_catalog.format('SEQUENCE %%I.%%I',c.nspname,c.relname),
           CASE WHEN a.attname IS NOT NULL THEN 'column' END,t.relname || '.' || a.attname
    FROM pg_catalog.pg_sequence s JOIN relations c ON c.oid=s.seqrelid
    LEFT JOIN pg_catalog.pg_depend d ON d.classid='pg_catalog.pg_class'::regclass
        AND d.objid=c.oid AND d.objsubid=0 AND d.refclassid='pg_catalog.pg_class'::regclass
        AND d.refobjsubid>0 AND d.deptype IN ('a','i')
    LEFT JOIN relations t ON t.oid=d.refobjid AND t.relkind IN ('r','p')
    LEFT JOIN pg_catalog.pg_attribute a ON a.attrelid=t.oid AND a.attnum=d.refobjsubid AND NOT a.attisdropped
    UNION ALL
    SELECT 'constraint',c.relname || '.' || k.conname,
           pg_catalog.pg_get_constraintdef(k.oid,false),
           pg_catalog.obj_description(k.oid,'pg_constraint'),c.relname,
           pg_catalog.pg_get_userbyid(c.relowner),
           pg_catalog.format('CONSTRAINT %%I ON %%I.%%I',k.conname,c.nspname,c.relname),'table',c.relname
    FROM pg_catalog.pg_constraint k JOIN relations c ON c.oid=k.conrelid
    UNION ALL
    SELECT 'index',c.relname,pg_catalog.pg_get_indexdef(i.indexrelid,0,false),
           pg_catalog.obj_description(c.oid,'pg_class'),t.relname,
           pg_catalog.pg_get_userbyid(c.relowner),pg_catalog.format('INDEX %%I.%%I',c.nspname,c.relname),
           CASE WHEN EXISTS(SELECT 1 FROM pg_catalog.pg_constraint k WHERE k.conindid=c.oid) THEN 'table' END,
           t.relname
    FROM pg_catalog.pg_index i JOIN relations c ON c.oid=i.indexrelid
    JOIN relations t ON t.oid=i.indrelid
    UNION ALL
    SELECT 'trigger',c.relname || '.' || t.tgname,pg_catalog.pg_get_triggerdef(t.oid,false),
           pg_catalog.obj_description(t.oid,'pg_trigger'),c.relname,
           pg_catalog.pg_get_userbyid(c.relowner),
           pg_catalog.format('TRIGGER %%I ON %%I.%%I',t.tgname,c.nspname,c.relname),NULL,NULL
    FROM pg_catalog.pg_trigger t JOIN relations c ON c.oid=t.tgrelid WHERE NOT t.tgisinternal
    UNION ALL
    SELECT 'function',n.nspname || '.' || p.proname || '('
                || replace(pg_catalog.oidvectortypes(p.proargtypes),', ',',') || ')',
           pg_catalog.pg_get_functiondef(p.oid),pg_catalog.obj_description(p.oid,'pg_proc'),NULL,
           pg_catalog.pg_get_userbyid(p.proowner),
           CASE p.prokind WHEN 'p' THEN 'PROCEDURE ' ELSE 'FUNCTION ' END
                || pg_catalog.format('%%I.%%I(%%s)',n.nspname,p.proname,
                                     pg_catalog.pg_get_function_identity_arguments(p.oid)),NULL,NULL
    FROM pg_catalog.pg_proc p JOIN scope n ON n.oid=p.pronamespace WHERE p.prokind IN ('f','p')
    UNION ALL
    SELECT 'policy',c.relname || '.' || p.polname,
           pg_catalog.format('command=%%s; permissive=%%s; roles=%%s; USING (%%s); WITH CHECK (%%s)',
               p.polcmd,p.polpermissive,
               ARRAY(SELECT CASE WHEN role_oid=0 THEN 'PUBLIC'
                                ELSE pg_catalog.pg_get_userbyid(role_oid)::text END
                     FROM unnest(p.polroles) AS role_oid ORDER BY role_oid),
               pg_catalog.pg_get_expr(p.polqual,p.polrelid),pg_catalog.pg_get_expr(p.polwithcheck,p.polrelid)),
           pg_catalog.obj_description(p.oid,'pg_policy'),c.relname,
           pg_catalog.pg_get_userbyid(c.relowner),
           pg_catalog.format('POLICY %%I ON %%I.%%I',p.polname,c.nspname,c.relname),NULL,NULL
    FROM pg_catalog.pg_policy p JOIN relations c ON c.oid=p.polrelid
)
SELECT kind,identity,definition,comment,parent,owner,address,derived_kind,derived_identity
FROM objects ORDER BY kind,identity
"""


@dataclass(frozen=True, slots=True, kw_only=True)
class ApplicationDescriptionObject(ObservedObject):
    """目录提供对象的所有者与已转义原生地址；继承来源与人工文字分别保留。"""

    owner: str
    address: str
    derived_from: tuple[str, str] | None


@dataclass(frozen=True, slots=True)
class ApplicationDescriptionInspection:
    """同一事务中的真实结构、说明覆盖及原生注释差异。"""

    status: str
    version: int | None
    objects: tuple[ApplicationDescriptionObject, ...]
    descriptions: DescriptionCatalog
    difference: DescriptionDifference


@dataclass(frozen=True, slots=True)
class ApplicationDescriptionResult:
    """保留写前观察和回读差异；说明写入不改变结构身份或业务行。"""

    inspection: ApplicationDescriptionInspection
    applied_count: int
    remaining_difference: DescriptionDifference


@cache
def application_descriptions(domain: PostgresDomain) -> DescriptionCatalog:
    """按职责域复用随发行包交付的说明。现场对象与注释由当前事务读取。"""
    selected = [
        (store, resource) for store, resource in DATABASE_DESCRIPTION_RESOURCES.items()
        if resource.application_domain == domain
    ]
    if len(selected) != 1:
        raise ValueError("application_description_owner_not_unique")
    store, resource = selected[0]
    return parse_description_catalog(files(resource.package).joinpath(resource.filename).read_bytes(), store=store)


def _require_catalog_domain(catalog: DescriptionCatalog, domain: str) -> None:
    resource = DATABASE_DESCRIPTION_RESOURCES.get(catalog.store)
    if resource is None or resource.application_domain != domain:
        raise ValueError("application_description_domain_mismatch")


async def _read_objects(
    transaction: PostgresTransaction, domain: str,
) -> tuple[ApplicationDescriptionObject, ...]:
    """单次系统目录读取覆盖目标 schema，原生地址不取自查询参数或说明 identity。"""
    return tuple(
        ApplicationDescriptionObject(
            row["kind"], row["identity"], row["definition"], row["comment"], row["parent"],
            owner=row["owner"], address=row["address"],
            derived_from=None if row["derived_kind"] is None else (row["derived_kind"], row["derived_identity"]),
        )
        for row in await transaction.fetch_all(_DESCRIPTION_QUERY, (domain,))
    )


async def _inspect(
    transaction: PostgresTransaction, *, domain: str, version: int, fingerprint: str,
    storage_generation: str, catalog: DescriptionCatalog,
) -> ApplicationDescriptionInspection:
    """安装与维护使用同一结构、继承和差异判定；只读查询不发布文字。"""
    _require_catalog_domain(catalog, domain)
    # 域来自资源登记；目录格式化使用与安装相同的 search_path，迁移角色不依赖其默认域。
    await transaction.execute(f"SET LOCAL search_path = {domain}, app_ops, pg_catalog")
    marker = await transaction.fetch_one(SCHEMA_REGISTRATIONS + " WHERE domain=%s", (domain,))
    current = (
        marker is not None and (
            marker["schema_version"], marker["schema_fingerprint"], marker["storage_generation"],
        ) == (version, fingerprint, storage_generation)
        and marker["catalog_fingerprint"] is not None
        and marker["catalog_fingerprint"] == await catalog_fingerprint(transaction, domain)
    )
    objects = await _read_objects(transaction, domain)
    descriptions = {item.key: item for item in catalog.objects if item.kind not in {"role", "connection_function"}}
    for item in objects:
        if item.key in descriptions or item.derived_from is None:
            continue
        parent = descriptions.get(item.derived_from)
        if parent is not None:
            prefix = (
                "依附所属字段的序列；编号范围与步长见真实结构。所属字段语义："
                if item.kind == "sequence" else
                "所属表的持久约束或约束索引；精确键列和表达式见真实结构。所属表职责："
            )
            descriptions[item.key] = ObjectDescription(
                item.kind, item.identity, prefix + parent.description, parent.sources,
            )
    resolved = DescriptionCatalog(
        catalog.store, tuple(sorted(descriptions.values(), key=lambda item: item.key)), catalog.digest,
    )
    return ApplicationDescriptionInspection(
        "current" if current else "structure_drift",
        None if marker is None else marker["schema_version"],
        objects, resolved, compare_descriptions(resolved.objects, objects),
    )


async def inspect_application_descriptions(
    database: PostgresDatabase, *, domain: str, version: int, fingerprint: str, catalog: DescriptionCatalog,
) -> ApplicationDescriptionInspection:
    """已发布实例使用独立读身份；app_ops 目录沿用该实例既有读角色的元数据权限。"""
    if database.profile.domain != domain and not (
        domain == "app_ops" and database.profile.purpose == "read_only"
    ):
        raise ValueError("application_description_domain_mismatch")
    async with database.transaction(read_only=True) as transaction:
        return await _inspect(
            transaction, domain=domain, version=version, fingerprint=fingerprint,
            storage_generation=database.profile.storage_generation, catalog=catalog,
        )


async def sync_application_descriptions(
    transaction: PostgresTransaction, *, profile: PostgresProfile, domain: PostgresDomain,
    version: int, fingerprint: str, apply: bool = False, catalog: DescriptionCatalog | None = None,
) -> ApplicationDescriptionResult:
    """原迁移身份在调用方事务内预览或发布所属域；失败由外层事务完整回滚。"""
    if profile.purpose != "migration":
        raise ValueError("application_description_migration_role_required")
    selected = application_descriptions(domain) if catalog is None else catalog
    _require_catalog_domain(selected, domain)
    await transaction.lock("application_descriptions", profile.database_id + ":" + domain)
    identity = await transaction.fetch_one(
        "SELECT instance_id,database_id,storage_generation FROM app_ops.database_identity WHERE singleton=1"
    )
    if identity is None or any(
        identity[key] != getattr(profile, key) for key in ("instance_id", "database_id", "storage_generation")
    ):
        raise ValueError("application_description_database_identity_mismatch")
    inspected = await _inspect(
        transaction, domain=domain, version=version, fingerprint=fingerprint,
        storage_generation=profile.storage_generation, catalog=selected,
    )
    if inspected.status != "current" or not inspected.difference.complete:
        if apply:
            raise ValueError("application_description_structure_or_coverage_incomplete")
        return ApplicationDescriptionResult(inspected, 0, inspected.difference)
    if any(item.owner != profile.user for item in inspected.objects):
        raise ValueError("application_description_object_owner_mismatch")
    if not apply or not inspected.difference.changed:
        return ApplicationDescriptionResult(inspected, 0, inspected.difference)
    targets = {item.key: item for item in inspected.objects}
    statements = ";\n".join(
        f"COMMENT ON {targets[item.key].address} IS {postgres_comment_literal(item.description)}"
        for item in inspected.difference.changed
    )
    # 事务端口传入参数元组，目录标识符与说明文字里的百分号按字面值发送。
    await transaction.execute(statements.replace("%", "%%"))
    reread = await _read_objects(transaction, domain)
    after = compare_descriptions(inspected.descriptions.objects, reread)
    if not after.complete or after.changed:
        raise RuntimeError("application_description_readback_mismatch")
    return ApplicationDescriptionResult(inspected, len(inspected.difference.changed), after)
