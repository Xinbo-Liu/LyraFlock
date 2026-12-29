"""验证候选锁对版本、制品、策略、关系和所有权引用的约束。"""

from __future__ import annotations

import copy
from collections.abc import Callable, Mapping
from typing import Any

import pytest

from agent_contracts.release_identity import KNOWLEDGE_BASE_CONTRACT_VERSION
from scripts.docs.knowledge_base.candidate.policy_bindings import validate_policy_bindings
from scripts.docs.knowledge_base.candidate.relations import validate_candidate_relations
from scripts.docs.knowledge_base.candidate.structure import validate_candidate_structure
from scripts.docs.knowledge_base.candidate.validator import validate_candidate_lock
from scripts.docs.knowledge_base.schema.primitives import (
    ContractOwnerRecord,
    KnowledgeContractError,
    encode_json_object,
)
from tests.unit.knowledge_base._version_test_support import FOREIGN_DOCUMENT_VERSION


def _validate(
    payload: bytes,
    owner_context: tuple[
        Mapping[str, ContractOwnerRecord],
        Mapping[str, frozenset[str]],
    ],
) -> dict[str, Any]:
    """经唯一组合入口校验当前真实候选或一个内存单点变异。"""

    owners, owner_targets = owner_context
    return validate_candidate_lock(
        payload,
        expected_document_version=KNOWLEDGE_BASE_CONTRACT_VERSION,
        owners=owners,
        owner_anchor_targets=owner_targets,
    )


def test_candidate_accepts_valid_official_source_fragments(
    owner_context: tuple[Mapping[str, ContractOwnerRecord], Mapping[str, frozenset[str]]],
    candidate_document: dict[str, Any],
) -> None:
    """官方 URL 片段只定位来源章节，其词语不改变制品、协议或合同身份。"""
    source = candidate_document["official_sources"]["qdrant-security"]
    source["url"] = source["url"].split("#", 1)[0] + "#placeholder-TBD-TODO-FIXME"

    validated = _validate(encode_json_object(candidate_document), owner_context)

    assert validated["official_sources"]["qdrant-security"]["url"] == source["url"]


@pytest.mark.parametrize("mutation", ("wrong-address", "occupied-address", "other-role", "missing-source"))
def test_candidate_backend_address_only_grants_query_reader(
    owner_context: tuple[
        Mapping[str, ContractOwnerRecord],
        Mapping[str, frozenset[str]],
    ],
    candidate_document: dict[str, Any],
    mutation: str,
) -> None:
    """独立候选地址不能漂移、冲突、缺少查询授权或把访问权授予其他登录角色。"""
    deployment = candidate_document["fixed_policies"]["deployment"]
    sources = candidate_document["components"]["postgresql-control-18.6"]["fixed_parameters"][
        "pg_hba_exact_role_sources"
    ]
    if mutation == "wrong-address":
        deployment["services"]["backend"]["candidate_network_addresses"][0] = "knowledge_data:172.30.1.70"
    if mutation == "occupied-address":
        deployment["networks"]["knowledge_data"]["members"]["kb-qdrant"] = "172.30.1.21"
    if mutation == "other-role":
        sources["kb_control_service"].append("172.30.1.21/32")
    if mutation == "missing-source":
        sources["kb_query_reader"].remove("172.30.1.21/32")
    with pytest.raises(KnowledgeContractError):
        _validate(encode_json_object(candidate_document), owner_context)


_FIXED_CONTRACT_VALIDATORS_BY_POINTER: dict[str, Callable[[Mapping[str, Any]], None]] = {
    "#/fixed_policies/binding_probe_registry/execution_contract/run_as_uid": validate_candidate_structure,
    (
        "#/fixed_policies/binding_probe_registry/execution_contract" "/caller_evidence_input_forbidden"
    ): validate_candidate_structure,
    "#/fixed_policies/binding_verification_record/verification_record_owner_uid": validate_candidate_structure,
    "#/fixed_policies/binding_verification_record/verification_record_owner_gid": validate_candidate_structure,
    "#/fixed_policies/knowledge_space/private_organization_context_required": validate_policy_bindings,
    "#/fixed_policies/knowledge_space/cross_space_sharing": validate_policy_bindings,
    (
        "#/fixed_policies/retrieval/qdrant/writer_authorization/attempt_runtime_contract" "/heartbeat_interval_seconds"
    ): validate_policy_bindings,
    (
        "#/fixed_policies/retrieval/qdrant/writer_authorization/attempt_runtime_contract"
        "/heartbeat_stale_after_seconds"
    ): validate_policy_bindings,
    (
        "#/fixed_policies/retrieval/qdrant/writer_authorization/attempt_runtime_contract"
        "/retry_requires_new_attempt_collection_and_jwt"
    ): validate_policy_bindings,
    "#/fixed_policies/public_knowledge/public_partition/scope_widening_allowed": validate_policy_bindings,
    (
        "#/fixed_policies/local_command_access/state_change_request_contract" "/additional_envelope_fields_forbidden"
    ): validate_policy_bindings,
    (
        "#/fixed_policies/local_command_access/operation_status_read_contract" "/request_object_forbidden"
    ): validate_policy_bindings,
    "#/fixed_policies/local_command_access/idempotency/immutable_operation_audit": validate_policy_bindings,
    "#/derived_bindings/knowledge-local-command-launcher/binding_contract/launcher_owner_uid": validate_policy_bindings,
    (
        "#/derived_bindings/knowledge-local-command-launcher/binding_contract" "/service_group_contract/gid"
    ): validate_policy_bindings,
    (
        "#/derived_bindings/knowledge-local-command-launcher/binding_contract"
        "/systemd_maintenance_contract/operator_group_invocation_forbidden"
    ): validate_policy_bindings,
    "#/fixed_policies/acl/current_user_access_snapshot_contract/maximum_lifetime_seconds": validate_policy_bindings,
    (
        "#/fixed_policies/acl/current_user_access_snapshot_contract" "/client_supplied_snapshot_forbidden"
    ): validate_policy_bindings,
    "#/fixed_policies/secret_files/host_static/owner_uid": validate_candidate_relations,
    "#/fixed_policies/secret_files/host_static/direct_container_bind_forbidden": validate_candidate_relations,
    "#/fixed_policies/secret_files/operation_scoped_tmpfs/owner_gid": validate_candidate_relations,
    "#/fixed_policies/secret_files/runtime_token_handoff/stdout_stderr_forbidden": validate_candidate_relations,
    "#/fixed_policies/secret_files/consumer_profiles/backend/uid": validate_candidate_relations,
    "#/fixed_policies/task_result/temporary_task_result/maximum_bytes": validate_candidate_relations,
    (
        "#/fixed_policies/api/task_result_authorization/denied_response_contains_task_content"
    ): validate_candidate_relations,
    "#/fixed_policies/api/task_result_authorization/permission_denied/http_status": validate_candidate_relations,
    (
        "#/fixed_policies/api/task_result_authorization/authorization_unavailable/http_status"
    ): validate_candidate_relations,
    "#/fixed_policies/api/task_result_revocation/automatic_resurrection_allowed": validate_candidate_relations,
    (
        "#/fixed_policies/api/task_result_revocation/permanent_deletion/independent_readback_required"
    ): validate_candidate_relations,
    "#/fixed_policies/generation/all_actual_calls_use_root_round_budget": validate_policy_bindings,
    "#/fixed_policies/generation/provider_specific_fields_in_neutral_contract_allowed": validate_policy_bindings,
    "#/fixed_policies/import_package_processing/capacity/active_package_processing/limit": validate_candidate_relations,
    (
        "#/fixed_policies/version_evaluation/artifact_store" "/raw_source_file_storage_forbidden"
    ): validate_candidate_relations,
    "#/fixed_policies/version_evaluation/execution/production_state_write_forbidden": validate_candidate_relations,
    (
        "#/fixed_policies/version_evaluation/execution/active_conversation_store_access_forbidden"
    ): validate_candidate_relations,
    "#/fixed_policies/version_evaluation/execution/management_command_forbidden": validate_candidate_relations,
    "#/fixed_policies/version_evaluation/result_contract/repeat_execution_allowed": validate_candidate_relations,
    (
        "#/fixed_policies/deployment/services/kbctl/mount_profiles/administrative_control/intent_bindings/state_change"
        "/external_security_credential_input_forbidden"
    ): validate_policy_bindings,
    (
        "#/fixed_policies/deployment/services/kbctl/mount_profiles/administrative_control/intent_bindings/state_change"
        "/canonical_request_single_file_read_only"
    ): validate_policy_bindings,
    (
        "#/fixed_policies/deployment/services/kbctl/mount_profiles/administrative_control/intent_bindings/state_change"
        "/client_source_path_mount_forbidden"
    ): validate_policy_bindings,
}


@pytest.mark.parametrize(
    "mutation",
    ("version", "structure", "artifact", "relation", "authorization_response", "owner_anchors"),
)
def test_current_contract_rejects_cross_layer_mutations(
    mutation: str,
    candidate_document: dict[str, Any],
    owner_context: tuple[
        Mapping[str, ContractOwnerRecord],
        Mapping[str, frozenset[str]],
    ],
) -> None:
    """候选锁的版本、结构、制品、策略、关系和所有权锚点均由正式入口核验。"""

    candidate = candidate_document

    if mutation == "version":
        candidate["document_version"] = FOREIGN_DOCUMENT_VERSION
    elif mutation == "structure":
        candidate.pop("official_sources")
    elif mutation == "artifact":
        artifact = next(
            component["artifact"]
            for component in candidate["components"].values()
            if component["artifact"]["kind"] == "oci_image"
        )
        artifact["oci_index_digest"] = ""
    elif mutation == "owner_anchors":
        owner_context = (owner_context[0], {})
    elif mutation == "authorization_response":
        candidate["fixed_policies"]["api"]["task_result_authorization"]["read_denial_mutates_persistent_result"] = True
    else:
        candidate["fixed_policies"]["query_resources"]["total_deadline_milliseconds"] = 1

    with pytest.raises(KnowledgeContractError):
        _validate(encode_json_object(candidate), owner_context)


@pytest.mark.parametrize("raw_number", (b"NaN", b"Infinity", b"1e400"))
def test_full_candidate_entrypoint_rejects_nonfinite_bm25_parameter(
    raw_number: bytes,
    candidate_document: dict[str, Any],
    owner_context: tuple[Mapping[str, ContractOwnerRecord], Mapping[str, frozenset[str]]],
) -> None:
    """真实候选中替换单个合法数值，证明严格 JSON 规则确实位于总入口而非孤立测试工具。"""

    candidate_document["fixed_policies"]["retrieval"]["qdrant"]["bm25_document"]["options"]["k"] = "json_number_probe"
    encoded = encode_json_object(candidate_document)
    marker = b'"json_number_probe"'
    assert encoded.count(marker) == 1
    payload = encoded.replace(marker, raw_number)
    with pytest.raises(KnowledgeContractError):
        _validate(payload, owner_context)


@pytest.mark.parametrize(
    "mutation",
    (
        "unknown-member",
        "undeclared-attachment",
        "overlapping-subnet",
        "duplicate-network-id",
        "missing-network-id",
        "unknown-network-id",
        "ambiguous-network-owner",
        "nonboolean-internal",
        "duplicate-address",
        "mixed-none",
        "missing-task-attachment",
        "malformed-address",
    ),
)
def test_candidate_relations_reject_network_graph_drift(
    mutation: str,
    candidate_document: dict[str, Any],
) -> None:
    """反向成员、地址范围与任务附加网必须同部署声明闭合，而不是只检查已列出的地址。"""

    deployment = candidate_document["fixed_policies"]["deployment"]
    networks = deployment["networks"]
    backend = deployment["services"]["backend"]
    if mutation == "unknown-member":
        networks["knowledge_data"]["members"]["unregistered-helper"] = "172.30.1.90"
    elif mutation == "undeclared-attachment":
        networks["knowledge_restore"]["members"]["backend"] = "172.30.4.5"
    elif mutation == "overlapping-subnet":
        networks["knowledge_data"]["subnet"] = "172.30.0.0/16"
    elif mutation == "duplicate-network-id":
        deployment["approved_network_ids"].append(deployment["approved_network_ids"][0])
    elif mutation == "missing-network-id":
        deployment["approved_network_ids"].pop()
    elif mutation == "unknown-network-id":
        deployment["approved_network_ids"].append("unregistered-network")
    elif mutation == "ambiguous-network-owner":
        deployment["existing_application_network_ids"].append(deployment["approved_network_ids"][0])
    elif mutation == "nonboolean-internal":
        networks["knowledge_data"]["internal"] = 1
    elif mutation == "duplicate-address":
        backend["network_addresses"].append(backend["network_addresses"][0])
    elif mutation == "mixed-none":
        backend["network_addresses"].append("none")
    elif mutation == "missing-task-attachment":
        deployment["services"]["kb-import-build-worker"].pop("network_addresses_by_task")
    else:
        backend["network_addresses"][0] = "ai_backend:999.999.999.999"
    with pytest.raises(KnowledgeContractError):
        validate_candidate_relations(candidate_document)


@pytest.mark.parametrize("ipv6", (False, True), ids=["ipv4", "ipv6"])
def test_network_closure_uses_declared_ownership_not_service_or_directory_allowlists(ipv6: bool) -> None:
    """算法允许重命名的服务与网络，并按已有应用网络声明保留非知识库成员的职责边界。"""

    from scripts.docs.knowledge_base.candidate.relations import _validate_networks

    prefix = "fd00::" if ipv6 else "10.1.1."
    subnet = "fd00::/64" if ipv6 else "10.1.1.0/24"
    deployment = {
        "no_host_ports": True,
        "approved_network_ids": [],
        "existing_application_network_ids": ["inherited"],
        "networks": {
            "inherited": {
                "subnet": subnet,
                "gateway": prefix + "1",
                "internal": False,
                "members": {"external_application": prefix + "2", "renamed_worker": prefix + "3"},
            },
        },
        "services": {"renamed_worker": {"network_addresses": ["inherited:" + prefix + "3"]}},
    }
    _validate_networks({"deployment": deployment})


@pytest.mark.parametrize("pointer", tuple(_FIXED_CONTRACT_VALIDATORS_BY_POINTER))
def test_fixed_json_contracts_reject_equal_value_with_wrong_type(
    pointer: str,
    candidate_document: dict[str, Any],
) -> None:
    """固定安全语义不能借 Python 的布尔/整数/浮点等值绕过；每例只执行实际 owner 验证层。"""

    from scripts.docs.knowledge_base.schema.primitives import resolve_json_pointer

    parent_pointer, field = pointer.rsplit("/", 1)
    parent = resolve_json_pointer(candidate_document, parent_pointer)
    original = parent[field]
    assert type(original) in (bool, int)
    replacement = int(original) if type(original) is bool else float(original)
    assert original == replacement and type(original) is not type(replacement)
    parent[field] = replacement
    with pytest.raises(KnowledgeContractError):
        _FIXED_CONTRACT_VALIDATORS_BY_POINTER[pointer](candidate_document)


def test_current_oneshot_tasks_share_one_hardening_validator(
    candidate_document: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """四类当前一次性任务都恰好经过同一个硬化入口。"""

    from scripts.docs.knowledge_base.candidate import implementation_contracts

    observed_profiles: list[Mapping[str, Any]] = []
    original = implementation_contracts._require_oneshot_hardening

    def observe(profile: Mapping[str, Any], *, label: str) -> None:
        observed_profiles.append(profile)
        original(profile, label=label)

    monkeypatch.setattr(implementation_contracts, "_require_oneshot_hardening", observe)
    validate_candidate_relations(candidate_document)

    deployment = candidate_document["fixed_policies"]["deployment"]
    expected_profiles = (
        deployment["services"]["kbctl"],
        deployment["operation_task_profiles"]["kb-qdrant-control-once"],
        deployment["operation_task_profiles"]["kb-deletion-once"],
        candidate_document["fixed_policies"]["version_evaluation"]["execution"]["task_profile"],
    )
    assert len(observed_profiles) == len(expected_profiles)
    for profile in expected_profiles:
        assert sum(observed is profile for observed in observed_profiles) == 1


@pytest.mark.parametrize(
    "profile_path",
    (
        ("database_migration",),
        ("internal_maintenance", "intent_bindings", "run_due"),
        ("internal_backup_control",),
    ),
    ids=("database_migration", "internal_maintenance", "internal_backup_control"),
)
@pytest.mark.parametrize("mutation", ("credential", "flow", "secret"))
def test_every_kbctl_mount_profile_obeys_parent_authority(
    profile_path: tuple[str, ...],
    mutation: str,
    candidate_document: dict[str, Any],
) -> None:
    """原迁移、维护命令和备份权限叶都不能扩大父服务授权。"""

    profile = candidate_document["fixed_policies"]["deployment"]["services"]["kbctl"]["mount_profiles"]
    for segment in profile_path:
        profile = profile[segment]
    if mutation == "credential":
        profile["external_security_credential_input_forbidden"] = False
    elif mutation == "flow":
        profile["allowed_flow_codes"] = ["kbctl->kb-qdrant:6333:management"]
    else:
        profile["file_secret_ids"].append("qdrant_management_api_key")
    with pytest.raises(KnowledgeContractError):
        validate_candidate_relations(candidate_document)


@pytest.mark.parametrize(
    "mutation",
    (
        "empty-container",
        "leaf-empty-bindings",
        "parent-flow",
        "parent-secret",
        "parent-credential",
        "parent-mount",
        "nested-bindings",
        "hidden-parent-authority",
    ),
)
def test_candidate_relations_reject_ambiguous_mount_authority_hierarchy(
    mutation: str,
    candidate_document: dict[str, Any],
) -> None:
    """空容器、父子混写和多层嵌套都不能把未校验权限藏在合法叶节点之外。"""

    profiles = candidate_document["fixed_policies"]["deployment"]["services"]["kbctl"]["mount_profiles"]
    administrative = profiles["administrative_control"]
    if mutation == "empty-container":
        profiles["new_command_family"] = {"intent_bindings": {}}
    elif mutation == "leaf-empty-bindings":
        maintenance = profiles["internal_maintenance"]["intent_bindings"]["run_due"]
        maintenance["intent_bindings"] = {}
    elif mutation == "parent-flow":
        administrative["allowed_flow_codes"] = ["kbctl->kb-qdrant:6333:management"]
    elif mutation == "parent-secret":
        administrative["file_secret_ids"] = ["qdrant_management_api_key"]
    elif mutation == "parent-credential":
        administrative["external_security_credential_input_forbidden"] = False
    elif mutation == "parent-mount":
        administrative["read_write_mounts"] = ["/srv/lyraflock-kb/canonical/evaluation"]
    elif mutation == "nested-bindings":
        administrative["intent_bindings"]["observation_only"]["intent_bindings"] = {
            "hidden_intent": {"file_secret_ids": ["qdrant_management_api_key"]},
        }
    else:
        administrative["hidden_authority"] = {"file_secret_ids": ["qdrant_management_api_key"]}
    with pytest.raises(KnowledgeContractError):
        validate_candidate_relations(candidate_document)


@pytest.mark.parametrize("with_intents", (False, True), ids=["direct-leaf", "intent-leaf"])
def test_candidate_relations_accept_new_mount_profile_names_with_valid_leaf_authority(
    with_intents: bool,
    candidate_document: dict[str, Any],
) -> None:
    """挂载权限按结构和父服务授权判断，新增合法配置与意图名称不依赖批准名单。"""

    profiles = candidate_document["fixed_policies"]["deployment"]["services"]["kbctl"]["mount_profiles"]
    leaf = copy.deepcopy(profiles["internal_maintenance"]["intent_bindings"]["run_due"])
    profiles["new_internal_command"] = {"intent_bindings": {"new_intent": leaf}} if with_intents else leaf
    validate_candidate_relations(candidate_document)


@pytest.mark.parametrize("task_identity", ("missing", "different", "same"))
def test_candidate_relations_reject_qdrant_service_detached_from_registered_task(
    task_identity: str,
    candidate_document: dict[str, Any],
) -> None:
    """实际部署引用不能通过无结果绑定的克隆绕开已登记任务的结果合同。"""

    deployment = candidate_document["fixed_policies"]["deployment"]
    detached = copy.deepcopy(deployment["operation_task_profiles"]["kb-qdrant-control-once"])
    detached.pop("task_result_profile_id")
    if task_identity == "missing":
        detached.pop("task_code")
    elif task_identity == "different":
        detached["task_code"] = "other-once"
    deployment["unregistered_task"] = detached
    deployment["services"]["kb-qdrant-control-once"]["task_profile_ref"] = (
        "#/fixed_policies/deployment/unregistered_task"
    )
    with pytest.raises(KnowledgeContractError):
        validate_candidate_relations(candidate_document)


@pytest.mark.parametrize("value", (False, 1, None))
def test_release_task_forbids_external_credentials_at_its_own_boundary(
    value: object,
    candidate_document: dict[str, Any],
) -> None:
    """执行策略和实际任务边界都必须拒绝外部凭据，不能只在外层文字上声明隔离。"""

    task = candidate_document["fixed_policies"]["version_evaluation"]["execution"]["task_profile"]
    task["external_security_credential_input_forbidden"] = value
    with pytest.raises(KnowledgeContractError):
        validate_candidate_relations(candidate_document)


def _oneshot_hardening_profile() -> dict[str, Any]:
    """构造只含通用一次性任务硬化字段的合法测试配置。"""

    return {
        "init": True,
        "read_only_rootfs": True,
        "no_new_privileges": True,
        "restart_policy": "no",
        "cap_drop": ["ALL"],
        "privileged": False,
        "pids_limit": 7,
        "maximum_runtime_seconds": 11,
        "temporary_storage": {"size_mib": 13},
    }


@pytest.mark.parametrize(
    ("field", "value"),
    (
        ("pids_limit", 0),
        ("pids_limit", -1),
        ("pids_limit", False),
        ("pids_limit", 1.0),
        ("maximum_runtime_seconds", 0),
        ("maximum_runtime_seconds", -1),
        ("maximum_runtime_seconds", False),
        ("maximum_runtime_seconds", 1.0),
        ("privileged", 1),
        ("privileged", "true"),
        ("privileged", 0),
        ("privileged", None),
    ),
)
def test_oneshot_hardening_rejects_invalid_resource_and_privilege_types(
    field: str,
    value: object,
) -> None:
    """共有硬化规则独立覆盖资源和特权类型，不对每个已接线任务重复相同输入矩阵。"""

    from scripts.docs.knowledge_base.candidate.implementation_contracts import _require_oneshot_hardening

    task = _oneshot_hardening_profile()
    task[field] = value
    with pytest.raises(KnowledgeContractError):
        _require_oneshot_hardening(task, label="synthetic-once")


@pytest.mark.parametrize("value", (0, -1, False, 1.0, "1024"))
def test_oneshot_hardening_rejects_invalid_tmpfs_capacity(value: object) -> None:
    """共有硬化规则独立拒绝非正整数 tmpfs 容量。"""

    from scripts.docs.knowledge_base.candidate.implementation_contracts import _require_oneshot_hardening

    task = _oneshot_hardening_profile()
    task["temporary_storage"]["size_mib"] = value
    with pytest.raises(KnowledgeContractError):
        _require_oneshot_hardening(task, label="synthetic-once")


def test_oneshot_hardening_derives_resource_values_without_an_approved_number_copy() -> None:
    """通用硬化只检查类型、正值和隔离语义，合法资源配置不受另一份批准数字约束。"""

    from scripts.docs.knowledge_base.candidate.implementation_contracts import _require_oneshot_hardening

    task = _oneshot_hardening_profile()
    _require_oneshot_hardening(task, label="renamed-task")
    del task["privileged"]
    _require_oneshot_hardening(task, label="default-no-privilege")


@pytest.mark.parametrize(("field", "extra"), (
    ("file_secret_ids", "application_evaluation_postgres"),
    ("file_secret_ids", "task_model_provider_credential"),
    ("read_only_mounts", "/etc/lyraflock-kb/task-model-provider.json"),
    ("network_addresses", "ai_backend:172.30.0.30"),
    ("allowed_flow_codes", "kb-release-evaluation-once->172.30.0.1:11434:model_gateway_private_adapter"),
))
def test_candidate_calibration_cannot_acquire_model_or_application_storage(
    owner_context: tuple[Mapping[str, ContractOwnerRecord], Mapping[str, frozenset[str]]],
    candidate_document: dict[str, Any], field: str, extra: str,
) -> None:
    """校准输入单点扩大权限必须在正式候选验证入口拒绝。"""
    candidate_document["fixed_policies"]["version_evaluation"]["execution"]["calibration_inputs"][field].append(extra)
    with pytest.raises(KnowledgeContractError, match="检索校准只允许知识查询输入"):
        _validate(encode_json_object(candidate_document), owner_context)
