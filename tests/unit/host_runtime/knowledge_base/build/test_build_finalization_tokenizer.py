"""核对控制收尾分词器的完整调用绑定、固定只读挂载和同调用文件清理。"""

from __future__ import annotations

import json
import os
import shutil
import stat
import tempfile
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from agent_contracts.knowledge.primitives import KnowledgeContractError
from knowledge_base.adapters.execution import linux_launcher as launcher
from knowledge_base.adapters.execution.deployment_paths import bind_isolated_deployment_paths_v1
from knowledge_base.adapters.governance.binding_record_verifier import RootRuntimeBindingRecordVerifierV1
from knowledge_base.adapters.query.tokenizer_runtime_binding import (
    control_tokenizer_runtime_binding_bytes_v1,
    parse_control_tokenizer_runtime_binding_v1,
    tokenizer_binding_from_candidate_v1,
)
from knowledge_base.application.control.local_launcher import build_local_command_plan_v1
from knowledge_base.domain.execution.local_launcher import (
    LauncherContextV1,
    LocalCommandFamilyV1,
    LocalCommandPlanV1,
    LocalLauncherFailure,
    OneShotTaskInputV1,
    maximum_one_shot_task_input_size_v1,
)
from knowledge_base.domain.foundation.content import TokenizerRuntimeBindingV1
from knowledge_base.ports.local_launcher import KbctlContainerSpecV1
from tests.repository_test_support import REPOSITORY_ROOT
from tests.unit.deployment._instance_test_support import WORKBENCH_RESOURCES


def _ref(value: int) -> str:
    """返回本文件隔离测试使用的规范 UUIDv7。"""
    return f"01940000-0000-7000-8000-{value:012x}"


def _context() -> LauncherContextV1:
    """构造不授予实际命令权限的序列化和文件生命周期夹具。"""
    now = datetime(2026, 9, 8, tzinfo=UTC)
    return LauncherContextV1(
        invocation_ref=_ref(1),
        caller_uid=0,
        command_family=_plan().command_family,
        invocation_digest=_plan().invocation_digest,
        request_digest=None,
        candidate_lock_digest="sha256:" + "b" * 64,
        version_manifest_digest="sha256:" + "c" * 64,
        launcher_binding_record_digest="sha256:" + "d" * 64,
        image_build_verification_record_digest="sha256:" + "e" * 64,
        image_manifest_digest="sha256:" + "f" * 64,
        database_migration_binding_digest=None,
        created_at=now,
        expires_at=now + timedelta(seconds=30),
    )


def _plan() -> LocalCommandPlanV1:
    """使用真实命令解析确定构建命令族，避免夹具重复旧分类而掩盖运行断链。"""
    return build_local_command_plan_v1(("internal", "process-knowledge-version-build", "--operation-ref", _ref(4)))


def _binding() -> TokenizerRuntimeBindingV1:
    """解析实际候选中的唯一模型映射，不把夹具当成已通过运行门禁。"""
    path = REPOSITORY_ROOT / "docs/knowledge_base/contract/candidate-lock.json"
    return tokenizer_binding_from_candidate_v1(json.loads(path.read_text(encoding="utf-8")))


def test_control_tokenizer_binding_covers_complete_invocation() -> None:
    """相同模型不能移植到 caller、调用或镜像证明不同的上下文。"""
    context, binding = _context(), _binding()
    raw = control_tokenizer_runtime_binding_bytes_v1(binding, context=context)
    assert parse_control_tokenizer_runtime_binding_v1(raw, context=context) == binding
    for changed in (
        replace(context, invocation_ref=_ref(2)),
        replace(context, caller_uid=10034),
        replace(context, launcher_binding_record_digest="sha256:" + "1" * 64),
        replace(context, command_family=LocalCommandFamilyV1.INTERNAL_MAINTENANCE),
    ):
        with pytest.raises(KnowledgeContractError):
            parse_control_tokenizer_runtime_binding_v1(raw, context=changed)


def test_task_input_size_bound_uses_actual_uint64_wire_encoding() -> None:
    """最长合法整数及完整宿主一次性任务输入 JSON必须与预提交长度上界相等。"""
    payload = {"declaration": "x" * 1024}
    task = OneShotTaskInputV1(
        outbox_ref=_ref(3),
        operation_ref=_ref(4),
        attempt_count=(1 << 32) - 1,
        task_code="kb-qdrant-control-once",
        candidate_lock_digest="sha256:" + "a" * 64,
        version_manifest_digest="sha256:" + "b" * 64,
        database_claimed_at=datetime(2026, 9, 8, tzinfo=UTC),
        host_boot_id="12345678-1234-4234-8234-123456789abc",
        preclaim_boottime_ns=(1 << 64) - 1_000_000_001,
        profile_deadline_boottime_ns=(1 << 64) - 1,
        task_input=payload,
    )
    assert len(task.canonical_bytes) == maximum_one_shot_task_input_size_v1(
        task_code=task.task_code,
        task_input=payload,
    )


@pytest.mark.skipif(
    os.name != "posix" or getattr(os, "geteuid", lambda: -1)() != 0, reason="Linux root stable FD ownership test"
)
@pytest.mark.requires_root
def test_control_tokenizer_files_mounts_and_cleanup(monkeypatch: pytest.MonkeyPatch) -> None:
    """真实文件生命周期和单文件换绑拒绝；挂载类型探测用受管测试目录替身。

    参数:
        monkeypatch（pytest.MonkeyPatch）表示仅替换外部 tmpfs 类型探测的测试注入。
    """
    approved = Path(tempfile.mkdtemp(prefix="lyraflock-kb-control-tokenizer-", dir="/tmp"))
    try:
        run = approved / "runs" / _ref(9)
        run.mkdir(parents=True, mode=0o700)
        with bind_isolated_deployment_paths_v1(
            approved_test_root=approved, run_ref=_ref(9),
            instance_resources=WORKBENCH_RESOURCES,
        ) as paths:
            roots = ("/run/lyraflock-kb/kbctl-request", "/run/lyraflock-kb/kbctl-context", "/run/lyraflock-kb/secrets")
            for raw in roots:
                paths.host_path(Path(raw)).mkdir(parents=True, mode=0o700, exist_ok=True)
            secret_root = paths.host_path(Path("/etc/lyraflock-kb/secrets"))
            secret_root.mkdir(parents=True, mode=0o700)
            secret = secret_root / "postgres_control_service_credentials"
            secret.write_bytes(b"fixture only; never used to connect")
            secret.chmod(0o400)
            baseline = paths.host_path(Path("/run/lyraflock-kb/version-baseline.json"))
            baseline.write_bytes(b"fixture baseline; no proof claim")
            baseline.chmod(0o444)
            binding, context = _binding(), _context()
            model = paths.host_path(
                Path("/data/lyraflock-kb/models") / binding.identity.component_id / binding.identity.revision
            )
            model.mkdir(parents=True, mode=0o755)
            canonical = paths.host_path(Path("/srv/lyraflock-kb/canonical"))
            canonical.mkdir(parents=True, mode=0o755)
            monkeypatch.setattr(
                launcher,
                "require_root_tmpfs_directory_v1",
                lambda path: launcher._require_exact_directory(path, owner_uid=0, owner_gid=0, mode=0o700),
            )
            runtime = launcher.PosixDockerLauncherRuntimeV1(
                binding_verifier=RootRuntimeBindingRecordVerifierV1({}),
                deployment_paths=paths,
                build_tokenizer_resolver=lambda _baseline: binding,
            )
            plan = _plan()
            arguments = plan.arguments
            workspace = runtime.stage_workspace(
                plan=plan, context=context, secret_id="postgres_control_service_credentials"
            )
            try:
                identity = workspace.build_tokenizer_file.stat()
                assert (identity.st_uid, identity.st_gid, stat.S_IMODE(identity.st_mode), identity.st_nlink) == (
                    10031,
                    10100,
                    0o440,
                    1,
                )
                assert (
                    parse_control_tokenizer_runtime_binding_v1(
                        workspace.build_tokenizer_file.read_bytes(),
                        context=context,
                    )
                    == binding
                )
                network, address = paths.service_endpoints.control_container_network_address
                spec = KbctlContainerSpecV1(
                    invocation_ref=context.invocation_ref,
                    image_reference="lyraflock-kb/project@" + context.image_manifest_digest,
                    image_manifest_digest=context.image_manifest_digest,
                    plan=build_local_command_plan_v1(arguments),
                    workspace=workspace,
                    container_name="lyraflock-kb-kbctl-" + context.invocation_ref.replace("-", ""),
                    network_name=network,
                    network_address=address,
                    broker_socket=None,
                    canonical_evidence_read_only=True,
                )
                docker = launcher._kbctl_docker_container_spec_v1(spec, deployment_paths=paths)
                mounts = {mount.target: mount for mount in docker.mounts}
                assert mounts[binding.container_root].source == model
                assert mounts[binding.container_root].writable is False
                assert (
                    mounts["/run/lyraflock-kb/build-finalization-tokenizer.json"].source
                    == workspace.build_tokenizer_file
                )
                changed = control_tokenizer_runtime_binding_bytes_v1(
                    binding, context=replace(context, caller_uid=10034)
                )
                workspace.build_tokenizer_file.write_bytes(changed)
                with pytest.raises((KnowledgeContractError, LocalLauncherFailure)):
                    launcher._kbctl_docker_container_spec_v1(spec, deployment_paths=paths)
            finally:
                runtime.cleanup_workspace(workspace)
            assert not workspace.context_file.parent.exists()
            assert not workspace.secret_file.parent.exists()
            assert model.is_dir()
    finally:
        shutil.rmtree(approved)
