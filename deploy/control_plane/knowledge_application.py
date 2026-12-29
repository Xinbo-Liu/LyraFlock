"""登记正式实例与所属知识实例的应用绑定，供知识生命周期核验应用身份。"""

from __future__ import annotations

import hashlib
import os
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agent_contracts.deployment.container_application import (
    ContainerApplicationRuntimeBindingV4,
    application_container_configuration_digest_v1,
)
from agent_contracts.deployment.instance import DEPLOYMENT_INSTANCE_LABEL, DeploymentInstanceIdentity
from agent_contracts.deployment.layout import DeploymentLayout, DeploymentReleaseLayout
from agent_contracts.deployment.postgres_maintenance import ApplicationPostgresMaintenanceConfigurationV1
from agent_contracts.deployment.runtime_layout import (
    KNOWLEDGE_APPLICATION_BINDING_PATH,
    STORAGE_GENERATION_CONTROL_PATH,
)
from agent_contracts.deployment.storage.generation import STORAGE_GENERATION_STATE_FILE_NAME
from deploy.application_postgres import application_postgres_binding_path, load_application_postgres_binding
from deploy.control_plane.contracts import CommandRunner
from deploy.control_plane.diagnostics import (
    control_error,
)
from deploy.control_plane.knowledge_query import bind_query_instance_paths_v1, load_release_query_binding
from deploy.control_plane.local_io import (
    atomic_write,
    single_inspect_document,
)
from host_filesystem.trusted_posix_path import read_trusted_root_regular_v1
from knowledge_base.adapters.execution.deployment_paths import DeploymentPathsV1
from knowledge_base.adapters.governance.application_binding import open_application_runtime_binding_v1
from knowledge_base.adapters.governance.application_transition import hold_application_transition_v1
from knowledge_base.domain.execution.local_launcher import LocalLauncherFailure


@dataclass(frozen=True)
class KnowledgeApplicationPublicationV2:
    """在原知识任务锁有效期间发布或恢复同一个正式应用的绑定。"""

    paths: DeploymentPathsV1
    deployment_root: Path
    application_root: Path
    release: Path

    @property
    def record_path(self) -> Path:
        """只从已核知识安装能力产生目标文件。"""
        return self.paths.host_path(Path(KNOWLEDGE_APPLICATION_BINDING_PATH))

    def read_owned(self) -> ContainerApplicationRuntimeBindingV4 | None:
        """缺失表示尚未登记；存在的原生、异主或异代记录均不能被接管。"""
        try:
            raw = read_trusted_root_regular_v1(
                self.record_path, mode=0o444, maximum_bytes=16_384, approved_root=self.paths.approved_root,
            )
        except FileNotFoundError:
            return None
        record = ContainerApplicationRuntimeBindingV4.from_bytes(raw)
        if (record.canonical_bytes() != raw or record.deployment_run_ref != self.paths.run_ref
                or record.deployment_root != self.deployment_root.as_posix()
                or record.application_root != self.application_root.as_posix()
                or Path(record.release_root) != self.release):
            raise ValueError("knowledge_application_owner_mismatch")
        return record

    def capture(
        self, release: Path, *, backend_id: str, gateway_id: str,
        expected_images: Mapping[str, str], runner: CommandRunner,
    ) -> ContainerApplicationRuntimeBindingV4:
        """原阶段已核完整 Compose 配置后，冻结实际 ID、配置摘要与同一活动存储代次。"""
        if release != self.release or release != DeploymentLayout(self.deployment_root).release_layout(
            release.name,
        ).root:
            raise ValueError("knowledge_application_release_mismatch")
        rows: dict[str, Mapping[str, Any]] = {}
        for role, container_id in (("backend", backend_id), ("gateway", gateway_id)):
            row = single_inspect_document(runner.run(("docker", "container", "inspect", container_id)).stdout)
            config = row.get("Config")
            labels = config.get("Labels") if isinstance(config, dict) else None
            if (row.get("Id") != container_id or row.get("Image") != expected_images[role]
                    or not isinstance(labels, dict) or labels.get("com.docker.compose.service") != role
                    or labels.get(DEPLOYMENT_INSTANCE_LABEL)
                    != DeploymentInstanceIdentity(self.deployment_root).instance_id):
                raise ValueError("knowledge_application_container_mismatch")
            rows[role] = row
        backend, gateway = rows["backend"], rows["gateway"]
        project = backend["Config"]["Labels"]["com.docker.compose.project"]
        if gateway["Config"]["Labels"]["com.docker.compose.project"] != project:
            raise ValueError("knowledge_application_project_mismatch")
        state_path = self.application_root / STORAGE_GENERATION_CONTROL_PATH / STORAGE_GENERATION_STATE_FILE_NAME
        approved = self.paths.approved_root
        state = read_trusted_root_regular_v1(
            state_path, mode=0o600, maximum_bytes=262_144,
            approved_root=approved if approved is not None and state_path.is_relative_to(approved.path) else None,
        )
        postgres = load_application_postgres_binding(application_postgres_binding_path(self.application_root))
        if (postgres.application_maintenance_helper is None or postgres.application_maintenance_binding is None
                or postgres.application_maintenance_helper_sha256 is None
                or postgres.application_maintenance_binding_sha256 is None):
            raise ValueError("knowledge_application_production_maintenance_missing")
        helper = read_trusted_root_regular_v1(
            postgres.application_maintenance_helper, mode=0o750, maximum_bytes=16_384,
        )
        config = read_trusted_root_regular_v1(
            postgres.application_maintenance_binding, mode=0o600, maximum_bytes=65_536,
        )
        if (hashlib.sha256(helper).hexdigest() != postgres.application_maintenance_helper_sha256
                or hashlib.sha256(config).hexdigest() != postgres.application_maintenance_binding_sha256):
            raise ValueError("knowledge_application_maintenance_binding_changed")
        assert self.paths.run_ref is not None
        record = ContainerApplicationRuntimeBindingV4(
            deployment_run_ref=self.paths.run_ref, deployment_root=self.deployment_root.as_posix(),
            application_root=self.application_root.as_posix(), release_root=release.as_posix(),
            compose_project=project, backend_container_id=backend_id,
            backend_image_reference=backend["Config"]["Image"], backend_image_id=backend["Image"],
            gateway_container_id=gateway_id,
            storage_state_digest="sha256:" + hashlib.sha256(state).hexdigest(),
            backend_configuration_digest=application_container_configuration_digest_v1(backend),
            gateway_configuration_digest=application_container_configuration_digest_v1(gateway),
            state_root=postgres.state_root.as_posix(),
            control_helper=postgres.application_maintenance_helper.as_posix(),
            control_helper_digest="sha256:" + postgres.application_maintenance_helper_sha256,
            maintenance_configuration_digest="sha256:" + postgres.application_maintenance_binding_sha256,
        )
        generation = record.require_storage_state(state)
        maintenance = ApplicationPostgresMaintenanceConfigurationV1.from_bytes(config)
        maintenance.require_installation(record)
        if (generation.instance_ref, generation.database_id, generation.generation_ref) != (
            postgres.instance_id, postgres.database_id, postgres.storage_generation,
        ) or (maintenance.application_instance_id, maintenance.database_id, maintenance.storage_generation) != (
            postgres.instance_id, postgres.database_id, postgres.storage_generation,
        ) or maintenance.core_maintenance_profile != str(postgres.profiles["core_maintenance"]):
            raise ValueError("knowledge_application_postgres_identity_changed")
        return record

    def publish(self, record: ContainerApplicationRuntimeBindingV4) -> None:
        """原子写入并回读本次安装的运行绑定，禁止覆盖其他应用。"""
        self.read_owned()
        if (record.deployment_run_ref != self.paths.run_ref
                or record.deployment_root != self.deployment_root.as_posix()
                or record.application_root != self.application_root.as_posix()
                or Path(record.release_root) != self.release):
            raise ValueError("knowledge_application_owner_mismatch")
        raw = record.canonical_bytes()
        atomic_write(self.record_path, raw, mode=0o444, owner=(0, 0))
        if self.read_owned() != record:
            raise ValueError("knowledge_application_publication_changed")
        with open_application_runtime_binding_v1(self.paths) as bound:
            if bound.installation != record:
                raise ValueError("knowledge_application_publication_changed")

    def remove(self, release: Path) -> None:
        """首装在开放流量前撤销时只删除本 release 的绑定，保留应用和知识数据。"""
        record = self.read_owned()
        if record is None:
            return
        if record.release_root != release.as_posix():
            raise ValueError("knowledge_application_owner_mismatch")
        with self.paths.open_host_parent(Path(KNOWLEDGE_APPLICATION_BINDING_PATH)) as (parent, leaf):
            os.unlink(leaf, dir_fd=parent)
            os.fsync(parent)


@contextmanager
def hold_knowledge_application_publication_v2(
    release: Path, *, deployment_root: Path, application_root: Path,
) -> Iterator[KnowledgeApplicationPublicationV2]:
    """安装前核对唯一归属和未完成清理，整次发布及 inverse 复用原应用维护锁。"""
    try:
        binding = load_release_query_binding(DeploymentReleaseLayout(release))
        with bind_query_instance_paths_v1(binding) as paths, hold_application_transition_v1(paths):
            publication = KnowledgeApplicationPublicationV2(
                paths, deployment_root, application_root,
                release,
            )
            publication.read_owned()
            yield publication
    except (OSError, ValueError, LocalLauncherFailure) as error:
        raise control_error(
            "KNOWLEDGE_APPLICATION_BINDING_INVALID", "knowledge application binding",
            "所属知识实例的应用绑定版本、归属、存储或清理状态不符合发布条件",
            "保留原服务和任务账本，按原绑定版本使用配套的冻结入口和运行材料完成对账与接续",
        ) from error


def verify_published_knowledge_application_v2(
    release: Path, *, deployment_root: Path, application_root: Path,
    backend_id: str, gateway_id: str,
) -> None:
    """状态诊断只读核对活动发布及原存储；不取得维护排他锁或改写缺失记录。"""
    try:
        binding = load_release_query_binding(DeploymentReleaseLayout(release))
        with bind_query_instance_paths_v1(binding) as paths:
            publication = KnowledgeApplicationPublicationV2(
                paths, deployment_root, application_root, release,
            )
            record = publication.read_owned()
            if (record is None or record.backend_container_id != backend_id
                    or record.gateway_container_id != gateway_id):
                raise ValueError("knowledge_application_publication_changed")
            with open_application_runtime_binding_v1(paths) as bound:
                if bound.installation != record:
                    raise ValueError("knowledge_application_publication_changed")
    except (OSError, ValueError, LocalLauncherFailure) as error:
        raise ValueError("knowledge_application_binding_invalid") from error
