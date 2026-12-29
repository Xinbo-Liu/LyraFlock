"""共享 kbctl 生产运行身份构造器。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from knowledge_base.domain.execution.local_launcher import (
    LauncherContextV1,
    LocalCommandFamilyV1,
)
from knowledge_base.domain.foundation.version import KnowledgeContractBaselineV1
from tests.unit.knowledge_base._version_test_support import (
    make_knowledge_contract_baseline,
)

_OPERATION_REF = "018f0a12-3456-7abc-8123-456789abcdef"

_SHA_A = "sha256:" + "a" * 64

_SHA_B = "sha256:" + "b" * 64

_BASELINE = make_knowledge_contract_baseline(_SHA_A, _SHA_B)

def _production_identity(
    baseline: KnowledgeContractBaselineV1 = _BASELINE,
) -> tuple[LauncherContextV1, KnowledgeContractBaselineV1]:
    """构造仅用于验证生产组合结构的同身份 launcher/runtime 基线。"""

    created_at = datetime(2026, 8, 29, 8, tzinfo=UTC)
    context = LauncherContextV1(
        invocation_ref=_OPERATION_REF,
        caller_uid=0,
        command_family=LocalCommandFamilyV1.INTERNAL_MAINTENANCE,
        invocation_digest=_SHA_A,
        request_digest=None,
        candidate_lock_digest=baseline.candidate_lock_digest,
        version_manifest_digest=baseline.version_manifest_digest,
        launcher_binding_record_digest=_SHA_A,
        image_build_verification_record_digest=_SHA_B,
        image_manifest_digest=_SHA_A,
        database_migration_binding_digest=None,
        created_at=created_at,
        expires_at=created_at + timedelta(seconds=30),
    )
    return context, baseline
