"""读取 OCI Web 角色的固定挂载与实例配置，构造业务装配所需的运行视图。"""

from pathlib import Path
from typing import ClassVar, Literal

from pydantic import ConfigDict, Field, field_validator, model_validator

from agent_contracts.deployment.knowledge_network import KnowledgeNetworkPlanV3
from agent_contracts.deployment.runtime_layout import WORKBENCH_OCI_CONFIG_PATH, WORKBENCH_OCI_PORT_ROOT
from app.composition.workbench.runtime_binding import RuntimePostgresSecrets
from app.schemas.common import StrictSchema
from app.schemas.workbench import OcrLimits, require_https_origin
from host_filesystem.trusted_posix_path import read_trusted_root_regular_v1
from knowledge_base.domain.execution.service_endpoints import KnowledgeServiceEndpointsV1

type OciPortRole = Literal["diagnostics", "operations", "imports", "materials"]


def oci_port_socket(role: OciPortRole) -> Path:
    """每个提供方仅挂载自己的可写目录，Web 只读访问相同的实例端口。"""
    return Path(WORKBENCH_OCI_PORT_ROOT) / role / "service.sock"


class OciWorkbenchConfiguration(StrictSchema):
    """Web 容器读取运行身份及端点。数据库口令由职责独立的只读文件提供。"""

    model_config = ConfigDict(extra="forbid", frozen=True)
    installation_path: ClassVar[Path] = Path(WORKBENCH_OCI_CONFIG_PATH)
    data_root: ClassVar[Path] = Path("/app/.local_state")
    backup_key_file: ClassVar[Path] = Path("/run/secrets/storage_backup_key")
    static_root: ClassVar[Path] = Path("/app/workbench-site")

    schema_version: Literal[1]
    storage_instance_id: str = Field(pattern=r"^[a-z][a-z0-9-]{0,62}$")
    storage_generation: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
    database_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
    public_origin: str
    knowledge_network: KnowledgeNetworkPlanV3 | None
    data_network: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_-]{0,62}$")
    embedding_network: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_-]{0,62}$")
    ocr_limits: OcrLimits = Field(default_factory=OcrLimits)

    @field_validator("public_origin")
    @classmethod
    def _origin(cls, value: str) -> str:
        require_https_origin(value)
        return value

    @model_validator(mode="after")
    def _distinct_endpoints(self) -> "OciWorkbenchConfiguration":
        if self.knowledge_network is None:
            if self.data_network is not None or self.embedding_network is not None:
                raise ValueError("workbench_oci_knowledge_network_incomplete")
            return self
        if self.data_network is None or self.embedding_network is None:
            raise ValueError("workbench_oci_knowledge_network_incomplete")
        if self.data_network == self.embedding_network:
            raise ValueError("workbench_oci_endpoint_collision")
        return self

    @property
    def application_postgres_secrets(self) -> RuntimePostgresSecrets:
        """与 Compose 的容器目标一致，宿主路径由部署清单单独持有。"""
        root = Path("/run/secrets")
        return RuntimePostgresSecrets(
            database_id=self.database_id,
            app_core=root / "app_core_postgres",
            wb_identity=root / "wb_identity_postgres", wb_ocr=root / "wb_ocr_postgres",
            wb_upload=root / "wb_upload_postgres",
        )

    @property
    def knowledge_service_endpoints(self) -> KnowledgeServiceEndpointsV1 | None:
        if self.knowledge_network is None:
            return None
        if self.data_network is None or self.embedding_network is None:
            raise ValueError("workbench_oci_knowledge_network_incomplete")
        return KnowledgeServiceEndpointsV1(self.knowledge_network, self.data_network, self.embedding_network)

    @classmethod
    def load(cls) -> "OciWorkbenchConfiguration":
        raw = read_trusted_root_regular_v1(cls.installation_path, mode=0o444, maximum_bytes=32 * 1024)
        return cls.model_validate_json(raw)
