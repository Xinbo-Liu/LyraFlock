"""验证原生工作台的真实进程互斥和日志内容边界，不启动或停止测试机上的服务。"""

from __future__ import annotations

import errno
import json
import logging
import os
import stat
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from contextlib import suppress
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

import pytest

from agent_contracts.deployment.native_application import NativeApplicationServiceV1
from app.composition.workbench.installation import WorkbenchInstallation, installation_json, load_installation
from app.filesystem.runtime_volume_locks import OperationLockMode, hold_bound_operation_lock
from app.observability.logger import JsonRedactingFormatter
from deploy.workbench_host.native_logs import validate_native_log_message_v1
from lyraflock_server.native.runtime_lease import operation_lock_path, workbench_writer_lease
from tests.unit.lyraflock_server.installation_support import installation_for

if TYPE_CHECKING:
    from knowledge_base.domain.execution.local_launcher import OneShotTaskInputV1

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="真实 Linux flock 和安装路径")


class _PosixAccountFixture(Protocol):
    """声明维护测试真正需要的 POSIX 账户只读字段。"""

    @property
    def pw_uid(self) -> int:
        """返回测试当前 POSIX 账户的 UID。"""
        ...

    @property
    def pw_gid(self) -> int:
        """返回测试当前 POSIX 账户的 GID。"""
        ...


def _current_posix_account() -> _PosixAccountFixture:
    """仅在实际 POSIX 测试执行时读取当前账户，不依赖生产模块的延迟导入细节。"""

    import pwd

    return pwd.getpwuid(os.geteuid())


def test_workbench_writer_and_maintenance_are_mutually_exclusive(tmp_path: Path) -> None:
    """独立解释器取得原锁；共享运行未退出时维护失败，关闭后维护成功。"""
    config = tmp_path / "installation.json"
    config.write_text("{}")
    lock = tmp_path / "operation.lock"
    lock.touch(mode=0o640)
    lock.chmod(0o640)
    code = (
        "import json,sys; assert sys.flags.no_site; sys.path[:0]=json.loads(sys.argv[1]); "
        "from pathlib import Path; import os; "
        "from app.filesystem.runtime_volume_locks import OperationLockMode, hold_bound_operation_lock; "
        "context=hold_bound_operation_lock(Path(sys.argv[2]), "
        "mode=OperationLockMode.EXCLUSIVE_MAINTENANCE, owner_uid=os.geteuid(), owner_gid=os.getegid(), "
        "expected_effective_uid=os.geteuid()); context.__enter__(); context.__exit__(None,None,None)"
    )

    def probe() -> subprocess.CompletedProcess[str]:
        environment = os.environ.copy()
        environment.pop("PYTHONPATH", None)
        return subprocess.run(
            [sys.executable, "-B", "-S", "-c", code, json.dumps(sys.path), str(lock)],
            capture_output=True, text=True, timeout=5, env=environment,
        )

    with workbench_writer_lease(config):
        assert probe().returncode != 0
    assert probe().returncode == 0
    with (
        hold_bound_operation_lock(lock, mode=OperationLockMode.EXCLUSIVE_MAINTENANCE,
                                  owner_uid=os.geteuid(), owner_gid=os.getegid(), expected_effective_uid=os.geteuid()),
        pytest.raises(ValueError),
        workbench_writer_lease(config),
    ):
        pytest.fail("运行写入不能进入维护窗口")


def test_bound_cleanup_lock_preserves_exact_body_oserror(tmp_path: Path) -> None:
    """实际 flock 释放后透传原业务 OSError 对象，不把文件失败误报成锁身份漂移。"""
    lock = tmp_path / "operation.lock"
    lock.touch(mode=0o640)
    lock.chmod(0o640)
    original = OSError(5, "synthetic fsync failure")
    with pytest.raises(OSError) as caught, hold_bound_operation_lock(
        lock, mode=OperationLockMode.EXCLUSIVE_MAINTENANCE, owner_uid=os.geteuid(), owner_gid=os.getegid(),
        expected_effective_uid=os.geteuid(),
    ):
        raise original
    assert caught.value is original
    with hold_bound_operation_lock(
        lock, mode=OperationLockMode.EXCLUSIVE_MAINTENANCE, owner_uid=os.geteuid(), owner_gid=os.getegid(),
        expected_effective_uid=os.geteuid(),
    ):
        pass


def test_native_retained_logs_accept_safe_driver_events_and_exact_caddy_shutdown(tmp_path: Path) -> None:
    """输出边界后的驱动告警与真实 Caddy 停止事件可保留，额外正文和非法 cache 仍阻断清理。"""
    installation = installation_for(tmp_path, caddy_executable=tmp_path / "caddy")
    backend = NativeApplicationServiceV1("backend", "fixture.service", "/etc/systemd/system/fixture.service",
                                         "sha256:" + "a" * 64, 1041, 1041)
    record = logging.LogRecord("psycopg.pool", logging.WARNING, __file__, 1,
                               "discarding closed connection: %s", ("synthetic private connection",), None)
    line = JsonRedactingFormatter().format(record)
    validate_native_log_message_v1(line, service=backend, installation=installation, uid="1041", process_name="python")
    gateway = NativeApplicationServiceV1("gateway", "fixture-gateway.service",
                                        "/etc/systemd/system/fixture-gateway.service", "sha256:" + "b" * 64, 1042, 1042)
    event = {"level": "info", "ts": 1793934000.5, "logger": "tls.cache.maintenance",
             "msg": "stopped background certificate maintenance", "cache": "0xc0002ad000"}
    validate_native_log_message_v1(json.dumps(event), service=gateway, installation=installation,
                                  uid="1042", process_name="caddy")
    with pytest.raises(ValueError, match="application_gateway_log_time_invalid"):
        validate_native_log_message_v1(json.dumps({**event, "ts": 10**400}), service=gateway,
                                      installation=installation, uid="1042", process_name="caddy")
    assert isinstance(event["msg"], str)
    for changed in ({**event, "body": "synthetic private content"}, {**event, "cache": "private content"},
                    {**event, "msg": event["msg"] + " private content"}, {**event, "level": "error"}):
        with pytest.raises(ValueError, match="application_gateway_log_schema_unregistered"):
            validate_native_log_message_v1(json.dumps(changed), service=gateway, installation=installation,
                                          uid="1042", process_name="caddy")


def test_installation_record_has_bounded_size(tmp_path: Path) -> None:
    """安装记录可以原样读取，过大的记录在写入前拒绝。"""
    installation = installation_for(tmp_path)
    target = tmp_path / "installation.json"
    target.write_text(installation_json(installation), encoding="utf-8")
    assert load_installation(target) == installation
    oversized = installation.model_copy(update={
        "certificate_log_digests": tuple("sha256:" + format(index, "064x") for index in range(999)),
    })
    with pytest.raises(ValueError, match="workbench_installation_exceeds_limit"):
        installation_json(oversized)


def test_native_log_validation_accepts_registered_metadata_and_rejects_body(tmp_path: Path) -> None:
    """账户事件允许固定身份元数据；多余请求字段和伪装成启动日志的正文均拒绝。"""
    installation = installation_for(tmp_path, caddy_executable=tmp_path / "caddy-v2.11.4-and-further")
    service = NativeApplicationServiceV1("backend", "fixture.service", "/etc/systemd/system/fixture.service",
                                         "sha256:" + "a" * 64, 1041, 1041)
    event = {"timestamp": "2026-09-21T00:00:00Z", "level": "info", "logger": "business_workbench.security",
             "message": "workbench_login account_ref=" + "a" * 64}

    def check(value: object) -> None:
        validate_native_log_message_v1(json.dumps(value), service=service, installation=installation,
                                       uid=str(service.uid), process_name="python")

    warning = {**event, "level": "warning", "logger": "uvicorn.error", "message": "Invalid HTTP request received."}
    check(warning)
    for changed in ({**warning, "level": "info"}, {**warning, "detail": "private"},
                    {**warning, "message": warning["message"] + " private"}):
        with pytest.raises(ValueError):
            check(changed)
    with pytest.raises(ValueError):
        validate_native_log_message_v1(json.dumps(warning), service=service, installation=installation,
                                       uid="0", process_name="sudo")

    timing = {"diagnostic": "runtime_phase", "phase": "upload_receive", "state": "started",
              "operation_ref": "01940000-0000-7000-8000-000000000001"}
    check(timing)
    check({**timing, "phase": "upload_prepare", "state": "failed", "duration_ms": 13})
    check({**timing, "phase": "upload_to_import_end", "state": "completed", "duration_ms": 43000})
    for change in ({"message": "正文"}, {"phase": "build"}, {"phase": "upload_to_import_end"}, {"state": "completed"}):
        with pytest.raises(ValueError, match="workbench_retained_log_unregistered"):
            check({**timing, **change})

    check(event)
    operation_ref = "0193d344-9a10-7000-8000-000000000001"
    check({
        "timestamp": "2026-09-21T00:00:00Z",
        "level": "info",
        "logger": "business_workbench.knowledge",
        "message": (
            f"workbench_knowledge_operation account_ref={'a' * 64} operation_ref={operation_ref} "
            "command=knowledge_version.build.v1 state=running"
        ),
    })
    check({
        "timestamp": "2026-09-21T00:00:00Z",
        "level": "warning",
        "logger": "business_workbench.knowledge",
        "message": f"management_followup_unavailable operation_ref={operation_ref}",
    })
    check({
        "timestamp": "2026-09-21T00:00:00Z",
        "level": "warning",
        "logger": "business_workbench.uploads",
        "message": (f"workbench_upload_cleanup_failed upload_ref={operation_ref} "
                    f"receiver_ref={operation_ref} failure_type=ValueError"),
    })
    for action in ("overview", "events", "export"):
        validate_native_log_message_v1(
            f"{installation.application_instance_resources.service('backend')[1]} : PWD=/ ; USER=root ; "
            f"COMMAND={installation.application_instance_resources.runtime_root}/libexec/read-diagnostics " + action,
            service=service, installation=installation, uid="0", process_name="sudo",
        )
    with pytest.raises(ValueError):
        validate_native_log_message_v1(
            "lyraflock-workbench : PWD=/ ; USER=root ; "
            "COMMAND=/usr/local/libexec/lyraflock-workbench/read-diagnostics events private",
            service=service, installation=installation, uid="0", process_name="sudo",
        )
    for invalid_event in ({**event, "request": {"body": "synthetic private content"}},
                    {**event, "message": "workbench_login synthetic private content"},
                    {**event, "message": "workbench_login account_ref=" + "a" * 43},
                    {**event, "message": "Uvicorn running on http://secret.example"}):
        with pytest.raises(ValueError):
            check(invalid_event)
    gateway = NativeApplicationServiceV1("gateway", "fixture-gateway.service",
                                        "/etc/systemd/system/fixture-gateway.service", "sha256:" + "b" * 64, 1042, 1042)
    gateway_installation = installation_for(tmp_path, listen_host="127.0.0.1", listen_port=31922,
                                           caddy_executable=installation.caddy_executable)
    caddy_warning = {
        "level": "warn", "ts": 1.0, "logger": "http.handlers.reverse_proxy",
        "msg": "aborting with incomplete response", "duration": 0.125,
        "error": "writing: http2: stream closed", "upstream": "127.0.0.1:31922",
    }
    validate_native_log_message_v1(
        json.dumps(caddy_warning), service=gateway, installation=gateway_installation,
        uid=str(gateway.uid), process_name="caddy-v2.11.4-a",
    )
    for installation_changes in ({"listen_port": 31923}, {"listen_host": "127.0.0.2"}):
        mismatched_installation = installation_for(
            tmp_path, **{"listen_port": 31922, "caddy_executable": installation.caddy_executable,
                         **installation_changes})
        with pytest.raises(ValueError, match="application_gateway_log_schema_unregistered"):
            validate_native_log_message_v1(
                json.dumps(caddy_warning), service=gateway, installation=mismatched_installation,
                uid=str(gateway.uid), process_name="caddy-v2.11.4-a",
            )
    for selected, executable, processes in (
        (service, installation.python_environment_root / "bin/python", ("systemd", "python", "(python)")),
        (gateway, installation.caddy_executable, ("systemd", "caddy-v2.11.4-a", "(-further)")),
    ):
        assert executable is not None
        for failure, reason in (("at step NAMESPACE spawning", "No such file or directory"),
                                ("at step EXEC spawning", "Permission denied"), ("to execute", "Permission denied")):
            message = f"{selected.unit_name}: Failed {failure} {executable}: {reason}"
            for process in processes:
                validate_native_log_message_v1(message, service=selected, installation=installation,
                                               uid="0", process_name=process)
            for altered_message in (message + " private body", message.replace(str(executable), "/tmp/foreign/python"),
                                    message.replace(selected.unit_name, "foreign.service")):
                with pytest.raises(ValueError, match="workbench_retained_log_unregistered"):
                    validate_native_log_message_v1(altered_message, service=selected, installation=installation,
                                                   uid="0", process_name="systemd")
            with pytest.raises(ValueError, match="workbench_retained_log_unregistered"):
                validate_native_log_message_v1(message, service=selected, installation=installation,
                                               uid="0", process_name="unregistered")
        with pytest.raises(ValueError, match="workbench_retained_log_unregistered"):
            validate_native_log_message_v1(
                f"{selected.unit_name}: Failed at step EXEC spawning "
                f"{tmp_path}/workbench-{'a' * 16}/.venv/bin/python: Permission denied",
                service=selected, installation=installation, uid="0", process_name="systemd",
            )

    historical = tmp_path / "prior-caddy"
    for failure in ("to execute", "at step EXEC spawning"):
        message = f"{gateway.unit_name}: Failed {failure} {historical}: Permission denied"
        with pytest.raises(ValueError, match="workbench_retained_log_unregistered"):
            validate_native_log_message_v1(message, service=gateway, installation=installation, uid="0",
                                           process_name="(or-caddy)")


@pytest.fixture
def operation_lock_installation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> tuple[WorkbenchInstallation, Path]:
    """只把安装位置投影到本节点目录，不启动服务或改动系统账户。"""
    installation = installation_for(tmp_path)
    installation.data_root.mkdir(parents=True, mode=0o700)
    config = installation.installation_path
    config.parent.mkdir(parents=True)
    return installation, operation_lock_path(config)


@pytest.fixture
def application_reconciliation_installation(
    operation_lock_installation: tuple[WorkbenchInstallation, Path],
) -> Iterator[tuple[WorkbenchInstallation, Path]]:
    """建立真实 root 管理的隔离运行根，供持久 owner 文件通过可信读取边界。"""
    installation, _lock = operation_lock_installation
    assert installation.knowledge_run_ref is not None
    with tempfile.TemporaryDirectory(prefix="lyraflock-workbench-reconcile-", dir="/run") as value:
        approved_root = Path(value)
        run_root = approved_root / "runs" / installation.knowledge_run_ref
        run_root.mkdir(parents=True, mode=0o700)
        yield installation.model_copy(update={"knowledge_root": approved_root}), run_root


def _application_reconciliation_roots(installation: WorkbenchInstallation) -> tuple[Path, Path]:
    """通过真实隔离部署能力取得持久 owner 与易失 runtime 的各自宿主路径。"""
    from agent_contracts.deployment.runtime_layout import (
        KNOWLEDGE_PERSISTENT_TASK_RUNTIME_BINDINGS_V1,
        KNOWLEDGE_TASK_BROKER_STATE_ROOT_PATH,
    )
    from knowledge_base.adapters.execution.deployment_paths import bind_isolated_deployment_paths_v1

    assert installation.knowledge_root is not None and installation.knowledge_run_ref is not None
    persistent_path = dict(KNOWLEDGE_PERSISTENT_TASK_RUNTIME_BINDINGS_V1)[KNOWLEDGE_TASK_BROKER_STATE_ROOT_PATH]
    with bind_isolated_deployment_paths_v1(
        approved_test_root=installation.knowledge_root, run_ref=installation.knowledge_run_ref,
        instance_resources=installation.knowledge_resources,
    ) as paths:
        return paths.host_path(Path(persistent_path)), paths.host_path(Path(KNOWLEDGE_TASK_BROKER_STATE_ROOT_PATH))


def _write_application_owner(path: Path, content: bytes) -> None:
    """写入可信读取器要求的真实 root:root、0400、单链接 JSON 文件。"""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.write_bytes(content)
    os.chown(path, 0, 0)
    os.chmod(path, 0o400)
    info = path.lstat()
    assert stat.S_ISREG(info.st_mode)
    assert (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode), info.st_nlink) == (0, 0, 0o400, 1)


def _application_reconciliation_owner_fixture_v1(
    *, producer_uid: int, producer_gid: int, secret_ids: tuple[str, ...],
) -> tuple[OneShotTaskInputV1, dict[str, object], bytes]:
    """用正式 deletion owner builder 产生可被持久账本验证的完整记录。"""

    from knowledge_base.adapters.execution import task_records
    from knowledge_base.domain.execution.local_launcher import OneShotTaskInputV1
    from knowledge_base.domain.governance.outbox import OutboxTaskTypeV1
    from tests.unit.host_runtime.knowledge_base.execution._linux_task_engine_profile_resolution_test_support import (
        _IMAGE_REFERENCE,
        _INVOCATION_REF,
        _profile_v1,
        _regular_task_input_v1,
    )

    base = _regular_task_input_v1()
    task = OneShotTaskInputV1(
        outbox_ref=base.outbox_ref,
        operation_ref=base.operation_ref,
        attempt_count=base.attempt_count,
        task_code=OutboxTaskTypeV1.DELETION.value,
        candidate_lock_digest=base.candidate_lock_digest,
        version_manifest_digest=base.version_manifest_digest,
        database_claimed_at=base.database_claimed_at,
        host_boot_id=base.host_boot_id,
        preclaim_boottime_ns=base.preclaim_boottime_ns,
        profile_deadline_boottime_ns=base.profile_deadline_boottime_ns,
        task_input={"action_code": "delete_target", "target_ref": base.outbox_ref},
    )
    profile = replace(_profile_v1(), task_type=OutboxTaskTypeV1.DELETION)
    record_bytes = task_records.producer_recovery_record_bytes_v1(
        task_records.EngineTaskIdentityV1.from_task_input(task),
        profile,
        image_reference=_IMAGE_REFERENCE,
        producer_uid=producer_uid,
        producer_gid=producer_gid,
        launcher_invocation_ref=_INVOCATION_REF,
        action_code="delete_target",
        secret_ids=secret_ids,
        produced_secret_ids=(),
        has_produced_secret_directory=False,
        has_request_file=False,
    )
    record = json.loads(record_bytes)
    assert isinstance(record, dict)
    return task, record, record_bytes


@pytest.mark.parametrize("failure_step", ["fchown", "fchmod", "fsync"])
def test_operation_lock_initialization_failure_closes_acquired_descriptor(
    operation_lock_installation: tuple[WorkbenchInstallation, Path],
    monkeypatch: pytest.MonkeyPatch, failure_step: str,
) -> None:
    """初始化任一步报错都关闭真实句柄并保留原异常，不要求测试进程具有 chown 特权。"""
    from deploy.workbench_host import native_installation

    installation, lock = operation_lock_installation
    account = _current_posix_account()
    acquired: list[int] = []
    original_open = os.open
    failure = OSError(errno.EIO, "synthetic lock initialization failure")

    def open_lock(path: Path, flags: int, mode: int = 0o777) -> int:
        """保留实际 open 操作，记录应由安装函数独占关闭的句柄。"""
        descriptor = original_open(path, flags, mode)
        acquired.append(descriptor)
        return descriptor

    def fail(*arguments: int) -> None:
        """在指定系统调用边界注入同一错误对象，不代替文件读取和关闭。"""
        assert arguments[0] == acquired[0]
        raise failure

    def accept_owner(descriptor: int, uid: int, gid: int) -> None:
        """仅隔离需特权的所有权设置；本用例在身份验收前已经失败。"""
        assert (descriptor, uid, gid) == (acquired[0], 0, account.pw_gid)

    monkeypatch.setattr(os, "open", open_lock)
    monkeypatch.setattr(os, "fchown", accept_owner)
    monkeypatch.setattr(os, failure_step, fail)
    try:
        with pytest.raises(OSError) as observed:
            native_installation.ensure_operation_lock(installation, account)
        assert observed.value is failure
        assert len(acquired) == 1 and lock.exists()
        with pytest.raises(OSError) as closed:
            os.fstat(acquired[0])
        assert closed.value.errno == errno.EBADF
    finally:
        # 即使关闭断言失败也回收捕获的句柄，避免影响其他测试。
        for descriptor in acquired:
            with suppress(OSError):
                os.close(descriptor)


def test_operation_lock_rejects_fifo_without_waiting_for_writer(
    operation_lock_installation: tuple[WorkbenchInstallation, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """真实 FIFO 在类型检查前不得等待写端；调用真实 os.open 前先核 O_NONBLOCK，避免测试阻塞。"""
    from deploy.workbench_host import native_installation

    installation, lock = operation_lock_installation
    os.mkfifo(lock, 0o640)
    original_open = os.open
    acquired: list[int] = []

    def open_lock(path: Path, flags: int, mode: int = 0o777) -> int:
        """既有路径以非阻塞方式取得真实 FD，再交原身份规则拒绝。"""
        if not flags & os.O_CREAT:
            assert flags & os.O_NONBLOCK, "类型校验前不能阻塞等待 FIFO 写端"
        descriptor = original_open(path, flags, mode)
        acquired.append(descriptor)
        return descriptor

    monkeypatch.setattr(os, "open", open_lock)
    with pytest.raises(ValueError, match="^workbench_operation_lock_identity_invalid$"):
        native_installation.ensure_operation_lock(installation, _current_posix_account())
    assert len(acquired) == 1 and lock.is_fifo()
    with pytest.raises(OSError) as closed:
        os.fstat(acquired[0])
    assert closed.value.errno == errno.EBADF


@pytest.mark.parametrize("invalid_kind", ["nonempty", "symlink", "hardlink", "mode"])
def test_operation_lock_does_not_repair_or_replace_invalid_existing_inode(
    operation_lock_installation: tuple[WorkbenchInstallation, Path], invalid_kind: str,
) -> None:
    """拒绝既有非法文件时保留原 inode、权限和内容，不能通过重建锁绕过在途互斥。"""
    from deploy.workbench_host import native_installation

    installation, lock = operation_lock_installation
    target = lock.with_name("other-file")
    target.write_bytes(b"retained")
    if invalid_kind == "symlink":
        lock.symlink_to(target)
    elif invalid_kind == "hardlink":
        os.link(target, lock)
    else:
        lock.write_bytes(b"retained" if invalid_kind == "nonempty" else b"")
        lock.chmod(0o600 if invalid_kind == "mode" else 0o640)
    before = lock.lstat()
    with pytest.raises((ValueError, OSError)):
        native_installation.ensure_operation_lock(installation, _current_posix_account())
    after = lock.lstat()
    assert (before.st_dev, before.st_ino, before.st_mode) == (after.st_dev, after.st_ino, after.st_mode)
    assert target.read_bytes() == b"retained"
    assert lock.read_bytes() == (b"" if invalid_kind == "mode" else b"retained")


@pytest.mark.skipif(os.name != "posix" or (hasattr(os, "geteuid") and os.geteuid() != 0),
                    reason="真实安装所有权设置需要 root")
@pytest.mark.requires_root
def test_operation_lock_initialization_preserves_valid_inode_across_reentry(
    operation_lock_installation: tuple[WorkbenchInstallation, Path],
) -> None:
    """真实 root 安装能创建合规空锁；再次进入只验证原 inode，不重建或改写它。"""
    from deploy.workbench_host import native_installation

    installation, lock = operation_lock_installation
    account = _current_posix_account()
    native_installation.ensure_operation_lock(installation, account)
    before = lock.stat()
    assert before.st_size == 0 and before.st_nlink == 1
    assert (before.st_uid, before.st_gid, before.st_mode & 0o777) == (0, account.pw_gid, 0o640)
    native_installation.ensure_operation_lock(installation, account)
    after = lock.stat()
    assert (before.st_dev, before.st_ino, before.st_mtime_ns) == (after.st_dev, after.st_ino, after.st_mtime_ns)


@pytest.mark.skipif(os.name != "posix" or (hasattr(os, "geteuid") and os.geteuid() != 0),
                    reason="真实安装所有权设置需要 root")
@pytest.mark.requires_root
def test_native_installation_prepares_plugin_control_parent(
    operation_lock_installation: tuple[WorkbenchInstallation, Path],
) -> None:
    """全新原生实例完成安装后，插件运行时无需创建缺失的状态卷即可启动控制目录。"""
    from agent_contracts.plugins.paths import plugin_control_root
    from app.infrastructure.plugins.control import prepare_control_root
    from deploy.workbench_host import native_installation

    installation, _lock = operation_lock_installation
    control = plugin_control_root(installation.data_root)
    assert not control.parent.exists()
    account = _current_posix_account()
    native_installation.ensure_operation_lock(installation, account)
    prepare_control_root(control)
    before = control.parent.stat()
    assert (before.st_uid, before.st_gid, before.st_mode & 0o777) == (
        account.pw_uid, account.pw_gid, 0o700,
    )
    native_installation.ensure_operation_lock(installation, account)
    assert control.parent.stat().st_ino == before.st_ino and control.is_dir()


@pytest.mark.parametrize("invalid_kind", ["mode", "symlink", "file"])
def test_native_installation_rejects_invalid_plugin_state_parent(
    operation_lock_installation: tuple[WorkbenchInstallation, Path], invalid_kind: str,
) -> None:
    """既有插件状态父目录不合规时拒绝启动，保留原对象而不自动修复权限或链接。"""
    from agent_contracts.plugins.paths import plugin_control_root
    from deploy.workbench_host import native_installation

    installation, _lock = operation_lock_installation
    parent = plugin_control_root(installation.data_root).parent
    if invalid_kind == "mode":
        parent.mkdir(mode=0o755)
        parent.chmod(0o755)
    elif invalid_kind == "symlink":
        parent.symlink_to(installation.data_root, target_is_directory=True)
    else:
        parent.write_bytes(b"retained")
    before = parent.lstat()
    with pytest.raises(ValueError, match="^workbench_state_directory_identity_invalid$"):
        native_installation.ensure_operation_lock(installation, _current_posix_account())
    after = parent.lstat()
    assert (before.st_ino, before.st_mode) == (after.st_ino, after.st_mode)


_ROOT_REQUIRED = pytest.mark.skipif(
    not hasattr(os, "geteuid") or os.geteuid() != 0,
    reason="真实 root-owned persistent broker-state 文件需要 root",
)


@_ROOT_REQUIRED
@pytest.mark.requires_root
def test_application_reconciliation_allows_first_install_without_persistent_owner(
    application_reconciliation_installation: tuple[WorkbenchInstallation, Path],
) -> None:
    """首装没有持久 owner 目录时可继续，检查不创建 runtime 或持久状态。"""
    from deploy.workbench_host import native_installation

    installation, _run_root = application_reconciliation_installation
    owners, runtime = _application_reconciliation_roots(installation)
    runtime.mkdir(parents=True, mode=0o700)
    assert not owners.exists() and not tuple(runtime.iterdir())

    native_installation.require_application_reconciliation_complete(installation)

    assert not owners.exists() and not tuple(runtime.iterdir())


@_ROOT_REQUIRED
@pytest.mark.requires_root
def test_application_reconciliation_allows_retired_run_without_recreating_it(
    application_reconciliation_installation: tuple[WorkbenchInstallation, Path],
) -> None:
    """完整退役后旧账本不存在；接续检查不要求旧部署存活，也不重新创建 run。"""
    from deploy.workbench_host import native_installation

    installation, run_root = application_reconciliation_installation
    run_root.rmdir()
    native_installation.require_application_reconciliation_complete(installation)
    assert not run_root.exists()


@_ROOT_REQUIRED
@pytest.mark.parametrize("invalid_kind", ["dangling-symlink", "group-writable", "non-directory"])
@pytest.mark.requires_root
def test_application_reconciliation_rejects_invalid_ancestor_of_missing_ledger(
    application_reconciliation_installation: tuple[WorkbenchInstallation, Path], invalid_kind: str,
) -> None:
    """账本缺失不掩盖 run 祖先被替换成链接、可写目录或普通文件。"""
    from deploy.workbench_host import native_installation

    installation, run_root = application_reconciliation_installation
    if invalid_kind == "group-writable":
        run_root.chmod(0o770)
    else:
        run_root.rmdir()
        if invalid_kind == "dangling-symlink":
            run_root.symlink_to(run_root.parent / "absent-target", target_is_directory=True)
        else:
            run_root.write_bytes(b"invalid run")
    with pytest.raises(ValueError, match="^maintenance_owner_invalid$"):
        native_installation.require_application_reconciliation_complete(installation)


@_ROOT_REQUIRED
@pytest.mark.requires_root
def test_application_reconciliation_keeps_build_wake_markers_outside_owner_records(
    application_reconciliation_installation: tuple[WorkbenchInstallation, Path],
) -> None:
    """同持久目录的真实构建唤醒格式不属于 producer owner，不误阻断安装或删除标记。"""
    from deploy.workbench_host import native_installation
    from knowledge_base.adapters.build.build_wake import _build_wake_marker_bytes_v1

    installation, _run_root = application_reconciliation_installation
    owners, _runtime = _application_reconciliation_roots(installation)
    task, _record, _content = _application_reconciliation_owner_fixture_v1(
        producer_uid=23041, producer_gid=23041, secret_ids=(),
    )
    marker = owners / f"{task.operation_ref}.build-wake.json"
    content = _build_wake_marker_bytes_v1(task.operation_ref, 1, 1)
    _write_application_owner(marker, content)

    native_installation.require_application_reconciliation_complete(installation)

    assert marker.read_bytes() == content


@_ROOT_REQUIRED
@pytest.mark.requires_root
def test_application_reconciliation_rejects_persistent_owner_after_runtime_stops_and_allows_move(
    application_reconciliation_installation: tuple[WorkbenchInstallation, Path],
) -> None:
    """易失 runtime 为空不抹去待恢复 owner；移走真实 owner 后核验才放行。"""
    from deploy.workbench_host import native_installation

    installation, _run_root = application_reconciliation_installation
    owners, runtime = _application_reconciliation_roots(installation)
    owners.mkdir(parents=True, mode=0o700)
    runtime.mkdir(parents=True, mode=0o700)
    task, _record, original = _application_reconciliation_owner_fixture_v1(
        producer_uid=23041, producer_gid=23041, secret_ids=(),
    )
    owner = owners / f"{task.outbox_ref}.json"
    _write_application_owner(owner, original)
    assert not tuple(runtime.iterdir())

    with pytest.raises(ValueError, match="^maintenance_application_reconciliation_required$"):
        native_installation.require_application_reconciliation_complete(installation)

    moved = owners / f"{task.outbox_ref}.reconciled"
    owner.rename(moved)
    native_installation.require_application_reconciliation_complete(installation)
    assert not owner.exists() and moved.read_bytes() == original
    assert not tuple(runtime.iterdir())


@_ROOT_REQUIRED
@pytest.mark.requires_root
def test_application_reconciliation_rejects_pending_adopted_cleanup_owner(
    application_reconciliation_installation: tuple[WorkbenchInstallation, Path],
) -> None:
    """只有 adopted cleanup 收据保留应用 owner 时也必须要求先完成对账。"""
    from deploy.workbench_host import native_installation
    from knowledge_base.adapters.execution import task_records

    installation, _run_root = application_reconciliation_installation
    owners, _runtime = _application_reconciliation_roots(installation)
    owners.mkdir(parents=True, mode=0o700)

    task, record, _record_bytes = _application_reconciliation_owner_fixture_v1(
        producer_uid=23041, producer_gid=23041, secret_ids=(),
    )
    context = {
        key: record[key]
        for key in ("producer_artifact_digest", "producer_profile_digest", "task_result_profile_id")
    }
    receipt = task_records.AdoptedCleanupV1(task, context, record, "c" * 64).canonical_bytes
    receipt_path = owners / f"{task.outbox_ref}.cleanup.json"
    _write_application_owner(receipt_path, receipt)

    with pytest.raises(ValueError, match="^maintenance_application_reconciliation_required$"):
        native_installation.require_application_reconciliation_complete(installation)


@_ROOT_REQUIRED
@pytest.mark.parametrize(
    ("producer_uid", "producer_gid", "secret_ids"),
    [
        (0, 0, ()),
        (23041, 23041, ("secret_ref",)),
    ],
)
@pytest.mark.requires_root
def test_application_reconciliation_allows_non_pending_owner_records(
    application_reconciliation_installation: tuple[WorkbenchInstallation, Path],
    producer_uid: int,
    producer_gid: int,
    secret_ids: tuple[str, ...],
) -> None:
    """root 生产者和仍持有 secret 引用的应用 owner 不属于待恢复空列表状态。"""
    from deploy.workbench_host import native_installation

    installation, _run_root = application_reconciliation_installation
    owners, _runtime = _application_reconciliation_roots(installation)
    task, _record, content = _application_reconciliation_owner_fixture_v1(
        producer_uid=producer_uid, producer_gid=producer_gid, secret_ids=secret_ids,
    )
    _write_application_owner(owners / f"{task.outbox_ref}.json", content)

    native_installation.require_application_reconciliation_complete(installation)


@_ROOT_REQUIRED
@pytest.mark.parametrize(
    "invalid_kind",
    [
        "non-object",
        "missing-secret-ids",
        "wrong-secret-ids-type",
        "missing-producer-uid",
        "wrong-producer-uid-type",
        "mismatched-filename",
        "noncanonical",
    ],
)
@pytest.mark.requires_root
def test_application_reconciliation_fails_closed_for_invalid_owner_records(
    application_reconciliation_installation: tuple[WorkbenchInstallation, Path], invalid_kind: str,
) -> None:
    """owner envelope 缺字段、类型错误、错名或非规范字节均不可跳过对账。"""
    from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
    from deploy.workbench_host import native_installation

    installation, _run_root = application_reconciliation_installation
    owners, _runtime = _application_reconciliation_roots(installation)
    task, record, content = _application_reconciliation_owner_fixture_v1(
        producer_uid=23041, producer_gid=23041, secret_ids=(),
    )
    owner_name = f"{task.outbox_ref}.json"
    if invalid_kind == "non-object":
        content = b"[]"
    elif invalid_kind == "missing-secret-ids":
        record.pop("secret_ids")
        content = canonical_json_bytes_v1(record)
    elif invalid_kind == "wrong-secret-ids-type":
        record["secret_ids"] = "secret_ref"
        content = canonical_json_bytes_v1(record)
    elif invalid_kind == "missing-producer-uid":
        record.pop("producer_uid")
        content = canonical_json_bytes_v1(record)
    elif invalid_kind == "wrong-producer-uid-type":
        record["producer_uid"] = True
        content = canonical_json_bytes_v1(record)
    elif invalid_kind == "mismatched-filename":
        owner_name = f"{task.operation_ref}.json"
    else:
        assert invalid_kind == "noncanonical"
        content += b"\n"
    _write_application_owner(owners / owner_name, content)

    with pytest.raises(ValueError, match="^maintenance_owner_invalid$"):
        native_installation.require_application_reconciliation_complete(installation)


@_ROOT_REQUIRED
@pytest.mark.parametrize("invalid_kind", ["symlink", "hardlink", "mode", "owner"])
@pytest.mark.requires_root
def test_application_reconciliation_requires_trusted_single_link_owner_json(
    application_reconciliation_installation: tuple[WorkbenchInstallation, Path], invalid_kind: str,
) -> None:
    """owner 必须由可信读取器以 root:root、0400、单链接普通文件稳定读取。"""
    from deploy.workbench_host import native_installation

    installation, run_root = application_reconciliation_installation
    owners, _runtime = _application_reconciliation_roots(installation)
    owners.mkdir(parents=True, mode=0o700)
    task, _record, content = _application_reconciliation_owner_fixture_v1(
        producer_uid=23041, producer_gid=23041, secret_ids=("secret_ref",),
    )
    owner = owners / f"{task.outbox_ref}.json"
    if invalid_kind == "symlink":
        target = run_root / "owner-target"
        _write_application_owner(target, content)
        owner.symlink_to(target)
    elif invalid_kind == "hardlink":
        target = run_root / "owner-target"
        _write_application_owner(target, content)
        os.link(target, owner)
        assert owner.stat().st_nlink == 2
    else:
        _write_application_owner(owner, content)
        if invalid_kind == "mode":
            owner.chmod(0o440)
        else:
            os.chown(owner, 65_534, 0)
            assert owner.stat().st_uid != 0

    with pytest.raises(ValueError, match="^maintenance_owner_invalid$"):
        native_installation.require_application_reconciliation_complete(installation)


@_ROOT_REQUIRED
@pytest.mark.parametrize("invalid_kind", ["symlink", "group-writable", "non-root-owner"])
@pytest.mark.requires_root
def test_application_reconciliation_requires_trusted_persistent_owner_directory(
    application_reconciliation_installation: tuple[WorkbenchInstallation, Path], invalid_kind: str,
) -> None:
    """持久 owner 根不能是链接、组可写目录或非 root 所有目录。"""
    from deploy.workbench_host import native_installation

    installation, run_root = application_reconciliation_installation
    owners, _runtime = _application_reconciliation_roots(installation)
    owners.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if invalid_kind == "symlink":
        target = run_root / "owner-directory-target"
        target.mkdir(mode=0o700)
        owners.symlink_to(target, target_is_directory=True)
    else:
        owners.mkdir(mode=0o700)
        if invalid_kind == "group-writable":
            owners.chmod(0o770)
        else:
            os.chown(owners, 65_534, 0)
            assert owners.lstat().st_uid != 0

    with pytest.raises(ValueError, match="^maintenance_owner_invalid$"):
        native_installation.require_application_reconciliation_complete(installation)
