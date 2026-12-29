"""工作台上传发布接收端。单次进程只读取上传域，只在本实例的导入箱发布已封存资料。"""

import asyncio
import json
from pathlib import Path

from agent_contracts.deployment.application_data import ApplicationDataLayout
from agent_contracts.deployment.runtime_layout import (
    KNOWLEDGE_INBOX_ROOT_PATH,
    OPERATION_LOCK_RUNTIME_TARGET,
    RUNTIME_UID,
)
from agent_contracts.knowledge.primitives import require_uuidv7_v1
from app.composition.workbench.oci_configuration import OciWorkbenchConfiguration
from app.filesystem.runtime_volume_locks import OperationLockMode, hold_bound_operation_lock
from app.infrastructure.postgres import PostgresDatabase, load_postgres_profile
from business_workbench.uploads import UploadStore
from knowledge_base.domain.build.build_broker import IMPORT_BUILD_WORKER_GID_V1
from lyraflock_server.import_publication import import_preparation_deadline, prepare_import_directory
from lyraflock_server.oci.unix_http import PortRequest, read_json, serve_port
from lyraflock_server.runtime_storage import require_database_binding

READER_PROFILE = Path("/run/secrets/upload_reader")


async def _prepare(upload_ref: str) -> str:
    config = OciWorkbenchConfiguration.load()
    root = ApplicationDataLayout.from_root(config.data_root).upload_root
    database = PostgresDatabase(load_postgres_profile(READER_PROFILE))
    require_database_binding(database, config, "wb_upload", read_only=True)
    async with database:
        store = UploadStore(root, database)
        await store.astart()
        lease = await store.read_publication(upload_ref)
        return await prepare_import_directory(
            staging_root=root, inbox_root=Path(KNOWLEDGE_INBOX_ROOT_PATH), upload_ref=upload_ref,
            upload_owner_uid=RUNTIME_UID, import_group_gid=IMPORT_BUILD_WORKER_GID_V1,
            manifest_bytes=lease.manifest_bytes, finalize=lambda: store.finalize_publication(lease),
        )


class _PrepareRequest(PortRequest):
    def do_POST(self) -> None:
        if self.path != "/prepare":
            self.send_error(404)
            return
        try:
            body = read_json(self, maximum=128)
            if not isinstance(body, dict) or set(body) != {"upload_ref"}:
                raise ValueError("workbench_import_request_invalid")
            upload_ref = require_uuidv7_v1(body["upload_ref"], field_name="upload_ref")
        except (ValueError, TypeError):
            self.send_error(400)
            return
        try:
            with import_preparation_deadline(), hold_bound_operation_lock(
                Path(OPERATION_LOCK_RUNTIME_TARGET), mode=OperationLockMode.SHARED_RUNTIME, expected_effective_uid=0,
            ):
                result = json.dumps(asyncio.run(_prepare(upload_ref))).encode("ascii")
        except Exception as error:
            from agent_contracts.observability.failure_location import write_failure_location_v1

            write_failure_location_v1(error)
            self.send_error(503)
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(result)))
        self.end_headers()
        self.wfile.write(result)


def main() -> int:
    return serve_port("imports", _PrepareRequest, owner_uid=0)


if __name__ == "__main__":
    raise SystemExit(main())
