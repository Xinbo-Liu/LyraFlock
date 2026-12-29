"""真实 Unix 帧和空网络空间核对授权中继；受限端只能请求当前操作的权限裁决。"""

from __future__ import annotations

import os
import socket
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

from agent_contracts.knowledge.analysis import AcceptedKnowledgeActorV1
from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from knowledge_base.adapters.execution import operation_authority_relay as relay_module
from knowledge_base.adapters.execution._posix_scm_rights import send_seqpacket_v1
from knowledge_base.adapters.execution.deployment_paths import PRODUCTION_DEPLOYMENT_PATHS_V1
from knowledge_base.domain.execution.local_launcher import LocalLauncherFailure
from knowledge_base.domain.governance.management_access_context import ManagementAccessContextV1, ManagementRoleV1
from knowledge_base.domain.import_processing.import_operation_identity import ImportOperationIdentityV1

pytestmark = [
    pytest.mark.security,
    pytest.mark.platform_linux,
    pytest.mark.skipif(
        sys.platform != "linux" or getattr(os, "geteuid", lambda: -1)() != 0,
        reason="需要 Linux root 的 SCM_CREDENTIALS 与真实空网络空间",
    ),
]
_REF = "01940000-0000-7000-8000-000000000001"
_DIGEST = "sha256:" + "a" * 64


def _now() -> int:
    return time.clock_gettime_ns(time.CLOCK_BOOTTIME)


def _operation() -> ImportOperationIdentityV1:
    started = _now() - 1
    return ImportOperationIdentityV1(_REF, started, started + 691_200_000_000_000)


def _authority() -> ManagementAccessContextV1:
    return ManagementAccessContextV1(
        AcceptedKnowledgeActorV1(
            identity_source="workbench",
            user_account_ref="fixture-account",
            organization_context_ref="org-a",
            department_refs=("dept-a",),
            position_refs=(),
            effective_scope_refs=("knowledge:read",),
        ),
        ManagementRoleV1.MEMBER,
    )


@contextmanager
def _pair() -> Iterator[tuple[relay_module.OperationAuthorityRelayV1, relay_module.OperationAuthorityRelayClientV1]]:
    operation = _operation()
    relay = relay_module.OperationAuthorityRelayV1(
        operation=operation,
        deployment_paths=PRODUCTION_DEPLOYMENT_PATHS_V1,
        boottime_ns=_now,
    )
    child = socket.socket(fileno=os.dup(relay.child_descriptor))
    client = relay_module.OperationAuthorityRelayClientV1(
        child,
        operation=operation,
        launcher_pid=os.getpid(),
        boottime_ns=_now,
    )
    try:
        relay.start(broker_pid=os.getpid())
        yield relay, client
    finally:
        client.close()
        relay.close()


@pytest.mark.requires_root
def test_every_request_rechecks_authority_and_revocation_is_not_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    observed: list[dict[str, object]] = []

    def resolve(**arguments: object) -> ManagementAccessContextV1 | None:
        observed.append(arguments)
        return _authority() if len(observed) == 1 else None

    monkeypatch.setattr(relay_module, "resolve_operation_authority_v1", resolve)
    with _pair() as (_relay, client):
        assert client.resolve(operation_ref=_REF, request_digest=_DIGEST) == _authority()
        assert client.resolve(operation_ref=_REF, request_digest=_DIGEST) is None
    assert len(observed) == 2
    assert all(
        arguments["operation_ref"] == _REF
        and arguments["request_digest"] == _DIGEST
        and isinstance(arguments["timeout_seconds"], float)
        and 0 < arguments["timeout_seconds"] <= 5
        for arguments in observed
    )


@pytest.mark.requires_root
def test_unavailable_host_closes_channel_without_returning_revocation(monkeypatch: pytest.MonkeyPatch) -> None:
    def unavailable(**_arguments: object) -> None:
        raise OSError("synthetic unavailable")

    monkeypatch.setattr(relay_module, "resolve_operation_authority_v1", unavailable)
    with _pair() as (_relay, client), pytest.raises(LocalLauncherFailure, match="authority_unavailable"):
        client.resolve(operation_ref=_REF, request_digest=_DIGEST)


@pytest.mark.requires_root
def test_changed_digest_or_operation_cannot_select_another_authority(monkeypatch: pytest.MonkeyPatch) -> None:
    observed: list[str] = []
    monkeypatch.setattr(
        relay_module, "resolve_operation_authority_v1", lambda **arguments: observed.append(arguments["request_digest"])
    )
    with _pair() as (_relay, client):
        assert client.resolve(operation_ref=_REF, request_digest=_DIGEST) is None
        for ref, digest in ((_REF, "sha256:" + "b" * 64), ("01940000-0000-7000-8000-000000000002", _DIGEST)):
            with pytest.raises(LocalLauncherFailure, match="authority_request_invalid"):
                client.resolve(operation_ref=ref, request_digest=digest)
    assert observed == [_DIGEST]


@pytest.mark.parametrize("defect", ("sequence", "identity", "unknown_field", "fd", "oversize", "pid"))
@pytest.mark.requires_root
def test_malformed_or_foreign_frame_never_calls_account_helper(
    monkeypatch: pytest.MonkeyPatch,
    defect: str,
) -> None:
    observed: list[object] = []
    monkeypatch.setattr(relay_module, "resolve_operation_authority_v1", lambda **arguments: observed.append(arguments))
    operation = _operation()
    relay = relay_module.OperationAuthorityRelayV1(
        operation=operation,
        deployment_paths=PRODUCTION_DEPLOYMENT_PATHS_V1,
        boottime_ns=_now,
    )
    child = socket.socket(fileno=os.dup(relay.child_descriptor))
    child.settimeout(2)
    null = os.open(os.devnull, os.O_RDONLY)
    try:
        relay.start(broker_pid=os.getpid() + (1 if defect == "pid" else 0))
        request: dict[str, object] = {
            "version": 1,
            "operation_ref": _REF,
            "operation_identity_digest": operation.digest,
            "request_digest": _DIGEST,
            "sequence": 1,
        }
        if defect == "sequence":
            request["sequence"] = 2
        elif defect == "identity":
            request["operation_identity_digest"] = "sha256:" + "b" * 64
        elif defect == "unknown_field":
            request["sql"] = "SELECT secret"
        payload = b"x" * 5000 if defect == "oversize" else canonical_json_bytes_v1(request)
        send_seqpacket_v1(child, payload, descriptors=(null,) if defect == "fd" else (), maximum_payload_bytes=6000)
        assert child.recv(1) == b""
        assert observed == []
    finally:
        child.close()
        relay.close()
        os.close(null)


@pytest.mark.requires_root
@pytest.mark.release
def test_empty_network_broker_uses_host_relay_and_inherits_no_database_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """子进程真实 unshare；宿主每次裁决仍在原网络空间，子端仅继承专用 Unix 能力。"""
    from knowledge_base.workers.content_task_broker_once import _enter_empty_network_namespace_v1

    launcher_pid = os.getpid()
    host_namespace = os.readlink("/proc/self/ns/net")
    observed: list[str] = []

    def resolve(**_arguments: object) -> ManagementAccessContextV1 | None:
        observed.append(os.readlink("/proc/self/ns/net"))
        return _authority() if len(observed) == 1 else None

    monkeypatch.setattr(relay_module, "resolve_operation_authority_v1", resolve)
    operation = _operation()
    relay = relay_module.OperationAuthorityRelayV1(
        operation=operation,
        deployment_paths=PRODUCTION_DEPLOYMENT_PATHS_V1,
        boottime_ns=_now,
    )
    # fork 发生在线程启动之前，避免复制执行中的锁或数据库连接。
    child_pid = os.fork()
    if child_pid == 0:
        try:
            relay._server.close()
            client = relay_module.OperationAuthorityRelayClientV1(
                relay._child,
                operation=operation,
                launcher_pid=launcher_pid,
                boottime_ns=_now,
            )
            _enter_empty_network_namespace_v1(launcher_pid=launcher_pid)
            assert os.readlink("/proc/self/ns/net") != host_namespace
            assert len(Path("/proc/net/route").read_text().splitlines()) <= 1
            assert client.resolve(operation_ref=_REF, request_digest=_DIGEST) == _authority()
            assert client.resolve(operation_ref=_REF, request_digest=_DIGEST) is None
            client.close()
        except BaseException:
            import traceback
            traceback.print_exc()
            os._exit(1)
        os._exit(0)
    try:
        relay.start(broker_pid=child_pid)
        _, status = os.waitpid(child_pid, 0)
        assert os.waitstatus_to_exitcode(status) == 0
        assert observed == [host_namespace, host_namespace]
    finally:
        relay.close()
