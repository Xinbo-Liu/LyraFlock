"""验证宿主内容任务 broker 的冻结消息、身份与清理状态机。"""

from __future__ import annotations

import importlib
import json
import os
import signal
import socket
from dataclasses import fields
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import BinaryIO, cast

import pytest

from agent_contracts.foundation.visual_index import VisualReading
from agent_contracts.knowledge.analysis import AcceptedKnowledgeActorV1
from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from knowledge_base.domain.build.build_broker import IMPORT_BUILD_WORKER_GID_V1, IMPORT_BUILD_WORKER_UID_V1
from knowledge_base.domain.governance.management_access_context import ManagementAccessContextV1, ManagementRoleV1
from knowledge_base.domain.import_processing.import_operation_identity import ImportOperationIdentityV1
from knowledge_base.ports.content_task_broker_host import (
    ContentBrokerChildHandleV1,
    ContentBrokerLockedProfileV1,
    ContentBrokerMalwareExecutionV1,
    ContentBrokerMalwareLaunchV1,
    ContentBrokerParentIdentityV1,
    ContentBrokerParserLaunchV1,
    ContentBrokerSignatureFileV1,
    ContentBrokerSignatureSnapshotV1,
)
from knowledge_base.workers import content_task_broker_once as worker

_FCNTL = importlib.import_module("fcntl") if os.name == "posix" else None
_OPERATION_REF = "018f0a12-3456-7001-8000-000000000001"
_SCAN_REF = "018f0a12-3456-7002-8000-000000000002"
_DIGEST = "sha256:" + "1" * 64
_STARTED_NS = 1_000_000_000
_DEADLINE_NS = _STARTED_NS + 691_200 * 1_000_000_000

_requires_linux_memfd = pytest.mark.skipif(
    os.name != "posix" or not hasattr(os, "memfd_create") or _FCNTL is None,
    reason="需要 Linux sealed memfd 与 /proc/self/fd",
)


@pytest.mark.parametrize("fault", (None, "ipv4", "up", "gateway", "interface", "extra", "malformed"))
def test_empty_network_routes_accepts_only_kernel_reject_sentinels(fault: str | None) -> None:
    """空表和内核 lo 哨兵可接受；真实默认路由、换接口或非闭集条目必须拒绝。"""
    fields = ["0" * 32, "00", "0" * 32, "00", "0" * 32, "ffffffff", "00000001", "00000000", "00200200", "lo"]
    ipv4: list[str] = []
    if fault == "ipv4":
        ipv4 = ["lo 00000000 00000000 0001"]
    elif fault == "up":
        fields[8] = "00200201"
    elif fault == "gateway":
        fields[4] = "0" * 31 + "1"
    elif fault == "interface":
        fields[9] = "eth0"
    elif fault == "malformed":
        fields.pop()
    ipv6 = [" ".join(fields)] * (3 if fault == "extra" else 2)
    assert worker._empty_network_routes_v1(ipv4, ipv6) is (fault is None)  # noqa: SLF001
    if fault is None:
        assert worker._empty_network_routes_v1([], [])  # noqa: SLF001
        assert worker._empty_network_routes_v1(  # noqa: SLF001
            ["Iface Destination Gateway Flags RefCnt Use Metric Mask MTU Window IRTT"], []
        )


@pytest.mark.parametrize("fault", ("interface", "up", "ipv4", "ipv6"))
def test_empty_network_preflight_rejects_live_network_facts(
    monkeypatch: pytest.MonkeyPatch, fault: str,
) -> None:
    """进入新 namespace 后仍逐项拒绝非 lo、接口启用及任意 IPv4/IPv6 地址。"""
    namespace_calls = 0

    def namespace_stat(_path: object) -> SimpleNamespace:
        nonlocal namespace_calls
        namespace_calls += 1
        return SimpleNamespace(st_dev=1, st_ino=namespace_calls)

    with monkeypatch.context() as patch:
        patch.setattr(os, "stat", namespace_stat)
        patch.setattr(os, "unshare", lambda _flags: None, raising=False)
        patch.setattr(socket, "if_nameindex", lambda: [(1, "lo")] + ([(2, "eth0")] if fault == "interface" else []))
        patch.setattr(worker, "_current_loopback_flags_v1", lambda: 9 if fault == "up" else 8)
        patch.setattr(worker, "_loopback_has_ipv4_address_v1", lambda: fault == "ipv4")
        patch.setattr(
            worker, "_read_fixed_small_file_v1",
            lambda path: (
                "00000000000000000000000000000001 01 80 10 80 lo"
                if fault == "ipv6" and path.name == "if_inet6" else ""
            ),
        )
        with pytest.raises(worker.ContentTaskBrokerRuntimeFailure, match="content_task_broker_protocol_invalid"):
            worker._enter_empty_network_namespace_v1(launcher_pid=10)  # noqa: SLF001


@pytest.mark.parametrize(
    ("path", "accepted"),
    [
        (f"/run/lyraflock-kb/content-task-broker/{_OPERATION_REF}", True),
        (
            f"/tmp/lyraflock-kb-test-973e1fe7-run01/runtime/lyraflock-kb/content-task-broker/{_OPERATION_REF}",
            False,
        ),
        (
            f"/tmp/lyraflock-kb-followup/runs/0193d344-9a10-7000-8000-000000000001/runtime/lyraflock-kb/content-task-broker/{_OPERATION_REF}",
            True,
        ),
        (f"/tmp/lyraflock-kb-followup/runs/free-form/runtime/lyraflock-kb/content-task-broker/{_OPERATION_REF}", False),
        (
            "/srv/lyraflock-workbench-knowledge/runs/0193d344-9a10-7000-8000-000000000001/"
            f"runtime/lyraflock-kb/content-task-broker/{_OPERATION_REF}", True,
        ),
        (f"/tmp/arbitrary/runtime/lyraflock-kb/content-task-broker/{_OPERATION_REF}", False),
        (f"/run/lyraflock-kb/content-task-broker/../{_OPERATION_REF}", False),
    ],
)
def test_operation_directory_shape_accepts_only_production_or_managed_isolated_root(
    path: str,
    accepted: bool,
) -> None:
    """核对生产目录或受管隔离根及操作目录后缀，目录归属另由 launcher 验证。"""

    assert (
        worker._is_managed_operation_directory_shape_v1(  # noqa: SLF001
            PurePosixPath(path),
            operation_ref=_OPERATION_REF,
        )
        is accepted
    )


_requires_linux_openat2 = pytest.mark.skipif(
    os.name != "posix"
    or not hasattr(os, "uname")
    or os.uname().machine.lower() not in {"amd64", "x86_64"}
    or int(getattr(os, "O_PATH", 0)) == 0,
    reason="需要锁定 linux_amd64 openat2 运行时",
)


class _Host:
    """只记录生命周期调用；协议单测不模拟 Docker。"""

    def __init__(self, *, fail_abort: bool = False, fail_cleanup: bool = False) -> None:
        self.fail_abort = fail_abort
        self.fail_cleanup = fail_cleanup
        self.abort_calls = 0
        self.cleanup_calls = 0

    def resolve_operation_authority(
        self, *, operation_ref: str, request_digest: str
    ) -> ManagementAccessContextV1 | None:
        """未绑定身份探测的生命周期场景不能偷偷取得授权成功。"""
        raise AssertionError("本场景不请求业务主体复核")

    def load_locked_profile(
        self,
        *,
        operation_ref: str,
        operation_root_descriptor: int,
        deadline_boottime_ns: int,
        lifecycle_control_descriptor: int,
    ) -> ContentBrokerLockedProfileV1:
        del (
            operation_ref,
            operation_root_descriptor,
            deadline_boottime_ns,
            lifecycle_control_descriptor,
        )
        return ContentBrokerLockedProfileV1(
            candidate_lock_digest=_DIGEST,
            version_manifest_digest=_DIGEST,
            resolved_input_digest=_DIGEST,
            verifier_identity_digest=_DIGEST,
            scanner_identity_digest=_DIGEST,
            docling_image_manifest_digest=_DIGEST,
            docling_parser_policy_digest=_DIGEST,
        )

    def verify_parent_launch(
        self,
        identity: ContentBrokerParentIdentityV1,
        *,
        deadline_boottime_ns: int,
        lifecycle_control_descriptor: int,
    ) -> None:
        del identity, deadline_boottime_ns, lifecycle_control_descriptor

    def verify_parent_connection(
        self,
        identity: ContentBrokerParentIdentityV1,
        *,
        deadline_boottime_ns: int,
        host_pid: int,
        lifecycle_control_descriptor: int,
        parent_connection_descriptor: int,
    ) -> None:
        del (
            identity,
            deadline_boottime_ns,
            host_pid,
            lifecycle_control_descriptor,
            parent_connection_descriptor,
        )

    def initialize_signature_snapshot(
        self,
        *,
        operation_ref: str,
        operation_directory: Path,
        operation_root_descriptor: int,
        lifecycle_control_descriptor: int,
        parent_connection_descriptor: int,
        deadline_boottime_ns: int,
    ) -> ContentBrokerSignatureSnapshotV1:
        del (
            operation_ref,
            operation_directory,
            operation_root_descriptor,
            lifecycle_control_descriptor,
            parent_connection_descriptor,
            deadline_boottime_ns,
        )
        raise AssertionError("unexpected signature snapshot initialization")

    def launch_parser(self, launch: ContentBrokerParserLaunchV1) -> ContentBrokerChildHandleV1:
        del launch
        raise AssertionError("unexpected parser launch")

    def finish_parser(
        self,
        child: ContentBrokerChildHandleV1,
        *,
        deadline_boottime_ns: int,
        lifecycle_control_descriptor: int,
        parent_connection_descriptor: int,
    ) -> int:
        del (
            child,
            deadline_boottime_ns,
            lifecycle_control_descriptor,
            parent_connection_descriptor,
        )
        raise AssertionError("unexpected parser finish")

    def scan_malware(self, launch: ContentBrokerMalwareLaunchV1) -> ContentBrokerMalwareExecutionV1:
        del launch
        raise AssertionError("unexpected malware scan")

    def abort_active_child(self, *, expected: ContentBrokerChildHandleV1 | None) -> None:
        del expected
        self.abort_calls += 1
        if self.fail_abort:
            raise RuntimeError("abort failed")

    def cleanup_operation(
        self,
        *,
        operation_ref: str,
        operation_directory: Path,
        operation_root_descriptor: int,
    ) -> None:
        del operation_ref, operation_directory, operation_root_descriptor
        self.cleanup_calls += 1
        if self.fail_cleanup:
            raise RuntimeError("cleanup failed")


def _operation() -> ImportOperationIdentityV1:
    return ImportOperationIdentityV1(
        operation_ref=_OPERATION_REF,
        parent_started_boottime_ns=_STARTED_NS,
        parent_deadline_boottime_ns=_DEADLINE_NS,
    )


def _service(root: Path, host: _Host | None = None) -> worker._BrokerServiceV1:
    selected_host = host or _Host()
    return worker._BrokerServiceV1(
        host=selected_host,
        authority=SimpleNamespace(resolve=selected_host.resolve_operation_authority),
        operation=_operation(),
        operation_directory=root,
        boottime_ns=lambda: _STARTED_NS + 1,
        task_ref_factory=lambda: "018f0a12-3456-7003-8000-000000000003",
        random_bytes=lambda size: bytes(range(size)),
    )


def _request(action: str, *, sequence: int, **specific: object) -> bytes:
    return canonical_json_bytes_v1(
        {
            "action": action,
            "operation_ref": _OPERATION_REF,
            "schema_version": 1,
            "sequence": str(sequence),
            **specific,
        }
    )


def _sealed_read_only_memfd(payload: bytes) -> int:
    assert _FCNTL is not None
    writable = os.memfd_create("content-broker-worker-test", os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING)
    try:
        assert os.write(writable, payload) == len(payload)
        _FCNTL.fcntl(
            writable,
            _FCNTL.F_ADD_SEALS,
            _FCNTL.F_SEAL_GROW | _FCNTL.F_SEAL_SEAL | _FCNTL.F_SEAL_SHRINK | _FCNTL.F_SEAL_WRITE,
        )
        return os.open(f"/proc/self/fd/{writable}", os.O_RDONLY | os.O_CLOEXEC)
    finally:
        os.close(writable)


@pytest.mark.parametrize("result", [True, False, "unavailable"])
def test_operation_actor_probe_uses_original_binding_and_distinguishes_unavailability(
    tmp_path: Path, result: bool | str,
) -> None:
    """只交付原主体当前交集；身份源故障不能伪装成空交集或授权事实。"""
    authority = ManagementAccessContextV1(
        AcceptedKnowledgeActorV1("workbench", "owner", "org-a", ("research",), (), ("knowledge:write",)),
        ManagementRoleV1.MEMBER,
    )

    class Host(_Host):
        def resolve_operation_authority(
            self, *, operation_ref: str, request_digest: str,
        ) -> ManagementAccessContextV1 | None:
            assert operation_ref == _OPERATION_REF and request_digest == _DIGEST
            if isinstance(result, str):
                raise OSError("identity provider unavailable")
            return authority if result else None

    service = _service(tmp_path, Host())
    request = service._parse_request_v1(
        _request("RESOLVE_OPERATION_AUTHORITY", sequence=1, request_digest=_DIGEST), descriptors=(),
    )
    if result == "unavailable":
        with pytest.raises(worker.ContentTaskBrokerRuntimeFailure, match="content_task_broker_authority_unavailable"):
            service._dispatch_v1("RESOLVE_OPERATION_AUTHORITY", request, descriptors=())
    else:
        response, descriptors = service._dispatch_v1("RESOLVE_OPERATION_AUTHORITY", request, descriptors=())
        assert response["authority"] == (authority.to_json_object() if result else None) and descriptors == ()
        with pytest.raises(worker.ContentTaskBrokerRuntimeFailure):
            service._parse_request_v1(
                _request("RESOLVE_OPERATION_AUTHORITY", sequence=1, request_digest=_DIGEST), descriptors=(),
            )


def test_pixels_require_current_parser_clean_input_and_single_use_sequence(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """只有当前任务扫描通过的原件可转交一幅新像素，重复帧不能再次占用模型。"""
    service = _service(tmp_path)
    action = "RECOGNIZE_PIXELS"
    request = service._parse_request_v1(
        _request(action, sequence=1, task_ref=_SCAN_REF, input_digest=_DIGEST,
                 pixel_digest=_DIGEST, pixel_sequence=1, describe=False),
        descriptors=(10,),
    )
    calls: list[dict[str, object]] = []

    def recognize(**kwargs: object) -> VisualReading:
        calls.append(kwargs)
        return VisualReading()

    monkeypatch.setattr(service, "_authority", SimpleNamespace(recognize=recognize))
    monkeypatch.setattr(service, "_require_request_lifecycle_v1", lambda **kwargs: None)
    with pytest.raises(worker.ContentTaskBrokerRuntimeFailure):
        service._dispatch_v1(action, request, descriptors=(10,))
    service._active_parser = worker._OpenedParserV1(
        ContentBrokerChildHandleV1("e" * 64, "kb-parser-once", _SCAN_REF), _SCAN_REF, tmp_path,
        tmp_path, tmp_path, tmp_path, tmp_path, _DEADLINE_NS,
    )
    service._visual_task_ref = _SCAN_REF
    with pytest.raises(worker.ContentTaskBrokerRuntimeFailure):
        service._dispatch_v1(action, request, descriptors=(10,))
    service._raw_clean_digest = _DIGEST
    response, descriptors = service._dispatch_v1(action, request, descriptors=(10,))
    assert not descriptors
    assert json.loads(canonical_json_bytes_v1(response))["reading"] == {"complete": False, "blocks": []}
    with pytest.raises(worker.ContentTaskBrokerRuntimeFailure):
        service._dispatch_v1(action, request, descriptors=(10,))
    assert calls == [dict(descriptor=10, pixel_digest=_DIGEST, describe=False, deadline_ns=_DEADLINE_NS)]


def test_request_closed_set_fd_count_and_sequence_are_one_state_transition(tmp_path: Path) -> None:
    """验证关闭请求集合、描述符数量与序号在一次状态迁移中共同更新。"""
    service = _service(tmp_path)
    with pytest.raises(worker.ContentTaskBrokerRuntimeFailure, match="content_task_broker_protocol_invalid"):
        service._parse_request_v1(
            _request("DOCUMENT_PARSER_OPEN", sequence=1, parser_action="docling_parse", schema_version=True),
            descriptors=(),
        )
    opened = service._parse_request_v1(
        _request("DOCUMENT_PARSER_OPEN", sequence=1, parser_action="docling_parse"),
        descriptors=(),
    )
    assert opened["sequence"] == "1"

    with pytest.raises(worker.ContentTaskBrokerRuntimeFailure) as replay:
        service._parse_request_v1(
            _request("DOCUMENT_PARSER_OPEN", sequence=1, parser_action="docling_parse"),
            descriptors=(),
        )
    assert replay.value.failure_code == "content_task_broker_protocol_invalid"

    service = _service(tmp_path)
    with pytest.raises(worker.ContentTaskBrokerRuntimeFailure) as extra:
        service._parse_request_v1(
            _request(
                "SCAN_MALWARE",
                sequence=1,
                scan_ref=_SCAN_REF,
                scan_stage="raw",
                image="forbidden",
            ),
            descriptors=(10, 11),
        )
    assert extra.value.failure_code == "content_task_broker_protocol_invalid"

    service = _service(tmp_path)
    with pytest.raises(worker.ContentTaskBrokerRuntimeFailure) as fd_count:
        service._parse_request_v1(
            _request("SCAN_MALWARE", sequence=1, scan_ref=_SCAN_REF, scan_stage="raw"),
            descriptors=(10,),
        )
    assert fd_count.value.failure_code == "content_task_broker_protocol_invalid"

    service = _service(tmp_path)
    service._sequence = (1 << 64) - 2
    maximum = service._parse_request_v1(
        _request(
            "DOCUMENT_PARSER_OPEN",
            sequence=(1 << 64) - 1,
            parser_action="docling_parse",
        ),
        descriptors=(),
    )
    assert maximum["sequence"] == str((1 << 64) - 1)


def test_parent_identity_is_exact_and_bound_to_shared_operation_digest() -> None:
    """验证父进程身份字段完整，并绑定共享操作摘要。"""
    operation = _operation()
    raw = canonical_json_bytes_v1(
        {
            "operation_ref": operation.operation_ref,
            "operation_identity_digest": operation.digest,
            "parent_container_id": "a" * 64,
            "parent_image_manifest_digest": "sha256:" + "b" * 64,
            "parent_service_code": "kb-import-build-worker",
            "schema_version": 1,
        }
    )
    identity = worker._parse_parent_identity_v1(raw, operation=operation)
    assert identity.operation_identity_digest == operation.digest
    with pytest.raises(worker.ContentTaskBrokerRuntimeFailure, match="content_task_broker_peer_invalid"):
        worker._parse_parent_identity_v1(
            canonical_json_bytes_v1({**json.loads(raw), "schema_version": True}), operation=operation,
        )

    changed = canonical_json_bytes_v1(
        {
            "operation_ref": operation.operation_ref,
            "operation_identity_digest": "sha256:" + "c" * 64,
            "parent_container_id": "a" * 64,
            "parent_image_manifest_digest": "sha256:" + "b" * 64,
            "parent_service_code": "kb-import-build-worker",
            "schema_version": 1,
        }
    )
    with pytest.raises(worker.ContentTaskBrokerRuntimeFailure) as mismatch:
        worker._parse_parent_identity_v1(changed, operation=operation)
    assert mismatch.value.failure_code == "content_task_broker_peer_invalid"


def test_signature_operation_identity_uses_the_exact_stable_projection() -> None:
    """验证病毒库操作身份仅由稳定文件投影确定。"""
    inventory = tuple(
        ContentBrokerSignatureFileV1(
            relative_path=name,
            sha256=f"sha256:{index}".ljust(71, str(index)),
            size_bytes=index,
        )
        for index, name in enumerate(("bytecode.cvd", "daily.cvd", "main.cvd"), start=1)
    )
    inventory_document = [{"relative_path": item.relative_path, "sha256": item.sha256} for item in inventory]
    inventory_digest = "sha256:" + sha256(worker._canonical_inventory_bytes_v1(inventory_document)).hexdigest()
    snapshot = ContentBrokerSignatureSnapshotV1(
        candidate_lock_digest="sha256:" + "a" * 64,
        version_manifest_digest="sha256:" + "b" * 64,
        resolved_input_digest="sha256:" + "c" * 64,
        verifier_identity_digest="sha256:" + "d" * 64,
        scanner_identity_digest="sha256:" + "e" * 64,
        signature_snapshot_identity_digest="sha256:" + "f" * 64,
        signature_build_at=datetime(2026, 9, 2, 1, 2, 3, tzinfo=UTC),
        signature_file_inventory_digest=inventory_digest,
        signature_files=inventory,
    )
    projection = worker._require_signature_snapshot_v1(snapshot)
    assert set(projection) == {
        "scanner_identity_digest",
        "signature_snapshot_identity_digest",
        "signature_build_at",
        "signature_file_inventory_digest",
        "signature_file_sha256s",
    }
    assert "container_mount_execution_digest" not in projection
    assert "single_postgresql_observed_at" not in projection
    locked = ContentBrokerLockedProfileV1(
        candidate_lock_digest=snapshot.candidate_lock_digest,
        version_manifest_digest=snapshot.version_manifest_digest,
        resolved_input_digest=snapshot.resolved_input_digest,
        verifier_identity_digest=snapshot.verifier_identity_digest,
        scanner_identity_digest=snapshot.scanner_identity_digest,
        docling_image_manifest_digest="sha256:" + "4" * 64,
        docling_parser_policy_digest="sha256:" + "5" * 64,
    )
    worker._require_snapshot_matches_profile_v1(snapshot, locked)
    changed = ContentBrokerLockedProfileV1(
        candidate_lock_digest=locked.candidate_lock_digest,
        version_manifest_digest=locked.version_manifest_digest,
        resolved_input_digest=locked.resolved_input_digest,
        verifier_identity_digest=locked.verifier_identity_digest,
        scanner_identity_digest="sha256:" + "6" * 64,
        docling_image_manifest_digest=locked.docling_image_manifest_digest,
        docling_parser_policy_digest=locked.docling_parser_policy_digest,
    )
    with pytest.raises(worker.ContentTaskBrokerRuntimeFailure) as mismatch:
        worker._require_snapshot_matches_profile_v1(snapshot, changed)
    assert mismatch.value.failure_code == "content_task_broker_signature_snapshot_invalid"


def test_host_launch_types_do_not_admit_parent_selected_docker_controls() -> None:
    """验证宿主启动类型不允许父进程注入 Docker 控制字段。"""
    forbidden = {"argv", "command", "container_id", "device_requests", "environment", "image", "mounts"}
    parser_fields = {item.name for item in fields(ContentBrokerParserLaunchV1)}
    malware_fields = {item.name for item in fields(ContentBrokerMalwareLaunchV1)}
    assert parser_fields.isdisjoint(forbidden)
    assert malware_fields.isdisjoint(forbidden)


@pytest.mark.parametrize(
    "relative_path",
    ("", "/absolute", "a//b", "a/./b", "a/../b", "a\\b", "a\x00b"),
)
def test_host_relative_path_contract_rejects_escape_and_noncanonical_forms(
    relative_path: str,
) -> None:
    """验证宿主相对路径合同拒绝路径逃逸与非规范形式。"""
    with pytest.raises(worker.ContentTaskBrokerRuntimeFailure):
        worker._require_canonical_relative_path_v1(relative_path)


@_requires_linux_openat2
def test_operation_tree_uses_openat2_beneath_and_rejects_symlink_components(
    tmp_path: Path,
) -> None:
    """验证操作目录树以 openat2 BENEATH 打开并拒绝链接路径分量。"""
    root_descriptor = os.open(
        tmp_path,
        os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW,
    )
    directory = tmp_path / "document-parser"
    identity = directory / "invocation.json"
    try:
        worker._create_directory_v1(
            directory,
            uid=os.geteuid(),
            gid=os.getegid(),
            mode=0o700,
            root_descriptor=root_descriptor,
            relative_path="document-parser",
        )
        worker._create_exact_file_v1(
            identity,
            b"{}",
            uid=os.geteuid(),
            gid=os.getegid(),
            mode=0o400,
            root_descriptor=root_descriptor,
            relative_path="document-parser/invocation.json",
        )
        assert (
            worker._read_exact_owned_file_v1(
                identity,
                uid=os.geteuid(),
                gid=os.getegid(),
                mode=0o400,
                maximum_bytes=2,
                root_descriptor=root_descriptor,
                relative_path="document-parser/invocation.json",
            )
            == b"{}"
        )
        os.symlink("document-parser", tmp_path / "alias")
        with pytest.raises(OSError):
            worker._read_exact_owned_file_v1(
                tmp_path / "alias" / "invocation.json",
                uid=os.geteuid(),
                gid=os.getegid(),
                mode=0o400,
                maximum_bytes=2,
                root_descriptor=root_descriptor,
                relative_path="alias/invocation.json",
            )
    finally:
        os.close(root_descriptor)


def test_shutdown_preserves_parser_recovery_inputs_when_child_remove_fails(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """验证子容器删除失败时统一关闭保留解析器恢复输入。"""
    host = _Host(fail_abort=True, fail_cleanup=True)
    service = _service(tmp_path, host)
    service._root_descriptor = 99
    parser_root = tmp_path / "document-parser" / _SCAN_REF
    socket_root = parser_root / "socket"
    invocation = parser_root / "invocation.json"
    credential = parser_root / "credential"
    parser_socket = socket_root / "parser.sock"
    pending_socket = socket_root / ".parser.sock.pending"
    service._active_parser = worker._OpenedParserV1(  # noqa: SLF001
        child=ContentBrokerChildHandleV1("e" * 64, "kb-parser-once", _SCAN_REF),
        task_ref=_SCAN_REF,
        task_directory=parser_root,
        socket_directory=socket_root,
        invocation_file=invocation,
        credential_file=credential,
        socket_path=parser_socket,
        launch_deadline_boottime_ns=_DEADLINE_NS,
    )
    unlinked: list[Path] = []
    removed_directories: list[Path] = []
    monkeypatch.setattr(service, "_root_descriptor_v1", lambda: 99)
    monkeypatch.setattr(service, "_unlink_path_v1", unlinked.append)
    monkeypatch.setattr(service, "_rmdir_path_v1", removed_directories.append)
    monkeypatch.setattr(service, "_require_root_stable_v1", lambda: None)
    monkeypatch.setattr(service, "_require_operation_members_clean_v1", lambda: None)
    monkeypatch.setattr(os, "close", lambda descriptor: None)
    with pytest.raises(worker.ContentTaskBrokerRuntimeFailure) as failure:
        service._shutdown_v1()
    assert failure.value.failure_code == "content_task_broker_cleanup_failed"
    assert host.abort_calls == 1
    assert host.cleanup_calls == 0
    assert service._active_parser is not None  # noqa: SLF001
    assert invocation not in unlinked
    assert credential not in unlinked
    assert parser_socket not in unlinked
    assert pending_socket not in unlinked
    assert parser_root not in removed_directories
    assert tmp_path / "nested-container-owner" not in removed_directories
    assert service._root_descriptor == 99  # noqa: SLF001

    host.fail_abort = False
    host.fail_cleanup = False
    service._shutdown_v1()  # noqa: SLF001

    assert host.abort_calls == 2
    assert host.cleanup_calls == 1
    assert vars(service)["_active_parser"] is None
    assert vars(service)["_parser_cleanup_debt"] is None
    assert {invocation, credential, parser_socket, pending_socket}.issubset(unlinked)
    assert parser_root in removed_directories
    assert service._root_descriptor is None  # noqa: SLF001


def test_inherited_identity_descriptor_is_released_after_unified_shutdown(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """FD5 由 service 接管，验真后必须晚于全部 shutdown 工作才释放。"""

    host = _Host()
    service = _service(tmp_path, host)
    identity_path = tmp_path / "operation-identity.json"
    identity_path.write_bytes(_operation().canonical_bytes)
    identity_descriptor = os.open(identity_path, os.O_RDONLY)
    service._operation_identity_owner = worker._OwnedDescriptorV1(identity_descriptor)
    service._root_descriptor = 98
    service._root_identity = os.lstat(tmp_path)
    events: list[str] = []
    original_close = os.close

    def verify_descriptor(descriptor: int, **_kwargs: object) -> None:
        assert descriptor == identity_descriptor
        events.append("identity-verified")

    def abort_active_child(*, expected: object) -> None:
        assert expected is None
        events.append("host-cleanup")

    def close_descriptor(descriptor: int) -> None:
        if descriptor == identity_descriptor:
            events.append("identity-close")
        original_close(descriptor)

    monkeypatch.setattr(worker, "_require_operation_identity_descriptor_v1", verify_descriptor)
    monkeypatch.setattr(service, "_root_descriptor_v1", lambda: 98)
    monkeypatch.setattr(host, "abort_active_child", abort_active_child)
    monkeypatch.setattr(os, "close", close_descriptor)

    service._require_operation_identity_file_v1()
    assert service._operation_identity_owner.value == identity_descriptor
    service._root_descriptor = None
    service._root_identity = None
    service._shutdown_v1()

    assert service._operation_identity_owner == worker._OwnedDescriptorV1(None)
    assert events == ["identity-verified", "host-cleanup", "identity-close"]


@pytest.mark.parametrize("close_fails", [False, True])
def test_connection_close_cleans_before_launcher_release(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    close_fails: bool,
) -> None:
    """连接关闭先完整清理；成功时由 launcher 释放监督通道，清理失败则立即报错。"""
    service = _service(tmp_path)
    shutdown_calls: list[None] = []
    release_waits: list[None] = []
    close_calls = 0
    control: BinaryIO
    parent_stream: BinaryIO
    connection: SimpleNamespace

    def close_connection() -> None:
        """注入关闭失败，同时保留成功路径的真实 FD 关闭。"""
        nonlocal close_calls
        close_calls += 1
        if close_fails:
            raise OSError("close failed")
        parent_stream.close()

    # 协议收发不属于关闭时序断言；管道两端保留真实 FD 的持有与关闭。
    listener = object()
    parent = ContentBrokerParentIdentityV1(
        operation_ref=_OPERATION_REF,
        operation_identity_digest=_operation().digest,
        parent_container_id="a" * 64,
        parent_image_manifest_digest="sha256:" + "b" * 64,
        parent_service_code="kb-import-build-worker",
    )
    monkeypatch.setattr(service, "_require_operation_directory_v1", lambda: None)
    monkeypatch.setattr(service, "_require_operation_identity_file_v1", lambda: None)
    monkeypatch.setattr(service, "_load_locked_profile_v1", lambda: object())
    monkeypatch.setattr(service, "_ensure_directory_path_v1", lambda *args, **kwargs: None)
    monkeypatch.setattr(service, "_bind_listener_v1", lambda: listener)
    monkeypatch.setattr(service, "_receive_and_ack_parent_identity_v1", lambda *args, **kwargs: parent)
    monkeypatch.setattr(service, "_accept_parent_v1", lambda *args, **kwargs: connection)
    monkeypatch.setattr(service, "_serve_parent_v1", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        service,
        "_shutdown_v1",
        lambda: shutdown_calls.append(None),
    )
    monkeypatch.setattr(
        worker,
        "_peer_credentials_v1",
        lambda _connection: (123, IMPORT_BUILD_WORKER_UID_V1, IMPORT_BUILD_WORKER_GID_V1),
    )

    def wait_for_release(selected_control: object) -> None:
        assert not control.closed
        assert selected_control is control
        assert shutdown_calls == [None] and close_calls == 1 and parent_stream.closed
        assert service._parent_connection_descriptor is None
        assert not service._shutdown_in_progress
        release_waits.append(None)

    monkeypatch.setattr(service, "_wait_for_launcher_close_v1", wait_for_release)
    control_descriptor, parent_descriptor = os.pipe()
    with os.fdopen(control_descriptor, "rb") as control, os.fdopen(parent_descriptor, "wb") as parent_stream:
        connection = SimpleNamespace(fileno=parent_stream.fileno, close=close_connection)
        if close_fails:
            with pytest.raises(worker.ContentTaskBrokerRuntimeFailure, match="content_task_broker_cleanup_failed"):
                service.run(cast(socket.socket, control))
        else:
            service.run(cast(socket.socket, control))
        assert parent_stream.closed is not close_fails
    assert close_calls == 1
    assert shutdown_calls == [None]
    assert release_waits == ([] if close_fails else [None])
    assert service._parent_connection_descriptor is None
    assert service._lifecycle_control_descriptor is None


@pytest.mark.skipif(os.name != "posix", reason="监督通道使用 POSIX socket 语义")
@pytest.mark.parametrize("signal_kind", ("closed", "unexpected_data", "deadline"))
def test_launcher_release_wait_keeps_original_control_and_deadline(tmp_path: Path, signal_kind: str) -> None:
    """只接受原监督通道 EOF；额外控制数据和原截止值到期仍拒绝。"""
    service = _service(tmp_path)
    control, launcher = socket.socketpair()
    try:
        if signal_kind == "closed":
            launcher.close()
            service._wait_for_launcher_close_v1(control)
        else:
            if signal_kind == "unexpected_data":
                launcher.sendall(b"unexpected")
            else:
                service._boottime_ns = lambda: _DEADLINE_NS
            with pytest.raises(worker.ContentTaskBrokerRuntimeFailure):
                service._wait_for_launcher_close_v1(control)
    finally:
        control.close()
        launcher.close()


def test_sigterm_is_scoped_to_unified_shutdown_and_original_handler_is_restored(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """验证 SIGTERM 只触发统一关闭，并在退出前恢复原处理器。"""
    service = _service(tmp_path)
    listener = object()
    connection: BinaryIO
    installed_handlers: list[object] = []
    cleanup_calls: list[None] = []
    previous_handler = object()
    parent = ContentBrokerParentIdentityV1(
        operation_ref=_OPERATION_REF,
        operation_identity_digest=_operation().digest,
        parent_container_id="a" * 64,
        parent_image_manifest_digest="sha256:" + "b" * 64,
        parent_service_code="kb-import-build-worker",
    )

    monkeypatch.setattr(signal, "getsignal", lambda _signal: previous_handler)

    def install_handler(_signal: int, handler: object) -> object:
        installed_handlers.append(handler)
        return previous_handler

    monkeypatch.setattr(signal, "signal", install_handler)
    monkeypatch.setattr(service, "_require_operation_directory_v1", lambda: None)
    monkeypatch.setattr(service, "_require_operation_identity_file_v1", lambda: None)
    monkeypatch.setattr(service, "_load_locked_profile_v1", lambda: object())
    monkeypatch.setattr(service, "_ensure_directory_path_v1", lambda *args, **kwargs: None)
    monkeypatch.setattr(service, "_bind_listener_v1", lambda: listener)
    monkeypatch.setattr(service, "_receive_and_ack_parent_identity_v1", lambda *args, **kwargs: parent)
    monkeypatch.setattr(service, "_accept_parent_v1", lambda *args, **kwargs: connection)
    monkeypatch.setattr(
        worker,
        "_peer_credentials_v1",
        lambda _connection: (123, IMPORT_BUILD_WORKER_UID_V1, IMPORT_BUILD_WORKER_GID_V1),
    )

    def request_shutdown(*_args: object, **_kwargs: object) -> None:
        handler = installed_handlers[0]
        assert callable(handler)
        handler(signal.SIGTERM, None)

    def unified_shutdown() -> None:
        handler = installed_handlers[0]
        assert callable(handler)
        handler(signal.SIGTERM, None)
        cleanup_calls.append(None)

    monkeypatch.setattr(service, "_serve_parent_v1", request_shutdown)
    monkeypatch.setattr(service, "_shutdown_v1", unified_shutdown)
    # 运行状态机只使用 fileno/close；真实管道 FD 不要求宿主开放网络能力。
    control_descriptor, connection_descriptor = os.pipe()
    with os.fdopen(control_descriptor, "rb") as control, os.fdopen(connection_descriptor, "wb") as connection:
        worker._run_service_with_sigterm_shutdown_v1(service, control=cast(socket.socket, control))
        assert connection.closed and not control.closed
        with pytest.raises(OSError):
            os.fstat(connection_descriptor)
    assert cleanup_calls == [None]
    assert installed_handlers[-1] is previous_handler


def test_fixed_chunk_reader_checks_lifecycle_before_and_between_every_chunk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证固定分块读取在首块前及每块之间检查生命周期。"""
    payload = b"abcdef"
    offsets: list[int] = []
    checks = 0

    def pread(_descriptor: int, size: int, offset: int) -> bytes:
        offsets.append(offset)
        return payload[offset : offset + size]

    def lifecycle_check() -> None:
        nonlocal checks
        checks += 1
        if checks == 3:
            raise worker.ContentTaskBrokerRuntimeFailure("content_task_broker_deadline_exhausted")

    monkeypatch.setattr(os, "pread", pread, raising=False)
    monkeypatch.setattr(worker, "_COPY_CHUNK_BYTES", 2)
    with pytest.raises(worker.ContentTaskBrokerRuntimeFailure) as failure:
        worker._digest_descriptor_v1(
            41,
            len(payload),
            lifecycle_check=lifecycle_check,
        )
    assert failure.value.failure_code == "content_task_broker_deadline_exhausted"
    assert offsets == [0, 2]
    assert checks == 3


@pytest.mark.parametrize(
    ("failure_point", "directory_was_created", "abort_fails"),
    [
        ("future signature", False, False),
        ("mkdir", False, False),
        ("chown", True, False),
        ("chmod", True, False),
        ("fsync", True, False),
        ("identity verification", True, False),
        ("chown", True, True),
    ],
)
def test_partial_scan_directory_cleanup_waits_for_child_absence_proof(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    failure_point: str,
    directory_was_created: bool,
    abort_fails: bool,
) -> None:
    """验证部分扫描目录仅在子容器缺失得到证明后清理。"""
    host = _Host(fail_abort=abort_fails)
    service = _service(tmp_path, host)
    input_path = tmp_path / "source"
    observation_path = tmp_path / "observation"
    input_path.write_bytes(b"raw")
    observation_path.write_bytes(b"time")
    observed_at = datetime(2026, 9, 2, 1, 2, 3, tzinfo=UTC)
    stable_input = worker._StableInputV1(
        descriptor=40,
        snapshot=os.stat(input_path),
        digest="sha256:" + sha256(b"raw").hexdigest(),
        size_bytes=3,
    )
    observation = worker._TimeObservationV1(
        descriptor=41,
        snapshot=os.stat(observation_path),
        digest=_DIGEST,
        observed_at=observed_at,
        observed_at_text="2026-09-02T01:02:03.000000Z",
    )
    snapshot = SimpleNamespace(
        signature_build_at=(
            observed_at + timedelta(microseconds=1) if failure_point == "future signature"
            else datetime(2000, 1, 1, tzinfo=UTC)
        ),
        signature_files=(),
    )
    scan_directory = tmp_path / "malware" / _SCAN_REF
    cleanup_paths: list[Path] = []

    monkeypatch.setattr(
        worker,
        "_require_scan_input_v1",
        lambda *args, **kwargs: stable_input,
    )
    monkeypatch.setattr(service, "_require_time_observation_v1", lambda *args, **kwargs: observation)
    monkeypatch.setattr(service, "_signature_snapshot_v1", lambda: snapshot)
    monkeypatch.setattr(service, "_root_descriptor_v1", lambda: 42)
    monkeypatch.setattr(service, "_require_request_lifecycle_v1", lambda **kwargs: None)
    monkeypatch.setattr(worker, "_require_available_capacity_v1", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        service,
        "_ensure_directory_path_v1",
        lambda path, **kwargs: path.mkdir(),
    )

    def partially_create(path: Path, **_kwargs: object) -> None:
        if directory_was_created:
            path.mkdir()
        raise OSError(failure_point)

    def unlink_if_present(path: Path) -> None:
        cleanup_paths.append(path)
        path.unlink(missing_ok=True)

    def rmdir_if_present(path: Path) -> None:
        cleanup_paths.append(path)
        try:
            path.rmdir()
        except FileNotFoundError:
            return

    monkeypatch.setattr(service, "_create_directory_path_v1", partially_create)
    monkeypatch.setattr(service, "_unlink_path_v1", unlink_if_present)
    monkeypatch.setattr(service, "_rmdir_path_v1", rmdir_if_present)
    service._sequence = 1
    with pytest.raises(worker.ContentTaskBrokerRuntimeFailure) as failure:
        service._scan_malware_v1(
            {
                "action": "SCAN_MALWARE",
                "operation_ref": _OPERATION_REF,
                "scan_ref": _SCAN_REF,
                "scan_stage": "raw",
                "schema_version": 1,
                "sequence": "1",
            },
            descriptors=(40, 41),
        )
    if failure_point == "future signature":
        assert failure.value.failure_code == "content_task_broker_signature_snapshot_invalid"
        assert not scan_directory.exists() and cleanup_paths == [] and host.abort_calls == 0
        return
    if abort_fails:
        assert failure.value.failure_code == "content_task_broker_cleanup_failed"
        assert scan_directory.is_dir()
        assert cleanup_paths == []
        assert service._scan_cleanup_debt is not None  # noqa: SLF001
        host.fail_abort = False
        service._shutdown_v1()  # noqa: SLF001
        assert not scan_directory.exists()
        assert service._scan_cleanup_debt is None  # noqa: SLF001
    else:
        assert failure.value.failure_code == "content_task_broker_child_failed"
        assert not scan_directory.exists()
        assert cleanup_paths == [scan_directory / "input", scan_directory]
    assert host.abort_calls == (2 if abort_fails else 1)


def test_failed_dispatch_keeps_safe_cause_location_without_changing_wire_response(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """内部失败传回既有协议，同时保留根因位置；业务正文和异常消息不得进入日志。"""
    service = _service(tmp_path)
    request = {"action": "DOCUMENT_PARSER_OPEN", "operation_ref": _OPERATION_REF,
               "schema_version": 1, "sequence": "1"}
    responses: list[bytes] = []

    def fail_dispatch(*_args: object, **_kwargs: object) -> None:
        try:
            raise OSError(2, "sensitive document text")
        except OSError as cause:
            raise worker.ContentTaskBrokerRuntimeFailure("content_task_broker_child_failed") from cause

    # 传输由替身提供，两个连接只保留彼此独立的身份。
    connection, control = cast(socket.socket, object()), cast(socket.socket, object())
    monkeypatch.setattr(worker, "_select_until_deadline_v1", lambda *_args, **_kwargs: (connection,))
    monkeypatch.setattr(worker, "receive_seqpacket_v1", lambda *_args, **_kwargs: (b"{}", ()))
    monkeypatch.setattr(service, "_parse_request_v1", lambda *_args, **_kwargs: request)
    monkeypatch.setattr(service, "_dispatch_v1", fail_dispatch)
    monkeypatch.setattr(worker, "send_seqpacket_v1", lambda _connection, raw, **_kwargs: responses.append(raw))
    service._serve_parent_v1(connection, control=control)

    assert len(responses) == 1
    assert json.loads(responses[0]) == service._failure_response_v1(request, "content_task_broker_child_failed")
    diagnostic = json.loads(capsys.readouterr().err)
    assert [item["exception_type"] for item in diagnostic["causes"]] == [
        "ContentTaskBrokerRuntimeFailure", "FileNotFoundError",
    ]
    assert diagnostic["causes"][1]["errno"] == 2
    assert "sensitive" not in json.dumps(diagnostic)


def test_failure_response_has_only_the_registered_six_fields(tmp_path: Path) -> None:
    """验证失败响应严格限制为登记的六个字段。"""
    response = _service(tmp_path)._failure_response_v1(
        {
            "action": "DOCUMENT_PARSER_FINISH",
            "operation_ref": _OPERATION_REF,
            "schema_version": 1,
            "sequence": "1",
            "task_ref": _SCAN_REF,
        },
        "content_task_broker_cleanup_failed",
    )
    assert response == {
        "action": "DOCUMENT_PARSER_FINISH",
        "failure_code": "content_task_broker_cleanup_failed",
        "operation_ref": _OPERATION_REF,
        "outcome": "failed",
        "schema_version": 1,
        "sequence": "1",
    }


def test_child_deadlines_are_exactly_bounded_by_stage_and_parent() -> None:
    """验证子任务截止时间同时受阶段预算和父截止时间精确约束。"""
    assert (
        worker._bounded_child_deadline_v1(
            started_ns=10,
            parent_deadline_ns=10 + 1_000 * 1_000_000_000,
            maximum_runtime_ns=600 * 1_000_000_000,
        )
        == 10 + 600 * 1_000_000_000
    )
    assert (
        worker._bounded_child_deadline_v1(
            started_ns=10,
            parent_deadline_ns=10 + 100 * 1_000_000_000,
            maximum_runtime_ns=120 * 1_000_000_000,
        )
        == 10 + 100 * 1_000_000_000
    )
    with pytest.raises(worker.ContentTaskBrokerRuntimeFailure) as exhausted:
        worker._bounded_child_deadline_v1(
            started_ns=10,
            parent_deadline_ns=10,
            maximum_runtime_ns=120 * 1_000_000_000,
        )
    assert exhausted.value.failure_code == "content_task_broker_deadline_exhausted"


@pytest.mark.parametrize("missing", ("F_GET_SEALS", "F_SEAL_GROW", "F_SEAL_SEAL", "F_SEAL_SHRINK", "F_SEAL_WRITE"))
def test_missing_memfd_seal_capability_rejects_descriptor_before_kernel_query(
    monkeypatch: pytest.MonkeyPatch, missing: str,
) -> None:
    """POSIX 解释器可缺少 Linux seal 符号，不能以残缺掩码接受描述符或查询内核。"""
    symbols = ("F_GET_SEALS", "F_SEAL_GROW", "F_SEAL_SEAL", "F_SEAL_SHRINK", "F_SEAL_WRITE")
    capability = SimpleNamespace(**{name: 1 << index for index, name in enumerate(symbols) if name != missing})

    def unexpected_query(*_arguments: object) -> int:
        raise AssertionError("missing seal capability must reject before kernel query")

    capability.fcntl = unexpected_query
    monkeypatch.setattr(worker, "os", SimpleNamespace(name="posix"))
    monkeypatch.setattr(worker, "fcntl", capability, raising=False)
    assert not worker._descriptor_has_required_seals_v1(3)


@_requires_linux_memfd
def test_operation_identity_requires_four_seals_and_exact_deadline_relation() -> None:
    """验证操作身份要求四项 memfd seal 及精确的截止时间关系。"""
    operation = _operation()
    descriptor = _sealed_read_only_memfd(operation.canonical_bytes)
    try:
        assert worker._read_operation_identity_v1(descriptor) == operation
    finally:
        os.close(descriptor)

    invalid = canonical_json_bytes_v1(
        {
            "operation_ref": _OPERATION_REF,
            "parent_deadline_boottime_ns": str(_DEADLINE_NS + 1),
            "parent_started_boottime_ns": str(_STARTED_NS),
            "schema_version": 1,
        }
    )
    descriptor = _sealed_read_only_memfd(invalid)
    try:
        with pytest.raises(worker.ContentTaskBrokerRuntimeFailure) as failure:
            worker._read_operation_identity_v1(descriptor)
        assert failure.value.failure_code == "content_task_broker_operation_identity_changed"
    finally:
        os.close(descriptor)


@_requires_linux_memfd
def test_time_observation_memfd_is_bound_and_single_use(tmp_path: Path) -> None:
    """验证时间观测 memfd 与操作绑定且只能消费一次。"""
    service = _service(tmp_path)
    raw = canonical_json_bytes_v1(
        {
            "database_role_id": "kb_import_build_service",
            "operation_ref": _OPERATION_REF,
            "query_code": "postgresql_clock_timestamp_single_value_v1",
            "scan_ref": _SCAN_REF,
            "schema_version": 1,
            "sequence": "1",
            "single_postgresql_observed_at": "2026-09-02T01:02:03.000000Z",
        }
    )
    invalid = _sealed_read_only_memfd(canonical_json_bytes_v1({**json.loads(raw), "schema_version": True}))
    try:
        with pytest.raises(
            worker.ContentTaskBrokerRuntimeFailure, match="content_task_broker_time_observation_invalid",
        ):
            service._require_time_observation_v1(invalid, scan_ref=_SCAN_REF, sequence=1)
    finally:
        os.close(invalid)
    descriptor = _sealed_read_only_memfd(raw)
    try:
        observation = service._require_time_observation_v1(
            descriptor,
            scan_ref=_SCAN_REF,
            sequence=1,
        )
        assert observation.digest == "sha256:" + sha256(raw).hexdigest()
        with pytest.raises(worker.ContentTaskBrokerRuntimeFailure) as reused:
            service._require_time_observation_v1(
                descriptor,
                scan_ref=_SCAN_REF,
                sequence=1,
            )
        assert reused.value.failure_code == "content_task_broker_time_observation_invalid"
    finally:
        os.close(descriptor)


@_requires_linux_memfd
def test_raw_and_canonical_scan_descriptors_are_not_interchangeable(tmp_path: Path) -> None:
    """验证原始扫描与规范扫描描述符不能互换阶段身份。"""
    from knowledge_base.ports.document_processing import MalwareScanStageV1

    raw_path = tmp_path / "raw.bin"
    raw_path.write_bytes(b"raw")
    raw_descriptor = os.open(raw_path, os.O_RDONLY | os.O_CLOEXEC)
    canonical_descriptor = _sealed_read_only_memfd(b"canonical")
    try:
        raw = worker._require_scan_input_v1(
            raw_descriptor,
            stage=MalwareScanStageV1.RAW,
            maximum_bytes=10,
            lifecycle_check=lambda: None,
        )
        canonical = worker._require_scan_input_v1(
            canonical_descriptor,
            stage=MalwareScanStageV1.CANONICAL,
            maximum_bytes=10,
            lifecycle_check=lambda: None,
        )
        assert raw.size_bytes == 3
        assert canonical.size_bytes == 9
        with pytest.raises(worker.ContentTaskBrokerRuntimeFailure):
            worker._require_scan_input_v1(
                raw_descriptor,
                stage=MalwareScanStageV1.CANONICAL,
                maximum_bytes=10,
                lifecycle_check=lambda: None,
            )
    finally:
        os.close(raw_descriptor)
        os.close(canonical_descriptor)


def test_seqpacket_is_the_only_accepted_control_socket_type() -> None:
    """验证控制通道只接受 Unix SEQPACKET 套接字。"""
    if os.name != "posix" or not hasattr(socket, "SOCK_SEQPACKET"):
        pytest.skip("需要 Unix SOCK_SEQPACKET")
    left, right = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        with pytest.raises(worker.ContentTaskBrokerRuntimeFailure) as failure:
            worker._require_seqpacket_socket_v1(left)
        assert failure.value.failure_code == "content_task_broker_protocol_invalid"
    finally:
        left.close()
        right.close()


def test_control_hup_ends_wait_before_parent_connection(tmp_path: Path) -> None:
    """验证控制通道 HUP 会在父连接完成前终止等待。"""
    if os.name != "posix" or not hasattr(socket, "SOCK_SEQPACKET"):
        pytest.skip("需要 Unix SOCK_SEQPACKET")
    control, launcher = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    # Unix socket 地址有长度上限；短私有目录只承载套接字，业务运行目录仍使用 tmp_path。
    with (
        TemporaryDirectory(prefix="kbp-", dir="/tmp") as socket_root,
        control, launcher, socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as listener,
    ):
        listener.bind(os.fspath(Path(socket_root) / "broker.sock"))
        listener.listen(1)
        service = _service(tmp_path)
        launcher.close()
        assert service._accept_parent_v1(listener, control=control) is None


def test_large_file_lifecycle_check_fails_on_parent_disconnect_or_absolute_deadline() -> None:
    """验证大文件生命周期检查在父断连或绝对期限到达时立即失败。"""
    if os.name != "posix" or not hasattr(socket, "SOCK_SEQPACKET"):
        pytest.skip("需要 Unix SOCK_SEQPACKET 与 poll")
    control, launcher = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    connection, parent = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    try:
        worker._require_request_lifecycle_v1(
            deadline_ns=_STARTED_NS + 2,
            boottime_ns=lambda: _STARTED_NS + 1,
            lifecycle_control_descriptor=control.fileno(),
            parent_connection_descriptor=connection.fileno(),
        )
        parent.close()
        with pytest.raises(worker.ContentTaskBrokerRuntimeFailure) as disconnected:
            worker._require_request_lifecycle_v1(
                deadline_ns=_STARTED_NS + 2,
                boottime_ns=lambda: _STARTED_NS + 1,
                lifecycle_control_descriptor=control.fileno(),
                parent_connection_descriptor=connection.fileno(),
            )
        assert disconnected.value.failure_code == "content_task_broker_peer_invalid"
        with pytest.raises(worker.ContentTaskBrokerRuntimeFailure) as exhausted:
            worker._require_request_lifecycle_v1(
                deadline_ns=_STARTED_NS + 2,
                boottime_ns=lambda: _STARTED_NS + 2,
                lifecycle_control_descriptor=control.fileno(),
                parent_connection_descriptor=connection.fileno(),
            )
        assert exhausted.value.failure_code == "content_task_broker_deadline_exhausted"
    finally:
        control.close()
        launcher.close()
        connection.close()
        parent.close()
