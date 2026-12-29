"""从固定 root 只读文件稳定读取 SFTP 部署身份；不读取业务参数或环境地址。"""

from __future__ import annotations

import os
import stat
from contextlib import ExitStack
from pathlib import Path

from agent_contracts.deployment.runtime_layout import KNOWLEDGE_SFTP_BINDING_PATH
from agent_contracts.knowledge.primitives import decode_canonical_json_object_v1
from host_filesystem.file_identity import same_file_snapshot_v1
from host_filesystem.trusted_posix_path import open_trusted_root_parent_v1
from knowledge_base.adapters.execution.deployment_paths import PRODUCTION_DEPLOYMENT_PATHS_V1, DeploymentPathsV1
from knowledge_base.domain.governance.sftp_binding import KnowledgeSftpBindingV1

_PATH = Path(KNOWLEDGE_SFTP_BINDING_PATH)


def read_knowledge_sftp_binding_v1(
    *,
    deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
) -> KnowledgeSftpBindingV1:
    """在部署能力有效期间读回单链、root 属主、0444 的固定小文件。

    参数:
        deployment_paths（DeploymentPathsV1）表示仍持稳定根句柄的正式或隔离部署能力。

    返回:
        KnowledgeSftpBindingV1: 与当前部署环境和原账户、仓库一致的固定身份。
    """
    with ExitStack() as resources:
        if deployment_paths.approved_root is None:
            trusted, leaf = resources.enter_context(open_trusted_root_parent_v1(_PATH))
            parent = trusted.descriptor
        else:
            parent, leaf = resources.enter_context(deployment_paths.open_host_parent(_PATH))
        descriptor = os.open(leaf, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=parent)
        resources.callback(os.close, descriptor)
        before = os.fstat(descriptor)
        if (
            not stat.S_ISREG(before.st_mode)
            or stat.S_IMODE(before.st_mode) != 0o444
            or (before.st_uid, before.st_gid, before.st_nlink) != (0, 0, 1)
            or not 0 < before.st_size <= 16_384
        ):
            raise ValueError("sftp_binding_file_identity_invalid")
        raw = os.read(descriptor, before.st_size + 1)
        if (
            len(raw) != before.st_size
            or not same_file_snapshot_v1(before, os.fstat(descriptor))
            or not os.path.samestat(before, os.stat(leaf, dir_fd=parent, follow_symlinks=False))
        ):
            raise ValueError("sftp_binding_file_changed")
        binding = KnowledgeSftpBindingV1.from_object(decode_canonical_json_object_v1(raw, field_name="sftp binding"))
        expected = deployment_paths.service_endpoints.network_plan
        if binding.network_plan != expected:
            raise ValueError("sftp_binding_deployment_mismatch")
        deployment_paths.require_unchanged()
        return binding


__all__ = ["read_knowledge_sftp_binding_v1"]
