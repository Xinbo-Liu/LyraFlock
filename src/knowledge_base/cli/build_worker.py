"""运行 broker 独占、无 argv 的资料导入/索引构建共用父工作入口。"""

from __future__ import annotations

import asyncio
import os
import sys
import time
from pathlib import Path
from typing import Final

from agent_contracts.deployment.runtime_layout import KNOWLEDGE_IMPORT_BUILD_TASK_INPUT_PATH
from agent_contracts.knowledge.primitives import KnowledgeContractError, canonical_json_bytes_v1
from agent_contracts.observability.failure_location import write_failure_location_v1
from agent_contracts.observability.phases import observe_runtime_phase_v1
from knowledge_base.adapters.filesystem.version_baseline import (
    KnowledgeContractBaselineError,
    read_runtime_version_baseline_record_v1,
)
from knowledge_base.adapters.filesystem.worker_runtime_binding_file import (
    read_worker_runtime_binding_file_v1,
)
from knowledge_base.application.build.operation_runner import (
    KnowledgeVersionBuildProcessingError,
)
from knowledge_base.application.import_processing.operation_runner import (
    ImportOperationIntegrityError,
    ImportProcessingCapabilityUnavailable,
)
from knowledge_base.domain.build.build_broker import (
    ImportBuildOperationKindV1,
    parse_import_build_worker_input_v1,
)

__all__ = ["main"]

_TASK_INPUT: Final[Path] = Path(KNOWLEDGE_IMPORT_BUILD_TASK_INPUT_PATH)


def main() -> int:
    """拒绝所有 argv，核对密封输入/基线/deadline 后延迟装配工作服务。

    返回:
        int: 成功返回 ``0``；合同失败、处理失败或能力不可用返回固定非零退出码。
    """

    try:
        if len(sys.argv) != 1:
            raise KnowledgeContractError("知识构建工作入口不接受 argv")
        task_input = parse_import_build_worker_input_v1(read_worker_runtime_binding_file_v1(_TASK_INPUT))
        baseline = read_runtime_version_baseline_record_v1()
        if (
            baseline.candidate_lock_digest != task_input.candidate_lock_digest
            or baseline.version_manifest_digest != task_input.version_manifest_digest
        ):
            raise KnowledgeVersionBuildProcessingError("knowledge_version_build_worker_baseline_mismatch")
        if _linux_boottime_ns() >= task_input.operation_deadline_boottime_ns:
            raise KnowledgeVersionBuildProcessingError("knowledge_version_build_dispatch_deadline_reached")
        if task_input.operation_kind is ImportBuildOperationKindV1.IMPORT_PACKAGE_PROCESSING:
            from knowledge_base.composition import build_import_package_worker_v1

            with observe_runtime_phase_v1("import", operation_ref=task_input.authority_binding.operation_ref):
                asyncio.run(build_import_package_worker_v1(task_input).run(task_input))
            result_code = "import_committed"
        else:
            from knowledge_base.composition import (
                build_knowledge_version_build_worker_v1,
            )
            from knowledge_base.domain.build.build_reuse import installed_file_index_profile

            with observe_runtime_phase_v1("build", operation_ref=task_input.authority_binding.operation_ref):
                worker = build_knowledge_version_build_worker_v1(
                    task_input, profile_digest=installed_file_index_profile(baseline))
                asyncio.run(worker.run(task_input))
            result_code = "revoke_requested"
        sys.stdout.buffer.write(
            canonical_json_bytes_v1(
                {
                    "schema_version": 1,
                    "operation_ref": task_input.authority_binding.operation_ref,
                    "result": result_code,
                }
            )
            + b"\n"
        )
        return 0
    except KnowledgeVersionBuildProcessingError as error:
        _write_failure(error.failure_code, error)
        return 65
    except (ImportOperationIntegrityError, ImportProcessingCapabilityUnavailable) as error:
        _write_failure("import_package_processing_failed", error)
        return 65
    except (
        KnowledgeContractBaselineError, KnowledgeContractError, OSError, RuntimeError, TypeError, ValueError,
    ) as error:
        _write_failure("knowledge_version_build_worker_unavailable", error)
        return 78


def _linux_boottime_ns() -> int:
    if os.name != "posix" or not hasattr(time, "CLOCK_BOOTTIME"):
        raise OSError("CLOCK_BOOTTIME unavailable")
    value = time.clock_gettime_ns(time.CLOCK_BOOTTIME)
    if not 0 < value <= (1 << 63) - 1:
        raise OSError("CLOCK_BOOTTIME invalid")
    return value


def _write_failure(failure_code: str, error: Exception) -> None:
    sys.stderr.buffer.write(
        canonical_json_bytes_v1({"schema_version": 1, "state": "failed", "failure_code": failure_code}) + b"\n"
    )
    write_failure_location_v1(error)
