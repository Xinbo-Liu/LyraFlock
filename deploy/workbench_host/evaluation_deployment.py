"""部署期通过既有受控探针准备评测；选择文件只声明冻结开发集，不接受阈值或执行证据。"""

from pathlib import Path
from typing import Any

from agent_contracts.deployment.knowledge_instance import KnowledgeInstanceResourcesV1
from agent_contracts.deployment.runtime_layout import KNOWLEDGE_CANDIDATE_LOCK_PATH
from agent_contracts.foundation.strict_json import loads_strict_json
from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from deploy.workbench_host.evaluation_readiness import evaluation_calibration_ready
from host_filesystem.trusted_posix_path import read_trusted_root_regular_v1
from knowledge_base.adapters.evaluation.execution_configuration import evaluation_task_profile_v1
from knowledge_base.adapters.execution.deployment_paths import bind_isolated_deployment_paths_v1
from knowledge_base.adapters.execution.linux_launcher_proofs import run_binding_probe_v1
from knowledge_base.domain.evaluation.evaluation_target import EvaluationExecutionPurposeV1
from knowledge_base.evaluation.execution_input import CalibrationSelectionV1


def prepare_evaluation(installed: dict[str, Any], selection: CalibrationSelectionV1) -> dict[str, object]:
    """固定开发集后执行真实采集和重放，最后独立回读当前制品的发布记录。

    已就绪时应先调用只读状态入口复用证据；显式指定新开发集始终重新校准。
    耗时预算来自当前已安装候选，失败不自行重试、不启用调度。
    """
    with bind_isolated_deployment_paths_v1(
        approved_test_root=Path(installed["knowledge_root"]), run_ref=installed["knowledge_run_ref"],
        instance_resources=KnowledgeInstanceResourcesV1.from_object(installed.get("knowledge_instance_resources")),
    ) as paths:
        document = loads_strict_json(read_trusted_root_regular_v1(
            paths.host_path(Path(KNOWLEDGE_CANDIDATE_LOCK_PATH)), mode=0o444,
            maximum_bytes=1_048_576, approved_root=paths.approved_root,
        ).decode("utf-8"))
        if not isinstance(document, dict):
            raise ValueError("maintenance_evaluation_candidate_invalid")
        bindings = document.get("derived_bindings")
        binding = bindings.get("first-release-sufficiency-thresholds") if isinstance(bindings, dict) else None
        if not isinstance(binding, dict) or not isinstance(binding.get("procedure_id"), str):
            raise ValueError("maintenance_evaluation_candidate_invalid")
        profile = evaluation_task_profile_v1(document, EvaluationExecutionPurposeV1.CALIBRATION_COLLECT)
        budget = profile.get("maximum_runtime_seconds")
        if type(budget) is not int or budget <= 0:
            raise ValueError("maintenance_evaluation_candidate_invalid")
        run_binding_probe_v1(canonical_json_bytes_v1({
            "procedure_id": binding["procedure_id"], "calibration": selection.to_object(),
        }), deployment_paths=paths, timeout_seconds=budget)
    if not evaluation_calibration_ready(installed):
        raise ValueError("maintenance_evaluation_calibration_required")
    return {"action": "prepare", "calibration_ready": True, "schedule_enabled": False}
