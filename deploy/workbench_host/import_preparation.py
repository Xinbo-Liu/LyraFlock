"""从原生安装清单确定上传目录、导入组和读取角色，在单次进程中交接资料。"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

from lyraflock_server.import_publication import import_preparation_deadline, prepare_import_directory


def prepare_main(*, installation_file: Path) -> int:
    """root 准备入口只读取固定安装配置，并以文件所有者证明上传所属服务。"""
    if sys.platform != "linux" or os.geteuid() != 0 or len(sys.argv) != 2:
        return 2

    from agent_contracts.deployment.application_data import ApplicationDataLayout
    from agent_contracts.deployment.runtime_layout import KNOWLEDGE_CANDIDATE_LOCK_PATH
    from agent_contracts.foundation.strict_json import loads_strict_json
    from app.composition.workbench.installation import knowledge_host, load_bound_installation
    from host_filesystem.trusted_posix_path import read_trusted_root_regular_v1
    from knowledge_base.adapters.execution.deployment_paths import bind_isolated_deployment_paths_v1
    from lyraflock_server.native.application_database import open_upload_store
    from lyraflock_server.native.runtime_lease import workbench_writer_lease

    try:
        installation = load_bound_installation(installation_file)
        resources = installation.application_instance_resources
        with (
            import_preparation_deadline(),
            workbench_writer_lease(installation_file, account_gid=resources.backend_gid),
            bind_isolated_deployment_paths_v1(**knowledge_host(installation)) as paths,
        ):
            group = loads_strict_json(read_trusted_root_regular_v1(
                paths.host_path(Path(KNOWLEDGE_CANDIDATE_LOCK_PATH)), mode=0o444, maximum_bytes=4 * 1024 * 1024,
                approved_root=paths.approved_root,
            ).decode("utf-8"))
            for field in ("fixed_policies", "deployment", "services", "kb-import-build-worker", "gid"):
                if not isinstance(group, dict) or field not in group:
                    raise ValueError("import worker group unavailable")
                group = group[field]
            if type(group) is not int or not 1 <= group <= 65535:
                raise ValueError("import worker group invalid")
            staging_root = ApplicationDataLayout.from_root(installation.data_root).upload_root
            async def publish() -> str:
                async with open_upload_store(installation, read_only=True) as store:
                    lease = await store.read_publication(sys.argv[1])
                    return await prepare_import_directory(
                        staging_root=staging_root,
                        inbox_root=installation.knowledge_inbox_root,
                        upload_ref=sys.argv[1],
                        upload_owner_uid=resources.backend_uid,
                        import_group_gid=group,
                        manifest_bytes=lease.manifest_bytes,
                        finalize=lambda: store.finalize_publication(lease),
                    )
            digest = asyncio.run(publish())
    except (OSError, ValueError, RuntimeError, TypeError, KeyError):
        print("upload_handoff_unavailable", file=sys.stderr)
        return 1
    print(digest)
    return 0
