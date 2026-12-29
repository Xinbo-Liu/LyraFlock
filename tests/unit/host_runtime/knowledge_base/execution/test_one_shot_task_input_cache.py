"""验证不可变一次性任务输入只在构造时规范化，解析仍独立拒绝篡改。"""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import UTC, datetime

import pytest

from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from knowledge_base.domain.execution.local_launcher import (
    LocalLauncherContractError,
    OneShotTaskInputV1,
    parse_one_shot_task_input_v1,
)

_OUTBOX_REF = "018f0a12-3457-7abc-8123-456789abcdef"
_OPERATION_REF = "018f0a12-3458-7abc-8123-456789abcdef"
_HOST_BOOT_ID = "75d73d2f-7d57-4cb1-9afa-9c3be4bfbe1d"
_DIGEST = "sha256:" + "a" * 64
_OTHER_DIGEST = "sha256:" + "b" * 64


def _task_input(task_input: Mapping[str, object]) -> OneShotTaskInputV1:
    """以固定领取身份构造一个不可变任务输入。"""

    return OneShotTaskInputV1(
        outbox_ref=_OUTBOX_REF,
        operation_ref=_OPERATION_REF,
        attempt_count=1,
        task_code="kb-access-change-publish-once",
        candidate_lock_digest=_DIGEST,
        version_manifest_digest=_OTHER_DIGEST,
        database_claimed_at=datetime(2026, 8, 29, 8, 0, 30, tzinfo=UTC),
        host_boot_id=_HOST_BOOT_ID,
        preclaim_boottime_ns=1_000_000_000,
        profile_deadline_boottime_ns=1_201_000_000_000,
        task_input=task_input,
    )


def test_construction_isolates_the_canonical_task_input_from_source_mutation() -> None:
    """构造后修改调用方映射，不得改变已冻结的规范任务输入。"""

    nested = {"value": "x" * 524_288}
    source = {"nested": nested}
    task_input = _task_input(source)
    first_digest = task_input.input_digest
    first_canonical = task_input.canonical_bytes

    nested["value"] = "mutated"
    assert task_input.input_digest == first_digest
    assert task_input.canonical_bytes == first_canonical
    assert json.loads(first_canonical)["task_input"]["nested"]["value"] == "x" * 524_288


def test_parser_still_rejects_tampered_digest_and_noncanonical_payload() -> None:
    """缓存只复用本地派生值；入站内容仍重建摘要并逐字节核对。"""

    task_input = _task_input({"action_code": "publish", "revision": "7"})
    canonical = task_input.canonical_bytes
    assert parse_one_shot_task_input_v1(canonical) == task_input

    tampered = json.loads(canonical)
    tampered["task_input"]["revision"] = "8"
    with pytest.raises(LocalLauncherContractError, match="摘要不一致"):
        parse_one_shot_task_input_v1(canonical_json_bytes_v1(tampered))

    noncanonical = json.dumps(
        json.loads(canonical),
        ensure_ascii=False,
        indent=2,
        sort_keys=False,
    ).encode("utf-8")
    with pytest.raises(LocalLauncherContractError, match="不是规范字节"):
        parse_one_shot_task_input_v1(noncanonical)
