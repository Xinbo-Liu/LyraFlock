"""共享访问变化签名记录、绑定与发布任务构造器。"""

from __future__ import annotations

import base64
import struct
from datetime import UTC, datetime
from hashlib import sha256

from agent_contracts.deployment.knowledge_network import KnowledgeNetworkPlanV3
from knowledge_base.domain.execution.local_launcher import OneShotTaskInputV1
from knowledge_base.domain.governance.access_change import AccessChangePublishRecordV1
from knowledge_base.domain.governance.sftp_binding import KnowledgeSftpBindingV1

_SPACE = "018f0a12-3450-7abc-8123-456789abcdef"

_OPERATION = "018f0a12-3451-7abc-8123-456789abcdef"

_KEY = struct.pack(">I", 11) + b"ssh-ed25519" + struct.pack(">I", 32) + b"a" * 32

_HOST_DIGEST = "SHA256:" + base64.b64encode(sha256(_KEY).digest()).decode("ascii").rstrip("=")

def _binding() -> KnowledgeSftpBindingV1:
    return KnowledgeSftpBindingV1(
        KnowledgeNetworkPlanV3.from_preset("remote_integration"),
        "knowledge_backup", "172.28.244.0/24",
        "kb-isolated-sftp",
        "172.28.244.10",
        _HOST_DIGEST,
    )

def _task(**changes: object) -> OneShotTaskInputV1:
    payload = {
        "schema_version": 1,
        "space_ref": _SPACE,
        "access_revision": 7,
        "change_ref": "018f0a12-3452-7abc-8123-456789abcdef",
        "change_type": "space_closing",
        "object_kind": "space",
        "object_ref": _SPACE,
        "details": {},
        "operation_ref": _OPERATION,
        "changed_at": "2026-09-07T00:00:00+00:00",
        **changes,
    }
    return OneShotTaskInputV1(
        outbox_ref="018f0a12-3453-7abc-8123-456789abcdef",
        operation_ref=_OPERATION,
        attempt_count=1,
        task_code="kb-access-change-publish-once",
        candidate_lock_digest="sha256:" + "c" * 64,
        version_manifest_digest="sha256:" + "d" * 64,
        database_claimed_at=datetime(2026, 9, 7, tzinfo=UTC),
        host_boot_id="75d73d2f-7d57-4cb1-9afa-9c3be4bfbe1d",
        preclaim_boottime_ns=1,
        profile_deadline_boottime_ns=900_000_000_001,
        task_input=payload,
    )

def _record(**changes: object) -> AccessChangePublishRecordV1:
    return AccessChangePublishRecordV1.from_task_input(_task(**changes))
