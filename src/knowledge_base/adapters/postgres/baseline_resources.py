"""读取 PostgreSQL 建库基线目录 manifest，并以唯一顺序装配不可变 DDL 字节。

安装读取随 wheel 发布的资源，按 manifest 核验目录闭集与分片顺序，
执行入口负责核对完整 SQL 与 PostgreSQL 目录身份。
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from importlib.resources import files
from importlib.resources.abc import Traversable
from types import MappingProxyType
from typing import Final

POSTGRES_BASELINE_MANIFEST_SCHEMA: Final[str] = "knowledgeBasePostgresBaseline/v2"
BASELINE_MANIFEST_NAME: Final[str] = "manifest.json"
BASELINE_DIRECTORY_NAME: Final[str] = "baseline"
_BASELINE_PART_PATTERN: Final[re.Pattern[str]] = re.compile(r"^[0-9]{2}_[a-z0-9_]+[.]sql$")
_POSTGRES_IDENTIFIER_PATTERN: Final[re.Pattern[str]] = re.compile(r"^[a-z][a-z0-9_]*$")
BASELINE_RESOURCE_ROOT: Traversable = files(__package__).joinpath(BASELINE_DIRECTORY_NAME)


class PostgresBaselineResourceError(RuntimeError):
    """建库基线目录缺失、漂移或不是严格闭集。"""


@dataclass(frozen=True, slots=True)
class PostgresBaselineManifestV2:
    """保存基线分片顺序和精确目录事实；中文注释不承担机器版本标记。"""

    artifact_name: str
    part_names: tuple[str, ...]
    principals: Mapping[str, str]
    schemas: Mapping[str, str]
    advisory_lock_key: int
    role_rows: tuple[str, ...]
    bootstrap_role_rows: tuple[str, ...]
    environment_rows: tuple[str, ...]
    role_memberships: tuple[str, ...]
    function_grants: Mapping[str, frozenset[str]]
    system_function_grants: tuple[tuple[str, str], ...]
    column_references: Mapping[str, Mapping[str, tuple[str, ...]]]
    column_selects: Mapping[str, Mapping[str, tuple[str, ...]]]

    @property
    def resource_names(self) -> frozenset[str]:
        """从同一 manifest 派生包资源闭集，供安装与运行读取共用。"""
        return frozenset((*self.part_names, BASELINE_MANIFEST_NAME))


def _strict_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """拒绝重复 JSON 字段，避免维护工具与运行时解释不同 manifest。"""

    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise PostgresBaselineResourceError("PostgreSQL 基线 manifest 包含重复字段")
        result[key] = value
    return result


def _require_object(value: object, *, field: str, keys: frozenset[str] | None = None) -> dict[str, object]:
    """读取普通 JSON object，并可要求字段集合精确相等。"""

    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise PostgresBaselineResourceError(f"PostgreSQL 基线 manifest 字段不是 object: {field}")
    if keys is not None and frozenset(value) != keys:
        raise PostgresBaselineResourceError(f"PostgreSQL 基线 manifest 字段集合不一致: {field}")
    return value


def _require_text(value: object, *, field: str) -> str:
    """读取非空、可打印且不含路径分隔符控制字符的文本。"""

    if not isinstance(value, str) or not value or not value.isprintable():
        raise PostgresBaselineResourceError(f"PostgreSQL 基线 manifest 文本无效: {field}")
    return value


def _require_identifier(value: object, *, field: str) -> str:
    """读取 PostgreSQL 当前合同使用的规范小写 identifier。"""

    text = _require_text(value, field=field)
    if _POSTGRES_IDENTIFIER_PATTERN.fullmatch(text) is None:
        raise PostgresBaselineResourceError(f"PostgreSQL 基线 identifier 无效: {field}")
    return text


def _validate_role_rows(rows: tuple[str, ...], *, field: str) -> frozenset[str]:
    """验证 pg_roles 投影行格式，并返回角色名称闭集。"""

    names: set[str] = set()
    for row in rows:
        values = row.split("|")
        if (
            len(values) != 8
            or _POSTGRES_IDENTIFIER_PATTERN.fullmatch(values[0]) is None
            or any(value not in {"0", "1"} for value in values[1:])
        ):
            raise PostgresBaselineResourceError(f"PostgreSQL 基线角色行无效: {field}")
        if values[0] in names:
            raise PostgresBaselineResourceError(f"PostgreSQL 基线角色行重复: {field}")
        names.add(values[0])
    if not names:
        raise PostgresBaselineResourceError(f"PostgreSQL 基线角色行为空: {field}")
    return frozenset(names)


def _validate_environment_rows(rows: tuple[str, ...]) -> None:
    """验证 server environment 投影键唯一且值非空。"""

    keys: set[str] = set()
    for row in rows:
        key, separator, value = row.partition("|")
        if (
            not separator
            or _POSTGRES_IDENTIFIER_PATTERN.fullmatch(key) is None
            or not value
            or not value.isprintable()
            or key in keys
        ):
            raise PostgresBaselineResourceError("PostgreSQL 基线环境身份行无效或键重复")
        keys.add(key)


def _validate_role_memberships(
    rows: tuple[str, ...],
    *,
    application_roles: frozenset[str],
    bootstrap_roles: frozenset[str],
) -> None:
    """验证成员关系只引用已登记应用角色或 PostgreSQL 固定系统角色。"""

    allowed_grantors = application_roles | bootstrap_roles
    for row in rows:
        values = row.split("|")
        if len(values) != 6 or any(value not in {"0", "1"} for value in values[2:5]):
            raise PostgresBaselineResourceError("PostgreSQL 基线角色成员关系格式无效")
        granted, member, _admin, _inherit, _set_option, grantor = values
        if (
            (granted not in application_roles and not granted.startswith("pg_"))
            or member not in application_roles
            or (grantor not in allowed_grantors and not grantor.startswith("pg_"))
        ):
            raise PostgresBaselineResourceError("PostgreSQL 基线角色成员关系引用未登记角色")


def _require_text_sequence(value: object, *, field: str, unique: bool = True) -> tuple[str, ...]:
    """读取稳定文本数组，并默认要求元素唯一。"""

    if not isinstance(value, list):
        raise PostgresBaselineResourceError(f"PostgreSQL 基线 manifest 字段不是数组: {field}")
    result = tuple(_require_text(item, field=field) for item in value)
    if unique and len(result) != len(set(result)):
        raise PostgresBaselineResourceError(f"PostgreSQL 基线 manifest 数组包含重复项: {field}")
    return result


def _require_string_mapping(value: object, *, field: str, keys: frozenset[str]) -> Mapping[str, str]:
    """读取键和值均冻结的字符串映射。"""

    raw = _require_object(value, field=field, keys=keys)
    return MappingProxyType({key: _require_text(raw[key], field=f"{field}.{key}") for key in sorted(raw)})


def _require_function_grants(value: object) -> Mapping[str, frozenset[str]]:
    """读取服务与目录所有者获准调用的控制函数；不授予控制表读取权。"""

    keys = frozenset({"control_service", "import_build_service", "query_reader", "catalog_owner"})
    raw = _require_object(value, field="function_grants", keys=keys)
    return MappingProxyType({
        key: frozenset(_require_text_sequence(raw[key], field=f"function_grants.{key}"))
        for key in sorted(raw)
    })


def _require_system_function_grants(value: object) -> tuple[tuple[str, str], ...]:
    """读取固定系统函数授权，不接受自由 SQL 或第三列属性。"""

    if not isinstance(value, list):
        raise PostgresBaselineResourceError("PostgreSQL 基线 system_function_grants 不是数组")
    result: list[tuple[str, str]] = []
    for item in value:
        if not isinstance(item, list) or len(item) != 2:
            raise PostgresBaselineResourceError("PostgreSQL 基线系统函数授权格式非法")
        result.append((
            _require_text(item[0], field="system_function_grants.grantee"),
            _require_text(item[1], field="system_function_grants.function"),
        ))
    if len(result) != len(set(result)):
        raise PostgresBaselineResourceError("PostgreSQL 基线系统函数授权包含重复项")
    return tuple(result)


def _require_column_grants(value: object, *, field: str) -> Mapping[str, Mapping[str, tuple[str, ...]]]:
    """读取跨 owner 外键或受控函数读取所需的精确列级授权闭集。"""

    raw = _require_object(value, field=field)
    result: dict[str, Mapping[str, tuple[str, ...]]] = {}
    for role, tables_value in sorted(raw.items()):
        role_name = _require_text(role, field=f"{field}.role")
        tables = _require_object(tables_value, field=f"{field}.{role_name}")
        result[role_name] = MappingProxyType({
            _require_text(table, field=f"{field}.table"): _require_text_sequence(
                columns, field=f"{field}.{role_name}.{table}"
            )
            for table, columns in sorted(tables.items())
        })
    return MappingProxyType(result)


def parse_postgres_baseline_manifest_bytes_v2(payload: bytes) -> PostgresBaselineManifestV2:
    """从不可信字节严格解码 manifest，拒绝 BOM、非法 UTF-8、重复键和非 object 根。"""

    if not isinstance(payload, bytes) or not payload or payload.startswith(b"\xef\xbb\xbf"):
        raise PostgresBaselineResourceError("PostgreSQL 基线 manifest 字节无效")
    try:
        document = json.loads(
            payload.decode("utf-8"),
            object_pairs_hook=_strict_object,
        )
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as error:
        raise PostgresBaselineResourceError("PostgreSQL 基线 manifest 不是严格 UTF-8 JSON") from error
    if not isinstance(document, dict):
        raise PostgresBaselineResourceError("PostgreSQL 基线 manifest 根不是 object")
    return parse_postgres_baseline_manifest_document_v2(document)


def load_postgres_baseline_manifest_v2() -> PostgresBaselineManifestV2:
    """读取包内严格 manifest；分片存在性和闭集在实际资源装配时独立核验。"""

    return _read_manifest(BASELINE_RESOURCE_ROOT)


def _read_manifest(root: Traversable) -> PostgresBaselineManifestV2:
    manifest_resource = root.joinpath(BASELINE_MANIFEST_NAME)
    if not manifest_resource.is_file():
        raise PostgresBaselineResourceError("PostgreSQL 基线 manifest 缺失")
    return parse_postgres_baseline_manifest_bytes_v2(manifest_resource.read_bytes())


def parse_postgres_baseline_manifest_document_v2(
    document: Mapping[str, object],
) -> PostgresBaselineManifestV2:
    """从已严格解码的 JSON object 解析基线合同；供运行时与仓库治理共用。"""

    top_keys = frozenset({
        "schema", "artifact_name", "parts", "principals", "schemas", "advisory_lock_key",
        "role_rows", "bootstrap_role_rows", "environment_rows", "role_memberships",
        "function_grants", "system_function_grants", "column_references", "column_selects",
    })
    root = _require_object(document, field="root", keys=top_keys)
    if root["schema"] != POSTGRES_BASELINE_MANIFEST_SCHEMA:
        raise PostgresBaselineResourceError("PostgreSQL 基线 manifest schema 不受支持")
    artifact_name = _require_text(root["artifact_name"], field="artifact_name")
    if artifact_name != "baseline.sql":
        raise PostgresBaselineResourceError("PostgreSQL 基线逻辑制品名称必须为 baseline.sql")

    part_names = _require_text_sequence(root["parts"], field="parts")
    if not part_names or any(_BASELINE_PART_PATTERN.fullmatch(name) is None for name in part_names):
        raise PostgresBaselineResourceError("PostgreSQL 基线分片名称非法")
    part_ordinals = tuple(int(name.partition("_")[0]) for name in part_names)
    if part_ordinals != tuple(sorted(part_ordinals)) or len(part_ordinals) != len(set(part_ordinals)):
        raise PostgresBaselineResourceError("PostgreSQL 基线分片序号必须按 manifest 严格递增且唯一")

    principals = _require_string_mapping(
        root["principals"],
        field="principals",
        keys=frozenset({
            "catalog_owner", "control_owner", "control_service", "import_build_service",
            "migrator", "query_reader", "bootstrap_owner",
        }),
    )
    schemas = _require_string_mapping(
        root["schemas"],
        field="schemas",
        keys=frozenset({"catalog", "control"}),
    )
    if len(set(principals.values())) != len(principals):
        raise PostgresBaselineResourceError("PostgreSQL 基线 principals 必须映射到不同角色")
    if len(set(schemas.values())) != len(schemas):
        raise PostgresBaselineResourceError("PostgreSQL 基线 schemas 必须映射到不同 Schema")
    for key, value in principals.items():
        _require_identifier(value, field=f"principals.{key}")
    for key, value in schemas.items():
        _require_identifier(value, field=f"schemas.{key}")

    advisory_lock_key = root["advisory_lock_key"]
    if type(advisory_lock_key) is not int or advisory_lock_key <= 0:
        raise PostgresBaselineResourceError("PostgreSQL 基线 advisory_lock_key 无效")

    role_rows = _require_text_sequence(root["role_rows"], field="role_rows")
    bootstrap_role_rows = _require_text_sequence(root["bootstrap_role_rows"], field="bootstrap_role_rows")
    environment_rows = _require_text_sequence(root["environment_rows"], field="environment_rows")
    role_memberships = _require_text_sequence(root["role_memberships"], field="role_memberships")
    application_roles = _validate_role_rows(role_rows, field="role_rows")
    bootstrap_roles = _validate_role_rows(bootstrap_role_rows, field="bootstrap_role_rows")
    if principals["bootstrap_owner"] not in bootstrap_roles:
        raise PostgresBaselineResourceError("PostgreSQL 基线 bootstrap_owner 不在 bootstrap role 闭集")
    if any(
        role not in application_roles
        for key, role in principals.items()
        if key != "bootstrap_owner"
    ):
        raise PostgresBaselineResourceError("PostgreSQL 基线 principal 不在应用角色闭集")
    _validate_environment_rows(environment_rows)
    _validate_role_memberships(
        role_memberships,
        application_roles=application_roles,
        bootstrap_roles=bootstrap_roles,
    )

    function_grants = _require_function_grants(root["function_grants"])
    system_function_grants = _require_system_function_grants(root["system_function_grants"])
    for grantee, _function_identity in system_function_grants:
        if grantee not in application_roles and not grantee.startswith("pg_"):
            raise PostgresBaselineResourceError("PostgreSQL 基线系统函数授权引用未登记角色")

    column_references = _require_column_grants(root["column_references"], field="column_references")
    column_selects = _require_column_grants(root["column_selects"], field="column_selects")
    for grants in (column_references, column_selects):
        for grantee, tables in grants.items():
            if grantee not in application_roles:
                raise PostgresBaselineResourceError("PostgreSQL 基线列级授权引用未登记角色")
            for table, columns in tables.items():
                schema, separator, table_name = table.partition(".")
                if (
                    not separator
                    or schema not in schemas.values()
                    or _POSTGRES_IDENTIFIER_PATTERN.fullmatch(table_name) is None
                    or not columns
                    or any(_POSTGRES_IDENTIFIER_PATTERN.fullmatch(column) is None for column in columns)
                ):
                    raise PostgresBaselineResourceError("PostgreSQL 基线列级授权对象身份无效")

    return PostgresBaselineManifestV2(
        artifact_name=artifact_name,
        part_names=part_names,
        principals=principals,
        schemas=schemas,
        advisory_lock_key=advisory_lock_key,
        role_rows=role_rows,
        bootstrap_role_rows=bootstrap_role_rows,
        environment_rows=environment_rows,
        role_memberships=role_memberships,
        function_grants=function_grants,
        system_function_grants=system_function_grants,
        column_references=column_references,
        column_selects=column_selects,
    )

def postgres_baseline_resources_v1(
    manifest: PostgresBaselineManifestV2 | None = None,
) -> tuple[Traversable, ...]:
    """按 manifest 唯一顺序返回 SQL 分片，并拒绝目录里未登记或缺失的 SQL。"""

    return _ordered_resources(BASELINE_RESOURCE_ROOT, manifest or load_postgres_baseline_manifest_v2())


def _ordered_resources(root: Traversable, manifest: PostgresBaselineManifestV2) -> tuple[Traversable, ...]:
    if not root.is_dir():
        raise PostgresBaselineResourceError("PostgreSQL 基线目录缺失")
    children = tuple(root.iterdir())
    actual_names = frozenset(child.name for child in children)
    expected_names = manifest.resource_names
    if actual_names != expected_names or any(not child.is_file() for child in children):
        raise PostgresBaselineResourceError("PostgreSQL 基线资源目录闭集不一致")

    return tuple(root.joinpath(name) for name in manifest.part_names)


def read_postgres_baseline_bytes_v1(
    manifest: PostgresBaselineManifestV2 | None = None,
) -> tuple[bytes, tuple[Traversable, ...]]:
    """逐片严格读取并无插入拼接 DDL，返回联合字节和本次使用的有序资源。"""

    resources = postgres_baseline_resources_v1(manifest)
    return _joined_sql(resources), resources


def _joined_sql(resources: tuple[Traversable, ...]) -> bytes:
    return b"".join(require_postgres_baseline_part_bytes_v1(part.read_bytes(), name=part.name) for part in resources)


def require_postgres_baseline_part_bytes_v1(payload: bytes, *, name: str) -> bytes:
    """安装和运行共用 SQL 字节校验，不补空片或转换非法编码。"""
    if not payload:
        raise PostgresBaselineResourceError(f"PostgreSQL 基线 SQL 分片为空: {name}")
    try:
        payload.decode("utf-8")
    except UnicodeDecodeError as error:
        raise PostgresBaselineResourceError(f"PostgreSQL 基线 SQL 分片不是严格 UTF-8: {name}") from error
    return payload


__all__ = [
    "BASELINE_DIRECTORY_NAME",
    "BASELINE_MANIFEST_NAME",
    "BASELINE_RESOURCE_ROOT",
    "POSTGRES_BASELINE_MANIFEST_SCHEMA",
    "PostgresBaselineManifestV2",
    "PostgresBaselineResourceError",
    "load_postgres_baseline_manifest_v2",
    "parse_postgres_baseline_manifest_bytes_v2",
    "parse_postgres_baseline_manifest_document_v2",
    "postgres_baseline_resources_v1",
    "read_postgres_baseline_bytes_v1",
    "require_postgres_baseline_part_bytes_v1",
]
