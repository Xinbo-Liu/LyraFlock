"""生产内容子任务宿主适配器的固定身份与生命周期聚焦测试。"""

from __future__ import annotations

import json
import os
import select
import subprocess
import sys
import threading
import time
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import cast

import pytest

from agent_contracts.deployment.clamav import CLAMAV_CLIENT_COMMAND_V1
from agent_contracts.deployment.oci import (
    ContainerImageIdentityError,
    immutable_reference_from_tag_v1,
    select_local_immutable_reference_v1,
)
from knowledge_base import composition
from knowledge_base.adapters.execution import content_task_broker_host as host_module
from knowledge_base.adapters.execution.content_task_broker_process import ContentTaskBrokerNestedContainerOwnerV1
from knowledge_base.domain.foundation.version import KnowledgeContractBaselineV1
from knowledge_base.domain.import_processing.document_parser import DOCUMENT_PARSER_GID_V1, DOCUMENT_PARSER_UID_V1
from knowledge_base.ports.content_task_broker_host import (
    ContentBrokerChildHandleV1,
    ContentBrokerParentIdentityV1,
    ContentBrokerSignatureSnapshotV1,
)
from runtime_control import docker as docker_module
from runtime_control.docker import (
    DockerBindMountV1,
    DockerClientEnvironmentV1,
    DockerContainerSpecV1,
    DockerExecutionGuardV1,
    DockerExecutorFailure,
    PosixBoundedDockerExecutorV1,
    docker_cpu_nano_v1,
    docker_memory_bytes_v1,
)
from tests.repository_test_support import REPOSITORY_ROOT

_ROOT = REPOSITORY_ROOT
_RELEASE_IDENTITY = json.loads((_ROOT / "release/current.json").read_text(encoding="utf-8"))
_CURRENT_KNOWLEDGE_CONTRACT = _RELEASE_IDENTITY["module_versions"]["knowledge_base_contract"]
_CANDIDATE = _ROOT / "docs/knowledge_base/contract/candidate-lock.json"
_DIGEST_A = "sha256:" + "a" * 64
_DIGEST_B = "sha256:" + "b" * 64
_DIGEST_C = "sha256:" + "c" * 64
_DIGEST_D = "sha256:" + "d" * 64
_OPERATION_REF = "018f22c8-7a4b-7cc0-8d9e-0123456789ab"


def _host_with_test_executor(executor: object) -> host_module.PosixContentTaskBrokerHostV1:
    """保持生产构造合同不降级，只替换白盒测试正在验证的单一执行边界。"""

    host = host_module.PosixContentTaskBrokerHostV1()
    # 故障注入替身：将受控运行时值收窄为当前受测边界所需的接口。
    host._docker = cast(PosixBoundedDockerExecutorV1, executor)  # noqa: SLF001
    return host


def _bind_test_operation(host: host_module.PosixContentTaskBrokerHostV1) -> None:
    host._operation_ref = _OPERATION_REF  # noqa: SLF001
    host._parent = ContentBrokerParentIdentityV1(  # noqa: SLF001
        operation_ref=_OPERATION_REF,
        operation_identity_digest=_DIGEST_B,
        parent_container_id="d" * 64,
        parent_image_manifest_digest=_DIGEST_C,
        parent_service_code="kb-import-build-worker",
    )


def _runtime_check(parser_manifest: str) -> dict[str, object]:
    return {
        "schema_version": 1,
        "container_id": "e" * 64,
        "verification_ref": "f" * 32,
        "image_reference": f"lyraflock-kb/docling-worker@{parser_manifest}",
        "final_linux_amd64_manifest_digest": parser_manifest,
        "execution_contract": {
            "entrypoint": [
                "/usr/local/bin/python",
                "-m",
                "knowledge_base.workers.document_parser_once",
                "--self-test",
                "parser",
            ],
            "network_mode": "none",
            "runtime": "runc",
            "user": f"{DOCUMENT_PARSER_UID_V1}:{DOCUMENT_PARSER_GID_V1}",
        },
        "runtime_check": {
            "schema_version": 1,
            "worker_kind": "parser",
            "docling_version": "2.146.0",
            "pypdfium2_version": "5.14.0",
            "pikepdf_version": "10.17.0",
        },
    }


def _resolve(candidate: dict[str, object]) -> host_module._LockedRuntimeV1:  # noqa: SLF001
    baseline = KnowledgeContractBaselineV1(
        document_version=_CURRENT_KNOWLEDGE_CONTRACT,
        candidate_lock_digest=_DIGEST_A,
        version_manifest_digest=_DIGEST_B,
    )
    return host_module._resolve_locked_runtime_v1(  # noqa: SLF001
        candidate,
        baseline=baseline,
        artifacts=host_module.ContentBrokerArtifactsV1(
            "test_broker", _DIGEST_C, _DIGEST_C, _DIGEST_D, _DIGEST_C, _DIGEST_A,
        ),
        docling_runtime_check=_runtime_check(_DIGEST_D),
    )


def test_locked_profile_comes_only_from_frozen_candidate_and_registered_proofs() -> None:
    """当前候选、父镜像 proof、Docling proof 和官方 ClamAV owner 形成唯一 profile。"""

    candidate = json.loads(_CANDIDATE.read_text(encoding="utf-8"))
    locked = _resolve(candidate)

    assert locked.profile.candidate_lock_digest == _DIGEST_A
    assert locked.project_image_manifest_digest == _DIGEST_C
    assert locked.profile.docling_image_manifest_digest == _DIGEST_D
    assert locked.profile.docling_parser_policy_digest == _DIGEST_C
    assert locked.docling_image_reference == f"lyraflock-kb/docling-worker@{_DIGEST_D}"
    scanner_profile = candidate["fixed_policies"]["deployment"]["operation_task_profiles"]["kb-clamav-once"]
    scanner_component = candidate["components"][scanner_profile["component_id"]]
    scanner_artifact = scanner_component["artifact"]
    assert locked.scanner_image_manifest_digest == scanner_artifact["linux_amd64_manifest_digest"]
    assert locked.scanner_image_reference == immutable_reference_from_tag_v1(
        scanner_artifact["reference"],
        manifest_digest=scanner_artifact["linux_amd64_manifest_digest"],
    )


@pytest.mark.parametrize(
    "repositories",
    [
        ("127.0.0.1:19540/lyraflock-kb/clamav",),
        (
            "127.0.0.1:19541/lyraflock-kb/clamav",
            "127.0.0.1:19540/lyraflock-kb/clamav",
            "127.0.0.1:19541/lyraflock-kb/clamav",
        ),
        (
            "127.0.0.1:19540/lyraflock-kb/clamav",
            "127.0.0.1:19541/lyraflock-kb/clamav",
            "127.0.0.1:19540/lyraflock-kb/clamav",
        ),
    ],
)
@pytest.mark.parametrize("as_bytes", [False, True])
def test_offline_scanner_reference_keeps_manifest_identity(repositories: tuple[str, ...], as_bytes: bool) -> None:
    """同一摘要的仓库别名与重复标签按稳定顺序选定，其他摘要不参与选择。"""
    rows = [json.dumps({"Repository": repository, "Digest": _DIGEST_A}) for repository in repositories]
    rows.append(json.dumps({"Repository": "elsewhere/scanner", "Digest": _DIGEST_B}))
    listing = "\n".join(rows)
    serialized = listing.encode() if as_bytes else listing
    assert (
        select_local_immutable_reference_v1(_DIGEST_A, serialized) == f"127.0.0.1:19540/lyraflock-kb/clamav@{_DIGEST_A}"
    )


@pytest.mark.parametrize("listing", [
    "", "invalid-json",
    json.dumps({"Repository": "elsewhere/scanner", "Digest": _DIGEST_B}),
    json.dumps({"Repository": "<none>", "Digest": _DIGEST_A}),
    '{"Repository":"first/scanner","Repository":"last/scanner","Digest":"' + _DIGEST_A + '"}',
    '{"Repository":"scanner","Digest":"' + _DIGEST_B + '","Digest":"' + _DIGEST_A + '"}',
    '{"Repository":"scanner","Digest":"' + _DIGEST_A + '","metadata":NaN}',
    '{"Repository":"scanner","Digest":"' + _DIGEST_A + '","metadata":1e309}',
])
def test_scanner_missing_wrong_or_invalid_image_is_rejected(listing: str) -> None:
    """本机缺少正确摘要、查询损坏或仓库名无效时，不拉取镜像、不选择任意标签。"""
    with pytest.raises(ContainerImageIdentityError):
        select_local_immutable_reference_v1(_DIGEST_A, listing)


@pytest.mark.parametrize("manifest_digest", ["", "sha256:short", "sha256:" + "g" * 64])
def test_scanner_invalid_manifest_lock_is_rejected(manifest_digest: str) -> None:
    """允许仓库别名不放宽锁定摘要的格式。"""
    listing = json.dumps({"Repository": "elsewhere/scanner", "Digest": manifest_digest})
    with pytest.raises(ContainerImageIdentityError):
        select_local_immutable_reference_v1(manifest_digest, listing)


def test_profile_failure_retains_operation_for_cleanup(monkeypatch: pytest.MonkeyPatch) -> None:
    """初始化未创建子容器时仍能清理该操作，不能因未保存身份而遮蔽原始失败。"""
    host = host_module.PosixContentTaskBrokerHostV1()
    monkeypatch.setattr(host_module, "_require_operation_root_v1", lambda *args, **kwargs: Path("/unused"))
    monkeypatch.setattr(host, "_require_live_deadline_v1", lambda *args: None)
    monkeypatch.setattr(host._baseline, "resolve", lambda: (_ for _ in ()).throw(OSError("input unavailable")))
    with pytest.raises(host_module.ContentTaskBrokerHostFailure, match="locked_profile_invalid"):
        host.load_locked_profile(operation_ref=_OPERATION_REF, operation_root_descriptor=10,
                                 deadline_boottime_ns=999, lifecycle_control_descriptor=11)
    host.cleanup_operation(operation_ref=_OPERATION_REF, operation_directory=Path("/unused"),
                           operation_root_descriptor=10)


def test_docling_runtime_check_requires_exact_candidate_wheel_versions() -> None:
    """运行自检的 Docling、pypdfium2、pikepdf 必须逐项绑定冻结 wheel 清单。"""

    runtime_check = _runtime_check(_DIGEST_D)
    # 故障注入替身：将受控运行时值收窄为当前受测边界所需的接口。
    cast(dict[str, object], runtime_check["runtime_check"])["pikepdf_version"] = "10.17.1"

    with pytest.raises(ValueError, match="docling runtime check"):
        host_module._runtime_image_reference_v1(  # noqa: SLF001
            runtime_check,
            expected_manifest_digest=_DIGEST_D,
            expected_docling_version="2.146.0",
            expected_pypdfium2_version="5.14.0",
            expected_pikepdf_version="10.17.0",
        )


def test_locked_profile_rejects_one_changed_scanner_resource() -> None:
    """运行时不能把候选中的 ClamAV 内存或其他资源现场改成另一个 profile。"""

    candidate = json.loads(_CANDIDATE.read_text(encoding="utf-8"))
    candidate["fixed_policies"]["deployment"]["operation_task_profiles"]["kb-clamav-once"]["memory_limit"] = "5GiB"

    with pytest.raises(ValueError, match="content child task profile"):
        _resolve(candidate)


def test_current_candidate_parser_profile_drives_shared_create_and_inspect() -> None:
    """当前候选的 `/work noexec` 逐项进入公共 spec、argv 与 inspect 回读。"""

    candidate = json.loads(_CANDIDATE.read_text(encoding="utf-8"))
    locked = _resolve(candidate)
    labels = host_module._child_labels_v1(  # noqa: SLF001
        candidate_lock_digest=_DIGEST_A,
        operation_ref=_OPERATION_REF,
        task_code="kb-parser-once",
        task_ref="018f22c8-7a4b-7cc0-8d9e-111111111111",
    )
    spec = host_module._parser_spec_v1(  # noqa: SLF001
        image_reference=locked.docling_image_reference,
        labels=labels,
        socket_directory=Path("/run/lyraflock-kb/content-task-broker/op/document-parser/task/socket"),
        invocation_file=Path("/run/lyraflock-kb/content-task-broker/op/document-parser/task/invocation.json"),
        credential_file=Path("/run/lyraflock-kb/content-task-broker/op/document-parser/task/credential"),
    )

    inspected = _created_inspect_document_v1(spec)

    def run(
        arguments: Sequence[str],
        _timeout_seconds: int,
        _check: bool,
    ) -> subprocess.CompletedProcess[str]:
        assert tuple(arguments) == (str(host_module._DOCKER), "inspect", "e" * 64)  # noqa: SLF001
        return subprocess.CompletedProcess(arguments, 0, json.dumps([inspected]), "")

    executor = PosixBoundedDockerExecutorV1(
        docker_binary=host_module._DOCKER,  # noqa: SLF001
        command_runner=run,
    )
    command = executor.create_command(spec)
    parser_profile = candidate["fixed_policies"]["deployment"]["operation_task_profiles"]["kb-parser-once"]

    assert command[:2] == (os.fspath(host_module._DOCKER), "create")  # noqa: SLF001
    assert command.count("--network") == 1
    assert command[command.index("--network") + 1] == "none"
    assert command[command.index("--tmpfs") + 1] == (
        f"/work:rw,nodev,noexec,nosuid,size=2048m,mode=0700,uid={DOCUMENT_PARSER_UID_V1},gid={DOCUMENT_PARSER_GID_V1}"
    )
    assert (
        host_module._tmpfs_profile_v1(spec.tmpfs_mounts[0])
        == parser_profile[  # noqa: SLF001
            "temporary_storage"
        ]
    )
    assert "NVIDIA_VISIBLE_DEVICES=void" in command
    assert all("docker.sock" not in argument for argument in command)
    assert all(argument != "--gpus" and argument != "--device" for argument in command)
    assert command[-2:] == (
        "-m",
        "knowledge_base.workers.document_parser_once",
    )
    executor.verify_created("e" * 64, spec)


def _created_inspect_document_v1(spec: DockerContainerSpecV1) -> dict[str, object]:
    """形成公共执行器要逐项认证的 created 状态 Docker 文档。"""

    return {
        "Id": "e" * 64,
        "Path": spec.entrypoint[0],
        "Args": list(spec.entrypoint[1:]),
        "Config": {
            "Image": spec.image_reference,
            "User": f"{spec.uid}:{spec.gid}",
            "Entrypoint": [spec.entrypoint[0]],
            "Cmd": list(spec.entrypoint[1:]),
            "Labels": dict(spec.labels),
            "Env": [f"{key}={value}" for key, value in spec.environment],
        },
        "State": {
            "Status": "created",
            "Running": False,
            "Pid": 0,
            "ExitCode": 0,
            "OOMKilled": False,
            "Error": "",
        },
        "HostConfig": {
            "AutoRemove": False,
            "ReadonlyRootfs": True,
            "Privileged": False,
            "CapDrop": ["ALL"],
            "CapAdd": [],
            "SecurityOpt": ["no-new-privileges"],
            "NanoCpus": docker_cpu_nano_v1(spec.cpu_limit),
            "Memory": docker_memory_bytes_v1(spec.memory_limit),
            "PidsLimit": spec.pids_limit,
            "Init": True,
            "RestartPolicy": {"Name": "no", "MaximumRetryCount": 0},
            "LogConfig": {
                "Type": "local",
                "Config": {"max-size": "20m", "max-file": "5"},
            },
            "NetworkMode": "none",
            "Runtime": "runc",
            "Tmpfs": {mount.target.value: mount.create_option_v1 for mount in spec.tmpfs_mounts},
            "PublishAllPorts": False,
            "PortBindings": {},
            "Devices": [],
            "DeviceRequests": [],
        },
        "Mounts": [
            {
                "Type": "bind",
                "Source": str(mount.source),
                "Destination": mount.target,
                "RW": mount.writable,
                "Propagation": "rprivate",
            }
            for mount in spec.mounts
        ],
        "NetworkSettings": {"Networks": {"none": {"IPAddress": ""}}},
    }


@pytest.mark.parametrize(
    ("build_time", "tail", "expected_failure"),
    [
        ("1750000000", b" " * 400, None),
        ("1750000000", b"\r\n" + b" " * 398, None),
        ("1750000000", b"\x00" + b" " * 399, "daily signature header invalid"),
        (str((1 << 63) - 1), b" " * 400, "daily signature build time invalid"),
    ],
)
def test_daily_cvd_header_uses_only_official_trailing_padding_semantics(
    build_time: str,
    tail: bytes,
    expected_failure: str | None,
) -> None:
    """验证日更 CVD 头只接受官方尾部填充语义，不放宽签名身份。"""
    base = f"ClamAV-VDB:build:1:2:3:md5:signature:builder:{build_time}".encode("ascii")
    header = (base + tail)[:512].ljust(512, b" ")

    if expected_failure is not None:
        with pytest.raises(OSError, match=expected_failure):
            host_module._parse_daily_build_time_v1(header)  # noqa: SLF001
        return

    assert host_module._parse_daily_build_time_v1(header) == datetime.fromtimestamp(  # noqa: SLF001
        int(build_time),
        tz=UTC,
    )


class _PostExitInspectExecutor:
    def __init__(self, row: dict[str, object]) -> None:
        self.row = row

    def run_guarded(
        self,
        arguments: tuple[str, ...],
        *,
        guard: DockerExecutionGuardV1,
        check: bool,
    ) -> subprocess.CompletedProcess[str]:
        del guard, check
        return subprocess.CompletedProcess(arguments, 0, json.dumps([self.row]), "")


@pytest.mark.parametrize(
    ("exit_code", "oom_killed", "error", "accepted"),
    [
        (0, False, "", True),
        (1, False, "", True),
        (2, False, "", False),
        (0, True, "", False),
        (0, False, "runtime error", False),
    ],
)
def test_post_exit_container_mount_execution_digest_uses_exact_docker_facts(
    tmp_path: Path,
    exit_code: int,
    oom_killed: bool,
    error: str,
    accepted: bool,
) -> None:
    """验证退出后执行摘要由 Docker 回读的挂载与运行事实精确形成。"""
    snapshot_path = tmp_path / "clamav-signature-snapshot"
    snapshot_path.mkdir()
    directory = os.lstat(snapshot_path)
    root_digest = host_module._signature_root_identity_digest_v1(  # noqa: SLF001
        directory,
        signature_file_inventory_digest=_DIGEST_B,
    )
    snapshot = host_module._SignatureSnapshotStateV1(  # noqa: SLF001
        operation_ref=_OPERATION_REF,
        path=snapshot_path,
        directory=directory,
        files=(),
        verification_digest=_DIGEST_D,
        result=ContentBrokerSignatureSnapshotV1(
            candidate_lock_digest=_DIGEST_A,
            version_manifest_digest=_DIGEST_B,
            resolved_input_digest=_DIGEST_C,
            verifier_identity_digest=_DIGEST_D,
            scanner_identity_digest=_DIGEST_A,
            signature_snapshot_identity_digest=root_digest,
            signature_build_at=datetime(2026, 1, 1, tzinfo=UTC),
            signature_file_inventory_digest=_DIGEST_B,
            signature_files=(),
        ),
    )
    labels = host_module._child_labels_v1(  # noqa: SLF001
        candidate_lock_digest=_DIGEST_A,
        operation_ref=_OPERATION_REF,
        task_code="kb-clamav-once",
        task_ref="018f22c8-7a4b-7cc0-8d9e-111111111111",
    )
    spec = host_module._clamav_spec_v1(  # noqa: SLF001
        image_reference=f"clamav/clamav@{_DIGEST_D}",
        labels=labels,
        entrypoint=CLAMAV_CLIENT_COMMAND_V1,
        mounts=(DockerBindMountV1(snapshot_path, "/var/lib/clamav", False),),
    )
    container_id = "e" * 64
    row: dict[str, object] = {
        "Id": container_id,
        "Path": spec.entrypoint[0],
        "Args": list(spec.entrypoint[1:]),
        "Config": {"Image": spec.image_reference},
        "State": {
            "Status": "exited",
            "ExitCode": exit_code,
            "OOMKilled": oom_killed,
            "Error": error,
        },
        "Mounts": [
            {
                "Type": "bind",
                "Source": str(snapshot_path),
                "Destination": "/var/lib/clamav",
                "RW": False,
                "Propagation": "rprivate",
            }
        ],
    }
    host = _host_with_test_executor(_PostExitInspectExecutor(row))

    def call(engine_digest: str = _DIGEST_C) -> str:
        return host._read_container_mount_execution_digest_v1(  # noqa: SLF001
            container_id,
            spec=spec,
            expected_exit_code=exit_code,
            snapshot=snapshot,
            engine_digest=engine_digest,
            guard=DockerExecutionGuardV1(1, (0,)),
        )

    if not accepted:
        with pytest.raises(
            host_module.ContentTaskBrokerHostFailure,
            match="content_task_broker_signature_mount_invalid",
        ):
            call()
        return

    assert host_module._SHA256.fullmatch(call()) is not None  # noqa: SLF001
    assert call(_DIGEST_A) != call(_DIGEST_B)


def test_signature_root_identity_binds_the_exact_inventory_digest(tmp_path: Path) -> None:
    """同一目录设备/inode 不得让两份不同文件清单形成相同根身份。"""

    directory = tmp_path / "signature-snapshot"
    directory.mkdir()
    identity = os.lstat(directory)

    first = host_module._signature_root_identity_digest_v1(  # noqa: SLF001
        identity,
        signature_file_inventory_digest=_DIGEST_A,
    )
    second = host_module._signature_root_identity_digest_v1(  # noqa: SLF001
        identity,
        signature_file_inventory_digest=_DIGEST_B,
    )

    assert first != second


@pytest.mark.skipif(
    os.name != "posix" or not hasattr(os, "pidfd_open"),
    reason="真实进程生命周期需要提供 pidfd_open 的 Linux Python",
)
@pytest.mark.parametrize(
    ("mode", "scenario"),
    [
        ("guarded", "exit"),
        ("guarded", "deadline"),
        ("guarded", "parent_hup"),
        ("guarded", "output"),
        ("guarded", "stderr"),
        ("ordinary", "exit"),
        ("ordinary", "deadline"),
        ("ordinary", "output"),
        ("ordinary", "stderr"),
    ],
)
def test_guarded_docker_execution_has_one_event_driven_lifecycle_contract(
    mode: str,
    scenario: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """普通与受管调用共用输出限制和回收，保留各自截止失败及换行语义。"""
    child_pids: list[int] = []
    original_pidfd_open = os.pidfd_open

    def observe_child(pid: int) -> int:
        """从父进程记录真实子进程，短截止不依赖子进程完成 Python 启动和写文件。"""
        descriptor = original_pidfd_open(pid)
        child_pids.append(pid)
        return descriptor

    monkeypatch.setattr(os, "pidfd_open", observe_child)
    reader, writer = os.pipe()
    closer: threading.Thread | None = None
    try:
        docker_stub = tmp_path / "docker-stub"
        docker_stub.write_text(
            f"#!{sys.executable} -B\n"
            "import os\n"
            "import sys\n"
            "import time\n"
            "scenario = sys.argv[2]\n"
            "if scenario == 'exit':\n"
            "    os.write(1, '完成\\r\\n'.encode('utf-8'))\n"
            "    os.write(2, b'note\\r\\n')\n"
            "    raise SystemExit(7)\n"
            "if scenario in {'output', 'stderr'}:\n"
            "    while True:\n"
            "        os.write(1 if scenario == 'output' else 2, b'x' * 65536)\n"
            "time.sleep(5)\n",
            encoding="utf-8",
        )
        docker_stub.chmod(0o755)
        executor = PosixBoundedDockerExecutorV1(docker_binary=docker_stub)
        now = time.clock_gettime_ns(time.CLOCK_BOOTTIME)
        deadline = now + (50_000_000 if scenario == "deadline" else 2_000_000_000)
        command = (os.fspath(docker_stub), "inspect", scenario)
        if scenario == "parent_hup":
            writer_to_close = writer

            def close_parent() -> None:
                time.sleep(0.05)
                os.close(writer_to_close)

            closer = threading.Thread(target=close_parent)
            closer.start()
            writer = -1
        guard = DockerExecutionGuardV1(deadline, (reader,))

        def execute() -> subprocess.CompletedProcess[str]:
            if mode == "ordinary":
                return executor.run(command, 1, False)
            return executor.run_guarded(command, guard=guard, check=False)

        if scenario == "exit":
            result = execute()
            assert isinstance(result, subprocess.CompletedProcess)
            assert result.returncode == 7
            newline = "\n" if mode == "ordinary" else "\r\n"
            assert result.stdout == f"完成{newline}"
            assert result.stderr == f"note{newline}"
        else:
            expected = {
                "deadline": "runtime_unavailable" if mode == "ordinary" else "command_deadline_exhausted",
                "parent_hup": "command_parent_closed",
                "output": "output_invalid",
                "stderr": "output_invalid",
            }[scenario]
            with pytest.raises(DockerExecutorFailure, match=expected):
                execute()
        assert len(child_pids) == 1
        with pytest.raises(ChildProcessError):
            os.waitpid(child_pids[0], os.WNOHANG)
    finally:
        if closer is not None:
            closer.join(timeout=1)
        os.close(reader)
        if writer >= 0:
            os.close(writer)


@pytest.mark.skipif(
    os.name != "posix" or not hasattr(os, "pidfd_open"),
    reason="真实进程生命周期需要提供 pidfd_open 的 Linux Python",
)
def test_exited_command_does_not_spin_while_inherited_output_is_still_open(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """退出 pidfd 只消费一次，继承管道的进程仍可交付完整尾部输出。"""

    original_poll = select.poll
    original_pidfd_open = os.pidfd_open
    pid_descriptors: set[int] = set()
    exit_events = 0

    def open_pidfd(pid: int) -> int:
        descriptor = original_pidfd_open(pid)
        pid_descriptors.add(descriptor)
        return descriptor

    class _ObservedPoll:
        def __init__(self) -> None:
            self._poll = original_poll()

        def register(self, descriptor: int, events: int) -> None:
            self._poll.register(descriptor, events)

        def unregister(self, descriptor: int) -> None:
            self._poll.unregister(descriptor)

        def poll(self, timeout_ms: int) -> list[tuple[int, int]]:
            nonlocal exit_events
            events = self._poll.poll(timeout_ms)
            exit_events += sum(descriptor in pid_descriptors for descriptor, _event in events)
            return events

    monkeypatch.setattr(select, "poll", _ObservedPoll)
    monkeypatch.setattr(os, "pidfd_open", open_pidfd)
    docker_stub = tmp_path / "docker-stub"
    docker_stub.write_text(
        f"#!{sys.executable} -B\n"
        "import os,time\n"
        "if os.fork() == 0:\n"
        "    time.sleep(0.15)\n"
        "    os.write(1, b'tail' * 32768)\n"
        "os._exit(0)\n",
        encoding="utf-8",
    )
    docker_stub.chmod(0o755)
    reader, writer = os.pipe()
    try:
        executor = PosixBoundedDockerExecutorV1(docker_binary=docker_stub)
        guard = DockerExecutionGuardV1(time.clock_gettime_ns(time.CLOCK_BOOTTIME) + 2_000_000_000, (reader,))
        # 上层日志入口也必须经过同一事件循环，不能仅在私有读取器中成立。
        result = executor.read_stdout("a" * 64, guard=guard)
        assert result == "tail" * 32768
        assert exit_events == 1
    finally:
        os.close(reader)
        os.close(writer)


class _UnreapableCommand:
    def poll(self) -> None:
        return None

    def terminate(self) -> None:
        raise OSError("terminate unavailable")

    def wait(self, *, timeout: int) -> int:
        raise subprocess.TimeoutExpired("docker", timeout)

    def kill(self) -> None:
        raise OSError("kill unavailable")


def test_guarded_docker_cleanup_failure_is_never_swallowed() -> None:
    """验证受控进程无法回收时清理失败不会被原错误掩盖。"""
    # 故障注入替身：将受控运行时值收窄为当前受测边界所需的接口。
    process = cast("subprocess.Popen[bytes]", _UnreapableCommand())

    with pytest.raises(DockerExecutorFailure, match="command_cleanup_failed"):
        docker_module._terminate_command_v1(process)  # noqa: SLF001


@pytest.mark.skipif(
    os.name != "posix" or not hasattr(os, "pidfd_open"),
    reason="真实进程生命周期需要提供 pidfd_open 的 Linux Python",
)
@pytest.mark.parametrize("interruption", [KeyboardInterrupt, GeneratorExit])
def test_guarded_docker_base_exception_reaps_cli_before_propagation(
    interruption: type[BaseException],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """取消不得只关闭管道并留下稍后才完成 Docker create 的 CLI。"""

    late_effect = tmp_path / "late-create"
    captured: list[subprocess.Popen[bytes]] = []
    original_popen = subprocess.Popen
    effect_command = (
        sys.executable,
        "-B",
        "-c",
        f"import pathlib,time;time.sleep(2);pathlib.Path({str(late_effect)!r}).touch()",
    )

    def open_command(*arguments: object, **keywords: object) -> subprocess.Popen[bytes]:
        # 负向类型测试：刻意注入不满足静态接口的运行时输入以验证拒绝边界。
        process = original_popen(effect_command, **keywords)  # type: ignore[call-overload]
        # 故障注入替身：将受控运行时值收窄为当前受测边界所需的接口。
        captured.append(cast("subprocess.Popen[bytes]", process))
        # 故障注入替身：将受控运行时值收窄为当前受测边界所需的接口。
        return cast("subprocess.Popen[bytes]", process)

    class _InterruptingPoll:
        def register(self, _descriptor: int, _events: int) -> None:
            return None

        def poll(self, _timeout_ms: int) -> list[tuple[int, int]]:
            raise interruption("cancel guarded Docker command")

    monkeypatch.setattr(subprocess, "Popen", open_command)
    monkeypatch.setattr(select, "poll", _InterruptingPoll)
    reader, writer = os.pipe()
    try:
        deadline = time.clock_gettime_ns(time.CLOCK_BOOTTIME) + 5_000_000_000
        command = docker_module.DockerCommandV1(
            docker_binary=Path("/usr/bin/docker"),
            argv=(
                "/usr/bin/docker",
                "create",
                "example.invalid/phase-b-test@sha256:" + "a" * 64,
            ),
        )
        with pytest.raises(interruption):
            docker_module._run_bounded_command_v1(  # noqa: SLF001
                command,
                deadline_boottime_ns=deadline,
                lifecycle_descriptors=(reader,),
                client_environment=DockerClientEnvironmentV1.LOCAL_UNIX_SOCKET,
            )
    finally:
        os.close(reader)
        os.close(writer)

    assert len(captured) == 1
    assert captured[0].poll() is not None
    assert not late_effect.exists()


class _VolumePreflightPasses:
    """让白盒 executor 明确经过共享的镜像声明卷预检边界。"""

    def require_image_volume_targets_covered(
        self,
        spec: DockerContainerSpecV1,
        *,
        guard: DockerExecutionGuardV1,
    ) -> None:
        del spec, guard


class _VolumePreflightFails:
    def __init__(self) -> None:
        self.events: list[str] = []

    def require_image_volume_targets_covered(
        self,
        spec: DockerContainerSpecV1,
        *,
        guard: DockerExecutionGuardV1,
    ) -> None:
        del spec, guard
        self.events.append("preflight")
        raise DockerExecutorFailure("container_profile_mismatch")

    def create(self, spec: DockerContainerSpecV1, *, guard: DockerExecutionGuardV1) -> str:
        del spec, guard
        self.events.append("create")
        return "e" * 64

    def find_owned_container_ids(self, *, image_reference: str, labels: object) -> tuple[str, ...]:
        del image_reference, labels
        self.events.append("lookup")
        return ()

    def remove_and_require_absent(self, container_id: str) -> bool:
        del container_id
        self.events.append("remove")
        return True


def test_image_volume_preflight_failure_precedes_nested_owner_and_create(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """镜像声明卷不受控时不得发布 owner、触达 create 或进入恢复清理。"""

    executor = _VolumePreflightFails()
    host = _host_with_test_executor(executor)
    _bind_test_operation(host)
    published: list[object] = []
    retired: list[object] = []
    monkeypatch.setattr(
        host_module,
        "publish_content_task_broker_nested_owner_v1",
        lambda descriptor, owner: published.extend((descriptor, owner)),
    )
    monkeypatch.setattr(
        host_module,
        "retire_content_task_broker_nested_owner_v1",
        lambda descriptor, owner: retired.extend((descriptor, owner)),
    )
    task_ref = "018f22c8-7a4b-7cc0-8d9e-111111111111"
    labels = host_module._child_labels_v1(  # noqa: SLF001
        candidate_lock_digest=_DIGEST_A,
        operation_ref=_OPERATION_REF,
        task_code="kb-clamav-once",
        task_ref=task_ref,
    )
    spec = host_module._clamav_spec_v1(  # noqa: SLF001
        image_reference=f"clamav/clamav@{_DIGEST_D}",
        labels=labels,
        entrypoint=CLAMAV_CLIENT_COMMAND_V1,
        mounts=(DockerBindMountV1(Path("/srv/signatures"), "/var/lib/clamav", False),),
    )

    with pytest.raises(DockerExecutorFailure, match="^container_profile_mismatch$"):
        host._create_managed_child_v1(  # noqa: SLF001
            spec,
            task_code="kb-clamav-once",
            task_ref=task_ref,
            # 负向类型测试：刻意注入不满足静态接口的运行时输入以验证拒绝边界。
            docker_socket=host_module._DockerSocketSnapshotV1(object()),  # type: ignore[arg-type]
            guard=DockerExecutionGuardV1(1, (0,)),
            operation_root_descriptor=9,
        )

    assert executor.events == ["preflight"]
    assert published == []
    assert retired == []
    assert vars(host)["_persisted_owner"] is None
    assert vars(host)["_active"] is None


class _NoOwnedContainerExecutor(_VolumePreflightPasses):
    def create(
        self,
        spec: DockerContainerSpecV1,
        *,
        guard: DockerExecutionGuardV1,
    ) -> str:
        del spec, guard
        raise DockerExecutorFailure("runtime_unavailable")

    def find_owned_container_ids(
        self,
        *,
        image_reference: str,
        labels: object,
    ) -> tuple[()]:
        del image_reference, labels
        return ()


def test_unknown_create_with_exact_empty_lookup_preserves_owner_for_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证创建结果未知且精确查询为空时保留 owner 供后续对账。"""
    executor = _NoOwnedContainerExecutor()
    host = _host_with_test_executor(executor)
    _bind_test_operation(host)
    published: list[object] = []
    monkeypatch.setattr(
        host_module,
        "publish_content_task_broker_nested_owner_v1",
        lambda descriptor, owner: published.extend((descriptor, owner)),
    )
    labels = host_module._child_labels_v1(  # noqa: SLF001
        candidate_lock_digest=_DIGEST_A,
        operation_ref=_OPERATION_REF,
        task_code="kb-clamav-once",
        task_ref="018f22c8-7a4b-7cc0-8d9e-111111111111",
    )
    managed_spec = host_module._clamav_spec_v1(  # noqa: SLF001
        image_reference=f"clamav/clamav@{_DIGEST_D}",
        labels=labels,
        entrypoint=CLAMAV_CLIENT_COMMAND_V1,
        mounts=(DockerBindMountV1(Path("/srv/signatures"), "/var/lib/clamav", False),),
    )
    with pytest.raises(
        host_module.ContentTaskBrokerHostFailure,
        match="content_task_broker_child_cleanup_failed",
    ):
        host._create_managed_child_v1(  # noqa: SLF001
            managed_spec,
            task_code="kb-clamav-once",
            task_ref="018f22c8-7a4b-7cc0-8d9e-111111111111",
            # 负向类型测试：刻意注入不满足静态接口的运行时输入以验证拒绝边界。
            docker_socket=host_module._DockerSocketSnapshotV1(object()),  # type: ignore[arg-type]
            guard=DockerExecutionGuardV1(1, (0,)),
            operation_root_descriptor=9,
        )

    assert published[0] == 9
    assert host._persisted_owner is not None  # noqa: SLF001
    assert host._persisted_owner.owner.container_id is None  # noqa: SLF001
    assert vars(host)["_active"] is None


class _VerifyFailureWithRetryableRemovalExecutor(_VolumePreflightPasses):
    def __init__(self) -> None:
        self.removal_attempts = 0

    def create(
        self,
        spec: DockerContainerSpecV1,
        *,
        guard: DockerExecutionGuardV1,
    ) -> str:
        del spec, guard
        return "e" * 64

    def verify_created(
        self,
        container_id: str,
        spec: DockerContainerSpecV1,
        *,
        guard: DockerExecutionGuardV1,
    ) -> None:
        del container_id, spec, guard
        raise DockerExecutorFailure("container_profile_mismatch")

    def remove_and_require_absent(self, container_id: str) -> bool:
        assert container_id == "e" * 64
        self.removal_attempts += 1
        return self.removal_attempts > 1


def test_verify_failure_keeps_full_id_ledger_when_first_removal_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """create 后 verify 失败时，删除失败必须保留 ledger 供 operation cleanup 重试。"""

    executor = _VerifyFailureWithRetryableRemovalExecutor()
    host = _host_with_test_executor(executor)
    _bind_test_operation(host)
    published: list[str] = []

    def publish_container_id(
        _descriptor: int,
        owner: ContentTaskBrokerNestedContainerOwnerV1,
        container_id: str,
    ) -> ContentTaskBrokerNestedContainerOwnerV1:
        published.append("container_id")
        return replace(owner, container_id=container_id)

    monkeypatch.setattr(
        host_module,
        "publish_content_task_broker_nested_owner_v1",
        lambda _descriptor, _owner: published.append("owner"),
    )
    monkeypatch.setattr(
        host_module,
        "publish_content_task_broker_nested_container_id_v1",
        publish_container_id,
    )
    monkeypatch.setattr(
        host_module,
        "retire_content_task_broker_nested_owner_v1",
        lambda _descriptor, _owner: published.append("retired"),
    )
    labels = host_module._child_labels_v1(  # noqa: SLF001
        candidate_lock_digest=_DIGEST_A,
        operation_ref=_OPERATION_REF,
        task_code="kb-clamav-once",
        task_ref="018f22c8-7a4b-7cc0-8d9e-111111111111",
    )
    spec = host_module._clamav_spec_v1(  # noqa: SLF001
        image_reference=f"clamav/clamav@{_DIGEST_D}",
        labels=labels,
        entrypoint=CLAMAV_CLIENT_COMMAND_V1,
        mounts=(DockerBindMountV1(Path("/srv/signatures"), "/var/lib/clamav", False),),
    )
    expected = ContentBrokerChildHandleV1(
        "e" * 64,
        "kb-clamav-once",
        "018f22c8-7a4b-7cc0-8d9e-111111111111",
    )

    with pytest.raises(
        host_module.ContentTaskBrokerHostFailure,
        match="content_task_broker_child_cleanup_failed",
    ):
        host._create_managed_child_v1(  # noqa: SLF001
            spec,
            task_code=expected.task_code,
            task_ref=expected.task_ref,
            # 负向类型测试：刻意注入不满足静态接口的运行时输入以验证拒绝边界。
            docker_socket=host_module._DockerSocketSnapshotV1(object()),  # type: ignore[arg-type]
            guard=DockerExecutionGuardV1(1, (0,)),
            operation_root_descriptor=9,
        )

    assert host._active is not None  # noqa: SLF001
    assert host._active.handle == expected  # noqa: SLF001
    monkeypatch.setattr(host_module, "_require_docker_socket_unchanged_v1", lambda _value: None)
    host.abort_active_child(expected=expected)
    assert executor.removal_attempts == 2
    assert vars(host)["_active"] is None
    assert vars(host)["_persisted_owner"] is None
    assert published == ["owner", "container_id", "container_id", "container_id", "retired"]


class _CleanupExecutor:
    def __init__(self) -> None:
        self.removed: list[str] = []

    def remove_and_require_absent(self, container_id: str) -> bool:
        self.removed.append(container_id)
        return True


class _UnknownCreateWithRetryableRemovalExecutor(_VolumePreflightPasses):
    def __init__(self) -> None:
        self.events: list[str] = []
        self.removal_attempts = 0

    def create(self, _spec: DockerContainerSpecV1, *, guard: DockerExecutionGuardV1) -> str:
        del guard
        self.events.append("create_unknown")
        raise DockerExecutorFailure("container_create_failed")

    def find_owned_container_ids(self, *, image_reference: str, labels: object) -> tuple[str, ...]:
        del image_reference, labels
        self.events.append("lookup")
        return ("d" * 64,)

    def verify_created(
        self,
        container_id: str,
        spec: DockerContainerSpecV1,
        *,
        guard: DockerExecutionGuardV1 | None = None,
    ) -> None:
        del spec, guard
        assert container_id == "d" * 64
        self.events.append("verify")

    def remove_and_require_absent(self, container_id: str) -> bool:
        assert container_id == "d" * 64
        self.events.append("remove")
        self.removal_attempts += 1
        return self.removal_attempts > 1


def test_unknown_create_binds_recovered_full_id_before_any_remove(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """create 结果未知也必须先原子落账 recovered ID，后置失败才能精确重试。"""

    executor = _UnknownCreateWithRetryableRemovalExecutor()
    host = _host_with_test_executor(executor)
    _bind_test_operation(host)
    events = executor.events
    monkeypatch.setattr(
        host_module,
        "publish_content_task_broker_nested_owner_v1",
        lambda _descriptor, _owner: events.append("owner"),
    )

    def bind_container_id(
        _descriptor: int,
        owner: ContentTaskBrokerNestedContainerOwnerV1,
        container_id: str,
    ) -> ContentTaskBrokerNestedContainerOwnerV1:
        events.append("bind")
        return replace(owner, container_id=container_id)

    monkeypatch.setattr(
        host_module,
        "publish_content_task_broker_nested_container_id_v1",
        bind_container_id,
    )
    monkeypatch.setattr(
        host_module,
        "retire_content_task_broker_nested_owner_v1",
        lambda _descriptor, _owner: events.append("retire"),
    )
    task_ref = "018f22c8-7a4b-7cc0-8d9e-111111111111"
    labels = host_module._child_labels_v1(  # noqa: SLF001
        candidate_lock_digest=_DIGEST_A,
        operation_ref=_OPERATION_REF,
        task_code="kb-parser-once",
        task_ref=task_ref,
    )
    spec = host_module._parser_spec_v1(  # noqa: SLF001
        image_reference=f"lyraflock-kb/docling-worker@{_DIGEST_D}",
        labels=labels,
        socket_directory=Path("/run/lyraflock-kb/document-parser"),
        invocation_file=Path("/run/secrets/document-parser-invocation"),
        credential_file=Path("/run/secrets/document-parser-credential"),
    )

    with pytest.raises(host_module.ContentTaskBrokerHostFailure):
        host._create_managed_child_v1(  # noqa: SLF001
            spec,
            task_code="kb-parser-once",
            task_ref=task_ref,
            # 负向类型测试：刻意注入不满足静态接口的运行时输入以验证拒绝边界。
            docker_socket=host_module._DockerSocketSnapshotV1(object()),  # type: ignore[arg-type]
            guard=DockerExecutionGuardV1(1, (0,)),
            operation_root_descriptor=9,
        )

    assert events[:6] == ["owner", "create_unknown", "lookup", "verify", "bind", "remove"]
    persisted = vars(host)["_persisted_owner"]
    assert persisted is not None and persisted.owner.container_id == "d" * 64

    host.abort_active_child(expected=None)

    assert events[-3:] == ["bind", "remove", "retire"]
    assert vars(host)["_persisted_owner"] is None


def test_active_child_ledger_refuses_wrong_identity_and_cleans_exact_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """异常清理只能消费 ledger 中的完整 ID，不能按 task name 模糊删除。"""

    executor = _CleanupExecutor()
    host = _host_with_test_executor(executor)
    task_ref = "018f22c8-7a4b-7cc0-8d9e-111111111111"
    expected = ContentBrokerChildHandleV1("e" * 64, "kb-parser-once", task_ref)
    wrong = ContentBrokerChildHandleV1("f" * 64, "kb-parser-once", task_ref)
    labels = host_module._child_labels_v1(  # noqa: SLF001
        candidate_lock_digest=_DIGEST_A,
        operation_ref=_OPERATION_REF,
        task_code="kb-parser-once",
        task_ref=task_ref,
    )
    spec = host_module._parser_spec_v1(  # noqa: SLF001
        image_reference=f"lyraflock-kb/docling-worker@{_DIGEST_D}",
        labels=labels,
        socket_directory=Path("/run/lyraflock-kb/document-parser"),
        invocation_file=Path("/run/secrets/document-parser-invocation"),
        credential_file=Path("/run/secrets/document-parser-credential"),
    )
    owner = ContentTaskBrokerNestedContainerOwnerV1(
        operation_ref=_OPERATION_REF,
        operation_identity_digest=_DIGEST_B,
        task_code="kb-parser-once",
        task_ref=task_ref,
        image_reference=spec.image_reference,
        labels=labels,
        container_id=expected.container_id,
    )
    host._active = host_module._ActiveChildV1(  # noqa: SLF001
        expected,
        # 负向类型测试：刻意注入不满足静态接口的运行时输入以验证拒绝边界。
        host_module._DockerSocketSnapshotV1(object()),  # type: ignore[arg-type]
    )
    host._persisted_owner = host_module._PersistedNestedOwnerV1(owner, spec, 9)  # noqa: SLF001
    monkeypatch.setattr(
        host_module,
        "publish_content_task_broker_nested_container_id_v1",
        lambda _descriptor, _owner, _container_id: owner,
    )
    monkeypatch.setattr(host_module, "retire_content_task_broker_nested_owner_v1", lambda *_args: None)

    with pytest.raises(host_module.ContentTaskBrokerHostFailure):
        host.abort_active_child(expected=wrong)
    monkeypatch.setattr(host_module, "_require_docker_socket_unchanged_v1", lambda _value: None)
    host.abort_active_child(expected=expected)

    assert executor.removed == [expected.container_id]
    assert vars(host)["_active"] is None
    assert vars(host)["_persisted_owner"] is None


def test_large_descriptor_digest_checks_lifecycle_between_fixed_chunks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证大描述符摘要在每个固定分块之间重新检查父生命周期。"""
    payload = b"x" * (host_module._READ_CHUNK_BYTES * 2 + 1)  # noqa: SLF001
    lifecycle_checks: list[None] = []
    monkeypatch.setattr(
        os,
        "pread",
        lambda _descriptor, size, offset: payload[offset : offset + size],
        raising=False,
    )
    digest = host_module._digest_descriptor_v1(  # noqa: SLF001
        17,
        len(payload),
        lifecycle_check=lambda: lifecycle_checks.append(None),
    )

    assert digest == "sha256:" + sha256(payload).hexdigest()
    assert len(lifecycle_checks) == 5


def test_production_factory_is_zero_argument_and_selects_unique_adapter() -> None:
    """worker 入口无需也不能提交路径、镜像、argv、环境或挂载。"""

    host = composition.build_production_content_task_broker_host_v1()

    assert isinstance(host, host_module.PosixContentTaskBrokerHostV1)
    assert host._docker.client_environment_v1 is DockerClientEnvironmentV1.LOCAL_UNIX_SOCKET  # noqa: SLF001
