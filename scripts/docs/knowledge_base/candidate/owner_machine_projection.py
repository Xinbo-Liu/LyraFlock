"""校验关键机器合同与职责文档引用的一致性。"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Final

from scripts.docs.knowledge_base.candidate.application_boundary_projection import (
    validate_application_query_boundary_projection,
)
from scripts.docs.knowledge_base.candidate.entrypoint_layout import (
    CandidateNamingProfile,
    require_candidate_naming_profile,
)
from scripts.docs.knowledge_base.candidate.entrypoint_projection import (
    validate_implementation_entrypoint_projection,
)
from scripts.docs.knowledge_base.documents.markdown_syntax import markdown_code_references
from scripts.docs.knowledge_base.schema.primitives import (
    KnowledgeContractError,
    require_mapping,
    require_nonempty_string,
    require_sequence,
    resolve_json_pointer,
)

_CONTROL_PATH: Final = "specifications/control_plane.md"
_DELIVERY_PATH: Final = "specifications/delivery_and_operations.md"
_RUNTIME_PATH: Final = "specifications/query_and_answers.md"
_IMPORT_PATH: Final = "specifications/import_and_build.md"
_RECOVERY_PATH: Final = "specifications/recovery.md"


def _source(owner_sources: Mapping[str, str], path: str) -> str:
    """读取必须参与一致性检查的 owner 文档。"""

    value = owner_sources.get(path)
    if value is None:
        raise KnowledgeContractError(f"{path} 未纳入机器合同投影检查")
    return value


def _require_code_references(source: str, codes: Sequence[str], *, label: str) -> None:
    """检查当前所有者引用，不要求相同段落、行序或出现次数。"""

    required = set(codes)
    if not required.issubset(markdown_code_references(source)):
        raise KnowledgeContractError(f"{label} 缺少当前定义的引用 {sorted(required)}")


def _validate_task_result_projection(
    root: Mapping[str, Any],
    owner_sources: Mapping[str, str],
    *,
    profile: CandidateNamingProfile,
) -> None:
    """核对公共任务结果、宿主路径及控制面文档中的对应引用。"""

    fixed = require_mapping(root.get("fixed_policies"), label="fixed_policies")
    policy = require_mapping(
        fixed.get(profile.task_policy_key),
        label=f"fixed_policies/{profile.task_policy_key}",
    )
    temporary = require_mapping(
        policy.get(profile.temporary_task_result_key),
        label=f"{profile.task_policy_key}/{profile.temporary_task_result_key}",
    )
    schema_id = require_nonempty_string(policy.get("schema_id"), label="task_result/schema_id")
    host_path = require_nonempty_string(temporary.get("host_path_template"), label="任务结果宿主路径")
    source = _source(owner_sources, _CONTROL_PATH)
    _require_code_references(source, (schema_id, host_path), label=f"{_CONTROL_PATH} 一次性任务结果")


def _validate_cold_start_and_sftp_projection(root: Mapping[str, Any], owner_sources: Mapping[str, str]) -> None:
    """从已验证的冷启动绑定和 SFTP 登记核对恢复文档引用。"""

    fixed = require_mapping(root.get("fixed_policies"), label="fixed_policies")
    registry = require_mapping(fixed.get("secret_files"), label="fixed_policies/secret_files")
    entries = require_mapping(registry.get("entries"), label="secret_files/entries")
    contract = require_mapping(
        resolve_json_pointer(root, "#/derived_bindings/off-host-restic-sftp-repository/binding_contract"),
        label="异机恢复绑定",
    )
    required = [require_nonempty_string(item, label="冷启动 Secret") for item in require_sequence(
        contract.get("cold_start_required_secret_ids"), label="cold_start_required_secret_ids",
    )]
    for secret_id, raw_entry in entries.items():
        entry = require_mapping(raw_entry, label=f"secret_files/entries/{secret_id}")
        binding = require_mapping(entry.get("binding"), label=f"{secret_id}/binding")
        if binding.get("kind") == "sftp_identity":
            required.append(require_nonempty_string(binding.get("remote_account_code"), label="SFTP 账号"))
    _require_code_references(_source(owner_sources, _RECOVERY_PATH), required, label="恢复冷启动输入与远端账号")


def _validate_delivery_task_projection(root: Mapping[str, Any], owner_sources: Mapping[str, str]) -> None:
    """核对交付说明引用的任务身份、凭据及已登记数据库入口。"""

    fixed = require_mapping(root.get("fixed_policies"), label="fixed_policies")
    recovery = require_mapping(fixed.get("recovery"), label="fixed_policies/recovery")
    maintenance = require_mapping(
        recovery.get("repository_maintenance_task_profiles"),
        label="recovery/repository_maintenance_task_profiles",
    )
    retention = require_mapping(maintenance.get("kb-backup-retention-once"), label="backup retention task")
    retention_runtime = require_mapping(retention.get("runtime"), label="backup retention runtime")

    backup = require_mapping(recovery.get("backup_pipeline"), label="recovery/backup_pipeline")
    backup_profiles = require_mapping(backup.get("task_profiles"), label="backup_pipeline/task_profiles")
    snapshot = require_mapping(backup_profiles.get("kb-qdrant-snapshot-once"), label="Qdrant snapshot task")

    deployment = require_mapping(fixed.get("deployment"), label="fixed_policies/deployment")
    services = require_mapping(deployment.get("services"), label="deployment/services")
    secret_registry = require_mapping(fixed.get("secret_files"), label="fixed_policies/secret_files")
    initialization = require_mapping(secret_registry.get("postgres_initialization"), label="postgres_initialization")
    migration = require_mapping(initialization.get("migration_entry"), label="postgres migration entry")
    migration_service = require_nonempty_string(migration.get("service_code"), label="迁移服务")
    profile_id = require_nonempty_string(migration.get("mount_profile_id"), label="迁移配置")
    service = require_mapping(services.get(migration_service), label=f"deployment/services/{migration_service}")
    mount_profiles = require_mapping(service.get("mount_profiles"), label=f"{migration_service}/mount_profiles")
    migration_profile = require_mapping(mount_profiles.get(profile_id), label=f"迁移配置/{profile_id}")

    delivery = _source(owner_sources, _DELIVERY_PATH)
    _require_code_references(
        delivery,
        ("kb-backup-retention-once", f"{retention_runtime.get('uid')}:{retention_runtime.get('gid')}"),
        label="交付备份到期身份",
    )
    _require_code_references(
        delivery,
        ("kb-qdrant-snapshot-once", *require_sequence(snapshot.get("file_secret_ids"), label="快照凭据")),
        label="交付 Qdrant 快照凭据",
    )
    expected_codes = {
        require_nonempty_string(initialization.get("service_code"), label="初始化服务"),
        require_nonempty_string(initialization.get("bootstrap_secret_id"), label="初始化凭据"),
        require_nonempty_string(migration_profile.get("exact_command"), label="迁移命令"),
        *require_sequence(migration_profile.get("file_secret_ids"), label="迁移凭据"),
    }
    _require_code_references(delivery, tuple(expected_codes), label="交付数据库初始化入口与凭据")


def _validate_retrieval_parameter_source(
    root: Mapping[str, Any],
    owner_sources: Mapping[str, str],
) -> None:
    """将运行时 HNSW 参数来源绑定到实际策略对象，不复制批准参数值。"""

    pointer = "#/fixed_policies/retrieval/qdrant/hnsw"
    require_mapping(resolve_json_pointer(root, pointer), label="检索 HNSW 参数")
    _require_code_references(
        _source(owner_sources, _RUNTIME_PATH),
        (pointer,),
        label="运行时 HNSW 参数来源",
    )


def _validate_canonical_publication_projection(
    root: Mapping[str, Any],
    owner_sources: Mapping[str, str],
) -> None:
    """核对导入构建文档的证据发布说明与交付文档的机器合同引用。

    参数:
        root（Mapping[str, Any]）表示已完成结构校验的同一候选锁。
        owner_sources（Mapping[str, str]）表示固定合同各所有者文档正文。

    异常:
        KnowledgeContractError: 路径、写读身份或已有删除类别缺少对应正文时抛出。
    """

    pointer = "#/fixed_policies/storage/canonical_evidence_publication"
    publication = require_mapping(resolve_json_pointer(root, pointer), label="规范证据发布")
    root_template = require_nonempty_string(publication.get("root_template"), label="规范证据发布根")
    import_tokens = set(markdown_code_references(_source(owner_sources, _IMPORT_PATH)))
    if root_template not in import_tokens:
        raise KnowledgeContractError("规范证据发布路径必须由导入构建规范说明")
    for field in (
        "publisher_host_entrypoint_code",
        "staging_service_code",
        "reader_service_code",
        "content_relative_path_template",
        "published_directory_mode",
        "published_file_mode",
        "deletion_target_kind",
        "workspace_deletion_target_kind",
    ):
        code = require_nonempty_string(publication.get(field), label=f"规范证据发布/{field}")
        if code not in import_tokens:
            raise KnowledgeContractError("规范证据发布必须复用既有写读身份与物理删除类别")
    if f"candidate-lock.json{pointer}" not in markdown_code_references(_source(owner_sources, _DELIVERY_PATH)):
        raise KnowledgeContractError("部署职责必须引用规范证据发布的唯一机器对象")
    maintenance = require_mapping(
        resolve_json_pointer(root, "#/fixed_policies/deployment/services/kbctl/mount_profiles/internal_maintenance"),
        label="内部维护权限配置",
    )
    bindings = require_mapping(maintenance.get("intent_bindings"), label="内部维护权限叶")
    delivery_tokens = set(markdown_code_references(_source(owner_sources, _DELIVERY_PATH)))
    if not {"internal_maintenance", "intent_bindings", "allowed_task_codes", *bindings}.issubset(delivery_tokens):
        raise KnowledgeContractError("交付文档必须列出内部维护的固定权限叶与任务集合字段")
    for intent_id, raw_binding in bindings.items():
        binding = require_mapping(raw_binding, label=f"内部维护/{intent_id}")
        command = require_nonempty_string(binding.get("command_code"), label=f"内部维护/{intent_id}/command_code")
        if command not in delivery_tokens:
            raise KnowledgeContractError("内部维护权限叶必须投影到交付文档中的实际命令")


def validate_owner_machine_projection(
    root: Mapping[str, Any],
    owner_sources: Mapping[str, str],
) -> None:
    """执行关键机器合同与职责文档引用的一致性检查。

    参数:
        root（Mapping[str, Any]）表示已经通过机器合同校验的候选锁。
        owner_sources（Mapping[str, str]）表示同一版本快照中的 owner Markdown 正文。
    """

    document_version = root.get("document_version")
    profile = require_candidate_naming_profile(document_version)
    _validate_task_result_projection(
        root,
        owner_sources,
        profile=profile,
    )
    validate_implementation_entrypoint_projection(root, owner_sources)
    _validate_cold_start_and_sftp_projection(root, owner_sources)
    _validate_delivery_task_projection(root, owner_sources)
    validate_application_query_boundary_projection(root, owner_sources)
    _validate_retrieval_parameter_source(root, owner_sources)
    _validate_canonical_publication_projection(root, owner_sources)
    _validate_build_inventory_projection(root, owner_sources)
    _validate_build_freshness_projection(root, owner_sources)


def _validate_build_inventory_projection(
    root: Mapping[str, Any],
    owner_sources: Mapping[str, str],
) -> None:
    """核对构建摘要的所属字段和建库入口均由控制面正文明确说明。

    参数:
        root（Mapping[str, Any]）表示已完成结构校验的同一候选锁。
        owner_sources（Mapping[str, str]）表示固定合同各所有者文档正文。

    异常:
        KnowledgeContractError: 任一独立摘要域、结果字段或建库入口缺少对应正文时抛出。
    """

    pointer = "#/fixed_policies/database_blueprint/build_inventory_contract"
    inventory = require_mapping(resolve_json_pointer(root, pointer), label="构建清单摘要合同")
    bindings = require_sequence(inventory.get("digest_field_bindings"), label="构建摘要结果字段绑定")
    required = {f"candidate-lock.json{pointer}", "point_write_digest"}
    for raw_binding in bindings:
        binding = require_mapping(raw_binding, label="构建摘要结果字段绑定")
        required.add(require_nonempty_string(binding.get("field_code"), label="构建摘要结果字段"))
    for field in ("postgres_evidence_domain", "evidence_projection_domain", "write_inventory_domain", "migration_code"):
        required.add(require_nonempty_string(inventory.get(field), label=f"构建清单摘要/{field}"))
    if not required.issubset(markdown_code_references(_source(owner_sources, _CONTROL_PATH))):
        raise KnowledgeContractError("控制面必须分别说明三类构建摘要、既有结果字段及唯一建库入口")


def _validate_build_freshness_projection(root: Mapping[str, Any], owner_sources: Mapping[str, str]) -> None:
    """核对构建评审存储和时效策略的文档引用，不要求正文重复机器定义。

    参数:
        root（Mapping[str, Any]）表示同一候选锁和已固定的时效合同。
        owner_sources（Mapping[str, str]）表示固定合同各所有者文档正文。

    异常:
        KnowledgeContractError: 评审真源、三项摘要或策略引用缺失时抛出。
    """

    pointer = "#/fixed_policies/database_blueprint/build_freshness_contract"
    contract = require_mapping(resolve_json_pointer(root, pointer), label="构建时效合同")
    control_tokens = set(markdown_code_references(_source(owner_sources, _CONTROL_PATH)))
    if not {f"candidate-lock.json{pointer}", "source_governance_review", "build_request_canonical_bytes"}.issubset(
        control_tokens
    ):
        raise KnowledgeContractError("控制面必须说明本次构建评审的真实请求存储字段")
    if require_nonempty_string(contract.get("build_input_digest_domain"), label="构建输入摘要域") not in control_tokens:
        raise KnowledgeContractError("控制面必须引用构建输入身份的固定摘要域")
    runtime = _source(owner_sources, _RUNTIME_PATH)
    required = {
        f"candidate-lock.json{pointer}",
        f"{pointer}/policy",
        "source_version_universe_digest",
        "supersession_digest",
        "freshness_policy_digest",
        "SourceLineageRecordV1",
    }
    if not required.issubset(markdown_code_references(runtime)):
        raise KnowledgeContractError("运行时必须说明三项时效摘要与固定策略来源")
