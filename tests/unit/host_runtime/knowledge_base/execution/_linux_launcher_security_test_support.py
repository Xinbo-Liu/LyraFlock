"""共享 Linux 启动器安全用例的执行配置构造器。"""

from __future__ import annotations

from knowledge_base.domain.governance.outbox import OutboxTaskTypeV1
from knowledge_base.ports.local_launcher import (
    OneShotProducerProfileV1,
)
from tests.unit.knowledge_base._version_test_support import (
    make_knowledge_contract_baseline,
)

_DIGEST_A = "sha256:" + "a" * 64

_DIGEST_B = "sha256:" + "b" * 64

_INVOCATION_REF = "018f0a12-3457-7abc-8123-456789abcdef"

_VERSION_BASELINE = make_knowledge_contract_baseline(_DIGEST_A, _DIGEST_B)

def _engine_profile_v1() -> OneShotProducerProfileV1:
    """构造只用于恢复身份边界的 profile。"""

    return OneShotProducerProfileV1(
        task_type=OutboxTaskTypeV1.QDRANT_CONTROL,
        producer_artifact_digest=_DIGEST_A,
        producer_profile_digest=_DIGEST_B,
        task_result_profile_id="qdrant-control",
        maximum_runtime_seconds=900,
        locked_profile_canonical_bytes=b"{}",
    )
