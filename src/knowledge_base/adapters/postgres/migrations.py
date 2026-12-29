"""以 ``pg_catalog`` 查询结果驱动知识库唯一建库基线。

本模块不建立连接、不读取环境或 Secret，也不创建数据库角色。调用方必须注入一个以
manifest 登记的迁移角色登录、关闭 autocommit 的新连接；初始化任务预先建立固定角色、角色成员关系和
连接合同锁定的数据库。初始化接纳空业务目录；已有目录必须匹配当前完整身份。
部分对象、额外对象、所有者/授权/RLS/函数身份值不一致均失败关闭。
"""

from __future__ import annotations

import hashlib
import re
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from functools import lru_cache
from importlib.resources.abc import Traversable
from typing import Final, Literal

from agent_contracts.deployment.postgres_catalog import UNMANAGED_DATABASE_OBJECTS_SQL
from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from knowledge_base.adapters.postgres.baseline_functions import baseline_function_rows, read_function_rows
from knowledge_base.adapters.postgres.baseline_resources import (
    PostgresBaselineResourceError,
    load_postgres_baseline_manifest_v2,
    postgres_baseline_resources_v1,
    read_postgres_baseline_bytes_v1,
)
from knowledge_base.adapters.postgres.catalog_identity import (
    CATALOG_IDENTITY_SCHEMA_VERSION,
    EXPECTED_RELATION_DIGESTS,
    POSTGRES_BASELINE_ARTIFACT_VERSION,
)
from knowledge_base.adapters.postgres.contract import POSTGRES_CONNECTION_POLICY_V1
from knowledge_base.adapters.postgres.protocol import PostgresCursorPort, PostgresTransactionConnectionPort
from knowledge_base.domain.governance.deletion import POSTGRES_DELETION_RELATIONS_V1

_BASELINE_MANIFEST = load_postgres_baseline_manifest_v2()
_DATABASE_NAME: Final[str] = POSTGRES_CONNECTION_POLICY_V1.database_name
_POSTGRESQL_MAJOR_VERSION: Final[int] = POSTGRES_CONNECTION_POLICY_V1.server_major_version
_ADVISORY_LOCK_KEY: Final[int] = _BASELINE_MANIFEST.advisory_lock_key
_CATALOG_SCHEMA: Final[str] = _BASELINE_MANIFEST.schemas["catalog"]
_CONTROL_SCHEMA: Final[str] = _BASELINE_MANIFEST.schemas["control"]
_CATALOG_OWNER_ROLE: Final[str] = _BASELINE_MANIFEST.principals["catalog_owner"]
_CONTROL_OWNER_ROLE: Final[str] = _BASELINE_MANIFEST.principals["control_owner"]
_CONTROL_SERVICE_ROLE: Final[str] = _BASELINE_MANIFEST.principals["control_service"]
_IMPORT_BUILD_SERVICE_ROLE: Final[str] = _BASELINE_MANIFEST.principals["import_build_service"]
_MIGRATOR_ROLE: Final[str] = _BASELINE_MANIFEST.principals["migrator"]
_QUERY_READER_ROLE: Final[str] = _BASELINE_MANIFEST.principals["query_reader"]
_BOOTSTRAP_OWNER_ROLE: Final[str] = _BASELINE_MANIFEST.principals["bootstrap_owner"]
_SYNTHETIC_DEFAULT_ACL_GRANTOR: Final[str] = "<SYNTHETIC>"
_ROLE_ROWS: Final[tuple[str, ...]] = _BASELINE_MANIFEST.role_rows
_BOOTSTRAP_ROLE_ROWS: Final[tuple[str, ...]] = _BASELINE_MANIFEST.bootstrap_role_rows
_ENVIRONMENT_ROWS: Final[tuple[str, ...]] = tuple(
    sorted(
        (
            *_BASELINE_MANIFEST.environment_rows,
            f"server_major_version|{_POSTGRESQL_MAJOR_VERSION}",
        )
    )
)
_ROLE_MEMBERSHIPS: Final[tuple[str, ...]] = _BASELINE_MANIFEST.role_memberships
_BOOTSTRAP_DEFAULT_PRIVILEGES: Final[tuple[str, ...]] = (
    f"{_CATALOG_OWNER_ROLE}|<GLOBAL>|FUNCTION|PUBLIC|EXECUTE|0|{_CATALOG_OWNER_ROLE}",
    f"{_CONTROL_OWNER_ROLE}|<GLOBAL>|FUNCTION|PUBLIC|EXECUTE|0|{_CONTROL_OWNER_ROLE}",
)

_VIEWS: Final[tuple[tuple[str, str], ...]] = tuple(
    (row.split("|", 1)[0].split(".")[0], row.split("|", 1)[0].split(".")[1])
    for row in sorted(EXPECTED_RELATION_DIGESTS["views"])
)
_QUERY_FUNCTIONS: Final[frozenset[str]] = _BASELINE_MANIFEST.function_grants["query_reader"]
_SYSTEM_FUNCTION_GRANTS: Final[tuple[tuple[str, str], ...]] = _BASELINE_MANIFEST.system_function_grants
_COLUMN_REFERENCES: Final[Mapping[str, Mapping[str, tuple[str, ...]]]] = _BASELINE_MANIFEST.column_references
_COLUMN_SELECTS: Final[Mapping[str, Mapping[str, tuple[str, ...]]]] = _BASELINE_MANIFEST.column_selects


@dataclass(frozen=True, slots=True)
class MigrationIdentity:
    """冻结迁移文件的独立制品身份。"""

    artifact_version: str
    filename: str
    sha256: str


@dataclass(frozen=True, slots=True)
class CatalogSnapshot:
    """可稳定比较且不包含任何业务行或凭据的数据库目录快照。

    ``tables`` 每项同时编码表所有者、RLS 标志及列/约束/索引摘要；``functions`` 每项同时编码
    参数身份、返回类型、所有者、语言、安全属性、空 search_path 与函数体摘要。这样比较不会只停留
    在对象名称层面。
    """

    database: str
    roles: tuple[str, ...]
    schemas: tuple[str, ...]
    tables: tuple[str, ...]
    functions: tuple[str, ...]
    views: tuple[str, ...]
    grants: tuple[str, ...]
    default_privileges: tuple[str, ...]
    rls: tuple[str, ...]
    role_memberships: tuple[str, ...] = ()
    current_user: str = ""
    database_owner: str = ""
    bootstrap_roles: tuple[str, ...] = ()
    environment: tuple[str, ...] = ()
    types: tuple[str, ...] = ()
    unmanaged_objects: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class CatalogDifference:
    """冻结目录与实际目录之间的稳定差异。"""

    missing: tuple[str, ...]
    unexpected: tuple[str, ...]
    mismatched: tuple[str, ...]

    @property
    def is_empty(self) -> bool:
        """判断冻结目录与实际目录是否不存在任何差异。

        返回:
            bool: 缺失、额外和不匹配集合均为空时返回 ``True``。
        """

        return not (self.missing or self.unexpected or self.mismatched)


@dataclass(frozen=True, slots=True)
class MigrationResult:
    """一次迁移判定结果。"""

    status: Literal["applied", "no_op"]
    identity: MigrationIdentity
    before: CatalogSnapshot
    after: CatalogSnapshot


class PostgresMigrationError(RuntimeError):
    """PostgreSQL 迁移连接或执行前置条件不成立。"""


class PostgresCatalogMismatchError(PostgresMigrationError):
    """现有业务目录不属于本次允许的完整对象集合。"""

    def __init__(self, difference: CatalogDifference) -> None:
        """保留可供调用方审计的结构化目录差异。

        参数:
            difference（CatalogDifference）表示冻结目录与实际目录的精确比较结果。
        """

        super().__init__("知识库结构与本次允许的已登记目录不兼容")
        self.difference = difference


def migration_files() -> tuple[Traversable, ...]:
    """返回 manifest 登记的唯一有序基线分片，不发现或加载历史迁移目录。"""

    try:
        return postgres_baseline_resources_v1(_BASELINE_MANIFEST)
    except PostgresBaselineResourceError as error:
        raise PostgresMigrationError(str(error)) from error


def _load_migration() -> tuple[MigrationIdentity, str]:
    """一次读取全部分片，按 manifest 原序无插入拼接并确定逻辑 baseline.sql 身份。"""

    try:
        payload, _resources = read_postgres_baseline_bytes_v1(_BASELINE_MANIFEST)
    except PostgresBaselineResourceError as error:
        raise PostgresMigrationError(str(error)) from error
    try:
        sql = payload.decode("utf-8")
    except UnicodeDecodeError as error:
        raise PostgresMigrationError("知识库建库基线不是严格 UTF-8") from error
    return MigrationIdentity(
        POSTGRES_BASELINE_ARTIFACT_VERSION,
        _BASELINE_MANIFEST.artifact_name,
        hashlib.sha256(payload).hexdigest(),
    ), sql


def locked_migration_identity() -> MigrationIdentity:
    """计算唯一建库基线的内容身份。

    返回:
        MigrationIdentity: 包含制品版本、文件名和 SHA-256 的迁移身份。
    """

    identity, _sql = _load_migration()
    return identity


def locked_catalog_snapshot() -> CatalogSnapshot:
    """从唯一 DDL 的函数定义与关系结构摘要构造完整预期目录身份。

    返回:
        CatalogSnapshot: 不含业务数据或凭据的冻结 PostgreSQL 目录快照。
    """

    _identity, sql = _load_migration()
    return _locked_catalog_snapshot(sql)


def locked_catalog_identity_digest() -> bytes:
    """读取当前 DDL 与完整预期目录的联合身份，不访问数据库或镜像环境。

    返回:
        bytes: 绑定本次读取的 DDL 与预期目录的 SHA-256 原始字节。
    """

    identity, sql = _load_migration()
    return _catalog_snapshot_identity_digest(_locked_catalog_snapshot(sql), identity=identity)


def read_catalog_snapshot(connection: PostgresTransactionConnectionPort) -> CatalogSnapshot:
    """只从 PostgreSQL 系统目录读取冻结对象的结构化快照。

    参数:
        connection（PostgresTransactionConnectionPort）表示已连接目标数据库的同步目录读取连接。

    返回:
        CatalogSnapshot: 含环境、对象结构和有效授权身份的稳定快照。
    """

    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT pg_catalog.current_database(), CURRENT_USER, owner.rolname,
                   pg_catalog.current_setting('server_version_num'),
                   pg_catalog.current_setting('data_checksums'),
                   pg_catalog.pg_encoding_to_char(database.encoding),
                   database.datcollate,
                   database.datctype,
                   pg_catalog.current_setting('TimeZone'),
                   pg_catalog.current_setting('wal_init_zero'),
                   pg_catalog.current_setting('wal_recycle')
            FROM pg_catalog.pg_database AS database
            JOIN pg_catalog.pg_roles AS owner ON owner.oid = database.datdba
            WHERE database.datname = pg_catalog.current_database()
            """
        )
        database_row = _one(cursor, "database_identity")
        environment = tuple(
            sorted(
                (
                    f"server_major_version|{int(str(database_row[3])) // 10_000}",
                    f"data_checksums|{database_row[4]}",
                    f"database_encoding|{database_row[5]}",
                    f"database_collate|{database_row[6]}",
                    f"database_ctype|{database_row[7]}",
                    f"timezone|{database_row[8]}",
                    f"wal_init_zero|{database_row[9]}",
                    f"wal_recycle|{database_row[10]}",
                )
            )
        )
        roles = _read_rows(
            cursor,
            """
            SELECT role.rolname, role.rolcanlogin::integer, role.rolreplication::integer,
                   role.rolbypassrls::integer, role.rolsuper::integer, role.rolcreatedb::integer,
                   role.rolcreaterole::integer, role.rolinherit::integer
            FROM pg_catalog.pg_roles AS role
            WHERE role.rolname ~ '^kb_'
            ORDER BY role.rolname
            """,
            (),
        )
        bootstrap_roles = _read_rows(
            cursor,
            """
            SELECT role.rolname, role.rolcanlogin::integer,
                   role.rolreplication::integer, role.rolbypassrls::integer,
                   role.rolsuper::integer, role.rolcreatedb::integer,
                   role.rolcreaterole::integer, role.rolinherit::integer
            FROM pg_catalog.pg_roles AS role
            WHERE role.rolname !~ '^kb_'
              AND role.rolname !~ '^pg_'
            ORDER BY role.rolname
            """,
            (),
        )
        memberships = _read_rows(
            cursor,
            """
            SELECT granted.rolname, member.rolname, membership.admin_option::integer,
                   membership.inherit_option::integer, membership.set_option::integer,
                   COALESCE(
                       grantor.rolname,
                       'OID:' || membership.grantor::text
                   )
            FROM pg_catalog.pg_auth_members AS membership
            JOIN pg_catalog.pg_roles AS granted ON granted.oid = membership.roleid
            JOIN pg_catalog.pg_roles AS member ON member.oid = membership.member
            LEFT JOIN pg_catalog.pg_roles AS grantor ON grantor.oid = membership.grantor
            WHERE granted.rolname ~ '^kb_' OR member.rolname ~ '^kb_'
            ORDER BY granted.rolname, member.rolname, grantor.rolname
            """,
            (),
        )
        schemas = _read_rows(
            cursor,
            """
            SELECT namespace.nspname, owner.rolname
            FROM pg_catalog.pg_namespace AS namespace
            JOIN pg_catalog.pg_roles AS owner ON owner.oid = namespace.nspowner
            WHERE namespace.nspname <> 'information_schema'
              AND namespace.nspname !~ '^pg_'
            ORDER BY namespace.nspname
            """,
            (),
        )
        unmanaged_objects = _read_rows(cursor, UNMANAGED_DATABASE_OBJECTS_SQL, ())
        tables = _read_table_rows(cursor)
        try:
            functions = read_function_rows(cursor)
        except PostgresBaselineResourceError as error:
            raise PostgresMigrationError(str(error)) from error
        views = _read_view_rows(cursor)
        types = _read_rows(
            cursor,
            """
            SELECT namespace.nspname, type_row.typname, type_row.typtype,
                   owner.rolname
            FROM pg_catalog.pg_type AS type_row
            JOIN pg_catalog.pg_namespace AS namespace
              ON namespace.oid = type_row.typnamespace
            JOIN pg_catalog.pg_roles AS owner ON owner.oid = type_row.typowner
            WHERE namespace.nspname <> 'information_schema'
              AND namespace.nspname !~ '^pg_'
              AND type_row.typtype IN ('d', 'e', 'r', 'm')
            ORDER BY namespace.nspname, type_row.typname
            """,
            (),
        )
        grants = _read_grant_rows(cursor)
        default_privileges = _read_default_privilege_rows(cursor)
        cursor.execute(
            """
            SELECT namespace.nspname || '.' || relation.relname,
                   policy.polname,
                   CASE WHEN policy.polpermissive THEN 'PERMISSIVE' ELSE 'RESTRICTIVE' END,
                   CASE policy.polcmd WHEN '*' THEN 'ALL' WHEN 'r' THEN 'SELECT' WHEN 'a' THEN 'INSERT'
                                      WHEN 'w' THEN 'UPDATE' WHEN 'd' THEN 'DELETE' END,
                   COALESCE((
                       SELECT pg_catalog.string_agg(
                           CASE
                               WHEN policy_role.role_oid = 0 THEN 'PUBLIC'
                               ELSE COALESCE(
                                   role.rolname,
                                   'OID:' || policy_role.role_oid::text
                               )
                           END,
                           ',' ORDER BY CASE
                               WHEN policy_role.role_oid = 0 THEN 'PUBLIC'
                               ELSE COALESCE(
                                   role.rolname,
                                   'OID:' || policy_role.role_oid::text
                               )
                           END
                       )
                       FROM pg_catalog.unnest(policy.polroles) AS policy_role(role_oid)
                       LEFT JOIN pg_catalog.pg_roles AS role ON role.oid = policy_role.role_oid
                   ), ''),
                   COALESCE(pg_catalog.pg_get_expr(policy.polqual, policy.polrelid), ''),
                   COALESCE(pg_catalog.pg_get_expr(policy.polwithcheck, policy.polrelid), '')
            FROM pg_catalog.pg_policy AS policy
            JOIN pg_catalog.pg_class AS relation ON relation.oid = policy.polrelid
            JOIN pg_catalog.pg_namespace AS namespace ON namespace.oid = relation.relnamespace
            WHERE namespace.nspname <> 'information_schema'
              AND namespace.nspname !~ '^pg_'
            ORDER BY namespace.nspname, relation.relname, policy.polname
            """,
            (),
        )
        rls = tuple(
            f"{'|'.join(str(value) for value in row[:4])}|sha256:{_structure_digest(row[4:])}"
            for row in cursor.fetchall()
        )
    return CatalogSnapshot(
        database=str(database_row[0]),
        current_user=str(database_row[1]),
        database_owner=str(database_row[2]),
        roles=roles,
        bootstrap_roles=bootstrap_roles,
        environment=environment,
        role_memberships=memberships,
        schemas=schemas,
        tables=tables,
        functions=functions,
        views=views,
        grants=grants,
        default_privileges=default_privileges,
        rls=rls,
        types=types,
        unmanaged_objects=unmanaged_objects,
    )


def compare_catalog_snapshot(expected: CatalogSnapshot, actual: CatalogSnapshot) -> CatalogDifference:
    """比较稳定快照；结构摘要附在对象行尾时按冻结前缀核对。

    参数:
        expected（CatalogSnapshot）表示由锁定蓝图构造的预期目录快照。
        actual（CatalogSnapshot）表示从目标数据库读取的实际目录快照。

    返回:
        CatalogDifference: 分类排序后的缺失、额外及身份不匹配集合。
    """

    missing: list[str] = []
    unexpected: list[str] = []
    mismatched: list[str] = []
    for field_name, expected_value, actual_value in (
        ("database", expected.database, actual.database),
        ("current_user", expected.current_user, actual.current_user),
        ("database_owner", expected.database_owner, actual.database_owner),
    ):
        if expected_value != actual_value:
            mismatched.append(f"{field_name}:{actual_value}")
    for field_name, expected_rows, actual_rows in (
        ("roles", expected.roles, actual.roles),
        ("bootstrap_roles", expected.bootstrap_roles, actual.bootstrap_roles),
        ("environment", expected.environment, actual.environment),
        ("role_memberships", expected.role_memberships, actual.role_memberships),
        ("schemas", expected.schemas, actual.schemas),
        ("tables", expected.tables, actual.tables),
        ("functions", expected.functions, actual.functions),
        ("views", expected.views, actual.views),
        ("grants", expected.grants, actual.grants),
        ("default_privileges", expected.default_privileges, actual.default_privileges),
        ("rls", expected.rls, actual.rls),
        ("types", expected.types, actual.types),
        ("unmanaged_objects", expected.unmanaged_objects, actual.unmanaged_objects),
    ):
        _compare_rows(field_name, expected_rows, actual_rows, missing, unexpected, mismatched)
    return CatalogDifference(tuple(sorted(missing)), tuple(sorted(unexpected)), tuple(sorted(mismatched)))


def migration_result_identity_digest(result: MigrationResult) -> bytes:
    """复用同一次迁移已加载的制品身份，为最终目录形成对外摘要。

    参数:
        result（MigrationResult）表示已完成完整目录复核的迁移结果。

    返回:
        bytes: 绑定迁移身份与最终目录快照的 SHA-256 原始字节。
    """

    return _catalog_snapshot_identity_digest(
        result.after,
        identity=result.identity,
    )


def _catalog_snapshot_identity_digest(
    snapshot: CatalogSnapshot,
    *,
    identity: MigrationIdentity,
) -> bytes:
    """把指定迁移制品与完整目录快照绑定为固定摘要。"""

    document: dict[str, object] = {
        "catalog_identity_schema_version": CATALOG_IDENTITY_SCHEMA_VERSION,
        "migration": {
            "version": identity.artifact_version,
            "filename": identity.filename,
            "ddl_sha256": "sha256:" + identity.sha256,
        },
        "snapshot": _catalog_snapshot_document(snapshot),
    }
    return hashlib.sha256(canonical_json_bytes_v1(document)).digest()


def _catalog_snapshot_document(snapshot: CatalogSnapshot) -> dict[str, object]:
    """完整目录共用一个规范投影；系统目录行是集合，返回顺序不改变身份。"""
    return {key: sorted(value) if isinstance(value, tuple) else value for key, value in asdict(snapshot).items()}


def apply_catalog_schema(
    connection: PostgresTransactionConnectionPort, *, allow_initial: bool = True,
) -> MigrationResult:
    """在同一事务锁下安装空业务目录或核对当前完整目录身份，拒绝已有结构漂移。

    参数:
        connection（PostgresTransactionConnectionPort）表示关闭自动提交并以锁定迁移角色建立的同步连接。
        allow_initial（bool）表示是否允许在空业务目录安装当前基线。

    返回:
        MigrationResult: 标明空库安装或当前目录无须变更，并保留前后目录身份。

    异常:
        PostgresMigrationError: 连接不是关闭 autocommit 的 manifest 迁移角色/锁定数据库，或执行后
            无法得到冻结身份时抛出。
        PostgresCatalogMismatchError: 业务目录部分存在、含额外对象或任一安全身份值不一致时抛出。
    """

    if connection.autocommit:
        raise PostgresMigrationError("数据库迁移连接必须关闭 autocommit")
    identity, sql = _load_migration()
    expected = _locked_catalog_snapshot(sql)
    with connection.transaction():
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_catalog.pg_advisory_xact_lock(%s)", (_ADVISORY_LOCK_KEY,))
            _assert_expected_postgresql_version(cursor)
        before = read_catalog_snapshot(connection)
        _assert_bootstrap_identity(before)
        difference = compare_catalog_snapshot(expected, before)
        if difference.is_empty:
            return MigrationResult(status="no_op", identity=identity, before=before, after=before)
        if not allow_initial or not is_bootstrap_catalog(before, expected=expected):
            raise PostgresCatalogMismatchError(difference)
        with connection.cursor() as cursor:
            cursor.execute(sql)
        after = read_catalog_snapshot(connection)
        final_difference = compare_catalog_snapshot(expected, after)
        if not final_difference.is_empty:
            raise PostgresCatalogMismatchError(final_difference)
        return MigrationResult(status="applied", identity=identity, before=before, after=after)


def _assert_expected_postgresql_version(cursor: PostgresCursorPort) -> None:
    """在持有迁移锁时核对目录读取所需的 PostgreSQL 主版本。"""

    cursor.execute("SELECT pg_catalog.current_setting('server_version_num')::integer")
    version_row = _one(cursor, "server_version_num")
    if not POSTGRES_CONNECTION_POLICY_V1.supports_server_version(version_row[0]):
        raise PostgresMigrationError(f"PostgreSQL 目录读取需要 {_POSTGRESQL_MAJOR_VERSION} 主版本")


@lru_cache(maxsize=1)
def _locked_catalog_snapshot(sql: str) -> CatalogSnapshot:
    """同一 DDL 只解析一次函数；关系结构使用独立登记的目录摘要。"""

    try:
        functions = baseline_function_rows(sql, {
            _CATALOG_SCHEMA: _CATALOG_OWNER_ROLE,
            _CONTROL_SCHEMA: _CONTROL_OWNER_ROLE,
        })
    except PostgresBaselineResourceError as error:
        raise PostgresMigrationError(str(error)) from error

    def rows(field_name: str) -> tuple[str, ...]:
        return tuple(
            _logical_identity_row(field_name, prefix)
            for prefix in sorted(EXPECTED_RELATION_DIGESTS[field_name])
        )

    return CatalogSnapshot(
        database=_DATABASE_NAME,
        current_user=_MIGRATOR_ROLE,
        database_owner=_CONTROL_OWNER_ROLE,
        roles=_ROLE_ROWS,
        bootstrap_roles=_BOOTSTRAP_ROLE_ROWS,
        environment=_ENVIRONMENT_ROWS,
        role_memberships=_ROLE_MEMBERSHIPS,
        schemas=(
            f"{_CATALOG_SCHEMA}|{_CATALOG_OWNER_ROLE}",
            f"{_CONTROL_SCHEMA}|{_CONTROL_OWNER_ROLE}",
            "public|pg_database_owner",
        ),
        tables=rows("tables"),
        functions=functions,
        views=rows("views"),
        grants=_expected_grants(functions),
        default_privileges=_expected_default_privileges(),
        rls=rows("rls"),
        types=(),
    )


def _assert_bootstrap_identity(actual: CatalogSnapshot) -> None:
    """校验初始化任务建立的数据库、角色和会话身份。"""

    expected: dict[str, object] = {
        "database": _DATABASE_NAME,
        "current_user": _MIGRATOR_ROLE,
        "database_owner": _CONTROL_OWNER_ROLE,
        "roles": _ROLE_ROWS,
        "bootstrap_roles": _BOOTSTRAP_ROLE_ROWS,
        "environment": _ENVIRONMENT_ROWS,
        "role_memberships": _ROLE_MEMBERSHIPS,
    }
    bad = [field_name for field_name, value in expected.items() if value != getattr(actual, field_name)]
    if bad:
        raise PostgresMigrationError("PostgreSQL 初始化身份不一致: " + ",".join(sorted(bad)))


def is_bootstrap_catalog(snapshot: CatalogSnapshot, *, expected: CatalogSnapshot) -> bool:
    """核对尚未安装业务基线的完整引导身份，包含 public schema、角色及授权。"""

    bootstrap_grants = tuple(
        row for row in expected.grants if "|DATABASE|" in row or "|FUNCTION|pg_catalog." in row
    )
    bootstrap = replace(
        expected,
        schemas=("public|pg_database_owner",),
        tables=(),
        functions=(),
        views=(),
        grants=bootstrap_grants,
        default_privileges=_BOOTSTRAP_DEFAULT_PRIVILEGES,
        rls=(),
        types=(),
        unmanaged_objects=(),
    )
    return compare_catalog_snapshot(bootstrap, snapshot).is_empty


def _read_table_rows(cursor: PostgresCursorPort) -> tuple[str, ...]:
    """查询业务关系的 DDL 身份、附属对象和布局属性并形成稳定摘要。

    ``pg_attver`` 是按 WAL 位置分配的内部列版本，不属于逻辑结构；其余列选项均参与摘要。
    """

    cursor.execute(
        """
        SELECT namespace.nspname, relation.relname, owner.rolname,
               relation.relrowsecurity::integer, relation.relforcerowsecurity::integer,
               relation.relkind, relation.relpersistence, relation.relreplident,
               relation.relispartition::integer,
               COALESCE(access_method.amname, ''),
               COALESCE(tablespace.spcname, ''),
               COALESCE((
                   SELECT pg_catalog.string_agg(option_value, ',' ORDER BY option_value)
                   FROM pg_catalog.unnest(relation.reloptions) AS option_row(option_value)
               ), ''),
               COALESCE(pg_catalog.pg_get_partkeydef(relation.oid), ''),
               COALESCE(pg_catalog.pg_get_expr(relation.relpartbound, relation.oid), ''),
               COALESCE((
                   SELECT pg_catalog.jsonb_agg(
                       pg_catalog.jsonb_build_array(
                           attribute.attnum,
                           attribute.attname,
                           attribute.attisdropped,
                           COALESCE(
                               pg_catalog.format_type(attribute.atttypid, attribute.atttypmod),
                               ''
                           ),
                           attribute.attnotnull,
                           attribute.attidentity,
                           attribute.attgenerated,
                           attribute.attcompression,
                           attribute.attstorage,
                           attribute.attndims,
                           attribute.attstattarget,
                           attribute.attislocal,
                           attribute.attinhcount,
                           COALESCE(collation_namespace.nspname, ''),
                           COALESCE(collation_row.collname, ''),
                           COALESCE(
                               pg_catalog.pg_get_expr(default_value.adbin, default_value.adrelid),
                               ''
                           ),
                           COALESCE((
                               SELECT pg_catalog.string_agg(option_value, ',' ORDER BY option_value)
                               FROM pg_catalog.unnest(attribute.attoptions) AS option_row(option_value)
                               WHERE pg_catalog.split_part(option_value, '=', 1) <> 'pg_attver'
                           ), '')
                       ) ORDER BY attribute.attnum
                   )::text
                   FROM pg_catalog.pg_attribute AS attribute
                   LEFT JOIN pg_catalog.pg_attrdef AS default_value
                     ON default_value.adrelid = attribute.attrelid
                    AND default_value.adnum = attribute.attnum
                   LEFT JOIN pg_catalog.pg_collation AS collation_row
                     ON collation_row.oid = attribute.attcollation
                    AND attribute.attcollation <> 0
                   LEFT JOIN pg_catalog.pg_namespace AS collation_namespace
                     ON collation_namespace.oid = collation_row.collnamespace
                   WHERE attribute.attrelid = relation.oid
                     AND attribute.attnum > 0
               ), '[]') AS columns,
               COALESCE((
                   SELECT pg_catalog.jsonb_agg(
                       pg_catalog.jsonb_build_array(
                           constraint_row.conname,
                           constraint_row.contype,
                           constraint_row.condeferrable,
                           constraint_row.condeferred,
                           constraint_row.conenforced,
                           constraint_row.convalidated,
                           constraint_row.conislocal,
                           constraint_row.coninhcount,
                           constraint_row.connoinherit,
                           constraint_row.conperiod,
                           pg_catalog.pg_get_constraintdef(constraint_row.oid, true)
                       ) ORDER BY constraint_row.conname, constraint_row.oid
                   )::text
                   FROM pg_catalog.pg_constraint AS constraint_row
                   WHERE constraint_row.conrelid = relation.oid
               ), '[]') AS constraints,
               COALESCE((
                   SELECT pg_catalog.jsonb_agg(
                       pg_catalog.jsonb_build_array(
                           index_row.relname,
                           index_owner.rolname,
                           index_row.relpersistence,
                           index_identity.indisunique,
                           index_identity.indnullsnotdistinct,
                           index_identity.indisprimary,
                           index_identity.indisexclusion,
                           index_identity.indimmediate,
                           index_identity.indisvalid,
                           index_identity.indisready,
                           index_identity.indislive,
                           index_identity.indisreplident,
                           index_access_method.amname,
                           COALESCE(index_tablespace.spcname, ''),
                           COALESCE((
                               SELECT pg_catalog.string_agg(option_value, ',' ORDER BY option_value)
                               FROM pg_catalog.unnest(index_row.reloptions) AS option_row(option_value)
                           ), ''),
                           pg_catalog.pg_get_indexdef(index_row.oid)
                       ) ORDER BY index_row.relname
                   )::text
                   FROM pg_catalog.pg_index AS index_identity
                   JOIN pg_catalog.pg_class AS index_row ON index_row.oid = index_identity.indexrelid
                   JOIN pg_catalog.pg_roles AS index_owner ON index_owner.oid = index_row.relowner
                   JOIN pg_catalog.pg_am AS index_access_method ON index_access_method.oid = index_row.relam
                   LEFT JOIN pg_catalog.pg_tablespace AS index_tablespace
                     ON index_tablespace.oid = index_row.reltablespace
                   WHERE index_identity.indrelid = relation.oid
               ), '[]') AS indexes,
               COALESCE((
                   SELECT pg_catalog.jsonb_agg(
                       pg_catalog.jsonb_build_array(
                           trigger_row.tgname,
                           trigger_row.tgenabled,
                           trigger_row.tgtype,
                           trigger_row.tgdeferrable,
                           trigger_row.tginitdeferred,
                           pg_catalog.pg_get_triggerdef(trigger_row.oid, true)
                       ) ORDER BY trigger_row.tgname
                   )::text
                   FROM pg_catalog.pg_trigger AS trigger_row
                   WHERE trigger_row.tgrelid = relation.oid
                     AND NOT trigger_row.tgisinternal
               ), '[]') AS triggers,
               COALESCE((
                   SELECT pg_catalog.jsonb_agg(
                       pg_catalog.jsonb_build_array(
                           rule_row.rulename,
                           rule_row.ev_type,
                           rule_row.ev_enabled,
                           rule_row.is_instead,
                           pg_catalog.pg_get_ruledef(rule_row.oid, true)
                       ) ORDER BY rule_row.rulename
                   )::text
                   FROM pg_catalog.pg_rewrite AS rule_row
                   WHERE rule_row.ev_class = relation.oid
                     AND rule_row.rulename <> '_RETURN'
               ), '[]') AS rules,
               COALESCE((
                   SELECT pg_catalog.jsonb_agg(
                       pg_catalog.jsonb_build_array(
                           parent_namespace.nspname,
                           parent.relname,
                           inheritance.inhseqno
                       ) ORDER BY inheritance.inhseqno
                   )::text
                   FROM pg_catalog.pg_inherits AS inheritance
                   JOIN pg_catalog.pg_class AS parent ON parent.oid = inheritance.inhparent
                   JOIN pg_catalog.pg_namespace AS parent_namespace
                     ON parent_namespace.oid = parent.relnamespace
                   WHERE inheritance.inhrelid = relation.oid
               ), '[]') AS parents
        FROM pg_catalog.pg_class AS relation
        JOIN pg_catalog.pg_namespace AS namespace ON namespace.oid = relation.relnamespace
        JOIN pg_catalog.pg_roles AS owner ON owner.oid = relation.relowner
        LEFT JOIN pg_catalog.pg_am AS access_method ON access_method.oid = relation.relam
        LEFT JOIN pg_catalog.pg_tablespace AS tablespace ON tablespace.oid = relation.reltablespace
        WHERE namespace.nspname <> 'information_schema'
          AND namespace.nspname !~ '^pg_'
          AND relation.relkind IN ('r', 'p', 'f', 'S', 'c')
        ORDER BY namespace.nspname, relation.relname
        """,
        (),
    )
    rows: list[str] = []
    for raw in cursor.fetchall():
        prefix = "|".join(str(value) for value in raw[:5])
        rows.append(f"{prefix}|sha256:{_structure_digest(raw[5:])}")
    return tuple(rows)


def _read_view_rows(cursor: PostgresCursorPort) -> tuple[str, ...]:
    """查询业务视图的安全选项、持久性与定义摘要。"""

    cursor.execute(
        """
        SELECT namespace.nspname, relation.relname, owner.rolname,
               CASE WHEN 'security_barrier=true' = ANY (relation.reloptions)
                    THEN 'security_barrier=true' ELSE 'security_barrier=false' END,
               relation.relkind,
               relation.relpersistence,
               COALESCE((
                   SELECT pg_catalog.string_agg(option_value, ',' ORDER BY option_value)
                   FROM pg_catalog.unnest(relation.reloptions) AS option_row(option_value)
               ), ''),
               pg_catalog.pg_get_viewdef(relation.oid, true)
        FROM pg_catalog.pg_class AS relation
        JOIN pg_catalog.pg_namespace AS namespace ON namespace.oid = relation.relnamespace
        JOIN pg_catalog.pg_roles AS owner ON owner.oid = relation.relowner
        WHERE namespace.nspname <> 'information_schema'
          AND namespace.nspname !~ '^pg_'
          AND relation.relkind IN ('v', 'm')
        ORDER BY namespace.nspname, relation.relname
        """,
        (),
    )
    rows: list[str] = []
    for raw in cursor.fetchall():
        prefix = f"{raw[0]}.{raw[1]}|{raw[2]}|{raw[3]}"
        rows.append(f"{prefix}|sha256:{_structure_digest(raw[4:])}")
    return tuple(rows)


def _read_grant_rows(cursor: PostgresCursorPort) -> tuple[str, ...]:
    """展开全部非 owner ACL；未登记角色或 PUBLIC 扩权必须进入快照。"""

    cursor.execute(
        """
        WITH acl_rows AS (
            SELECT CASE
                       WHEN privilege.grantee = 0 THEN 'PUBLIC'
                       ELSE COALESCE(
                           grantee_role.rolname,
                           'OID:' || privilege.grantee::text
                       )
                   END AS grantee,
                   'DATABASE'::text AS object_kind,
                   database.datname AS object_identity, privilege.privilege_type,
                   privilege.is_grantable::integer, privilege.grantor AS grantor_oid
            FROM pg_catalog.pg_database AS database
            CROSS JOIN LATERAL pg_catalog.aclexplode(
                COALESCE(database.datacl, pg_catalog.acldefault('d', database.datdba))
            ) AS privilege
            LEFT JOIN pg_catalog.pg_roles AS grantee_role ON grantee_role.oid = privilege.grantee
            WHERE database.datname = pg_catalog.current_database()
              AND privilege.grantee <> database.datdba
            UNION ALL
            SELECT CASE
                       WHEN privilege.grantee = 0 THEN 'PUBLIC'
                       ELSE COALESCE(
                           grantee_role.rolname,
                           'OID:' || privilege.grantee::text
                       )
                   END,
                   'SCHEMA', namespace.nspname,
                   privilege.privilege_type, privilege.is_grantable::integer,
                   privilege.grantor
            FROM pg_catalog.pg_namespace AS namespace
            CROSS JOIN LATERAL pg_catalog.aclexplode(
                COALESCE(namespace.nspacl, pg_catalog.acldefault('n', namespace.nspowner))
            ) AS privilege
            LEFT JOIN pg_catalog.pg_roles AS grantee_role ON grantee_role.oid = privilege.grantee
            WHERE namespace.nspname <> 'information_schema'
              AND namespace.nspname !~ '^pg_'
              AND privilege.grantee <> namespace.nspowner
            UNION ALL
            SELECT CASE
                       WHEN privilege.grantee = 0 THEN 'PUBLIC'
                       ELSE COALESCE(
                           grantee_role.rolname,
                           'OID:' || privilege.grantee::text
                       )
                   END,
                   CASE WHEN relation.relkind IN ('v', 'm') THEN 'VIEW' ELSE 'TABLE' END,
                   namespace.nspname || '.' || relation.relname, privilege.privilege_type,
                   privilege.is_grantable::integer, privilege.grantor
            FROM pg_catalog.pg_class AS relation
            JOIN pg_catalog.pg_namespace AS namespace ON namespace.oid = relation.relnamespace
            CROSS JOIN LATERAL pg_catalog.aclexplode(
                COALESCE(
                    relation.relacl,
                    pg_catalog.acldefault(
                        CASE relation.relkind
                            WHEN 'S' THEN 's'::"char"
                            WHEN 'c' THEN 'T'::"char"
                            ELSE 'r'::"char"
                        END,
                        relation.relowner
                    )
                )
            ) AS privilege
            LEFT JOIN pg_catalog.pg_roles AS grantee_role ON grantee_role.oid = privilege.grantee
            WHERE namespace.nspname <> 'information_schema'
              AND namespace.nspname !~ '^pg_'
              AND relation.relkind IN ('r', 'p', 'f', 'S', 'v', 'm', 'c')
              AND privilege.grantee <> relation.relowner
            UNION ALL
            SELECT CASE
                       WHEN privilege.grantee = 0 THEN 'PUBLIC'
                       ELSE COALESCE(
                           grantee_role.rolname,
                           'OID:' || privilege.grantee::text
                       )
                   END,
                   'FUNCTION',
                   CASE
                       WHEN namespace.nspname = 'pg_catalog' THEN
                           namespace.nspname || '.' || procedure.proname || '(' ||
                           pg_catalog.replace(
                               pg_catalog.oidvectortypes(procedure.proargtypes), ', ', ','
                           ) || ')'
                       ELSE namespace.nspname || '.' || procedure.proname
                    END,
                    privilege.privilege_type, privilege.is_grantable::integer,
                    privilege.grantor
            FROM pg_catalog.pg_proc AS procedure
            JOIN pg_catalog.pg_namespace AS namespace ON namespace.oid = procedure.pronamespace
            CROSS JOIN LATERAL pg_catalog.aclexplode(
                COALESCE(procedure.proacl, pg_catalog.acldefault('f', procedure.proowner))
            ) AS privilege
            LEFT JOIN pg_catalog.pg_roles AS grantee_role ON grantee_role.oid = privilege.grantee
            WHERE (
                    (namespace.nspname <> 'information_schema' AND namespace.nspname !~ '^pg_')
                    OR (
                        namespace.nspname = 'pg_catalog'
                        AND (procedure.proname IN ('pg_stat_file', 'pg_switch_wal')
                             OR procedure.oid IN ('pg_catalog.pg_ls_dir(text)'::pg_catalog.regprocedure,
                                                  'pg_catalog.pg_ls_waldir()'::pg_catalog.regprocedure))
                    )
              )
              AND privilege.grantee <> procedure.proowner
            UNION ALL
            SELECT CASE
                       WHEN privilege.grantee = 0 THEN 'PUBLIC'
                       ELSE COALESCE(
                           grantee_role.rolname,
                           'OID:' || privilege.grantee::text
                       )
                   END,
                   'COLUMN',
                   namespace.nspname || '.' || relation.relname || '(' || attribute.attname || ')',
                   privilege.privilege_type, privilege.is_grantable::integer,
                   privilege.grantor
            FROM pg_catalog.pg_attribute AS attribute
            JOIN pg_catalog.pg_class AS relation ON relation.oid = attribute.attrelid
            JOIN pg_catalog.pg_namespace AS namespace ON namespace.oid = relation.relnamespace
            CROSS JOIN LATERAL pg_catalog.aclexplode(attribute.attacl) AS privilege
            LEFT JOIN pg_catalog.pg_roles AS grantee_role ON grantee_role.oid = privilege.grantee
            WHERE namespace.nspname <> 'information_schema'
              AND namespace.nspname !~ '^pg_'
              AND attribute.attnum > 0
              AND NOT attribute.attisdropped
              AND privilege.grantee <> relation.relowner
        )
        SELECT acl_rows.grantee, acl_rows.object_kind, acl_rows.object_identity,
               acl_rows.privilege_type, acl_rows.is_grantable,
               COALESCE(
                   grantor_role.rolname,
                   'OID:' || acl_rows.grantor_oid::text
               )
        FROM acl_rows
        LEFT JOIN pg_catalog.pg_roles AS grantor_role ON grantor_role.oid = acl_rows.grantor_oid
        ORDER BY acl_rows.grantee, acl_rows.object_kind, acl_rows.object_identity,
                 acl_rows.privilege_type, grantor_role.rolname
        """,
        (),
    )
    return tuple("|".join(str(value) for value in row) for row in cursor.fetchall())


def _read_default_privilege_rows(cursor: PostgresCursorPort) -> tuple[str, ...]:
    """查询全部业务 default ACL，并显式表示每个槽位的 PUBLIC 关闭状态。"""

    cursor.execute(
        """
        WITH expected_slots(owner_name, schema_name, object_kind, acl_kind) AS (
            VALUES
                (%s::text, '<GLOBAL>', 'FUNCTION', 'f'::"char"),
                (%s::text, %s::text, 'SEQUENCE', 'S'::"char"),
                (%s::text, %s::text, 'TABLE', 'r'::"char"),
                (%s::text, '<GLOBAL>', 'FUNCTION', 'f'::"char"),
                (%s::text, %s::text, 'SEQUENCE', 'S'::"char"),
                (%s::text, %s::text, 'TABLE', 'r'::"char")
        ), existing_expected_slots AS (
            SELECT expected_slots.*
            FROM expected_slots
            LEFT JOIN pg_catalog.pg_namespace AS namespace
              ON namespace.nspname = expected_slots.schema_name
            WHERE expected_slots.schema_name = '<GLOBAL>'
               OR namespace.oid IS NOT NULL
        ), actual_slots AS (
            SELECT owner.rolname,
                   CASE
                       WHEN defaults.defaclnamespace = 0 THEN '<GLOBAL>'
                       ELSE namespace.nspname
                   END,
                   CASE defaults.defaclobjtype
                       WHEN 'f' THEN 'FUNCTION'
                       WHEN 'n' THEN 'SCHEMA'
                       WHEN 'r' THEN 'TABLE'
                       WHEN 'S' THEN 'SEQUENCE'
                       WHEN 'T' THEN 'TYPE'
                       ELSE 'UNKNOWN:' || defaults.defaclobjtype::text
                   END,
                   defaults.defaclobjtype
            FROM pg_catalog.pg_default_acl AS defaults
            JOIN pg_catalog.pg_roles AS owner ON owner.oid = defaults.defaclrole
            LEFT JOIN pg_catalog.pg_namespace AS namespace
              ON namespace.oid = defaults.defaclnamespace
            WHERE owner.rolname ~ '^kb_'
               OR (
                   namespace.nspname <> 'information_schema'
                   AND namespace.nspname !~ '^pg_'
               )
        ), slots AS (
            SELECT * FROM existing_expected_slots
            UNION
            SELECT * FROM actual_slots
        ), expanded AS (
            SELECT slot.owner_name, slot.schema_name, slot.object_kind,
                   CASE
                       WHEN privilege.grantee = 0 THEN 'PUBLIC'
                       ELSE COALESCE(
                           grantee.rolname,
                           'OID:' || privilege.grantee::text
                       )
                    END AS grantee,
                    privilege.privilege_type,
                    privilege.is_grantable::integer AS is_grantable,
                    COALESCE(
                        grantor.rolname,
                        'OID:' || privilege.grantor::text
                    ) AS grantor
            FROM slots AS slot
            JOIN pg_catalog.pg_roles AS owner ON owner.rolname = slot.owner_name
            LEFT JOIN pg_catalog.pg_namespace AS namespace
              ON namespace.nspname = slot.schema_name
             AND slot.schema_name <> '<GLOBAL>'
            LEFT JOIN pg_catalog.pg_default_acl AS defaults
             ON defaults.defaclrole = owner.oid
             AND defaults.defaclnamespace = CASE
                     WHEN slot.schema_name = '<GLOBAL>' THEN 0::oid
                     ELSE namespace.oid
                 END
             AND defaults.defaclobjtype = slot.acl_kind
            CROSS JOIN LATERAL pg_catalog.aclexplode(
                COALESCE(
                    defaults.defaclacl,
                    pg_catalog.acldefault(
                        CASE WHEN slot.acl_kind = 'S'::"char" THEN 's'::"char" ELSE slot.acl_kind END,
                        owner.oid
                    )
                )
            ) AS privilege
            LEFT JOIN pg_catalog.pg_roles AS grantee ON grantee.oid = privilege.grantee
            LEFT JOIN pg_catalog.pg_roles AS grantor ON grantor.oid = privilege.grantor
            WHERE privilege.grantee <> owner.oid
        ), public_closed AS (
            SELECT slot.owner_name, slot.schema_name, slot.object_kind,
                   'PUBLIC'::text AS grantee, 'NONE'::text AS privilege_type,
                   0 AS is_grantable, %s::text AS grantor
            FROM slots AS slot
            WHERE NOT EXISTS (
                SELECT 1
                FROM expanded
                WHERE expanded.owner_name = slot.owner_name
                  AND expanded.schema_name = slot.schema_name
                  AND expanded.object_kind = slot.object_kind
                  AND expanded.grantee = 'PUBLIC'
            )
        )
        SELECT owner_name, schema_name, object_kind, grantee, privilege_type, is_grantable, grantor
        FROM expanded
        UNION ALL
        SELECT owner_name, schema_name, object_kind, grantee, privilege_type, is_grantable, grantor
        FROM public_closed
        ORDER BY owner_name, schema_name, object_kind, grantee, privilege_type, grantor
        """,
        (
            _CATALOG_OWNER_ROLE,
            _CATALOG_OWNER_ROLE,
            _CATALOG_SCHEMA,
            _CATALOG_OWNER_ROLE,
            _CATALOG_SCHEMA,
            _CONTROL_OWNER_ROLE,
            _CONTROL_OWNER_ROLE,
            _CONTROL_SCHEMA,
            _CONTROL_OWNER_ROLE,
            _CONTROL_SCHEMA,
            _SYNTHETIC_DEFAULT_ACL_GRANTOR,
        ),
    )
    return tuple("|".join(str(value) for value in row) for row in cursor.fetchall())


def _expected_default_privileges() -> tuple[str, ...]:
    """返回两个 owner 的有效 PUBLIC default ACL 关闭身份。

    PostgreSQL 的按 Schema default ACL 只能叠加全局默认值，不能撤销函数硬编码的
    ``PUBLIC EXECUTE``；因此函数槽必须是全局撤权，表和序列仍限定在各自业务 Schema。
    """

    rows: list[str] = []
    for owner, schema in (
        (_CATALOG_OWNER_ROLE, _CATALOG_SCHEMA),
        (_CONTROL_OWNER_ROLE, _CONTROL_SCHEMA),
    ):
        rows.extend(
            (
                f"{owner}|<GLOBAL>|FUNCTION|PUBLIC|NONE|0|{_SYNTHETIC_DEFAULT_ACL_GRANTOR}",
                f"{owner}|{schema}|SEQUENCE|PUBLIC|NONE|0|{_SYNTHETIC_DEFAULT_ACL_GRANTOR}",
                f"{owner}|{schema}|TABLE|PUBLIC|NONE|0|{_SYNTHETIC_DEFAULT_ACL_GRANTOR}",
            )
        )
    return tuple(rows)


def _grant_row(grantee: str, object_kind: str, object_identity: str, privilege: str, grantor: str) -> str:
    """按被授权者、对象、权限与对象 owner 形成稳定 ACL 身份。"""

    return f"{grantee}|{object_kind}|{object_identity}|{privilege}|0|{grantor}"


def _maintenance_grants() -> set[str]:
    """只允许实际删除涉及的固定表维护权限和名称解析，不包含数据读取权。"""

    return {
        _grant_row(
            _CONTROL_SERVICE_ROLE,
            "TABLE",
            name,
            "MAINTAIN",
            _CATALOG_OWNER_ROLE if name.startswith(f"{_CATALOG_SCHEMA}.") else _CONTROL_OWNER_ROLE,
        )
        for name in POSTGRES_DELETION_RELATIONS_V1
    } | {
        _grant_row(
            _CONTROL_SERVICE_ROLE,
            "SCHEMA",
            _CATALOG_SCHEMA,
            "USAGE",
            _CATALOG_OWNER_ROLE,
        )
    }


def _expected_grants(function_rows: tuple[str, ...]) -> tuple[str, ...]:
    """按当前基线 manifest 的角色/能力事实和受审目录成员构造显式 ACL。"""

    grants: set[str] = {
        _grant_row(_CATALOG_OWNER_ROLE, "SCHEMA", _CONTROL_SCHEMA, "USAGE", _CONTROL_OWNER_ROLE),
        _grant_row(_CONTROL_OWNER_ROLE, "SCHEMA", _CATALOG_SCHEMA, "USAGE", _CATALOG_OWNER_ROLE),
        _grant_row(_CONTROL_SERVICE_ROLE, "DATABASE", _DATABASE_NAME, "CONNECT", _CONTROL_OWNER_ROLE),
        _grant_row(_CONTROL_SERVICE_ROLE, "SCHEMA", _CONTROL_SCHEMA, "USAGE", _CONTROL_OWNER_ROLE),
        _grant_row(_IMPORT_BUILD_SERVICE_ROLE, "DATABASE", _DATABASE_NAME, "CONNECT", _CONTROL_OWNER_ROLE),
        _grant_row(_IMPORT_BUILD_SERVICE_ROLE, "SCHEMA", _CONTROL_SCHEMA, "USAGE", _CONTROL_OWNER_ROLE),
        _grant_row(_MIGRATOR_ROLE, "DATABASE", _DATABASE_NAME, "CONNECT", _CONTROL_OWNER_ROLE),
        _grant_row(_QUERY_READER_ROLE, "DATABASE", _DATABASE_NAME, "CONNECT", _CONTROL_OWNER_ROLE),
        _grant_row(_QUERY_READER_ROLE, "SCHEMA", _CATALOG_SCHEMA, "USAGE", _CATALOG_OWNER_ROLE),
        _grant_row(_QUERY_READER_ROLE, "SCHEMA", _CONTROL_SCHEMA, "USAGE", _CONTROL_OWNER_ROLE),
    }
    grants.add(_grant_row(_CONTROL_SERVICE_ROLE, "FUNCTION", "kb_catalog.visual_backfill_candidate_v1",
                          "EXECUTE", _CATALOG_OWNER_ROLE))
    grants.update(_maintenance_grants())
    for row in function_rows:
        name = row.split("|", 1)[0]
        if not name.startswith(f"{_CATALOG_SCHEMA}."):
            continue
        grants.add(
            _grant_row(
                _CONTROL_OWNER_ROLE,
                "FUNCTION",
                name,
                "EXECUTE",
                _CATALOG_OWNER_ROLE,
            )
        )
    for principal, functions in _BASELINE_MANIFEST.function_grants.items():
        for name in functions:
            grants.add(_grant_row(
                _BASELINE_MANIFEST.principals[principal], "FUNCTION",
                f"{_CONTROL_SCHEMA}.{name}", "EXECUTE", _CONTROL_OWNER_ROLE,
            ))
    for schema, name in _VIEWS:
        if schema == _CATALOG_SCHEMA and name in {"backup_source_members_v1", "published_file_evidence_v1"}:
            continue
        owner = _CATALOG_OWNER_ROLE if schema == _CATALOG_SCHEMA else _CONTROL_OWNER_ROLE
        grants.add(_grant_row(_QUERY_READER_ROLE, "VIEW", f"{schema}.{name}", "SELECT", owner))
    grants.add(
        _grant_row(
            _CONTROL_OWNER_ROLE,
            "VIEW",
            f"{_CATALOG_SCHEMA}.backup_source_members_v1",
            "SELECT",
            _CATALOG_OWNER_ROLE,
        )
    )
    if "read_query_reauthorization_v1" in _QUERY_FUNCTIONS:
        grants.add(
            _grant_row(
                _CONTROL_OWNER_ROLE,
                "VIEW",
                f"{_CATALOG_SCHEMA}.query_retrieval_metadata_v1",
                "SELECT",
                _CATALOG_OWNER_ROLE,
            )
        )
    grants.add(
        _grant_row(
            _CONTROL_OWNER_ROLE,
            "VIEW",
            f"{_CATALOG_SCHEMA}.query_evidence_metadata_v1",
            "SELECT",
            _CATALOG_OWNER_ROLE,
        )
    )
    for table in ("file_evidence_member", "file_point_receipt"):
        grants.update(_grant_row(_CONTROL_OWNER_ROLE, "TABLE", f"{_CATALOG_SCHEMA}.{table}", privilege,
                                 _CATALOG_OWNER_ROLE) for privilege in ("SELECT", "INSERT"))
    for name in ("published_file_evidence_v1", "query_file_evidence_v1"):
        grants.add(_grant_row(_CONTROL_OWNER_ROLE, "VIEW", f"{_CATALOG_SCHEMA}.{name}", "SELECT", _CATALOG_OWNER_ROLE))
    for name in ("published_file_unit_ref_v1", "published_file_unit_digest_v1"):
        grants.add(_grant_row(_QUERY_READER_ROLE, "FUNCTION", f"{_CATALOG_SCHEMA}.{name}",
                              "EXECUTE", _CATALOG_OWNER_ROLE))
    for role, function_identity in _SYSTEM_FUNCTION_GRANTS:
        grants.add(_grant_row(role, "FUNCTION", function_identity, "EXECUTE", _BOOTSTRAP_OWNER_ROLE))
    for privilege, column_grants in (("REFERENCES", _COLUMN_REFERENCES), ("SELECT", _COLUMN_SELECTS)):
        for role, tables in column_grants.items():
            for table, columns in tables.items():
                owner = _CATALOG_OWNER_ROLE if table.startswith(f"{_CATALOG_SCHEMA}.") else _CONTROL_OWNER_ROLE
                for column in columns:
                    grants.add(_grant_row(role, "COLUMN", f"{table}({column})", privilege, owner))
    return tuple(sorted(grants))


def _compare_rows(
    field_name: str,
    expected: tuple[str, ...],
    actual: tuple[str, ...],
    missing: list[str],
    unexpected: list[str],
    mismatched: list[str],
) -> None:
    """按多重集合精确比较对象行，并单独归类同一逻辑对象的摘要值不一致。"""

    digest_fields = {"tables", "functions", "views", "rls"}
    if field_name not in digest_fields:
        expected_counts = Counter(expected)
        actual_counts = Counter(actual)
        for row, count in (expected_counts - actual_counts).items():
            missing.extend(f"{field_name}:{row}" for _ in range(count))
        for row, count in (actual_counts - expected_counts).items():
            unexpected.extend(f"{field_name}:{row}" for _ in range(count))
        return
    expected_by_prefix = _digest_rows_by_prefix(field_name, expected, mismatched)
    actual_by_prefix = _digest_rows_by_prefix(field_name, actual, mismatched)
    for prefix, expected_row in expected_by_prefix.items():
        if prefix not in actual_by_prefix:
            missing.append(f"{field_name}:{prefix}")
        elif actual_by_prefix[prefix] != expected_row:
            mismatched.append(f"{field_name}:{actual_by_prefix[prefix]}")
    for prefix in actual_by_prefix:
        if prefix not in expected_by_prefix:
            unexpected.append(f"{field_name}:{actual_by_prefix[prefix]}")


def _digest_rows_by_prefix(
    field_name: str,
    rows: tuple[str, ...],
    mismatched: list[str],
) -> dict[str, str]:
    """校验摘要行格式和逻辑身份唯一性后返回前缀索引。"""

    indexed: dict[str, str] = {}
    for row in rows:
        match = re.fullmatch(r"(?P<prefix>.+)\|sha256:(?P<digest>[0-9a-f]{64})", row)
        if match is None:
            mismatched.append(f"{field_name}:invalid_digest_identity:{row}")
            continue
        prefix = match.group("prefix")
        if prefix in indexed:
            mismatched.append(f"{field_name}:duplicate_identity:{prefix}")
            continue
        indexed[prefix] = row
    return indexed


def _read_rows(cursor: PostgresCursorPort, query: str, params: Sequence[object]) -> tuple[str, ...]:
    """执行目录查询并把每行编码成稳定文本。"""

    cursor.execute(query, params)
    return tuple("|".join(str(value) for value in row) for row in cursor.fetchall())


def _structure_digest(values: Sequence[object]) -> str:
    """以长度前缀编码目录字段，避免表达式内容与分隔符产生摘要歧义。"""

    digest = hashlib.sha256()
    for value in values:
        if value is None:
            digest.update(b"-1:")
            continue
        encoded = str(value).encode("utf-8")
        digest.update(str(len(encoded)).encode("ascii"))
        digest.update(b":")
        digest.update(encoded)
    return digest.hexdigest()


def _logical_identity_row(
    field_name: str,
    prefix: str,
) -> str:
    """读取表、视图或 RLS 的已登记结构摘要；实际数据库不能回填预期值。"""

    try:
        digest = EXPECTED_RELATION_DIGESTS[field_name][prefix]
    except KeyError as error:
        raise PostgresMigrationError(f"冻结 PostgreSQL 目录摘要缺失: {field_name}:{prefix}") from error
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise PostgresMigrationError(f"冻结 PostgreSQL 目录摘要格式非法: {field_name}:{prefix}")
    return f"{prefix}|sha256:{digest}"


def _one(cursor: PostgresCursorPort, code: str) -> Sequence[object]:
    """读取精确一行目录结果。"""

    row = cursor.fetchone()
    if row is None:
        raise PostgresMigrationError(f"PostgreSQL 目录缺少 {code}")
    return row
