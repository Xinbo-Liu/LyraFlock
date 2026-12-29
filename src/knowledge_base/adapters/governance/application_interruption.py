"""核验应用中断的宿主身份和已采用终态，业务义务与时间关联交由领域合同检查。"""

import re
from collections.abc import Mapping

from agent_contracts.knowledge.primitives import KnowledgeContractError
from knowledge_base.domain.execution.local_launcher import OneShotTaskInputV1
from knowledge_base.domain.execution.one_shot_observation import require_one_shot_terminal_binding_v1
from knowledge_base.domain.governance.governed_deletion import require_application_interruption_binding_v1
from knowledge_base.domain.governance.outbox import OutboxTaskStateV1, OutboxTaskV1

_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")


def require_application_interruption_v1(value: Mapping[str, object], original: OneShotTaskInputV1) -> None:
    """核验密封的原执行者、应用运行身份和终止状态，再校验同一义务及双时钟。"""
    _require_host_identity(value)
    require_application_interruption_binding_v1(value, original)


def verify_one_shot_terminal_task_v1(task: OutboxTaskV1, original: OneShotTaskInputV1) -> None:
    """原终态绑定通过后，补核应用失败证明的宿主身份；不重新执行或领取任务。"""
    application_result = require_one_shot_terminal_binding_v1(task, original)
    if application_result is not None and task.state is OutboxTaskStateV1.FAILED:
        _require_host_identity(application_result)


def _require_host_identity(value: Mapping[str, object]) -> None:
    """容器与 systemd 各按自身完整身份验收，拒绝混合字段、重复实例或未知状态。"""
    native = "backend_service_unit" in value
    identity_fields = ({
        "backend_service_unit", "gateway_service_unit", "backend_invocation_id", "gateway_invocation_id",
    } if native else {"backend_container_id", "gateway_container_id"})
    expected_fields = {"terminated_incomplete", "reconcile_only", "outbox_ref", "obligation_ref",
                      "task_input_digest", "host_boot_id", "producer_container_id",
                      "application_installation_digest", "observed_at",
                      "termination_kind", "producer_exit_code", "backend_state", "gateway_state",
                      "elapsed_boottime_ns"} | identity_fields
    container_fields = ("producer_container_id",) if native else (
        "producer_container_id", "backend_container_id", "gateway_container_id",
    )
    if (set(value) != expected_fields
            or value.get("backend_state") not in ("running", "exited")
            or value.get("gateway_state") not in ("running", "exited")
            or any(not isinstance(value.get(field), str) or re.fullmatch(r"[0-9a-f]{64}", str(value[field])) is None
                   for field in container_fields)
            or len({value.get(field) for field in container_fields}) != len(container_fields)
            or not isinstance(value.get("application_installation_digest"), str)
            or _DIGEST.fullmatch(str(value["application_installation_digest"])) is None):
        raise KnowledgeContractError("application_termination_identity_invalid")
    if native and (
        any(not isinstance(value.get(name), str) or re.fullmatch(r"[A-Za-z0-9_.@-]+\.service", str(value[name])) is None
            for name in ("backend_service_unit", "gateway_service_unit"))
        or value["backend_service_unit"] == value["gateway_service_unit"]
        or any(not isinstance(value.get(name), str) or re.fullmatch(r"[0-9a-f]{32}", str(value[name])) is None
               or value[name] == "0" * 32 for name in ("backend_invocation_id", "gateway_invocation_id"))
    ):
        raise KnowledgeContractError("application_termination_service_identity_invalid")
    exit_code = value.get("producer_exit_code")
    if exit_code is not None and (type(exit_code) is not int or not 0 <= exit_code <= 255):
        raise KnowledgeContractError("application_termination_exit_invalid")
    if value.get("termination_kind") == "producer_failed" and (type(exit_code) is not int or exit_code == 0):
        raise KnowledgeContractError("application_termination_failure_unproven")
