"""宿主 broker 通过固定认证 helper 取得原操作主体的当前权限交集，隔离账号存储。"""

import os
import subprocess
from pathlib import Path

from agent_contracts.deployment.runtime_layout import KNOWLEDGE_OPERATION_AUTHORITY_HELPER_PATH
from agent_contracts.foundation.strict_json import loads_strict_json
from agent_contracts.knowledge.primitives import canonical_json_bytes_v1, require_uuidv7_v1
from host_filesystem.trusted_posix_path import read_trusted_root_regular_v1
from knowledge_base.adapters.execution.deployment_paths import DeploymentPathsV1
from knowledge_base.domain.execution.local_launcher import LocalLauncherFailure
from knowledge_base.domain.governance.management_access_context import ManagementAccessContextV1
from knowledge_base.domain.governance.outbox import require_sha256_text_v1


def resolve_operation_authority_v1(
    *, deployment_paths: DeploymentPathsV1, operation_ref: str, request_digest: str,
    timeout_seconds: float = 5.0,
) -> ManagementAccessContextV1 | None:
    """宿主按固定 helper 只读原主体的当前认证事实，不向工作器暴露连接或凭据。"""
    require_uuidv7_v1(operation_ref, field_name="operation_ref")
    require_sha256_text_v1(request_digest, field_name="request_digest")
    deployment_paths.require_unchanged()
    if not 0 < timeout_seconds <= 5.0:
        raise LocalLauncherFailure("operation_authority_deadline_invalid")
    if os.name != "posix" or os.geteuid() != 0:
        raise LocalLauncherFailure("operation_authority_host_required")
    try:
        helper = deployment_paths.host_path(Path(KNOWLEDGE_OPERATION_AUTHORITY_HELPER_PATH))
        read_trusted_root_regular_v1(helper, mode=0o750, maximum_bytes=65536)
        result = subprocess.run(
            (str(helper),), check=True, timeout=timeout_seconds,
            input=canonical_json_bytes_v1({
                "operation_ref": operation_ref, "request_digest": request_digest,
                "deployment_identity": deployment_paths.input_identity(),
            }), stdout=subprocess.PIPE,
        )
        if len(result.stdout) > 4096:
            raise ValueError("operation_authority_response_oversize")
        value = loads_strict_json(result.stdout.decode("utf-8"))
        if (not isinstance(value, dict) or set(value) != {"operation_ref", "request_digest", "authority"}
                or value["operation_ref"] != operation_ref or value["request_digest"] != request_digest
        ):
            raise ValueError("operation_authority_response_invalid")
        authority = None if value["authority"] is None else ManagementAccessContextV1.from_object(value["authority"])
        deployment_paths.require_unchanged()
        return authority
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise LocalLauncherFailure("operation_authority_unavailable") from error
