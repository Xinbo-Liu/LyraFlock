"""密封并重读本次 kbctl 或资料导入/构建父任务使用的内部服务端点。"""

from __future__ import annotations

import hmac
from collections.abc import Mapping
from hashlib import sha256
from pathlib import Path
from types import MappingProxyType

from agent_contracts.deployment.runtime_layout import (
    KNOWLEDGE_CONTROL_BINDING_FILE_MODE_V1,
    KNOWLEDGE_KBCTL_CONTEXT_ROOT_PATH,
    KNOWLEDGE_KBCTL_UID_V1,
    KNOWLEDGE_SERVICE_GID_V1,
)
from agent_contracts.knowledge.primitives import (
    KnowledgeContractError,
    canonical_json_bytes_v1,
    decode_canonical_json_object_v1,
)
from knowledge_base.adapters.filesystem.worker_runtime_binding_file import (
    read_worker_runtime_binding_file_v1,
)
from knowledge_base.domain.build.build_broker import ImportBuildWorkerInputV1
from knowledge_base.domain.execution.local_launcher import LAUNCHER_SERVICE_ENDPOINTS_TARGET_V1, LauncherContextV1
from knowledge_base.domain.execution.service_endpoints import (
    KnowledgeServiceEndpointsV1,
)
from knowledge_base.domain.foundation.canonical import is_sha256_v1

__all__ = [
    "control_service_endpoints_binding_bytes_v1",
    "parse_control_service_endpoints_binding_v1",
    "knowledge_service_endpoints_binding_bytes_v1",
    "read_knowledge_service_endpoints_binding_v1",
]

_BINDING_PATH = Path(LAUNCHER_SERVICE_ENDPOINTS_TARGET_V1)


CONTROL_SERVICE_ENDPOINTS_BINDING_PROFILE_V1: Mapping[str, object] = MappingProxyType({
    "host_source": str(
        KNOWLEDGE_KBCTL_CONTEXT_ROOT_PATH / "<invocation_ref>" / LAUNCHER_SERVICE_ENDPOINTS_TARGET_V1.name
    ),
    "container_target": str(LAUNCHER_SERVICE_ENDPOINTS_TARGET_V1),
    "owner_uid": KNOWLEDGE_KBCTL_UID_V1,
    "owner_gid": KNOWLEDGE_SERVICE_GID_V1,
    "mode": f"{KNOWLEDGE_CONTROL_BINDING_FILE_MODE_V1:04o}",
    "read_only": True,
    "schema_version": 1,
    "field_names": ("schema_version", "launcher_context_digest", "endpoints"),
    "context_digest_code": "sha256_complete_launcher_context_canonical_bytes",
    "profile_source_code": "production_paths_or_frozen_approved_isolated_root",
    "independent_container_readback": True,
    "cleanup_code": "same_invocation_context_directory_exact_file",
})


def control_service_endpoints_binding_bytes_v1(
    endpoints: KnowledgeServiceEndpointsV1, *, context: LauncherContextV1,
) -> bytes:
    """把部署端点绑定到完整可信 launcher 上下文，不扩展原上下文 wire。

    参数:
        endpoints（KnowledgeServiceEndpointsV1）表示宿主部署能力派生的两套端点之一。
        context（LauncherContextV1）表示本次受信调用的完整上下文。

    返回:
        bytes: 只含固定版本、上下文摘要和完整端点对象的规范字节。
    """
    if not isinstance(endpoints, KnowledgeServiceEndpointsV1) or not isinstance(context, LauncherContextV1):
        raise KnowledgeContractError("control service endpoint binding input invalid")
    return canonical_json_bytes_v1({
        "schema_version": 1,
        "launcher_context_digest": "sha256:" + sha256(context.canonical_bytes).hexdigest(),
        "endpoints": endpoints.to_json_object(),
    })


def parse_control_service_endpoints_binding_v1(
    payload: bytes, *, context: LauncherContextV1,
) -> KnowledgeServiceEndpointsV1:
    """重绑同一 launcher 上下文并核全字段，拒绝旧调用、自由地址与非规范编码。

    参数:
        payload（bytes）表示已从固定只读文件稳定读取的完整字节。
        context（LauncherContextV1）表示当前容器独立读回并认证的上下文。

    返回:
        KnowledgeServiceEndpointsV1: 与该调用严格绑定的固定端点集合。
    """
    value = decode_canonical_json_object_v1(payload, field_name="control service endpoints")
    document = value.get("endpoints")
    if not isinstance(document, dict):
        raise KnowledgeContractError("control service endpoint document invalid")
    try:
        endpoints = KnowledgeServiceEndpointsV1.from_json_object(document)
    except (TypeError, ValueError):
        raise KnowledgeContractError("control service endpoint profile invalid") from None
    if not hmac.compare_digest(payload, control_service_endpoints_binding_bytes_v1(endpoints, context=context)):
        raise KnowledgeContractError("control service endpoint binding replaced")
    return endpoints


def knowledge_service_endpoints_binding_bytes_v1(
    endpoints: KnowledgeServiceEndpointsV1,
    *,
    task_input: ImportBuildWorkerInputV1,
    worker_profile_digest: str,
) -> bytes:
    """把候选解析出的闭集端点绑定到当前密封父任务和工作 profile。

    参数:
        endpoints（KnowledgeServiceEndpointsV1）表示候选合同解析出的固定内部服务端点闭集。
        task_input（ImportBuildWorkerInputV1）表示端点文件唯一服务的密封父任务输入。
        worker_profile_digest（str）表示启动器选定工作容器 profile 的 SHA-256 身份。

    返回:
        bytes: 同时绑定发布基线、父任务、工作 profile 和端点对象的规范 JSON 字节。
    """

    if not isinstance(endpoints, KnowledgeServiceEndpointsV1) or not isinstance(task_input, ImportBuildWorkerInputV1):
        raise KnowledgeContractError("knowledge service endpoint binding input invalid")
    _require_digest(worker_profile_digest)
    return canonical_json_bytes_v1(
        {
            "schema_version": 1,
            "launcher_invocation_ref": task_input.launcher_invocation_ref,
            "parent_input_digest": task_input.input_digest,
            "candidate_lock_digest": task_input.candidate_lock_digest,
            "version_manifest_digest": task_input.version_manifest_digest,
            "worker_profile_digest": worker_profile_digest,
            "endpoints": endpoints.to_json_object(),
        }
    )


def read_knowledge_service_endpoints_binding_v1(
    task_input: ImportBuildWorkerInputV1,
    *,
    path: Path = _BINDING_PATH,
) -> KnowledgeServiceEndpointsV1:
    """稳定重读固定 0400 文件并拒绝基线、父任务或端点记录换绑。

    参数:
        task_input（ImportBuildWorkerInputV1）表示必须与文件身份逐项匹配的当前密封父任务。
        path（Path）表示运行容器内由启动器只读挂载的端点绑定文件绝对路径。

    返回:
        KnowledgeServiceEndpointsV1: 通过闭集字段、规范编码和父任务重绑定的内部端点配置。
    """

    if not isinstance(task_input, ImportBuildWorkerInputV1):
        raise KnowledgeContractError("knowledge service endpoint parent input invalid")
    payload = read_worker_runtime_binding_file_v1(path)
    value = decode_canonical_json_object_v1(payload, field_name="knowledge service endpoints")
    if (
        set(value)
        != {
            "schema_version",
            "launcher_invocation_ref",
            "parent_input_digest",
            "candidate_lock_digest",
            "version_manifest_digest",
            "worker_profile_digest",
            "endpoints",
        }
        or value.get("schema_version") != 1
    ):
        raise KnowledgeContractError("knowledge service endpoint binding fields invalid")
    for name, expected in (
        ("launcher_invocation_ref", task_input.launcher_invocation_ref),
        ("parent_input_digest", task_input.input_digest),
        ("candidate_lock_digest", task_input.candidate_lock_digest),
        ("version_manifest_digest", task_input.version_manifest_digest),
    ):
        observed = value.get(name)
        if not isinstance(observed, str) or not hmac.compare_digest(observed, expected):
            raise KnowledgeContractError("knowledge service endpoint binding replaced")
    profile_digest = _require_digest(value.get("worker_profile_digest"))
    endpoints_value = value.get("endpoints")
    if not isinstance(endpoints_value, dict):
        raise KnowledgeContractError("knowledge service endpoint document invalid")
    try:
        endpoints = KnowledgeServiceEndpointsV1.from_json_object(endpoints_value)
    except (TypeError, ValueError):
        raise KnowledgeContractError("knowledge service endpoint profile invalid") from None
    if endpoints_value != endpoints.to_json_object():
        raise KnowledgeContractError("knowledge service endpoint document has unexpected fields")
    if (
        knowledge_service_endpoints_binding_bytes_v1(
            endpoints,
            task_input=task_input,
            worker_profile_digest=profile_digest,
        )
        != payload
    ):
        raise KnowledgeContractError("knowledge service endpoint binding is not canonical")
    return endpoints


def _require_digest(value: object) -> str:
    if not is_sha256_v1(value):
        raise KnowledgeContractError("worker profile digest invalid")
    return value
