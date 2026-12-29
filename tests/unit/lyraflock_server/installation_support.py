"""仅测试使用的完整候选安装清单；每个根、端口和职责都显式给出。"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from app.composition.workbench.application_resources import WorkbenchInstanceResources, WorkbenchPostgresSecrets
from app.composition.workbench.installation import WorkbenchInstallation
from scripts.common.repository_layout import REPOSITORY_ROOT
from tests.unit.deployment._instance_test_support import WORKBENCH_RESOURCES

if TYPE_CHECKING:
    from app.infrastructure.postgres import PostgresDatabase


def installation_configuration(root: Path, **overrides: Any) -> dict[str, Any]:
    """返回可独立变异的完整输入；不会创建文件、数据库连接或宿主资源。"""
    instance_id = "test-workbench"
    resources = WorkbenchInstanceResources(
        schema_version=1,
        instance_id=instance_id,
        config_root=root / "config" / instance_id,
        runtime_root=root / "runtime" / instance_id,
        data_root=root / "data" / instance_id,
        postgres_data_root=root / "postgres" / instance_id,
        postgres_data_device=1,
        postgres_data_inode=2,
        governance_root=root / "governance" / instance_id,
        backend_uid=12001,
        backend_gid=12001,
        gateway_uid=12002,
        gateway_gid=12002,
        listen_port=overrides.get("listen_port", 8090),
        https_listen_port=overrides.get("https_listen_port", 8443),
        database_admin_port=15433,
    )
    secrets = WorkbenchPostgresSecrets(
        database_id="test-workbench-database",
        **{
            name: resources.config_root / "postgres" / (name + ".json")
            for name in WorkbenchPostgresSecrets.model_fields if name != "database_id"
        },
    )
    return {
        "repository_root": root / "source",
        "data_root": resources.data_root,
        "formal_environment_file": resources.config_root / "formal.env",
        "protected_instances_file": root / "protected-instances.json",
        "knowledge_root": root / "knowledge",
        "knowledge_run_ref": "0193d344-9a10-7000-8000-000000000001",
        "knowledge_instance_resources": replace(
            WORKBENCH_RESOURCES, network_plan=replace(
                WORKBENCH_RESOURCES.network_plan, postgres_admin_port=resources.database_admin_port,
            ),
        ).to_json_object(),
        "application_instance_resources": resources.model_dump(mode="json"),
        "application_postgres_secrets": secrets.model_dump(mode="json"),
        "storage_instance_id": instance_id,
        "storage_generation": "postgres-v1",
        "public_origin": "https://workbench.example:8443",
        "listen_port": resources.listen_port,
        "https_listen_port": resources.https_listen_port,
        "organization_context_ref": "fixture-org",
        "frontend_source_commit": "a" * 40,
        "frontend_artifact_digest": "sha256:" + "b" * 64,
        **overrides,
    }


def installation_for(root: Path, **overrides: Any) -> WorkbenchInstallation:
    """通过正式模型校验测试输入，避免 model_construct 绕过候选资源身份。"""
    return WorkbenchInstallation.model_validate(installation_configuration(root, **overrides))


def installed_host_for(root: Path) -> WorkbenchInstallation:
    """为宿主管理进程准备与发行包相同的可信模块布局声明。"""
    installation = installation_for(root)
    installation.repository_root.mkdir()
    (installation.repository_root / "pyproject.toml").write_bytes((REPOSITORY_ROOT / "pyproject.toml").read_bytes())
    return installation


def postgres_installation_for(root: Path, database: PostgresDatabase) -> WorkbenchInstallation:
    """将明确的测试 PG 实例绑定到独立宿主清单；不读取或复制任何 Secret 正文。"""
    configuration = installation_configuration(root)
    resources = configuration["application_instance_resources"]
    profile = database.profile
    resources["instance_id"] = profile.instance_id
    for key in ("config_root", "runtime_root", "data_root", "postgres_data_root", "governance_root"):
        resources[key] = resources[key].replace("test-workbench", profile.instance_id)
    configuration["data_root"] = resources["data_root"]
    configuration["formal_environment_file"] = str(Path(resources["config_root"]) / "formal.env")
    secrets = configuration["application_postgres_secrets"]
    for key, value in tuple(secrets.items()):
        if key != "database_id":
            secrets[key] = value.replace("test-workbench", profile.instance_id)
    secrets["database_id"] = profile.database_id
    configuration["storage_instance_id"] = profile.instance_id
    configuration["storage_generation"] = profile.storage_generation
    return WorkbenchInstallation.model_validate(configuration)
