"""从实际 PostgreSQL catalog 核对结构，防止只修改表而保留旧版本标记。"""

from __future__ import annotations

import hashlib
import json
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.infrastructure.postgres.connection import PostgresTransaction

SCHEMA_REGISTRATIONS = (
    "SELECT domain,v.schema_version,v.schema_fingerprint,v.storage_generation,c.catalog_fingerprint "
    "FROM app_ops.schema_versions v FULL JOIN app_ops.schema_catalog c USING(domain)"
)

_CATALOG_QUERIES = (
    """SELECT c.relname, c.relkind, c.relpersistence, c.relrowsecurity, c.relforcerowsecurity, a.attnum, a.attname,
        pg_catalog.format_type(a.atttypid,a.atttypmod) AS datatype,
        a.attnotnull,a.attidentity,a.attgenerated,
        cn.nspname AS collation_schema,co.collname AS collation_name,
        co.collprovider AS collation_provider,co.collisdeterministic AS collation_deterministic,
        co.collcollate AS collation_collate,co.collctype AS collation_ctype,
        co.colllocale AS collation_locale,co.collversion AS collation_version,
        pg_catalog.pg_get_expr(d.adbin,d.adrelid,false) AS default_expression
        FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
        JOIN pg_catalog.pg_attribute a ON a.attrelid=c.oid
        LEFT JOIN pg_catalog.pg_attrdef d ON d.adrelid=c.oid AND d.adnum=a.attnum
        LEFT JOIN pg_catalog.pg_collation co ON co.oid=a.attcollation
        LEFT JOIN pg_catalog.pg_namespace cn ON cn.oid=co.collnamespace
        WHERE n.nspname=%s AND c.relkind IN ('r','p','v','m') AND a.attnum>0 AND NOT a.attisdropped
        ORDER BY c.relname,a.attnum""",
    """SELECT c.relname,k.conname,k.contype,k.condeferrable,k.condeferred,k.convalidated,
        pg_catalog.pg_get_constraintdef(k.oid,false) AS definition
        FROM pg_catalog.pg_constraint k JOIN pg_catalog.pg_class c ON c.oid=k.conrelid
        JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname=%s
        ORDER BY c.relname,k.conname""",
    """SELECT c.relname,i.indisvalid,i.indisready,
        pg_catalog.pg_get_indexdef(i.indexrelid,0,false) AS definition
        FROM pg_catalog.pg_index i JOIN pg_catalog.pg_class c ON c.oid=i.indexrelid
        JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname=%s ORDER BY c.relname""",
    """SELECT c.relname,t.tgname,t.tgenabled,pg_catalog.pg_get_triggerdef(t.oid,false) AS definition
        FROM pg_catalog.pg_trigger t JOIN pg_catalog.pg_class c ON c.oid=t.tgrelid
        JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname=%s AND NOT t.tgisinternal ORDER BY c.relname,t.tgname""",
    """SELECT p.proname,pg_catalog.pg_get_function_identity_arguments(p.oid) AS arguments,
        pg_catalog.pg_get_functiondef(p.oid) AS definition
        FROM pg_catalog.pg_proc p JOIN pg_catalog.pg_namespace n ON n.oid=p.pronamespace
        WHERE n.nspname=%s AND p.prokind IN ('f','p') ORDER BY p.proname,arguments""",
    """SELECT c.relname,c.relpersistence,pg_catalog.format_type(s.seqtypid,NULL) AS datatype,
        s.seqstart,s.seqincrement,s.seqmax,s.seqmin,s.seqcache,s.seqcycle
        FROM pg_catalog.pg_sequence s JOIN pg_catalog.pg_class c ON c.oid=s.seqrelid
        JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname=%s ORDER BY c.relname""",
    """SELECT c.relname,p.polname,p.polcmd,p.polpermissive,
        ARRAY(SELECT CASE WHEN role_oid=0 THEN 'public'
                          ELSE pg_catalog.pg_get_userbyid(role_oid)::text END
              FROM unnest(p.polroles) AS role_oid ORDER BY 1) AS roles,
        pg_catalog.pg_get_expr(p.polqual,p.polrelid) AS using_expression,
        pg_catalog.pg_get_expr(p.polwithcheck,p.polrelid) AS check_expression
        FROM pg_catalog.pg_policy p JOIN pg_catalog.pg_class c ON c.oid=p.polrelid
        JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname=%s ORDER BY c.relname,p.polname""",
    """WITH scope AS (
        SELECT oid,nspname,nspowner,nspacl FROM pg_catalog.pg_namespace WHERE nspname=%s
    ), relations AS (
        SELECT c.* FROM pg_catalog.pg_class c JOIN scope n ON n.oid=c.relnamespace
        WHERE c.relkind IN ('r','p','v','m','S')
    ), objects AS (
        SELECT 'schema' AS kind,n.nspname::text AS identity,n.nspowner AS owner,
               coalesce(n.nspacl,pg_catalog.acldefault('n',n.nspowner)) AS acl FROM scope n
        UNION ALL
        SELECT 'relation',c.relname,c.relowner,
               coalesce(c.relacl,pg_catalog.acldefault(
                   CASE WHEN c.relkind='S' THEN 's' ELSE 'r' END::"char",c.relowner))
        FROM relations c
        UNION ALL
        SELECT 'column',pg_catalog.format('%%I.%%I',c.relname,a.attname),c.relowner,a.attacl
        FROM relations c JOIN pg_catalog.pg_attribute a ON a.attrelid=c.oid
        WHERE a.attnum>0 AND NOT a.attisdropped AND cardinality(a.attacl)>0
        UNION ALL
        SELECT 'function',pg_catalog.format('%%I(%%s)',p.proname,
                   pg_catalog.pg_get_function_identity_arguments(p.oid)),p.proowner,
               coalesce(p.proacl,pg_catalog.acldefault('f',p.proowner))
        FROM pg_catalog.pg_proc p JOIN scope n ON n.oid=p.pronamespace WHERE p.prokind IN ('f','p')
    )
    SELECT kind,identity,pg_catalog.pg_get_userbyid(owner) AS owner,
           ARRAY(SELECT pg_catalog.json_build_array(
                     pg_catalog.pg_get_userbyid(a.grantor),
                     CASE WHEN a.grantee=0 THEN 'public' ELSE pg_catalog.pg_get_userbyid(a.grantee)::text END,
                     a.privilege_type,a.is_grantable)::text
                 FROM pg_catalog.aclexplode(acl) a ORDER BY 1) AS privileges
    FROM objects ORDER BY kind,identity""",
)

# 各组在同一语句快照内读取，组序、组内排序与空数组均参与指纹计算。
_CATALOG_SNAPSHOT = "\nUNION ALL\n".join(
    f"SELECT {index} AS section, coalesce(pg_catalog.json_agg(item), '[]'::pg_catalog.json) AS entries "
    f"FROM ({query}) AS item"
    for index, query in enumerate(_CATALOG_QUERIES)
) + "\nORDER BY section"


async def catalog_fingerprint(connection: PostgresTransaction, domain: str) -> str:
    """以结构、序列定义、行访问策略及对象归属授权生成摘要；忽略序列当前值、注释与权限存储顺序。"""
    rows = await connection.fetch_all(_CATALOG_SNAPSHOT, (domain,) * len(_CATALOG_QUERIES))
    records = [row["entries"] for row in rows]
    data = json.dumps(records, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(data).hexdigest()
