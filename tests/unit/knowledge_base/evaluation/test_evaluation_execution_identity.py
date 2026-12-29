"""原 stdin、进程重用和固定 OCI 身份边界的负向测试；模拟输入不构成实际环境证明。"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import io
import json
import os
import runpy
import sys
import time
import zipfile
from collections.abc import Buffer
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import FunctionType, SimpleNamespace
from typing import Any

import pytest

import app.composition.knowledge_evaluation_runtime as evaluation_runtime
from agent_contracts.deployment.runtime_layout import (
    EVALUATION_EXECUTION_GID_V1,
    EVALUATION_EXECUTION_UID_V1,
    KNOWLEDGE_CANDIDATE_LOCK_PATH,
    KNOWLEDGE_STATE_ROOT_PATH,
)
from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from knowledge_base.adapters.evaluation import execution_host as host
from knowledge_base.adapters.evaluation import execution_identity as child
from knowledge_base.adapters.evaluation.execution_configuration import (
    EVALUATION_PURPOSE_LABEL_V1,
    evaluation_installed_configuration_v1,
    evaluation_read_only_targets_v1,
    evaluation_task_profile_v1,
)
from knowledge_base.adapters.evaluation.execution_host import evaluation_create_command_v1
from knowledge_base.adapters.execution._docker_attach import start_evaluation_docker_attach_v1
from knowledge_base.adapters.execution.deployment_paths import PRODUCTION_DEPLOYMENT_PATHS_V1
from knowledge_base.adapters.filesystem import backend_binding_files
from knowledge_base.adapters.filesystem.version_baseline import KnowledgeContractBaselineResolverV1
from knowledge_base.adapters.governance.binding_probe import _build_validation_record_v1, _resolve_procedure_v1
from knowledge_base.domain.evaluation.evaluation_target import EvaluationExecutionPurposeV1 as Purpose
from knowledge_base.domain.execution.local_launcher import VerifiedRuntimeBindingRecordV1
from knowledge_base.domain.foundation.version import KnowledgeContractBaselineV1
from knowledge_base.domain.governance.binding_identity import binding_runner_identity_v1
from runtime_control.docker import (
    DockerBindMountV1,
    DockerContainerSpecV1,
    DockerExecutionGuardV1,
    DockerNetworkPlanV1,
    DockerTmpfsModeV1,
    DockerTmpfsMountV1,
    DockerTmpfsOptionV1,
    DockerTmpfsTargetV1,
    PosixBoundedDockerExecutorV1,
)


def _spec() -> DockerContainerSpecV1:
    """构造仅验证中央 argv 的无外部服务规格；不宣称符合正式完整评测挂载。

    返回:
        DockerContainerSpecV1: 测试内部固定 UID/解释器与真实中央类型校验的容器规格。
    """
    return DockerContainerSpecV1(
        image_reference="example.invalid/project@sha256:" + "a" * 64,
        entrypoint=child.EVALUATION_ENTRYPOINT_V1,
        uid=EVALUATION_EXECUTION_UID_V1,
        gid=EVALUATION_EXECUTION_GID_V1,
        cpu_limit="2",
        memory_limit="4GiB",
        pids_limit=256,
        tmpfs_mounts=(
            DockerTmpfsMountV1(
                target=DockerTmpfsTargetV1.TEMPORARY,
                size_mib=1024,
                uid=EVALUATION_EXECUTION_UID_V1,
                gid=EVALUATION_EXECUTION_GID_V1,
                mode=DockerTmpfsModeV1.OWNER_ONLY,
                options=(DockerTmpfsOptionV1.NODEV, DockerTmpfsOptionV1.NOEXEC, DockerTmpfsOptionV1.NOSUID),
            ),
        ),
        labels={},
        managed_label_fields=frozenset(),
        mounts=(),
        environment=(),
        single_environment_keys=frozenset(),
        forbidden_environment_keys=frozenset(),
        network_plan=DockerNetworkPlanV1.none_v1(),
    )


def _installation() -> dict[str, object]:
    """仅构造格式测试原值；该对象本身不能从公开工厂变成已授权能力。

    返回:
        dict[str, object]: 尚未经真实 host/child 回读的测试安装对象。
    """
    return {
        "schema_version": 1, "container_id": "c" * 64,
        "image_reference": "example.invalid/project@sha256:" + "a" * 64,
        "image_id": "sha256:" + "b" * 64, "linux_amd64_manifest_digest": "sha256:" + "a" * 64,
        "source_commit": "d" * 40, "deployment_run_ref": "019f0000-0000-7000-8000-000000000001",
        "evaluation_run_ref": "019f0000-0000-7000-8000-000000000002",
        "execution_purpose": "version_evaluation",
        "baseline": {}, "process": {}, "mountinfo": "synthetic fixture only", "mounts": [{"target": "/tmp"}],
        "files": {},
    }


def _evaluation_entry_main() -> FunctionType:
    """按正式固定容器入口定位并加载路径式脚本，不把独立入口改造成 Python package。"""

    repository_root = Path(__file__).resolve().parents[4]
    entry_path = repository_root / Path(child.EVALUATION_ENTRYPOINT_SOURCE_REF_V1)
    namespace = runpy.run_path(str(entry_path), run_name="evaluation_entry_contract_test")
    main = namespace.get("main")
    assert isinstance(main, FunctionType)
    return main


def test_evaluation_entry_executes_verified_input_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """固定入口先读取已验证 stdin 身份，再且仅再调用一次正式评测运行时。"""

    main = _evaluation_entry_main()
    execution = object()
    events: list[str] = []

    def read_input() -> object:
        events.append("read_input")
        return execution

    async def run(actual: object, *, postgres_secret_file: Path) -> SimpleNamespace:
        assert actual is execution
        events.append("run")
        return SimpleNamespace(execution_finished_at=object(), failure_code=None)

    main.__globals__["read_evaluation_execution_input_v1"] = read_input
    monkeypatch.setattr(evaluation_runtime, "run_installed_evaluation_v1", run)

    assert main() == 0
    assert events == ["read_input", "run"]


@pytest.mark.parametrize(
    ("finished", "failure_code"),
    ((None, None), (object(), "evaluation_execution_failed")),
)
def test_evaluation_entry_rejects_incomplete_or_failed_run(
    monkeypatch: pytest.MonkeyPatch,
    finished: object | None,
    failure_code: str | None,
) -> None:
    """运行未完成或已登记失败时固定返回 1，不能把部分执行解释为成功。"""

    main = _evaluation_entry_main()
    execution = object()
    main.__globals__["read_evaluation_execution_input_v1"] = lambda: execution

    async def run(actual: object, *, postgres_secret_file: Path) -> SimpleNamespace:
        assert actual is execution
        return SimpleNamespace(execution_finished_at=finished, failure_code=failure_code)

    monkeypatch.setattr(evaluation_runtime, "run_installed_evaluation_v1", run)
    assert main() == 1


@pytest.mark.parametrize(
    ("failure", "expected_code", "expected_stderr"),
    (
        (RuntimeError("synthetic private detail"), 1, "evaluation_execution_failed\n"),
        (KeyboardInterrupt(), 130, ""),
    ),
)
def test_evaluation_entry_returns_stable_failure_without_exception_detail(
    failure: BaseException,
    expected_code: int,
    expected_stderr: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """入口异常只暴露稳定失败码；中断保留 130，均不回显异常正文。"""

    main = _evaluation_entry_main()

    def fail() -> object:
        raise failure

    main.__globals__["read_evaluation_execution_input_v1"] = fail
    assert main() == expected_code
    captured = capsys.readouterr()
    assert captured.out == ""
    if expected_stderr:
        diagnostic, stable_reason = captured.err.splitlines()
        assert json.loads(diagnostic)["diagnostic"] == "runtime_failure_location"
        assert stable_reason + "\n" == expected_stderr
    else:
        assert captured.err == ""
    assert "synthetic private detail" not in captured.err


@pytest.mark.parametrize("raw", (b"", b"complete kernel observation", b"x" * 65))
def test_kernel_observation_reads_through_short_reads_with_original_bound(
    monkeypatch: pytest.MonkeyPatch, raw: bytes,
) -> None:
    """内核顺序文件的一次短读不是 EOF；完整读取仍拒绝空内容和超过原上限的输入。"""
    class ShortReads(io.RawIOBase):
        def __init__(self) -> None:
            self.position = 0

        def readable(self) -> bool:
            return True

        def readinto(self, buffer: Buffer, /) -> int:
            view = memoryview(buffer)
            block = raw[self.position:self.position + min(len(view), 7)]
            view[:len(block)] = block
            self.position += len(block)
            return len(block)

    def opened(_path: Path, mode: str, buffering: int = -1) -> io.RawIOBase | io.BufferedReader:
        assert mode == "rb"
        source = ShortReads()
        return source if buffering == 0 else io.BufferedReader(source)

    monkeypatch.setattr(Path, "open", opened)
    if not raw or len(raw) > 64:
        with pytest.raises(ValueError, match="kernel observation unavailable"):
            child._read_kernel(Path("/proc/synthetic-kernel-file"), 64)
    else:
        assert child._read_kernel(Path("/proc/synthetic-kernel-file"), 64) == raw


def test_fixed_evaluation_argv_keeps_original_sandbox_and_only_opens_stdin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """create 保留容器安全规格；attach 只按固定完整容器身份开放 stdin。"""

    executor = PosixBoundedDockerExecutorV1(docker_binary=Path("/usr/bin/docker"))
    spec = _spec()
    base = executor.create_command(spec)
    actual = evaluation_create_command_v1(executor, spec)
    assert actual[:3] == (str(executor.docker_binary_v1), "create", "--interactive")
    assert actual[3:] == base[2:]
    assert actual.count("--interactive") == 1
    assert "--read-only" in actual and "never" in actual

    calls: list[tuple[tuple[object, ...], dict[str, object]]] = []

    async def launch(*arguments: object, **options: object) -> asyncio.subprocess.Process:
        calls.append((arguments, options))
        return object.__new__(asyncio.subprocess.Process)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
    attached = asyncio.run(start_evaluation_docker_attach_v1(executor, "c" * 64))
    assert isinstance(attached, asyncio.subprocess.Process)
    assert len(calls) == 1
    arguments, options = calls[0]
    assert arguments == (
        str(executor.docker_binary_v1),
        "start",
        "--attach",
        "--interactive",
        "c" * 64,
    )
    assert options["stdin"] == asyncio.subprocess.PIPE
    assert options["stdout"] == asyncio.subprocess.DEVNULL
    assert options["stderr"] == asyncio.subprocess.DEVNULL
    assert options["close_fds"] is True

    with pytest.raises(ValueError, match="fixed entrypoint"):
        evaluation_create_command_v1(executor, replace(spec, entrypoint=("/bin/sh",)))
    with pytest.raises(ValueError, match="full identity"):
        asyncio.run(start_evaluation_docker_attach_v1(executor, "c" * 12))


def test_attach_creation_cancellation_reaps_owned_cli_before_return(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """创建和回收期间连续取消仍等待真实 CLI 退出，保留首次取消且关闭 stdin。"""
    executor = PosixBoundedDockerExecutorV1(docker_binary=Path(sys.executable))
    create = asyncio.create_subprocess_exec

    async def scenario() -> None:
        opened, deliver, reaping, release = (asyncio.Event() for _ in range(4))
        processes: list[asyncio.subprocess.Process] = []

        async def launch(*arguments: Any, **options: Any) -> asyncio.subprocess.Process:
            executable, *attach = arguments
            assert attach == ["start", "--attach", "--interactive", "c" * 64]
            process = await create(executable, "-c", "import sys; sys.stdin.buffer.read()", **options)
            processes.append(process)
            wait = process.wait

            async def delayed_wait() -> int:
                reaping.set()
                await release.wait()
                return await wait()

            monkeypatch.setattr(process, "wait", delayed_wait)
            opened.set()
            await deliver.wait()
            return process

        monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
        task = asyncio.create_task(start_evaluation_docker_attach_v1(executor, "c" * 64))
        try:
            await asyncio.wait_for(opened.wait(), 2)
            task.cancel("original deadline")
            await asyncio.sleep(0)
            task.cancel("owner close")
            deliver.set()
            await asyncio.wait_for(reaping.wait(), 2)
            task.cancel("repeated close")
            await asyncio.sleep(0)
            assert not task.done()
            release.set()
            with pytest.raises(asyncio.CancelledError, match="^original deadline$"):
                await task
            assert processes[0].returncode is not None
            assert processes[0].stdin is not None and processes[0].stdin.is_closing()
        finally:
            deliver.set()
            release.set()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            for process in processes:
                if process.returncode is None:
                    process.kill()
                await process.communicate()

    asyncio.run(scenario())


@pytest.mark.parametrize("changed", ({}, {"StdinOnce": False}, {"OpenStdin": False}, {"Tty": True}))
def test_created_identity_requires_single_attachment_eof(
    monkeypatch: pytest.MonkeyPatch, changed: dict[str, bool],
) -> None:
    """Docker 单次 attach 的真实配置可继续核镜像；持久 stdin、关闭输入和终端均拒绝。"""
    row = {
        "Config": {"OpenStdin": True, "Tty": False, "StdinOnce": True, **changed},
        "HostConfig": {"PidMode": "", "IpcMode": "private", "CgroupnsMode": "private",
                       "UTSMode": "", "UsernsMode": ""},
    }

    class ImageVerificationReached(Exception):
        """测试到达下一项校验即停止，不为模拟容器生成成功身份。"""

    def prove_image(**_keywords: object) -> None:
        raise ImageVerificationReached

    # 仅替换本场景之前的安装和 Docker 边界；仍调用正式 created 身份入口的配置校验。
    monkeypatch.setattr(host, "os", SimpleNamespace(name="posix", getuid=lambda: 0))
    monkeypatch.setattr(KnowledgeContractBaselineResolverV1, "resolve", lambda _: object())
    monkeypatch.setattr(host, "_read_original", lambda *_args: b"{}")
    monkeypatch.setattr(host, "_require_spec", lambda *_args: None)
    monkeypatch.setattr(PosixBoundedDockerExecutorV1, "verify_created", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(host, "_inspect", lambda *_args: row)
    monkeypatch.setattr(host, "CandidateLockedLauncherProofsV1", prove_image)
    guard = DockerExecutionGuardV1(10**12, (0,))
    expected = ValueError if changed else ImageVerificationReached
    with pytest.raises(expected):
        host.prepare_evaluation_container_identity_v1(
            PosixBoundedDockerExecutorV1(docker_binary=Path("/usr/bin/docker")), _spec(), "c" * 64,
            PRODUCTION_DEPLOYMENT_PATHS_V1, guard,
        )


def test_container_start_normalization_preserves_every_mount_and_resource_constraint() -> None:
    """Docker 启动时的挂载排列与 OOM 空值不构成漂移；实际路径、权限或资源变化仍不同。"""
    created: dict[str, object] = {
        "Config": {"OpenStdin": True, "StdinOnce": True}, "Image": "sha256:" + "a" * 64,
        "Path": child.EVALUATION_ENTRYPOINT_V1[0], "Args": list(child.EVALUATION_ENTRYPOINT_V1[1:]),
        "HostConfig": {"OomKillDisable": False, "Memory": 4_294_967_296},
        "Mounts": [{"Destination": "/run/control", "Source": "/private/control", "RW": False},
                   {"Destination": "/etc/policy", "Source": "/private/policy", "RW": False}],
    }
    running = copy.deepcopy(created)
    running["HostConfig"] = {"OomKillDisable": None, "Memory": 4_294_967_296}
    mounts = running["Mounts"]
    assert isinstance(mounts, list)
    mounts.reverse()
    expected = host._container_configuration_v1(created)
    assert host._container_configuration_v1(running) == expected
    for changed in (
        {"HostConfig": {"OomKillDisable": True, "Memory": 4_294_967_296}},
        {"HostConfig": {"OomKillDisable": None, "Memory": 8_589_934_592}},
        {"Mounts": [{**mounts[0], "RW": True}, mounts[1]]},
        {"Mounts": [{**mounts[0], "Source": "/other/policy"}, mounts[1]]},
        {"Mounts": [*mounts, mounts[0]]},
    ):
        assert host._container_configuration_v1({**running, **changed}) != expected


@pytest.mark.parametrize("field,value", [
    ("schema_version", True), ("image_id", "latest"), ("container_id", "c" * 12),
    ("source_commit", "main"), ("image_reference", "example.invalid/project:latest"),
    ("deployment_run_ref", "../other"), ("mounts", []),
])
def test_installation_rejects_unbound_or_ambiguous_identity(field: str, value: object) -> None:
    """身份格式、命名空间或可变 tag 不能被原 stdin 形式掩盖。

    参数:
        field（str）表示本项主动损坏的安装字段。
        value（object）表示对应错误形状或缺失事实的测试值。
    """
    invalid = _installation()
    invalid[field] = value
    with pytest.raises(ValueError):
        child._validate_installation(invalid)
    extra = _installation()
    extra["skip_image_verification"] = True
    with pytest.raises(ValueError, match="fields"):
        child._validate_installation(extra)


def test_original_stdin_run_must_equal_host_observed_container_label() -> None:
    """不得把同次原容器和单次 Secret 的身份套给另一外层评测运行引用。"""
    installation = child._validate_installation(_installation())
    original = {"run_ref": installation["evaluation_run_ref"], "purpose": "version_evaluation"}
    child._require_run_binding(original, installation)
    with pytest.raises(ValueError, match="original container label"):
        child._require_run_binding({**original, "run_ref": installation["deployment_run_ref"]}, installation)
    with pytest.raises(ValueError):
        child._require_run_binding({**original, "purpose": "calibration_collect"}, installation)


def test_process_stat_uses_real_kernel_field_positions_with_parentheses(tmp_path: Path) -> None:
    """comm 的空格和括号不能移动 parent/starttime 字段或使死亡进程被认作存活。

    参数:
        tmp_path（Path）表示 pytest 隔离目录，只承载明确模拟 proc 原字节。
    """
    fields = ["S", "123", *("0" for _ in range(17)), "456", "0"]
    (tmp_path / "stat").write_text("42 (name ) with spaces) " + " ".join(fields), encoding="ascii")
    assert child._process_stat(tmp_path) == (123, 456)
    fields[0] = "Z"
    (tmp_path / "stat").write_text("42 (name) " + " ".join(fields), encoding="ascii")
    with pytest.raises(ValueError, match="unavailable"):
        child._process_stat(tmp_path)


def test_identity_rechecks_every_call_and_never_revives_after_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """当前身份持续回读；一次实际回读失败后即使原事实恢复也不能继续。

    参数:
        monkeypatch（pytest.MonkeyPatch）表示仅替换 OS 观察边界的故障注入，不构造生产通过记录。
    """
    read_fd, write_fd = os.pipe()
    try:
        value = child._CurrentEvaluationExecutionIdentityV1(copy.deepcopy(_installation()), os.fstat(read_fd))
        calls: list[int] = []

        def observe() -> None:
            """模拟每次实际回读，并在第三次插入不可复活的 OS 故障。"""
            calls.append(1)
            if len(calls) == 3:
                raise OSError("synthetic inode replacement")

        monkeypatch.setattr(value, "_require_current", observe)
        for _ in range(2):
            assert asyncio.run(value.require_current_manifest_digest()) == "sha256:" + "a" * 64
        with pytest.raises(ValueError, match="unavailable"):
            asyncio.run(value.require_current_manifest_digest())
        with pytest.raises(ValueError, match="invalidated"):
            asyncio.run(value.require_current_manifest_digest())
        assert len(calls) == 3
    finally:
        os.close(read_fd)
        os.close(write_fd)


def test_immutable_assets_hash_once_and_in_place_change_invalidates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """安装字节只在输入建立时校验；同 inode 内容改写后恢复也不能继续旧执行。

    参数:
        tmp_path（Path）表示本项真实文件变更的隔离目录。
        monkeypatch（pytest.MonkeyPatch）表示替换宿主进程与安装证明边界，文件快照使用实际 OS。
    """
    installed = _installation()
    path = tmp_path / 'fixed-installation'
    path.write_bytes(b'original input')
    identity = child._CurrentEvaluationExecutionIdentityV1(copy.deepcopy(installed), os.fstat(0))
    monkeypatch.setattr(identity, '_asset_paths', lambda: ((path, False),))
    process = installed["process"]
    mountinfo = installed["mountinfo"]
    mounts = installed["mounts"]
    installed_files = installed["files"]
    assert isinstance(process, dict)
    assert isinstance(mountinfo, str)
    assert isinstance(mounts, list)
    assert isinstance(installed_files, dict)
    monkeypatch.setattr(child, '_capture_process', lambda _proc: process)
    monkeypatch.setattr(child, '_capture_mountinfo', lambda _proc: mountinfo)

    def mount_identity(_root: Path, target: str) -> dict[str, object]:
        """从已收窄安装夹具中返回目标挂载，保持生产函数的精确返回形状。"""
        for mount in mounts:
            assert isinstance(mount, dict)
            if mount.get("target") == target:
                return mount
        raise AssertionError(f"测试安装缺少挂载：{target}")

    monkeypatch.setattr(child, '_mount_identity', mount_identity)
    observed: list[str] = []

    def files(_root: Path, _proc: Path) -> dict[str, object]:
        """完整内容边界只计量其实际调用，不能将后续读取变成昂贵的重算。"""
        observed.append('files')
        return installed_files

    monkeypatch.setattr(child, '_capture_files', files)
    monkeypatch.setattr(child, '_require_original_image', lambda _value: observed.append('image'))
    identity._require_current()
    for _ in range(3):
        asyncio.run(identity.require_current_manifest_digest())
    assert observed == ['files', 'image']
    path.write_bytes(b'changed input with the same inode')
    with pytest.raises(ValueError, match='unavailable'):
        asyncio.run(identity.require_current_manifest_digest())
    path.write_bytes(b'original input')
    with pytest.raises(ValueError, match='invalidated'):
        asyncio.run(identity.require_current_manifest_digest())
    assert observed == ['files', 'image']


def test_mountinfo_only_rebases_the_current_unified_cgroup_root(tmp_path: Path) -> None:
    """实际 namespace 视图差异只允许其本 cgroup 根；不忽略其他挂载权限、来源或挂载点。

    参数:
        tmp_path（Path）表示存放本次明确模拟内核原字节的隔离目录。
    """
    original_root = "/system.slice/docker-" + "a" * 64 + ".scope"
    prefix = "41 20 0:1 / / ro - overlay overlay rw\n"
    suffix = "43 41 0:3 /fixed /input ro - ext4 /dev/vda3 rw\n"
    cgroup = f"42 41 0:2 {original_root} /sys/fs/cgroup ro - cgroup2 cgroup rw,nsdelegate\n"
    (tmp_path / "cgroup").write_text("0::" + original_root + "\n", encoding="ascii", newline="\n")
    (tmp_path / "mountinfo").write_text(prefix + cgroup + suffix, encoding="ascii", newline="\n")
    normalized = prefix + cgroup.replace(original_root, "/") + suffix
    assert child._capture_mountinfo(tmp_path) == normalized
    (tmp_path / "cgroup").write_text("0::/\n", encoding="ascii", newline="\n")
    with pytest.raises(ValueError, match="does not belong"):
        child._capture_mountinfo(tmp_path)
    (tmp_path / "mountinfo").write_text(normalized, encoding="ascii", newline="\n")
    assert child._capture_mountinfo(tmp_path) == normalized
    (tmp_path / "mountinfo").write_text(normalized.replace("/input ro", "/input rw"), encoding="ascii", newline="\n")
    assert child._capture_mountinfo(tmp_path) != normalized


@pytest.mark.parametrize("purpose", tuple(Purpose))
def test_source_identity_flows_from_producer_to_child_verifier(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, purpose: Purpose,
) -> None:
    """宿主探针、运行镜像和子进程均需绑定同一提交。"""
    repository_root = Path(__file__).resolve().parents[4]
    candidate_bytes = (repository_root / "docs/knowledge_base/contract/candidate-lock.json").read_bytes()
    document = json.loads(candidate_bytes)
    commit = "a" * 40
    baseline = KnowledgeContractBaselineV1(
        document["document_version"],
        "sha256:" + hashlib.sha256(candidate_bytes).hexdigest(),
        "sha256:" + "c" * 64,
    )

    probe_buffer = io.BytesIO()
    with zipfile.ZipFile(probe_buffer, "w", compression=zipfile.ZIP_STORED) as archive:
        archive.writestr(
            "knowledge_base/adapters/governance/_binding_probe_build_identity.py",
            f'SOURCE_COMMIT = "{commit}"\n',
        )
        archive.writestr(
            "__main__.py",
            "from knowledge_base.adapters.governance.binding_probe import main\nmain()\n",
        )
    probe_bytes = probe_buffer.getvalue()
    probe_digest = "sha256:" + hashlib.sha256(probe_bytes).hexdigest()

    binding_id = "knowledge-project-service-image-digest"
    selected = _resolve_procedure_v1(document, f"bind:{binding_id}:v1")
    config_digest = "sha256:" + "f" * 64
    manifest_bytes = json.dumps({"config": {"digest": config_digest}}, separators=(",", ":")).encode()
    manifest_digest = "sha256:" + hashlib.sha256(manifest_bytes).hexdigest()
    evidence: dict[str, object] = dict.fromkeys(selected.required_evidence_fields, "sha256:" + "e" * 64)
    evidence["source_commit"] = commit
    evidence["final_linux_amd64_manifest_digest"] = manifest_digest
    build_inputs = selected.binding["build_inputs"]
    assert isinstance(build_inputs, dict)
    base_image = build_inputs["base_image"]
    assert isinstance(base_image, dict)
    evidence["base_image_linux_amd64_manifest_digest"] = base_image["linux_amd64_manifest_digest"]
    runner = binding_runner_identity_v1(source_commit=commit, provider_entrypoint_sha256=probe_digest)
    record_bytes = canonical_json_bytes_v1(_build_validation_record_v1(
        selected=selected,
        baseline=baseline,
        evidence=evidence,
        runner_artifact_digest=runner,
        provider_entrypoint_sha256=probe_digest,
        checked_at=datetime(2026, 1, 1, tzinfo=UTC),
    ))

    expected_targets = set(evaluation_read_only_targets_v1(document, purpose))
    policies = document["fixed_policies"]
    assert isinstance(policies, dict)
    evaluation_policy = policies["version_evaluation"]
    secret_policy = policies["secret_files"]
    assert isinstance(evaluation_policy, dict) and isinstance(secret_policy, dict)
    execution = evaluation_policy["execution"]
    secrets = secret_policy["entries"]
    assert isinstance(execution, dict) and isinstance(secrets, dict)
    task_profile = evaluation_task_profile_v1(document, purpose)
    assert isinstance(task_profile["read_write_mounts"], list)
    assert isinstance(task_profile["file_secret_ids"], list)
    expected_targets.update(task_profile["read_write_mounts"])
    expected_targets.update(secrets[key]["container_path"] for key in task_profile["file_secret_ids"])
    targets = tuple(sorted(expected_targets))
    writable_targets = set(task_profile["read_write_mounts"])
    spec = replace(
        _spec(),
        image_reference=f"example.invalid/project@{manifest_digest}",
        network_plan=DockerNetworkPlanV1.none_v1(),
        labels={"outbox_ref": "019f0000-0000-7000-8000-000000000002", EVALUATION_PURPOSE_LABEL_V1: purpose.value},
        managed_label_fields=frozenset({"outbox_ref", EVALUATION_PURPOSE_LABEL_V1}),
        mounts=tuple(
            DockerBindMountV1(tmp_path / f"source-{index}", target, target in writable_targets)
            for index, target in enumerate(targets)
        ),
    )
    image_proof = VerifiedRuntimeBindingRecordV1(
        binding_id=binding_id,
        record_digest="sha256:" + "9" * 64,
        evidence={
            "source_commit": commit,
            "final_linux_amd64_manifest_digest": manifest_digest,
        },
    )

    def read_installed_file(path: Path, **options: object) -> tuple[bytes, SimpleNamespace]:
        """供应实际候选与双来源 probe 字节；文件读取器仍区分固定安装路径。"""
        if path == backend_binding_files._CANDIDATE:
            assert options == {"mode": 0o444, "maximum": 1_048_576}
            return candidate_bytes, SimpleNamespace(st_dev=1, st_ino=2)
        if path == backend_binding_files._PROBE:
            assert options == {"mode": 0o750, "maximum": 16_777_216, "acl_access": 4}
            return probe_bytes, SimpleNamespace(st_dev=1, st_ino=2)
        raise AssertionError(f"unexpected installation input: {path}")

    def read_image_record(path: Path, **options: object) -> tuple[bytes, SimpleNamespace]:
        """提供已规范编码的 image proof，保留 consumer 的固定路径与 ACL 参数。"""
        assert path == child._BINDING_RECORD_ROOT / (binding_id + ".json")
        assert options == {"mode": 0o440, "maximum": 65_536, "acl_access": 4}
        return record_bytes, SimpleNamespace(st_dev=1, st_ino=2)

    manifest_path = Path(KNOWLEDGE_STATE_ROOT_PATH) / "oci/project-service/blobs/sha256" / manifest_digest[7:]

    def read_original(_paths: object, logical: Path, _maximum: int) -> bytes:
        if logical == Path(KNOWLEDGE_CANDIDATE_LOCK_PATH):
            return candidate_bytes
        if logical == manifest_path:
            return manifest_bytes
        raise AssertionError(f"unexpected host installation input: {logical}")

    row: dict[str, object] = {
        "Id": "c" * 64,
        "Config": {"OpenStdin": True, "Tty": False, "StdinOnce": True},
        "HostConfig": {
            "PidMode": "", "IpcMode": "private", "CgroupnsMode": "private",
            "UTSMode": "", "UsernsMode": "",
        },
        "Image": config_digest,
        "Path": child.EVALUATION_ENTRYPOINT_V1[0],
        "Args": list(child.EVALUATION_ENTRYPOINT_V1[1:]),
        "Mounts": [],
        "RestartCount": 0,
        "State": {"Status": "running", "Running": True, "Pid": 7000},
        "NetworkSettings": {"Networks": {"none": {"IPAddress": "", "IPAMConfig": None}}},
    }
    process = {"pid": "7001", "parent_pid": "1", "starttime_ticks": "11"}
    mount_ids = {
        target: {"target": target, "device": "1", "inode": str(index), "mode": "292", "uid": "0", "gid": "0"}
        for index, target in enumerate(targets, start=1)
    }
    captured_files = {
        name: {
            "sha256": baseline.candidate_lock_digest
            if name == str(KNOWLEDGE_CANDIDATE_LOCK_PATH)
            else baseline.version_manifest_digest,
        }
        for name, _maximum in child._FIXED_FILES
    }

    class FixedImageRecordVerifier:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            pass

        def verify(self, *_args: object, **_kwargs: object) -> VerifiedRuntimeBindingRecordV1:
            return image_proof

    def inspect(_executor: object, _guard: object, *arguments: str) -> dict[str, object]:
        return {"Id": config_digest} if arguments[0] == "image" else row

    original_read_text = Path.read_text

    def read_text(
        path: Path,
        encoding: str | None = None,
        errors: str | None = None,
    ) -> str:
        if path.as_posix() == "/proc/7000/task/7000/children":
            return "7001\n"
        return original_read_text(path, encoding=encoding, errors=errors)

    monkeypatch.setattr(backend_binding_files, "read_backend_binding_file_v1", read_installed_file)
    monkeypatch.setattr(backend_binding_files, "read_application_reader_uid_v1", lambda **_kwargs: 10001)
    monkeypatch.setattr(child, "read_backend_binding_file_v1", read_image_record)
    monkeypatch.setattr(KnowledgeContractBaselineResolverV1, "resolve", lambda _self: baseline)
    monkeypatch.setattr(host, "os", SimpleNamespace(name="posix", getuid=lambda: 0))
    monkeypatch.setattr(host, "_read_original", read_original)
    monkeypatch.setattr(host, "_require_spec", lambda *_args: None)
    monkeypatch.setattr(PosixBoundedDockerExecutorV1, "verify_created", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        host,
        "CandidateLockedLauncherProofsV1",
        lambda **_kwargs: SimpleNamespace(prove_project_image=lambda *_: None),
    )
    monkeypatch.setattr(host, "RootRuntimeBindingRecordVerifierV1", FixedImageRecordVerifier)
    monkeypatch.setattr(host, "_inspect", inspect)
    monkeypatch.setattr(host, "verify_local_linux_amd64_image_v1", lambda *_args: None)
    monkeypatch.setattr(time, "clock_gettime_ns", lambda *_args: 0, raising=False)
    monkeypatch.setattr(time, "CLOCK_BOOTTIME", 7, raising=False)
    monkeypatch.setattr(host, "_status", lambda _proc: {"NSpid": ("1",)})
    monkeypatch.setattr(Path, "read_text", read_text)
    monkeypatch.setattr(host, "_read_kernel", lambda *_args, **_kwargs: b"0 0x0 0x0")
    monkeypatch.setattr(host, "_capture_process", lambda _proc: process)
    monkeypatch.setattr(host, "_capture_mountinfo", lambda _proc: "fixed test mountinfo")
    monkeypatch.setattr(host, "_mount_identity", lambda _root, target: mount_ids[target])
    monkeypatch.setattr(host, "_capture_files", lambda _root, _proc: captured_files)

    executor = PosixBoundedDockerExecutorV1(docker_binary=Path("/usr/bin/docker"))
    prepared = host.prepare_evaluation_container_identity_v1(
        executor,
        spec,
        "c" * 64,
        PRODUCTION_DEPLOYMENT_PATHS_V1,
        DockerExecutionGuardV1(10**12, (0,)),
    )
    installation = prepared.execution_installation()

    assert prepared._source_commit == commit
    assert installation["source_commit"] == commit
    child._require_original_image(installation)
    with pytest.raises(ValueError, match="original image source"):
        child._require_original_image({**installation, "source_commit": "b" * 40})

    if purpose is not Purpose.VERSION_EVALUATION:
        assert isinstance(installation["mounts"], list)
        for target in ("/etc/lyraflock-kb/task-model-provider.json", "/run/secrets/application_evaluation_postgres"):
            with pytest.raises(ValueError, match="mount facts incomplete"):
                child._require_original_image({**installation,
                    "mounts": sorted([*installation["mounts"], {"target": target}], key=lambda row: row["target"])})


@pytest.mark.parametrize("purpose", tuple(Purpose))
def test_evaluation_capabilities_follow_bound_purpose(purpose: Purpose) -> None:
    """真实候选派生的校准输入不取得应用数据库或生成模型的配置、凭据与网络。"""
    repository = Path(__file__).resolve().parents[4]
    document = json.loads((repository / "docs/knowledge_base/contract/candidate-lock.json").read_bytes())
    profile = evaluation_task_profile_v1(document, purpose)
    configured = evaluation_installed_configuration_v1(document, PRODUCTION_DEPLOYMENT_PATHS_V1, purpose)
    version = purpose is Purpose.VERSION_EVALUATION
    assert isinstance(profile["file_secret_ids"], list)
    assert isinstance(configured["read_only_sources"], dict)
    assert isinstance(configured["network_addresses"], list)
    assert ("application_evaluation_postgres" in profile["file_secret_ids"]) is version
    assert ("task_model_provider_credential" in profile["file_secret_ids"]) is version
    assert ("/etc/lyraflock-kb/task-model-provider.json" in configured["read_only_sources"]) is version
    assert ("/etc/lyraflock-model-gateway/resource-locks" in configured["read_only_sources"]) is version
    assert any(item.startswith("ai_backend:") for item in configured["network_addresses"]) is version
