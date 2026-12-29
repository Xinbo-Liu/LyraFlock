"""从固定探针入口及实际导入依赖生成 root-owned `kb-binding-probe` 自包含安装制品。"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Final

from agent_contracts.deployment.knowledge_instance import KnowledgeInstanceResourcesV1
from agent_contracts.deployment.runtime_layout import HOST_PYTHON312_EXECUTABLE_PATH, KNOWLEDGE_BINDING_PROBE_PATH
from deploy.knowledge_base.host_python_archive import build_host_zipapp_archive_v1
from deploy.knowledge_base.kbctl_launch_artifact import (
    KbctlLaunchInstallArtifactV1,
    _frozen_deployment_main_v1,
    _host_zipapp_prefix_v1,
    _read_module_closure_v1,
    _read_postgres_baseline_members_v1,
    _wheel_source_reader_v1,
)
from scripts.common.candidate_wheel import CandidateWheel

BINDING_PROBE_TARGET: Final[PurePosixPath] = KNOWLEDGE_BINDING_PROBE_PATH
_SOURCE_COMMIT: Final[re.Pattern[str]] = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_MAIN_SOURCE: Final[bytes] = (
    b'"""Execute the fixed knowledge-base binding provider."""\n'
    b"from knowledge_base.adapters.governance.binding_probe import main\n"
    b"raise SystemExit(main())\n"
)
_RUNTIME_MODULES: Final[tuple[str, ...]] = ("knowledge_base.adapters.governance.binding_probe",)
_BUILD_IDENTITY_MEMBER: Final[str] = "knowledge_base/adapters/governance/_binding_probe_build_identity.py"


@dataclass(frozen=True, slots=True)
class BindingProbeInstallArtifactV1:
    """待部署事务安装到唯一固定目标的 root probe 制品。"""

    content: bytes
    target: PurePosixPath = BINDING_PROBE_TARGET
    owner_uid: int = 0
    owner_gid: int = 0
    mode: int = 0o750
    instance_resources: KnowledgeInstanceResourcesV1 | None = None

    def __post_init__(self) -> None:
        """拒绝改写安装位置、owner、mode 或隔离 zipapp 格式。"""

        target = (self.instance_resources.host_path(BINDING_PROBE_TARGET)
                  if self.instance_resources else BINDING_PROBE_TARGET)
        interpreter = (self.instance_resources.host_path(HOST_PYTHON312_EXECUTABLE_PATH)
                       if self.instance_resources else HOST_PYTHON312_EXECUTABLE_PATH)
        if (
            self.target != target
            or self.owner_uid != 0
            or self.owner_gid != 0
            or self.mode != 0o750
            or not isinstance(self.content, bytes)
            or not self.content.startswith(_host_zipapp_prefix_v1(interpreter) + b"PK")
        ):
            raise ValueError("binding probe 安装制品无效")


def build_binding_probe_install_artifact_v1(
    repository_root: Path,
    *,
    source_commit: str,
    candidate_wheel: CandidateWheel,
    launcher: KbctlLaunchInstallArtifactV1,
    approved_test_root: PurePosixPath | None = None,
    run_ref: str | None = None,
    instance_resources: KnowledgeInstanceResourcesV1 | None = None,
) -> BindingProbeInstallArtifactV1:
    """消费同一 wheel 快照并绑定实际 launcher 字节，生成确定性隔离 zipapp。

    宿主、项目镜像和探针共享同一提交。实际镜像还须通过 manifest 和 OCI 内容核验。

    参数:
        repository_root（Path）表示必须通过稳定目录句柄读取的绝对 release 根。
        approved_test_root（PurePosixPath | None）表示仅写入离线制品的批准测试根；为空时构建生产固定路径入口。
        run_ref（str | None）必须与测试根同时指定，冻结唯一 UUIDv7 运行；运行参数不能覆盖。
        source_commit（str）表示写入探针构建身份的小写 40 或 64 位提交摘要。

    返回:
        BindingProbeInstallArtifactV1: 内容与固定安装目标、root owner 和权限绑定的 zipapp。
    """

    if not isinstance(source_commit, str) or _SOURCE_COMMIT.fullmatch(source_commit) is None:
        raise ValueError("source_commit 必须是小写 40/64 位提交身份")
    if candidate_wheel.source_commit != source_commit:
        raise ValueError("binding probe 与选定 wheel 提交身份不一致")
    read_source = _wheel_source_reader_v1(repository_root, candidate_wheel)
    sources = (
        *_read_postgres_baseline_members_v1(candidate_wheel),
        *_read_module_closure_v1(read_source, _RUNTIME_MODULES),
    )
    launcher_digest = "sha256:" + hashlib.sha256(launcher.content).hexdigest()
    return _assemble_binding_probe_install_artifact_v1(
        sources,
        source_commit=source_commit,
        launcher_digest=launcher_digest,
        approved_test_root=approved_test_root,
        run_ref=run_ref,
        instance_resources=instance_resources,
    )


def _assemble_binding_probe_install_artifact_v1(
    sources: Sequence[tuple[str, bytes]],
    *,
    source_commit: str,
    launcher_digest: str,
    approved_test_root: PurePosixPath | None = None,
    run_ref: str | None = None,
    instance_resources: KnowledgeInstanceResourcesV1 | None = None,
) -> BindingProbeInstallArtifactV1:
    """从已校验的构建身份与稳定成员装配确定性 probe，输入校验由公开 builder 完成。"""
    identity_source = (
        f'SOURCE_COMMIT = "{source_commit}"\n'
        f'EXPECTED_KBCTL_LAUNCH_SHA256 = "{launcher_digest}"\n'
    ).encode("ascii")
    main_source = _frozen_deployment_main_v1(
        _MAIN_SOURCE, approved_test_root=approved_test_root, run_ref=run_ref, instance_resources=instance_resources,
    )

    members = dict(sources)
    members[_BUILD_IDENTITY_MEMBER] = identity_source
    interpreter = (instance_resources.host_path(HOST_PYTHON312_EXECUTABLE_PATH)
                   if instance_resources else HOST_PYTHON312_EXECUTABLE_PATH)
    return BindingProbeInstallArtifactV1(
        content=_host_zipapp_prefix_v1(interpreter) + build_host_zipapp_archive_v1(main_source, members.items()),
        target=instance_resources.host_path(BINDING_PROBE_TARGET) if instance_resources else BINDING_PROBE_TARGET,
        instance_resources=instance_resources,
    )


__all__ = [
    "BINDING_PROBE_TARGET",
    "BindingProbeInstallArtifactV1",
    "build_binding_probe_install_artifact_v1",
]
