"""以固定文件消费访问发布任务，唯一 Restic 适配器执行写入或独立只读回验。"""

from __future__ import annotations

import os
import re
import stat
import sys
import time
from collections.abc import Mapping
from contextlib import suppress
from pathlib import Path

from agent_contracts.deployment.runtime_layout import (
    CONTAINER_SECRET_ROOT_PATH,
    KNOWLEDGE_ACCESS_CHANGE_RECORD_ROOT_PATH,
)
from agent_contracts.knowledge.primitives import decode_canonical_json_object_v1
from knowledge_base.adapters.governance.access_change_repository import (
    observe_access_change_record_v1,
    publish_or_observe_access_change_v1,
)
from knowledge_base.domain.execution.local_launcher import parse_one_shot_task_input_v1
from knowledge_base.domain.execution.task_diagnostic import TaskDiagnosticRequestV1
from knowledge_base.domain.governance.access_change import ACCESS_CHANGE_RESULT_FIELDS_V1, AccessChangePublishRecordV1
from knowledge_base.domain.governance.outbox import OutboxTaskTypeV1
from knowledge_base.domain.governance.sftp_binding import KnowledgeSftpBindingV1
from knowledge_base.workers.one_shot_files import (
    ONE_SHOT_INPUT_PATH_V1,
    ONE_SHOT_OBSERVATION_REQUEST_PATH_V1,
    ONE_SHOT_PRODUCER_CONTEXT_PATH_V1,
    read_fixed_worker_file_v1,
    require_worker_observation_request_v1,
    run_task_diagnostic_once_v1,
    worker_result_writer_v1,
)

_SFTP_KNOWN_HOSTS_PATH = Path(CONTAINER_SECRET_ROOT_PATH / "sftp_known_hosts")


def run_access_change_publish_once_v1() -> None:
    """先验证完整输入和当前执行期限，再调用固定仓库动作并写同一任务结果。"""
    task = parse_one_shot_task_input_v1(read_fixed_worker_file_v1(ONE_SHOT_INPUT_PATH_V1, 1_048_576))
    record = AccessChangePublishRecordV1.from_task_input(task)
    context = decode_canonical_json_object_v1(
        read_fixed_worker_file_v1(ONE_SHOT_PRODUCER_CONTEXT_PATH_V1, 65_536), field_name="access context"
    )
    if set(context) != {
        "schema_version",
        "producer_artifact_digest",
        "producer_profile_digest",
        "task_result_profile_id",
        "sftp_binding",
        "execution_deadline_boottime_ns",
    } or (
        type(context["schema_version"]) is not int
        or context["schema_version"] != 1
        or context["task_result_profile_id"] != "access-change-publish"
    ):
        raise ValueError("access_change_producer_context_invalid")
    artifact_digest, profile_digest = context["producer_artifact_digest"], context["producer_profile_digest"]
    if any(
        not isinstance(value, str) or re.fullmatch(r"sha256:[0-9a-f]{64}", value) is None
        for value in (artifact_digest, profile_digest)
    ):
        raise ValueError("access_change_producer_identity_invalid")
    assert isinstance(artifact_digest, str) and isinstance(profile_digest, str)
    binding = KnowledgeSftpBindingV1.from_object(context["sftp_binding"])
    deadline_text = context["execution_deadline_boottime_ns"]
    if not isinstance(deadline_text, str) or re.fullmatch(r"[1-9][0-9]{0,19}", deadline_text) is None:
        raise ValueError("access_change_execution_deadline_invalid")
    deadline_ns = int(deadline_text)
    now_ns = time.clock_gettime_ns(time.CLOCK_BOOTTIME)
    if not 0 < deadline_ns - now_ns <= 900_000_000_000:
        raise ValueError("access_change_execution_deadline_invalid")
    try:
        raw_observation = read_fixed_worker_file_v1(ONE_SHOT_OBSERVATION_REQUEST_PATH_V1, 65_536)
    except FileNotFoundError:
        raw_observation = None
    observation_identity = None
    if raw_observation is not None:
        observation_identity = require_worker_observation_request_v1(
            raw_observation,
            task=task,
            profile_digest=profile_digest,
            result_profile_id="access-change-publish",
            field_names=ACCESS_CHANGE_RESULT_FIELDS_V1,
        )
    elif deadline_ns != min(task.preclaim_boottime_ns + 900_000_000_000, task.profile_deadline_boottime_ns):
        raise ValueError("access_change_producer_deadline_mismatch")
    mounted_record = (
        Path(KNOWLEDGE_ACCESS_CHANGE_RECORD_ROOT_PATH) / record.space_ref / str(record.access_revision) / "record.json"
    )
    if read_fixed_worker_file_v1(mounted_record, 1_048_576) != record.canonical_bytes:
        raise ValueError("access_change_record_mount_mismatch")
    binding.require_known_hosts(
        read_fixed_worker_file_v1(_SFTP_KNOWN_HOSTS_PATH, 16_384, owner_uid=os.geteuid())
    )
    with worker_result_writer_v1(
        task=task, artifact_digest=artifact_digest, result_profile_id="access-change-publish",
        observation_identity=observation_identity,
    ) as report:
        _prepare_private_cache()
        result = publish_or_observe_access_change_v1(
            record,
            binding=binding,
            observation_only=observation_identity is not None,
            deadline=time.monotonic() + max(
                0, (deadline_ns - time.clock_gettime_ns(time.CLOCK_BOOTTIME)) / 1_000_000_000,
            ),
        )
        report.succeed(result)



def _prepare_private_cache() -> None:
    """只在本容器私有 tmpfs 建立原资源配置的三个目录，既存目录必须属于当前服务。"""
    for path in ("/tmp/home", "/tmp/cache", "/tmp/restic-cache"):
        with suppress(FileExistsError):
            os.mkdir(path, 0o700)
        cache = os.stat(path, follow_symlinks=False)
        if not stat.S_ISDIR(cache.st_mode) or cache.st_uid != os.geteuid() or stat.S_IMODE(cache.st_mode) != 0o700:
            raise ValueError("access_change_private_cache_invalid")


def _observe_missing_access_producer_v1(
    request: TaskDiagnosticRequestV1, context: Mapping[str, object], deadline: float,
) -> Mapping[str, object] | None:
    """独立回读原访问记录；远端不存在与读取失败分别处理。"""
    binding = KnowledgeSftpBindingV1.from_object(context["sftp_binding"])
    binding.require_known_hosts(
        read_fixed_worker_file_v1(_SFTP_KNOWN_HOSTS_PATH, 16_384, owner_uid=os.geteuid()),
    )
    _prepare_private_cache()
    return observe_access_change_record_v1(request.record(), binding=binding, deadline=deadline)


def main() -> int:
    """只返回稳定退出码，原记录、Secret 和外部工具错误不进入日志。

    返回:
        int: 完整结果发布成功为 0，可控拒绝为 78。
    """
    try:
        if sys.argv[1:] == ["--diagnose-task"]:
            run_task_diagnostic_once_v1(
                task_type=OutboxTaskTypeV1.ACCESS_CHANGE_PUBLISH, result_profile_id="access-change-publish",
                binding_field="sftp_binding", observe=_observe_missing_access_producer_v1,
            )
        elif not sys.argv[1:]:
            run_access_change_publish_once_v1()
        else:
            return 78
    except (OSError, RuntimeError, ValueError):
        return 78
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
