"""按密封目标分派本地、知识 PostgreSQL 与应用维护，分别生成执行结果或独立观察记录。"""

from __future__ import annotations

import os
import re
import time
from collections.abc import Mapping
from dataclasses import fields
from pathlib import Path

from agent_contracts.deployment.native_application import application_context_field_names_v1
from agent_contracts.deployment.runtime_layout import (
    KNOWLEDGE_APPLICATION_HOST_OBSERVATION_PATH,
    KNOWLEDGE_APPLICATION_PRODUCER_RESULT_PATH,
)
from agent_contracts.knowledge.maintenance import ApplicationPostgresDeletionResultV1
from agent_contracts.knowledge.primitives import canonical_json_bytes_v1, decode_canonical_json_object_v1
from agent_contracts.observability.retained_streams import MAX_OBSERVATION_BYTES
from knowledge_base.adapters.filesystem.deletion_target import (
    LocalDeletionTargetError,
    LocalDeletionTargetSnapshotV1,
    observe_bound_local_target_absence_v1,
    remove_bound_local_target_v1,
)
from knowledge_base.domain.execution.local_launcher import OneShotDirectTaskTypeV1, parse_one_shot_task_input_v1
from knowledge_base.domain.execution.service_endpoints import (
    KnowledgeServiceEndpointsV1,
)
from knowledge_base.domain.governance.cas_reclaim import CasPublicationDeletionBindingV1
from knowledge_base.domain.governance.deletion import (
    DELETION_RESULT_FIELDS_V1,
    LocalDeletionBindingV1,
    deletion_profile_leaf_v1,
    local_deletion_binding_v1,
)
from knowledge_base.domain.governance.governed_deletion import GovernedContentDeletionBindingV1
from knowledge_base.ports.application_maintenance import (
    ApplicationMaintenanceInputV1,
    ApplicationMaintenanceRunnerPortV1,
)
from knowledge_base.workers.one_shot_files import (
    ONE_SHOT_INPUT_PATH_V1,
    ONE_SHOT_OBSERVATION_REQUEST_PATH_V1,
    ONE_SHOT_PRODUCER_CONTEXT_PATH_V1,
    open_fixed_worker_file_v1,
    read_fixed_worker_file_v1,
    require_worker_observation_request_v1,
    worker_result_writer_v1,
)

_PARENT = Path("/target-parent")


def run_deletion_once_v1(*, application_maintenance: ApplicationMaintenanceRunnerPortV1 | None = None) -> None:
    """以固定文件判别 producer 或 observer；两者都先核任务、profile 和实际挂载身份。

    参数:
        application_maintenance（ApplicationMaintenanceRunnerPortV1 | None）表示组合根显式注入的应用维护能力；
            缺失时拒绝 application 目标，其他目标继续使用原本地或 PostgreSQL 能力。
    """
    task_input = parse_one_shot_task_input_v1(read_fixed_worker_file_v1(ONE_SHOT_INPUT_PATH_V1, 1_048_576))
    leaf = deletion_profile_leaf_v1(task_input)
    raw_context = read_fixed_worker_file_v1(ONE_SHOT_PRODUCER_CONTEXT_PATH_V1, 65_536)
    context = decode_canonical_json_object_v1(raw_context, field_name="deletion context")
    expected_fields = {
        "schema_version",
        "producer_artifact_digest",
        "producer_profile_digest",
        "task_result_profile_id",
    }
    expected_fields |= (
        {"deletion_target", "deletion_host_lifecycle"}
        if leaf == "local"
        else application_context_field_names_v1(context)
        if leaf == "application"
        else {"postgres_endpoints"}
    )
    if (
        set(context) != expected_fields
        or type(context.get("schema_version")) is not int
        or context.get("schema_version") != 1
        or context.get("task_result_profile_id") != "deletion"
        or any(
            not isinstance(context.get(field), str) or re.fullmatch(r"sha256:[0-9a-f]{64}", str(context[field])) is None
            for field in ("producer_artifact_digest", "producer_profile_digest")
        )
    ):
        raise LocalDeletionTargetError("local_deletion_context_invalid")
    try:
        raw_request = read_fixed_worker_file_v1(ONE_SHOT_OBSERVATION_REQUEST_PATH_V1, 65_536)
    except FileNotFoundError:
        raw_request = None
    result_field_names = (
        tuple(sorted(field.name for field in fields(ApplicationPostgresDeletionResultV1)))
        if leaf == "application"
        else DELETION_RESULT_FIELDS_V1
    )
    observation_identity = None
    if raw_request is not None:
        observation_identity = require_worker_observation_request_v1(
            raw_request,
            task=task_input,
            profile_digest=str(context["producer_profile_digest"]),
            result_profile_id="deletion",
            field_names=result_field_names,
        )
    with worker_result_writer_v1(
        task=task_input,
        artifact_digest=str(context["producer_artifact_digest"]),
        result_profile_id="deletion",
        observation_identity=observation_identity,
    ) as report:
        if leaf == "application":
            if application_maintenance is None:
                raise LocalDeletionTargetError("application_maintenance_executor_unavailable")

            producer_result = (
                read_fixed_worker_file_v1(Path(KNOWLEDGE_APPLICATION_PRODUCER_RESULT_PATH), 65_536)
                if observation_identity is not None else None
            )
            with open_fixed_worker_file_v1(
                Path(KNOWLEDGE_APPLICATION_HOST_OBSERVATION_PATH), MAX_OBSERVATION_BYTES
            ) as external:
                result = application_maintenance(ApplicationMaintenanceInputV1(
                    task_input, raw_context, external, producer_result,
                )).to_object()
        elif leaf == "postgres":
            from knowledge_base.adapters.postgres.deletion import run_postgres_deletion_once_v1

            value = context["postgres_endpoints"]
            if not isinstance(value, dict):
                raise LocalDeletionTargetError("deletion_postgres_endpoints_invalid")
            endpoints = KnowledgeServiceEndpointsV1.from_json_object(value)
            if canonical_json_bytes_v1(value) != canonical_json_bytes_v1(endpoints.to_json_object()):
                raise LocalDeletionTargetError("deletion_postgres_endpoints_invalid")
            result = dict(
                run_postgres_deletion_once_v1(
                    task_input,
                    observation_only=observation_identity is not None,
                    endpoints=endpoints,
                )
            )
        else:
            binding = local_deletion_binding_v1(task_input)
            expected_lifecycle = (
                binding.host_lifecycle(task_input.host_boot_id)
                if isinstance(binding, CasPublicationDeletionBindingV1)
                else {
                    "source_code": "current_host_space_parent_absence",
                    "host_boot_id": task_input.host_boot_id,
                    "space_ref": binding.space_ref,
                    "governance_operation_ref": binding.governance_operation_ref,
                    "direct_owners_absent": True,
                    "all_parent_containers_absent": True,
                    "live_backup_capture_absent": True,
                }
                if isinstance(binding, GovernedContentDeletionBindingV1)
                else {
                    "source_code": "current_host_managed_parent_absence",
                    "host_boot_id": task_input.host_boot_id,
                    "build_operation_ref": binding.build_operation_ref,
                    "task_code": OneShotDirectTaskTypeV1.IMPORT_BUILD_WORKER.value,
                    "direct_owner_retired": True,
                    "all_parent_containers_absent": True,
                }
            )
            lifecycle = context["deletion_host_lifecycle"]
            if not isinstance(lifecycle, Mapping) or canonical_json_bytes_v1(lifecycle) != canonical_json_bytes_v1(
                expected_lifecycle
            ):
                raise LocalDeletionTargetError("local_deletion_host_lifecycle_invalid")
            snapshot = (
                None
                if binding.target_kind == "cache"
                else LocalDeletionTargetSnapshotV1.from_object(context["deletion_target"])
            )
            if binding.target_kind == "cache" and context["deletion_target"] is not None:
                raise LocalDeletionTargetError("local_deletion_cache_has_no_host_path")
            parent = (
                None
                if snapshot is None
                else os.open(_PARENT, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
            )
            try:
                if (
                    observation_identity is None
                    and parent is not None
                    and snapshot is not None
                    and binding.target_kind != "task_workspace"
                ):
                    remaining = (
                        task_input.profile_deadline_boottime_ns - time.clock_gettime_ns(time.CLOCK_BOOTTIME)
                    ) / 1_000_000_000
                    remove_bound_local_target_v1(
                        parent,
                        snapshot,
                        deadline=time.monotonic() + min(7200, max(0, remaining)),
                        only_directory_member=(
                            binding.attempt_ref
                            if isinstance(binding, LocalDeletionBindingV1)
                            and binding.target_kind == "canonical_content"
                            else None
                        ),
                        binding=binding,
                    )
                result = observe_bound_local_target_absence_v1(
                    parent,
                    snapshot,
                    binding,
                    host_lifecycle=expected_lifecycle,
                )
            finally:
                if parent is not None:
                    os.close(parent)
        report.succeed(result)


def main(*, application_maintenance: ApplicationMaintenanceRunnerPortV1 | None = None) -> int:
    """只以退出码报告失败，目录、任务内容和异常不进入 stdout。

    参数:
        application_maintenance（ApplicationMaintenanceRunnerPortV1 | None）表示组合根交付的唯一应用维护能力；
            不从环境或动态导入补齐，缺失的 application 任务按原失败出口返回。

    返回:
        int: 完整结果写入成功返回 0，确定失败返回 78。
    """
    try:
        run_deletion_once_v1(application_maintenance=application_maintenance)
    except (OSError, ValueError, RuntimeError):
        return 78
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
