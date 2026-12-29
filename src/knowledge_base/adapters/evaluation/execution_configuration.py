"""从同一候选与安装目录能力解析评测网络和只读挂载，供启动规格及实际容器核对共用。"""

from collections.abc import Mapping
from pathlib import Path

from agent_contracts.deployment.runtime_layout import (
    KNOWLEDGE_EMBEDDING_INSTANCE_PATH,
    KNOWLEDGE_EVALUATION_POLICY_PATH,
)
from agent_contracts.knowledge.primitives import require_uuidv7_v1
from knowledge_base.adapters.embedding_instance import effective_candidate_v1
from knowledge_base.adapters.execution.deployment_paths import DeploymentPathsV1
from knowledge_base.adapters.query.tokenizer_runtime_binding import tokenizer_binding_from_candidate_v1
from knowledge_base.domain.evaluation.evaluation_target import EvaluationExecutionPurposeV1

EVALUATION_PURPOSE_LABEL_V1 = "com.lyraflock-kb.evaluation-purpose"


def _object(value: object) -> Mapping[str, object]:
    """机器合同缺少对象时拒绝，不用空配置放宽固定运行边界。"""
    if not isinstance(value, Mapping):
        raise ValueError("evaluation deployment configuration invalid")
    return value


def evaluation_task_profile_v1(
    document: Mapping[str, object], purpose: EvaluationExecutionPurposeV1,
) -> Mapping[str, object]:
    """按已绑定用途选择输入能力；校准只覆写闭合的读权限，不增加第二份资源或硬化配置。"""
    if type(purpose) is not EvaluationExecutionPurposeV1:
        raise ValueError("evaluation purpose invalid")
    policies = _object(document["fixed_policies"])
    execution = _object(_object(policies["version_evaluation"])["execution"])
    profile = _object(execution["task_profile"])
    if purpose is EvaluationExecutionPurposeV1.VERSION_EVALUATION:
        return profile
    inputs = _object(execution["calibration_inputs"])
    if set(inputs) != {"network_addresses", "allowed_flow_codes", "read_only_mounts", "file_secret_ids"}:
        raise ValueError("calibration input capability configuration invalid")
    return {**profile, **inputs}


def evaluation_read_only_targets_v1(
    document: Mapping[str, object], purpose: EvaluationExecutionPurposeV1,
    *, paths: DeploymentPathsV1 | None = None,
) -> tuple[str, ...]:
    """启动器、宿主核验及容器读取共用同一闭合挂载集合。"""
    profile = evaluation_task_profile_v1(document, purpose)
    targets = profile["read_only_mounts"]
    if not isinstance(targets, list) or not all(isinstance(item, str) for item in targets):
        raise ValueError("evaluation mount configuration invalid")
    selected = tuple(targets)
    active = effective_candidate_v1(document, paths=paths)
    if active != document:
        release_root = tokenizer_binding_from_candidate_v1(document).container_root
        chosen_root = tokenizer_binding_from_candidate_v1(active).container_root
        if release_root not in selected:
            raise ValueError("evaluation tokenizer mount missing")
        selected = (*(chosen_root if item == release_root else item for item in selected),
                    str(KNOWLEDGE_EMBEDDING_INSTANCE_PATH))
    if len(selected) != len(set(selected)):
        raise ValueError("evaluation mount configuration duplicated")
    return selected


def evaluation_installed_configuration_v1(
    document: Mapping[str, object], paths: DeploymentPathsV1, purpose: EvaluationExecutionPurposeV1,
) -> dict[str, object]:
    """只从已核候选派生宿主来源；原 outbox 占位由启动器随后按 UUID 绑定，不接受自由路径。"""
    paths.require_unchanged()
    active = effective_candidate_v1(document, paths=paths)
    deployment = _object(_object(active["fixed_policies"])["deployment"])
    profile = evaluation_task_profile_v1(document, purpose)
    networks = profile["network_addresses"]
    if paths.instance_resources is not None:
        networks = [
            *(f"{network}:{address}" for network, address in paths.service_endpoints.evaluation_network_addresses_v1),
        ]
        if purpose is EvaluationExecutionPurposeV1.VERSION_EVALUATION:
            _subnet, _gateway, address = paths.service_endpoints.application_network_plan
            networks.insert(0, f"{paths.instance_resources.application_network}:{address}")
    if not isinstance(networks, list) or not all(isinstance(item, str) for item in networks):
        raise ValueError("evaluation network configuration invalid")
    targets = evaluation_read_only_targets_v1(document, purpose, paths=paths)
    sources = {target: str(paths.host_path(Path(target))) for target in targets}
    channel = str(_object(profile["control_channel"])["directory"])
    delivery = _object(profile["secret_delivery"])
    sources[channel] = str(paths.host_path(Path(str(delivery["directory_template"])) / "control"))
    worker = _object(_object(deployment["services"])["kb-import-build-worker"])
    mounts = worker["mounts"]
    if not isinstance(mounts, list):
        raise ValueError("evaluation tokenizer mount missing")
    model = [item for item in mounts
             if isinstance(item, Mapping) and item.get("mount_code") == "embedding_tokenizer_model"]
    if len(model) != 1:
        raise ValueError("evaluation tokenizer mount ambiguous")
    sources[str(model[0]["container_target"])] = str(paths.host_path(Path(str(model[0]["host_source"]))))
    if set(sources) != set(targets):
        raise ValueError("evaluation mount configuration mismatch")
    return {"network_addresses": networks, "read_only_sources": sources}


def evaluation_policy_source_v1(
    document: Mapping[str, object], paths: DeploymentPathsV1, run_ref: str, purpose: EvaluationExecutionPurposeV1,
) -> Path:
    """开发版本评测读取已发布策略；校准只挂载原执行私有目录中的只读阶段策略。"""
    require_uuidv7_v1(run_ref, field_name="evaluation_run_ref")
    if type(purpose) is not EvaluationExecutionPurposeV1:
        raise ValueError("evaluation purpose invalid")
    if purpose is EvaluationExecutionPurposeV1.VERSION_EVALUATION:
        return paths.host_path(Path(KNOWLEDGE_EVALUATION_POLICY_PATH))
    policies = _object(document["fixed_policies"])
    profile = _object(_object(_object(policies["version_evaluation"])["execution"])["task_profile"])
    delivery = _object(profile["secret_delivery"])
    return (
        paths.host_path(Path(str(delivery["directory_template"]).replace("<outbox_ref>", run_ref)))
        / "evaluation-policy.json"
    )
