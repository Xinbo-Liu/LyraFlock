"""校验文件 Secret 注册表与服务、数据库角色和一次性令牌的关系。"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from pathlib import PurePosixPath
from typing import Any

from agent_contracts.deployment.runtime_layout import (
    APPLICATION_EVALUATION_POSTGRES_SECRET_ID,
    CONTAINER_SECRET_ROOT_PATH,
    KNOWLEDGE_SECRET_TMPFS_ROOT_PATH,
    KNOWLEDGE_STATIC_SECRET_ROOT_PATH,
)
from scripts.docs.knowledge_base.schema.primitives import (
    KnowledgeContractError,
    json_values_equal_exact_type,
    require_mapping,
    require_nonempty_string,
    require_sequence,
    require_utf8_sorted_keys,
    resolve_json_pointer,
)


def _strings(value: Any, *, label: str, allow_empty: bool = False) -> tuple[str, ...]:
    """读取按 UTF-8 排序且无重复的字符串数组。"""

    items = require_sequence(value, label=label)
    if (not allow_empty and not items) or any(not isinstance(item, str) or not item for item in items):
        raise KnowledgeContractError(f"{label} 必须是字符串数组")
    values = tuple(items)
    if len(values) != len(set(values)):
        raise KnowledgeContractError(f"{label} 不得包含重复值")
    if values != tuple(sorted(values, key=lambda item: item.encode("utf-8"))):
        raise KnowledgeContractError(f"{label} 必须按 UTF-8 字节排序")
    return values


def _absolute_path(value: Any, *, label: str) -> str:
    """读取不含父目录跳转的 POSIX 绝对路径。"""

    path = require_nonempty_string(value, label=label)
    parsed = PurePosixPath(path)
    if not parsed.is_absolute() or ".." in parsed.parts:
        raise KnowledgeContractError(f"{label} 必须是无父目录跳转的 POSIX 绝对路径")
    return path


def _positive_integer(value: Any, *, label: str) -> int:
    """读取拒绝布尔值的正整数。"""

    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise KnowledgeContractError(f"{label} 必须是正整数")
    return int(value)


def _service_profile(
    root: Mapping[str, Any],
    service_code: str,
    service: Mapping[str, Any],
) -> Mapping[str, Any]:
    """解析服务直接配置或其唯一任务配置引用。"""

    pointer = service.get("task_profile_ref")
    if pointer is None:
        return service
    pointer_value = require_nonempty_string(pointer, label=f"services/{service_code}/task_profile_ref")
    profile = require_mapping(
        resolve_json_pointer(root, pointer_value, label=f"services/{service_code}/task_profile_ref"),
        label=f"services/{service_code}/task_profile",
    )
    if service_code == "kb-deletion-once":
        leaves = require_mapping(profile.get("target_profiles"), label="deletion/target_profiles")
        if set(leaves) != {"local", "postgres", "application"}:
            raise KnowledgeContractError("清理配置必须恰含本地、PostgreSQL 与应用三叶")
        local = require_mapping(leaves["local"], label="deletion/local")
        if local.get("file_secret_ids") != []:
            raise KnowledgeContractError("本地清理不得消费数据库凭据")
        if require_mapping(leaves["application"], label="deletion/application").get("file_secret_ids") != []:
            raise KnowledgeContractError("应用维护不得消费外部服务凭据")
        return require_mapping(leaves["postgres"], label="deletion/postgres")
    return profile


def _runtime_identity(
    root: Mapping[str, Any],
    service_code: str,
    service: Mapping[str, Any],
) -> tuple[int, int]:
    """从服务本身或唯一任务引用解析运行 UID/GID。"""

    profile = _service_profile(root, service_code, service)
    runtime = profile.get("runtime")
    if runtime is not None:
        profile = require_mapping(runtime, label=f"services/{service_code}/runtime")
    uid = profile.get("uid")
    gid = profile.get("gid")
    if isinstance(uid, bool) or not isinstance(uid, int) or uid < 1:
        raise KnowledgeContractError(f"Secret 消费者 {service_code} 缺少非 root uid")
    if isinstance(gid, bool) or not isinstance(gid, int) or gid < 1:
        raise KnowledgeContractError(f"Secret 消费者 {service_code} 缺少非 root gid")
    return uid, gid


def _validate_storage_contracts(registry: Mapping[str, Any]) -> tuple[str, str]:
    """校验静态文件与操作期 tmpfs 的根目录和权限。"""

    static = require_mapping(registry.get("host_static"), label="secret_files/host_static")
    operation = require_mapping(
        registry.get("operation_scoped_tmpfs"),
        label="secret_files/operation_scoped_tmpfs",
    )
    if not json_values_equal_exact_type(static, {
        "root_path": str(KNOWLEDGE_STATIC_SECRET_ROOT_PATH),
        "owner_uid": 0,
        "owner_gid": 0,
        "directory_mode": "0700",
        "direct_container_bind_forbidden": True,
    }):
        raise KnowledgeContractError("host_static 必须是 root 独占且禁止直接绑定容器的固定目录")
    if not json_values_equal_exact_type(operation, {
        "root_path": str(KNOWLEDGE_SECRET_TMPFS_ROOT_PATH),
        "owner_uid": 0,
        "owner_gid": 0,
        "directory_mode": "0700",
        "filesystem_code": "root_owned_tmpfs",
        "mount_options": ["nodev", "noexec", "nosuid"],
        "persistent_copy_forbidden": True,
    }):
        raise KnowledgeContractError("operation_scoped_tmpfs 必须是 root 独占且禁止持久副本的 tmpfs")
    return str(static["root_path"]), str(operation["root_path"])


def _validate_consumer_profiles(
    root: Mapping[str, Any],
    registry: Mapping[str, Any],
    services: Mapping[str, Any],
    expected_consumers: set[str],
) -> None:
    """校验消费者权限由真实服务运行身份投影。"""

    profiles = require_mapping(registry.get("consumer_profiles"), label="secret_files/consumer_profiles")
    require_utf8_sorted_keys(profiles, label="secret_files/consumer_profiles")
    if set(profiles) != expected_consumers:
        raise KnowledgeContractError("Secret 消费者配置必须恰好覆盖服务引用，不能有缺失或闲置项")
    for service_code, raw_profile in profiles.items():
        profile = require_mapping(raw_profile, label=f"consumer_profiles/{service_code}")
        if set(profile) != {"container_secret_root", "gid", "uid"}:
            raise KnowledgeContractError(f"consumer_profiles/{service_code} 字段集合不完整")
        if profile.get("container_secret_root") != str(CONTAINER_SECRET_ROOT_PATH):
            raise KnowledgeContractError(f"consumer_profiles/{service_code} 必须使用私有单文件目录")
        service = require_mapping(services.get(service_code), label=f"deployment/services/{service_code}")
        uid, gid = _runtime_identity(root, service_code, service)
        if not (
            json_values_equal_exact_type(profile.get("uid"), uid)
            and json_values_equal_exact_type(profile.get("gid"), gid)
        ):
            raise KnowledgeContractError(f"consumer_profiles/{service_code} 的 UID/GID 与服务运行身份不一致")


def _validate_entries(
    root: Mapping[str, Any],
    registry: Mapping[str, Any],
    services: Mapping[str, Any],
    *,
    static_root: str,
    operation_root: str,
) -> tuple[Mapping[str, Mapping[str, Any]], Mapping[str, frozenset[str]]]:
    """校验每个 Secret 文件，并反向核对所有服务引用。"""

    references: dict[str, set[str]] = defaultdict(set)
    for service_code, raw_service in services.items():
        service = require_mapping(raw_service, label=f"deployment/services/{service_code}")
        profile = _service_profile(root, service_code, service)
        raw_ids = profile.get("file_secret_ids")
        if raw_ids is None:
            continue
        for secret_id in _strings(raw_ids, label=f"services/{service_code}/file_secret_ids", allow_empty=True):
            references[secret_id].add(service_code)

    raw_entries = require_mapping(registry.get("entries"), label="secret_files/entries")
    require_utf8_sorted_keys(raw_entries, label="secret_files/entries")
    entries: dict[str, Mapping[str, Any]] = {}
    for secret_id, raw_entry in raw_entries.items():
        entry = require_mapping(raw_entry, label=f"secret_files/entries/{secret_id}")
        storage_class = entry.get("storage_class")
        common = {
            "binding",
            "consumers",
            "container_path",
            "destroy_code",
            "format_code",
            "host_mode",
            "host_path",
            "container_mode",
            "rotation_code",
            "storage_class",
        }
        operation_only = {
            "maximum_lifetime_seconds",
            "persistence_forbidden",
            "producer_service_code",
            "scope_field",
        }
        expected_fields = common | (operation_only if storage_class == "operation_scoped_tmpfs" else set())
        if set(entry) != expected_fields or storage_class not in {"host_static", "operation_scoped_tmpfs"}:
            raise KnowledgeContractError(f"Secret {secret_id} 的存储类型或字段集合非法")
        host_path = _absolute_path(entry.get("host_path"), label=f"{secret_id}/host_path")
        expected_host_path = (
            f"{static_root}/{secret_id}"
            if storage_class == "host_static"
            else f"{operation_root}/<operation_ref>/{secret_id}"
        )
        if host_path != expected_host_path:
            raise KnowledgeContractError(f"Secret {secret_id} 的宿主路径未由固定根目录和身份唯一推导")
        if _absolute_path(entry.get("container_path"), label=f"{secret_id}/container_path") != (
            str(CONTAINER_SECRET_ROOT_PATH / secret_id)
        ):
            raise KnowledgeContractError(f"Secret {secret_id} 的容器路径必须是唯一只读单文件路径")
        require_nonempty_string(entry.get("format_code"), label=f"{secret_id}/format_code")
        binding = require_mapping(entry.get("binding"), label=f"{secret_id}/binding")
        binding_kind = require_nonempty_string(binding.get("kind"), label=f"{secret_id}/binding/kind")
        public_material = binding_kind == "ssh_known_hosts"
        expected_mode = "0444" if public_material else "0400"
        if entry.get("host_mode") != expected_mode or entry.get("container_mode") != expected_mode:
            raise KnowledgeContractError(f"Secret {secret_id} 的宿主与容器文件权限不符合敏感度")
        require_nonempty_string(entry.get("rotation_code"), label=f"{secret_id}/rotation_code")
        require_nonempty_string(entry.get("destroy_code"), label=f"{secret_id}/destroy_code")
        consumers = frozenset(_strings(entry.get("consumers"), label=f"{secret_id}/consumers"))
        if consumers != frozenset(references.get(secret_id, set())):
            raise KnowledgeContractError(f"Secret {secret_id} 的消费者与 deployment 服务引用不一致")
        if storage_class == "operation_scoped_tmpfs":
            producer = require_nonempty_string(
                entry.get("producer_service_code"),
                label=f"{secret_id}/producer_service_code",
            )
            if producer not in services:
                raise KnowledgeContractError(f"Secret {secret_id} 的生产服务不存在")
            producer_service = require_mapping(services.get(producer), label=f"services/{producer}")
            producer_profile = _service_profile(root, producer, producer_service)
            produced_ids = set(
                _strings(
                    producer_profile.get("produced_secret_ids"),
                    label=f"services/{producer}/produced_secret_ids",
                )
            )
            if secret_id not in produced_ids:
                raise KnowledgeContractError(f"操作期 Secret {secret_id} 未由生产服务显式声明")
            require_nonempty_string(entry.get("scope_field"), label=f"{secret_id}/scope_field")
            _positive_integer(entry.get("maximum_lifetime_seconds"), label=f"{secret_id}/maximum_lifetime_seconds")
            if entry.get("persistence_forbidden") is not True:
                raise KnowledgeContractError(f"操作期 Secret {secret_id} 禁止持久化")
        if any(token in binding_kind for token in ("certificate", "client_cert", "mtls", "tls", "x509")):
            raise KnowledgeContractError("单宿主内部网络不得引入 X.509 或 mTLS 文件")
        entries[secret_id] = entry

    if set(entries) != set(references):
        missing = sorted(set(references) - set(entries))
        unused = sorted(set(entries) - set(references))
        raise KnowledgeContractError(f"Secret 注册表覆盖不一致：缺失 {missing}；闲置 {unused}")
    return entries, {secret_id: frozenset(consumers) for secret_id, consumers in references.items()}


def _entry_by_binding(
    entries: Mapping[str, Mapping[str, Any]],
    *,
    kind: str,
    role_id: str | None = None,
) -> tuple[str, Mapping[str, Any]]:
    """按协议绑定唯一定位 Secret，不依赖 Secret 名称。"""

    matched: list[tuple[str, Mapping[str, Any]]] = []
    for secret_id, entry in entries.items():
        binding = require_mapping(entry.get("binding"), label=f"{secret_id}/binding")
        if binding.get("kind") == kind and (role_id is None or binding.get("role_id") == role_id):
            matched.append((secret_id, entry))
    if len(matched) != 1:
        suffix = f"/{role_id}" if role_id is not None else ""
        raise KnowledgeContractError(f"Secret 协议绑定 {kind}{suffix} 必须唯一")
    return matched[0]


def _validate_postgres_relations(
    root: Mapping[str, Any],
    registry: Mapping[str, Any],
    fixed_policies: Mapping[str, Any],
    services: Mapping[str, Any],
    entries: Mapping[str, Mapping[str, Any]],
) -> None:
    """校验登录角色、首次初始化和迁移入口全部有实际文件凭据。"""

    database = require_mapping(fixed_policies.get("database_blueprint"), label="database_blueprint")
    roles = require_mapping(database.get("role_attributes"), label="database_blueprint/role_attributes")
    login_roles = {
        role_id
        for role_id, raw_role in roles.items()
        if require_mapping(raw_role, label=f"role_attributes/{role_id}").get("LOGIN") is True
    }
    role_secret_ids: dict[str, str] = {}
    for role_id in login_roles:
        secret_id, entry = _entry_by_binding(entries, kind="postgres_login_role", role_id=role_id)
        binding = require_mapping(entry.get("binding"), label=f"{secret_id}/binding")
        if set(binding) != {"kind", "role_id"} or entry.get("format_code") != "postgres_connection_file":
            raise KnowledgeContractError(f"PostgreSQL 角色 {role_id} 必须绑定唯一连接文件")
        role_secret_ids[role_id] = secret_id

    for service_code, raw_service in services.items():
        service = require_mapping(raw_service, label=f"services/{service_code}")
        profile = _service_profile(root, service_code, service)
        raw_role_ids = profile.get("database_role_ids")
        if raw_role_ids is None:
            continue
        declared_roles = set(_strings(raw_role_ids, label=f"services/{service_code}/database_role_ids"))
        declared_secrets = set(
            _strings(profile.get("file_secret_ids"), label=f"services/{service_code}/file_secret_ids")
        )
        for role_id in declared_roles:
            if role_id not in login_roles or role_secret_ids[role_id] not in declared_secrets:
                raise KnowledgeContractError(f"服务 {service_code} 的数据库角色 {role_id} 缺少对应连接文件")

    initialization = require_mapping(
        registry.get("postgres_initialization"),
        label="secret_files/postgres_initialization",
    )
    init_service_code = require_nonempty_string(initialization.get("service_code"), label="postgres init service")
    init_service_projection = require_mapping(services.get(init_service_code), label=f"services/{init_service_code}")
    init_service = _service_profile(root, init_service_code, init_service_projection)
    if init_service_code != "kb-postgres-init-once" or init_service.get("entrypoint") != init_service_code:
        raise KnowledgeContractError("PostgreSQL 初始化必须由 kb-postgres-init-once 服务的同名入口执行")
    if init_service.get("network_addresses") != ["none"] or init_service.get("pgdata_precondition_code") != (
        "empty_directory_and_no_postgresql_control_file"
    ):
        raise KnowledgeContractError("PostgreSQL 首次初始化只能在空数据目录且无网络时运行")
    binding_map = require_mapping(initialization.get("login_role_secret_bindings"), label="postgres login bindings")
    require_utf8_sorted_keys(binding_map, label="postgres login bindings")
    if binding_map != role_secret_ids:
        raise KnowledgeContractError("PostgreSQL 首次初始化必须恰好覆盖全部 LOGIN 角色连接文件")
    bootstrap_secret_id, bootstrap_entry = _entry_by_binding(entries, kind="postgres_bootstrap_superuser")
    if (bootstrap_secret_id != "postgres_bootstrap_superuser_password"
            or initialization.get("bootstrap_secret_id") != bootstrap_secret_id):
        raise KnowledgeContractError("PostgreSQL 首次初始化未引用唯一 bootstrap Secret")
    init_secrets = set(_strings(init_service.get("file_secret_ids"), label=f"{init_service_code}/file_secret_ids"))
    if init_secrets != set(role_secret_ids.values()) | {bootstrap_secret_id}:
        raise KnowledgeContractError("PostgreSQL 首次初始化服务的 Secret 集合不闭合")
    if bootstrap_entry.get("storage_class") != "operation_scoped_tmpfs":
        raise KnowledgeContractError("PostgreSQL bootstrap Secret 只能在首次初始化操作的 tmpfs 中存在")
    if initialization.get("bootstrap_destroy_before_network_start") is not True:
        raise KnowledgeContractError("PostgreSQL 对外联网前必须销毁 bootstrap Secret")

    migration = require_mapping(initialization.get("migration_entry"), label="postgres migration_entry")
    migration_service_code = require_nonempty_string(migration.get("service_code"), label="migration service")
    profile_id = require_nonempty_string(migration.get("mount_profile_id"), label="migration profile")
    if set(migration) != {"service_code", "mount_profile_id"} or migration_service_code != "kbctl":
        raise KnowledgeContractError("数据库迁移只能登记 kbctl 及其唯一迁移配置引用")
    migration_service_projection = require_mapping(
        services.get(migration_service_code), label=f"services/{migration_service_code}"
    )
    migration_service = _service_profile(root, migration_service_code, migration_service_projection)
    profiles = require_mapping(
        migration_service.get("mount_profiles"),
        label=f"{migration_service_code}/mount_profiles",
    )
    profile = require_mapping(profiles.get(profile_id), label=f"{migration_service_code}/{profile_id}")
    migrator_secret_id = role_secret_ids.get("kb_migrator")
    if (
        migrator_secret_id != "postgres_migrator_credentials"
        or profile.get("file_secret_ids") != [migrator_secret_id]
        or profile.get("exact_command") != "kbctl internal database-migrate"
        or profile.get("application_startup_migration_forbidden") is not True
    ):
        raise KnowledgeContractError("kb_migrator 只能由唯一内部迁移命令取得其连接文件")


def _validate_qdrant_relations(
    fixed_policies: Mapping[str, Any],
    services: Mapping[str, Any],
    entries: Mapping[str, Mapping[str, Any]],
) -> None:
    """校验常规、构建、快照和恢复 Qdrant 凭据相互隔离。"""

    release = require_mapping(fixed_policies.get("version_evaluation"), label="release evaluation")
    execution = require_mapping(release.get("execution"), label="release evaluation/execution")
    release_profile = require_mapping(execution.get("task_profile"), label="release evaluation/task_profile")
    release_task = require_nonempty_string(release_profile.get("task_code"), label="release task_code")
    expected_consumers = {
        "qdrant_server_management": {"kb-qdrant", "kb-qdrant-control-once"},
        "qdrant_server_read_only": {"backend", "kb-qdrant", release_task},
        "qdrant_attempt_writer": {"kb-import-build-worker"},
        "qdrant_snapshot": {"kb-qdrant-snapshot-once"},
        "qdrant_restore_server_management": {"kb-qdrant-restore-verify-once"},
        "qdrant_restore_probe_read_only": {
            "kb-qdrant-restore-verify-once",
            "kb-recovery-verify-once",
        },
    }
    for kind, consumers in expected_consumers.items():
        secret_id, entry = _entry_by_binding(entries, kind=kind)
        if set(_strings(entry.get("consumers"), label=f"{secret_id}/consumers")) != consumers:
            raise KnowledgeContractError(f"Qdrant 凭据 {kind} 的消费者边界不准确")
    for kind in ("qdrant_attempt_writer", "qdrant_snapshot"):
        secret_id, entry = _entry_by_binding(entries, kind=kind)
        if entry.get("storage_class") != "operation_scoped_tmpfs" or entry.get("format_code") != (
            "qdrant_hs256_jwt_utf8_single_line"
        ):
            raise KnowledgeContractError(f"Qdrant 短期凭据 {secret_id} 必须是操作期 tmpfs 单文件 JWT")
    qdrant = require_mapping(services.get("kb-qdrant"), label="services/kb-qdrant")
    if qdrant.get("secret_file_delivery_code") != "root_render_private_qdrant_config_from_registered_files":
        raise KnowledgeContractError("Qdrant 服务端必须由 root 将管理与只读 Secret 投影到私有配置文件")


def _validate_restore_credential_split(entries: Mapping[str, Mapping[str, Any]]) -> None:
    """校验隔离恢复服务端凭据与外部探针凭据不共享。"""

    expected = {
        "postgres_restore_server_bootstrap": {"kb-postgres-restore-verify-once"},
        "postgres_restore_probe": {"kb-postgres-restore-verify-once", "kb-recovery-verify-once"},
        "qdrant_restore_server_management": {"kb-qdrant-restore-verify-once"},
        "qdrant_restore_probe_read_only": {
            "kb-qdrant-restore-verify-once",
            "kb-recovery-verify-once",
        },
    }
    ids: set[str] = set()
    for kind, consumers in expected.items():
        secret_id, entry = _entry_by_binding(entries, kind=kind)
        ids.add(secret_id)
        if set(_strings(entry.get("consumers"), label=f"{secret_id}/consumers")) != consumers:
            raise KnowledgeContractError(f"恢复凭据 {kind} 的消费者边界不准确")
        if entry.get("storage_class") != "operation_scoped_tmpfs":
            raise KnowledgeContractError(f"恢复凭据 {kind} 不得持久保存")
    if len(ids) != len(expected):
        raise KnowledgeContractError("恢复服务端与探针必须使用四个不同的文件 Secret")


def _validate_runtime_handoff(registry: Mapping[str, Any]) -> None:
    """校验动态令牌只经过 root 管理的单文件 tmpfs 交付。"""

    handoff = require_mapping(registry.get("runtime_token_handoff"), label="secret_files/runtime_token_handoff")
    if not json_values_equal_exact_type(handoff, {
        "producer_delivery_code": "private_file_create_new_then_root_validate_and_move",
        "root_validation_codes": ["regular_file", "single_link", "owner_uid", "mode_0400", "size_limit"],
        "consumer_delivery_code": "root_copy_exact_bytes_to_consumer_private_tmpfs_single_file",
        "environment_variable_forbidden": True,
        "stdout_stderr_forbidden": True,
        "persistent_copy_forbidden": True,
        "terminal_destroy_code": "unmount_unlink_and_verify_absent",
    }):
        raise KnowledgeContractError("运行时短期令牌必须采用 root 管理的 tmpfs 单文件交付合同")


def validate_secret_file_contracts(root: Mapping[str, Any], fixed_policies: Mapping[str, Any]) -> None:
    """执行文件 Secret 唯一机器真源的结构与引用关系校验。

    参数:
        root（Mapping[str, Any]）表示候选锁根对象。
        fixed_policies（Mapping[str, Any]）表示候选锁中的固定策略对象。
    """

    registry = require_mapping(fixed_policies.get("secret_files"), label="fixed_policies/secret_files")
    if set(registry) != {
        "consumer_profiles",
        "entries",
        "host_static",
        "operation_scoped_tmpfs",
        "postgres_initialization",
        "runtime_token_handoff",
        "schema_id",
    } or registry.get("schema_id") != "SecretFileRegistryV1":
        raise KnowledgeContractError("secret_files 必须使用唯一版本和固定顶层字段")
    deployment = require_mapping(fixed_policies.get("deployment"), label="deployment")
    services = require_mapping(deployment.get("services"), label="deployment/services")
    static_root, operation_root = _validate_storage_contracts(registry)
    entries, references = _validate_entries(
        root,
        registry,
        services,
        static_root=static_root,
        operation_root=operation_root,
    )
    consumers = {consumer for service_codes in references.values() for consumer in service_codes}
    _validate_consumer_profiles(root, registry, services, consumers)
    _validate_postgres_relations(root, registry, fixed_policies, services, entries)
    evaluation_id, evaluation = _entry_by_binding(entries, kind="isolated_application_evaluation_postgres")
    if (evaluation_id != APPLICATION_EVALUATION_POSTGRES_SECRET_ID
            or evaluation.get("binding") != {
                "kind": "isolated_application_evaluation_postgres", "domain": "app_core",
                "purpose": "runtime", "instance_suffix": "-evaluation",
            }
            or evaluation.get("format_code") != "application_postgres_profile_json"
            or evaluation.get("storage_class") != "host_static"
            or evaluation.get("consumers") != ["kb-release-evaluation-once"]):
        raise KnowledgeContractError("评测应用 PostgreSQL 必须使用独立实例和独占运行角色")
    _validate_qdrant_relations(fixed_policies, services, entries)
    _validate_restore_credential_split(entries)
    _validate_runtime_handoff(registry)
