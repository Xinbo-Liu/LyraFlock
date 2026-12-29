"""共享端点绑定的密封父任务输入。"""

from __future__ import annotations

from knowledge_base.domain.build.build_broker import (
    ImportBuildOperationKindV1,
    ImportBuildWorkerInputV1,
    ImportPackageIdentityContextBindingV1,
)
from knowledge_base.domain.execution.local_launcher import OneShotDirectTaskTypeV1

_DIGEST = "sha256:" + "a" * 64

def _task_input() -> ImportBuildWorkerInputV1:
    return ImportBuildWorkerInputV1(
        launcher_invocation_ref="018f0a12-3456-7abc-8123-456789abcdef",
        task_code=OneShotDirectTaskTypeV1.IMPORT_BUILD_WORKER,
        candidate_lock_digest=_DIGEST,
        version_manifest_digest="sha256:" + "b" * 64,
        host_boot_id="12345678-1234-4234-8234-123456789abc",
        preclaim_boottime_ns=1_000_000_000,
        profile_deadline_boottime_ns=691_501_000_000_000,
        operation_deadline_boottime_ns=691_201_000_000_000,
        operation_kind=ImportBuildOperationKindV1.IMPORT_PACKAGE_PROCESSING,
        authority_binding=ImportPackageIdentityContextBindingV1(
            operation_ref="018f0a12-3457-7abc-8123-456789abcdef",
            space_ref="018f0a12-3458-7abc-8123-456789abcdef",
            manifest_digest="sha256:" + "c" * 64,
        ),
    )
