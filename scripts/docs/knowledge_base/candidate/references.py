"""完整覆盖候选锁内部引用、所有权引用与门禁关系。"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from scripts.docs.knowledge_base.candidate.gate_contracts import validate_gate_contracts
from scripts.docs.knowledge_base.schema.primitives import (
    ContractOwnerRecord,
    KnowledgeContractError,
    has_numeric_identity_segment,
    iter_nodes,
    require_contract_id,
    require_mapping,
    require_nonempty_string,
    require_sequence,
    resolve_json_pointer,
)
from scripts.knowledge_base.import_worker_image_build_inputs import (
    ImportWorkerImageBuildInputsError,
    read_image_build_bindings_v1,
)

type _ObjectNodes = tuple[tuple[str, dict[str, Any]], ...]


def _validate_all_json_pointers(root: Mapping[str, Any]) -> _ObjectNodes:
    """解析全部同文件指针，禁止数字稳定身份，并保留本次对象节点供后续引用规则复用。"""

    objects: list[tuple[str, dict[str, Any]]] = []
    for location, value in iter_nodes(root):
        if isinstance(value, dict):
            objects.append((location, value))
        if not isinstance(value, str) or not value.startswith("#/"):
            continue
        if has_numeric_identity_segment(value):
            raise KnowledgeContractError(f"候选引用不得使用数字身份指针: {location} -> {value}")
        resolve_json_pointer(root, value, label=location)
    return tuple(objects)


def _validate_declared_registry_refs(root: Mapping[str, Any], objects: _ObjectNodes) -> None:
    """按字段语义完整覆盖组件、模型、来源、绑定和门禁引用。"""

    components = require_mapping(root.get("components"), label="components")
    models = require_mapping(root.get("model_files"), label="model_files")
    bindings = require_mapping(root.get("derived_bindings"), label="derived_bindings")
    sources = require_mapping(root.get("official_sources"), label="official_sources")
    fixed_policies = require_mapping(root.get("fixed_policies"), label="fixed_policies")
    gates = require_mapping(fixed_policies.get("gate_registry"), label="fixed_policies/gate_registry")

    for pointer, node in objects:
        for field, registry in (
            ("component_id", components),
            ("artifact_binding_id", bindings),
            ("blocking_gate_id", gates),
        ):
            value = node.get(field)
            if value is None:
                continue
            if (field == "component_id" and pointer.startswith("#/components/")) or (
                field == "blocking_gate_id" and pointer.startswith("#/fixed_policies/gate_registry/")
            ):
                continue
            if not isinstance(value, str) or value not in registry:
                raise KnowledgeContractError(f"{pointer}/{field} 引用不存在: {value}")
        for field, registry in (
            ("component_ids", components),
            ("artifact_binding_ids", bindings),
            ("official_source_ids", sources),
            ("model_file_ids", models),
            ("gate_ids", gates),
            ("required_gate_ids", gates),
            ("required_binding_ids", bindings),
        ):
            value = node.get(field)
            if value is None:
                continue
            items = require_sequence(value, label=f"{pointer}/{field}")
            if len(items) != len(set(items)):
                raise KnowledgeContractError(f"{pointer}/{field} 包含重复引用")
            missing = [item for item in items if not isinstance(item, str) or item not in registry]
            if missing:
                raise KnowledgeContractError(f"{pointer}/{field} 引用不存在: {missing}")


def _validate_source_subjects(root: Mapping[str, Any]) -> None:
    """要求每条官方来源的稳定指针与主体类型、主体标识指向同一对象。"""

    sources = require_mapping(root.get("official_sources"), label="official_sources")
    component_subjects: set[str] = set()
    for source_id, raw_source in sources.items():
        source = require_mapping(raw_source, label=f"official_sources/{source_id}")
        kind = require_nonempty_string(source.get("subject_kind"), label=f"official_sources/{source_id}/subject_kind")
        subject_id = require_nonempty_string(source.get("subject_id"), label=f"official_sources/{source_id}/subject_id")
        pointer = require_nonempty_string(
            source.get("artifact_pointer"),
            label=f"official_sources/{source_id}/artifact_pointer",
        )
        target = resolve_json_pointer(root, pointer, label=f"official_sources/{source_id}/artifact_pointer")
        if kind == "component":
            component_subjects.add(subject_id)
            prefix = f"#/components/{subject_id.replace('~', '~0').replace('/', '~1')}"
            if pointer != prefix and not pointer.startswith(prefix + "/"):
                raise KnowledgeContractError(f"官方来源 {source_id} 的组件主体与指针不一致")
        elif kind == "derived_binding":
            prefix = f"#/derived_bindings/{subject_id.replace('~', '~0').replace('/', '~1')}"
            if pointer != prefix and not pointer.startswith(prefix + "/"):
                raise KnowledgeContractError(f"官方来源 {source_id} 的绑定主体与指针不一致")
        elif kind == "model_file":
            record = require_mapping(target, label=pointer)
            if f"sha256:{record.get('sha256')}" != subject_id:
                raise KnowledgeContractError(f"官方来源 {source_id} 的模型摘要主体与指针不一致")
            component_id = record.get("component_id")
            if isinstance(component_id, str):
                component_subjects.add(component_id)
        elif kind == "fixed_policy":
            if not pointer.startswith("#/fixed_policies/") or not subject_id.startswith(pointer.split("/")[2] + "."):
                raise KnowledgeContractError(f"官方来源 {source_id} 的策略主体与指针不一致")
        else:
            raise KnowledgeContractError(f"官方来源 {source_id} 使用未知 subject_kind: {kind}")
    components = require_mapping(root.get("components"), label="components")
    missing = sorted(set(components) - component_subjects, key=lambda item: item.encode("utf-8"))
    if missing:
        raise KnowledgeContractError(f"组件缺少反向官方来源: {missing}")


def _validate_binding_relations(root: Mapping[str, Any]) -> None:
    """校验绑定输入、唯一过程及其门禁引用。"""

    bindings = require_mapping(root.get("derived_bindings"), label="derived_bindings")
    fixed_policies = require_mapping(root.get("fixed_policies"), label="fixed_policies")
    procedures: dict[str, str] = {}
    for binding_id, raw_binding in bindings.items():
        binding = require_mapping(raw_binding, label=f"derived_bindings/{binding_id}")
        procedure = require_nonempty_string(
            binding.get("procedure_id"), label=f"derived_bindings/{binding_id}/procedure_id"
        )
        previous = procedures.setdefault(procedure, binding_id)
        if previous != binding_id:
            raise KnowledgeContractError(f"绑定 {previous} 与 {binding_id} 复用了 procedure_id: {procedure}")
        inputs = require_sequence(
            binding.get("input_identity_refs"), label=f"derived_bindings/{binding_id}/input_identity_refs"
        )
        if len(inputs) != len(set(inputs)):
            raise KnowledgeContractError(f"绑定 {binding_id} 包含重复输入身份")
        for input_pointer in inputs:
            if not isinstance(input_pointer, str):
                raise KnowledgeContractError(f"绑定 {binding_id} 的输入身份必须是 JSON Pointer")
            resolve_json_pointer(root, input_pointer, label=f"derived_bindings/{binding_id}/input_identity_refs")
    try:
        read_image_build_bindings_v1(root)
    except ImportWorkerImageBuildInputsError as error:
        raise KnowledgeContractError(f"镜像构建绑定不能由实际读取器使用：{error}") from None
    validate_gate_contracts(root, fixed_policies)


def _validate_owners(
    root: Mapping[str, Any],
    objects: _ObjectNodes,
    owners: Mapping[str, ContractOwnerRecord],
    owner_anchor_targets: Mapping[str, frozenset[str]],
) -> None:
    """要求每个候选 owner 合同命中注册表，锚点只由注册表保存。"""

    for pointer, node in objects:
        if "owner_contract_id" not in node:
            continue
        contract_id = require_contract_id(node["owner_contract_id"], label=f"{pointer}/owner_contract_id")
        if contract_id not in owners:
            raise KnowledgeContractError(f"{pointer} 引用未登记 owner 合同: {contract_id}")
        if "owner_anchor" in node:
            raise KnowledgeContractError(f"{pointer} 不得重复 owner 注册表锚点")
        if pointer.startswith("#/fixed_policies/") and pointer.count("/") == 2:
            policy_id = pointer.rsplit("/", 1)[-1]
            registry = require_mapping(
                require_mapping(root.get("fixed_policies"), label="fixed_policies").get("policy_registry"),
                label="fixed_policies/policy_registry",
            )
            navigation = require_mapping(registry.get(policy_id), label=f"policy_registry/{policy_id}")
            if navigation.get("owner_contract_id") != contract_id:
                raise KnowledgeContractError(f"{pointer} 与 policy_registry 的 owner 不一致")
        registered = owner_anchor_targets.get(contract_id, frozenset())
        if not registered:
            raise KnowledgeContractError(f"{contract_id} 的 owner 锚点未由注册表解析")


def validate_candidate_references(
    root: Mapping[str, Any],
    *,
    owners: Mapping[str, ContractOwnerRecord],
    owner_anchor_targets: Mapping[str, frozenset[str]],
) -> None:
    """执行候选锁全部稳定引用与跨文档所有权校验。

    参数:
        root（Mapping[str, Any]）表示候选锁根对象。
        owners（Mapping[str, ContractOwnerRecord]）表示合同编号到唯一所有者记录的映射。
        owner_anchor_targets（Mapping[str, frozenset[str]]）表示已由文档解析的所有者锚点集合。
    """

    # 各组规则按调用顺序校验并报告首个错误；遍历结果仅在单次调用内复用，下次校验重新读取整棵对象树。
    objects = _validate_all_json_pointers(root)
    _validate_declared_registry_refs(root, objects)
    _validate_source_subjects(root)
    _validate_binding_relations(root)
    _validate_owners(root, objects, owners, owner_anchor_targets)
