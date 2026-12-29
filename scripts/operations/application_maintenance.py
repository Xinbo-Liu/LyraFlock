"""生产容器应用的 root PostgreSQL 维护代理；固定配置不交给受限业务工作器。"""

from __future__ import annotations

import asyncio
import hashlib
import os
import shlex
import sys
import time
from collections.abc import Mapping
from contextlib import AsyncExitStack, suppress
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import BinaryIO

from agent_contracts.deployment.application_data import APPLICATION_STATE_FILE_NAMES
from agent_contracts.deployment.container_application import ContainerApplicationRuntimeBindingV4
from agent_contracts.deployment.postgres_maintenance import ApplicationPostgresMaintenanceConfigurationV1
from agent_contracts.knowledge.maintenance import ApplicationPostgresDeletionResultV1
from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from agent_contracts.observability.retained_streams import read_observation_header
from app.application.conversation.knowledge_external_inventory import ApplicationRuntimeContainerInventoryV1
from app.application.conversation.knowledge_log_inventory import verify_application_external_log_observation_v1
from app.application.conversation.knowledge_maintenance import ApplicationKnowledgeDeletionBindingV1
from app.infrastructure.async_io import BoundedBlockingIoRunner
from app.infrastructure.postgres import PostgresDatabase, load_postgres_profile
from app.infrastructure.storage.knowledge_deletion import (
    ApplicationMaintenanceStorageV1,
    PostgresApplicationKnowledgeMaintenance,
)
from app.infrastructure.storage.postgres_erasure import ErasureFilesystem, PostgresPhysicalErasure
from host_filesystem.trusted_posix_path import read_trusted_root_regular_v1
from knowledge_base.domain.execution.local_launcher import parse_one_shot_task_input_v1
from knowledge_base.domain.governance.governed_deletion import (
    ApplicationMaintenanceWindowV1,
    GovernedApplicationDeletionBindingV1,
)
from scripts.common.python_layout import (
    repository_layout_declarations,
    repository_python_import_paths,
)


def render_application_maintenance_wrapper(*, python: Path, code_root: Path, binding: Path) -> bytes:
    """按生产源码布局绑定 root 助手与配置，调用参数只能选择固定动作。"""
    if any(not value.is_absolute() for value in (python, code_root, binding)):
        raise ValueError("application_maintenance_wrapper_path_invalid")
    packages = repository_layout_declarations(code_root / "pyproject.toml", repository_root=code_root)
    roots = repository_python_import_paths(packages, include_devtools=False)
    program = (
        "import sys;from pathlib import Path;"
        f"sys.path[:0]={[str(code_root / path) for path in roots]!r};"
        "from scripts.operations.application_maintenance import main;"
        f"raise SystemExit(main(binding_file=Path({str(binding)!r})))"
    )
    return ("#!/bin/sh\nexec " + shlex.quote(str(python)) + " -I -B -c " + shlex.quote(program) + ' "$@"\n').encode()


def _path(value: object) -> Path:
    if not isinstance(value, str) or not Path(value).is_absolute() or Path(value).resolve() != Path(value):
        raise ValueError("application_maintenance_path_invalid")
    return Path(value)


def load_maintenance_binding(path: Path) -> tuple[dict[str, object], ContainerApplicationRuntimeBindingV4]:
    """安装记录与私密配置双向绑定；不同实例、旧配置、未知字段均失败。"""
    raw = read_trusted_root_regular_v1(path, mode=0o600, maximum_bytes=65_536)
    configuration = ApplicationPostgresMaintenanceConfigurationV1.from_bytes(raw)
    value = asdict(configuration)
    for name in ("core_maintenance_profile", "pgdata", "state_root", "operation_lock",
                 "revocation_ledger", "governance_key_file", "installation_record_path"):
        _path(value[name])
    installation = ContainerApplicationRuntimeBindingV4.from_bytes(read_trusted_root_regular_v1(
        _path(value["installation_record_path"]), mode=0o444, maximum_bytes=16_384,
    ))
    configuration.require_installation(installation)
    if installation.maintenance_configuration_digest != "sha256:" + hashlib.sha256(raw).hexdigest():
        raise ValueError("application_maintenance_installation_changed")
    return value, installation


async def maintain_application(
    *, binding_file: Path, action: str, request: Mapping[str, object], raw_stream: BinaryIO | None = None,
) -> dict[str, object]:
    """root 已验证的原宿主观察只可作用于原实例；外呼和日志读取均不占数据库事务。"""
    value, installation = load_maintenance_binding(binding_file)
    if (action not in {"purge-core", "observe-core"}
            or set(request) != {"installation_digest", "seconds", "payload"}
            or request["installation_digest"] != "sha256:" + hashlib.sha256(installation.canonical_bytes()).hexdigest()
            or type(request["seconds"]) is not int or not 1 <= request["seconds"] <= 300):
        raise ValueError("application_maintenance_request_invalid")
    payload = request["payload"]
    if not isinstance(payload, Mapping) or set(payload) != {"task_input", "external_observation", "producer_result"}:
        raise ValueError("application_maintenance_payload_invalid")
    task = parse_one_shot_task_input_v1(canonical_json_bytes_v1(payload["task_input"]))
    window = ApplicationMaintenanceWindowV1.from_task_input(task)
    governed = GovernedApplicationDeletionBindingV1.from_task_input(task)
    external_raw = payload["external_observation"]
    if not isinstance(external_raw, Mapping):
        raise ValueError("application_maintenance_observation_missing")
    external = verify_application_external_log_observation_v1(external_raw, raw_stream)
    if (external.outbox_ref != task.outbox_ref or external.task_input_digest != task.input_digest
            or external.installation_digest != request["installation_digest"]
            or external.storage_instance != value["application_instance_id"]):
        raise ValueError("application_maintenance_observation_changed")
    for observed, identifier, digest in (
        (external.backend, installation.backend_container_id, installation.backend_configuration_digest),
        (external.gateway, installation.gateway_container_id, installation.gateway_configuration_digest),
    ):
        if (not isinstance(observed, ApplicationRuntimeContainerInventoryV1)
                or observed.container_id != identifier or observed.configuration_digest != digest):
            raise ValueError("application_maintenance_original_container_changed")
    prior = payload["producer_result"]
    if (action == "observe-core") != isinstance(prior, Mapping) or (action == "purge-core" and prior is not None):
        raise ValueError("application_maintenance_prior_result_invalid")
    producer = ApplicationPostgresDeletionResultV1.from_object(prior) if isinstance(prior, Mapping) else None
    profile = load_postgres_profile(_path(value["core_maintenance_profile"]))
    if (profile.purpose, profile.domain, profile.instance_id, profile.database_id, profile.storage_generation) != (
        "maintenance", "app_core", value["application_instance_id"], value["database_id"], value["storage_generation"],
    ):
        raise ValueError("application_maintenance_database_identity_mismatch")
    seconds = window.remaining_seconds_at(
        datetime.now(UTC), time.clock_gettime_ns(time.CLOCK_BOOTTIME),
        Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip(),
    )
    async with (
        BoundedBlockingIoRunner(max_workers=1, max_pending_operations=0) as runner,
        AsyncExitStack() as resources,
        asyncio.timeout(min(seconds, float(str(request["seconds"])))),
    ):
        database = await resources.enter_async_context(PostgresDatabase(profile))
        physical = PostgresPhysicalErasure(database, ErasureFilesystem(
            _path(value["pgdata"]), int(str(value["pgdata_device"])), int(str(value["pgdata_inode"])),
        ), runner)
        maintenance = PostgresApplicationKnowledgeMaintenance(
            database, external_observation=external,
            storage=ApplicationMaintenanceStorageV1(
                _path(value["operation_lock"]), _path(value["state_root"]), 0,
                int(str(value["lock_gid"])), APPLICATION_STATE_FILE_NAMES,
            ), physical=physical, revocation_ledger=_path(value["revocation_ledger"]),
            key_file=_path(value["governance_key_file"]), runner=runner,
        )
        binding = ApplicationKnowledgeDeletionBindingV1(**asdict(governed))
        result = (await maintenance.execute(binding, due_at=window.expires_at) if producer is None
                  else await maintenance.observe(binding, due_at=window.expires_at, result=producer))
        if load_maintenance_binding(binding_file) != (value, installation):
            raise ValueError("application_maintenance_installation_changed")
        return {"core": result.to_object()}


def main(*, binding_file: Path) -> int:
    """固定 wrapper 执行维护；执行失败与结果传递失败分别分类，不重新执行清理。"""
    try:
        if os.name != "posix" or os.geteuid() != 0 or len(sys.argv) != 2:
            raise ValueError("application_maintenance_root_required")
        request, framed = read_observation_header(sys.stdin.buffer, canonical_inline=False)
        result = asyncio.run(maintain_application(binding_file=binding_file, action=sys.argv[1], request=request,
                                                  raw_stream=sys.stdin.buffer if framed else None))
    except (OSError, ValueError, RuntimeError):
        sys.stderr.write('{"error_code":"APPLICATION_POSTGRES_MAINTENANCE_FAILED"}')
        return 2
    try:
        sys.stdout.buffer.write(canonical_json_bytes_v1(result))
        sys.stdout.buffer.flush()
    except Exception:
        # 清理结果可能已经提交；关闭失败流，避免进程退出时再次刷新覆盖分类退出码。
        with suppress(OSError):
            sys.stdout.close()
        sys.stderr.write('{"error_code":"APPLICATION_POSTGRES_MAINTENANCE_RESULT_EMISSION_FAILED"}')
        return 3
    return 0
