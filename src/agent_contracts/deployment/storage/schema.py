"""发布清单中认证、会话 Schema 版本与运行 Secret 的中立部署契约。"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final, Literal

StorageDatabaseRole = Literal["identity", "upload", "ocr", "conversation"]


@dataclass(frozen=True, slots=True)
class StorageDatabaseSpec:
    """一个数据库角色在发布身份、部署配置与 Python 投影间的稳定关系。"""

    role: StorageDatabaseRole
    release_field_name: str
    schema_namespace: str
    settings_secret_field: str
    schema_constant_name: str
    namespace_constant_name: str


STORAGE_DATABASE_SPECS: Final[tuple[StorageDatabaseSpec, ...]] = (
    StorageDatabaseSpec(
        role="identity",
        release_field_name="identity_schema",
        schema_namespace="wb_identity",
        settings_secret_field="wb_identity_postgres_secret_file",
        schema_constant_name="IDENTITY_SCHEMA_VERSION",
        namespace_constant_name="IDENTITY_DATABASE_SCHEMA",
    ),
    StorageDatabaseSpec(
        role="upload",
        release_field_name="upload_schema",
        schema_namespace="wb_upload",
        settings_secret_field="wb_upload_postgres_secret_file",
        schema_constant_name="UPLOAD_SCHEMA_VERSION",
        namespace_constant_name="UPLOAD_DATABASE_SCHEMA",
    ),
    StorageDatabaseSpec(
        role="ocr",
        release_field_name="ocr_schema",
        schema_namespace="wb_ocr",
        settings_secret_field="wb_ocr_postgres_secret_file",
        schema_constant_name="OCR_SCHEMA_VERSION",
        namespace_constant_name="OCR_DATABASE_SCHEMA",
    ),
    StorageDatabaseSpec(
        role="conversation",
        release_field_name="conversation_schema",
        schema_namespace="app_core",
        settings_secret_field="conversation_postgres_secret_file",
        schema_constant_name="CONVERSATION_SCHEMA_VERSION",
        namespace_constant_name="CONVERSATION_DATABASE_SCHEMA",
    ),
)


@dataclass(frozen=True, order=True, slots=True)
class SchemaIdentity:
    """发布清单声明的认证域和会话域版本；全部安装域的结构身份由存储代次绑定保存。"""

    identity: int
    upload: int
    ocr: int
    conversation: int

    def __post_init__(self) -> None:
        """拒绝非正整数的认证域或会话域 Schema 版本。"""

        if any(type(value) is not int or value < 1 for value in self.as_role_mapping().values()):
            raise ValueError("应用域 Schema 版本必须是正整数")

    @classmethod
    def from_release_module_versions(
        cls,
        values: Mapping[str, object],
    ) -> "SchemaIdentity":
        """从发布身份模块版本构造认证域和会话域的 Schema 身份。

        参数:
            values（Mapping[str, object]）表示 ``release/current.json`` 的
                ``module_versions`` 映射。

        返回:
            SchemaIdentity: 已验证的发布 Schema 身份。

        异常:
            ValueError: 任一登记发布字段缺失或不是正整数时抛出。
        """

        specs = storage_database_specs_by_role()
        return cls(
            identity=_schema_version(values.get(specs["identity"].release_field_name)),
            upload=_schema_version(values.get(specs["upload"].release_field_name)),
            ocr=_schema_version(values.get(specs["ocr"].release_field_name)),
            conversation=_schema_version(values.get(specs["conversation"].release_field_name)),
        )

    @classmethod
    def from_role_mapping(
        cls,
        values: Mapping[str, object],
    ) -> "SchemaIdentity":
        """从 plan 的数据库角色投影恢复认证域和会话域的 Schema 身份。

        参数:
            values（Mapping[str, object]）表示以中央数据库角色为键的 plan
                Schema 映射。

        返回:
            SchemaIdentity: 已验证的发布 Schema 身份。

        异常:
            ValueError: 角色闭集漂移或任一版本不是正整数时抛出。
        """

        expected_roles = frozenset(storage_database_specs_by_role())
        if frozenset(values) != expected_roles:
            raise ValueError("应用域 Schema 角色闭集不完整")
        return cls(
            identity=_schema_version(values.get("identity")),
            upload=_schema_version(values.get("upload")),
            ocr=_schema_version(values.get("ocr")),
            conversation=_schema_version(values.get("conversation")),
        )

    def as_role_mapping(self) -> dict[str, int]:
        """生成供 plan 持久化的中央数据库角色投影。

        返回:
            dict[str, int]: 角色到正整数 Schema 版本的新字典。
        """

        result: dict[str, int] = {}
        for spec in STORAGE_DATABASE_SPECS:
            result[spec.role] = getattr(self, spec.role)
        return result


def _schema_version(value: object) -> int:
    """严格解析一个正整数数据库 Schema 版本。

    参数:
        value（object）表示尚未信任的发布或 plan 字段。

    返回:
        int: 已验证的正整数 Schema 版本。

    异常:
        ValueError: 值不是正整数时抛出。
    """

    if type(value) is not int or value < 1:
        raise ValueError("数据库 Schema 版本必须是正整数")
    return value


def storage_database_specs_by_role() -> dict[StorageDatabaseRole, StorageDatabaseSpec]:
    """返回按数据库角色索引的完整规格闭集。

    返回:
        dict[StorageDatabaseRole, StorageDatabaseSpec]: 角色到唯一规格的新字典。

    异常:
        RuntimeError: 任一角色、发布字段、schema 名称、Secret 职责或投影常量发生重复时抛出。
    """

    result = {spec.role: spec for spec in STORAGE_DATABASE_SPECS}
    unique_columns = (
        tuple(spec.release_field_name for spec in STORAGE_DATABASE_SPECS),
        tuple(spec.schema_namespace for spec in STORAGE_DATABASE_SPECS),
        tuple(spec.settings_secret_field for spec in STORAGE_DATABASE_SPECS),
        tuple(spec.schema_constant_name for spec in STORAGE_DATABASE_SPECS),
        tuple(spec.namespace_constant_name for spec in STORAGE_DATABASE_SPECS),
    )
    if len(result) != len(STORAGE_DATABASE_SPECS) or any(len(values) != len(set(values)) for values in unique_columns):
        raise RuntimeError("PostgreSQL schema 规格未形成唯一闭集")
    return result


storage_database_specs_by_role()

__all__ = [
    "STORAGE_DATABASE_SPECS",
    "SchemaIdentity",
    "StorageDatabaseRole",
    "StorageDatabaseSpec",
    "storage_database_specs_by_role",
]
