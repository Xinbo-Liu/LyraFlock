"""按工作台事件合同核验完整后端日志，供两种工作台安装共用。"""

from collections.abc import Mapping
from datetime import datetime
from functools import partial
from typing import BinaryIO

from agent_contracts.deployment.container_application import WorkbenchContainerBindingV1
from agent_contracts.observability.phases import WORKBENCH_UPLOAD_PHASES_V1, is_runtime_phase_record_v1
from agent_contracts.observability.runtime_logs import project_workbench_log_metadata_v1
from agent_contracts.observability.service_logs import require_caddy_metadata_v1
from agent_contracts.observability.workbench import validate_workbench_failure_log_v1
from app.application.conversation.knowledge_external_inventory import ApplicationExternalDeletionObservationV1
from app.application.conversation.knowledge_log_inventory import (
    require_backend_log_metadata_v1,
    verify_application_external_log_observation_v1,
)
from knowledge_base.domain.governance.control import OperationCommandTypeV1, OperationStateV1


def verify_workbench_container_observation(
    value: Mapping[str, object],
    stream: BinaryIO | None,
    installation: WorkbenchContainerBindingV1,
    upload_device: str | None,
    upload_inode: str | None,
) -> ApplicationExternalDeletionObservationV1:
    """按原服务登记验证每条保留记录，并将上传证明固定到同一目录身份。"""
    if upload_device is None or upload_inode is None:
        raise ValueError("workbench_upload_identity_missing")
    return verify_application_external_log_observation_v1(
        value,
        stream,
        upload_identity=(upload_device, upload_inode),
        workbench_validators={
            "backend": require_workbench_backend_log,
            "gateway": partial(
                require_caddy_metadata_v1,
                config_file=installation.gateway_config_target,
                upstream=installation.gateway_upstream,
                server_names=(installation.gateway_server,),
                autosave_file="/config/caddy/autosave.json",
            ),
        },
    )


def require_workbench_backend_log(parsed: Mapping[str, object]) -> None:
    """上传阶段、账号和操作事件均须匹配已登记元数据；其他记录交由应用事件校验。"""
    if is_runtime_phase_record_v1(parsed) and parsed["phase"] in WORKBENCH_UPLOAD_PHASES_V1:
        fields = {"diagnostic", "phase", "state", "operation_ref"}
        if parsed["state"] in {"completed", "failed"} and set(parsed) == fields | {"duration_ms"}:
            return
        if parsed["phase"] != "upload_to_import_end" and parsed["state"] == "started" and set(parsed) == fields:
            return
        raise ValueError("workbench_retained_log_unregistered")
    try:
        if validate_workbench_failure_log_v1(parsed):
            return
    except ValueError:
        raise ValueError("workbench_retained_log_unregistered") from None
    try:
        require_backend_log_metadata_v1(parsed)
    except ValueError:
        if not _workbench_metadata(parsed):
            raise ValueError("workbench_retained_log_unregistered") from None


def _workbench_metadata(value: Mapping[str, object]) -> bool:
    """工作台日志只接受账户与操作元数据，不接受请求、响应或异常正文。"""
    if (
        set(value) != {"timestamp", "level", "logger", "message"}
        or value["level"] not in {"info", "warning"}
        or not isinstance(value["timestamp"], str)
        or not isinstance(value["message"], str)
    ):
        return False
    try:
        if datetime.fromisoformat(value["timestamp"]).utcoffset() is None:
            return False
    except ValueError:
        return False
    message = value["message"]
    workbench = project_workbench_log_metadata_v1(value["logger"], message)
    if workbench is not None:
        if workbench["event"] == "workbench_knowledge_operation":
            OperationCommandTypeV1(workbench["command"])
            OperationStateV1(workbench["state"])
        return True
    return False
