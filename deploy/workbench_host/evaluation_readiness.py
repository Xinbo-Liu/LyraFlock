"""只读核验评测校准与独立暂存库登记，供宿主启动与诊断共用；不启动任务或修改调度。"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Any

from agent_contracts.deployment.knowledge_instance import KnowledgeInstanceResourcesV1
from agent_contracts.deployment.runtime_layout import (
    APPLICATION_EVALUATION_POSTGRES_SECRET_ID,
    KNOWLEDGE_BINDING_RECORD_ROOT_PATH,
    KNOWLEDGE_EVALUATION_POLICY_PATH,
    KNOWLEDGE_STATIC_SECRET_ROOT_PATH,
)
from agent_contracts.foundation.strict_json import loads_strict_json
from host_filesystem.trusted_posix_path import read_trusted_root_regular_v1
from knowledge_base.adapters.evaluation.postgres_lifecycle import require_registered_evaluation_postgres_secret
from knowledge_base.adapters.execution.deployment_paths import bind_isolated_deployment_paths_v1
from knowledge_base.adapters.filesystem.evaluation_verification import host_evaluation_calibration_is_current_v1


def require_evaluation_runtime_ready(installed: dict[str, Any], *, timeout_seconds: float = 5) -> None:
    """启用前核对独立暂存库、精确凭据和恢复/容量定时器；只读 helper 有独立短预算。"""
    try:
        if timeout_seconds <= 0:
            raise ValueError("evaluation_readiness_deadline_expired")
        with bind_isolated_deployment_paths_v1(
            approved_test_root=Path(installed["knowledge_root"]), run_ref=installed["knowledge_run_ref"],
            instance_resources=KnowledgeInstanceResourcesV1.from_object(installed.get("knowledge_instance_resources")),
        ) as paths:
            raw = bytearray(read_trusted_root_regular_v1(
                paths.host_path(Path(KNOWLEDGE_STATIC_SECRET_ROOT_PATH) / APPLICATION_EVALUATION_POSTGRES_SECRET_ID),
                mode=0o400, maximum_bytes=65_536, approved_root=paths.approved_root,
            ))
            try:
                require_registered_evaluation_postgres_secret(
                    paths, bytes(raw), timeout_seconds=min(5, timeout_seconds),
                )
            finally:
                raw[:] = b"\x00" * len(raw)
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError) as error:
        raise ValueError("maintenance_evaluation_runtime_unavailable") from error


def evaluation_calibration_ready(installed: dict[str, Any]) -> bool:
    """核对已安装策略、阈值记录与当前制品的校准结果。

    缺少策略或阈值记录、校准所用制品与当前制品不同时返回 ``False``。
    安装身份、文件读取及完整性核验异常交由调用方处理，以区分待校准与核验不可用。
    """
    with bind_isolated_deployment_paths_v1(
        approved_test_root=Path(installed["knowledge_root"]), run_ref=installed["knowledge_run_ref"],
        instance_resources=KnowledgeInstanceResourcesV1.from_object(installed.get("knowledge_instance_resources")),
    ) as paths:
        policy = paths.host_path(Path(KNOWLEDGE_EVALUATION_POLICY_PATH))
        thresholds = paths.host_path(
            Path(KNOWLEDGE_BINDING_RECORD_ROOT_PATH) / "first-release-sufficiency-thresholds.json"
        )
        for path in (policy, thresholds):
            try:
                path.lstat()
            except FileNotFoundError:
                return False
        image_record = paths.host_path(
            Path(KNOWLEDGE_BINDING_RECORD_ROOT_PATH) / "knowledge-project-service-image-digest.json"
        )
        record = loads_strict_json(read_trusted_root_regular_v1(
            image_record, mode=0o440, maximum_bytes=65_536, approved_root=paths.approved_root,
        ).decode("utf-8"))
        evidence = record.get("evidence") if isinstance(record, dict) else None
        artifact_digest = evidence.get("final_linux_amd64_manifest_digest") if isinstance(evidence, dict) else None
        if not isinstance(artifact_digest, str) or re.fullmatch(r"sha256:[0-9a-f]{64}", artifact_digest) is None:
            raise ValueError("maintenance_evaluation_image_identity_invalid")
        return host_evaluation_calibration_is_current_v1(paths, artifact_digest=artifact_digest)
