"""校验评测、命令任务与部署声明之间的结构和引用关系。"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from typing import Any

from agent_contracts.deployment.runtime_layout import (
    KNOWLEDGE_BUILD_FINALIZATION_TOKENIZER_BINDING_PATH,
    KNOWLEDGE_CANONICAL_ROOT_PATH,
    KNOWLEDGE_CONTROL_BINDING_FILE_MODE_V1,
    KNOWLEDGE_KBCTL_CONTEXT_ROOT_PATH,
    KNOWLEDGE_KBCTL_UID_V1,
    KNOWLEDGE_SERVICE_GID_V1,
    RUNTIME_GID,
    RUNTIME_UID,
)
from knowledge_base.adapters.execution.knowledge_service_endpoints_runtime import (
    CONTROL_SERVICE_ENDPOINTS_BINDING_PROFILE_V1,
)
from knowledge_base.adapters.filesystem.deletion_target import (
    CAS_PUBLICATION_TARGET_BINDINGS_V1,
    GOVERNED_CONTENT_TARGET_BINDINGS_V1,
    LOCAL_DELETION_TARGET_BINDINGS_V1,
)
from knowledge_base.adapters.postgres.migrations import locked_catalog_snapshot
from knowledge_base.domain.build.build_broker import (
    IMPORT_BUILD_WORKER_GID_V1,
    IMPORT_BUILD_WORKER_UID_V1,
)
from knowledge_base.domain.execution.local_launcher import OneShotBrokerActionV1
from knowledge_base.domain.execution.task_diagnostic import task_diagnostic_profile_v1
from knowledge_base.domain.governance.control import InternalDueTaskSetV1
from knowledge_base.domain.governance.outbox import OutboxTaskTypeV1
from knowledge_base.domain.query.source_freshness import FRESHNESS_POLICY_V1
from scripts.docs.knowledge_base.candidate.entrypoint_layout import require_candidate_naming_profile
from scripts.docs.knowledge_base.candidate.infrastructure_contracts import validate_infrastructure_contracts
from scripts.docs.knowledge_base.candidate.local_command_access import validate_command_connection_identity
from scripts.docs.knowledge_base.candidate.secret_files import validate_secret_file_contracts
from scripts.docs.knowledge_base.candidate.task_receipts import validate_task_receipts
from scripts.docs.knowledge_base.schema.primitives import (
    KnowledgeContractError,
    json_values_equal_exact_type,
    require_mapping,
    require_nonempty_string,
    require_sequence,
    resolve_json_pointer,
)


def _strings(value: Any, *, label: str, allow_empty: bool = False) -> tuple[str, ...]:
    """读取无重复字符串数组，不复制候选锁中的具体允许值。"""

    items = require_sequence(value, label=label)
    if (not allow_empty and not items) or any(not isinstance(item, str) or not item for item in items):
        raise KnowledgeContractError(f"{label} 必须是字符串数组")
    if len(items) != len(set(items)):
        raise KnowledgeContractError(f"{label} 不得包含重复值")
    return tuple(items)


def _require_oneshot_hardening(profile: Mapping[str, Any], *, label: str) -> None:
    """验证一次性任务共有的隔离属性及有界资源，不复制批准资源数值。

    未声明 privileged 使用默认禁用；显式声明必须是布尔 false。进程数、运行
    期限和已声明 tmpfs 容量必须是正整数，拒绝无界值和数字等值的错误类型。
    """

    if any(profile.get(field) is not True for field in ("init", "read_only_rootfs", "no_new_privileges")):
        raise KnowledgeContractError(f"{label} 缺少一次性任务硬化属性")
    if "privileged" in profile and profile["privileged"] is not False:
        raise KnowledgeContractError(f"{label} 不得取得特权")
    if profile.get("restart_policy") != "no" or profile.get("cap_drop") != ["ALL"]:
        raise KnowledgeContractError(f"{label} 必须禁用重启并删除全部 capability")
    for field in ("pids_limit", "maximum_runtime_seconds"):
        value = profile.get(field)
        if type(value) is not int or value < 1:
            raise KnowledgeContractError(f"{label}/{field} 必须是正 JSON 整数")
    if "temporary_storage" in profile:
        temporary = require_mapping(profile["temporary_storage"], label=f"{label}/temporary_storage")
        capacity = temporary.get("size_mib")
        if type(capacity) is not int or capacity < 1:
            raise KnowledgeContractError(f"{label}/temporary_storage/size_mib 必须是正 JSON 整数")


def _validate_release_projection(root: Mapping[str, Any], fixed_policies: Mapping[str, Any]) -> str:
    """从评测任务自身推导部署投影，避免在检查器复制固定参数。"""

    policy = require_mapping(fixed_policies.get("version_evaluation"), label="release evaluation")
    execution = require_mapping(policy.get("execution"), label="release evaluation/execution")
    profile = require_mapping(execution.get("task_profile"), label="release evaluation/task_profile")
    task_code = require_nonempty_string(profile.get("task_code"), label="release task_code")
    _require_oneshot_hardening(profile, label=task_code)
    if profile.get("external_security_credential_input_forbidden") is not True:
        raise KnowledgeContractError("评测任务不得接收外部安全凭据")
    _strings(profile.get("allowed_flow_codes"), label=f"{task_code}/allowed_flow_codes")
    _strings(profile.get("file_secret_ids"), label=f"{task_code}/file_secret_ids")
    if execution.get("management_command_forbidden") is not True:
        raise KnowledgeContractError("评测只允许内部一次性任务，不得恢复管理命令")

    services = require_mapping(
        require_mapping(fixed_policies.get("deployment"), label="deployment").get("services"),
        label="deployment/services",
    )
    service = require_mapping(services.get(task_code), label=f"deployment/services/{task_code}")
    pointer = service.get("task_profile_ref")
    if (
        set(service) != {"task_profile_ref"}
        or not isinstance(pointer, str)
        or resolve_json_pointer(root, pointer, label=f"{task_code}/task_profile_ref") is not profile
    ):
        raise KnowledgeContractError("评测服务只能直接引用唯一任务配置，不得复制运行参数")
    return task_code


def _iter_mount_authority_leaves(
    profiles: Mapping[str, Any],
) -> Iterator[tuple[str, Mapping[str, Any]]]:
    """按唯一结构入口读取直接配置或单层意图叶节点，不按配置名称选择检查范围。

    意图容器只能携带选择器元数据，且必须包含至少一个叶节点；连接、Secret、
    挂载与凭据权限只能属于叶节点，叶节点不得再声明 intent_bindings。
    """

    selector_fields = {"command_family_code", "intent_selector_code", "state_change_intent_category_codes"}
    for profile_id, raw_profile in profiles.items():
        require_nonempty_string(profile_id, label="kbctl/mount_profiles 配置名称")
        label = f"kbctl/mount_profiles/{profile_id}"
        profile = require_mapping(raw_profile, label=label)
        if "intent_bindings" not in profile:
            yield label, profile
            continue
        if set(profile) - selector_fields - {"intent_bindings"}:
            raise KnowledgeContractError(f"{label} 意图容器只能声明选择器元数据，权限必须位于叶节点")
        for field in selector_fields & profile.keys():
            if field == "state_change_intent_category_codes":
                _strings(profile[field], label=f"{label}/{field}")
            else:
                require_nonempty_string(profile[field], label=f"{label}/{field}")
        bindings = require_mapping(profile["intent_bindings"], label=f"{label}/intent_bindings")
        if not bindings:
            raise KnowledgeContractError(f"{label}/intent_bindings 必须包含至少一个权限叶节点")
        for intent_id, raw_intent in bindings.items():
            require_nonempty_string(intent_id, label=f"{label}/intent_bindings 意图名称")
            intent_label = f"{label}/intent_bindings/{intent_id}"
            intent = require_mapping(raw_intent, label=intent_label)
            if "intent_bindings" in intent:
                raise KnowledgeContractError(f"{intent_label} 权限叶节点不得继续嵌套 intent_bindings")
            yield intent_label, intent


def _validate_internal_maintenance(profiles: Mapping[str, Any], *, services: Mapping[str, Any]) -> None:
    """逐项核对三个内部命令叶，只授予构建收口所需的规范正文只读挂载。

    参数:
        profiles（Mapping[str, Any]）表示同一 kbctl 服务的挂载配置登记。

    异常:
        KnowledgeContractError: 命令叶、任务集合、数据库凭据或正文挂载不属于固定闭集时抛出。
    """

    maintenance = require_mapping(profiles.get("internal_maintenance"), label="kbctl/internal_maintenance")
    if set(maintenance) != {"command_family_code", "intent_selector_code", "intent_bindings"} or (
        maintenance.get("command_family_code") != "internal_maintenance"
        or maintenance.get("intent_selector_code") != "exact_registered_internal_command_code_fail_closed"
    ):
        raise KnowledgeContractError("内部维护配置只能按受信内部命令选择单层权限叶")
    bindings = require_mapping(maintenance.get("intent_bindings"), label="internal_maintenance/intent_bindings")
    commands = (
        ("run_due", "run-due"),
        ("import_processing", "process-import-package"),
        ("knowledge_build_finalization", "process-knowledge-version-build"),
    )
    if set(bindings) != {intent_id for intent_id, _ in commands}:
        raise KnowledgeContractError("内部维护必须恰含固定的到期、资料处理和构建收口三个权限叶")
    for intent_id, command_code in commands:
        expected: dict[str, object] = {
            "command_code": command_code,
            "content_volume_mounts": [],
            "read_write_mounts": [],
            "allowed_flow_codes": ["kbctl->kb-postgres:5432:control"],
            "file_secret_ids": ["postgres_control_service_credentials"],
            "external_security_credential_input_forbidden": True,
            "schedule_source": "database_due_rows",
        }
        if intent_id == "run_due":
            expected["allowed_task_codes"] = [item.value for item in InternalDueTaskSetV1]
        elif intent_id == "knowledge_build_finalization":
            tei = require_mapping(services.get("kb-tei"), label="services/kb-tei")
            model_mounts = require_sequence(tei.get("mounts"), label="kb-tei/mounts")
            if len(model_mounts) != 1:
                raise KnowledgeContractError("构建收口只能复用已核 TEI 的唯一模型")
            model_mount = require_mapping(model_mounts[0], label="kb-tei/mount")
            expected["content_volume_mounts"] = [
                {
                    "host_source": str(KNOWLEDGE_CANONICAL_ROOT_PATH),
                    "container_target": str(KNOWLEDGE_CANONICAL_ROOT_PATH),
                    "read_only": True,
                },
                {"host_source": model_mount.get("host_source"),
                 "container_target": model_mount.get("container_target"), "read_only": True},
            ]
            expected["runtime_binding_mounts"] = [{
                "host_source": str(
                    KNOWLEDGE_KBCTL_CONTEXT_ROOT_PATH
                    / "<invocation_ref>"
                    / KNOWLEDGE_BUILD_FINALIZATION_TOKENIZER_BINDING_PATH.name
                ),
                "container_target": str(KNOWLEDGE_BUILD_FINALIZATION_TOKENIZER_BINDING_PATH),
                "read_only": True,
                "owner_uid": KNOWLEDGE_KBCTL_UID_V1,
                "owner_gid": KNOWLEDGE_SERVICE_GID_V1,
                "mode": f"{KNOWLEDGE_CONTROL_BINDING_FILE_MODE_V1:04o}",
                "context_binding_code": "sha256_complete_launcher_context_canonical_bytes",
                "cleanup_code": "same_invocation_context_directory_exact_file",
            }]
        actual = require_mapping(bindings.get(intent_id), label=f"internal_maintenance/{intent_id}")
        if not json_values_equal_exact_type(actual, expected):
            raise KnowledgeContractError(f"内部命令 {intent_id} 必须使用其固定权限叶，不能混入其他命令权限")


def _validate_kbctl_and_qdrant_tasks(
    root: Mapping[str, Any],
    fixed_policies: Mapping[str, Any],
    release_task: str,
) -> None:
    """验证外部命令只访问 PostgreSQL，Qdrant 管理由内部任务承担。"""

    deployment = require_mapping(fixed_policies.get("deployment"), label="deployment")
    services = require_mapping(deployment.get("services"), label="deployment/services")
    kbctl = require_mapping(services.get("kbctl"), label="deployment/services/kbctl")
    endpoint_ref = "#/fixed_policies/local_command_access/service_endpoints_binding"
    expected_endpoint_binding = {
        key: list(value) if key == "field_names" and isinstance(value, tuple) else value
        for key, value in CONTROL_SERVICE_ENDPOINTS_BINDING_PROFILE_V1.items()
    }
    if (
        kbctl.get("service_endpoints_binding_ref") != endpoint_ref
        or not json_values_equal_exact_type(resolve_json_pointer(root, endpoint_ref), expected_endpoint_binding)
    ):
        raise KnowledgeContractError("kbctl 固定端点绑定必须重证同一调用并随 context 精确清理")
    _require_oneshot_hardening(kbctl, label="kbctl")
    if kbctl.get("entrypoint") != "kbctl" or kbctl.get("launcher_binding_id") != "knowledge-local-command-launcher":
        raise KnowledgeContractError("kbctl 必须由唯一受控启动器执行")
    if kbctl.get("direct_container_invocation_forbidden") is not True:
        raise KnowledgeContractError("kbctl 必须拒绝绕过启动器直接运行")
    if kbctl.get("mount_profile_mix_forbidden") is not True:
        raise KnowledgeContractError("kbctl 每次只能选择一个与命令意图匹配的挂载配置")
    flows = _strings(kbctl.get("allowed_flow_codes"), label="kbctl/allowed_flow_codes")
    secrets = _strings(kbctl.get("file_secret_ids"), label="kbctl/file_secret_ids")
    validate_command_connection_identity(
        root, fixed_policies, kbctl,
        service_code="kbctl", access_kind="postgres_control", label="kbctl",
    )

    profiles = require_mapping(kbctl.get("mount_profiles"), label="kbctl/mount_profiles")
    admin = require_mapping(profiles.get("administrative_control"), label="kbctl/administrative_control")
    intents = require_mapping(admin.get("intent_bindings"), label="kbctl/administrative_control/intent_bindings")
    observation = require_mapping(intents.get("observation_only"), label="kbctl/observation_only")
    require_mapping(intents.get("state_change"), label="kbctl/state_change")
    if observation.get("command_code") != "operation-status" or observation.get("request_object_forbidden") is not True:
        raise KnowledgeContractError("operation-status 必须是不构造管理请求的只读观察命令")
    for label, intent in _iter_mount_authority_leaves(profiles):
        intent_flows = _strings(intent.get("allowed_flow_codes"), label=f"{label}/allowed_flow_codes")
        intent_secrets = _strings(intent.get("file_secret_ids"), label=f"{label}/file_secret_ids")
        if intent.get("external_security_credential_input_forbidden") is not True:
            raise KnowledgeContractError(f"{label} 不得接收外部安全凭据")
        if not set(intent_flows).issubset(flows) or not set(intent_secrets).issubset(secrets):
            raise KnowledgeContractError(f"{label} 不得超出服务级连接或 Secret")
        validate_command_connection_identity(
            root, fixed_policies, intent,
            service_code="kbctl", access_kind="postgres_control", label=label,
        )

    internal = require_mapping(profiles.get("internal_backup_control"), label="kbctl/internal_backup_control")
    route_ref = require_nonempty_string(internal.get("route_registry_ref"), label="internal backup route_registry_ref")
    resolve_json_pointer(root, route_ref, label="internal backup route_registry_ref")

    _validate_internal_maintenance(profiles, services=services)

    qdrant_task_code = "kb-qdrant-control-once"
    qdrant_service = require_mapping(services.get(qdrant_task_code), label=f"deployment/services/{qdrant_task_code}")
    if set(qdrant_service) != {"task_profile_ref"}:
        raise KnowledgeContractError("Qdrant 控制服务只能引用任务配置，不得复制运行参数")
    task_profiles = require_mapping(
        deployment.get("operation_task_profiles"), label="deployment/operation_task_profiles",
    )
    qdrant = require_mapping(
        task_profiles.get(qdrant_task_code),
        label="Qdrant task profile",
    )
    task_pointer = require_nonempty_string(qdrant_service.get("task_profile_ref"), label="Qdrant task_profile_ref")
    if (
        resolve_json_pointer(root, task_pointer, label="Qdrant task_profile_ref") is not qdrant
        or qdrant.get("task_code") != qdrant_task_code
        or qdrant.get("reconciliation_diagnostic") != task_diagnostic_profile_v1(OutboxTaskTypeV1.QDRANT_CONTROL)
    ):
        raise KnowledgeContractError("Qdrant 控制服务必须引用自身唯一登记任务，不能脱离任务结果合同")
    _require_oneshot_hardening(qdrant, label=qdrant_task_code)
    validate_command_connection_identity(
        root, fixed_policies, qdrant,
        service_code=qdrant_task_code, access_kind="qdrant_management", label="qdrant control",
    )
    _validate_deletion_profiles(root, fixed_policies, services, task_profiles)

    scoped = set(_strings(deployment.get("operation_scoped_service_codes"), label="operation scoped services"))
    long_lived = set(_strings(deployment.get("long_lived_service_codes"), label="long lived services"))
    required = {"kbctl", qdrant_task_code, "kb-deletion-once", release_task}
    if not required.issubset(scoped) or required & long_lived:
        raise KnowledgeContractError("控制与评测任务必须是一次性服务，不能成为常驻服务")


def _validate_deletion_profiles(
    root: Mapping[str, Any],
    fixed_policies: Mapping[str, Any],
    services: Mapping[str, Any],
    profiles: Mapping[str, Any],
) -> None:
    """核对同一清理任务的本地、数据库和应用三叶，禁止权限合并或任意类型选择。"""
    code = "kb-deletion-once"
    profile = require_mapping(profiles.get(code), label=code)
    service = require_mapping(services.get(code), label=f"services/{code}")
    pointer = require_nonempty_string(service.get("task_profile_ref"), label=f"{code}/task_profile_ref")
    if set(service) != {"task_profile_ref"} or resolve_json_pointer(root, pointer, label=code) is not profile:
        raise KnowledgeContractError("清理任务必须使用唯一父配置")
    _require_oneshot_hardening(profile, label=code)
    if (
        profile.get("profile_selection_code")
        != "verified_task_input_target_kind_exact_leaf_parent_profile_digest_covers_all"
    ):
        raise KnowledgeContractError("清理叶必须由密封目标与完整父配置共同绑定")
    # Secret 只在精确叶中声明，父配置不得授予共享能力。
    if any(
        profile.get(field) not in (None, [])
        for field in ("read_only_mounts", "read_write_mounts", "file_secret_ids", "produced_secret_ids")
    ):
        raise KnowledgeContractError("清理父配置不得携带共享数据或凭据权限")
    leaves = require_mapping(profile.get("target_profiles"), label="deletion/target_profiles")
    if set(leaves) != {"local", "postgres", "application"}:
        raise KnowledgeContractError("清理配置只能包含三个精确叶")
    local = require_mapping(leaves["local"], label="deletion/local")
    postgres = require_mapping(leaves["postgres"], label="deletion/postgres")
    application = require_mapping(leaves["application"], label="deletion/application")
    if not json_values_equal_exact_type(
        application.get("interruption_recovery"),
        {
            "window_code": (
                "minimum_original_claimed_at_plus_300_seconds_and_original_preclaim_boottime_plus_300_seconds"
            ),
            "termination_kinds": ["deadline_exhausted", "producer_failed"],
            "required_result_fields": [
                "terminated_incomplete",
                "reconcile_only",
                "termination_kind",
                "producer_exit_code",
                "outbox_ref",
                "obligation_ref",
                "task_input_digest",
                "host_boot_id",
                "elapsed_boottime_ns",
                "producer_container_id",
                "backend_container_id",
                "gateway_container_id",
                "backend_state",
                "gateway_state",
                "application_installation_digest",
                "observed_at",
            ],
            "application_states": ["running", "exited"],
            "native_application_identity_fields": [
                "backend_service_unit",
                "gateway_service_unit",
                "backend_invocation_id",
                "gateway_invocation_id",
            ],
            "observation_action": OneShotBrokerActionV1.OBSERVE_APPLICATION_INTERRUPTION.value,
            "residual_inspection_action": OneShotBrokerActionV1.INSPECT_TASK_RESIDUAL.value,
            "terminal_authorization_function": "kb_control.read_application_terminal_task_v1",
            "space_read_gate_function": "kb_control.application_deletion_pending_v1",
            "retry_delay_seconds": 60,
            "cleanup_code": "database_terminal_authorization_then_durable_cleanup_then_original_resource_retirement",
        },
    ) or not json_values_equal_exact_type(
        application.get("result_fields"),
        [
            "application_database_identity_digest",
            "cleanup_revision",
            "completed_at",
            "deletion_obligation_ref",
            "external_record_inventory_digest",
            "logical_record_inventory_digest",
            "new_backup_safe_after",
            "physical_inventory_digest",
            "relation_rewrite_inventory_digest",
            "result_digest",
            "wal_retired_through",
        ],
    ):
        raise KnowledgeContractError("应用维护成功十一字段与终止恢复十六字段必须分开绑定原窗口和终态授权")
    for actual, expected in (
        (
            local,
            {
                "uid": 0,
                "gid": 0,
                "cap_add": ["DAC_OVERRIDE"],
                "network_addresses": [],
                "allowed_flow_codes": [],
                "file_secret_ids": [],
                "database_access_forbidden": True,
            },
        ),
        (
            application,
            {
                "uid": RUNTIME_UID,
                "gid": RUNTIME_GID,
                "cap_add": [],
                "network_addresses": [],
                "runtime_owner_source": "application_binding",
                "allowed_flow_codes": [],
                "file_secret_ids": [],
                "database_access_forbidden": True,
                "target_kinds": ["cache", "grounded_answer"],
                "required_server_context": "server_governance_context",
                "maximum_runtime_seconds": 300,
                "application_binding_ref": (
                    "#/fixed_policies/deployment/environment_paths/isolated_test/application_runtime_binding"
                ),
            },
        ),
        (
            postgres,
            {
                "uid": KNOWLEDGE_KBCTL_UID_V1,
                "gid": KNOWLEDGE_SERVICE_GID_V1,
                "cap_add": [],
                "database_role_ids": ["kb_control_service"],
                "file_secret_ids": ["postgres_control_service_credentials"],
                "database_access_forbidden": False,
            },
        ),
    ):
        if any(not json_values_equal_exact_type(actual.get(key), value) for key, value in expected.items()):
            raise KnowledgeContractError("本地清理与 PostgreSQL 控制能力必须严格分离")
    local_bindings = dict(LOCAL_DELETION_TARGET_BINDINGS_V1)
    governed_bindings = dict(GOVERNED_CONTENT_TARGET_BINDINGS_V1)
    local_kinds = set(local_bindings)
    if (
        set(_strings(local.get("target_kinds"), label="deletion/local/target_kinds"))
        != local_kinds | set(governed_bindings) | set(CAS_PUBLICATION_TARGET_BINDINGS_V1)
        or not json_values_equal_exact_type(local.get("target_bindings"), local_bindings)
        or not json_values_equal_exact_type(
            local.get("cas_publication_target_bindings"), dict(CAS_PUBLICATION_TARGET_BINDINGS_V1)
        )
    ):
        raise KnowledgeContractError("本地清理类型及精确位置必须完整对应")
    if not json_values_equal_exact_type(
        local.get("governed_target_bindings"), governed_bindings
    ) or not json_values_equal_exact_type(
        local.get("governed_cas_owner"),
        {
            "uid": IMPORT_BUILD_WORKER_UID_V1,
            "gid": IMPORT_BUILD_WORKER_GID_V1,
            "directory_mode": "0700",
            "file_mode": "0400",
        },
    ):
        raise KnowledgeContractError("治理 CAS 与逐副本证据必须使用固定位置及原有所有者")
    if set(_strings(postgres.get("target_kinds"), label="deletion/postgres/target_kinds")) != {
        "postgres_relation",
        "postgres_wal",
        "identifier_alias",
    }:
        raise KnowledgeContractError("数据库清理只能选择登记的三类物理义务")
    validate_command_connection_identity(
        root, fixed_policies, postgres, service_code=code, access_kind="postgres_control", label="postgres deletion"
    )


def _validate_real_data_qualification(fixed_policies: Mapping[str, Any]) -> None:
    """验证真实数据资格阈值内部自洽，不在代码中复制批准数字。"""

    policy = require_mapping(fixed_policies.get("version_evaluation"), label="release evaluation")
    qualification = require_mapping(policy.get("representative_real_dataset_qualification"), label="real dataset")
    if qualification.get("schema_id") != "RepresentativeRealDatasetQualificationV1":
        raise KnowledgeContractError("真实数据资格结构版本不一致")
    total = qualification.get("minimum_total_samples")
    if isinstance(total, bool) or not isinstance(total, int) or total < 1:
        raise KnowledgeContractError("真实数据最少样本数必须为正整数")
    for field, value in qualification.items():
        if not field.startswith("minimum_") or field == "minimum_total_samples":
            continue
        group = require_mapping(value, label=f"real dataset/{field}")
        if not group or any(
            isinstance(item, bool) or not isinstance(item, int) or item < 1 or item > total
            for item in group.values()
        ):
            raise KnowledgeContractError(f"{field} 必须是未超过总样本数的正整数分组")
    if qualification.get("under_minimum_decision_code") != "reject":
        raise KnowledgeContractError("未达到代表性数据要求时不能接受最终交付证据")
    if qualification.get("requirement_scope") != "final_delivery_evidence":
        raise KnowledgeContractError("大样本资格只能用于最终交付证据，不得直接阻断日常知识版本")
    if qualification.get("statistical_population_representativeness_claim_allowed") is not False:
        raise KnowledgeContractError("首个真实数据集不得宣称代表统计总体")


def _validate_database_call_boundary(root: Mapping[str, Any], fixed_policies: Mapping[str, Any]) -> None:
    """冻结跨 Schema 原子写入的唯一函数链和首版来源延迟外键。"""

    document_version = root.get("document_version")
    profile = require_candidate_naming_profile(document_version)
    database = require_mapping(fixed_policies.get("database_blueprint"), label="database_blueprint")
    _validate_build_inventory_contract(database)
    _validate_build_coverage_contract(database)
    _validate_import_retry_contract(database)
    _validate_build_freshness_contract(root, database)
    grants = require_mapping(database.get("object_grants"), label="database/object_grants")
    snapshot = locked_catalog_snapshot()
    for role, value in grants.items():
        declaration = require_mapping(value, label=f"grants/{role}")
        rows = [row.split("|") for row in snapshot.grants if row.startswith(str(role) + "|")]
        if "function_execute" in declaration and declaration["function_execute"] != sorted(
            row[2] for row in rows if row[1] == "FUNCTION" and row[3] == "EXECUTE"
        ):
            raise KnowledgeContractError("数据库合同函数授权与实际服务能力不一致")
        if "table_privileges" in declaration:
            expected = {name: sorted(row[3] for row in rows if row[1] == "TABLE" and row[2] == name)
                        for name in sorted({row[2] for row in rows if row[1] == "TABLE"})}
            if declaration["table_privileges"] != expected:
                raise KnowledgeContractError("数据库合同表授权与实际服务能力不一致")
        if "view_select" in declaration and declaration["view_select"] != sorted(
            row[2] for row in rows if row[1] == "VIEW" and row[3] == "SELECT"
        ):
            raise KnowledgeContractError("数据库合同视图授权与实际服务能力不一致")
        for field, privilege in (("column_selects", "SELECT"), ("column_references", "REFERENCES")):
            if field not in declaration:
                continue
            selected_columns: dict[str, list[str]] = {}
            for row in rows:
                if row[1] == "COLUMN" and row[3] == privilege:
                    relation, column = row[2].rsplit("(", 1)
                    selected_columns.setdefault(relation, []).append(column.removesuffix(")"))
            declared_columns = require_mapping(declaration[field], label=f"grants/{role}/{field}")
            if {
                name: sorted(_strings(columns, label=f"{field}/{name}"))
                for name, columns in declared_columns.items()
            } != {name: sorted(columns) for name, columns in selected_columns.items()}:
                raise KnowledgeContractError(f"数据库合同列级 {privilege} 授权与实际服务能力不一致")
    control_owner = require_mapping(grants.get("kb_control_owner"), label="grants/kb_control_owner")
    catalog_owner = require_mapping(grants.get("kb_catalog_owner"), label="grants/kb_catalog_owner")
    import_build_service = require_mapping(
        grants.get(profile.import_build_service_role),
        label=f"grants/{profile.import_build_service_role}",
    )
    if (
        control_owner.get("schema_usage") != ["kb_catalog"]
        or not {"table_privileges", "view_select", "column_references"} <= control_owner.keys()
        or any(set(privileges) - {"INSERT", "SELECT"} for privileges in control_owner["table_privileges"].values())
        or "column_references" not in catalog_owner
        or catalog_owner.get("schema_usage") != ["kb_control"]
    ):
        raise KnowledgeContractError("跨 Schema 访问必须登记视图和外键列，控制 owner 的直接表权限仅限读取与追加")
    if import_build_service.get("schema_usage") != ["kb_control"]:
        raise KnowledgeContractError("资料导入与构建服务不得直接访问目录 Schema")

    relationships = require_mapping(
        database.get("controlled_schema_relationships"),
        label="database/controlled_schema_relationships",
    )
    rights = require_mapping(relationships.get("rights_persistence"), label="database/rights_persistence")
    if rights.get(profile.rights_lookup_field) != profile.rights_lookup_relation:
        raise KnowledgeContractError("权利依据读取必须使用当前版本登记的唯一 PostgreSQL 关系")
    if rights.get("lookup_record_kinds") != {
        "source_version": "source_version",
        "rights_basis": "source_rights_basis",
        "rights_declaration": "source_rights_declaration",
        "source_lineage": "source_lineage",
    } or rights.get("lookup_key_fields") != [
        "space_ref",
        "import_package_ref",
        "source_ref",
        "source_version_ref",
        "rights_basis_ref",
        "rights_declaration_ref",
        "source_lineage_ref",
    ] or rights.get("rights_effective_at_source_path") != "SourceRightsBasis.valid_from":
        raise KnowledgeContractError("固定合同的权利读取必须锁定安全视图记录种类、完整键和 valid_from 来源")
    source_pair = require_mapping(
        relationships.get("source_first_version_deferred_pair"),
        label="controlled_schema_relationships/source_first_version_deferred_pair",
    )
    if source_pair != {
        "current_version_foreign_key_fields": ["space_ref", "source_ref", "current_source_version_ref"],
        "current_version_referenced_fields": ["space_ref", "source_ref", "source_version_ref"],
        "source_version_foreign_key_fields": ["space_ref", "source_ref"],
        "source_version_referenced_fields": ["space_ref", "source_ref"],
        "foreign_key_code": "both_deferrable_initially_deferred",
        "first_version_transaction_code": (
            "insert_source_and_first_source_version_in_same_transaction_then_validate_on_commit"
        ),
        "failure_codes": ["cross_space_reference", "current_version_not_owned_by_source", "dangling_reference"],
    }:
        raise KnowledgeContractError("source 与首个 source_version 必须用同事务双向延迟复合外键建链")


def _validate_import_retry_contract(database: Mapping[str, Any]) -> None:
    """要求同一失败包通过新操作重试，并保持原操作和宿主残留检查的唯一身份。

    参数:
        database（Mapping[str, Any]）表示候选锁的数据库合同对象。

    异常:
        KnowledgeContractError: 重试身份、条件更新或旧宿主检查职责与固定规则不符时抛出。
    """
    expected = {'migration_code': 'baseline.sql',
 'operation_column': 'kb_control.operation.import_retry_previous_operation_ref',
 'column_type': 'uuid',
 'nullable': True,
 'accepted_source': 'same_space_manifest_failed_retryable_package_locked_terminal_operation',
 'immutability': 'new_accept_transaction_server_derived_once_then_immutable',
 'request_identity': 'original_manifest_and_user_canonical_request_unchanged',
 'authority_field': 'retry_previous_operation_ref',
 'fresh_authority_field_presence': 'absent',
 'retry_authority_field_presence': 'required_non_null_uuidv7',
 'claim_comparison': 'same_persisted_previous_operation_and_full_package_identity_revision_cas',
 'previous_operation_retention': 'same_space_self_foreign_key_on_delete_restrict_while_referenced',
 'host_absence_targets': ['direct_owner',
                          'direct_container_sidecar',
                          'task-input/<previous_operation_ref>',
                          'content-task-broker/<previous_operation_ref>'],
 'container_label_fields': ['operation_ref', 'com.lyraflock-kb.operation-ref'],
 'previous_processing_fields': 'stage_claim_expiry_heartbeat_operation_all_null',
 'new_claim_state': 'processing/identity_check',
 'old_operation_reexecution': 'forbidden',
 'old_null_retry_identity': 'no_backfill_require_new_accepted_operation'}
    if not json_values_equal_exact_type(database.get("import_retry_contract"), expected):
        raise KnowledgeContractError("原包重试必须保持新操作与原失败证据的唯一身份")


def _validate_build_coverage_contract(database: Mapping[str, Any]) -> None:
    """核对完整材料和文档双覆盖、唯一降级清单及现有传输上限。

    参数:
        database（Mapping[str, Any]）表示冻结数据库蓝图。
    """
    expected = {
        "migration_code": "baseline.sql",
        "manifest_column": "kb_catalog.retrieval_manifest.non_retrievable_segments",
        "column_type": "bytea",
        "nullability": "not_null",
        "declaration_fields": ["schema_version", "segments"],
        "segment_fields": ["material_ref", "stable_locator_ref", "content_byte_range", "token_count", "reason_code"],
        "degradation_reason": "complete_structure_exceeds_512_tokens",
        "segment_order": "material_uuid_bytes_then_nonoverlapping_byte_range",
        "material_identity": "material_content_digest_and_validated_parent_node_byte_range",
        "document_coverage": "all_accepted_nodes_contiguous_ordinal_and_range_then_reconstructed_sha256",
        "independent_verifier": "same_locked_tokenizer_full_eligible_and_degraded_inventory",
        "statement_transport": "original_success_revoke_outbox_then_same_readonly_fd_task_input",
        "task_input_maximum_bytes": 1048576,
        "transport_overflow_action": "reject_before_state_transition_then_existing_failure_cleanup",
        "publication_tree": "same_version_attempt_sha256_tree_single_link_full_material_copies",
        "governance_projection": "non_null_manifest_source_items_to_exact_evidence_copy_references",
        "empty_eligible_action": "reject_adoption_with_existing_failure_cleanup",
    }
    if not json_values_equal_exact_type(database.get("build_coverage_contract"), expected):
        raise KnowledgeContractError("构建必须完整保存降级原字节并独立重算双覆盖，不能截断声明或扩大传输")


def _validate_build_inventory_contract(database: Mapping[str, Any]) -> None:
    """核对三类构建摘要各自独立的计算规则与预期写入摘要列。

    参数:
        database（Mapping[str, Any]）表示候选锁中数据库蓝图的完整对象。

    异常:
        KnowledgeContractError: 摘要投影、原始字段编码或初始结构约束偏离固定边界时抛出。
    """

    expected = {
        "postgres_evidence_domain": "knowledge_evidence_inventory_chain_v2",
        "evidence_projection_domain": "knowledge_qdrant_point_evidence_inventory_v3",
        "write_inventory_domain": "knowledge_qdrant_point_write_inventory_v2",
        "digest_field_bindings": [
            {
                "field_code": "retrieval_manifest.point_evidence_inventory_digest",
                "domain_code": "knowledge_qdrant_point_evidence_inventory_v3",
            },
            {
                "field_code": "retrieval_manifest.qdrant_record_inventory_digest",
                "domain_code": "knowledge_qdrant_point_write_inventory_v2",
            },
            {
                "field_code": "index_finalization_record.postgres_evidence_inventory_digest",
                "domain_code": "knowledge_evidence_inventory_chain_v2",
            },
            {
                "field_code": "index_finalization_record.expected_record_inventory_digest",
                "domain_code": "knowledge_qdrant_point_write_inventory_v2",
            },
            {
                "field_code": "index_finalization_record.qdrant_record_inventory_digest",
                "domain_code": "knowledge_qdrant_point_write_inventory_v2",
            },
        ],
        "collection_binding_code": "sha256_utf8_collection_ref",
        "ordering_code": "evidence_unit_uuid_bytes_strict_ascending",
        "uuid_encoding_code": "uuid_16_bytes",
        "digest_encoding_code": "sha256_32_bytes",
        "count_encoding_code": "nonnegative_int64_big_endian",
        "evidence_projection_field_codes": [
            "evidence_unit_ref",
            "material_ref",
            "source_ref",
            "unit_identity_digest",
            "dense_input_digest",
            "lexical_input_digest",
            "required_relations_digest",
        ],
        "write_inventory_field_codes": ["evidence_unit_ref", "point_write_digest"],
        "document_input_digest_source_code": "persisted_retrieval_input_digest_for_both_document_channels",
        "point_write_digest_source_code": "frozen_point_write_record_digest_before_dispatch",
        "retrieval_input_digest_column": {
            "relation": "kb_catalog.evidence_unit",
            "field": "retrieval_input_digest",
            "type": "bytea",
            "nullable": False,
            "length_bytes": 32,
        },
        "point_write_digest_column": {
            "relation": "kb_catalog.evidence_unit",
            "field": "point_write_digest",
            "type": "bytea",
            "nullable": False,
            "length_bytes": 32,
        },
        "migration_code": "baseline.sql",
        "comparison_code": "compare_each_inventory_independently_before_adoption",
    }
    if not json_values_equal_exact_type(database.get("build_inventory_contract"), expected):
        raise KnowledgeContractError("构建必须独立核验元数据、点证据和实际写入摘要，旧证据不能补造预期值")


def _validate_build_freshness_contract(root: Mapping[str, Any], database: Mapping[str, Any]) -> None:
    """核对构建评审真源、完整关系范围与时效摘要的唯一输入定义。

    参数:
        root（Mapping[str, Any]）表示同一候选锁和本机管理命令闭集。
        database（Mapping[str, Any]）表示数据库蓝图及其构建时效合同。

    异常:
        KnowledgeContractError: 评审存储、摘要输入或当前有效性规则偏离固定定义时抛出。
    """

    expected = {
        "digest_algorithm_code": "rfc8785_sha256",
        "source_governance_review_field_code": "source_governance_review",
        "review_member_field_codes": ["source_version_ref", "conflict_group_ref"],
        "review_order_code": "source_version_uuid_bytes_strict_ascending",
        "review_scope_code": "explicit_selected_source_versions_frozen_at_acceptance",
        "review_null_code": "operator_explicit_no_known_conflict_for_this_build",
        "review_conflict_group_minimum_members": 1,
        "rights_expiry_scope_code": "source_version_only_no_implicit_source_revocation",
        "request_maximum_bytes": 65536,
        "request_storage_column": {
            "relation": "kb_control.operation",
            "field": "build_request_canonical_bytes",
            "type": "bytea",
            "nullable": True,
        },
        "request_storage_code": (
            "authenticated_full_six_field_canonical_request_sha256_matches_operation_request_digest"
        ),
        "request_storage_mutation_code": "insert_with_new_build_operation_then_immutable",
        "missing_review_code": "old_operation_null_cannot_finalize_no_backfill",
        "universe_input_field_codes": ["schema_version", "space_ref", "knowledge_version_ref", "source_versions"],
        "universe_member_field_codes": ["source_ref", "source_version_ref"],
        "supersession_input_field_codes": [
            "schema_version",
            "space_ref",
            "knowledge_version_ref",
            "source_states",
            "lineage_declarations",
        ],
        "source_state_field_codes": [
            "source_ref",
            "source_version_ref",
            "current_source_version_ref",
            "currentness",
            "access_state",
            "conflict_group_ref",
        ],
        "source_order_code": "source_uuid_bytes_then_source_version_uuid_bytes_strict_ascending",
        "lineage_record_code": "SourceLineageRecordV1",
        "lineage_order_code": "source_version_uuid_bytes_then_source_lineage_uuid_bytes_strict_ascending",
        "lineage_scope_code": (
            "accepted_relation_graph_of_selected_sources_frozen_at_acceptance"
        ),
        "current_selection_code": (
            "explicit_selection_remains_fixed_with_current_rights_and_acl_rechecked"
        ),
        "policy": dict(FRESHNESS_POLICY_V1),
    }
    expected.update({
        "build_input_digest_domain": "knowledge_build_input_v4",
        "build_input_digest_field_codes": [
            "source_snapshot_digest", "selected_governance_digest",
            "build_profile_digest", "confirmed_build_payload_digest",
        ],
        "build_input_digest_encoding_code": "sha256_domain_utf8_then_four_sha256_32_byte_values",
        "build_input_digest_producer_code": "existing_postgresql_build_input_capture_only",
    })
    expected.update({
        "governance_storage_column": {"relation": "kb_control.operation", "field": "build_governance_snapshot",
                                      "type": "jsonb", "nullable": True},
        "governance_digest_scope_code": "snapshot_sources_and_lineages_excluding_global_access_revision",
    })
    if not json_values_equal_exact_type(database.get("build_freshness_contract"), expected):
        raise KnowledgeContractError("构建时效必须绑定本次受信请求评审、完整来源关系及固定摘要输入")
    commands = require_mapping(
        resolve_json_pointer(root, "#/fixed_policies/local_command_access/external_state_change_commands"),
        label="本机状态变更命令",
    )
    if commands.get("knowledge_version.build.v1") != {
        "payload_fields": ["build_scope", "source_governance_review"]
    }:
        raise KnowledgeContractError("构建命令绑定范围与来源评审；开发评测使用独立命令")


def validate_implementation_contracts(root: Mapping[str, Any], fixed_policies: Mapping[str, Any]) -> None:
    """执行评测、控制任务、真实数据和基础设施关系校验。

    参数:
        root（Mapping[str, Any]）表示候选锁根对象。
        fixed_policies（Mapping[str, Any]）表示候选锁中的固定策略对象。
    """

    release_task = _validate_release_projection(root, fixed_policies)
    _validate_kbctl_and_qdrant_tasks(root, fixed_policies, release_task)
    _validate_real_data_qualification(fixed_policies)
    _validate_database_call_boundary(root, fixed_policies)
    validate_task_receipts(fixed_policies)
    validate_secret_file_contracts(root, fixed_policies)
    validate_infrastructure_contracts(root, fixed_policies)
