"""集中单次任务的固定文件读取、结果编码和原子发布，不解释业务成功条件。"""

from __future__ import annotations

import os
import re
import stat
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import BinaryIO, Final

from agent_contracts.deployment.runtime_layout import KNOWLEDGE_RUNTIME_ROOT_PATH, KNOWLEDGE_TASK_RESULT_ROOT_PATH
from agent_contracts.knowledge.primitives import canonical_json_bytes_v1, decode_canonical_json_object_v1
from host_filesystem.file_identity import link_unnamed_inode_at_v1, same_file_snapshot_v1
from knowledge_base.domain.execution.local_launcher import OneShotTaskInputV1
from knowledge_base.domain.execution.one_shot_observation import (
    encode_producer_result_record_v1,
    task_result_field_names_digest_v1,
)
from knowledge_base.domain.execution.task_diagnostic import (
    TaskDiagnosticRequestV1,
    require_task_diagnostic_execution_v1,
    require_task_diagnostic_observation_v1,
)
from knowledge_base.domain.governance.outbox import OneShotWorkerFailureV1, OneShotWorkerPhaseV1, OutboxTaskTypeV1

ONE_SHOT_INPUT_PATH_V1: Final[Path] = Path(KNOWLEDGE_RUNTIME_ROOT_PATH / "input.json")
ONE_SHOT_PRODUCER_CONTEXT_PATH_V1: Final[Path] = Path(
    KNOWLEDGE_RUNTIME_ROOT_PATH / "producer-context.json"
)
ONE_SHOT_OBSERVATION_REQUEST_PATH_V1: Final[Path] = Path(
    KNOWLEDGE_RUNTIME_ROOT_PATH / "authoritative-observation-request.json"
)


def read_fixed_worker_file_v1(path: Path, maximum_bytes: int, *, owner_uid: int = 0) -> bytes:
    """稳定读取固定挂载的单链只读文件，不接受链接或读取期间变更。

    参数:
        path（Path）表示工作器固定挂载位置，不接受业务路径。
        maximum_bytes（int）表示本类文件允许的最大原始字节数。
        owner_uid（int）表示宿主或 Secret 配置已经指定的精确属主。

    返回:
        bytes: 与读取前后同一 inode 身份相符的完整字节。
    """
    with open_fixed_worker_file_v1(path, maximum_bytes, owner_uid=owner_uid) as stream:
        size = min(os.fstat(stream.fileno()).st_size, maximum_bytes)
        data = stream.read(size + 1)
        if len(data) != size:
            raise ValueError("one_shot_input_file_changed")
        return data


@contextmanager
def open_fixed_worker_file_v1(path: Path, maximum_bytes: int, *, owner_uid: int = 0) -> Iterator[BinaryIO]:
    """在读取期间持有固定挂载 inode，退出时再次核验文件身份和尺寸。"""
    descriptor = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        before = os.fstat(descriptor)
        named_before = os.stat(path, follow_symlinks=False)
        if (
            not stat.S_ISREG(before.st_mode)
            or before.st_uid != owner_uid
            or before.st_nlink != 1
            or (stat.S_IMODE(before.st_mode) & 0o222)
            or not 0 < before.st_size <= maximum_bytes
            or not same_file_snapshot_v1(before, named_before)
        ):
            raise ValueError("one_shot_input_file_invalid")
        with os.fdopen(descriptor, "rb", closefd=False) as stream:
            yield stream
        after = os.fstat(descriptor)
        if (not same_file_snapshot_v1(before, after)
                or not same_file_snapshot_v1(after, os.stat(path, follow_symlinks=False))):
            raise ValueError("one_shot_input_file_changed")
    finally:
        os.close(descriptor)


def require_worker_observation_request_v1(
    raw: bytes,
    *,
    task: OneShotTaskInputV1,
    profile_digest: str,
    result_profile_id: str,
    field_names: tuple[str, ...],
) -> dict[str, object]:
    """在外部读取前验证当前独立观察请求与密封任务和结果字段逐项相同。

    参数:
        raw（bytes）表示宿主写入的完整观察请求。
        task（OneShotTaskInputV1）表示 producer 原始密封输入。
        profile_digest（str）表示同一冻结 producer 配置摘要。
        result_profile_id（str）表示唯一结果字段配置标识。
        field_names（tuple[str, ...]）表示该配置按既定顺序排列的字段。

    返回:
        dict[str, object]: 已完整复核、可原样写入观察记录的七项身份。
    """
    value = decode_canonical_json_object_v1(raw, field_name="worker observation request")
    identity = {
        "outbox_ref": task.outbox_ref,
        "operation_ref": task.operation_ref,
        "attempt_count": task.attempt_count,
        "task_code": task.task_code,
        "task_input_digest": task.input_digest,
        "producer_profile_digest": profile_digest,
        "task_result_profile_id": result_profile_id,
    }
    expected = {
        "schema_version": 1,
        "broker_identity": {**identity, "result_field_names_digest": task_result_field_names_digest_v1(field_names)},
        "result_field_names": list(field_names),
    }
    if canonical_json_bytes_v1(value) != canonical_json_bytes_v1(expected):
        raise ValueError("one_shot_observation_identity_invalid")
    return identity


@dataclass(slots=True)
class WorkerResultWriterV1:
    """让已验证任务身份贯穿执行、发布和失败陈述；观察器不写 producer 失败。"""

    task: OneShotTaskInputV1
    artifact_digest: str
    result_profile_id: str
    observation_identity: Mapping[str, object] | None
    started_at: str = field(default_factory=lambda: worker_utc_now_v1())
    phase: OneShotWorkerPhaseV1 = field(default=OneShotWorkerPhaseV1.EXECUTION, init=False)

    def succeed(self, result: Mapping[str, object]) -> None:
        """原子发布完整业务结果且拒绝覆盖；发布异常不代表业务副作用未发生。

        参数:
            result（Mapping[str, object]）表示适配器完成后产出的完整业务字段，由已绑定结果配置编码。
        """
        self.phase = OneShotWorkerPhaseV1.RESULT_PUBLICATION
        _write_worker_result_v1(
            task=self.task, artifact_digest=self.artifact_digest, result_profile_id=self.result_profile_id,
            started_at=self.started_at, result=result, observation_identity=self.observation_identity,
            outcome="succeeded",
        )


@contextmanager
def worker_result_writer_v1(
    *, task: OneShotTaskInputV1, artifact_digest: str, result_profile_id: str,
    observation_identity: Mapping[str, object] | None,
) -> Iterator[WorkerResultWriterV1]:
    """执行异常只生成固定失败陈述，记录写入故障不得取代原异常和退出语义。

    参数:
        task（OneShotTaskInputV1）表示当前执行的冻结任务输入，绑定结果身份和尝试次数。
        artifact_digest（str）表示本次 producer 制品摘要，写入任务结果记录供读回核验。
        result_profile_id（str）表示约束输出字段的结果配置身份。
        observation_identity（Mapping[str, object] | None）表示已核验的独立观察身份；None 使用 producer
            结果记录，并在执行异常时尝试写入固定失败陈述。独立观察不伪造执行失败结果。

    产出:
        WorkerResultWriterV1: 供执行方发布实际结果的单个写入器；离开上下文不自动声明成功。
    """
    writer = WorkerResultWriterV1(task, artifact_digest, result_profile_id, observation_identity)
    try:
        yield writer
    except Exception:
        if observation_identity is None:
            failure = OneShotWorkerFailureV1(writer.phase, task.attempt_count)
            with suppress(OSError, ValueError):
                _write_worker_result_v1(
                    task=task, artifact_digest=artifact_digest, result_profile_id=result_profile_id,
                    started_at=writer.started_at, result=failure.to_json_object(), observation_identity=None,
                    outcome="failed",
                )
        raise


def _write_worker_result_v1(
    *,
    task: OneShotTaskInputV1,
    artifact_digest: str,
    result_profile_id: str,
    started_at: str,
    result: Mapping[str, object],
    observation_identity: Mapping[str, object] | None,
    outcome: str,
) -> None:
    """只编码既有 producer 或 observer 外层，在专属结果目录 create-new 发布。

    参数:
        task（OneShotTaskInputV1）表示本次结果对应的完整任务输入。
        artifact_digest（str）表示冻结 producer 制品身份摘要。
        result_profile_id（str）表示本次结果字段所属配置。
        started_at（str）表示开始实际业务操作的 UTC 时间。
        result（Mapping[str, object]）表示业务适配器实际产出的完整结果字段。
        observation_identity（Mapping[str, object] | None）表示已复核的独立观察身份；producer 为 None。
        outcome（str）表示生产者的执行陈述；独立观察记录不使用此字段。
    """
    if observation_identity is None:
        payload = encode_producer_result_record_v1(task=task, artifact_digest=artifact_digest,
            result_profile_id=result_profile_id, started_at=started_at, completed_at=worker_utc_now_v1(),
            result=result, outcome=outcome)
        write_fixed_worker_record_v1(payload, observation=False)
        return
    body: dict[str, object] = {
            "schema_version": 1,
            **observation_identity,
            "result_fields": result,
            "observed_at": worker_utc_now_v1(),
    }
    body["record_digest"] = "sha256:" + sha256(canonical_json_bytes_v1(body)).hexdigest()
    payload = canonical_json_bytes_v1(body)
    write_fixed_worker_record_v1(payload, observation=observation_identity is not None)


def write_fixed_worker_record_v1(payload: bytes, *, observation: bool) -> None:
    """完整写入并同步匿名 inode 后，以固定名称原子发布且拒绝覆盖。

    名称发布前中断不暴露半份 JSON；发布后的父目录同步失败可能保留完整记录，不能从异常推断记录
    缺失。恢复方须按密封身份独立对账，已有同名记录不会被覆盖。

    参数:
        payload（bytes）表示调用方已经完成业务编码的有界完整规范记录。
        observation（bool）表示选择唯一观察记录名；否则使用唯一生产者记录名。
    """
    if not isinstance(payload, bytes) or not 0 < len(payload) <= 1_048_576 or type(observation) is not bool:
        raise ValueError("one_shot_result_bytes_invalid")
    name = "authoritative-observation.json" if observation else "result.json"
    parent = os.open(
        str(KNOWLEDGE_TASK_RESULT_ROOT_PATH),
        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
    )
    try:
        descriptor = os.open(
            ".", os.O_WRONLY | os.O_TMPFILE | os.O_NOFOLLOW | os.O_CLOEXEC, 0o400, dir_fd=parent,
        )
        try:
            pending = memoryview(payload)
            while pending:
                count = os.write(descriptor, pending)
                if count <= 0:
                    raise OSError("one_shot_result_short_write")
                pending = pending[count:]
            os.fsync(descriptor)
            link_unnamed_inode_at_v1(descriptor, parent, name)
        finally:
            os.close(descriptor)
        os.fsync(parent)
    finally:
        os.close(parent)


def worker_utc_now_v1() -> str:
    """返回既有结果合同要求的六位微秒 UTC 时间。

    返回:
        str: 以 Z 结尾、包含六位微秒的 UTC 时间。
    """
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def run_task_diagnostic_once_v1(
    *, task_type: OutboxTaskTypeV1, result_profile_id: str, binding_field: str,
    observe: Callable[[TaskDiagnosticRequestV1, Mapping[str, object], float], Mapping[str, object] | None],
) -> None:
    """核对原任务与当前诊断身份，执行固定只读观察后原子发布结果。

    具体工作器只解释自己的外部事实；共同读取、时钟核验及结果发布在此完成。
    """
    request = TaskDiagnosticRequestV1.from_bytes(
        read_fixed_worker_file_v1(ONE_SHOT_INPUT_PATH_V1, 1_048_576),
    )
    context = decode_canonical_json_object_v1(
        read_fixed_worker_file_v1(ONE_SHOT_PRODUCER_CONTEXT_PATH_V1, 65_536),
        field_name="task diagnostic context",
    )
    if (request.task_type is not task_type or set(context) != {
        "schema_version", "producer_artifact_digest", "producer_profile_digest", "task_result_profile_id",
        binding_field, "diagnostic_identity",
    } or type(context["schema_version"]) is not int or context["schema_version"] != 1
            or context["task_result_profile_id"] != result_profile_id):
        raise ValueError("task_diagnostic_context_invalid")
    if any(not isinstance(context[name], str) or re.fullmatch(r"sha256:[0-9a-f]{64}", str(context[name])) is None
           for name in ("producer_artifact_digest", "producer_profile_digest")):
        raise ValueError("task_diagnostic_profile_invalid")
    identity = require_task_diagnostic_execution_v1(context["diagnostic_identity"], request=request)
    deadline_ns = int(str(identity["deadline_boottime_ns"]))
    now_ns = time.clock_gettime_ns(time.CLOCK_BOOTTIME)
    if not int(str(identity["started_boottime_ns"])) <= now_ns < deadline_ns:
        raise ValueError("task_diagnostic_deadline_invalid")
    if Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip() != identity["host_boot_id"]:
        raise ValueError("task_diagnostic_host_boot_mismatch")
    result = observe(request, context, time.monotonic() + (deadline_ns - now_ns) / 1_000_000_000)
    payload = canonical_json_bytes_v1({
        "schema_version": 1, "diagnostic_identity": identity, "result_fields": result,
        "observed_at": worker_utc_now_v1(), "observed_boottime_ns": str(time.clock_gettime_ns(time.CLOCK_BOOTTIME)),
    })
    require_task_diagnostic_observation_v1(payload, request=request, identity=identity)
    write_fixed_worker_record_v1(payload, observation=True)
