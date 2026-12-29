"""验证真实访问记录形状、SFTP 身份以及缺失/冲突/独立只读仓库边界。"""

from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import time
from collections.abc import Mapping
from dataclasses import replace
from hashlib import sha256
from pathlib import Path

import pytest

from agent_contracts.deployment.runtime_layout import KNOWLEDGE_ACCESS_CHANGE_RECORD_ROOT_PATH
from agent_contracts.knowledge.primitives import KnowledgeContractError, canonical_json_bytes_v1
from knowledge_base.adapters.governance import access_change_repository as repository
from knowledge_base.application.control.producer_result_verification import (
    ProducerResultVerificationError,
    verify_producer_result_record_v1,
)
from knowledge_base.domain.execution.one_shot_observation import task_result_field_names_digest_v1
from knowledge_base.domain.execution.task_observation import AuthoritativeTaskObservationV1
from knowledge_base.domain.governance.access_change import ACCESS_CHANGE_RESULT_FIELDS_V1, AccessChangePublishRecordV1
from knowledge_base.domain.governance.outbox import (
    OutboxTaskCompletionV1,
    OutboxTaskStateV1,
    OutboxTaskTypeV1,
    OutboxTaskV1,
)
from knowledge_base.domain.governance.sftp_binding import KnowledgeSftpBindingV1
from tests.unit.knowledge_base._version_test_support import make_knowledge_contract_baseline
from tests.unit.knowledge_base.governance._access_change_repository_test_support import (
    _KEY,
    _OPERATION,
    _SPACE,
    _binding,
    _record,
    _task,
)

_SNAPSHOT = "a" * 64








def _snapshot(record: AccessChangePublishRecordV1) -> bytes:
    return json.dumps([{"id": _SNAPSHOT, "paths": [record.repository_path]}]).encode()


@pytest.mark.parametrize(("reconcile_only", "wrong_record"), [(True, False), (False, False), (True, True)])
def test_unknown_result_only_accepts_independent_original_record_readback(
    reconcile_only: bool, wrong_record: bool
) -> None:
    """无 producer 结果只可用于受控对账，且摘要必须绑定数据库原始规范字节。"""
    task_input = _task()
    record = AccessChangePublishRecordV1.from_task_input(task_input)
    reconciliation: dict[str, object] = {"claimed_at": "2026-09-07T00:00:00.000000Z"}
    if reconcile_only:
        reconciliation["reconcile_only"] = True
    task = OutboxTaskV1(
        outbox_ref=task_input.outbox_ref,
        space_ref=_SPACE,
        operation_ref=_OPERATION,
        task_type=OutboxTaskTypeV1.ACCESS_CHANGE_PUBLISH,
        payload={**task_input.task_input_object(), "reconciliation": reconciliation},
        payload_canonical_bytes=record.canonical_bytes,
        payload_digest=sha256(record.canonical_bytes).digest(),
        state=OutboxTaskStateV1.RUNNING,
        attempt_count=1,
        next_attempt_at=None,
        external_result_digest=None,
        created_at=task_input.database_claimed_at,
        completed_at=None,
    )
    digest = "sha256:" + "0" * 64 if wrong_record else record.record_digest
    result = {
        "access_revision": "7",
        "readback_digest": digest,
        "readback_matches": True,
        "record_digest": digest,
        "repository_snapshot_ref": _SNAPSHOT,
        "space_ref": _SPACE,
    }

    class Readback:
        """仅为验证器测试提供独立观察，不伪造 producer 文件。"""

        def read_authoritative_observation(self, **_kwargs: object) -> AuthoritativeTaskObservationV1:
            """返回与任务完整身份相符的六字段观察结果。"""
            return AuthoritativeTaskObservationV1(
                outbox_ref=task.outbox_ref,
                operation_ref=task.operation_ref,
                task_code=task.task_type.value,
                task_result_profile_id="access-change-publish",
                result_fields=result,
                verified_persistence_bytes=None,
            )

    def verify() -> OutboxTaskCompletionV1:
        """以真实参数类型向同一验证器提交当前样本。"""
        return verify_producer_result_record_v1(
        producer_exit_code=0,
            producer_result_bytes=None,
            task=task,
            task_input=task_input,
            version_baseline=make_knowledge_contract_baseline(
                task_input.candidate_lock_digest, task_input.version_manifest_digest
            ),
            producer_artifact_digest="sha256:" + "a" * 64,
            observation_port=Readback(),
        )
    if reconcile_only and not wrong_record:
        completion = verify()
        assert completion.terminal_state is OutboxTaskStateV1.SUCCEEDED
    else:
        with pytest.raises(ProducerResultVerificationError):
            verify()


def test_binding_pins_exact_accounts_environment_and_independent_host_key() -> None:
    """固定账户、隔离地址与独立主机公钥必须同时相符。"""
    binding = _binding()
    assert KnowledgeSftpBindingV1.from_object(binding.to_json_object()) == binding
    hosts = f"{binding.remote_host},{binding.remote_ip} ssh-ed25519 {base64.b64encode(_KEY).decode()}\n".encode()
    binding.require_known_hosts(hosts)
    with pytest.raises(KnowledgeContractError, match="known_hosts"):
        binding.require_known_hosts(hosts.replace(b"kb-isolated-sftp", b"different-host"))
    with pytest.raises(KnowledgeContractError, match="fixed_identity"):
        KnowledgeSftpBindingV1.from_object({**binding.to_json_object(), "access_change_account_code": "root"})
    with pytest.raises(KnowledgeContractError, match="subnet_overlap"):
        replace(binding, backup_subnet=binding.network_plan.data_subnet)


@pytest.mark.parametrize("changes", [{"access_revision": True}, {"operation_ref": _SPACE}, {"record_digest": "x"}])
def test_access_record_rejects_altered_identity_or_added_digest(changes: dict[str, object]) -> None:
    """操作身份、修订类型或额外摘要字段变化均拒绝。"""
    with pytest.raises(KnowledgeContractError):
        _record(**changes)


def test_missing_record_is_published_once_then_decrypted_from_full_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    """目标缺失时只发布一次，并以重新读取的完整快照身份证明字节。"""
    record = _record()
    responses = iter([b"[]", b"{}", _snapshot(record), record.canonical_bytes])
    calls: list[tuple[tuple[str, ...], bytes | None]] = []

    def run(
        _binding: KnowledgeSftpBindingV1, args: tuple[str, ...], *, deadline: float, input_bytes: bytes | None = None
    ) -> bytes:
        assert deadline > time.monotonic()
        calls.append((args, input_bytes))
        return next(responses)

    monkeypatch.setattr(repository, "_run_restic", run)
    result = repository.publish_or_observe_access_change_v1(
        record,
        binding=_binding(),
        observation_only=False,
        deadline=time.monotonic() + 1,
    )
    assert len(calls) == 4
    assert calls[1][1] == record.canonical_bytes
    assert calls[-1][0] == ("--no-lock", "dump", _SNAPSHOT, record.repository_path)
    assert result["record_digest"] == "sha256:" + sha256(record.canonical_bytes).hexdigest()
    assert result["access_revision"] == "7"
    assert "record_digest" not in json.loads(record.canonical_bytes)


@pytest.mark.parametrize("observation_only", [False, True])
def test_existing_same_key_is_never_overwritten(monkeypatch: pytest.MonkeyPatch, observation_only: bool) -> None:
    """同一逻辑键已有不同内容时，生产与观察两种调用都不能覆盖。"""
    record = _record()
    calls: list[tuple[str, ...]] = []

    def run(_binding: KnowledgeSftpBindingV1, args: tuple[str, ...], **_kwargs: object) -> bytes:
        calls.append(args)
        return _snapshot(record) if "snapshots" in args else canonical_json_bytes_v1({"different": True})

    monkeypatch.setattr(repository, "_run_restic", run)
    with pytest.raises(repository.AccessChangeRepositoryError, match="conflict"):
        repository.publish_or_observe_access_change_v1(
            record,
            binding=_binding(),
            observation_only=observation_only,
            deadline=time.monotonic() + 1,
        )
    assert all(args[0] == "--no-lock" and "backup" not in args for args in calls)


def test_observer_missing_record_does_not_create_or_lock_repository(monkeypatch: pytest.MonkeyPatch) -> None:
    """独立观察者遇到缺件只能拒绝，不能创建记录或远端锁。"""
    calls: list[tuple[str, ...]] = []

    def run(_binding: KnowledgeSftpBindingV1, args: tuple[str, ...], **_kwargs: object) -> bytes:
        calls.append(args)
        return b"[]"

    monkeypatch.setattr(repository, "_run_restic", run)
    with pytest.raises(repository.AccessChangeRepositoryError, match="missing"):
        repository.publish_or_observe_access_change_v1(
            _record(),
            binding=_binding(),
            observation_only=True,
            deadline=time.monotonic() + 1,
        )
    assert len(calls) == 1 and calls[0][0] == "--no-lock"


@pytest.mark.parametrize("remote_state", ["absent", "present", "conflict", "unavailable"])
def test_fresh_diagnostic_distinguishes_proven_absence_from_unreadable_repository(
    monkeypatch: pytest.MonkeyPatch, remote_state: str,
) -> None:
    """新诊断仅真实空清单可证明缺失；原字节仍须精确读回且任何错误不得降为缺失。"""
    original = _record()
    record = AccessChangePublishRecordV1.from_canonical_bytes(original.canonical_bytes, operation_ref=_OPERATION)
    assert record == original
    with pytest.raises(KnowledgeContractError):
        AccessChangePublishRecordV1.from_canonical_bytes(original.canonical_bytes + b"\n", operation_ref=_OPERATION)
    calls: list[tuple[str, ...]] = []

    def run(_binding: KnowledgeSftpBindingV1, args: tuple[str, ...], **_kwargs: object) -> bytes:
        calls.append(args)
        assert args[0] == "--no-lock" and "backup" not in args
        if remote_state == "unavailable":
            raise repository.AccessChangeRepositoryError("remote_unavailable")
        if "snapshots" in args:
            return b"[]" if remote_state == "absent" else _snapshot(record)
        return b"different" if remote_state == "conflict" else record.canonical_bytes

    monkeypatch.setattr(repository, "_run_restic", run)
    if remote_state in {"conflict", "unavailable"}:
        with pytest.raises(repository.AccessChangeRepositoryError):
            repository.observe_access_change_record_v1(record, binding=_binding(), deadline=time.monotonic() + 1)
    else:
        result = repository.observe_access_change_record_v1(record, binding=_binding(), deadline=time.monotonic() + 1)
        if remote_state == "absent":
            assert result is None and len(calls) == 1
        else:
            assert result is not None and result["record_digest"] == record.record_digest
            assert len(calls) == 2


def test_restic_command_uses_fixed_ssh_configuration_and_no_secret_values(monkeypatch: pytest.MonkeyPatch) -> None:
    """截取唯一实际 Popen argv，固定文件凭据与 SSH 配置不能退化为任意命令入口。"""
    from types import SimpleNamespace

    class Captured(RuntimeError):
        """在创建任何真实进程前结束已捕获的固定命令。"""

    def run(command: tuple[str, ...], **_kwargs: object) -> None:
        assert command[0] == "/opt/lyraflock-kb/runtime-tools/restic"
        options = command[command.index("-o") + 1]
        assert options.startswith("sftp.command=/usr/local/libexec/lyraflock-kb/ssh-restic-v1 -F /dev/null")
        assert "StrictHostKeyChecking=yes" in options and "IdentityAgent=none" in options
        assert "HostKeyAlgorithms=ssh-ed25519" in options and "ProxyCommand=none" in options
        assert "--password-file" in command and "--password-command" not in command
        assert command[-3:] == ("--no-lock", "snapshots", "--json")
        raise Captured

    monkeypatch.setattr(repository, "os", SimpleNamespace(name="posix", pidfd_open=None))
    monkeypatch.setattr(subprocess, "Popen", run)
    with pytest.raises(Captured):
        repository._run_restic(_binding(), ("--no-lock", "snapshots", "--json"), deadline=time.monotonic() + 1)


@pytest.mark.parametrize("observation_only", [False, True])
@pytest.mark.parametrize("execution_failed", [False, True])
def test_worker_binds_record_mount_and_observer_can_read_after_original_deadline(
    monkeypatch: pytest.MonkeyPatch,
    observation_only: bool, execution_failed: bool,
) -> None:
    """producer沿原deadline，晚于原deadline的只读对账只接受宿主本轮新读取期限。"""
    import knowledge_base.workers.access_change_publish_once as worker
    from knowledge_base.workers import one_shot_files

    task = _task()
    record = _record()
    now_ns = 2_000_000_000_000 if observation_only else 1
    deadline_ns = now_ns + 500_000_000_000 if observation_only else task.profile_deadline_boottime_ns
    binding = _binding()
    context = {
        "schema_version": 1,
        "producer_artifact_digest": "sha256:" + "e" * 64,
        "producer_profile_digest": "sha256:" + "f" * 64,
        "task_result_profile_id": "access-change-publish",
        "sftp_binding": binding.to_json_object(),
        "execution_deadline_boottime_ns": str(deadline_ns),
    }
    files = {
        one_shot_files.ONE_SHOT_INPUT_PATH_V1: task.canonical_bytes,
        one_shot_files.ONE_SHOT_PRODUCER_CONTEXT_PATH_V1: canonical_json_bytes_v1(context),
        Path(KNOWLEDGE_ACCESS_CHANGE_RECORD_ROOT_PATH) / _SPACE / "7" / "record.json": record.canonical_bytes,
        Path("/run/secrets/sftp_known_hosts"): (
            f"{binding.remote_host},{binding.remote_ip} ssh-ed25519 {base64.b64encode(_KEY).decode()}\n".encode()
        ),
    }
    if observation_only:
        files[one_shot_files.ONE_SHOT_OBSERVATION_REQUEST_PATH_V1] = canonical_json_bytes_v1(
            {
                "schema_version": 1,
                "broker_identity": {
                    "outbox_ref": task.outbox_ref,
                    "operation_ref": task.operation_ref,
                    "attempt_count": task.attempt_count,
                    "task_code": task.task_code,
                    "task_input_digest": task.input_digest,
                    "producer_profile_digest": context["producer_profile_digest"],
                    "task_result_profile_id": "access-change-publish",
                    "result_field_names_digest": task_result_field_names_digest_v1(ACCESS_CHANGE_RESULT_FIELDS_V1),
                },
                "result_field_names": list(ACCESS_CHANGE_RESULT_FIELDS_V1),
            }
        )

    def read(path: Path, _limit: int, **_kwargs: object) -> bytes:
        if path not in files:
            raise FileNotFoundError(path)
        return files[path]

    calls: list[bool] = []
    published: list[dict[str, object]] = []

    def act(
        actual: AccessChangePublishRecordV1, *, binding: KnowledgeSftpBindingV1, observation_only: bool, deadline: float
    ) -> dict[str, object]:
        assert actual == record and binding == _binding() and deadline > time.monotonic()
        calls.append(observation_only)
        if execution_failed:
            raise RuntimeError("sensitive publication error")
        return {"space_ref": _SPACE}

    monkeypatch.setattr(worker, "read_fixed_worker_file_v1", read)
    monkeypatch.setattr(worker, "_prepare_private_cache", lambda: None)
    monkeypatch.setattr(os, "geteuid", lambda: 10027, raising=False)
    monkeypatch.setattr(time, "CLOCK_BOOTTIME", 7, raising=False)
    monkeypatch.setattr(time, "clock_gettime_ns", lambda _clock: now_ns, raising=False)
    monkeypatch.setattr(worker, "publish_or_observe_access_change_v1", act)
    monkeypatch.setattr(
        one_shot_files, "write_fixed_worker_record_v1",
        lambda payload, **kwargs: published.append(json.loads(payload)),
    )
    if execution_failed:
        with pytest.raises(RuntimeError, match="sensitive publication error"):
            worker.run_access_change_publish_once_v1()
        assert calls == [observation_only]
        if observation_only:
            assert published == []
        else:
            assert len(published) == 1
            assert published[0]["outcome"] == "failed" and published[0]["input_digest"] == task.input_digest
            assert published[0]["result"] == {
                "attempt_count": task.attempt_count, "phase": "execution", "failure_code": "worker_execution_failed",
            }
        return
    worker.run_access_change_publish_once_v1()
    assert calls == [observation_only]
    assert ("result_fields" in published[0]) is observation_only


@pytest.mark.skipif(
    os.name != "posix" or not hasattr(os, "pidfd_open"),
    reason="真实进程生命周期需要提供 pidfd_open 的 Linux Python",
)
@pytest.mark.parametrize("mode", ["output", "deadline", "normal"])
def test_bounded_tool_enforces_output_and_shared_deadline(mode: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """只替换固定工具进程，真实管道与 pidfd 保留输出和期限边界。"""
    popen = subprocess.Popen
    program = (
        "import sys;sys.stdout.buffer.write(sys.stdin.buffer.read())" if mode == "normal"
        else "import sys;sys.stdout.buffer.write(b'x'*1100000)" if mode == "output"
        else "import time;time.sleep(10)"
    )

    def start(
        command: tuple[str, ...], *, stdin: int, stdout: int, stderr: int,
        start_new_session: bool, close_fds: bool, env: Mapping[str, str],
    ) -> subprocess.Popen[bytes]:
        """在测试进程边界替换工具，生产函数仍只能构造原 Restic argv。"""
        assert command[0] == "/opt/lyraflock-kb/runtime-tools/restic"
        return popen(
            (sys.executable, "-I", "-B", "-S", "-c", program), stdin=stdin, stdout=stdout, stderr=stderr,
            start_new_session=start_new_session, close_fds=close_fds, env=env,
        )

    monkeypatch.setattr(subprocess, "Popen", start)
    if mode == "normal":
        result = repository._run_restic(
            _binding(), ("--no-lock", "snapshots", "--json"),
            input_bytes=b"canonical input", deadline=time.monotonic() + 1,
        )
        assert result == b"canonical input"
        return
    with pytest.raises(repository.AccessChangeRepositoryError, match=f"^access_change_tool_{mode}_exceeded$"):
        repository._run_restic(
            _binding(), ("--no-lock", "snapshots", "--json"),
            input_bytes=None, deadline=time.monotonic() + (0.5 if mode == "deadline" else 5),
        )
