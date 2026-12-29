"""核对本节点的知识实例归属，串行准备属于同一代次的部署资源。"""

import os
import re
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from agent_contracts.foundation.strict_json import loads_strict_json
from agent_contracts.knowledge.primitives import canonical_json_bytes_v1, require_uuidv7_v1
from deploy.knowledge_base import KnowledgeInstallationError
from deploy.knowledge_base.install_support import ensure_directory, write_install_file
from host_filesystem.trusted_posix_path import (
    ApprovedIsolatedRootV1,
    open_approved_isolated_root_v1,
    open_trusted_root_parent_v1,
    read_trusted_root_regular_at_v1,
)


@contextmanager
def knowledge_run(
    root: Path, *, instance: str, run_ref: str, enroll: bool = False, read_only: bool = False,
) -> Iterator[tuple[Path, ApprovedIsolatedRootV1]]:
    """持有实例目录锁，并以 root 签发的归属记录解析运行根。首次安装只接收空目录。"""
    import fcntl

    require_uuidv7_v1(run_ref, field_name="run_ref")
    if not re.fullmatch(r"[a-z][a-z0-9-]{0,39}", instance) or enroll and read_only:
        raise KnowledgeInstallationError("knowledge_instance_registration_invalid")
    owner = {"instance": instance, "run_ref": run_ref}
    if enroll and not root.exists():
        ensure_directory(root, mode=0o700)
    with open_approved_isolated_root_v1(root) as approved:
        directory, leaf = approved.directory, "instance.json"
        fcntl.flock(directory.descriptor, fcntl.LOCK_SH if read_only else fcntl.LOCK_EX)
        if enroll and not os.listdir(directory.descriptor):
            write_install_file(root / leaf, canonical_json_bytes_v1(owner))
        raw = read_trusted_root_regular_at_v1(directory, leaf, mode=0o444, maximum_bytes=2048)
        if loads_strict_json(raw.decode("utf-8")) != owner:
            raise KnowledgeInstallationError("knowledge_instance_owner_conflict")
        if not read_only:
            ensure_directory(root / "runs", mode=0o700)
        run = root / "runs" / run_ref
        if enroll:
            ensure_directory(run, mode=0o700)
        with open_trusted_root_parent_v1(run / leaf, approved_root=approved):
            yield run, approved
