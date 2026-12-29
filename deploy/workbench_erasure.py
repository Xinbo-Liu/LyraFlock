"""从工作台的真实数据库登记和 Compose 实例发布永久删除所需的应用绑定。"""

from __future__ import annotations

import hashlib
import stat
from collections.abc import Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from agent_contracts.deployment.application_data import ApplicationDataLayout
from agent_contracts.deployment.container_application import (
    WorkbenchContainerBindingV1,
    application_container_configuration_digest_v1,
)
from agent_contracts.deployment.knowledge_instance import KnowledgeInstanceResourcesV1
from agent_contracts.deployment.postgres_maintenance import (
    ApplicationPostgresMaintenanceConfigurationV1,
    WorkbenchMaintenanceResourcesV1,
)
from agent_contracts.deployment.runtime_layout import (
    KNOWLEDGE_APPLICATION_BINDING_PATH,
    KNOWLEDGE_BINDING_RECORD_ROOT_PATH,
    RUNTIME_GID,
    RUNTIME_UID,
    STORAGE_UPLOAD_CLEANUP_LOCK_NAME,
    WORKBENCH_OCI_EXECUTION_INSTANCE,
    WORKBENCH_OCI_MAINTENANCE_RESOURCES,
)
from agent_contracts.deployment.storage.generation import (
    STORAGE_GENERATION_STATE_FILE_NAME,
    STORAGE_GENERATION_STATE_MAX_BYTES,
)
from agent_contracts.foundation.strict_json import loads_strict_json
from agent_contracts.knowledge.primitives import decode_canonical_json_object_v1
from deploy.application_postgres import application_postgres_binding_path, load_application_postgres_binding
from deploy.control_plane.local_io import atomic_write
from deploy.knowledge_base.install_support import ensure_directory, write_install_file
from host_filesystem.durability import fsync_directory
from host_filesystem.trusted_posix_path import read_trusted_root_regular_v1
from knowledge_base.adapters.execution.deployment_paths import DeploymentPathsV1, bind_isolated_deployment_paths_v1
from knowledge_base.adapters.governance.application_binding import open_application_runtime_binding_v1
from knowledge_base.adapters.governance.application_lifecycle import verify_application_container_inspection
from knowledge_base.adapters.governance.application_transition import hold_application_transition_v1
from scripts.operations.storage_generation.cli import load_generation_binding


def _digest(raw: bytes) -> str:
    return "sha256:" + hashlib.sha256(raw).hexdigest()


@contextmanager
def _installed_paths(run: Path, owner: tuple[str, str], record: Path) -> Iterator[DeploymentPathsV1]:
    if not record.is_relative_to(run) or record.name != "query-deployment-identity.json":
        raise ValueError("workbench_maintenance_identity_record_invalid")
    raw = read_trusted_root_regular_v1(record, mode=0o440, maximum_bytes=65536)
    identity = decode_canonical_json_object_v1(raw, field_name="query installation")["deployment_identity"]
    if not isinstance(identity, Mapping):
        raise ValueError("workbench_maintenance_owner_mismatch")
    resources = KnowledgeInstanceResourcesV1.from_object(identity.get("instance_resources"))
    if resources.instance_id != owner[0] or run.name != owner[1]:
        raise ValueError("workbench_maintenance_owner_mismatch")
    with bind_isolated_deployment_paths_v1(
        approved_test_root=run.parent.parent, run_ref=owner[1], instance_resources=resources
    ) as paths:
        if (paths.input_identity() != identity
                or record.parent != paths.host_path(Path(KNOWLEDGE_BINDING_RECORD_ROOT_PATH))):
            raise ValueError("workbench_maintenance_owner_mismatch")
        yield paths


def prepare_workbench_maintenance(instance: Path, run: Path, owner: tuple[str, str], *,
                                  identity_record: Path) -> list[tuple[Path, Path, bool]]:
    """仅向操作执行器提供两个维护角色、只读 PGDATA 及同一实例的治理和上传目录。"""
    pg = load_application_postgres_binding(
        application_postgres_binding_path(instance / "config"),
        expected_deployment_kind="workbench",
        require_host_execution=False,
    )
    generation = load_generation_binding(pg.generation_binding)
    governance = generation["governance"]
    layout = ApplicationDataLayout.from_root(pg.state_root)
    if (
        pg.instance_id != owner[0]
        or run.name != owner[1]
        or pg.upload_root != layout.upload_root
        or (pg.runtime_uid, pg.runtime_gid) != (RUNTIME_UID, RUNTIME_GID)
        or not isinstance(governance, dict)
        or (
            generation["instance_id"],
            generation["deployment_kind"],
            generation["upload_root"],
            generation["operation_lock_gid"],
        )
        != (pg.instance_id, "workbench", str(pg.upload_root), pg.runtime_gid)
    ):
        raise ValueError("workbench_maintenance_registration_mismatch")
    ledger, key = Path(governance["revocation_ledger"]), Path(governance["key_file"])
    state_dir = Path(str(generation["control_root"]))
    op_lock = Path(str(generation["operation_lock"]))
    if key.parent != ledger.parent or any(
        not path.is_relative_to(instance) for path in (state_dir, layout.root, op_lock, ledger, key, pg.pgdata)
    ):
        raise ValueError("workbench_maintenance_resource_outside_instance")
    cleanup_lock = ledger.with_name(STORAGE_UPLOAD_CLEANUP_LOCK_NAME)
    if read_trusted_root_regular_v1(cleanup_lock, mode=0o640, maximum_bytes=1, allow_empty=True):
        raise ValueError("workbench_upload_cleanup_lock_invalid")
    with _installed_paths(run, owner, identity_record) as paths:
        record_path = paths.host_path(Path(KNOWLEDGE_APPLICATION_BINDING_PATH))
    resources = WorkbenchMaintenanceResourcesV1(
        ApplicationPostgresMaintenanceConfigurationV1(
            pg.instance_id,
            pg.database_id,
            pg.storage_generation,
            owner[1],
            str(pg.profiles["core_maintenance"]),
            str(pg.pgdata),
            pg.pgdata_device,
            pg.pgdata_inode,
            str(layout.durable_state_root),
            str(op_lock),
            pg.runtime_gid,
            str(ledger),
            str(key),
            str(record_path),
        ),
        str(state_dir / STORAGE_GENERATION_STATE_FILE_NAME),
        str(pg.profiles["upload_maintenance"]),
        str(cleanup_lock),
    )
    raw = resources.canonical_bytes()
    directory = ensure_directory(instance / "config" / "executors", mode=0o700)
    resource_file = directory / ("maintenance-" + hashlib.sha256(raw).hexdigest() + ".json")
    write_install_file(resource_file, raw, mode=0o600)
    read_only = (
        state_dir,
        op_lock,
        layout.durable_state_root,
        pg.pgdata,
        key,
        pg.profiles["core_maintenance"],
        pg.profiles["upload_maintenance"],
    )
    return [
        (ledger.parent, ledger.parent, True),
        (layout.upload_root, layout.upload_root, True),
        *((p, p, False) for p in read_only),
        (resource_file, Path(WORKBENCH_OCI_MAINTENANCE_RESOURCES), False),
    ]


@dataclass
class WorkbenchPublication:
    paths: DeploymentPathsV1
    resources: WorkbenchMaintenanceResourcesV1
    instance_root: Path
    state_file: Path
    project: str
    backend_service: str
    gateway_service: str

    @property
    def record_path(self) -> Path:
        return self.paths.host_path(Path(KNOWLEDGE_APPLICATION_BINDING_PATH))

    def read_owned(self) -> WorkbenchContainerBindingV1 | None:
        try:
            raw = read_trusted_root_regular_v1(
                self.record_path, mode=0o444, maximum_bytes=16384, approved_root=self.paths.approved_root
            )
        except FileNotFoundError:
            return None
        old = WorkbenchContainerBindingV1.from_object(
            decode_canonical_json_object_v1(raw, field_name="workbench application")
        )
        if (
            old.application_root != str(self.instance_root)
            or old.compose_project != self.project
            or old.deployment_run_ref != self.paths.run_ref
            or old.storage_instance != self.resources.core.application_instance_id
        ):
            raise ValueError("workbench_maintenance_owner_mismatch")
        return old

    def capture(self, rows: Mapping[str, Mapping[str, Any]]) -> WorkbenchContainerBindingV1:
        web_name, gateway_name = self.backend_service, self.gateway_service
        web, gateway = rows.get(web_name), rows.get(gateway_name)
        if web is None or gateway is None:
            raise ValueError("workbench_maintenance_service_set_invalid")
        command = gateway["Config"]["Cmd"]
        if not isinstance(command, list) or len(command) != 3 or command[:2] != ["run", "--config"]:
            raise ValueError("workbench_gateway_config_unregistered")
        [mount] = [
            entry
            for entry in gateway["Mounts"]
            if entry["Destination"] == command[2] and entry["Type"] == "bind" and entry["RW"] is False
        ]
        file = Path(mount["Source"])
        mode = stat.S_IMODE(file.stat(follow_symlinks=False).st_mode)
        if mode not in (0o400, 0o440, 0o444, 0o600, 0o640, 0o644):
            raise ValueError("workbench_gateway_config_unregistered")
        config = loads_strict_json(read_trusted_root_regular_v1(file, mode=mode, maximum_bytes=1 << 20).decode())
        if not isinstance(config, dict):
            raise ValueError("workbench_gateway_config_unregistered")
        [(server_name, server)] = config["apps"]["http"]["servers"].items()
        upstreams = {
            up["dial"]
            for route in server["routes"]
            for handler in route["handle"]
            if handler["handler"] == "reverse_proxy"
            for up in handler["upstreams"]
        }
        if len(upstreams) != 1:
            raise ValueError("workbench_gateway_upstream_unregistered")
        core = self.resources.core
        raw = read_trusted_root_regular_v1(
            self.state_file, mode=0o600, maximum_bytes=STORAGE_GENERATION_STATE_MAX_BYTES
        )
        record = WorkbenchContainerBindingV1(
            core.deployment_run_ref,
            str(self.instance_root),
            self.project,
            web_name,
            gateway_name,
            command[2],
            server_name,
            next(iter(upstreams)),
            web["Id"],
            gateway["Id"],
            web["Image"],
            web["Config"]["Image"],
            application_container_configuration_digest_v1(web),
            application_container_configuration_digest_v1(gateway),
            _digest(raw),
            core.application_instance_id,
            core.storage_generation,
            core.database_id,
            str(self.state_file),
            core.state_root,
            str(ApplicationDataLayout.from_root(Path(core.state_root).parent).upload_root),
            core.operation_lock,
            _digest(self.resources.canonical_bytes()),
        )
        self.resources.require_installation(record)
        record.require_storage_state(raw)
        for role, row, cid in (
            ("backend", web, record.backend_container_id),
            ("gateway", gateway, record.gateway_container_id),
        ):
            observed = verify_application_container_inspection(
                row,
                record,
                service=role,
                container_id=cid,
                volume_path=Path(core.state_root),
                operation_lock=Path(core.operation_lock),
            )
            if observed.status != "running":
                raise ValueError("workbench_maintenance_requires_running_services")
        return record

    def reconcile(self, action: Literal["status", "apply", "remove"], rows: Mapping[str, Mapping[str, Any]]) -> bool:
        original = self.read_owned()
        if action == "remove":
            if rows:
                return False
            if original is not None:
                self.record_path.unlink()
                fsync_directory(self.record_path.parent)
            return True
        expected = self.capture(rows)
        if action == "apply" and original != expected:
            atomic_write(self.record_path, expected.canonical_bytes(), mode=0o444, owner=(0, 0))
        if self.read_owned() != expected:
            return False
        with open_application_runtime_binding_v1(self.paths) as bound:
            return bound.installation == expected


@contextmanager
def workbench_publication(
    spec: Mapping[str, Any], storage: Path, owner: tuple[str, str], roles: Mapping[str, Sequence[str]],
    *, transition: bool,
) -> Iterator[WorkbenchPublication]:
    """从已核节点模板读取本次维护资源，换绑和移除均持有原任务引擎的同一把锁。"""
    [source] = [
        Path(m["source"])
        for definition in spec["services"].values()
        for m in definition.get("volumes", ())
        if isinstance(m, dict)
        and m.get("target") == str(WORKBENCH_OCI_MAINTENANCE_RESOURCES)
        and m.get("read_only") is True
    ]
    raw = read_trusted_root_regular_v1(source, mode=0o600, maximum_bytes=65536)
    resources = WorkbenchMaintenanceResourcesV1.from_bytes(raw)
    if source.name != "maintenance-" + hashlib.sha256(raw).hexdigest() + ".json":
        raise ValueError("workbench_maintenance_resources_changed")
    if (resources.core.application_instance_id, resources.core.deployment_run_ref) != owner:
        raise ValueError("workbench_maintenance_owner_mismatch")
    with ExitStack() as stack:
        [identity_record] = [Path(m["source"]) for m in spec["services"]["operations"]["volumes"]
                             if m["target"] == str(WORKBENCH_OCI_EXECUTION_INSTANCE) and m["read_only"] is True]
        paths = stack.enter_context(_installed_paths(storage / "runs" / owner[1], owner, identity_record))
        if transition:
            stack.enter_context(hold_application_transition_v1(paths, runtime_owners=True))
        [backend] = [service for service, assigned in roles.items() if "workbench" in assigned]
        [gateway] = [service for service, assigned in roles.items() if "https" in assigned]
        publication = WorkbenchPublication(
            paths, resources, storage.parent, Path(resources.generation_state_file), spec["name"], backend, gateway
        )
        if str(publication.record_path) != resources.core.installation_record_path:
            raise ValueError("workbench_maintenance_record_path_changed")
        publication.read_owned()
        yield publication
