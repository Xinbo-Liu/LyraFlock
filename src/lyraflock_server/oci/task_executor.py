"""以知识库的控制命令、隔离任务和独立观察器执行本实例已受理的动作。"""

import json
import os
import subprocess
import sys
from pathlib import Path

from agent_contracts.deployment.runtime_layout import (
    KNOWLEDGE_SECRET_TMPFS_ROOT_PATH,
    OPERATION_LOCK_RUNTIME_TARGET,
    RUNTIME_GID,
    RUNTIME_UID,
)
from agent_contracts.foundation.strict_json import loads_strict_json
from app.filesystem.runtime_volume_locks import OperationLockMode, hold_bound_operation_lock
from knowledge_base.adapters.execution.linux_launcher import (
    PosixDockerLauncherRuntimeV1,
    PosixInvocationScopedTaskBrokerFactoryV1,
    hold_control_container_slot_v1,
)
from knowledge_base.adapters.execution.linux_launcher_proofs import (
    CandidateLockedLauncherProofsV1,
    CandidateLockedOneShotProducerRegistryV1,
)
from knowledge_base.adapters.execution.linux_task_engine import PosixDockerOneShotHostTaskEngineV1
from knowledge_base.adapters.execution.storage_capacity import read_installed_capacity_profile_v1
from knowledge_base.adapters.filesystem.version_baseline import KnowledgeContractBaselineResolverV1
from knowledge_base.application.control.local_launcher import LinuxLocalLauncherV1, build_local_command_plan_v1
from knowledge_base.domain.execution.local_launcher import LocalCommandFamilyV1
from knowledge_base.domain.foundation.version import KnowledgeContractBaselineV1
from knowledge_base.domain.governance.management_access_context import ManagementAccessContextV1
from knowledge_base.domain.governance.operation_continuation import (
    OperationBackgroundActionV1,
    OperationContinuationActionV1,
    OperationProcessingActionV1,
)
from knowledge_base.domain.governance.outbox import OutboxTaskTypeV1
from knowledge_base.domain.import_processing.document_processing_runtime import DocumentProcessingArtifactIdentityV1
from lyraflock_server.oci.operations import decode_action, execution_arguments, wake_due_builds, write_receipt
from lyraflock_server.oci.task_installation import BROKER_EXECUTABLE, ExecutionImages, execution_paths


def _account_read(*arguments: str, timeout: float) -> object:
    response = subprocess.run(
        (sys.executable, "-B", "-m", "lyraflock_server.oci.task_authority", *arguments),
        user=RUNTIME_UID, group=RUNTIME_GID, extra_groups=(), cwd="/app",
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, check=True, timeout=timeout,
    )
    if len(response.stdout) > 8192:
        raise ValueError("operation_authority_response_invalid")
    return loads_strict_json(response.stdout.decode("utf-8"))


def _lookup(ref: str, digest: str, timeout: float) -> ManagementAccessContextV1 | None:
    result = _account_read("authority", ref, digest, timeout=timeout)
    return None if result is None else ManagementAccessContextV1.from_object(result)


def execute(action: OperationContinuationActionV1) -> None:
    arguments = execution_arguments(action)
    if arguments is None:
        raise ValueError("operation_executor_unavailable")
    plan = build_local_command_plan_v1(arguments)
    with execution_paths() as paths, hold_control_container_slot_v1(paths, plan) as slot:
        if isinstance(action, OperationProcessingActionV1):
            _account_read(str(action.kind), action.operation_ref, timeout=15)
        importing = plan.command_family is LocalCommandFamilyV1.IMPORT_PACKAGE_PROCESSING
        building = plan.command_family is LocalCommandFamilyV1.KNOWLEDGE_VERSION_BUILD_PROCESSING
        images = ExecutionImages.read(paths, parser_required=importing)
        proofs = CandidateLockedLauncherProofsV1(deployment_paths=paths)
        capacity = read_installed_capacity_profile_v1(paths)
        runtime = PosixDockerLauncherRuntimeV1(
            binding_verifier=images, authenticated_caller=images.caller, deployment_paths=paths,
            request_root=Path(KNOWLEDGE_SECRET_TMPFS_ROOT_PATH) / "requests",
            context_root=Path(KNOWLEDGE_SECRET_TMPFS_ROOT_PATH) / "contexts",
            build_tokenizer_resolver=proofs.resolve_control_tokenizer_binding_v1,
        )

        workbench_owner = None
        if isinstance(action, OperationBackgroundActionV1) and action.task_type is OutboxTaskTypeV1.DELETION:
            from lyraflock_server.oci.erasure import WorkbenchDataOwner
            workbench_owner = WorkbenchDataOwner()

        def engine(invocation: str, baseline: KnowledgeContractBaselineV1, image: str, digest: str,
                   artifacts: DocumentProcessingArtifactIdentityV1 | None) -> PosixDockerOneShotHostTaskEngineV1:
            return PosixDockerOneShotHostTaskEngineV1(
                launcher_invocation_ref=invocation, version_baseline=baseline,
                project_image_reference=image, project_image_manifest_digest=digest,
                document_processing_artifacts=artifacts, deployment_paths=paths,
                tokenizer_binding=proofs.resolve_tokenizer_binding_v1(baseline) if building else None,
                import_slot=slot if importing else None, service_endpoints=paths.service_endpoints,
                storage_capacity_profile=capacity, content_broker_executable=BROKER_EXECUTABLE,
                authority_lookup=_lookup, workbench_data_owner=workbench_owner,
            )

        launcher = LinuxLocalLauncherV1(
            baseline=KnowledgeContractBaselineResolverV1(deployment_paths=paths), runtime=runtime,
            launcher_binding_id=images.caller.source_code.value,
            broker_factory=PosixInvocationScopedTaskBrokerFactoryV1(
                registry=CandidateLockedOneShotProducerRegistryV1(deployment_paths=paths),
                engine_factory=engine, deployment_paths=paths,
            ),
            service_endpoints=paths.service_endpoints, storage_capacity_profile=capacity, import_slot=slot,
            write_public_stdout=lambda _output: None,
        )
        result = launcher.execute_plan(plan)
        if result.exit_code:
            raise ValueError(f"operation_control_exit_{result.exit_code}")


if __name__ == "__main__":
    action = decode_action(json.loads(sys.argv[1]))
    receipt = int(sys.argv[2])
    os.set_inheritable(receipt, False)
    try:
        with hold_bound_operation_lock(Path(OPERATION_LOCK_RUNTIME_TARGET), mode=OperationLockMode.SHARED_RUNTIME,
                                       expected_effective_uid=0):
            try:
                execute(action)
            finally:
                if isinstance(action, OperationBackgroundActionV1) and action.task_type is OutboxTaskTypeV1.DELETION:
                    with execution_paths() as paths:
                        wake_due_builds(paths)
        write_receipt(receipt, b"stopped")
    except Exception as error:
        from agent_contracts.observability.failure_location import write_failure_location_v1

        write_failure_location_v1(error)
        write_receipt(receipt, b"failed")
        raise SystemExit(1) from None
    finally:
        os.close(receipt)
